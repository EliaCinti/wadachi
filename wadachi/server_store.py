"""
server_store.py — Core transazionale Server Mode (v1.0-frozen §§3–7).

Avvolge `MemoryStore` senza rompere nulla di Standalone (`W24`) e applica
tutti gli invarianti di `wadachi-contract-v1.md`:
  - Stato di sistema persistente (`RUNNING`, `PAUSED`, `FROZEN`, `EMERGENCY_STOP`,
    `DEGRADED_AWAITING_SUPERVISOR`, `DEGRADED_NO_SUPERVISOR`) + heartbeat `seq`.
  - Revoche persistenti (`lease_ids`, `principals`, `task_ids`, `min_valid_epoch`).
  - Nonce / `jti` monouso persistenti (`resume` + admin token).
  - Idempotenza scoped a `sha256(sub || task_id || METHOD || path || key)` (TTL 24 h).
  - Audit log append-only con hash-chain nella stessa transazione delle scritture.
  - Write-ahead recovery journal per crash file↔DB (`W22`).
  - Tombstone minimali (senza contenuto né hash del contenuto) + log esterno
    append-only `WADACHI_TOMBSTONE_LOG` riapplicabile dopo restore (`W09`, `W30`).
  - Pre-filtro ACL + sensibilità prima di FTS5, embedding, grafo e cache (`W02`, `W23`).
  - Context Compiler con budget token, deduplica, citazioni (`uid+revision`),
    `omissions` solo in-scope e cache segregata (`W10`).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

from wadachi.acl import (
    DATA_BLOCK_END,
    DATA_BLOCK_START,
    Grant,
    SENSITIVITY_ORDER,
    VALID_KINDS,
    VALID_SENSITIVITIES,
    VALID_SOURCE_TRUST,
    can_delete_operational,
    detect_secret,
    escape_data_delimiters,
    intersect_scope,
    is_suspicious_poisoning,
    resolve_write_policy,
    sensitivity_le,
    validate_handoff_payload,
    validate_namespace,
)
from wadachi.auth import AuthError, LeaseClaims
from wadachi.mdio import parse_memory_file, render_memory_file
from wadachi.search import _FASTEMBED_AVAILABLE, cosine_similarity, embed_text
from wadachi.store import MemoryStore, _atomic_write_text, _posix_rel, _slugify
from wadachi.uid import canonical_json, sha256_hex, uuid7

IDEMPOTENCY_TTL_SECONDS = 86_400
CONTEXT_PACK_TTL_SECONDS = 300
GENESIS_HASH = "sha256:" + ("0" * 64)

_VALID_SUPERVISOR_STATES = frozenset({"RUNNING", "PAUSED", "FROZEN", "EMERGENCY_STOP"})


class ApiError(Exception):
    """Errore applicativo tipizzato mappato esattamente sui codici §5.2."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _estimate_tokens(text: str, target_model: str = "") -> tuple[int, str]:
    """Stima token marcata (tokenizer esatto se disponibile, altrimenti euristica)."""
    tok = max(1, (len(text) + 3) // 4) if text else 0
    return tok, "heuristic_cl100k_est"


def _namespace_to_project(ns: str) -> str:
    if ns == "shared/global":
        return "global"
    if ns.startswith("project/"):
        return ns.split("/", 1)[1]
    return ns.replace("/", "__")


class ServerStore:
    """Motore transazionale unico del brain in Server Mode."""

    def __init__(
        self,
        brain_dir: str | Path,
        *,
        strict_broker: bool = True,
        heartbeat_timeout_s: int = 15,
        tombstone_log_path: str | Path | None = None,
        export_dir: str | Path | None = None,
        max_disk_bytes: int = 512 * 1024 * 1024,
    ):
        self.store = MemoryStore(str(brain_dir), create=True)
        self.brain_dir = self.store.brain_dir
        self.strict_broker = strict_broker
        self.heartbeat_timeout_s = max(1, min(60, int(heartbeat_timeout_s)))
        self.max_disk_bytes = max_disk_bytes

        tlog = tombstone_log_path or os.environ.get("WADACHI_TOMBSTONE_LOG")
        if tlog:
            self.tombstone_log_path = Path(tlog)
        else:
            self.tombstone_log_path = self.brain_dir / "logs" / "tombstones.jsonl"

        edir = export_dir or os.environ.get("WADACHI_EXPORT_DIR")
        self.export_dir = Path(edir) if edir else (self.brain_dir / "backups" / "admin-exports")

        self._lock = threading.RLock()
        self._revoked_leases_ram: dict[str, int] = {}
        self._revoked_principals_ram: dict[str, tuple[int, int]] = {}
        self._revoked_tasks_ram: dict[str, tuple[int, int]] = {}
        self._min_valid_epoch: int = 0
        self._system_state: str = "DEGRADED_AWAITING_SUPERVISOR" if strict_broker else "RUNNING"
        self._stop_id: str = ""
        self._last_heartbeat_seq: int = 0
        self._last_heartbeat_mono: float | None = None
        self._policy_version: str = ""
        self._data_watermark: int = 0
        self._context_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._packs: dict[str, tuple[float, dict[str, Any]]] = {}

        # Crash recovery + bootstrap stato persistente
        self._recover_journal()
        self._bootstrap_state()
        self._sync_fts_if_needed()

    # ── Bootstrap & Crash Recovery Journal (W22) ──────────────

    def _recover_journal(self) -> None:
        """Ripristina eventuali scritture file↔DB interrotte da un crash (W22)."""
        with self.store._write() as conn:
            rows = conn.execute(
                "SELECT tx_id, op, target_path, temp_path, backup_path, state "
                "FROM write_journal WHERE state NOT IN ('done', 'rolled_back')"
            ).fetchall()
            for r in rows:
                target = Path(r["target_path"])
                temp = Path(r["temp_path"]) if r["temp_path"] else None
                backup = Path(r["backup_path"]) if r["backup_path"] else None
                if r["state"] == "committed":
                    # DB già committato: finalizza il rename/delete su disco
                    if r["op"] == "delete":
                        target.unlink(missing_ok=True)
                    elif temp and temp.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(temp, target)
                    if backup and backup.exists():
                        backup.unlink(missing_ok=True)
                    final_state = "done"
                else:
                    # DB non committato: scarta temp e ripristina backup se presente
                    if temp and temp.exists():
                        temp.unlink(missing_ok=True)
                    if backup and backup.exists() and not target.exists():
                        os.replace(backup, target)
                    final_state = "rolled_back"
                conn.execute("UPDATE write_journal SET state = ? WHERE tx_id = ?", (final_state, r["tx_id"]))

    def _bootstrap_state(self) -> None:
        """Carica stato persistente e revoche da SQLite; se corrotto → EMERGENCY_STOP (§3.5)."""
        try:
            with self.store._conn() as conn:
                st_rows = {
                    r["key"]: r["value"]
                    for r in conn.execute("SELECT key, value FROM system_state").fetchall()
                }
                persisted_state = st_rows.get("state")
                if persisted_state is not None and persisted_state not in _VALID_SUPERVISOR_STATES:
                    # Stato corrotto: fail-closed EMERGENCY_STOP (§3.5)
                    self._force_emergency_stop_corrupt()
                    return
                if persisted_state == "EMERGENCY_STOP":
                    self._system_state = "EMERGENCY_STOP"
                    self._stop_id = st_rows.get("stop_id", "")
                elif not self.strict_broker and persisted_state:
                    self._system_state = persisted_state
                else:
                    # §3.3 Gate di avvio: in strict mode parte sempre in DEGRADED_AWAITING_SUPERVISOR
                    self._system_state = "DEGRADED_AWAITING_SUPERVISOR" if self.strict_broker else "RUNNING"

                raw_epoch = st_rows.get("min_valid_epoch", "0")
                raw_seq = st_rows.get("last_heartbeat_seq", "0")
                self._min_valid_epoch = int(raw_epoch)
                self._last_heartbeat_seq = int(raw_seq)
                self._policy_version = st_rows.get("policy_version", "")

                now_i = int(time.time())
                for r in conn.execute(
                    "SELECT kind, target, revoked_at, expires_at FROM revoked_leases WHERE expires_at > ?",
                    (now_i,),
                ).fetchall():
                    if r["kind"] == "lease":
                        self._revoked_leases_ram[r["target"]] = r["expires_at"]
                    elif r["kind"] == "principal":
                        self._revoked_principals_ram[r["target"]] = (r["revoked_at"], r["expires_at"])
                    elif r["kind"] == "task":
                        self._revoked_tasks_ram[r["target"]] = (r["revoked_at"], r["expires_at"])
        except Exception:
            self._force_emergency_stop_corrupt()

    def _force_emergency_stop_corrupt(self) -> None:
        self._system_state = "EMERGENCY_STOP"
        self._stop_id = self._stop_id or f"corrupt-{uuid7()}"
        try:
            with self.store._write() as conn:
                now = _utcnow()
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                    ("state", "EMERGENCY_STOP", now),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                    ("stop_id", self._stop_id, now),
                )
        except Exception:
            pass

    def force_emergency_stop_on_keyring_error(self) -> None:
        """§3.5: errore nel caricamento keyring → EMERGENCY_STOP."""
        with self._lock:
            self._force_emergency_stop_corrupt()

    def _sync_fts_if_needed(self) -> None:
        """Popola `memories_fts` se vuota ma esistono memorie (post-migrazione v4)."""
        with self.store._write() as conn:
            fts_n = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
            mem_n = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            if fts_n == 0 and mem_n > 0:
                rows = conn.execute("SELECT uid, title, tags, filepath FROM memories").fetchall()
                for r in rows:
                    fp = self.brain_dir / _posix_rel(r["filepath"])
                    content = ""
                    if fp.exists():
                        content = parse_memory_file(fp.read_text(encoding="utf-8")).content
                    tags_str = " ".join(json.loads(r["tags"] or "[]"))
                    conn.execute(
                        "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                        (r["uid"], r["title"], content, tags_str),
                    )

    # ── Audit Hash-Chain (§5.5, W15) ──────────────────────────

    def _append_audit_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        actor: str,
        peer_uid_role: str,
        operation: str,
        result: str,
        status_code: int,
        lease_id: str = "",
        object_uid: str = "",
        namespaces: list[str] | None = None,
        policy_version: str = "",
        correlation_id: str = "",
        request_id: str = "",
    ) -> dict[str, Any]:
        """Scrive un AuditEvent redatto e concatenato via SHA-256 nella transazione `conn`."""
        last = conn.execute(
            "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = last["hash"] if last else GENESIS_HASH
        ev_id = f"aud_{uuid7()}"
        ts = _utcnow()
        ns_list = sorted(set(namespaces or []))

        canonical_payload = {
            "id": ev_id,
            "timestamp": ts,
            "actor": actor,
            "peer_uid_role": peer_uid_role,
            "lease_id": lease_id,
            "operation": operation,
            "object_uid": object_uid,
            "namespaces": ns_list,
            "policy_version": policy_version,
            "result": result,
            "status_code": int(status_code),
            "correlation_id": correlation_id,
            "request_id": request_id,
            "prev_hash": prev_hash,
        }
        ev_hash = "sha256:" + sha256_hex(
            prev_hash.encode("utf-8") + canonical_json(canonical_payload)
        )
        cur = conn.execute(
            """INSERT INTO audit_events (
                id, timestamp, actor, peer_uid_role, lease_id, operation,
                object_uid, namespaces, policy_version, result, status_code,
                correlation_id, request_id, prev_hash, hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ev_id, ts, actor, peer_uid_role, lease_id, operation,
                object_uid, json.dumps(ns_list), policy_version, result,
                int(status_code), correlation_id, request_id, prev_hash, ev_hash,
            ),
        )
        canonical_payload["seq"] = cur.lastrowid
        canonical_payload["hash"] = ev_hash
        return canonical_payload

    def record_audit(self, **kwargs: Any) -> dict[str, Any]:
        """Scrive un evento audit autonomo (letture, dinieghi, PEER_REJECTED).
        In strict mode, un fallimento dell'audit solleva ApiError(503)."""
        try:
            with self.store._write() as conn:
                return self._append_audit_in_tx(conn, **kwargs)
        except Exception as exc:
            if self.strict_broker:
                raise ApiError(503, "DEGRADED", "impossibile scrivere audit event") from exc
            return {}

    def pull_audit_events(self, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self.store._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(after_seq), limit),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["namespaces"] = json.loads(d["namespaces"] or "[]")
            out.append(d)
        return out

    def verify_audit_chain(self) -> tuple[bool, int | None]:
        """Verifica l'integrità della catena di hash di `audit_events`."""
        with self.store._conn() as conn:
            rows = conn.execute("SELECT * FROM audit_events ORDER BY seq ASC").fetchall()
        expected_prev = GENESIS_HASH
        for r in rows:
            if r["prev_hash"] != expected_prev:
                return False, r["seq"]
            payload = {
                "id": r["id"],
                "timestamp": r["timestamp"],
                "actor": r["actor"],
                "peer_uid_role": r["peer_uid_role"],
                "lease_id": r["lease_id"],
                "operation": r["operation"],
                "object_uid": r["object_uid"],
                "namespaces": json.loads(r["namespaces"] or "[]"),
                "policy_version": r["policy_version"],
                "result": r["result"],
                "status_code": r["status_code"],
                "correlation_id": r["correlation_id"],
                "request_id": r["request_id"],
                "prev_hash": r["prev_hash"],
            }
            calc = "sha256:" + sha256_hex(
                expected_prev.encode("utf-8") + canonical_json(payload)
            )
            if calc != r["hash"]:
                return False, r["seq"]
            expected_prev = r["hash"]
        return True, None

    # ── Stato di sistema, Heartbeat, Revoche, Kill-Switch (§3.3–3.6) ──

    def current_effective_state(self, now_mono: float | None = None) -> str:
        with self._lock:
            if self._system_state == "EMERGENCY_STOP":
                return "EMERGENCY_STOP"
            if self.strict_broker:
                if self._system_state == "DEGRADED_AWAITING_SUPERVISOR":
                    return "DEGRADED_AWAITING_SUPERVISOR"
                if self._last_heartbeat_mono is None:
                    return "DEGRADED_AWAITING_SUPERVISOR"
                cur = time.monotonic() if now_mono is None else now_mono
                if (cur - self._last_heartbeat_mono) > self.heartbeat_timeout_s:
                    return "DEGRADED_NO_SUPERVISOR"
            return self._system_state

    def health_status_string(self) -> str:
        st = self.current_effective_state()
        if st == "EMERGENCY_STOP":
            return "emergency_stop"
        if st == "FROZEN":
            return "frozen"
        if st in ("DEGRADED_AWAITING_SUPERVISOR", "DEGRADED_NO_SUPERVISOR"):
            return "degraded"
        return "ok"

    def check_operational_access(
        self,
        lease: LeaseClaims,
        *,
        is_write: bool = False,
        now: float | None = None,
        now_mono: float | None = None,
    ) -> None:
        """Passi 7–9 di §3.2 + doppio controllo pre-ritorno §3.4 (`W03`, `W25`)."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            # 1. Stato di sistema (verifica prima o insieme alla revoca)
            st = self.current_effective_state(now_mono=now_mono)
            if st == "EMERGENCY_STOP":
                raise ApiError(503, "EMERGENCY_STOP_ACTIVE", "sistema in EMERGENCY_STOP")
            if st in ("DEGRADED_AWAITING_SUPERVISOR", "DEGRADED_NO_SUPERVISOR"):
                raise ApiError(503, "DEGRADED", f"sistema degradato: {st}")
            if st == "FROZEN" and is_write:
                raise ApiError(503, "FROZEN", "sistema in sola lettura (FROZEN)")

            # 2. Scadenza temporale (anche per controlli in-flight)
            if ts >= lease.exp + 30:
                raise AuthError("LEASE_REVOKED", "lease scaduto", 401)

            # 3. Epoch monotono (§3.3)
            if lease.epoch < self._min_valid_epoch:
                raise AuthError("LEASE_REVOKED", "epoch del lease superato", 401)

            # 4. Revoche esplicite (lease_id, principal, task_id con iat <= revoked_at)
            if lease.jti in self._revoked_leases_ram:
                raise AuthError("LEASE_REVOKED", "lease revocato", 401)
            p_rev = self._revoked_principals_ram.get(lease.sub)
            if p_rev is not None and lease.iat <= p_rev[0]:
                raise AuthError("LEASE_REVOKED", "principal revocato", 401)
            t_rev = self._revoked_tasks_ram.get(lease.task_id)
            if t_rev is not None and lease.iat <= t_rev[0]:
                raise AuthError("LEASE_REVOKED", "task revocato", 401)

    def apply_revocations(
        self,
        payload: dict[str, Any],
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str = "",
    ) -> dict[str, Any]:
        """Applica le 4 forme restrittive di revoca in SQLite + RAM (§3.3)."""
        allowed_keys = {"lease_ids", "principals", "task_ids", "min_valid_epoch", "revoked_at", "reason"}
        extra_keys = set(payload.keys()) - allowed_keys
        if extra_keys:
            raise ApiError(400, "INVALID_PAYLOAD", f"campi revoca non ammessi: {sorted(extra_keys)}")

        lease_ids = payload.get("lease_ids") or []
        principals = payload.get("principals") or []
        task_ids = payload.get("task_ids") or []
        new_epoch = payload.get("min_valid_epoch")
        reason = str(payload.get("reason") or "")[:200]

        raw_rev_at = payload.get("revoked_at")
        if isinstance(raw_rev_at, (int, float)):
            revoked_at = int(raw_rev_at)
        elif isinstance(raw_rev_at, str) and raw_rev_at:
            revoked_at = int(datetime.fromisoformat(raw_rev_at.replace("Z", "+00:00")).timestamp())
        else:
            revoked_at = int(time.time())
        exp_ts = revoked_at + 900 + 30

        if new_epoch is not None:
            if not isinstance(new_epoch, int) or isinstance(new_epoch, bool) or new_epoch < 0:
                raise ApiError(400, "INVALID_PAYLOAD", "min_valid_epoch deve essere intero >= 0")

        parsed_principals: list[tuple[str, int]] = []
        for entry in principals:
            if isinstance(entry, str) and entry:
                parsed_principals.append((entry, revoked_at))
            elif isinstance(entry, dict) and isinstance(entry.get("sub"), str) and entry["sub"]:
                e_rev = entry.get("revoked_at", revoked_at)
                if isinstance(e_rev, (int, float)) and not isinstance(e_rev, bool):
                    e_ts = int(e_rev)
                elif isinstance(e_rev, str) and e_rev:
                    e_ts = int(datetime.fromisoformat(e_rev.replace("Z", "+00:00")).timestamp())
                else:
                    e_ts = revoked_at
                parsed_principals.append((entry["sub"], e_ts))
            else:
                raise ApiError(400, "INVALID_PAYLOAD", "principal non valido")

        with self._lock:
            if new_epoch is not None and new_epoch < self._min_valid_epoch:
                raise ApiError(409, "EPOCH_REGRESSION", "min_valid_epoch non può decrescere")
            with self.store._write() as conn:
                for lid in lease_ids:
                    if not isinstance(lid, str) or not lid:
                        raise ApiError(400, "INVALID_PAYLOAD", "lease_id non valido")
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_leases (kind, target, revoked_at, expires_at, reason) "
                        "VALUES ('lease', ?, ?, ?, ?)",
                        (lid, revoked_at, exp_ts, reason),
                    )
                for sub, sub_rev_at in parsed_principals:
                    sub_exp = sub_rev_at + 900 + 30
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_leases (kind, target, revoked_at, expires_at, reason) "
                        "VALUES ('principal', ?, ?, ?, ?)",
                        (sub, sub_rev_at, sub_exp, reason),
                    )
                for tid in task_ids:
                    if not isinstance(tid, str) or not tid:
                        raise ApiError(400, "INVALID_PAYLOAD", "task_id non valido")
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_leases (kind, target, revoked_at, expires_at, reason) "
                        "VALUES ('task', ?, ?, ?, ?)",
                        (tid, revoked_at, exp_ts, reason),
                    )
                eff_epoch = self._min_valid_epoch
                if new_epoch is not None and new_epoch > eff_epoch:
                    eff_epoch = new_epoch
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('min_valid_epoch', ?, ?)",
                        (str(eff_epoch), _utcnow()),
                    )
                self._append_audit_in_tx(
                    conn,
                    actor=actor,
                    peer_uid_role=peer_uid_role,
                    operation="POST /v1/internal/revocations",
                    result="allow",
                    status_code=200,
                    request_id=request_id,
                )
            # Solo dopo il commit SQLite aggiorna RAM e invalida cache
            for lid in lease_ids:
                self._revoked_leases_ram[lid] = exp_ts
            for sub, sub_rev_at in parsed_principals:
                prev = self._revoked_principals_ram.get(sub)
                self._revoked_principals_ram[sub] = (
                    max(sub_rev_at, prev[0]) if prev else sub_rev_at,
                    sub_rev_at + 900 + 30,
                )
            for tid in task_ids:
                prev = self._revoked_tasks_ram.get(tid)
                self._revoked_tasks_ram[tid] = (
                    max(revoked_at, prev[0]) if prev else revoked_at,
                    exp_ts,
                )
            if new_epoch is not None and new_epoch > self._min_valid_epoch:
                self._min_valid_epoch = new_epoch
            self._context_cache.clear()
            return {
                "revoked_leases": len(lease_ids),
                "revoked_principals": len(principals),
                "revoked_tasks": len(task_ids),
                "min_valid_epoch": self._min_valid_epoch,
            }

    def apply_heartbeat(
        self,
        payload: dict[str, Any],
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str = "",
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """§3.5: heartbeat Sovereign con `seq` strettamente crescente e aggiornamento epoch/stato."""
        seq = payload.get("seq")
        state = payload.get("state")
        min_epoch = payload.get("min_valid_epoch", 0)
        pol_ver = str(payload.get("policy_version") or "")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            raise ApiError(400, "INVALID_PAYLOAD", "seq heartbeat non valido")
        if state not in _VALID_SUPERVISOR_STATES:
            raise ApiError(400, "INVALID_PAYLOAD", f"state heartbeat non valido: {state!r}")
        if not isinstance(min_epoch, int) or isinstance(min_epoch, bool) or min_epoch < 0:
            raise ApiError(400, "INVALID_PAYLOAD", "min_valid_epoch non valido")

        with self._lock:
            if seq <= self._last_heartbeat_seq:
                raise ApiError(409, "STALE_HEARTBEAT", "seq heartbeat non strettamente crescente")

            # Un heartbeat NON può mai uscire da EMERGENCY_STOP senza resume esplicito (§3.6)!
            target_state = "EMERGENCY_STOP" if self._system_state == "EMERGENCY_STOP" else state
            eff_epoch = max(self._min_valid_epoch, min_epoch)
            now_iso = _utcnow()

            with self.store._write() as conn:
                for k, v in (
                    ("last_heartbeat_seq", str(seq)),
                    ("last_heartbeat_at", now_iso),
                    ("min_valid_epoch", str(eff_epoch)),
                    ("policy_version", pol_ver),
                    ("state", target_state),
                ):
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                        (k, v, now_iso),
                    )
                self._append_audit_in_tx(
                    conn,
                    actor=actor,
                    peer_uid_role=peer_uid_role,
                    operation="POST /v1/internal/heartbeat",
                    policy_version=pol_ver,
                    result="allow",
                    status_code=200,
                    request_id=request_id,
                )

            self._last_heartbeat_seq = seq
            self._last_heartbeat_mono = time.monotonic() if now_mono is None else now_mono
            if eff_epoch > self._min_valid_epoch:
                self._min_valid_epoch = eff_epoch
                self._context_cache.clear()
            self._policy_version = pol_ver
            self._system_state = target_state
            return {
                "seq": seq,
                "state": self._system_state,
                "min_valid_epoch": self._min_valid_epoch,
            }

    def trigger_emergency_stop(
        self,
        payload: dict[str, Any],
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str = "",
    ) -> dict[str, Any]:
        """§3.6: persiste EMERGENCY_STOP + stop_id su SQLite prima di rispondere 200."""
        stop_id = str(payload.get("stop_id") or "").strip()
        if not stop_id:
            raise ApiError(400, "INVALID_PAYLOAD", "stop_id obbligatorio")

        with self._lock:
            new_epoch = self._min_valid_epoch + 1
            now_iso = _utcnow()
            with self.store._write() as conn:
                for k, v in (
                    ("state", "EMERGENCY_STOP"),
                    ("stop_id", stop_id),
                    ("min_valid_epoch", str(new_epoch)),
                ):
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                        (k, v, now_iso),
                    )
                self._append_audit_in_tx(
                    conn,
                    actor=actor,
                    peer_uid_role=peer_uid_role,
                    operation="POST /v1/internal/emergency-stop",
                    object_uid=stop_id,
                    result="allow",
                    status_code=200,
                    request_id=request_id,
                )
            self._system_state = "EMERGENCY_STOP"
            self._stop_id = stop_id
            self._min_valid_epoch = new_epoch
            self._context_cache.clear()
            self._packs.clear()
            return {"state": "EMERGENCY_STOP", "stop_id": stop_id, "min_valid_epoch": new_epoch}

    def resume_from_emergency_stop(
        self,
        payload: dict[str, Any],
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str = "",
    ) -> dict[str, Any]:
        """§3.6: resume stretto legato a `stop_id` attivo + `nonce` persistente monouso."""
        stop_id = str(payload.get("stop_id") or "").strip()
        nonce = str(payload.get("nonce") or "").strip()
        if not stop_id or not nonce:
            raise ApiError(400, "INVALID_PAYLOAD", "stop_id e nonce obbligatori")

        with self._lock:
            if self._system_state != "EMERGENCY_STOP":
                raise ApiError(409, "NOT_IN_EMERGENCY_STOP", "il sistema non è in EMERGENCY_STOP")
            if stop_id != self._stop_id:
                raise ApiError(409, "STOP_ID_MISMATCH", "stop_id non coincide con lo stop attivo")

            now_iso = _utcnow()
            exp_ts = int(time.time()) + 365 * 86_400
            with self.store._write() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM used_nonces WHERE scope = 'resume' AND nonce = ?",
                    (nonce,),
                ).fetchone()
                if existing:
                    raise ApiError(409, "NONCE_REPLAY", "nonce di resume già utilizzato")
                conn.execute(
                    "INSERT INTO used_nonces (scope, nonce, expires_at) VALUES ('resume', ?, ?)",
                    (nonce, exp_ts),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('state', 'RUNNING', ?)",
                    (now_iso,),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('stop_id', '', ?)",
                    (now_iso,),
                )
                self._append_audit_in_tx(
                    conn,
                    actor=actor,
                    peer_uid_role=peer_uid_role,
                    operation="POST /v1/internal/resume",
                    object_uid=stop_id,
                    result="allow",
                    status_code=200,
                    request_id=request_id,
                )
            self._system_state = "RUNNING"
            self._stop_id = ""
            self._last_heartbeat_mono = time.monotonic()
            return {"state": "RUNNING", "resumed_stop_id": stop_id}

    def consume_admin_jti(self, jti: str, exp: int) -> None:
        """§3.7: admin token monouso (replay → 401 AUTH_INVALID)."""
        with self._lock:
            with self.store._write() as conn:
                if conn.execute(
                    "SELECT 1 FROM used_nonces WHERE scope = 'admin_jti' AND nonce = ?",
                    (jti,),
                ).fetchone():
                    raise AuthError("AUTH_INVALID", "admin token già utilizzato (replay)", 401)
                conn.execute(
                    "INSERT INTO used_nonces (scope, nonce, expires_at) VALUES ('admin_jti', ?, ?)",
                    (jti, int(exp) + 3600),
                )

    # ── Idempotenza (§5.3) ────────────────────────────────────

    @staticmethod
    def _effective_idempotency_key(sub: str, task_id: str, method: str, path: str, key: str) -> str:
        raw = f"{sub}||{task_id}||{method.upper()}||{path}||{key}".encode("utf-8")
        return sha256_hex(raw)

    def _check_idempotency(
        self,
        conn: sqlite3.Connection,
        *,
        effective_key: str,
        body_digest: str,
        lease: LeaseClaims,
    ) -> tuple[int, dict[str, Any]] | None:
        now_i = int(time.time())
        row = conn.execute(
            "SELECT * FROM idempotency_records WHERE effective_key = ? AND expires_at > ?",
            (effective_key, now_i),
        ).fetchone()
        if row is None:
            return None
        if row["body_digest"] != body_digest:
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key riusata con payload diverso")
        # §5.3: ri-autorizza la risposta salvata con il lease corrente
        ns = row["namespace"]
        sens = row["sensitivity"]
        grants_by_ns = {g.namespace: g for g in lease.grants}
        g = grants_by_ns.get(ns)
        if g is None or not (g.allows("propose", sens) or g.allows("write", sens) or g.allows("read", sens)):
            raise ApiError(403, "ACL_DENIED", "scope del lease non copre più la risposta idempotente")
        return int(row["status_code"]), json.loads(row["response_json"])

    # ── Quote disco (§5.4 / D6) ───────────────────────────────

    def _check_disk_quota(self) -> None:
        total = 0
        for p in self.brain_dir.rglob("*"):
            if p.is_file() and "backups" not in p.parts:
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        if total >= self.max_disk_bytes:
            raise ApiError(429, "QUOTA_EXCEEDED", "quota disco del brain superata")

    # ── CRUD Memorie (/v1/memories) ───────────────────────────

    def create_memory(
        self,
        lease: LeaseClaims,
        *,
        payload: dict[str, Any],
        idempotency_key: str,
        body_digest: str,
        owner_attested: bool,
        peer_uid_role: str,
        request_id: str,
    ) -> tuple[int, dict[str, Any]]:
        """POST /v1/memories (§4.2, §4.3, §5.2, §5.3, §6)."""
        allowed_fields = {
            "namespace", "title", "content", "tags", "kind", "category",
            "origin", "source_trust", "source_ref", "source_hash",
            "sensitivity", "status", "valid_from", "valid_to", "retention_until",
            "disputes_uid",
        }
        unknown = set(payload.keys()) - allowed_fields
        if unknown:
            raise ApiError(400, "INVALID_PAYLOAD", f"campi sconosciuti: {sorted(unknown)}")

        raw_ns = payload.get("namespace")
        title = payload.get("title")
        content = payload.get("content")
        if not isinstance(raw_ns, str) or not isinstance(title, str) or not title.strip() or not isinstance(content, str):
            raise ApiError(400, "INVALID_PAYLOAD", "namespace, title e content sono obbligatori")

        try:
            ns = validate_namespace(raw_ns)
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc

        kind = payload.get("kind") or "semantic"
        if kind not in VALID_KINDS:
            raise ApiError(400, "INVALID_PAYLOAD", f"kind non valido: {kind!r}")
        source_trust = payload.get("source_trust") or ("owner" if owner_attested else "agent")
        if source_trust not in VALID_SOURCE_TRUST:
            raise ApiError(400, "INVALID_PAYLOAD", f"source_trust non valido: {source_trust!r}")
        tags = payload.get("tags") or []
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ApiError(400, "INVALID_PAYLOAD", "tags deve essere lista di stringhe")

        # Ordine §5.2: scope della richiesta prima di tutto
        by_ns = {g.namespace: g for g in lease.grants}
        grant = by_ns.get(ns)
        if grant is None or not ("propose" in grant.capabilities or "write" in grant.capabilities):
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/memories", namespaces=[ns],
                policy_version=lease.policy_version, result="deny", status_code=403,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(403, "ACL_DENIED", "namespace o capability non concessa")

        # Controllo segreti (§6.6)
        if detect_secret(content) or detect_secret(title):
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/memories", namespaces=[ns],
                policy_version=lease.policy_version, result="deny", status_code=400,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(400, "SECRET_DETECTED", "possibile segreto rilevato nel contenuto")

        quarantined = is_suspicious_poisoning(content) or is_suspicious_poisoning(title)

        try:
            eff_sens, eff_status, eff_origin, warnings = resolve_write_policy(
                grant=grant,
                sub=lease.sub,
                requested_sensitivity=payload.get("sensitivity"),
                requested_status=payload.get("status"),
                requested_origin=payload.get("origin"),
                requested_kind=kind,
                source_trust=source_trust,
                owner_attested=owner_attested,
                quarantined=quarantined,
            )
        except PermissionError as exc:
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/memories", namespaces=[ns],
                policy_version=lease.policy_version, result="deny", status_code=403,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(403, "ACL_DENIED", str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc

        eff_key = self._effective_idempotency_key(
            lease.sub, lease.task_id, "POST", "/v1/memories", idempotency_key
        )
        self._check_disk_quota()

        project = _namespace_to_project(ns)
        category = str(payload.get("category") or "note")
        source_ref = str(payload.get("source_ref") or "")
        source_hash = str(payload.get("source_hash") or f"sha256:{sha256_hex(content.encode('utf-8'))}")
        content_hash = sha256_hex(content.encode("utf-8"))
        valid_from = payload.get("valid_from")
        valid_to = payload.get("valid_to")
        retention_until = payload.get("retention_until")
        disputes_uid = payload.get("disputes_uid")
        if disputes_uid is not None and not isinstance(disputes_uid, str):
            raise ApiError(400, "INVALID_PAYLOAD", "disputes_uid deve essere stringa")

        with self._lock:
            with self.store._write() as conn:
                cached = self._check_idempotency(
                    conn, effective_key=eff_key, body_digest=body_digest, lease=lease
                )
                if cached is not None:
                    return cached

                uid = uuid7()
                now = _utcnow()
                slug = _slugify(title) or "memory"
                proj_dir = (self.brain_dir / "global") if project == "global" else (self.brain_dir / "projects" / project)
                proj_dir.mkdir(parents=True, exist_ok=True)
                target = proj_dir / f"{slug}-{uid[:8]}.md"
                temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
                fm_meta: dict[str, Any] = {
                    "title": title, "project": project, "namespace": ns,
                    "uid": uid, "kind": kind, "sensitivity": eff_sens,
                    "status": eff_status, "origin": eff_origin,
                    "source_trust": source_trust, "tags": tags,
                    "category": category, "created": now, "updated": now,
                }
                if disputes_uid:
                    fm_meta["disputes"] = disputes_uid
                rendered = render_memory_file(fm_meta, content)
                temp.write_text(rendered, encoding="utf-8")
                rel_path = target.relative_to(self.brain_dir).as_posix()
                tx_id = uuid7()

                conn.execute(
                    "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at) "
                    "VALUES (?, 'create', ?, ?, 'prepared', ?)",
                    (tx_id, str(target), str(temp), now),
                )
                try:
                    conn.execute(
                        """INSERT INTO memories (
                            title, slug, project, tags, category, filepath,
                            created_at, updated_at, uid, namespace, kind, origin,
                            source_trust, source_ref, source_hash, sensitivity,
                            status, revision, quarantine, valid_from, valid_to,
                            retention_until, owner, content_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                        (
                            title, slug, project, json.dumps(tags), category, rel_path,
                            now, now, uid, ns, kind, eff_origin, source_trust,
                            source_ref, source_hash, eff_sens, eff_status,
                            1 if quarantined else 0, valid_from, valid_to,
                            retention_until, lease.sub, content_hash,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                        (uid, title, content, " ".join(tags)),
                    )
                    resp_data = {
                        "uid": uid,
                        "namespace": ns,
                        "revision": 1,
                        "status": eff_status,
                        "sensitivity": eff_sens,
                        "kind": kind,
                        "origin": eff_origin,
                        "source_trust": source_trust,
                        "quarantine": quarantined,
                        "created_at": now,
                    }
                    if disputes_uid:
                        resp_data["disputes_uid"] = disputes_uid
                    envelope = {
                        "request_id": request_id,
                        "correlation_id": lease.correlation_id,
                        "revision": 1,
                        "warnings": warnings,
                        "data": resp_data,
                    }
                    conn.execute(
                        """INSERT INTO idempotency_records
                           (effective_key, body_digest, status_code, response_json,
                            namespace, sensitivity, object_uid, expires_at)
                           VALUES (?, ?, 201, ?, ?, ?, ?, ?)""",
                        (
                            eff_key, body_digest, json.dumps(envelope, ensure_ascii=False),
                            ns, eff_sens, uid, int(time.time()) + IDEMPOTENCY_TTL_SECONDS,
                        ),
                    )
                    self._append_audit_in_tx(
                        conn,
                        actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                        operation="POST /v1/memories", object_uid=uid, namespaces=[ns],
                        policy_version=lease.policy_version, result="allow", status_code=201,
                        correlation_id=lease.correlation_id, request_id=request_id,
                    )
                    conn.execute("UPDATE write_journal SET state = 'committed' WHERE tx_id = ?", (tx_id,))
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise

            # Finalizza rename atomico dopo COMMIT (se crash prima, _recover_journal lo completa!)
            os.replace(temp, target)
            with self.store._write() as conn:
                conn.execute("UPDATE write_journal SET state = 'done' WHERE tx_id = ?", (tx_id,))

            self._data_watermark += 1
            self._context_cache.clear()
            return 201, envelope

    def _fetch_visible_memory_row(
        self, conn: sqlite3.Connection, uid: str, lease: LeaseClaims, required_cap: str = "read"
    ) -> sqlite3.Row | None:
        """Restituisce la riga solo se esiste, non è tombstoned, non è excluded ed è
        visibile al lease; in tutti gli altri casi None (→ 404 anti-oracle §5.2)."""
        if conn.execute("SELECT 1 FROM tombstones WHERE uid = ?", (uid,)).fetchone():
            return None
        row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
        if row is None:
            return None
        if row["sensitivity"] == "excluded":
            return None
        by_ns = {g.namespace: g for g in lease.grants}
        g = by_ns.get(row["namespace"])
        if g is None or not g.allows(required_cap, row["sensitivity"]):
            return None
        return row

    def get_memory(
        self,
        lease: LeaseClaims,
        *,
        uid: str,
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        """GET /v1/memories/{uid} (§5.2 anti-oracle 404, trust='untrusted_data')."""
        with self.store._conn() as conn:
            row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="read")
        if row is None:
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="GET /v1/memories/{uid}", object_uid=uid,
                policy_version=lease.policy_version, result="deny", status_code=404,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(404, "NOT_FOUND", "risorsa non trovata")

        fp = self.brain_dir / _posix_rel(row["filepath"])
        content = parse_memory_file(fp.read_text(encoding="utf-8")).content if fp.exists() else ""

        self.record_audit(
            actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
            operation="GET /v1/memories/{uid}", object_uid=uid,
            namespaces=[row["namespace"]], policy_version=lease.policy_version,
            result="allow", status_code=200,
            correlation_id=lease.correlation_id, request_id=request_id,
        )
        return {
            "request_id": request_id,
            "correlation_id": lease.correlation_id,
            "revision": row["revision"],
            "trust": "untrusted_data",
            "warnings": [],
            "data": {
                "uid": row["uid"],
                "namespace": row["namespace"],
                "title": escape_data_delimiters(row["title"]),
                "content": escape_data_delimiters(content),
                "tags": json.loads(row["tags"] or "[]"),
                "kind": row["kind"],
                "origin": row["origin"],
                "source_trust": row["source_trust"],
                "source_ref": row["source_ref"],
                "source_hash": row["source_hash"],
                "sensitivity": row["sensitivity"],
                "status": row["status"],
                "quarantine": bool(row["quarantine"]),
                "revision": row["revision"],
                "valid_from": row["valid_from"],
                "valid_to": row["valid_to"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "trust": "untrusted_data",
            },
        }

    def patch_memory(
        self,
        lease: LeaseClaims,
        *,
        uid: str,
        payload: dict[str, Any],
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        """PATCH /v1/memories/{uid} con `expected_revision` obbligatorio (OCC → 409)."""
        allowed = {"expected_revision", "content", "tags", "sensitivity", "valid_from", "valid_to"}
        unknown = set(payload.keys()) - allowed
        if unknown:
            raise ApiError(400, "INVALID_PAYLOAD", f"campi patch non ammessi: {sorted(unknown)}")
        exp_rev = payload.get("expected_revision")
        if not isinstance(exp_rev, int) or isinstance(exp_rev, bool) or exp_rev < 1:
            raise ApiError(400, "INVALID_PAYLOAD", "expected_revision intero >= 1 obbligatorio")

        new_content = payload.get("content")
        if new_content is not None:
            if not isinstance(new_content, str):
                raise ApiError(400, "INVALID_PAYLOAD", "content deve essere stringa")
            if detect_secret(new_content):
                self.record_audit(
                    actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                    operation="PATCH /v1/memories/{uid}", object_uid=uid,
                    policy_version=lease.policy_version, result="deny", status_code=400,
                    correlation_id=lease.correlation_id, request_id=request_id,
                )
                raise ApiError(400, "SECRET_DETECTED", "possibile segreto rilevato nel contenuto")

        with self._lock:
            with self.store._write() as conn:
                # Ordine §5.2: visibilità (404 anti-oracle) PRIMA di expected_revision (409)
                row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="write")
                if row is None:
                    self._append_audit_in_tx(
                        conn,
                        actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                        operation="PATCH /v1/memories/{uid}", object_uid=uid,
                        policy_version=lease.policy_version, result="deny", status_code=404,
                        correlation_id=lease.correlation_id, request_id=request_id,
                    )
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")

                by_ns = {g.namespace: g for g in lease.grants}
                grant = by_ns[row["namespace"]]

                # §4.3: non si può sovrascrivere record verified fuori da task/* / agent/<self>
                if row["status"] == "verified" and not (
                    row["namespace"].startswith("task/")
                    or row["namespace"].startswith("agent/")
                ):
                    self._append_audit_in_tx(
                        conn,
                        actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                        operation="PATCH /v1/memories/{uid}", object_uid=uid,
                        namespaces=[row["namespace"]], policy_version=lease.policy_version,
                        result="deny", status_code=403,
                        correlation_id=lease.correlation_id, request_id=request_id,
                    )
                    raise ApiError(403, "ACL_DENIED", "record verified non modificabile dal piano operativo")

                # §4.2: nessun downgrade di sensibilità
                eff_sens = row["sensitivity"]
                if "sensitivity" in payload and payload["sensitivity"] is not None:
                    req_s = payload["sensitivity"]
                    if req_s not in VALID_SENSITIVITIES:
                        raise ApiError(400, "INVALID_PAYLOAD", f"sensibilità non valida: {req_s!r}")
                    if SENSITIVITY_ORDER[req_s] < SENSITIVITY_ORDER[row["sensitivity"]]:
                        raise ApiError(403, "ACL_DENIED", "downgrade di sensibilità richiede canale admin")
                    eff_sens = req_s

                # Precondizione OCC (§5.2)
                if row["revision"] != exp_rev:
                    extra = {"current_revision": row["revision"]} if grant.allows("read", row["sensitivity"]) else {}
                    self._append_audit_in_tx(
                        conn,
                        actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                        operation="PATCH /v1/memories/{uid}", object_uid=uid,
                        namespaces=[row["namespace"]], policy_version=lease.policy_version,
                        result="deny", status_code=409,
                        correlation_id=lease.correlation_id, request_id=request_id,
                    )
                    raise ApiError(409, "REVISION_CONFLICT", "expected_revision non corrisponde", extra=extra)

                now = _utcnow()
                new_rev = row["revision"] + 1
                new_tags = payload.get("tags") if payload.get("tags") is not None else json.loads(row["tags"] or "[]")
                fp = self.brain_dir / _posix_rel(row["filepath"])
                old_raw = fp.read_text(encoding="utf-8") if fp.exists() else ""
                eff_content = new_content if new_content is not None else parse_memory_file(old_raw).content
                quarantined = bool(row["quarantine"]) or is_suspicious_poisoning(eff_content)

                if new_content is not None and fp.exists():
                    conn.execute(
                        "INSERT INTO memory_versions (memory_id, content, replaced_at) VALUES (?, ?, ?)",
                        (row["id"], old_raw, now),
                    )

                temp = fp.with_name(f".{fp.name}.{os.getpid()}.tmp")
                rendered = render_memory_file(
                    {
                        "title": row["title"], "project": row["project"],
                        "namespace": row["namespace"], "uid": uid,
                        "kind": row["kind"], "sensitivity": eff_sens,
                        "status": row["status"], "origin": row["origin"],
                        "source_trust": row["source_trust"], "tags": new_tags,
                        "category": row["category"], "created": row["created_at"], "updated": now,
                    },
                    eff_content,
                )
                temp.write_text(rendered, encoding="utf-8")
                tx_id = uuid7()
                try:
                    conn.execute(
                        "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at) "
                        "VALUES (?, 'patch', ?, ?, 'prepared', ?)",
                        (tx_id, str(fp), str(temp), now),
                    )
                    conn.execute(
                        """UPDATE memories
                           SET tags = ?, sensitivity = ?, revision = ?, updated_at = ?,
                               quarantine = ?, embedding = NULL, content_hash = ?,
                               valid_from = COALESCE(?, valid_from),
                               valid_to = COALESCE(?, valid_to)
                           WHERE id = ?""",
                        (
                            json.dumps(new_tags), eff_sens, new_rev, now,
                            1 if quarantined else 0, sha256_hex(eff_content.encode("utf-8")),
                            payload.get("valid_from"), payload.get("valid_to"),
                            row["id"],
                        ),
                    )
                    conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
                    conn.execute(
                        "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                        (uid, row["title"], eff_content, " ".join(new_tags)),
                    )
                    self._append_audit_in_tx(
                        conn,
                        actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                        operation="PATCH /v1/memories/{uid}", object_uid=uid,
                        namespaces=[row["namespace"]], policy_version=lease.policy_version,
                        result="allow", status_code=200,
                        correlation_id=lease.correlation_id, request_id=request_id,
                    )
                    conn.execute("UPDATE write_journal SET state = 'committed' WHERE tx_id = ?", (tx_id,))
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise

            os.replace(temp, fp)
            with self.store._write() as conn:
                conn.execute("UPDATE write_journal SET state = 'done' WHERE tx_id = ?", (tx_id,))

            self._data_watermark += 1
            self._context_cache.clear()
            return {
                "request_id": request_id,
                "correlation_id": lease.correlation_id,
                "revision": new_rev,
                "warnings": [],
                "data": {"uid": uid, "revision": new_rev, "sensitivity": eff_sens, "updated_at": now},
            }

    def delete_memory(
        self,
        lease: LeaseClaims | None,
        *,
        uid: str,
        reason_code: str = "delete",
        actor: str,
        peer_uid_role: str,
        request_id: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """DELETE /v1/memories/{uid}: propagazione completa + tombstone minimo + log esterno (§7)."""
        with self._lock:
            with self.store._write() as conn:
                if is_admin:
                    if conn.execute("SELECT 1 FROM tombstones WHERE uid = ?", (uid,)).fetchone():
                        raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                    row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
                else:
                    assert lease is not None
                    row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="delete")

                if row is None:
                    self._append_audit_in_tx(
                        conn,
                        actor=actor, peer_uid_role=peer_uid_role,
                        lease_id=lease.jti if lease else "",
                        operation="DELETE /v1/memories/{uid}", object_uid=uid,
                        policy_version=lease.policy_version if lease else "",
                        result="deny", status_code=404,
                        correlation_id=lease.correlation_id if lease else "",
                        request_id=request_id,
                    )
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")

                if not is_admin:
                    assert lease is not None
                    grant = {g.namespace: g for g in lease.grants}[row["namespace"]]
                    if not can_delete_operational(
                        grant, record_namespace=row["namespace"], record_status=row["status"]
                    ):
                        self._append_audit_in_tx(
                            conn,
                            actor=actor, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                            operation="DELETE /v1/memories/{uid}", object_uid=uid,
                            namespaces=[row["namespace"]], policy_version=lease.policy_version,
                            result="deny", status_code=403,
                            correlation_id=lease.correlation_id, request_id=request_id,
                        )
                        raise ApiError(403, "ACL_DENIED", "cancellazione vietata sul piano operativo")

                now = _utcnow()
                fp = self.brain_dir / _posix_rel(row["filepath"])
                tx_id = uuid7()
                conn.execute(
                    "INSERT INTO write_journal (tx_id, op, target_path, state, created_at) "
                    "VALUES (?, 'delete', ?, 'prepared', ?)",
                    (tx_id, str(fp), now),
                )

                # Propagazione completa (§7.1)
                mid = row["id"]
                conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
                conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
                conn.execute("DELETE FROM beliefs WHERE memory_id = ?", (mid,))
                conn.execute("DELETE FROM memory_versions WHERE memory_id = ?", (mid,))
                conn.execute("DELETE FROM feedback WHERE memory_uid = ?", (uid,))
                # Rimuovi anche insights che citano mid
                for ins in conn.execute("SELECT id, evidence_ids FROM insights").fetchall():
                    ev = json.loads(ins["evidence_ids"] or "[]")
                    if mid in ev:
                        conn.execute("DELETE FROM insights WHERE id = ?", (ins["id"],))

                actor_role = "admin" if is_admin else "agent"
                # Tombstone minimo (§7.2): NESSUN contenuto, NESSUN hash del contenuto
                tomb = {
                    "uid": uid,
                    "namespace": row["namespace"],
                    "deleted_at": now,
                    "reason_code": reason_code,
                    "actor_role": actor_role,
                }
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones (uid, namespace, deleted_at, reason_code, actor_role) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (uid, row["namespace"], now, reason_code, actor_role),
                )
                self._append_audit_in_tx(
                    conn,
                    actor=actor, peer_uid_role=peer_uid_role,
                    lease_id=lease.jti if lease else "",
                    operation="DELETE /v1/memories/{uid}", object_uid=uid,
                    namespaces=[row["namespace"]],
                    policy_version=lease.policy_version if lease else "",
                    result="allow", status_code=200,
                    correlation_id=lease.correlation_id if lease else "",
                    request_id=request_id,
                )
                conn.execute("UPDATE write_journal SET state = 'committed' WHERE tx_id = ?", (tx_id,))

            # Post-commit: file, derivati su disco, cache RAM, registro tombstone esterno
            fp.unlink(missing_ok=True)
            (self.brain_dir / "logs" / "sleep-cache.json").unlink(missing_ok=True)
            graphify_dir = self.brain_dir / "graphify-out"
            if graphify_dir.is_dir():
                shutil.rmtree(graphify_dir, ignore_errors=True)
            self._append_external_tombstone(tomb)
            with self.store._write() as conn:
                conn.execute("UPDATE write_journal SET state = 'done' WHERE tx_id = ?", (tx_id,))

            self._data_watermark += 1
            self._context_cache.clear()
            self._packs.clear()
            return {
                "request_id": request_id,
                "correlation_id": lease.correlation_id if lease else "",
                "warnings": [],
                "data": {"uid": uid, "status": "deleted", "tombstone": tomb},
            }

    def _append_external_tombstone(self, tomb: dict[str, Any]) -> None:
        """§7.3: registro tombstone append-only fuori dallo snapshot."""
        self.tombstone_log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.tombstone_log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(tomb, ensure_ascii=False, sort_keys=True) + "\n")

    def apply_tombstone_log(self, log_path: str | Path | None = None) -> int:
        """§7.3 (W09/W30): dopo un restore, purga ogni `uid` presente nel registro tombstone."""
        path = Path(log_path) if log_path else self.tombstone_log_path
        if not path.exists():
            return 0
        purged = 0
        tombstones: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            tombstones.append(json.loads(line))

        with self._lock:
            with self.store._write() as conn:
                for t in tombstones:
                    uid = t["uid"]
                    conn.execute(
                        "INSERT OR IGNORE INTO tombstones (uid, namespace, deleted_at, reason_code, actor_role) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (uid, t["namespace"], t["deleted_at"], t["reason_code"], t["actor_role"]),
                    )
                    row = conn.execute(
                        "SELECT id, filepath FROM memories WHERE uid = ?", (uid,)
                    ).fetchone()
                    if row is not None:
                        mid = row["id"]
                        fp = self.brain_dir / _posix_rel(row["filepath"])
                        conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
                        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
                        conn.execute("DELETE FROM beliefs WHERE memory_id = ?", (mid,))
                        conn.execute("DELETE FROM memory_versions WHERE memory_id = ?", (mid,))
                        conn.execute("DELETE FROM feedback WHERE memory_uid = ?", (uid,))
                        fp.unlink(missing_ok=True)
                        purged += 1
            (self.brain_dir / "logs" / "sleep-cache.json").unlink(missing_ok=True)
            self._context_cache.clear()
            self._packs.clear()
            self._data_watermark += 1
        return purged

    # ── Pre-filtered Hybrid Search (§4.4, §5.2, W02, W23) ─────

    def _query_in_scope_candidates(
        self,
        conn: sqlite3.Connection,
        effective_scope: dict[str, Grant],
        *,
        kinds: list[str] | None = None,
        statuses: list[str] | None = None,
        valid_at: str | None = None,
        include_quarantine: bool = False,
    ) -> list[sqlite3.Row]:
        """Pre-filtro SQL rigoroso: solo record autorizzati per `(namespace, sensitivity)`."""
        if not effective_scope:
            return []
        clauses = []
        params: list[Any] = []
        for ns, grant in effective_scope.items():
            allowed_sens = [
                s for s, lvl in SENSITIVITY_ORDER.items()
                if s != "excluded" and lvl <= SENSITIVITY_ORDER[grant.max_sensitivity]
            ]
            ph = ",".join("?" for _ in allowed_sens)
            clauses.append(f"(namespace = ? AND sensitivity IN ({ph}))")
            params.append(ns)
            params.extend(allowed_sens)

        sql = (
            "SELECT * FROM memories WHERE (" + " OR ".join(clauses) + ") "
            "AND uid NOT IN (SELECT uid FROM tombstones)"
        )
        if not include_quarantine:
            sql += " AND quarantine = 0"
        if kinds:
            ph = ",".join("?" for _ in kinds)
            sql += f" AND kind IN ({ph})"
            params.extend(kinds)
        if statuses:
            ph = ",".join("?" for _ in statuses)
            sql += f" AND status IN ({ph})"
            params.extend(statuses)
        else:
            sql += " AND status NOT IN ('deleted', 'expired')"
        if valid_at:
            sql += " AND (valid_from IS NULL OR valid_from <= ?) AND (valid_to IS NULL OR valid_to >= ?)"
            params.extend([valid_at, valid_at])
        sql += " ORDER BY updated_at DESC"
        return conn.execute(sql, params).fetchall()

    def search(
        self,
        lease: LeaseClaims,
        *,
        query: str,
        allowed_namespaces: list[str] | None = None,
        kinds: list[str] | None = None,
        statuses: list[str] | None = None,
        valid_at: str | None = None,
        limit: int = 10,
        cursor: int = 0,
        peer_uid_role: str = "paios-broker",
        request_id: str = "",
    ) -> dict[str, Any]:
        """POST /v1/search: pre-filtro ACL → FTS5 + semantica RRF, ZERO score grezzi (§5.2)."""
        if not isinstance(query, str) or not query.strip():
            raise ApiError(400, "INVALID_PAYLOAD", "query obbligatoria")
        if limit < 1 or limit > 50:
            raise ApiError(429 if limit > 50 else 400, "QUOTA_EXCEEDED" if limit > 50 else "INVALID_PAYLOAD", "limit fuori range (1..50)")

        try:
            eff_scope = intersect_scope(lease.grants, allowed_namespaces, required_capability="read")
        except PermissionError as exc:
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/search", namespaces=allowed_namespaces or [],
                policy_version=lease.policy_version, result="deny", status_code=403,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(403, "ACL_DENIED", str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc

        with self.store._conn() as conn:
            candidates = self._query_in_scope_candidates(
                conn, eff_scope, kinds=kinds, statuses=statuses, valid_at=valid_at
            )
            # Pre-filtered FTS5 match ONLY on candidate UIDs
            fts_ranks: dict[str, int] = {}
            if candidates:
                tokens = [t for t in query.replace('"', " ").split() if len(t) >= 2]
                if tokens:
                    fts_q = " OR ".join(f'"{t}"' for t in tokens[:12])
                    cand_uids = {r["uid"] for r in candidates}
                    try:
                        fts_rows = conn.execute(
                            "SELECT uid FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rank",
                            (fts_q,),
                        ).fetchall()
                        rk = 1
                        for fr in fts_rows:
                            if fr["uid"] in cand_uids:
                                fts_ranks[fr["uid"]] = rk
                                rk += 1
                    except sqlite3.OperationalError:
                        pass

        # Calcolo RRF sui soli candidati in-scope (+ coseno semantico se disponibile)
        q_emb = embed_text(query) if (_FASTEMBED_AVAILABLE and candidates) else None
        sem_pairs: list[tuple[float, str]] = []
        contents_by_uid: dict[str, str] = {}
        for r in candidates:
            fp = self.brain_dir / _posix_rel(r["filepath"])
            body = parse_memory_file(fp.read_text(encoding="utf-8")).content if fp.exists() else ""
            contents_by_uid[r["uid"]] = body
            if q_emb is not None:
                emb = r["embedding"]
                if emb is not None:
                    vec = np.frombuffer(emb, dtype=np.float32)
                else:
                    vec = embed_text(f"{r['title']}. {body[:1000]}")
                if vec is not None:
                    sem_pairs.append((cosine_similarity(q_emb, vec), r["uid"]))

        sem_pairs.sort(key=lambda x: x[0], reverse=True)
        sem_ranks = {uid: i + 1 for i, (sc, uid) in enumerate(sem_pairs) if sc >= 0.15}

        # Fallback lexical substring match se FTS5 non trova nulla (es. prefissi brevi)
        q_low = query.lower()
        scored: list[tuple[float, sqlite3.Row]] = []
        for r in candidates:
            uid = r["uid"]
            rrf = 0.0
            if uid in fts_ranks:
                rrf += 1.0 / (60.0 + fts_ranks[uid])
            if uid in sem_ranks:
                rrf += 1.0 / (60.0 + sem_ranks[uid])
            if rrf == 0.0:
                hay = f"{r['title']} {contents_by_uid[uid]}".lower()
                if any(tok in hay for tok in q_low.split() if len(tok) >= 2):
                    rrf = 0.005
            if rrf > 0.0:
                scored.append((rrf, r))

        scored.sort(key=lambda x: x[0], reverse=True)
        page = scored[cursor: cursor + limit]
        total_in_scope = len(scored)

        # Bucket di rilevanza calcolato SOLO sui record in-scope (zero score grezzi §5.2)
        max_rrf = scored[0][0] if scored else 1.0
        entries = []
        for rrf, r in page:
            ratio = rrf / max_rrf if max_rrf > 0 else 0.0
            bucket = "high" if ratio >= 0.75 else ("medium" if ratio >= 0.4 else "low")
            excerpt = escape_data_delimiters(contents_by_uid[r["uid"]][:300])
            entries.append({
                "uid": r["uid"],
                "namespace": r["namespace"],
                "title": escape_data_delimiters(r["title"]),
                "kind": r["kind"],
                "origin": r["origin"],
                "source_trust": r["source_trust"],
                "status": r["status"],
                "sensitivity": r["sensitivity"],
                "revision": r["revision"],
                "relevance_bucket": bucket,
                "trust": "untrusted_data",
                "excerpt": excerpt,
            })

        self.record_audit(
            actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
            operation="POST /v1/search", namespaces=list(eff_scope.keys()),
            policy_version=lease.policy_version, result="allow", status_code=200,
            correlation_id=lease.correlation_id, request_id=request_id,
        )
        next_cursor = (cursor + limit) if (cursor + limit) < total_in_scope else None
        return {
            "request_id": request_id,
            "correlation_id": lease.correlation_id,
            "trust": "untrusted_data",
            "warnings": [],
            "data": {
                "results": entries,
                "count": len(entries),
                "next_cursor": next_cursor,
            },
        }

    # ── Context Compiler + Segregated Cache (§4.4, §5.5, W10) ─

    def _scope_cache_key(
        self,
        eff_scope: dict[str, Grant],
        lease: LeaseClaims,
        query: str,
        max_tokens: int,
        tokenizer: str,
        include_handoff: bool,
        valid_at: str | None,
    ) -> str:
        scope_sig = sorted((ns, g.max_sensitivity) for ns, g in eff_scope.items())
        return sha256_hex(
            canonical_json({
                "scope": scope_sig,
                "policy_version": lease.policy_version,
                "epoch": lease.epoch,
                "watermark": self._data_watermark,
                "tokenizer": tokenizer,
                "query": query,
                "max_tokens": max_tokens,
                "include_handoff": include_handoff,
                "valid_at": valid_at,
            })
        )

    def compile_context(
        self,
        lease: LeaseClaims,
        *,
        payload: dict[str, Any],
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        """POST /v1/context (§4.4, §5.5, W10, W23)."""
        task_id = payload.get("task_id")
        if task_id != lease.task_id:
            raise ApiError(400, "INVALID_PAYLOAD", "task_id non coincide con il claim del lease")
        query = payload.get("query") or ""
        if not isinstance(query, str) or not query.strip():
            raise ApiError(400, "INVALID_PAYLOAD", "query obbligatoria")
        max_tokens = int(payload.get("max_tokens", 3000))
        if max_tokens < 64 or max_tokens > 16_000:
            raise ApiError(
                429 if max_tokens > 16_000 else 400,
                "QUOTA_EXCEEDED" if max_tokens > 16_000 else "INVALID_PAYLOAD",
                "max_tokens fuori intervallo (64..16000)",
            )
        target_model = str(payload.get("target_model") or "")
        include_handoff = bool(payload.get("include_handoff", True))
        valid_at = payload.get("valid_at")
        allowed_ns = payload.get("allowed_namespaces")

        try:
            eff_scope = intersect_scope(lease.grants, allowed_ns, required_capability="read")
        except PermissionError as exc:
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/context", namespaces=allowed_ns or [],
                policy_version=lease.policy_version, result="deny", status_code=403,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(403, "ACL_DENIED", str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc

        _, tokenizer_name = _estimate_tokens("", target_model)
        ckey = self._scope_cache_key(
            eff_scope, lease, query, max_tokens, tokenizer_name, include_handoff, valid_at
        )
        now_t = time.time()
        with self._lock:
            hit = self._context_cache.get(ckey)
            if hit is not None and hit[0] > now_t:
                cached_data = dict(hit[1])
                self.record_audit(
                    actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                    operation="POST /v1/context", object_uid=cached_data["pack_id"],
                    namespaces=list(eff_scope.keys()), policy_version=lease.policy_version,
                    result="allow", status_code=200,
                    correlation_id=lease.correlation_id, request_id=request_id,
                )
                return {
                    "request_id": request_id,
                    "correlation_id": lease.correlation_id,
                    "trust": "untrusted_data",
                    "warnings": [],
                    "data": cached_data,
                }

        # Recupera candidati SOLO in-scope
        search_out = self.search(
            lease,
            query=query,
            allowed_namespaces=list(eff_scope.keys()),
            valid_at=valid_at,
            limit=50,
            peer_uid_role=peer_uid_role,
            request_id=request_id,
        )
        raw_hits = search_out["data"]["results"]

        entries = []
        citations = []
        omissions = []
        seen_hashes: set[str] = set()
        used_tokens = 0

        with self.store._conn() as conn:
            for item in raw_hits:
                row = conn.execute("SELECT * FROM memories WHERE uid = ?", (item["uid"],)).fetchone()
                if row is None:
                    continue
                if row["status"] in ("superseded", "expired"):
                    omissions.append({"uid": row["uid"], "reason": row["status"]})
                    continue
                chash = row["content_hash"] or sha256_hex(item["excerpt"].encode("utf-8"))
                if chash in seen_hashes:
                    omissions.append({"uid": row["uid"], "reason": "deduplicated"})
                    continue
                seen_hashes.add(chash)

                fp = self.brain_dir / _posix_rel(row["filepath"])
                body = parse_memory_file(fp.read_text(encoding="utf-8")).content if fp.exists() else item["excerpt"]
                framed = f"{DATA_BLOCK_START}\n{escape_data_delimiters(body[:1200])}\n{DATA_BLOCK_END}"
                tok, _ = _estimate_tokens(framed, target_model)
                if used_tokens + tok > max_tokens:
                    omissions.append({"uid": row["uid"], "reason": "budget_exceeded"})
                    continue

                used_tokens += tok
                entries.append({
                    "uid": row["uid"],
                    "namespace": row["namespace"],
                    "kind": row["kind"],
                    "origin": row["origin"],
                    "source_trust": row["source_trust"],
                    "status": row["status"],
                    "sensitivity": row["sensitivity"],
                    "revision": row["revision"],
                    "trust": "untrusted_data",
                    "excerpt": framed,
                })
                citations.append({
                    "uid": row["uid"],
                    "revision": row["revision"],
                    "source_ref": row["source_ref"] or row["filepath"],
                    "source_hash": row["source_hash"] or f"sha256:{chash}",
                })

            handoff_obj = None
            if include_handoff and eff_scope:
                ph = ",".join("?" for _ in eff_scope)
                dm = conn.execute(
                    f"SELECT * FROM desk_meta WHERE namespace IN ({ph}) AND state != 'done' "
                    "ORDER BY revision DESC LIMIT 1",
                    list(eff_scope.keys()),
                ).fetchone()
                if dm is not None and eff_scope[dm["namespace"]].allows("read", dm["sensitivity"]):
                    handoff_obj = {
                        "uid": dm["uid"],
                        "namespace": dm["namespace"],
                        "slug": dm["slug"],
                        "task_id": dm["task_id"],
                        "from_runtime": dm["from_runtime"],
                        "recipient": dm["recipient"],
                        "state": dm["state"],
                        "revision": dm["revision"],
                        "artifact_refs": json.loads(dm["artifact_refs"] or "[]"),
                        "limits": json.loads(dm["limits"] or "[]"),
                        "trust": "untrusted_data",
                    }

        pack_id = f"pack_{uuid7()}"
        expires_dt = datetime.now(timezone.utc) + timedelta(seconds=CONTEXT_PACK_TTL_SECONDS)
        pack_data = {
            "pack_id": pack_id,
            "expires_at": expires_dt.isoformat(),
            "tokenizer": tokenizer_name,
            "token_estimate": used_tokens,
            "budget_max_tokens": max_tokens,
            "entries": entries,
            "citations": citations,
            "omissions": omissions,
            "handoff": handoff_obj,
        }

        with self._lock:
            exp_epoch = time.time() + CONTEXT_PACK_TTL_SECONDS
            self._context_cache[ckey] = (exp_epoch, pack_data)
            self._packs[pack_id] = (
                exp_epoch,
                {"scope": {ns: g.max_sensitivity for ns, g in eff_scope.items()}, "data": pack_data},
            )

        return {
            "request_id": request_id,
            "correlation_id": lease.correlation_id,
            "trust": "untrusted_data",
            "warnings": [],
            "data": pack_data,
        }

    # ── Handoffs (/v1/handoffs su Desk esteso) (§5.5, W11, W26) ─

    def upsert_handoff(
        self,
        lease: LeaseClaims,
        *,
        payload: dict[str, Any],
        idempotency_key: str,
        body_digest: str,
        peer_uid_role: str,
        request_id: str,
    ) -> tuple[int, dict[str, Any]]:
        try:
            validate_handoff_payload(payload)
            ns = validate_namespace(payload.get("namespace", ""))
        except ValueError as exc:
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/handoffs", policy_version=lease.policy_version,
                result="deny", status_code=400,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc

        by_ns = {g.namespace: g for g in lease.grants}
        grant = by_ns.get(ns)
        if grant is None or not ("propose" in grant.capabilities or "write" in grant.capabilities):
            raise ApiError(403, "ACL_DENIED", "namespace handoff non concesso")

        slug = str(payload.get("slug") or "").strip()
        objective = str(payload.get("objective") or "").strip()
        next_action = str(payload.get("next_action") or "").strip()
        if not slug or not objective:
            raise ApiError(400, "INVALID_PAYLOAD", "slug e objective obbligatori")

        # Secret check su campi testuali dell'handoff (§6.6)
        text_blob = json.dumps(payload, ensure_ascii=False)
        if detect_secret(text_blob):
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="POST /v1/handoffs", namespaces=[ns],
                policy_version=lease.policy_version, result="deny", status_code=400,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(400, "SECRET_DETECTED", "possibile segreto rilevato nell'handoff")

        eff_key = self._effective_idempotency_key(
            lease.sub, lease.task_id, "POST", "/v1/handoffs", idempotency_key
        )
        project = _namespace_to_project(ns)
        exp_rev = payload.get("expected_revision")
        state = str(payload.get("state") or "open")
        from_runtime = str(payload.get("from_runtime") or "")
        recipient = str(payload.get("recipient") or "")
        artifact_refs = payload.get("artifact_refs") or []
        limits = payload.get("limits") or []
        outcome = payload.get("outcome")

        with self._lock:
            with self.store._write() as conn:
                cached = self._check_idempotency(
                    conn, effective_key=eff_key, body_digest=body_digest, lease=lease
                )
                if cached is not None:
                    return cached

                existing = conn.execute(
                    "SELECT * FROM desk_meta WHERE project = ? AND slug = ?",
                    (project, slug),
                ).fetchone()

                now = _utcnow()
                if existing is not None:
                    if exp_rev is None or existing["revision"] != exp_rev:
                        extra = {"current_revision": existing["revision"]} if grant.allows("read", existing["sensitivity"]) else {}
                        raise ApiError(409, "REVISION_CONFLICT", "expected_revision handoff non corrisponde", extra=extra)
                    new_rev = existing["revision"] + 1
                    uid = existing["uid"]
                    conn.execute(
                        """UPDATE desk_meta
                           SET revision = ?, task_id = ?, from_runtime = ?, recipient = ?,
                               state = ?, artifact_refs = ?, limits = ?
                           WHERE project = ? AND slug = ?""",
                        (
                            new_rev, str(payload.get("task_id") or lease.task_id),
                            from_runtime, recipient, outcome or state,
                            json.dumps(artifact_refs), json.dumps(limits), project, slug,
                        ),
                    )
                    conn.execute(
                        "UPDATE desks SET status = ?, updated_at = ? WHERE project = ? AND slug = ?",
                        (outcome or "open", now, project, slug),
                    )
                    status_code = 200
                else:
                    if exp_rev is not None and exp_rev != 0:
                        raise ApiError(409, "REVISION_CONFLICT", "handoff non esiste ancora")
                    uid = uuid7()
                    new_rev = 1
                    rel = f"desks/{project}/{slug}.md"
                    desk_path = self.brain_dir / rel
                    desk_path.parent.mkdir(parents=True, exist_ok=True)
                    from wadachi import desk as D
                    text = D.render_desk(
                        meta={
                            "slug": slug, "title": objective[:80], "project": project,
                            "status": outcome or "open", "created": now, "updated": now,
                        },
                        objective=objective,
                        done_when=next_action or "handoff completato",
                        plan=[next_action] if next_action else ["completare handoff"],
                    )
                    _atomic_write_text(desk_path, text)
                    conn.execute(
                        "INSERT OR REPLACE INTO desks (slug, project, title, status, created_at, updated_at, filepath) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (slug, project, objective[:80], outcome or "open", now, now, rel),
                    )
                    conn.execute(
                        """INSERT INTO desk_meta
                           (project, slug, uid, namespace, revision, task_id, from_runtime,
                            recipient, state, artifact_refs, limits, sensitivity)
                           VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            project, slug, uid, ns,
                            str(payload.get("task_id") or lease.task_id),
                            from_runtime, recipient, outcome or state,
                            json.dumps(artifact_refs), json.dumps(limits),
                            grant.max_sensitivity,
                        ),
                    )
                    status_code = 201

                envelope = {
                    "request_id": request_id,
                    "correlation_id": lease.correlation_id,
                    "revision": new_rev,
                    "warnings": [],
                    "data": {
                        "uid": uid,
                        "namespace": ns,
                        "slug": slug,
                        "task_id": str(payload.get("task_id") or lease.task_id),
                        "from_runtime": from_runtime,
                        "recipient": recipient,
                        "state": outcome or state,
                        "revision": new_rev,
                        "artifact_refs": artifact_refs,
                        "limits": limits,
                        "next_action": next_action,
                        "outcome": outcome,
                    },
                }
                conn.execute(
                    """INSERT INTO idempotency_records
                       (effective_key, body_digest, status_code, response_json,
                        namespace, sensitivity, object_uid, expires_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        eff_key, body_digest, status_code, json.dumps(envelope, ensure_ascii=False),
                        ns, grant.max_sensitivity, uid, int(time.time()) + IDEMPOTENCY_TTL_SECONDS,
                    ),
                )
                self._append_audit_in_tx(
                    conn,
                    actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                    operation="POST /v1/handoffs", object_uid=uid, namespaces=[ns],
                    policy_version=lease.policy_version, result="allow", status_code=status_code,
                    correlation_id=lease.correlation_id, request_id=request_id,
                )

            self._data_watermark += 1
            self._context_cache.clear()
            return status_code, envelope

    # ── Feedback (/v1/feedback) ───────────────────────────────

    def record_feedback(
        self,
        lease: LeaseClaims,
        *,
        payload: dict[str, Any],
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        mem_uid = str(payload.get("memory_uid") or "")
        rating = str(payload.get("rating") or "")
        note = str(payload.get("note") or "")
        if rating not in ("helpful", "irrelevant", "outdated"):
            raise ApiError(400, "INVALID_PAYLOAD", "rating deve essere helpful, irrelevant o outdated")
        if detect_secret(note):
            raise ApiError(400, "SECRET_DETECTED", "possibile segreto rilevato nel feedback")

        with self._lock:
            with self.store._write() as conn:
                row = self._fetch_visible_memory_row(conn, mem_uid, lease, required_cap="propose")
                if row is None:
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                fuid = uuid7()
                now = _utcnow()
                conn.execute(
                    "INSERT INTO feedback (uid, memory_uid, namespace, actor, rating, note, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (fuid, mem_uid, row["namespace"], lease.sub, rating, note[:500], now),
                )
                self._append_audit_in_tx(
                    conn,
                    actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                    operation="POST /v1/feedback", object_uid=mem_uid,
                    namespaces=[row["namespace"]], policy_version=lease.policy_version,
                    result="allow", status_code=201,
                    correlation_id=lease.correlation_id, request_id=request_id,
                )
        return {
            "request_id": request_id,
            "correlation_id": lease.correlation_id,
            "warnings": [],
            "data": {"uid": fuid, "memory_uid": mem_uid, "rating": rating},
        }

    # ── Scoped Graph Traversal & Metadata (§4.4, §4.5, W23) ───

    def scoped_related(self, lease: LeaseClaims, uid: str, limit: int = 5) -> list[dict[str, Any]]:
        """§4.4.3 (W23): filtra OGNI hop del grafo; archi fuori scope eliminati in silenzio."""
        eff_scope = intersect_scope(lease.grants, None, required_capability="read")
        with self.store._conn() as conn:
            anchor = self._fetch_visible_memory_row(conn, uid, lease, required_cap="read")
            if anchor is None:
                raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
            visible_rows = self._query_in_scope_candidates(conn, eff_scope)
        visible_by_id = {r["id"]: r for r in visible_rows}

        from wadachi.graph import MemoryGraph
        g = MemoryGraph(self.store).build()
        if anchor["id"] not in g.nodes:
            return []
        related = g.related(anchor["id"], limit=max(limit * 4, 20))
        out = []
        for item in related:
            rid = item.get("id")
            if isinstance(rid, int) and rid in visible_by_id:
                r = visible_by_id[rid]
                out.append({
                    "uid": r["uid"],
                    "namespace": r["namespace"],
                    "title": escape_data_delimiters(r["title"]),
                    "rel": item["rel"],
                    "trust": "untrusted_data",
                })
                if len(out) >= limit:
                    break
        return out

    def scoped_status(self, lease: LeaseClaims) -> dict[str, Any]:
        """§4.5: `brain_status` calcolato SOLO sull'effective scope (zero leak altri namespace)."""
        eff_scope = intersect_scope(lease.grants, None, required_capability="read")
        with self.store._conn() as conn:
            visible = self._query_in_scope_candidates(conn, eff_scope)
        return {
            "namespaces": sorted(eff_scope.keys()),
            "memories_in_scope": len(visible),
        }

    # ── Operazioni Admin (/v1/admin/*) (§3.7, §5.4, §7, §8) ───

    def admin_promote(
        self,
        *,
        uid: str,
        target_status: str = "verified",
        target_sensitivity: str | None = None,
        has_step_up: bool = False,
        actor: str,
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        if target_status not in ("verified", "proposed", "disputed", "superseded", "expired"):
            raise ApiError(400, "INVALID_PAYLOAD", f"stato non valido: {target_status!r}")
        if target_sensitivity is not None and target_sensitivity not in VALID_SENSITIVITIES:
            raise ApiError(400, "INVALID_PAYLOAD", f"sensibilità non valida: {target_sensitivity!r}")
        with self._lock:
            with self.store._write() as conn:
                row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
                if row is None:
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                is_sensitive = row["sensitivity"] in ("personal", "restricted", "excluded")
                is_downgrade = (
                    target_sensitivity is not None
                    and SENSITIVITY_ORDER[target_sensitivity] < SENSITIVITY_ORDER[row["sensitivity"]]
                )
                if (is_sensitive or is_downgrade) and not has_step_up:
                    raise ApiError(403, "ACL_DENIED", "promozione sensibile o downgrade richiede step_up")
                new_sens = target_sensitivity or row["sensitivity"]
                new_rev = row["revision"] + 1
                now = _utcnow()
                conn.execute(
                    "UPDATE memories SET status = ?, sensitivity = ?, quarantine = 0, "
                    "revision = ?, updated_at = ? WHERE id = ?",
                    (target_status, new_sens, new_rev, now, row["id"]),
                )
                self._append_audit_in_tx(
                    conn,
                    actor=actor, peer_uid_role=peer_uid_role,
                    operation="POST /v1/admin/promote", object_uid=uid,
                    namespaces=[row["namespace"]], result="allow", status_code=200,
                    request_id=request_id,
                )
                fp = self.brain_dir / _posix_rel(row["filepath"])
                if fp.exists():
                    parsed = parse_memory_file(fp.read_text(encoding="utf-8"))
                    meta = dict(parsed.meta)
                    meta["status"] = target_status
                    meta["sensitivity"] = new_sens
                    meta["updated"] = now
                    _atomic_write_text(fp, render_memory_file(meta, parsed.content))
            self._data_watermark += 1
            self._context_cache.clear()
            return {"uid": uid, "status": target_status, "sensitivity": new_sens, "revision": new_rev}

    def admin_purge_tombstone(
        self,
        *,
        uid: str,
        actor: str,
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        """§7.4: purga amministrativa di un tombstone (richiede step_up)."""
        with self._lock:
            with self.store._write() as conn:
                row = conn.execute("SELECT * FROM tombstones WHERE uid = ?", (uid,)).fetchone()
                if row is None:
                    raise ApiError(404, "NOT_FOUND", "tombstone non trovato")
                conn.execute("DELETE FROM tombstones WHERE uid = ?", (uid,))
                self._append_audit_in_tx(
                    conn,
                    actor=actor, peer_uid_role=peer_uid_role,
                    operation="DELETE /v1/admin/tombstones/{uid}", object_uid=uid,
                    namespaces=[row["namespace"]], result="allow", status_code=200,
                    request_id=request_id,
                )
            return {"uid": uid, "status": "purged"}

    def admin_run_retention(
        self,
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str,
        max_versions_per_memory: int = 5,
    ) -> dict[str, Any]:
        """§5.4 / D6: applica retention su record proposed scaduti, versioni e cache effimere."""
        now_iso = _utcnow()
        now_ts = int(time.time())
        with self._lock:
            with self.store._write() as conn:
                cur_exp = conn.execute(
                    """UPDATE memories
                       SET status = 'expired', updated_at = ?
                       WHERE status = 'proposed'
                         AND retention_until IS NOT NULL
                         AND retention_until <= ?""",
                    (now_iso, now_iso),
                )
                expired_memories = cur_exp.rowcount
                cur_idem = conn.execute(
                    "DELETE FROM idempotency_records WHERE expires_at <= ?",
                    (now_ts,),
                )
                pruned_idempotency = cur_idem.rowcount
                cur_nonces = conn.execute(
                    "DELETE FROM used_nonces WHERE scope = 'admin_jti' AND expires_at <= ?",
                    (now_ts,),
                )
                pruned_admin_jti = cur_nonces.rowcount
                pruned_versions = 0
                mids = [
                    r[0] for r in conn.execute("SELECT DISTINCT memory_id FROM memory_versions").fetchall()
                ]
                for mid in mids:
                    old_ids = [
                        r[0] for r in conn.execute(
                            "SELECT id FROM memory_versions WHERE memory_id = ? ORDER BY id DESC LIMIT -1 OFFSET ?",
                            (mid, max_versions_per_memory),
                        ).fetchall()
                    ]
                    if old_ids:
                        ph = ",".join("?" for _ in old_ids)
                        conn.execute(f"DELETE FROM memory_versions WHERE id IN ({ph})", old_ids)
                        pruned_versions += len(old_ids)
                self._append_audit_in_tx(
                    conn,
                    actor=actor, peer_uid_role=peer_uid_role,
                    operation="POST /v1/admin/retention",
                    result="allow", status_code=200,
                    request_id=request_id,
                )
            self._data_watermark += 1
            self._context_cache.clear()
            return {
                "expired_memories": expired_memories,
                "pruned_versions": pruned_versions,
                "pruned_idempotency": pruned_idempotency,
                "pruned_admin_jti": pruned_admin_jti,
            }

    def admin_export(
        self,
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        """§5.4: scrive SOLO in `WADACHI_EXPORT_DIR` (mai path dal client), JSONL + manifest SHA-256."""
        self.export_dir.mkdir(parents=True, exist_ok=True)
        export_id = f"exp_{uuid7()}"
        out_dir = self.export_dir / export_id
        out_dir.mkdir(parents=True, exist_ok=False)

        with self.store._conn() as conn:
            mems = [dict(r) for r in conn.execute("SELECT * FROM memories ORDER BY id ASC").fetchall()]
            tombs = [dict(r) for r in conn.execute("SELECT * FROM tombstones ORDER BY deleted_at ASC").fetchall()]

        jsonl_path = out_dir / "memories.jsonl"
        with open(jsonl_path, "w", encoding="utf-8") as fh:
            for m in mems:
                m.pop("embedding", None)
                fp = self.brain_dir / _posix_rel(m["filepath"])
                m["content"] = parse_memory_file(fp.read_text(encoding="utf-8")).content if fp.exists() else ""
                fh.write(json.dumps(m, ensure_ascii=False, sort_keys=True) + "\n")

        tomb_path = out_dir / "tombstones.jsonl"
        with open(tomb_path, "w", encoding="utf-8") as fh:
            for t in tombs:
                fh.write(json.dumps(t, ensure_ascii=False, sort_keys=True) + "\n")

        manifest = {
            "export_id": export_id,
            "format": "wadachi-jsonl/1",
            "exported_at": _utcnow(),
            "memories_count": len(mems),
            "tombstones_count": len(tombs),
            "sha256": {
                "memories.jsonl": sha256_hex(jsonl_path.read_bytes()),
                "tombstones.jsonl": sha256_hex(tomb_path.read_bytes()),
            },
        }
        (out_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        self.record_audit(
            actor=actor, peer_uid_role=peer_uid_role,
            operation="POST /v1/admin/exports", object_uid=export_id,
            result="allow", status_code=200, request_id=request_id,
        )
        return manifest

    def admin_list_tombstones(self) -> list[dict[str, Any]]:
        with self.store._conn() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM tombstones ORDER BY deleted_at DESC").fetchall()]

    def admin_inspect_memory(self, uid: str) -> dict[str, Any]:
        with self.store._conn() as conn:
            row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
            if row is None:
                raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
            versions = [
                dict(v) for v in conn.execute(
                    "SELECT id, replaced_at FROM memory_versions WHERE memory_id = ? ORDER BY id DESC",
                    (row["id"],),
                ).fetchall()
            ]
        d = dict(row)
        d.pop("embedding", None)
        fp = self.brain_dir / _posix_rel(row["filepath"])
        d["content"] = parse_memory_file(fp.read_text(encoding="utf-8")).content if fp.exists() else ""
        d["versions"] = versions
        return d
