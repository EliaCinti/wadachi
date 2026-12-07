"""Durabilità Server Mode dopo la review Codex: W11-01, W11-02, W11-03, W11-04, W11-15.

Ogni arresto brusco è un processo figlio che termina con `os._exit` nel punto
esatto (tests/crash_scenarios.py); il padre riapre il brain come farebbe il
normale avvio e ispeziona DB, proiezione, staging, journal e registro esterno.
Solo brain sintetici in `tmp_path`.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from wadachi.http_server import ServerContext, create_op_app
from wadachi.portability import export_brain, restore_brain
from wadachi.serve_entry import ServeConfigError, build_server, config_from_args
from wadachi.server_durability import STAGING_DIRNAME, TombstoneLog
from wadachi.server_store import ServerStore

SCENARIOS = Path(__file__).with_name("crash_scenarios.py")


def _crash(tmp: Path, phase: str) -> int:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run([sys.executable, str(SCENARIOS), str(tmp), phase], env=env).returncode


def _reopen(tmp: Path) -> ServerStore:
    return ServerStore(tmp / "brain", tombstone_log_path=tmp / "service" / "tombstones.jsonl",
                       export_dir=tmp / "exports")


def _state(store: ServerStore) -> dict:
    proj = store.brain_dir / "projects" / "alpha"
    with store.store._conn() as db:
        rows = db.execute("SELECT uid, filepath FROM memories").fetchall()
        journal = [r[0] for r in db.execute("SELECT state FROM write_journal ORDER BY tx_id")]
        tombs = db.execute("SELECT uid, event_id FROM tombstones").fetchall()
    return {
        "rows": len(rows),
        "md": sorted(p.name for p in proj.glob("*.md")) if proj.is_dir() else [],
        "staging": sorted(p.name for p in (store.brain_dir / STAGING_DIRNAME).iterdir()),
        "stray_tmp": sorted(p.name for p in proj.glob("*.tmp")) if proj.is_dir() else [],
        "journal": journal,
        "tombstones": [(t[0], t[1]) for t in tombs],
        "gate": store.integrity_status(),
    }


def _log_events(tmp: Path) -> list[dict]:
    return TombstoneLog(tmp / "service" / "tombstones.jsonl").read()[1]


def _heartbeat(store: ServerStore, seq: int = 100) -> None:
    store.apply_heartbeat(
        {"seq": seq, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"},
        actor="paios-supervisor", peer_uid_role="paios-supervisor",
    )


# ── W11-04: journal, staging privato, recovery ───────────────

def test_w11_04_crash_before_commit_leaves_nothing(tmp_path):
    assert _crash(tmp_path, "create-before-commit") == 73
    # Prima della riapertura: il temporaneo esiste, ma nello staging privato
    assert len(list((tmp_path / "brain" / STAGING_DIRNAME).iterdir())) == 1
    st = _state(_reopen(tmp_path))
    assert st["rows"] == 0 and st["md"] == [] and st["stray_tmp"] == []
    assert st["staging"] == [] and st["journal"] == []
    assert st["gate"]["open"] is True


def test_w11_04_crash_after_commit_rolls_forward_verified(tmp_path):
    assert _crash(tmp_path, "create-after-commit") == 73
    store = _reopen(tmp_path)
    st = _state(store)
    assert st["rows"] == 1 and len(st["md"]) == 1 and st["staging"] == []
    assert st["journal"] == ["done"] and st["gate"]["open"] is True
    with store.store._conn() as db:
        row = db.execute("SELECT * FROM memories").fetchone()
    body = (store.brain_dir / row["filepath"]).read_text(encoding="utf-8")
    assert body.endswith("contenuto sintetico k0")


def test_w11_04_missing_temp_is_regenerated_from_canonical_db(tmp_path):
    assert _crash(tmp_path, "create-after-commit") == 73
    for f in (tmp_path / "brain" / STAGING_DIRNAME).iterdir():
        f.unlink()  # temporaneo perso: niente "done" senza verifica
    store = _reopen(tmp_path)
    st = _state(store)
    assert st["rows"] == 1 and len(st["md"]) == 1 and st["journal"] == ["done"]
    assert (store.brain_dir / "projects" / "alpha" / st["md"][0]).read_text().endswith("contenuto sintetico k0")


def test_w11_04_recovery_after_restore_into_other_directory(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    assert _crash(a, "create-after-commit") == 73
    b = tmp_path / "b"
    shutil.copytree(a / "brain", b / "brain")
    shutil.copytree(a / "service", b / "service")
    st = _state(_reopen(b))
    assert st["rows"] == 1 and len(st["md"]) == 1 and st["journal"] == ["done"]
    # La directory d'origine non è stata toccata dalla recovery di B
    assert list((a / "brain" / "projects" / "alpha").glob("*.md")) == []


def test_w11_04_journal_path_outside_brain_keeps_gate_closed(tmp_path):
    h = ServerHarness(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("non toccare", encoding="utf-8")
    with h.store.store._write() as db:
        db.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at, target_rel, uid) "
            "VALUES ('tx-evil', 'delete', '', '', 'committed', '2026-12-07', '../outside.md', 'u-1')"
        )
        # Riga legacy di ed9efe6 (percorso assoluto, nessun target_rel)
        db.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at) "
            "VALUES ('tx-legacy', 'create', ?, '', 'committed', '2026-12-07')",
            (str(tmp_path / "x.md"),),
        )
    st = _state(_reopen(tmp_path))
    assert outside.read_text() == "non toccare"
    assert st["gate"]["open"] is False
    assert any("tx-evil" in r for r in st["gate"]["reasons"])
    assert any("tx-legacy" in r for r in st["gate"]["reasons"])
    assert "done" not in st["journal"]


# ── W11-01: registro tombstone write-ahead ───────────────────

def test_w11_01_crash_after_log_append_completes_delete_at_restart(tmp_path):
    assert _crash(tmp_path, "delete-after-log-before-commit") == 73
    uid = (tmp_path / "uid.txt").read_text()
    events = _log_events(tmp_path)
    assert [e["uid"] for e in events if e["type"] == "tombstone"] == [uid]
    store = _reopen(tmp_path)
    st = _state(store)
    assert st["rows"] == 0 and st["md"] == []
    assert [t[0] for t in st["tombstones"]] == [uid]
    assert st["tombstones"][0][1] == events[0]["event_id"]
    assert st["gate"]["open"] is True and set(st["journal"]) == {"done"}


def test_w11_01_crash_after_commit_finishes_file_removal(tmp_path):
    assert _crash(tmp_path, "delete-after-commit") == 73
    uid = (tmp_path / "uid.txt").read_text()
    assert (tmp_path / "service" / "tombstones.jsonl").is_file()
    assert any(e.get("uid") == uid for e in _log_events(tmp_path))
    st = _state(_reopen(tmp_path))
    assert st["rows"] == 0 and st["md"] == [] and set(st["journal"]) == {"done"}
    assert st["gate"]["open"] is True


def test_w11_01_commit_failure_writes_void_and_keeps_record(tmp_path):
    assert _crash(tmp_path, "delete-commit-fails") == 0
    assert (tmp_path / "status.txt").read_text() == "500"
    events = _log_events(tmp_path)
    assert [e["type"] for e in events] == ["tombstone", "void"]
    assert events[0]["event_id"] == events[1]["event_id"]
    st = _state(_reopen(tmp_path))
    assert st["rows"] == 1 and len(st["md"]) == 1 and st["tombstones"] == []
    assert st["gate"]["open"] is True


def test_w11_01_unwritable_log_refuses_delete_without_effects(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    uid = op.post("/v1/memories", headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "k"},
                  json={"namespace": "project/alpha", "title": "t", "content": "c"}).json()["data"]["uid"]
    os.chmod(h.tombstone_log, 0o400)
    try:
        r = op.delete(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"})
    finally:
        os.chmod(h.tombstone_log, 0o600)
    assert r.status_code == 503
    assert op.get(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_w11_01_restore_older_snapshot_after_delete_never_resurrects(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    uid = op.post("/v1/memories", headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "k"},
                  json={"namespace": "project/alpha", "title": "Segreto", "content": "qqq777 da dimenticare"}
                  ).json()["data"]["uid"]
    export_brain(h.brain_dir, tmp_path / "t0.tar.gz")
    assert op.delete(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    restored = tmp_path / "restored"
    restore_brain(tmp_path / "t0.tar.gz", restored, force=True)
    # Normale costruzione: il gate applica il registro prima di qualsiasi heartbeat
    rs = ServerStore(restored, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    assert rs.integrity_status()["open"] is True
    _heartbeat(rs)
    op_r = TestClient(create_op_app(ServerContext(
        rs, broker_keyring=h.ctx.broker_keyring, sovereign_keyring=h.ctx.sovereign_keyring)))
    assert op_r.get(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"}).status_code == 404
    hits = op_r.post("/v1/search", headers={"Authorization": f"Bearer {tok}"}, json={"query": "qqq777"})
    assert hits.json()["data"]["count"] == 0
    assert list((restored / "projects" / "alpha").glob("*.md")) == []
    with rs.store._conn() as db:
        assert db.execute("SELECT COUNT(*) FROM memories_fts WHERE uid = ?", (uid,)).fetchone()[0] == 0


# ── W11-02: gate di integrità sul normale entry point ────────

def _seed_with_tombstone(tmp_path: Path) -> tuple[ServerHarness, Path]:
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    uid = op.post("/v1/memories", headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "k"},
                  json={"namespace": "project/alpha", "title": "t", "content": "c"}).json()["data"]["uid"]
    export_brain(h.brain_dir, tmp_path / "t0.tar.gz")
    assert op.delete(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    restored = tmp_path / "restored"
    restore_brain(tmp_path / "t0.tar.gz", restored, force=True)
    return h, restored


def test_w11_02_missing_log_at_new_destination_keeps_operational_plane_closed(tmp_path):
    h, restored = _seed_with_tombstone(tmp_path)
    new_log = tmp_path / "other-service" / "tombstones.jsonl"
    # Anche con l'init esplicito: il brain è legato al registro originale
    rs = ServerStore(restored, tombstone_log_path=new_log, tombstone_log_init=True)
    assert rs.integrity_status()["open"] is False
    assert not new_log.exists()
    _heartbeat(rs)
    op_r = TestClient(create_op_app(ServerContext(
        rs, broker_keyring=h.ctx.broker_keyring, sovereign_keyring=h.ctx.sovereign_keyring)))
    assert op_r.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease()}"},
                     json={"query": "c"}).status_code == 503
    assert op_r.get("/v1/health").json() == {"status": "degraded"}


def test_w11_02_corrupt_or_foreign_or_truncated_log_keeps_gate_closed(tmp_path):
    h, restored = _seed_with_tombstone(tmp_path)
    log = h.tombstone_log
    original = log.read_text(encoding="utf-8")

    lines = original.splitlines()
    log.write_text("\n".join([lines[0], "{rotta", *lines[1:]]) + "\n", encoding="utf-8")
    assert ServerStore(restored, tombstone_log_path=log).integrity_status()["open"] is False

    foreign = tmp_path / "foreign.jsonl"
    TombstoneLog(foreign).create()
    assert ServerStore(restored, tombstone_log_path=foreign).integrity_status()["open"] is False

    # Registro con l'header giusto ma senza il tombstone già confermato nel DB vivo
    log.write_text(lines[0] + "\n", encoding="utf-8")
    assert _reopen(tmp_path).integrity_status()["open"] is False

    log.write_text(original, encoding="utf-8")
    assert ServerStore(restored, tombstone_log_path=log).integrity_status()["open"] is True


def test_w11_02_production_entry_point_requires_external_log(tmp_path, monkeypatch):
    h = ServerHarness(tmp_path)
    args = SimpleNamespace(
        brain_dir=str(tmp_path / "fresh"), broker_keyring=str(h.broker_jwks_path),
        sovereign_keyring=str(h.sovereign_jwks_path),
        op_socket="/run/w/op/op.sock", admin_socket="/run/w/admin/admin.sock",
        op_uid=601, admin_uid=602, op_gid=701, admin_gid=702,
        dev_tcp=None, dev_admin_tcp=None,
        tombstone_log=None, init_tombstone_log=False,
    )
    monkeypatch.delenv("WADACHI_TOMBSTONE_LOG", raising=False)
    monkeypatch.setenv("WADACHI_ENV", "development")
    with pytest.raises(ServeConfigError):
        build_server(config_from_args(args))

    # Primo avvio senza --init-tombstone-log: il gate resta chiuso
    args.tombstone_log = str(tmp_path / "svc" / "t.jsonl")
    ctx = build_server(config_from_args(args))
    assert ctx.store.integrity_status()["open"] is False
    ctx.close_serve_lock()  # R2-03: un solo serve per brain, il riavvio arriva dopo
    # Con l'init esplicito si apre e il registro nasce con il suo header
    args.init_tombstone_log = True
    ctx = build_server(config_from_args(args))
    assert ctx.store.integrity_status()["open"] is True
    ctx.close_serve_lock()
    assert TombstoneLog(tmp_path / "svc" / "t.jsonl").read()[0].startswith("tlog_")

    # Il registro dentro il brain è rifiutato (finirebbe nello snapshot)
    args.tombstone_log = str(tmp_path / "fresh" / "logs" / "t.jsonl")
    with pytest.raises(ValueError):
        build_server(config_from_args(args))


# ── W11-03: identità della proiezione ────────────────────────

def test_w11_03_same_title_gets_distinct_files_and_independent_lifecycle(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    hdr = lambda k: {"Authorization": f"Bearer {tok}", "Idempotency-Key": k}  # noqa: E731
    a = op.post("/v1/memories", headers=hdr("a"), json={"namespace": "project/alpha", "title": "Riunione", "content": "primo corpo"})
    b = op.post("/v1/memories", headers=hdr("b"), json={"namespace": "project/alpha", "title": "Riunione", "content": "secondo corpo"})
    ua, ub = a.json()["data"]["uid"], b.json()["data"]["uid"]
    with h.store.store._conn() as db:
        paths = {r[0]: r[1] for r in db.execute("SELECT uid, filepath FROM memories")}
    assert len(set(paths.values())) == 2 and ua in paths[ua] and ub in paths[ub]
    auth = {"Authorization": f"Bearer {tok}"}
    assert op.get(f"/v1/memories/{ua}", headers=auth).json()["data"]["content"] == "primo corpo"
    assert op.get(f"/v1/memories/{ub}", headers=auth).json()["data"]["content"] == "secondo corpo"
    assert op.delete(f"/v1/memories/{ua}", headers=auth).status_code == 200
    assert op.get(f"/v1/memories/{ub}", headers=auth).json()["data"]["content"] == "secondo corpo"
    assert (h.brain_dir / paths[ub]).is_file() and not (h.brain_dir / paths[ua]).exists()


def test_w11_03_preexisting_collision_is_detected_at_startup(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    for k in ("a", "b"):
        op.post("/v1/memories", headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": k},
                json={"namespace": "project/alpha", "title": "x", "content": k})
    with h.store.store._write() as db:
        first = db.execute("SELECT filepath FROM memories ORDER BY id LIMIT 1").fetchone()[0]
        db.execute("UPDATE memories SET filepath = ?", (first,))  # simula i nomi a 8 cifre di ed9efe6
    st = _reopen(tmp_path).integrity_status()
    assert st["open"] is False and any("collisione" in r for r in st["reasons"])


# ── W11-15: retention dei tombstone e compattazione ──────────

def _backdate_tombstone(h: ServerHarness, uid: str, days: float) -> None:
    when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with h.store.store._write() as db:
        db.execute("UPDATE tombstones SET deleted_at = ? WHERE uid = ?", (when, uid))
    log_id, events = h.store._tlog.read()
    for e in events:
        if e.get("uid") == uid:
            e["deleted_at"] = when
    h.store._tlog.rewrite(log_id, events)


def test_w11_15_purge_and_compaction_respect_minimum_retention(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    tok = h.make_lease()
    uid = op.post("/v1/memories", headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "k"},
                  json={"namespace": "project/alpha", "title": "t", "content": "c"}).json()["data"]["uid"]
    assert op.delete(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert h.store.tombstone_min_retention_days == 100

    def purge():
        path = f"/v1/admin/tombstones/{uid}"
        t = h.make_admin_token(method="DELETE", path=path, body=b"", step_up=True)
        return ad.delete(path, headers={"Authorization": f"Bearer {t}"})

    r = purge()
    assert r.status_code == 409 and r.json()["error"]["code"] == "RETENTION_NOT_ELAPSED"
    _backdate_tombstone(h, uid, 99.9)  # appena prima
    assert purge().status_code == 409
    _backdate_tombstone(h, uid, 100.1)  # appena dopo
    r = purge()
    assert r.status_code == 200 and r.json()["data"]["log_entries_removed"] == 1
    assert not any(e.get("uid") == uid for e in h.store._tlog.read()[1])
    # Il registro compattato resta coerente col DB: il riavvio apre il gate
    assert _reopen(tmp_path).integrity_status()["open"] is True


def test_w11_15_production_refuses_shorter_retention(tmp_path, monkeypatch):
    monkeypatch.setenv("WADACHI_ENV", "production")
    with pytest.raises(ValueError):
        ServerStore(tmp_path / "b", tombstone_log_path=tmp_path / "s" / "t.jsonl",
                    tombstone_log_init=True, tombstone_min_retention_days=30)
