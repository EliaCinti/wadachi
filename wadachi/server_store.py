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
import contextvars
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from wadachi.acl import (
    effective_label,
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
from wadachi.mdio import extract_projection_content, render_memory_file
from wadachi.search import _FASTEMBED_AVAILABLE, cosine_similarity, embed_text
from wadachi.server_durability import (
    IntegrityError,
    TombstoneLog,
    TombstoneLogError,
    fsync_dir,
    is_staging_temp_name,
    resolve_inside,
    sha256_file,
    staging_dir,
    staging_temp,
    write_new_file_durable,
)
from wadachi.store import MemoryStore, _atomic_write_text, _posix_rel, _slugify
from wadachi.uid import canonical_json, sha256_hex, uuid7

IDEMPOTENCY_TTL_SECONDS = 86_400
CONTEXT_PACK_TTL_SECONDS = 300
GENESIS_HASH = "sha256:" + ("0" * 64)
TOMBSTONE_MIN_RETENTION_DAYS = 100
"""§7.4 / R63: retention massima dei backup (3 mesi) + margine."""


REQUEST_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "wadachi_request_deadline", default=None
)
"""Scadenza (time.monotonic) della richiesta operativa in corso (W11-14).

L'handler HTTP la imposta prima di `asyncio.to_thread`, che copia il contesto
nel thread: dopo un timeout la risposta 503 è già partita, ma lo scrittore che
arriva al COMMIT trova la scadenza superata e fa rollback.
"""


@dataclass
class _TxHooks:
    before_commit: list = field(default_factory=list)
    undo: list = field(default_factory=list)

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
        tombstone_log_init: bool = False,
        tombstone_min_retention_days: int | None = None,
        export_dir: str | Path | None = None,
        max_disk_bytes: int = 512 * 1024 * 1024,
    ):
        self.store = MemoryStore(str(brain_dir), create=True)
        self.brain_dir = self.store.brain_dir
        self.strict_broker = strict_broker
        self.production = os.environ.get("WADACHI_ENV", "").strip().lower() == "production"
        self.heartbeat_timeout_s = max(1, min(60, int(heartbeat_timeout_s)))
        self.max_disk_bytes = max_disk_bytes

        # §7.3 + ADR 0002: in strict mode il registro tombstone è esterno e
        # configurato esplicitamente. Un default sotto il brain finirebbe nello
        # snapshot e una nuova destinazione di restore non lo erediterebbe (W11-02).
        tlog = tombstone_log_path or os.environ.get("WADACHI_TOMBSTONE_LOG")
        if tlog:
            self.tombstone_log_path = Path(tlog)
        elif strict_broker:
            raise ValueError(
                "WADACHI_TOMBSTONE_LOG obbligatorio in strict mode: il registro tombstone "
                "vive fuori dal brain (contratto §7.3, ADR 0002)"
            )
        else:
            self.tombstone_log_path = self.brain_dir / "logs" / "tombstones.jsonl"
        if strict_broker:
            real_brain = self.brain_dir.resolve()
            real_log_parent = self.tombstone_log_path.parent.resolve()
            if real_log_parent == real_brain or real_brain in real_log_parent.parents:
                raise ValueError("il registro tombstone non può stare dentro il brain (§7.3)")
        self._tlog = TombstoneLog(self.tombstone_log_path)
        self._tombstone_log_init = bool(tombstone_log_init)

        # §7.4: tombstone conservati almeno quanto la retention massima dei backup
        # (R63: 3 mesi + margine). In produzione non si scende sotto il minimo.
        env_ret = os.environ.get("WADACHI_TOMBSTONE_MIN_RETENTION_DAYS")
        ret_days = tombstone_min_retention_days
        if ret_days is None:
            ret_days = int(env_ret) if env_ret else TOMBSTONE_MIN_RETENTION_DAYS
        if ret_days < 0 or (self.production and ret_days < TOMBSTONE_MIN_RETENTION_DAYS):
            raise ValueError(
                f"retention minima dei tombstone non valida: {ret_days} giorni "
                f"(produzione: almeno {TOMBSTONE_MIN_RETENTION_DAYS})"
            )
        self.tombstone_min_retention_days = int(ret_days)

        edir = export_dir or os.environ.get("WADACHI_EXPORT_DIR")
        self.export_dir = Path(edir) if edir else (self.brain_dir / "backups" / "admin-exports")

        # Tre lock con ruoli distinti (W11-14):
        #  - `_lock`: serializza gli scrittori di dati (lunghi: I/O, staging, journal);
        #  - `_state_lock`: stato in RAM (revoche, epoch, stato, gate), mai tenuto durante I/O;
        #  - `_control_lock`: serializza i comandi del piano di controllo fra loro.
        # Revoche e STOP non aspettano mai uno scrittore lento: entrano in RAM
        # subito, e la guardia pre-commit dello scrittore le vede.
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._control_lock = threading.Lock()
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

        # Gate di integrità (ADR 0002, W11-02): chiuso a ogni avvio, si apre solo
        # dopo recovery del journal, registro tombstone applicato e nessuna
        # collisione di proiezione. Chiuso → piano operativo 503 anche con heartbeat.
        self._gate_open = False
        self._gate_reasons: list[str] = []

        self._recover_journal()
        self._bootstrap_state()
        self._sync_fts_if_needed()
        self._run_integrity_gate()

    # ── Transazioni con hook pre-commit (W11-01, W11-14) ──────

    def _precommit_guard(self, lease: LeaseClaims) -> None:
        """W11-14: subito prima del COMMIT, lo stato vale quanto all'ingresso.

        Revoca, epoch, STOP/FROZEN/DEGRADED, scadenza del lease (passi 7–9) e
        scadenza della richiesta. Gira prima di ogni altro hook pre-commit,
        quindi una cancellazione revocata non accoda mai il tombstone.
        """
        deadline = REQUEST_DEADLINE.get()
        if deadline is not None and time.monotonic() > deadline:
            raise ApiError(503, "DEGRADED", "scadenza della richiesta superata prima del commit")
        self.check_operational_access(lease, is_write=True)

    def _lease_audit(self, lease: LeaseClaims, *, peer_uid_role: str, operation: str,
                     request_id: str, **extra: Any) -> dict[str, Any]:
        """Contesto di audit dei dinieghi per `_write_tx` (W11-12)."""
        return {
            "actor": lease.sub, "peer_uid_role": peer_uid_role, "lease_id": lease.jti,
            "operation": operation, "policy_version": lease.policy_version,
            "correlation_id": lease.correlation_id, "request_id": request_id, **extra,
        }

    def _audit_denial(self, audit: dict[str, Any], exc: BaseException) -> None:
        """Diniego registrato in una transazione propria, DOPO il rollback (W11-12).

        Nella stessa transazione il rollback cancellerebbe anche l'evento.
        Un errore di audit non trasforma mai un diniego in altro: il diniego resta.
        """
        try:
            self.record_audit(**{**audit, "result": "deny", "status_code": int(getattr(exc, "status_code", 500))})
        except Exception:
            pass
        try:
            exc.audited = True  # type: ignore[attr-defined]
        except Exception:
            pass

    @contextmanager
    def _write_tx(self, lease: LeaseClaims | None = None, audit: dict[str, Any] | None = None):
        """`BEGIN IMMEDIATE` con due liste di hook.

        `before_commit`: eseguiti dopo il corpo e subito prima del COMMIT (guardia
        lease/stato, append durevole del tombstone). Se uno solleva, rollback.
        `undo`: registrati dagli hook già eseguiti; girano solo se il COMMIT non
        avviene (es. evento `void` per un tombstone già accodato).
        """
        conn = self.store._conn()
        conn.isolation_level = None
        hooks = _TxHooks()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn, hooks
            if lease is not None:
                self._precommit_guard(lease)
            for fn in hooks.before_commit:
                fn()
            conn.execute("COMMIT")
        except BaseException as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            for fn in reversed(hooks.undo):
                try:
                    fn()
                except Exception:
                    # Senza `void` il tombstone resta: al riavvio la cancellazione
                    # autorizzata viene completata (fail verso la cancellazione).
                    pass
            if (
                audit is not None
                and isinstance(exc, (ApiError, AuthError))
                and not getattr(exc, "audited", False)
            ):
                conn.close()
                self._audit_denial(audit, exc)
            raise
        finally:
            conn.close()

    # ── Proiezione Markdown, staging e journal (W11-03, W11-04, W22) ──

    @staticmethod
    def _render_projection(row: Any, content: str) -> str:
        """Rende la proiezione Markdown dai campi canonici di SQLite (D1)."""
        tags = row["tags"]
        if isinstance(tags, str):
            tags = json.loads(tags or "[]")
        meta: dict[str, Any] = {
            "title": row["title"], "project": row["project"], "namespace": row["namespace"],
            "uid": row["uid"], "kind": row["kind"], "sensitivity": row["sensitivity"],
            "status": row["status"], "origin": row["origin"], "source_trust": row["source_trust"],
            "tags": tags, "category": row["category"],
            "created": row["created_at"], "updated": row["updated_at"],
        }
        if row["disputes_uid"]:
            meta["disputes"] = row["disputes_uid"]
        return render_memory_file(meta, content)

    def _stage_projection(self, rendered: str) -> tuple[str, Path, str]:
        """Scrive i byte nello staging privato con fsync; ritorna (temp_name, path, sha256)."""
        temp_name = f"{uuid7()}.tmp"
        temp = staging_temp(self.brain_dir, temp_name)
        data = rendered.encode("utf-8")
        write_new_file_durable(temp, data, mode=0o600)
        return temp_name, temp, sha256_hex(data)

    def _journal_insert(
        self,
        conn: sqlite3.Connection,
        *,
        op: str,
        target_rel: str,
        uid: str,
        temp_name: str = "",
        file_hash: str = "",
    ) -> str:
        """Riga di journal nella STESSA transazione dei dati: esiste solo se il commit avviene."""
        tx_id = uuid7()
        conn.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at, "
            "target_rel, temp_name, uid, file_hash) VALUES (?, ?, '', '', 'committed', ?, ?, ?, ?, ?)",
            (tx_id, op, _utcnow(), target_rel, temp_name, uid, file_hash),
        )
        return tx_id

    def _canonical_content(
        self, conn: sqlite3.Connection, row: Any, *, allow_disk_recovery: bool = False
    ) -> tuple[str, str]:
        """Helper unico di lettura canonica (D1, R3-01, R4-02, R5-01, R6-01).

        Garantisce che testo, `content_hash` e `revision` provengano sempre dalla stessa
        versione canonica verificata nello snapshot SQLite corrente (`conn`), senza mai
        servire testo obsoleto o stringa vuota da una proiezione Markdown vecchia o assente:
        - Se `memories.content_hash` è presente:
          - richiede esattamente una riga in `memories_fts` il cui SHA-256 coincida col digest;
          - solo nei percorsi di scrittura (`allow_disk_recovery=True`), se `memories_fts`
            manca, può rigenerare FTS dalla proiezione Markdown su disco verificandone i byte
            esatti contro `content_hash`; nei percorsi di lettura/export solleva `503 DEGRADED`.
        - Se `memories.content_hash` è vuoto (record legacy pre-Server Mode):
          - richiede la fonte canonica su disco (coerente con `memories_fts` se presente);
            se manca o discorda solleva `503 DEGRADED` senza inventare `''`.
        """
        uid = row["uid"]
        fts_rows = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchall()
        if len(fts_rows) > 1:
            raise ApiError(503, "DEGRADED", f"indice FTS duplicato per {uid}")
        fts = fts_rows[0] if fts_rows else None
        stored_hash = row["content_hash"] or ""
        if stored_hash:
            if fts is not None:
                fts_content = fts["content"] or ""
                if sha256_hex(fts_content.encode("utf-8")) != stored_hash:
                    raise ApiError(503, "DEGRADED", f"contenuto canonico non verificabile per {uid}")
                return fts_content, stored_hash
            if not allow_disk_recovery:
                raise ApiError(503, "DEGRADED", f"contenuto canonico assente o non verificabile per {uid}")
            # R4-02 / R5-01: in scrittura, FTS assente con content_hash noto → verifica i byte esatti su disco
            try:
                fp = resolve_inside(self.brain_dir, _posix_rel(row["filepath"]))
                if not fp.is_file() or fp.is_symlink():
                    raise ApiError(503, "DEGRADED", f"contenuto canonico non verificabile per {uid}")
                disk_content = extract_projection_content(fp.read_bytes())
            except (IntegrityError, OSError, UnicodeDecodeError) as exc:
                raise ApiError(503, "DEGRADED", f"contenuto canonico non verificabile per {uid}") from exc
            if sha256_hex(disk_content.encode("utf-8")) != stored_hash:
                raise ApiError(503, "DEGRADED", f"contenuto canonico non verificabile per {uid}")
            tags_str = " ".join(json.loads(row["tags"] or "[]"))
            conn.execute(
                "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                (uid, row["title"], disk_content, tags_str),
            )
            return disk_content, stored_hash

        # Record legacy con content_hash ancora vuoto: richiede fonte canonica reale su disco
        try:
            fp = resolve_inside(self.brain_dir, _posix_rel(row["filepath"]))
        except IntegrityError as exc:
            raise ApiError(503, "DEGRADED", f"percorso canonico non valido per {uid}") from exc
        if not fp.is_file() or fp.is_symlink():
            raise ApiError(503, "DEGRADED", f"fonte canonica assente per record legacy {uid}")
        try:
            disk_content = extract_projection_content(fp.read_bytes())
        except (OSError, UnicodeDecodeError) as exc:
            raise ApiError(503, "DEGRADED", f"fonte canonica illeggibile per record legacy {uid}") from exc
        if fts is not None and (fts["content"] or "") != disk_content:
            raise ApiError(503, "DEGRADED", f"contenuto FTS e Markdown discordanti per record legacy {uid}")
        if fts is None and allow_disk_recovery:
            tags_str = " ".join(json.loads(row["tags"] or "[]"))
            conn.execute(
                "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                (uid, row["title"], disk_content, tags_str),
            )
        return disk_content, sha256_hex(disk_content.encode("utf-8"))

    def _canonical_contents_map(self, conn: sqlite3.Connection, rows: Iterable[Any]) -> dict[str, str]:
        """Variante batch dell'helper unico di lettura canonica nello snapshot `conn` (R6-01).

        Verifica unicità FTS e corrispondenza `sha256(content) == content_hash` per ogni riga;
        non usa mai fallback `''` né proiezioni Markdown non verificate.
        """
        rows_list = list(rows)
        if not rows_list:
            return {}
        uids = [r["uid"] for r in rows_list]
        fts_by_uid: dict[str, list[str]] = {}
        for i in range(0, len(uids), 500):
            chunk = uids[i:i + 500]
            ph = ",".join("?" for _ in chunk)
            for fr in conn.execute(f"SELECT uid, content FROM memories_fts WHERE uid IN ({ph})", chunk):
                fts_by_uid.setdefault(fr["uid"], []).append(fr["content"] or "")
        out: dict[str, str] = {}
        for r in rows_list:
            uid = r["uid"]
            vals = fts_by_uid.get(uid, [])
            if len(vals) > 1:
                raise ApiError(503, "DEGRADED", f"indice FTS duplicato per {uid}")
            stored_hash = r["content_hash"] or ""
            if stored_hash:
                if len(vals) != 1 or sha256_hex(vals[0].encode("utf-8")) != stored_hash:
                    raise ApiError(503, "DEGRADED", f"contenuto canonico non verificabile per {uid}")
                out[uid] = vals[0]
            else:
                out[uid], _ = self._canonical_content(conn, r, allow_disk_recovery=False)
        return out

    def _canonical_content_for_write(self, conn: sqlite3.Connection, row: Any) -> tuple[str, str]:
        """Recupera contenuto canonico e SHA-256 prima di una mutazione (delega a `_canonical_content`)."""
        return self._canonical_content(conn, row, allow_disk_recovery=True)

    def _finalize_journal_row(self, r: Any) -> None:
        """Porta il disco allo stato del DB per una riga `committed`; solleva IntegrityError
        se lo stato non è verificabile. Idempotente: usata a runtime e in recovery."""
        op = r["op"]
        target = resolve_inside(self.brain_dir, r["target_rel"])
        temp: Path | None = staging_temp(self.brain_dir, r["temp_name"]) if r["temp_name"] else None
        backfill_hash: str | None = None
        with self.store._conn() as conn:
            row = conn.execute("SELECT * FROM memories WHERE uid = ?", (r["uid"],)).fetchone()
            fts_rows = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (r["uid"],)).fetchall()
            shared = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE filepath = ? AND uid != ?",
                (r["target_rel"], r["uid"]),
            ).fetchone()[0]
        if len(fts_rows) > 1:
            raise IntegrityError(f"indice FTS duplicato per {r['uid']}")
        fts = fts_rows[0] if fts_rows else None

        if op == "delete":
            if row is not None:
                raise IntegrityError(f"journal delete committed ma il record esiste ancora: {r['uid']}")
            # Mai cancellare un file che appartiene ancora a un altro record (W11-03).
            if shared == 0 and os.path.lexists(target):
                target.unlink()
                fsync_dir(target.parent)
            self._purge_derived_files()
        elif op in ("create", "patch", "promote"):
            if row is None:
                # L'oggetto è stato cancellato dopo: niente da proiettare.
                if temp is not None:
                    temp.unlink(missing_ok=True)
            else:
                if _posix_rel(row["filepath"]) != r["target_rel"]:
                    raise IntegrityError(f"journal e DB discordano sul percorso di {r['uid']}")
                if row["content_hash"]:
                    if fts is None or sha256_hex((fts["content"] or "").encode("utf-8")) != row["content_hash"]:
                        raise IntegrityError(f"contenuto canonico non verificabile per {r['uid']}")
                    canonical_content = fts["content"] or ""
                else:
                    # R3-01: recupero deterministico di una riga legacy già rimasta `committed`
                    # con content_hash vuoto — ammesso solo se `memories_fts` esiste e la sua
                    # proiezione renderizzata coincide esattamente con `write_journal.file_hash`.
                    if fts is None or not r["file_hash"]:
                        raise IntegrityError(f"contenuto canonico non verificabile per {r['uid']}")
                    canonical_content = fts["content"] or ""
                    candidate_hash = sha256_hex(self._render_projection(row, canonical_content).encode("utf-8"))
                    if candidate_hash != r["file_hash"]:
                        raise IntegrityError(
                            f"contenuto canonico legacy non coincide col file_hash del journal per {r['uid']}"
                        )
                    backfill_hash = sha256_hex(canonical_content.encode("utf-8"))
                expected = self._render_projection(row, canonical_content).encode("utf-8")
                expected_hash = sha256_hex(expected)
                target.parent.mkdir(parents=True, exist_ok=True)
                current = sha256_file(target)
                if op == "create" and current is not None and current != expected_hash:
                    # Mai sovrascrivere la proiezione di un altro record (W11-03).
                    raise IntegrityError(f"collisione di proiezione su {r['target_rel']}")
                if current == expected_hash:
                    pass  # già allineato
                elif temp is not None and sha256_file(temp) == expected_hash:
                    os.replace(temp, target)
                    fsync_dir(target.parent)
                else:
                    # Temporaneo mancante o superato: rigenera la proiezione dal DB canonico.
                    _, regen, _ = self._stage_projection(expected.decode("utf-8"))
                    os.replace(regen, target)
                    fsync_dir(target.parent)
                if temp is not None:
                    temp.unlink(missing_ok=True)
                if sha256_file(target) != expected_hash:
                    raise IntegrityError(f"proiezione non verificata dopo la finalizzazione: {r['uid']}")
        else:
            raise IntegrityError(f"operazione di journal sconosciuta: {op!r}")

        with self.store._write() as conn:
            if backfill_hash is not None:
                conn.execute(
                    "UPDATE memories SET content_hash = ? WHERE uid = ? AND content_hash = ''",
                    (backfill_hash, r["uid"]),
                )
            conn.execute("UPDATE write_journal SET state = 'done' WHERE tx_id = ?", (r["tx_id"],))

    def _finalize_or_close_gate(self, tx_id: str) -> None:
        """Finalizzazione a runtime: se fallisce, chiude il gate E solleva 503 DEGRADED (R3-01, R4-01).

        Copre l'intero percorso post-commit — inclusa la rilettura iniziale della riga di
        journal e gli errori SQLite (`sqlite3.Error`) sull'UPDATE `state = 'done'` —
        così un errore dopo il COMMIT non sfugge mai come HTTP 500 con gate ancora aperto.
        """
        try:
            with self.store._conn() as conn:
                r = conn.execute("SELECT * FROM write_journal WHERE tx_id = ?", (tx_id,)).fetchone()
            if r is None:
                raise IntegrityError(f"riga journal {tx_id} assente dopo commit")
            self._finalize_journal_row(r)
        except (IntegrityError, OSError, sqlite3.Error) as exc:
            self._close_gate(f"finalizzazione journal {tx_id} fallita: {exc}")
            raise ApiError(
                503,
                "DEGRADED",
                f"commit registrato ma proiezione o journal non finalizzati ({tx_id}); gate chiuso",
                extra={"tx_id": tx_id, "committed": True},
            ) from exc

    # ── Bootstrap & Crash Recovery Journal (W22, W11-04) ──────

    def _recover_journal(self) -> None:
        """Riconcilia disco e DB dopo un arresto (W22, W11-04).

        - Righe `committed`: finalizzate dopo aver verificato radice, identità e
          byte; il temporaneo mancante si rigenera dal DB canonico.
        - Righe legacy (percorsi assoluti di `ed9efe6`) o non verificabili: il
          gate resta chiuso, nessun `done` per uno stato indeterminato.
        - Staging: un temporaneo senza riga `committed` appartiene a una
          transazione mai confermata e si rimuove.
        """
        try:
            with self.store._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM write_journal WHERE state NOT IN ('done', 'rolled_back') ORDER BY tx_id"
                ).fetchall()
        except sqlite3.Error as exc:
            self._gate_reasons.append(f"lettura journal di recovery fallita: {exc}")
            return
        live_temps: set[str] = set()
        for r in rows:
            if r["state"] != "committed" or not r["target_rel"]:
                self._gate_reasons.append(
                    f"journal {r['tx_id']} in formato legacy o stato {r['state']!r}: intervento admin"
                )
                if r["temp_name"]:
                    live_temps.add(r["temp_name"])
                continue
            try:
                self._finalize_journal_row(r)
            except (IntegrityError, OSError, sqlite3.Error) as exc:
                self._gate_reasons.append(f"journal {r['tx_id']} non finalizzabile: {exc}")
                if r["temp_name"]:
                    live_temps.add(r["temp_name"])
        sdir = staging_dir(self.brain_dir)
        for f in sdir.iterdir():
            if f.name in live_temps:
                continue
            if is_staging_temp_name(f.name) and f.is_file() and not f.is_symlink():
                f.unlink(missing_ok=True)
            else:
                self._gate_reasons.append(f"file inatteso nello staging: {f.name}")
        fsync_dir(sdir)

    # ── Gate di integrità (W11-02, ADR 0002) ──────────────────

    def _close_gate(self, reason: str) -> None:
        with self._state_lock:
            self._gate_open = False
            if reason not in self._gate_reasons:
                self._gate_reasons.append(reason)
            self._data_watermark += 1
            self._context_cache.clear()
            self._packs.clear()
        try:
            self._persist_gate()
        except Exception:
            pass

    def _persist_gate(self) -> None:
        now = _utcnow()
        with self.store._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('integrity_gate', ?, ?)",
                ("open" if self._gate_open else "closed", now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('integrity_gate_reasons', ?, ?)",
                (json.dumps(self._gate_reasons, ensure_ascii=False), now),
            )

    def integrity_status(self) -> dict[str, Any]:
        with self._state_lock:
            return {"open": self._gate_open, "reasons": list(self._gate_reasons)}

    def _run_integrity_gate(self) -> None:
        """Sequenza §7.3 sul normale entry point: registro più recente → purga → collisioni."""
        self._persist_gate()  # chiuso finché non è provato il contrario (persistente)
        try:
            self._load_and_apply_tombstone_log()
        except TombstoneLogError as exc:
            self._gate_reasons.append(str(exc))
        except (IntegrityError, OSError, sqlite3.Error) as exc:
            self._gate_reasons.append(f"applicazione registro tombstone fallita: {exc}")
        with self.store._conn() as conn:
            for c in conn.execute(
                "SELECT filepath, COUNT(DISTINCT uid) AS n FROM memories "
                "GROUP BY filepath HAVING COUNT(DISTINCT uid) > 1"
            ).fetchall():
                self._gate_reasons.append(
                    f"collisione di proiezione: {c['n']} record condividono {c['filepath']} (W11-03)"
                )
        with self._state_lock:
            self._gate_open = not self._gate_reasons
        self._persist_gate()

    def _load_and_apply_tombstone_log(self) -> int:
        with self.store._conn() as conn:
            st = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM system_state").fetchall()}
            n_tomb = conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0]
        bound_id = st.get("tombstone_log_id", "")
        if not self._tlog.exists():
            if bound_id or n_tomb:
                raise TombstoneLogError(
                    f"registro tombstone mancante ({self.tombstone_log_path}) ma il brain è legato "
                    f"a {bound_id or 'tombstone esistenti'}: restore senza registro autorevole"
                )
            if not self._tombstone_log_init:
                raise TombstoneLogError(
                    f"registro tombstone mancante ({self.tombstone_log_path}): al primo avvio "
                    "serve l'inizializzazione esplicita (--init-tombstone-log)"
                )
            log_id = self._tlog.create()
            with self.store._write() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('tombstone_log_id', ?, ?)",
                    (log_id, _utcnow()),
                )
            return 0

        log_id, events = self._tlog.read()
        if bound_id and bound_id != log_id:
            raise TombstoneLogError(
                f"il registro tombstone {log_id} non è quello a cui il brain è legato ({bound_id})"
            )
        if not bound_id:
            with self.store._write() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('tombstone_log_id', ?, ?)",
                    (log_id, _utcnow()),
                )
        return self._apply_tombstone_events(events)

    def _apply_tombstone_events(self, events: list[dict[str, Any]]) -> int:
        voided = {e["event_id"] for e in events if e["type"] == "void"}
        tombs = [e for e in events if e["type"] == "tombstone" and e["event_id"] not in voided]
        logged_ids = {e["event_id"] for e in tombs}
        with self.store._conn() as conn:
            missing = [
                r["uid"] for r in conn.execute(
                    "SELECT uid, event_id FROM tombstones WHERE event_id != ''"
                ).fetchall()
                if r["event_id"] not in logged_ids
            ]
        if missing:
            raise TombstoneLogError(
                f"il registro tombstone non contiene {len(missing)} tombstone già confermati nel DB: "
                "registro troncato o non autorevole"
            )
        purged = 0
        with self._lock:
            with self.store._write() as conn:
                for t in tombs:
                    conn.execute(
                        "INSERT OR IGNORE INTO tombstones (uid, namespace, deleted_at, reason_code, actor_role, event_id) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (t["uid"], t["namespace"], t["deleted_at"], t["reason_code"], t["actor_role"], t["event_id"]),
                    )
                    row = conn.execute("SELECT * FROM memories WHERE uid = ?", (t["uid"],)).fetchone()
                    if row is not None:
                        self._purge_uid_in_tx(conn, row)
                        self._journal_insert(
                            conn, op="delete", target_rel=_posix_rel(row["filepath"]), uid=row["uid"]
                        )
                        purged += 1
            with self.store._conn() as conn:
                pending = conn.execute(
                    "SELECT * FROM write_journal WHERE state = 'committed' AND op = 'delete' ORDER BY tx_id"
                ).fetchall()
            for r in pending:
                self._finalize_journal_row(r)
            if purged:
                self._purge_derived_files()
            self._context_cache.clear()
            self._packs.clear()
            self._data_watermark += 1
        return purged

    def _purge_uid_in_tx(self, conn: sqlite3.Connection, row: Any) -> None:
        """Propagazione §7.1, unica per DELETE ordinario e purga post-restore."""
        mid, uid = row["id"], row["uid"]
        conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
        conn.execute("DELETE FROM beliefs WHERE memory_id = ?", (mid,))
        conn.execute("DELETE FROM memory_versions WHERE memory_id = ?", (mid,))
        conn.execute("DELETE FROM feedback WHERE memory_uid = ?", (uid,))
        conn.execute("DELETE FROM idempotency_records WHERE object_uid = ?", (uid,))
        for ins in conn.execute("SELECT id, evidence_ids FROM insights").fetchall():
            try:
                ev = json.loads(ins["evidence_ids"] or "[]")
            except json.JSONDecodeError:
                ev = []
            if mid in ev:
                conn.execute("DELETE FROM insights WHERE id = ?", (ins["id"],))

    def _purge_derived_files(self) -> None:
        """Derivati su disco che possono contenere testo di qualunque record (§7.1)."""
        (self.brain_dir / "logs" / "sleep-cache.json").unlink(missing_ok=True)
        graphify_dir = self.brain_dir / "graphify-out"
        if graphify_dir.is_dir() and not graphify_dir.is_symlink():
            shutil.rmtree(graphify_dir)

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
        with self._state_lock:
            self._system_state = "EMERGENCY_STOP"
            self._stop_id = self._stop_id or f"corrupt-{uuid7()}"
        self._context_cache.clear()
        self._packs.clear()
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
        self._force_emergency_stop_corrupt()

    def _sync_fts_if_needed(self) -> None:
        """Verifica e riallinea `memories_fts` e `content_hash` all'avvio (R3-01, R4-02, R5-01, R5-02).

        - Se `memories.content_hash` è già presente:
          - se `memories_fts` contiene esattamente una riga il cui SHA-256 coincide col digest, è sano;
          - se `memories_fts` manca, ha righe duplicate o il suo contenuto discorda da `content_hash`,
            ricostruisce/ripara l'indice dalla proiezione Markdown su disco (byte esatti) SOLO se
            `sha256(disk_content) == content_hash`; altrimenti registra un motivo di chiusura del
            gate (fail-closed) senza aprire su un indice discordante.
        - Per record legacy con `content_hash` vuoto non inventa mai `''` se il file Markdown manca:
          lascia il record senza FTS/hash così ogni mutazione o recovery fallirà fail-closed.
        """
        with self.store._write() as conn:
            pending_uids = {
                r[0] for r in conn.execute(
                    "SELECT uid FROM write_journal WHERE state NOT IN ('done', 'rolled_back') AND uid != ''"
                ).fetchall()
            }
            fts_rows_by_uid: dict[str, list[str]] = {}
            for r in conn.execute("SELECT uid, content FROM memories_fts").fetchall():
                fts_rows_by_uid.setdefault(r["uid"], []).append(r["content"] or "")
            rows = conn.execute("SELECT uid, title, tags, filepath, content_hash FROM memories").fetchall()
            for r in rows:
                uid = r["uid"]
                if uid in pending_uids:
                    continue
                fts_vals = fts_rows_by_uid.get(uid, [])
                has_fts = bool(fts_vals)
                stored_hash = r["content_hash"] or ""
                has_hash = bool(stored_hash)

                if has_hash:
                    if len(fts_vals) == 1 and sha256_hex(fts_vals[0].encode("utf-8")) == stored_hash:
                        continue
                    try:
                        fp = resolve_inside(self.brain_dir, _posix_rel(r["filepath"]))
                    except IntegrityError:
                        self._gate_reasons.append(f"verifica FTS rifiutata: percorso non valido per {uid}")
                        continue
                    if not fp.is_file() or fp.is_symlink():
                        self._gate_reasons.append(f"verifica FTS rifiutata: file canonico assente per {uid}")
                        continue
                    try:
                        disk_content = extract_projection_content(fp.read_bytes())
                    except (OSError, UnicodeDecodeError) as exc:
                        self._gate_reasons.append(f"verifica FTS rifiutata: file illeggibile per {uid} ({exc})")
                        continue
                    disk_hash = sha256_hex(disk_content.encode("utf-8"))
                    if disk_hash != stored_hash:
                        self._gate_reasons.append(
                            f"verifica FTS rifiutata: indice o proiezione su disco discordi da content_hash per {uid}"
                        )
                        continue
                    tags_str = " ".join(json.loads(r["tags"] or "[]"))
                    if has_fts:
                        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
                    conn.execute(
                        "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                        (uid, r["title"], disk_content, tags_str),
                    )
                    continue

                # Record legacy con content_hash ancora vuoto
                try:
                    fp = resolve_inside(self.brain_dir, _posix_rel(r["filepath"]))
                except IntegrityError:
                    continue
                if not fp.is_file() or fp.is_symlink():
                    continue
                try:
                    disk_content = extract_projection_content(fp.read_bytes())
                except (OSError, UnicodeDecodeError):
                    continue
                disk_hash = sha256_hex(disk_content.encode("utf-8"))
                if not has_fts:
                    tags_str = " ".join(json.loads(r["tags"] or "[]"))
                    conn.execute(
                        "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                        (uid, r["title"], disk_content, tags_str),
                    )
                    conn.execute(
                        "UPDATE memories SET content_hash = ? WHERE uid = ? AND content_hash = ''",
                        (disk_hash, uid),
                    )
                elif len(fts_vals) == 1 and fts_vals[0] == disk_content:
                    conn.execute(
                        "UPDATE memories SET content_hash = ? WHERE uid = ? AND content_hash = ''",
                        (disk_hash, uid),
                    )

    # ── Audit Hash-Chain (§5.5, W15) ──────────────────────────

    AUDIT_HASH_FORMAT = 2
    _AUDIT_FIELDS = (
        "id", "timestamp", "actor", "peer_uid_role", "lease_id", "operation",
        "object_uid", "namespaces", "policy_version", "result", "status_code",
        "correlation_id", "request_id", "prev_hash",
    )

    @classmethod
    def audit_canonical_payload(cls, event: dict[str, Any]) -> dict[str, Any]:
        """Payload canonico di un evento (forma documentata in docs/AUDIT_CHAIN.md).

        Formato 2: i campi di `_AUDIT_FIELDS` più `seq` e `hash_format`.
        Formato 1 (righe precedenti): solo `_AUDIT_FIELDS`.
        """
        payload = {k: event[k] for k in cls._AUDIT_FIELDS}
        payload["namespaces"] = list(payload["namespaces"])
        payload["status_code"] = int(payload["status_code"])
        if int(event.get("hash_format", 1)) >= 2:
            payload["seq"] = int(event["seq"])
            payload["hash_format"] = int(event["hash_format"])
        return payload

    @classmethod
    def audit_event_hash(cls, event: dict[str, Any]) -> str:
        """`"sha256:" + hex(SHA-256(prev_hash_utf8 || canonical_json(payload)))`."""
        return "sha256:" + sha256_hex(
            event["prev_hash"].encode("utf-8") + canonical_json(cls.audit_canonical_payload(event))
        )

    @classmethod
    def verify_audit_events(cls, events: list[dict[str, Any]], *, start_seq: int = 1,
                            start_prev: str = GENESIS_HASH) -> tuple[bool, int | None]:
        """Verifica catena, continuità di `seq` e assenza di downgrade di formato."""
        expected_prev, expected_seq, seen_v2 = start_prev, start_seq, False
        for ev in events:
            seq, fmt = int(ev["seq"]), int(ev.get("hash_format", 1))
            if seq != expected_seq or ev["prev_hash"] != expected_prev:
                return False, seq
            if fmt not in (1, 2) or (seen_v2 and fmt < 2):
                return False, seq
            seen_v2 = seen_v2 or fmt >= 2
            if cls.audit_event_hash(ev) != ev["hash"]:
                return False, seq
            expected_prev, expected_seq = ev["hash"], seq + 1
        return True, None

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
        """Scrive un AuditEvent redatto e concatenato via SHA-256 nella transazione `conn`.

        `seq` è assegnato qui (MAX+1 dentro la transazione di scrittura, che è
        serializzata da BEGIN IMMEDIATE) e fa parte dell'hash (W11-12): togliere
        o rinumerare una riga rompe la verifica.
        """
        last = conn.execute(
            "SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = last["hash"] if last else GENESIS_HASH
        seq = (int(last["seq"]) + 1) if last else 1
        event: dict[str, Any] = {
            "seq": seq,
            "hash_format": self.AUDIT_HASH_FORMAT,
            "id": f"aud_{uuid7()}",
            "timestamp": _utcnow(),
            "actor": actor,
            "peer_uid_role": peer_uid_role,
            "lease_id": lease_id,
            "operation": operation,
            "object_uid": object_uid,
            "namespaces": sorted(set(namespaces or [])),
            "policy_version": policy_version,
            "result": result,
            "status_code": int(status_code),
            "correlation_id": correlation_id,
            "request_id": request_id,
            "prev_hash": prev_hash,
        }
        event["hash"] = self.audit_event_hash(event)
        conn.execute(
            """INSERT INTO audit_events (
                seq, hash_format, id, timestamp, actor, peer_uid_role, lease_id, operation,
                object_uid, namespaces, policy_version, result, status_code,
                correlation_id, request_id, prev_hash, hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                seq, event["hash_format"], event["id"], event["timestamp"], actor, peer_uid_role,
                lease_id, operation, object_uid, json.dumps(event["namespaces"]), policy_version,
                result, int(status_code), correlation_id, request_id, prev_hash, event["hash"],
            ),
        )
        return event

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
        """Verifica integrità della catena, continuità di `seq` e formato."""
        with self.store._conn() as conn:
            rows = conn.execute("SELECT * FROM audit_events ORDER BY seq ASC").fetchall()
        events = []
        for r in rows:
            d = dict(r)
            d["namespaces"] = json.loads(d["namespaces"] or "[]")
            events.append(d)
        return self.verify_audit_events(events)

    # ── Stato di sistema, Heartbeat, Revoche, Kill-Switch (§3.3–3.6) ──

    def current_effective_state(self, now_mono: float | None = None) -> str:
        with self._state_lock:
            if self._system_state == "EMERGENCY_STOP":
                return "EMERGENCY_STOP"
            if not self._gate_open:
                return "DEGRADED_INTEGRITY_GATE"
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
        if st.startswith("DEGRADED"):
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
        """Passi 7–9 di §3.2 + precedenza globale EMERGENCY_STOP (§3.5–3.6, R2-05) + doppio controllo §3.4."""
        ts = time.time() if now is None else float(now)
        with self._state_lock:
            st = self.current_effective_state(now_mono=now_mono)
            # 1. EMERGENCY_STOP: precedenza globale su tutto il piano operativo (§3.5, §3.6 p.3)
            if st == "EMERGENCY_STOP":
                raise ApiError(503, "EMERGENCY_STOP_ACTIVE", "sistema in EMERGENCY_STOP")

            # 2. Scadenza temporale in volo (estensione passo 6 su controlli pre-ritorno / streaming)
            if ts >= lease.exp + 30:
                raise AuthError("LEASE_REVOKED", "lease scaduto", 401)

            # 3. Passo 7 (§3.2): epoch monotono (§3.3)
            if lease.epoch < self._min_valid_epoch:
                raise AuthError("LEASE_REVOKED", "epoch del lease superato", 401)

            # 4. Passo 8 (§3.2): revoche esplicite (lease_id, principal, task_id con iat <= revoked_at)
            if lease.jti in self._revoked_leases_ram:
                raise AuthError("LEASE_REVOKED", "lease revocato", 401)
            p_rev = self._revoked_principals_ram.get(lease.sub)
            if p_rev is not None and lease.iat <= p_rev[0]:
                raise AuthError("LEASE_REVOKED", "principal revocato", 401)
            t_rev = self._revoked_tasks_ram.get(lease.task_id)
            if t_rev is not None and lease.iat <= t_rev[0]:
                raise AuthError("LEASE_REVOKED", "task revocato", 401)

            # 5. Passo 9 (§3.2): stato di sistema compatibile con l'operazione (§3.5)
            if st.startswith("DEGRADED"):
                raise ApiError(503, "DEGRADED", f"sistema degradato: {st}")
            if st == "FROZEN" and is_write:
                raise ApiError(503, "FROZEN", "sistema in sola lettura (FROZEN)")

    # ── Piano di controllo (W11-05/06/07/14) ──────────────────
    #
    # Il comando arriva già estratto dai claim firmati (auth.extract_signed_command).
    # Regola comune: ciò che restringe entra in RAM per primo, sotto `_state_lock`,
    # e vale subito per ogni richiesta e per la guardia pre-commit degli
    # scrittori; il 200 arriva solo dopo il COMMIT. Ciò che allenta (resume,
    # heartbeat che riapre il piano) entra in RAM solo dopo il COMMIT.

    @staticmethod
    def _parse_instant(value: Any, field: str) -> int:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
        if isinstance(value, str) and value:
            try:
                return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
            except ValueError:
                pass
        raise ApiError(400, "INVALID_PAYLOAD", f"{field} non è un istante valido")

    @staticmethod
    def _upsert_revocation(conn: sqlite3.Connection, kind: str, target: str, rev_at: int, exp_at: int, reason: str) -> None:
        """W11-06: fusione monotona su disco, identica a quella in RAM.

        Consegne duplicate o fuori ordine non possono mai indebolire una
        revoca: cutoff e scadenza restano il massimo visto.
        """
        conn.execute(
            "INSERT INTO revoked_leases (kind, target, revoked_at, expires_at, reason) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(kind, target) DO UPDATE SET "
            "revoked_at = MAX(revoked_leases.revoked_at, excluded.revoked_at), "
            "expires_at = MAX(revoked_leases.expires_at, excluded.expires_at), "
            "reason = CASE WHEN excluded.revoked_at >= revoked_leases.revoked_at "
            "THEN excluded.reason ELSE revoked_leases.reason END",
            (kind, target, rev_at, exp_at, reason),
        )

    @staticmethod
    def _persist_epoch_monotone(conn: sqlite3.Connection, epoch: int, now_iso: str) -> int:
        row = conn.execute("SELECT value FROM system_state WHERE key = 'min_valid_epoch'").fetchone()
        try:
            cur = int(row["value"]) if row else 0
        except (TypeError, ValueError):
            cur = 0
        eff = max(cur, int(epoch))
        conn.execute(
            "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('min_valid_epoch', ?, ?)",
            (str(eff), now_iso),
        )
        return eff

    def _merge_revocations_ram(
        self,
        leases: list[tuple[str, int]],
        principals: list[tuple[str, int, int]],
        tasks: list[tuple[str, int, int]],
    ) -> None:
        for lid, exp_at in leases:
            self._revoked_leases_ram[lid] = max(exp_at, self._revoked_leases_ram.get(lid, 0))
        for table, entries in ((self._revoked_principals_ram, principals), (self._revoked_tasks_ram, tasks)):
            for target, rev_at, exp_at in entries:
                prev = table.get(target)
                table[target] = (max(rev_at, prev[0]), max(exp_at, prev[1])) if prev else (rev_at, exp_at)

    def apply_revocations(
        self,
        payload: dict[str, Any],
        *,
        actor: str,
        peer_uid_role: str,
        request_id: str = "",
        revoked_at: int | None = None,
    ) -> dict[str, Any]:
        """Applica le 4 forme restrittive di revoca in RAM (subito) e SQLite (§3.3, R2-04).

        Il payload ammette SOLO `lease_ids`, `principals`, `task_ids`, `min_valid_epoch`.
        Il cutoff `revoked_at` viene dall'`iat` firmato del JWS (passato come argomento
        keyword-only dagli handler HTTP).
        """
        allowed_keys = {"lease_ids", "principals", "task_ids", "min_valid_epoch"}
        extra_keys = set(payload.keys()) - allowed_keys
        if extra_keys:
            raise ApiError(400, "INVALID_PAYLOAD", f"campi revoca non ammessi: {sorted(extra_keys)}")

        lease_ids = payload.get("lease_ids") or []
        principals = payload.get("principals") or []
        task_ids = payload.get("task_ids") or []
        new_epoch = payload.get("min_valid_epoch")
        if not all(isinstance(x, list) for x in (lease_ids, principals, task_ids)):
            raise ApiError(400, "INVALID_PAYLOAD", "lease_ids, principals e task_ids devono essere liste")

        eff_revoked_at = int(time.time()) if revoked_at is None else int(revoked_at)

        if new_epoch is not None:
            if not isinstance(new_epoch, int) or isinstance(new_epoch, bool) or new_epoch < 0:
                raise ApiError(400, "INVALID_PAYLOAD", "min_valid_epoch deve essere intero >= 0")

        # §3.3: lease_id fino a exp + 30 s. Il lease può avere iat fino a +30 s
        # di skew, quindi exp ≤ revoked_at + 30 + 900, accettato fino a +30.
        lease_entries: list[tuple[str, int]] = []
        for lid in lease_ids:
            if not isinstance(lid, str) or not lid:
                raise ApiError(400, "INVALID_PAYLOAD", "lease_id non valido")
            lease_entries.append((lid, eff_revoked_at + 30 + 900 + 30))
        principal_entries: list[tuple[str, int, int]] = []
        for entry in principals:
            if not isinstance(entry, str) or not entry:
                raise ApiError(400, "INVALID_PAYLOAD", "principal deve essere una stringa non vuota")
            principal_entries.append((entry, eff_revoked_at, eff_revoked_at + 900 + 30))
        task_entries: list[tuple[str, int, int]] = []
        for tid in task_ids:
            if not isinstance(tid, str) or not tid:
                raise ApiError(400, "INVALID_PAYLOAD", "task_id non valido")
            task_entries.append((tid, eff_revoked_at, eff_revoked_at + 900 + 30))
        if not lease_entries and not principal_entries and not task_entries and new_epoch is None:
            raise ApiError(400, "INVALID_PAYLOAD", "revoca senza alcuna forma restrittiva")

        with self._control_lock:
            with self._state_lock:
                if new_epoch is not None and new_epoch < self._min_valid_epoch:
                    raise ApiError(409, "EPOCH_REGRESSION", "min_valid_epoch non può decrescere")
                self._merge_revocations_ram(lease_entries, principal_entries, task_entries)
                if new_epoch is not None and new_epoch > self._min_valid_epoch:
                    self._min_valid_epoch = new_epoch
                ram_epoch = self._min_valid_epoch
            self._context_cache.clear()

            now_iso = _utcnow()
            with self.store._write() as conn:
                for lid, exp_at in lease_entries:
                    self._upsert_revocation(conn, "lease", lid, eff_revoked_at, exp_at, "")
                for sub, rev_at, exp_at in principal_entries:
                    self._upsert_revocation(conn, "principal", sub, rev_at, exp_at, "")
                for tid, rev_at, exp_at in task_entries:
                    self._upsert_revocation(conn, "task", tid, rev_at, exp_at, "")
                if new_epoch is not None:
                    self._persist_epoch_monotone(conn, ram_epoch, now_iso)
                self._append_audit_in_tx(
                    conn,
                    actor=actor,
                    peer_uid_role=peer_uid_role,
                    operation="POST /v1/internal/revocations",
                    result="allow",
                    status_code=200,
                    request_id=request_id,
                )
            with self._state_lock:
                return {
                    "revoked_leases": len(lease_entries),
                    "revoked_principals": len(principal_entries),
                    "revoked_tasks": len(task_entries),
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
        extra = set(payload) - {"seq", "issued_at", "state", "min_valid_epoch", "policy_version"}
        if extra:
            raise ApiError(400, "INVALID_PAYLOAD", f"campi heartbeat non ammessi: {sorted(extra)}")
        seq = payload.get("seq")
        state = payload.get("state")
        min_epoch = payload.get("min_valid_epoch")
        pol_ver = payload.get("policy_version")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            raise ApiError(400, "INVALID_PAYLOAD", "seq heartbeat non valido")
        if state not in _VALID_SUPERVISOR_STATES:
            raise ApiError(400, "INVALID_PAYLOAD", f"state heartbeat non valido: {state!r}")
        if not isinstance(min_epoch, int) or isinstance(min_epoch, bool) or min_epoch < 0:
            raise ApiError(400, "INVALID_PAYLOAD", "min_valid_epoch non valido")
        if not isinstance(pol_ver, str) or not pol_ver.strip():
            raise ApiError(400, "INVALID_PAYLOAD", "policy_version obbligatoria")

        with self._control_lock:
            with self._state_lock:
                if seq <= self._last_heartbeat_seq:
                    raise ApiError(409, "STALE_HEARTBEAT", "seq heartbeat non strettamente crescente")
                # Un heartbeat NON può mai uscire da EMERGENCY_STOP senza resume esplicito (§3.6)
                target_state = "EMERGENCY_STOP" if self._system_state == "EMERGENCY_STOP" else state
                raised = min_epoch > self._min_valid_epoch
                if raised:
                    self._min_valid_epoch = min_epoch
                if target_state in ("FROZEN", "EMERGENCY_STOP"):
                    self._system_state = target_state  # restrittivo: subito
                eff_epoch = self._min_valid_epoch
            if raised:
                self._context_cache.clear()

            now_iso = _utcnow()
            with self.store._write() as conn:
                for k, v in (
                    ("last_heartbeat_seq", str(seq)),
                    ("last_heartbeat_at", now_iso),
                    ("policy_version", pol_ver),
                    ("state", target_state),
                ):
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                        (k, v, now_iso),
                    )
                self._persist_epoch_monotone(conn, eff_epoch, now_iso)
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

            with self._state_lock:
                self._last_heartbeat_seq = seq
                self._last_heartbeat_mono = time.monotonic() if now_mono is None else now_mono
                self._policy_version = pol_ver
                if self._system_state != "EMERGENCY_STOP":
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
        """§3.6: STOP in RAM subito, persistito prima del 200, idempotente per `stop_id` (W11-07)."""
        stop_id = payload.get("stop_id")
        if not isinstance(stop_id, str) or not stop_id.strip() or len(stop_id) > 200:
            raise ApiError(400, "INVALID_PAYLOAD", "stop_id obbligatorio")
        stop_id = stop_id.strip()

        with self._control_lock:
            with self.store._conn() as conn:
                prior = conn.execute(
                    "SELECT stop_id, min_valid_epoch, resumed_at FROM emergency_stops WHERE stop_id = ?",
                    (stop_id,),
                ).fetchone()
            if prior is not None:
                # Replay: esito persistito, nessun effetto su epoch, stato o stop attivo.
                # Uno stop già ripreso non si riattiva (altrimenti un vecchio token
                # firmato, accettato anche scaduto, bloccherebbe il sistema per sempre).
                with self.store._write() as conn:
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
                out = {
                    "state": "EMERGENCY_STOP",
                    "stop_id": stop_id,
                    "min_valid_epoch": int(prior["min_valid_epoch"]),
                    "replayed": True,
                }
                if prior["resumed_at"]:
                    out["resumed_at"] = prior["resumed_at"]
                return out

            with self._state_lock:
                new_epoch = self._min_valid_epoch + 1
                self._system_state = "EMERGENCY_STOP"
                self._stop_id = stop_id
                self._min_valid_epoch = new_epoch
            self._context_cache.clear()
            self._packs.clear()

            now_iso = _utcnow()
            with self.store._write() as conn:
                conn.execute(
                    "INSERT INTO emergency_stops (stop_id, min_valid_epoch, created_at, resumed_at) "
                    "VALUES (?, ?, ?, NULL)",
                    (stop_id, new_epoch, now_iso),
                )
                for k, v in (("state", "EMERGENCY_STOP"), ("stop_id", stop_id)):
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
                        (k, v, now_iso),
                    )
                self._persist_epoch_monotone(conn, new_epoch, now_iso)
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

        with self._control_lock:
            with self._state_lock:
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
                conn.execute(
                    "UPDATE emergency_stops SET resumed_at = ? WHERE stop_id = ? AND resumed_at IS NULL",
                    (now_iso, stop_id),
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
            with self._state_lock:
                # Uno STOP forzato (keyring, stato corrotto) arrivato nel frattempo vince.
                if self._stop_id == stop_id:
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
        # §5.3 (W11-11): ri-autorizza la risposta salvata con il lease corrente
        # sullo stato ATTUALE dell'oggetto (etichetta alzata, cancellazione,
        # cambio di namespace), non sull'etichetta registrata al primo invio.
        grants_by_ns = {g.namespace: g for g in lease.grants}
        obj = row["object_uid"]
        if obj:
            if self._fetch_visible_memory_row(conn, obj, lease, required_cap="read") is None:
                desk = conn.execute(
                    "SELECT namespace, sensitivity FROM desk_meta WHERE uid = ?", (obj,)
                ).fetchone()
                g = grants_by_ns.get(desk["namespace"]) if desk is not None else None
                if g is None or not g.allows("read", desk["sensitivity"]):
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
        else:
            g = grants_by_ns.get(row["namespace"])
            if g is None or not g.allows("read", row["sensitivity"]):
                raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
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

        audit = self._lease_audit(lease, peer_uid_role=peer_uid_role, operation="POST /v1/memories",
                                  request_id=request_id, namespaces=[ns])
        with self._lock:
            with self._write_tx(lease=lease, audit=audit) as (conn, hooks):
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
                # W11-03: l'UID intero nel nome (le prime 8 cifre di un UUIDv7 sono
                # il timestamp e collidono a parità di titolo nello stesso istante).
                target = proj_dir / f"{slug}-{uid}.md"
                rel_path = target.relative_to(self.brain_dir).as_posix()
                if os.path.lexists(target):
                    raise ApiError(503, "DEGRADED", "collisione di proiezione inattesa")
                proj_fields = {
                    "title": title, "project": project, "namespace": ns, "uid": uid,
                    "kind": kind, "sensitivity": eff_sens, "status": eff_status,
                    "origin": eff_origin, "source_trust": source_trust, "tags": tags,
                    "category": category, "created_at": now, "updated_at": now,
                    "disputes_uid": disputes_uid,
                }
                # W11-04: il temporaneo sta nello staging privato, con fsync; se il
                # commit non avviene, all'avvio non ha una riga di journal e sparisce.
                temp_name, temp, file_hash = self._stage_projection(
                    self._render_projection(proj_fields, content)
                )
                hooks.undo.append(lambda: temp.unlink(missing_ok=True))
                try:
                    conn.execute(
                        """INSERT INTO memories (
                            title, slug, project, tags, category, filepath,
                            created_at, updated_at, uid, namespace, kind, origin,
                            source_trust, source_ref, source_hash, sensitivity,
                            status, revision, quarantine, valid_from, valid_to,
                            retention_until, owner, content_hash, disputes_uid
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            title, slug, project, json.dumps(tags), category, rel_path,
                            now, now, uid, ns, kind, eff_origin, source_trust,
                            source_ref, source_hash, eff_sens, eff_status,
                            1 if quarantined else 0, valid_from, valid_to,
                            retention_until, lease.sub, content_hash, disputes_uid,
                        ),
                    )
                    tx_id = self._journal_insert(
                        conn, op="create", target_rel=rel_path, uid=uid,
                        temp_name=temp_name, file_hash=file_hash,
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
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise

            # Dopo il COMMIT: proiezione verificata (se crash prima, la recovery la completa).
            self._finalize_or_close_gate(tx_id)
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
        """GET /v1/memories/{uid} (§5.2 anti-oracle 404, trust='untrusted_data', D1 canonico)."""
        with self._read_snapshot() as conn:
            row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="read")
            if row is not None:
                content, _ = self._canonical_content(conn, row)
        if row is None:
            self.record_audit(
                actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                operation="GET /v1/memories/{uid}", object_uid=uid,
                policy_version=lease.policy_version, result="deny", status_code=404,
                correlation_id=lease.correlation_id, request_id=request_id,
            )
            raise ApiError(404, "NOT_FOUND", "risorsa non trovata")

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

        audit = self._lease_audit(lease, peer_uid_role=peer_uid_role, operation="PATCH /v1/memories/{uid}",
                                  request_id=request_id, object_uid=uid)
        with self._lock:
            with self._write_tx(lease=lease, audit=audit) as (conn, hooks):
                # Ordine §5.2: visibilità (404 anti-oracle) PRIMA di expected_revision (409)
                row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="write")
                if row is None:
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                audit["namespaces"] = [row["namespace"]]

                by_ns = {g.namespace: g for g in lease.grants}
                grant = by_ns[row["namespace"]]

                # §4.3: non si può sovrascrivere record verified fuori da task/* / agent/<self>
                if row["status"] == "verified" and not (
                    row["namespace"].startswith("task/")
                    or row["namespace"].startswith("agent/")
                ):
                    raise ApiError(403, "ACL_DENIED", "record verified non modificabile dal piano operativo")

                # §4.2.3 (W11-11): stessa regola della creazione. Il nuovo contenuto
                # è scritto con questo grant: l'etichetta non scende sotto il suo
                # max_sensitivity, né sotto quella attuale del record.
                try:
                    eff_sens = effective_label(grant, payload.get("sensitivity"), current=row["sensitivity"])
                except ValueError as exc:
                    raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc
                except PermissionError as exc:
                    raise ApiError(403, "ACL_DENIED", str(exc)) from exc

                # Precondizione OCC (§5.2)
                if row["revision"] != exp_rev:
                    extra = {"current_revision": row["revision"]} if grant.allows("read", row["sensitivity"]) else {}
                    raise ApiError(409, "REVISION_CONFLICT", "expected_revision non corrisponde", extra=extra)

                now = _utcnow()
                new_rev = row["revision"] + 1
                new_tags = payload.get("tags") if payload.get("tags") is not None else json.loads(row["tags"] or "[]")
                old_content, _ = self._canonical_content_for_write(conn, row)
                eff_content = old_content if new_content is None else new_content
                quarantined = bool(row["quarantine"]) or is_suspicious_poisoning(eff_content)

                if new_content is not None:
                    conn.execute(
                        "INSERT INTO memory_versions (memory_id, content, replaced_at, sensitivity) VALUES (?, ?, ?, ?)",
                        (row["id"], self._render_projection(row, old_content), now, row["sensitivity"]),
                    )

                new_fields = dict(row)
                new_fields.update(tags=new_tags, sensitivity=eff_sens, updated_at=now)
                temp_name, temp, file_hash = self._stage_projection(
                    self._render_projection(new_fields, eff_content)
                )
                hooks.undo.append(lambda: temp.unlink(missing_ok=True))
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
                tx_id = self._journal_insert(
                    conn, op="patch", target_rel=_posix_rel(row["filepath"]), uid=uid,
                    temp_name=temp_name, file_hash=file_hash,
                )
                self._append_audit_in_tx(
                    conn,
                    actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
                    operation="PATCH /v1/memories/{uid}", object_uid=uid,
                    namespaces=[row["namespace"]], policy_version=lease.policy_version,
                    result="allow", status_code=200,
                    correlation_id=lease.correlation_id, request_id=request_id,
                )

            self._finalize_or_close_gate(tx_id)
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
        audit = {
            "actor": actor, "peer_uid_role": peer_uid_role,
            "lease_id": lease.jti if lease else "",
            "operation": "DELETE /v1/memories/{uid}", "object_uid": uid,
            "policy_version": lease.policy_version if lease else "",
            "correlation_id": lease.correlation_id if lease else "",
            "request_id": request_id,
        }
        with self._lock:
            with self._write_tx(lease=None if is_admin else lease, audit=audit) as (conn, hooks):
                if is_admin:
                    if conn.execute("SELECT 1 FROM tombstones WHERE uid = ?", (uid,)).fetchone():
                        raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                    row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
                else:
                    assert lease is not None
                    row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="delete")

                if row is None:
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                audit["namespaces"] = [row["namespace"]]

                if not is_admin:
                    assert lease is not None
                    grant = {g.namespace: g for g in lease.grants}[row["namespace"]]
                    if not can_delete_operational(
                        grant, record_namespace=row["namespace"], record_status=row["status"]
                    ):
                        raise ApiError(403, "ACL_DENIED", "cancellazione vietata sul piano operativo")

                now = _utcnow()
                actor_role = "admin" if is_admin else "agent"
                # Tombstone minimo (§7.2): NESSUN contenuto, NESSUN hash del contenuto
                tomb = {
                    "uid": uid,
                    "namespace": row["namespace"],
                    "deleted_at": now,
                    "reason_code": reason_code,
                    "actor_role": actor_role,
                }
                event_id = f"tev_{uuid7()}"
                # Propagazione completa (§7.1), stessa funzione della purga post-restore
                self._purge_uid_in_tx(conn, row)
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones (uid, namespace, deleted_at, reason_code, actor_role, event_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (uid, row["namespace"], now, reason_code, actor_role, event_id),
                )
                tx_id = self._journal_insert(
                    conn, op="delete", target_rel=_posix_rel(row["filepath"]), uid=uid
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
                # W11-01 / ADR 0002: il registro esterno è write-ahead. L'evento è
                # durevole PRIMA del COMMIT; se il commit non avviene senza crash,
                # un `void` lo annulla. Se il processo muore in mezzo, il gate
                # all'avvio completa la cancellazione autorizzata.
                hooks.before_commit.append(
                    lambda: self._append_tombstone_event(
                        {"type": "tombstone", "event_id": event_id, **tomb}, hooks
                    )
                )

            # Post-commit: file e derivati su disco (ripetibile dalla recovery)
            self._finalize_or_close_gate(tx_id)
            self._data_watermark += 1
            self._context_cache.clear()
            self._packs.clear()
            return {
                "request_id": request_id,
                "correlation_id": lease.correlation_id if lease else "",
                "warnings": [],
                "data": {"uid": uid, "status": "deleted", "tombstone": tomb},
            }

    def _append_tombstone_event(self, event: dict[str, Any], hooks: "_TxHooks") -> None:
        """Append durevole dell'evento prima del COMMIT; registra il `void` compensativo."""
        try:
            self._tlog.append(event)
        except OSError as exc:
            raise ApiError(503, "DEGRADED", "registro tombstone esterno non scrivibile") from exc
        hooks.undo.append(lambda: self._tlog.append({"type": "void", "event_id": event["event_id"]}))

    def apply_tombstone_log(self) -> int:
        """§7.3 (W09/W30): rilegge il registro autorevole e purga ogni `uid` presente.

        Il normale avvio lo fa già dentro il gate di integrità; questa chiamata è
        idempotente e utile all'admin dopo un restore a caldo.
        """
        try:
            return self._load_and_apply_tombstone_log()
        except IntegrityError as exc:
            self._close_gate(str(exc))
            raise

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

    # ── Ranking delimitato dallo scope (W11-10) ───────────────

    @contextmanager
    def _read_snapshot(self):
        """Una transazione di sola lettura: in WAL tutte le letture vedono lo stesso snapshot."""
        conn = self.store._conn()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()

    @staticmethod
    def _fts_matching(conn: sqlite3.Connection, fts_q: str, uids: list[str]) -> set[str]:
        """Solo filtro di match, ristretto ai candidati: l'appartenenza di un documento
        al risultato di MATCH non dipende dagli altri documenti dell'indice."""
        out: set[str] = set()
        for i in range(0, len(uids), 500):
            chunk = uids[i:i + 500]
            ph = ",".join("?" for _ in chunk)
            try:
                rows = conn.execute(
                    f"SELECT uid FROM memories_fts WHERE memories_fts MATCH ? AND uid IN ({ph})",
                    [fts_q, *chunk],
                ).fetchall()
            except sqlite3.OperationalError:
                return set()
            out.update(r["uid"] for r in rows)
        return out

    _TOKEN_RE = re.compile(r"\w+", re.UNICODE)

    @classmethod
    def _bm25_in_scope(
        cls, docs: dict[str, str], terms: list[str], *, k1: float = 1.2, b: float = 0.75
    ) -> dict[str, float]:
        """BM25 con statistiche (N, df, lunghezza media) dei SOLI documenti autorizzati.

        L'indice FTS globale calcola IDF e lunghezza media su tutto il brain:
        un documento fuori scope cambierebbe l'ordine di quelli in scope (W11-10).
        """
        if not docs or not terms:
            return {}
        toks = {uid: [t.lower() for t in cls._TOKEN_RE.findall(text)] for uid, text in docs.items()}
        n = len(toks)
        avgdl = (sum(len(v) for v in toks.values()) / n) or 1.0
        df = {t: sum(1 for v in toks.values() if t in v) for t in terms}
        scores: dict[str, float] = {}
        for uid, words in toks.items():
            dl = len(words) or 1
            sc = 0.0
            for t in terms:
                tf = words.count(t)
                if not tf:
                    continue
                idf = math.log(1.0 + (n - df[t] + 0.5) / (df[t] + 0.5))
                sc += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))
            scores[uid] = sc
        return scores

    def _rank_in_scope(
        self,
        conn: sqlite3.Connection,
        eff_scope: dict[str, Grant],
        query: str,
        *,
        kinds: list[str] | None = None,
        statuses: list[str] | None = None,
        valid_at: str | None = None,
    ) -> list[tuple[float, Any, str]]:
        """Candidati autorizzati → (rrf, riga, contenuto) ordinati. Tutto dentro `conn`."""
        candidates = self._query_in_scope_candidates(
            conn, eff_scope, kinds=kinds, statuses=statuses, valid_at=valid_at
        )
        if not candidates:
            return []
        uids = [r["uid"] for r in candidates]
        contents = self._canonical_contents_map(conn, candidates)

        fts_ranks: dict[str, int] = {}
        tokens = [t for t in query.replace('"', " ").split() if len(t) >= 2][:12]
        if tokens:
            matched = self._fts_matching(conn, " OR ".join(f'"{t}"' for t in tokens), uids)
            if matched:
                terms = [t.lower() for t in self._TOKEN_RE.findall(" ".join(tokens))]
                bm = self._bm25_in_scope(
                    {r["uid"]: f"{r['title']} {contents[r['uid']]}" for r in candidates if r["uid"] in matched},
                    terms,
                )
                order = sorted(matched, key=lambda u: (-bm.get(u, 0.0), u))
                fts_ranks = {u: i + 1 for i, u in enumerate(order)}

        q_emb = embed_text(query) if _FASTEMBED_AVAILABLE else None
        sem_pairs: list[tuple[float, str]] = []
        if q_emb is not None:
            for r in candidates:
                emb = r["embedding"]
                if emb is not None:
                    vec = np.frombuffer(emb, dtype=np.float32)
                else:
                    vec = embed_text(f"{r['title']}. {contents[r['uid']][:1000]}")
                if vec is not None:
                    sem_pairs.append((cosine_similarity(q_emb, vec), r["uid"]))
        sem_pairs.sort(key=lambda x: (-x[0], x[1]))
        sem_ranks = {uid: i + 1 for i, (sc, uid) in enumerate(sem_pairs) if sc >= 0.15}

        q_low = query.lower()
        scored: list[tuple[float, Any, str]] = []
        for r in candidates:
            uid = r["uid"]
            body = contents[uid]
            rrf = 0.0
            if uid in fts_ranks:
                rrf += 1.0 / (60.0 + fts_ranks[uid])
            if uid in sem_ranks:
                rrf += 1.0 / (60.0 + sem_ranks[uid])
            if rrf == 0.0:
                hay = f"{r['title']} {body}".lower()
                if any(tok in hay for tok in q_low.split() if len(tok) >= 2):
                    rrf = 0.005
            if rrf > 0.0:
                scored.append((rrf, r, body))
        scored.sort(key=lambda x: (-x[0], x[1]["uid"]))
        return scored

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
        """POST /v1/search: scope → match e ranking sui soli candidati autorizzati, ZERO score grezzi (§5.2)."""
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

        with self._read_snapshot() as conn:
            scored = self._rank_in_scope(
                conn, eff_scope, query, kinds=kinds, statuses=statuses, valid_at=valid_at
            )

        page = scored[cursor: cursor + limit]
        total_in_scope = len(scored)

        # Bucket di rilevanza calcolato SOLO sui record in-scope (zero score grezzi §5.2)
        max_rrf = scored[0][0] if scored else 1.0
        entries = []
        for rrf, r, body in page:
            ratio = rrf / max_rrf if max_rrf > 0 else 0.0
            bucket = "high" if ratio >= 0.75 else ("medium" if ratio >= 0.4 else "low")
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
                "excerpt": escape_data_delimiters(body[:300]),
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

        entries = []
        citations = []
        omissions = []
        seen_hashes: set[str] = set()
        used_tokens = 0
        handoff_obj = None

        # W11-10: ranking, record e handoff dalla stessa transazione di lettura.
        # Ogni riga usata è una di quelle che il filtro di scope ha restituito in
        # questo snapshot: nessuna seconda lettura per UID senza ricontrollo.
        with self._read_snapshot() as conn:
            ranked = self._rank_in_scope(conn, eff_scope, query, valid_at=valid_at)[:50]
            for _rrf, row, body in ranked:
                if row["status"] in ("superseded", "expired"):
                    omissions.append({"uid": row["uid"], "reason": row["status"]})
                    continue
                chash = row["content_hash"] or sha256_hex(body.encode("utf-8"))
                if chash in seen_hashes:
                    omissions.append({"uid": row["uid"], "reason": "deduplicated"})
                    continue
                seen_hashes.add(chash)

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

            if include_handoff and eff_scope:
                # Solo desk leggibili col grant del loro namespace, scelti dopo il filtro
                for dm in conn.execute(
                    f"SELECT * FROM desk_meta WHERE namespace IN ({','.join('?' for _ in eff_scope)}) "
                    "AND state != 'done' ORDER BY revision DESC",
                    list(eff_scope.keys()),
                ).fetchall():
                    if not eff_scope[dm["namespace"]].allows("read", dm["sensitivity"]):
                        continue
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
                    break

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

        self.record_audit(
            actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
            operation="POST /v1/context", object_uid=pack_id,
            namespaces=list(eff_scope.keys()), policy_version=lease.policy_version,
            result="allow", status_code=200,
            correlation_id=lease.correlation_id, request_id=request_id,
        )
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

        audit = self._lease_audit(lease, peer_uid_role=peer_uid_role, operation="POST /v1/handoffs",
                                  request_id=request_id, namespaces=[ns])
        with self._lock:
            with self._write_tx(lease=lease, audit=audit) as (conn, _hooks):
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
                    # W11-11: visibilità del desk PRIMA del CAS (§5.2: 404 prima di 409).
                    # Un desk di un altro namespace che mappa sullo stesso progetto, o
                    # con etichetta oltre il grant, per questo lease non esiste.
                    if existing["namespace"] != ns or not (
                        grant.allows("write", existing["sensitivity"])
                        or grant.allows("propose", existing["sensitivity"])
                    ):
                        raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                    if exp_rev is None or existing["revision"] != exp_rev:
                        raise ApiError(
                            409, "REVISION_CONFLICT", "expected_revision handoff non corrisponde",
                            extra={"current_revision": existing["revision"]},
                        )
                    new_rev = existing["revision"] + 1
                    uid = existing["uid"]
                    desk_label = effective_label(grant, None, current=existing["sensitivity"])
                    conn.execute(
                        """UPDATE desk_meta
                           SET revision = ?, task_id = ?, from_runtime = ?, recipient = ?,
                               state = ?, artifact_refs = ?, limits = ?, sensitivity = ?
                           WHERE project = ? AND slug = ?""",
                        (
                            new_rev, str(payload.get("task_id") or lease.task_id),
                            from_runtime, recipient, outcome or state,
                            json.dumps(artifact_refs), json.dumps(limits), desk_label, project, slug,
                        ),
                    )
                    conn.execute(
                        "UPDATE desks SET status = ?, updated_at = ? WHERE project = ? AND slug = ?",
                        (outcome or "open", now, project, slug),
                    )
                    status_code = 200
                else:
                    if exp_rev is not None and exp_rev != 0:
                        # Inesistente e invisibile sono indistinguibili (§5.2 anti-oracle)
                        raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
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
                            effective_label(grant, None),
                        ),
                    )
                    desk_label = effective_label(grant, None)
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
                        ns, desk_label, uid, int(time.time()) + IDEMPOTENCY_TTL_SECONDS,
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

        audit = self._lease_audit(lease, peer_uid_role=peer_uid_role, operation="POST /v1/feedback",
                                  request_id=request_id, object_uid=mem_uid)
        with self._lock:
            with self._write_tx(lease=lease, audit=audit) as (conn, _hooks):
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

    def _scoped_graph(self, eff_scope: dict[str, Grant], anchor_uid: str | None, lease: LeaseClaims):
        """Grafo costruito SOLO con i nodi autorizzati (W11-10), in un solo snapshot.

        Ritorna (grafo, righe visibili per id, riga ancora o None). Le decisioni
        legacy non hanno namespace e non entrano.
        """
        with self._read_snapshot() as conn:
            anchor = None
            if anchor_uid is not None:
                anchor = self._fetch_visible_memory_row(conn, anchor_uid, lease, required_cap="read")
                if anchor is None:
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
            visible_rows = self._query_in_scope_candidates(conn, eff_scope)
            contents = self._canonical_contents_map(conn, visible_rows)
            visible_ids = {r["id"] for r in visible_rows}
            supersessions = [
                (r["memory_id"], r["superseded_by"])
                for r in conn.execute(
                    "SELECT memory_id, superseded_by FROM beliefs WHERE superseded_by IS NOT NULL"
                ).fetchall()
                if r["memory_id"] in visible_ids and r["superseded_by"] in visible_ids
            ]

        class _ScopedSource:
            def get_memories_for_embedding(self, _project=None):
                return [
                    {
                        "id": r["id"], "title": r["title"], "tags": json.loads(r["tags"] or "[]"),
                        "category": r["category"], "content": contents[r["uid"]],
                        "filepath": r["filepath"], "embedding": r["embedding"],
                    }
                    for r in visible_rows
                ]

            def get_decisions_for_embedding(self, _project=None):
                return []

            def list_supersessions(self):
                return supersessions

        from wadachi.graph import MemoryGraph

        return MemoryGraph(_ScopedSource()).build(), {r["id"]: r for r in visible_rows}, anchor

    def scoped_related(self, lease: LeaseClaims, uid: str, limit: int = 5) -> list[dict[str, Any]]:
        """§4.4.3 (W23, W11-10): grafo costruito SOLO con i nodi autorizzati, poi il limite.

        Il grafo globale sceglie i vicini semantici (kNN) fra tutti i nodi del
        brain: nodi fuori scope occuperebbero posti e cambierebbero gli archi fra
        nodi in scope. Qui nodi, archi e limite vedono solo lo scope del lease.
        """
        eff_scope = intersect_scope(lease.grants, None, required_capability="read")
        g, visible_by_id, anchor = self._scoped_graph(eff_scope, uid, lease)
        if anchor["id"] not in visible_by_id:
            return []
        out = []
        for item in g.related(anchor["id"], limit=limit):
            r = visible_by_id.get(item.get("id"))
            if r is None:  # difesa in profondità: il grafo contiene solo nodi visibili
                continue
            out.append({
                "uid": r["uid"],
                "namespace": r["namespace"],
                "title": escape_data_delimiters(r["title"]),
                "rel": item["rel"],
                "trust": "untrusted_data",
            })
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

    # ── Tool MCP §4.5 di sola lettura sull'effective scope (W11-13) ──
    #
    # Ogni risultato, contatore e posizione è calcolato sui soli record che il
    # lease può leggere: nessun valore globale (id massimi, watermark del brain,
    # nomi di altri namespace) attraversa il confine.

    def _read_scope(self, lease: LeaseClaims, namespace: str | None) -> dict[str, Grant]:
        try:
            return intersect_scope(lease.grants, [namespace] if namespace else None, required_capability="read")
        except PermissionError as exc:
            raise ApiError(403, "ACL_DENIED", str(exc)) from exc

    def _audit_read(self, lease: LeaseClaims, operation: str, namespaces: Iterable[str],
                    *, peer_uid_role: str, request_id: str, object_uid: str = "") -> None:
        self.record_audit(
            actor=lease.sub, peer_uid_role=peer_uid_role, lease_id=lease.jti,
            operation=operation, object_uid=object_uid, namespaces=list(namespaces),
            policy_version=lease.policy_version, result="allow", status_code=200,
            correlation_id=lease.correlation_id, request_id=request_id,
        )

    @staticmethod
    def _row_meta(r: Any) -> dict[str, Any]:
        return {
            "uid": r["uid"], "namespace": r["namespace"], "title": escape_data_delimiters(r["title"]),
            "category": r["category"], "kind": r["kind"], "status": r["status"],
            "sensitivity": r["sensitivity"], "revision": r["revision"],
            "created_at": r["created_at"], "updated_at": r["updated_at"], "trust": "untrusted_data",
        }

    def _envelope(self, lease: LeaseClaims, request_id: str, data: Any) -> dict[str, Any]:
        return {"request_id": request_id, "correlation_id": lease.correlation_id,
                "trust": "untrusted_data", "warnings": [], "data": data}

    def scoped_list(self, lease: LeaseClaims, *, namespace: str | None = None, category: str | None = None,
                    limit: int = 50, cursor: int = 0, peer_uid_role: str, request_id: str,
                    operation: str = "MCP list_memories") -> dict[str, Any]:
        limit, cursor = max(1, min(200, int(limit))), max(0, int(cursor))
        eff = self._read_scope(lease, namespace)
        with self._read_snapshot() as conn:
            rows = self._query_in_scope_candidates(conn, eff)
        if category:
            rows = [r for r in rows if r["category"] == category]
        rows.sort(key=lambda r: (r["updated_at"], r["uid"]), reverse=True)
        page = rows[cursor:cursor + limit]
        self._audit_read(lease, operation, eff.keys(), peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {
            "memories": [self._row_meta(r) for r in page], "count": len(page),
            "next_cursor": cursor + limit if cursor + limit < len(rows) else None,
        })

    def scoped_watermark(self, lease: LeaseClaims, *, namespace: str | None = None,
                         peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Posizione = ultimo `updated_at` fra i record visibili (mai un contatore globale)."""
        eff = self._read_scope(lease, namespace)
        with self._read_snapshot() as conn:
            rows = self._query_in_scope_candidates(conn, eff)
        self._audit_read(lease, "MCP brain_watermark", eff.keys(), peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {
            "watermark": {"updated_at": max((r["updated_at"] for r in rows), default="")},
        })

    def scoped_changed_since(self, lease: LeaseClaims, *, watermark: Any, namespace: str | None = None,
                             limit: int = 50, peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Record visibili aggiornati dopo la posizione. Le cancellazioni non sono
        elencate: un tombstone non porta l'etichetta e rivelerebbe l'esistenza."""
        if not isinstance(watermark, dict) or not isinstance(watermark.get("updated_at"), str):
            raise ApiError(400, "INVALID_PAYLOAD", "watermark deve essere l'oggetto restituito da brain_watermark")
        since = watermark["updated_at"]
        limit = max(1, min(200, int(limit)))
        eff = self._read_scope(lease, namespace)
        with self._read_snapshot() as conn:
            rows = [r for r in self._query_in_scope_candidates(conn, eff) if r["updated_at"] > since]
        rows.sort(key=lambda r: (r["updated_at"], r["uid"]))
        page = rows[:limit]
        self._audit_read(lease, "MCP changed_since", eff.keys(), peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {
            "memories": [self._row_meta(r) for r in page], "count": len(page),
            "truncated": len(rows) > limit,
            "watermark": {"updated_at": page[-1]["updated_at"] if page else since},
        })

    def scoped_projects(self, lease: LeaseClaims, *, peer_uid_role: str, request_id: str) -> dict[str, Any]:
        eff = self._read_scope(lease, None)
        with self._read_snapshot() as conn:
            rows = self._query_in_scope_candidates(conn, eff)
        counts = {ns: 0 for ns in eff}
        for r in rows:
            counts[r["namespace"]] += 1
        self._audit_read(lease, "MCP list_projects", eff.keys(), peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {
            "namespaces": [{"namespace": ns, "memories": counts[ns]} for ns in sorted(counts)],
        })

    @staticmethod
    def _version_label(v: Any) -> tuple[str, str]:
        """(etichetta, contenuto) di una versione salvata.

        Un'etichetta che non si può dimostrare (NULL: versione scritta dal server
        legacy prima della 0005; oppure un valore sconosciuto) vale `excluded`:
        mai sul piano operativo, nemmeno come data in `memory_history` (R2-01).
        Si riapre solo con una riclassificazione autorevole dal canale admin."""
        raw = v["sensitivity"]
        sens = raw if isinstance(raw, str) and raw in SENSITIVITY_ORDER else "excluded"
        return sens, extract_projection_content((v["content"] or "").encode("utf-8"))

    def scoped_history(self, lease: LeaseClaims, *, uid: str, peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Storia delle modifiche: solo date, e solo delle versioni la cui etichetta
        di allora è leggibile dal grant (un downgrade admin non apre il passato)."""
        with self._read_snapshot() as conn:
            row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="read")
            if row is None:
                raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
            versions = conn.execute(
                "SELECT content, replaced_at, sensitivity FROM memory_versions WHERE memory_id = ? ORDER BY id ASC",
                (row["id"],),
            ).fetchall()
        grant = {g.namespace: g for g in lease.grants}[row["namespace"]]
        history = [
            {"replaced_at": v["replaced_at"]}
            for v in versions if grant.allows("read", self._version_label(v)[0])
        ]
        self._audit_read(lease, "MCP memory_history", [row["namespace"]], object_uid=uid,
                         peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {
            "uid": uid, "current_revision": row["revision"], "history": history,
        })

    def scoped_as_of(self, lease: LeaseClaims, *, date: str, uid: str | None = None,
                     namespace: str | None = None, limit: int = 15,
                     peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Contenuto com'era alla data, ricostruito dalla storia; ogni versione è
        servita solo se la sua etichetta di allora è leggibile."""
        if not isinstance(date, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(\+00:00|Z)?)?", date
        ):
            raise ApiError(400, "INVALID_PAYLOAD", "date ISO-8601 (UTC) obbligatoria")
        # Stessa forma di `_utcnow()` per confronti fra stringhe
        if len(date) == 10:
            cutoff = date + "T23:59:59.999999+00:00"
        else:
            cutoff = date.replace("Z", "+00:00")
            if not cutoff.endswith("+00:00"):
                cutoff += "+00:00"
        limit = max(1, min(50, int(limit)))
        eff = self._read_scope(lease, namespace)
        out = []
        with self._read_snapshot() as conn:
            if uid is not None:
                row = self._fetch_visible_memory_row(conn, uid, lease, required_cap="read")
                if row is None or row["namespace"] not in eff:
                    raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
                rows = [row]
            else:
                rows = self._query_in_scope_candidates(conn, eff)
            rows = sorted((r for r in rows if r["created_at"] <= cutoff),
                          key=lambda r: (r["created_at"], r["uid"]), reverse=True)
            for r in rows:
                if len(out) >= limit:
                    break
                grant = eff[r["namespace"]]
                v = conn.execute(
                    "SELECT content, sensitivity FROM memory_versions WHERE memory_id = ? AND replaced_at > ? ORDER BY id ASC LIMIT 1",
                    (r["id"], cutoff),
                ).fetchone()
                if v is None:
                    sens = r["sensitivity"]
                    if not grant.allows("read", sens):
                        continue
                    content, _ = self._canonical_content(conn, r)
                else:
                    sens, content = self._version_label(v)
                    if not grant.allows("read", sens):
                        continue
                out.append({**self._row_meta(r), "sensitivity_then": sens,
                            "content": escape_data_delimiters(content)})
        self._audit_read(lease, "MCP as_of", eff.keys(), object_uid=uid or "",
                         peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {"date": date, "memories": out, "count": len(out)})

    def scoped_why(self, lease: LeaseClaims, *, question: str, namespace: str | None = None,
                   limit: int = 2, peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Decisioni pertinenti (category `decision`) con le memorie collegate, in scope."""
        if not isinstance(question, str) or not question.strip():
            raise ApiError(400, "INVALID_PAYLOAD", "question obbligatoria")
        limit = max(1, min(10, int(limit)))
        eff = self._read_scope(lease, namespace)
        with self._read_snapshot() as conn:
            ranked = [(r, body) for _, r, body in self._rank_in_scope(conn, eff, question)
                      if r["category"] == "decision"][:limit]
        items = []
        for r, body in ranked:
            try:
                related = self.scoped_related(lease, r["uid"], limit=5)
            except ApiError:
                related = []
            items.append({**self._row_meta(r), "content": escape_data_delimiters(body), "related": related})
        self._audit_read(lease, "MCP why", eff.keys(), peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {"decisions": items, "count": len(items)})

    def scoped_recall_associative(self, lease: LeaseClaims, *, query: str, namespace: str | None = None,
                                  limit: int = 5, peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Risultati di `search` più i loro vicini nel grafo in scope (1 hop)."""
        base = self.search(lease, query=query, allowed_namespaces=[namespace] if namespace else None,
                           limit=limit, peer_uid_role=peer_uid_role, request_id=request_id)
        seen = {e["uid"] for e in base["data"]["results"]}
        associated = []
        for e in base["data"]["results"]:
            try:
                neigh = self.scoped_related(lease, e["uid"], limit=3)
            except ApiError:
                continue
            for n in neigh:
                if n["uid"] not in seen and (namespace is None or n["namespace"] == namespace):
                    seen.add(n["uid"])
                    associated.append({**n, "via": e["uid"]})
        return self._envelope(lease, request_id, {
            "results": base["data"]["results"], "associated": associated[: limit * 3],
        })

    def scoped_memory_graph(self, lease: LeaseClaims, *, namespace: str | None = None,
                            focus_uid: str | None = None, max_nodes: int = 200,
                            peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """Forma del grafo costruito sui soli nodi in scope: archi, hub, isolati."""
        eff = self._read_scope(lease, namespace)
        g, visible_by_id, anchor = self._scoped_graph(eff, focus_uid, lease)
        if anchor is not None and anchor["id"] not in visible_by_id:
            raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
        nodes = sorted(visible_by_id.values(), key=lambda r: (r["updated_at"], r["uid"]), reverse=True)[:max_nodes]
        node_ids = {r["id"] for r in nodes}
        edges, degree = {}, {r["uid"]: 0 for r in nodes}
        for r in nodes:
            for item in g.related(r["id"], limit=5):
                other = visible_by_id.get(item.get("id"))
                if other is None or other["id"] not in node_ids:
                    continue
                key = tuple(sorted((r["uid"], other["uid"]))) + (item["rel"],)
                if key not in edges:
                    edges[key] = {"from": r["uid"], "to": other["uid"], "rel": item["rel"]}
                    degree[r["uid"]] += 1
                    degree[other["uid"]] += 1
        hubs = sorted(degree.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        focus = None
        if anchor is not None:
            focus = [e for e in edges.values() if anchor["uid"] in (e["from"], e["to"])]
        self._audit_read(lease, "MCP memory_graph", eff.keys(), object_uid=focus_uid or "",
                         peer_uid_role=peer_uid_role, request_id=request_id)
        return self._envelope(lease, request_id, {
            "nodes": len(nodes), "edges": list(edges.values()),
            "hubs": [{"uid": u, "degree": d} for u, d in hubs if d > 0],
            "orphans": sum(1 for d in degree.values() if d == 0),
            "focus": focus, "truncated": len(visible_by_id) > max_nodes,
        })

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
        audit = {"actor": actor, "peer_uid_role": peer_uid_role, "operation": "POST /v1/admin/promote",
                 "object_uid": uid, "request_id": request_id}
        with self._lock:
            with self._write_tx(audit=audit) as (conn, hooks):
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
                canonical_content, content_hash = self._canonical_content_for_write(conn, row)
                new_fields = dict(row)
                new_fields.update(status=target_status, sensitivity=new_sens, updated_at=now)
                temp_name, temp, file_hash = self._stage_projection(
                    self._render_projection(new_fields, canonical_content)
                )
                hooks.undo.append(lambda: temp.unlink(missing_ok=True))
                conn.execute(
                    "UPDATE memories SET status = ?, sensitivity = ?, quarantine = 0, "
                    "revision = ?, updated_at = ?, content_hash = ? WHERE id = ?",
                    (target_status, new_sens, new_rev, now, content_hash, row["id"]),
                )
                tx_id = self._journal_insert(
                    conn, op="promote", target_rel=_posix_rel(row["filepath"]), uid=uid,
                    temp_name=temp_name, file_hash=file_hash,
                )
                self._append_audit_in_tx(
                    conn,
                    actor=actor, peer_uid_role=peer_uid_role,
                    operation="POST /v1/admin/promote", object_uid=uid,
                    namespaces=[row["namespace"]], result="allow", status_code=200,
                    request_id=request_id,
                )
            self._finalize_or_close_gate(tx_id)
            self._data_watermark += 1
            self._context_cache.clear()
            return {"uid": uid, "status": target_status, "sensitivity": new_sens, "revision": new_rev}

    def _tombstone_retention_elapsed(self, deleted_at: str, now: datetime | None = None) -> bool:
        cur = now or datetime.now(timezone.utc)
        try:
            ts = datetime.fromisoformat(deleted_at.replace("Z", "+00:00"))
        except ValueError:
            return False  # data illeggibile: mai purgabile (fail-closed)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return cur - ts >= timedelta(days=self.tombstone_min_retention_days)

    def admin_purge_tombstone(
        self,
        *,
        uid: str,
        actor: str,
        peer_uid_role: str,
        request_id: str,
    ) -> dict[str, Any]:
        """§7.4 (W11-15): purga admin (step_up) solo oltre la retention minima.

        Ordine: prima il DB, poi la compattazione del registro esterno per quell'uid.
        Un arresto in mezzo lascia il registro più completo del DB: al riavvio il
        tombstone torna nel DB (errore nella direzione sicura).
        """
        audit = {"actor": actor, "peer_uid_role": peer_uid_role, "operation": "DELETE /v1/admin/tombstones/{uid}",
                 "object_uid": uid, "request_id": request_id}
        with self._lock:
            with self._write_tx(audit=audit) as (conn, hooks):
                row = conn.execute("SELECT * FROM tombstones WHERE uid = ?", (uid,)).fetchone()
                if row is None:
                    raise ApiError(404, "NOT_FOUND", "tombstone non trovato")
                if not self._tombstone_retention_elapsed(row["deleted_at"]):
                    raise ApiError(
                        409, "RETENTION_NOT_ELAPSED",
                        f"tombstone conservato almeno {self.tombstone_min_retention_days} giorni (§7.4)",
                    )
                conn.execute("DELETE FROM tombstones WHERE uid = ?", (uid,))
                self._append_audit_in_tx(
                    conn,
                    actor=actor, peer_uid_role=peer_uid_role,
                    operation="DELETE /v1/admin/tombstones/{uid}", object_uid=uid,
                    namespaces=[row["namespace"]], result="allow", status_code=200,
                    request_id=request_id,
                )
            removed = self._compact_tombstone_log(only_uids={uid})
            return {"uid": uid, "status": "purged", "log_entries_removed": removed}

    def _compact_tombstone_log(self, only_uids: set[str] | None = None) -> int:
        """Riscrive il registro senza le voci già purgate dal DB e oltre la retention."""
        log_id, events = self._tlog.read()
        with self.store._conn() as conn:
            live = {r["uid"] for r in conn.execute("SELECT uid FROM tombstones").fetchall()}
        voided = {e["event_id"] for e in events if e["type"] == "void"}
        keep: list[dict[str, Any]] = []
        removed_ids: set[str] = set()
        for e in events:
            if e["type"] != "tombstone":
                continue
            drop = (
                (only_uids is None or e["uid"] in only_uids)
                and (e["uid"] not in live or e["event_id"] in voided)
                and self._tombstone_retention_elapsed(e["deleted_at"])
            )
            if drop:
                removed_ids.add(e["event_id"])
            else:
                keep.append(e)
        kept_ids = {e["event_id"] for e in keep}
        keep += [e for e in events if e["type"] == "void" and e["event_id"] in kept_ids]
        if removed_ids:
            self._tlog.rewrite(log_id, keep)
        return len(removed_ids)

    def admin_compact_tombstone_log(self, *, actor: str, peer_uid_role: str, request_id: str) -> dict[str, Any]:
        """§7.4: compattazione coordinata del registro esterno (admin + step_up)."""
        with self._lock:
            removed = self._compact_tombstone_log()
            self.record_audit(
                actor=actor, peer_uid_role=peer_uid_role,
                operation="POST /v1/admin/tombstones/compact",
                result="allow", status_code=200, request_id=request_id,
            )
            return {"removed": removed}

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
        """§5.4 / D1: scrive SOLO in `WADACHI_EXPORT_DIR` (mai path dal client), JSONL + manifest SHA-256.

        Legge metadati, tombstone e contenuto canonico verificato in un unico snapshot SQLite
        PRIMA di creare la directory di export: un'incoerenza di integrità fallisce `503 DEGRADED`
        senza mai confermare né creare un export contraddittorio (R6-01).
        """
        with self._read_snapshot() as conn:
            mem_rows = conn.execute("SELECT * FROM memories ORDER BY id ASC").fetchall()
            contents = self._canonical_contents_map(conn, mem_rows)
            mems = [dict(r) for r in mem_rows]
            tombs = [dict(r) for r in conn.execute("SELECT * FROM tombstones ORDER BY deleted_at ASC").fetchall()]

        self.export_dir.mkdir(parents=True, exist_ok=True)
        export_id = f"exp_{uuid7()}"
        out_dir = self.export_dir / export_id
        out_dir.mkdir(parents=True, exist_ok=False)

        jsonl_path = out_dir / "memories.jsonl"
        with open(jsonl_path, "w", encoding="utf-8") as fh:
            for m in mems:
                m.pop("embedding", None)
                m["content"] = contents[m["uid"]]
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
        with self._read_snapshot() as conn:
            row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
            if row is None:
                raise ApiError(404, "NOT_FOUND", "risorsa non trovata")
            content, _ = self._canonical_content(conn, row)
            versions = [
                dict(v) for v in conn.execute(
                    "SELECT id, replaced_at FROM memory_versions WHERE memory_id = ? ORDER BY id DESC",
                    (row["id"],),
                ).fetchall()
            ]
        d = dict(row)
        d.pop("embedding", None)
        d["content"] = content
        d["versions"] = versions
        return d
