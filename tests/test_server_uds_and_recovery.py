"""Test di sicurezza W-P1.1: UDS reali + `getpeereid()` (§2), Adapter remoto (§2.2),
Separazione piani, Audit chain transazionale (§5.5, W15), Tombstones & Restore (§7, W08/W09/W30),
Retention (§5.4) e Crash Recovery `write_journal` (W22).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from tests.server_test_helpers import ServerHarness
from wadachi.http_server import (
    _UDSPeerVerifiedMiddleware,
    _bind_uds_socket,
    check_peer_uid_policy,
    create_op_app,
    get_peer_uid,
    validate_dev_tcp_allowed,
    verify_uds_directory,
)
from wadachi.portability import export_brain, restore_brain
from wadachi.remote_adapter import RemoteAdapter
from wadachi.server_store import ServerStore


# ── §2 UDS reali, getpeereid(), directory fail-closed, --dev-tcp ──

def test_uds_directory_fail_closed_and_dev_tcp_guards(tmp_path, monkeypatch):
    # Directory mancante → errore
    with pytest.raises(PermissionError):
        verify_uds_directory(tmp_path / "missing" / "op.sock")

    # Directory con permessi 0755 (non 0750) → errore
    bad_dir = tmp_path / "bad_perm"
    bad_dir.mkdir(mode=0o755)
    os.chmod(bad_dir, 0o755)
    with pytest.raises(PermissionError):
        verify_uds_directory(bad_dir / "op.sock")

    # Symlink → errore
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir(mode=0o750)
    os.chmod(real_dir, 0o750)
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(PermissionError):
        verify_uds_directory(link_dir / "op.sock")

    # Directory 0750 + owner corrente → OK
    verify_uds_directory(real_dir / "op.sock", expected_owner_uid=os.getuid())
    # Owner diverso → errore
    with pytest.raises(PermissionError):
        verify_uds_directory(real_dir / "op.sock", expected_owner_uid=os.getuid() + 1)

    # --dev-tcp: rifiutato senza .synthetic-brain e con WADACHI_ENV=production
    no_marker = tmp_path / "real_brain"
    no_marker.mkdir()
    with pytest.raises(PermissionError):
        validate_dev_tcp_allowed(no_marker)

    (no_marker / ".synthetic-brain").write_text("ok", encoding="utf-8")
    monkeypatch.setenv("WADACHI_ENV", "production")
    with pytest.raises(PermissionError):
        validate_dev_tcp_allowed(no_marker)

    monkeypatch.delenv("WADACHI_ENV", raising=False)
    validate_dev_tcp_allowed(no_marker)

    # RemoteAdapter rifiuta URL remoti non-loopback/non-unix (§2.2)
    with pytest.raises(ValueError):
        RemoteAdapter("https://evil.example/mcp")
    with pytest.raises(ValueError):
        RemoteAdapter("http://192.168.1.50:8765/mcp")


def test_get_peer_uid_via_socketpair_and_policy_audit(tmp_path):
    """§2.1: verifica `get_peer_uid()` reale su AF_UNIX socketpair + audit PEER_REJECTED."""
    h = ServerHarness(tmp_path)
    s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        uid = get_peer_uid(s1)
        assert uid == os.getuid()
        check_peer_uid_policy(uid, os.getuid(), plane="op", server_store=h.store)
        with pytest.raises(PermissionError):
            check_peer_uid_policy(uid, os.getuid() + 1, plane="op", server_store=h.store)
    finally:
        s1.close()
        s2.close()
    events = h.store.pull_audit_events(after_seq=0, limit=50)
    assert any(e["operation"] == "PEER_REJECTED" and e["result"] == "deny" for e in events)


def test_real_uds_peer_uid_accept_and_reject_with_audit(tmp_path):
    """§2.1: vero socket UDS + `getpeereid()` al momento di `accept()` su macOS/Linux."""
    h = ServerHarness(tmp_path)
    # Path breve in /tmp per rispettare il limite di 104 byte di AF_UNIX su macOS
    short_dir = Path(tempfile.mkdtemp(prefix="wdc-uds-", dir="/tmp"))
    os.chmod(short_dir, 0o750)
    ok_sock_path = short_dir / "op-ok.sock"
    rej_sock_path = short_dir / "op-rej.sock"

    my_uid = os.getuid()
    h.ctx.allowed_op_uid = my_uid

    ok_sock = _bind_uds_socket(ok_sock_path, mode=0o660, expected_uid=my_uid, plane="op", server_store=h.store)
    rej_sock = _bind_uds_socket(rej_sock_path, mode=0o660, expected_uid=my_uid + 99999, plane="op", server_store=h.store)

    app_ok = _UDSPeerVerifiedMiddleware(create_op_app(h.ctx), my_uid)
    app_rej = _UDSPeerVerifiedMiddleware(create_op_app(h.ctx), my_uid + 99999)

    srv_ok = uvicorn.Server(uvicorn.Config(app_ok, log_level="critical"))
    srv_rej = uvicorn.Server(uvicorn.Config(app_rej, log_level="critical"))

    async def _run_test():
        t1 = asyncio.create_task(srv_ok.serve(sockets=[ok_sock]))
        t2 = asyncio.create_task(srv_rej.serve(sockets=[rej_sock]))
        # Attendi avvio server
        for _ in range(50):
            if srv_ok.started and srv_rej.started:
                break
            await asyncio.sleep(0.05)

        # 1. Peer con UID autorizzato → 200 OK
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(ok_sock_path))) as client:
            r = await client.get("http://localhost/v1/health")
            assert r.status_code == 200
            assert r.json() == {"status": "ok"}

        # 2. Peer con UID NON autorizzato → connessione chiusa subito prima dell'HTTP!
        with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, OSError)):
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(rej_sock_path))) as client:
                await client.get("http://localhost/v1/health")

        srv_ok.should_exit = True
        srv_rej.should_exit = True
        await asyncio.gather(t1, t2)

    try:
        asyncio.run(_run_test())
    finally:
        ok_sock.close()
        rej_sock.close()
        for p in (ok_sock_path, rej_sock_path):
            p.unlink(missing_ok=True)
        short_dir.rmdir()

    # Verifica AuditEvent PEER_REJECTED registrato nel DB!
    events = h.store.pull_audit_events(after_seq=0, limit=500)
    assert any(e["operation"] == "PEER_REJECTED" and e["result"] == "deny" for e in events)


def test_remote_adapter_mediates_without_lease_token(tmp_path):
    """§2.2: `wadachi --remote` parla solo col socket per-task del Broker senza mai possedere un token."""
    short_dir = Path(tempfile.mkdtemp(prefix="wdc-adp-", dir="/tmp"))
    sock_path = short_dir / "task-memory.sock"
    received_headers: dict[str, str] = {}

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def fake_broker_mcp(request: Request) -> JSONResponse:
        received_headers.update({k.lower(): v for k, v in request.headers.items()})
        body = await request.json()
        return JSONResponse({"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": [{"name": "recall"}]}})

    broker_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    broker_sock.bind(str(sock_path))
    broker_sock.listen(16)
    broker_sock.setblocking(False)
    srv = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/mcp", fake_broker_mcp, methods=["POST"])]), log_level="critical"))

    def _bg():
        asyncio.run(srv.serve(sockets=[broker_sock]))

    th = threading.Thread(target=_bg, daemon=True)
    th.start()
    for _ in range(50):
        if srv.started:
            break
        time.sleep(0.05)

    try:
        adapter = RemoteAdapter(f"unix://{sock_path}")
        resp = adapter.forward_jsonrpc({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        assert resp["id"] == 7
        assert resp["result"]["tools"] == [{"name": "recall"}]
        # Nessun header Authorization inviato dal worker!
        assert "authorization" not in received_headers
    finally:
        srv.should_exit = True
        th.join(timeout=3)
        broker_sock.close()
        sock_path.unlink(missing_ok=True)
        short_dir.rmdir()


def test_plane_separation_and_health_minimization(tmp_path):
    """§2.1 + §5.4: op_app non espone nessuna rotta admin/supervisor e /v1/health è minimale."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)

    h_op = op.get("/v1/health").json()
    assert list(h_op.keys()) == ["status"]

    h_ad = ad.get("/v1/health").json()
    assert {"status", "version", "schema_version"}.issubset(h_ad.keys())

    # Rotte admin/supervisor inesistenti (404) sul piano operativo
    for path in (
        "/v1/internal/heartbeat",
        "/v1/internal/emergency-stop",
        "/v1/internal/resume",
        "/v1/admin/exports",
        "/v1/admin/promote",
        "/v1/admin/audit",
        "/v1/admin/retention",
    ):
        assert op.post(path, json={}).status_code == 404


# ── §5.5 Audit Chain Transazionale (W15) ──────────────────────

def test_audit_chain_integrity_tamper_detection_transactional_rollback_and_no_content_leak(tmp_path, monkeypatch):
    """W15: catena hash valida, manomissione rilevata, fallimento audit fa rollback, zero contenuti in audit."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    tok = h.make_lease()

    sentinel = "CONTENUTO_CONFIDENZIALE_MAI_IN_AUDIT_998877"
    r = op.post(
        "/v1/memories",
        headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "ik-aud-1"},
        json={"namespace": "project/alpha", "title": "Audit Test", "content": sentinel},
    )
    assert r.status_code == 201

    # Catena valida + zero contenuto grezzo nell'audit
    ok, msg = h.store.verify_audit_chain()
    assert ok, msg
    events = h.store.pull_audit_events(after_seq=0, limit=200)
    assert sentinel not in json.dumps(events)

    # Pull incrementale via GET /v1/admin/audit?after_seq=
    tok_aud = h.make_admin_token(method="GET", path="/v1/admin/audit", body=b"", step_up=False)
    r_pull = ad.get("/v1/admin/audit?after_seq=0&limit=50", headers={"Authorization": f"Bearer {tok_aud}"})
    assert r_pull.status_code == 200
    assert r_pull.json()["data"]["count"] == len(events)

    # Fallimento audit in-tx annulla l'intera scrittura (nessuna riga né file orfano!)
    before_count = len(list((h.brain_dir / "projects" / "alpha").glob("*.md")))

    def _boom(*args, **kwargs):
        raise RuntimeError("audit disk full")

    monkeypatch.setattr(h.store, "_append_audit_in_tx", _boom)
    with pytest.raises(RuntimeError, match="audit disk full"):
        h.store.create_memory(
            h.store.store and __import__("wadachi.auth", fromlist=["parse_and_validate_lease"]).parse_and_validate_lease(tok, h.ctx.broker_keyring),
            payload={"namespace": "project/alpha", "title": "Must Rollback", "content": "rollback me"},
            idempotency_key="ik-aud-rb",
            body_digest="0" * 64,
            owner_attested=False,
            peer_uid_role="paios-broker",
            request_id="req-rb",
        )
    after_count = len(list((h.brain_dir / "projects" / "alpha").glob("*.md")))
    assert after_count == before_count
    assert list((h.brain_dir / "projects" / "alpha").glob("*.tmp")) == []

    # Manomissione di una riga audit rilevata da verify_audit_chain()
    with h.store.store._write() as conn:
        conn.execute("UPDATE audit_events SET actor = 'tampered' WHERE seq = 1")
    ok_bad, _ = h.store.verify_audit_chain()
    assert ok_bad is False


# ── §7 Tombstone, Propagazione, Restore & Retention (W08, W09, W30) ──

def test_delete_propagation_tombstone_minimal_and_restore_no_resurrection(tmp_path):
    """W08, W09, W30: export T0 → delete → restore T0 → apply_tombstone_log → nessuna resurrezione!"""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    tok = h.make_lease()

    # Crea memoria + versione + feedback + file derivati (sleep-cache, graphify-out)
    r_c = op.post(
        "/v1/memories",
        headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "ik-t0"},
        json={"namespace": "project/alpha", "title": "Record Sensibile", "content": "dato da dimenticare zzz999"},
    )
    assert r_c.status_code == 201
    uid = r_c.json()["data"]["uid"]

    # Crea una seconda revisione per popolare memory_versions
    assert op.patch(
        f"/v1/memories/{uid}",
        headers={"Authorization": f"Bearer {tok}"},
        json={"expected_revision": 1, "content": "dato aggiornato zzz999"},
    ).status_code == 200
    assert op.post(
        "/v1/feedback",
        headers={"Authorization": f"Bearer {tok}"},
        json={"memory_uid": uid, "rating": "helpful", "note": "ok"},
    ).status_code == 201

    (h.brain_dir / "logs").mkdir(exist_ok=True)
    (h.brain_dir / "logs" / "sleep-cache.json").write_text("{}", encoding="utf-8")
    (h.brain_dir / "graphify-out").mkdir(exist_ok=True)
    (h.brain_dir / "graphify-out" / "graph.json").write_text("{}", encoding="utf-8")

    # T0: Export snapshot PRIMA della cancellazione
    archive_t0 = tmp_path / "snapshot-T0.tar.gz"
    export_brain(h.brain_dir, archive_t0)

    # T1: DELETE → propagazione completa + tombstone minimo + log esterno
    r_d = op.delete(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"})
    assert r_d.status_code == 200
    tomb = r_d.json()["data"]["tombstone"]
    # §7.2: nessun contenuto e nessun hash del contenuto nel tombstone!
    assert set(tomb.keys()) == {"uid", "namespace", "deleted_at", "reason_code", "actor_role"}
    assert h.tombstone_log.is_file()
    assert uid in h.tombstone_log.read_text(encoding="utf-8")
    assert not (h.brain_dir / "logs" / "sleep-cache.json").exists()
    assert not (h.brain_dir / "graphify-out").exists()

    with h.store.store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE uid = ?", (uid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE uid = ?", (uid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_versions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM feedback WHERE memory_uid = ?", (uid,)).fetchone()[0] == 0

    # T2: Restore dello snapshot T0 in una nuova directory + applicazione registro tombstone esterno!
    restored_dir = tmp_path / "brain_restored"
    restore_brain(archive_t0, restored_dir, force=True)
    restored_store = ServerStore(restored_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    purged = restored_store.apply_tombstone_log()
    assert purged == 1

    # Verifica assenza totale dal DB, file, FTS, ricerca e cache!
    restored_store.apply_heartbeat(
        {"seq": 10, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"},
        actor="paios-supervisor",
        peer_uid_role="paios-supervisor",
    )
    from wadachi.http_server import ServerContext
    ctx_r = ServerContext(restored_store, broker_keyring=h.ctx.broker_keyring, sovereign_keyring=h.ctx.sovereign_keyring)
    op_r = TestClient(create_op_app(ctx_r))
    assert op_r.get(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {tok}"}).status_code == 404
    assert op_r.post("/v1/search", headers={"Authorization": f"Bearer {tok}"}, json={"query": "zzz999"}).json()["data"]["count"] == 0
    assert list((restored_dir / "projects" / "alpha").glob("*.md")) == []

    # Admin tombstone purge (DELETE /v1/admin/tombstones/{uid}) richiede step_up!
    tok_p_no = h.make_admin_token(method="DELETE", path=f"/v1/admin/tombstones/{uid}", body=b"", step_up=False)
    assert ad.delete(f"/v1/admin/tombstones/{uid}", headers={"Authorization": f"Bearer {tok_p_no}"}).status_code == 403
    tok_p_ok = h.make_admin_token(method="DELETE", path=f"/v1/admin/tombstones/{uid}", body=b"", step_up=True)
    assert ad.delete(f"/v1/admin/tombstones/{uid}", headers={"Authorization": f"Bearer {tok_p_ok}"}).status_code == 200


def test_admin_retention_expires_proposed_and_prunes_versions(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    tok = h.make_lease()

    # Crea memoria proposed già scaduta (retention_until nel passato)
    r_c = op.post(
        "/v1/memories",
        headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "ik-ret-1"},
        json={
            "namespace": "project/alpha",
            "title": "Bozza scaduta",
            "content": "bozza vecchia",
            "retention_until": "2020-01-01T00:00:00Z",
        },
    )
    uid = r_c.json()["data"]["uid"]

    body = json.dumps({"max_versions_per_memory": 2}).encode()
    tok_no_su = h.make_admin_token(method="POST", path="/v1/admin/retention", body=body, step_up=False)
    assert ad.post("/v1/admin/retention", headers={"Authorization": f"Bearer {tok_no_su}"}, content=body).status_code == 403

    tok_su = h.make_admin_token(method="POST", path="/v1/admin/retention", body=body, step_up=True)
    r_ret = ad.post("/v1/admin/retention", headers={"Authorization": f"Bearer {tok_su}"}, content=body)
    assert r_ret.status_code == 200
    assert r_ret.json()["data"]["expired_memories"] == 1

    # Non più restituita nelle ricerche standard
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok}"}, json={"query": "bozza vecchia"}).json()["data"]["count"] == 0
    # Ma ancora ispezionabile dall'admin come expired
    tok_insp = h.make_admin_token(method="GET", path=f"/v1/admin/inspect/{uid}", body=b"", step_up=False)
    r_insp = ad.get(f"/v1/admin/inspect/{uid}", headers={"Authorization": f"Bearer {tok_insp}"})
    assert r_insp.status_code == 200
    assert r_insp.json()["data"]["status"] == "expired"


# ── W22 Crash Recovery via `write_journal` ────────────────────

def test_write_journal_crash_recovery_prepared_and_committed(tmp_path):
    """W22: riavvio dopo crash con journal `prepared` (rollback .tmp) e `committed` (roll-forward os.replace)."""
    h = ServerHarness(tmp_path)
    proj_dir = h.brain_dir / "projects" / "alpha"
    proj_dir.mkdir(parents=True, exist_ok=True)

    # Caso 1: `prepared` (crash prima del commit SQLite) → temp orfano va rimosso, target NON creato
    prep_tmp = proj_dir / ".orphan.tmp"
    prep_target = proj_dir / "orphan.md"
    prep_tmp.write_text("incomplete", encoding="utf-8")

    # Caso 2: `committed` (crash dopo commit SQLite, prima di os.replace) → temp promosso a target
    comm_tmp = proj_dir / ".committed.tmp"
    comm_target = proj_dir / "committed.md"
    comm_tmp.write_text("---\ntitle: Committed\n---\nbody\n", encoding="utf-8")

    # Caso 3: `committed` con op='delete' (crash dopo commit delete, prima di unlink) → target rimosso
    del_target = proj_dir / "stale-deleted.md"
    del_target.write_text("must disappear", encoding="utf-8")

    with h.store.store._write() as conn:
        conn.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at) VALUES (?, 'create', ?, ?, 'prepared', '2026-12-06T00:00:00Z')",
            ("tx-prep", str(prep_target), str(prep_tmp)),
        )
        conn.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at) VALUES (?, 'create', ?, ?, 'committed', '2026-12-06T00:00:00Z')",
            ("tx-comm", str(comm_target), str(comm_tmp)),
        )
        conn.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at) VALUES (?, 'delete', ?, '', 'committed', '2026-12-06T00:00:00Z')",
            ("tx-del", str(del_target)),
        )

    # Riavvio di ServerStore → esegue _recover_journal() automaticamente
    recovered = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    assert not prep_tmp.exists() and not prep_target.exists()
    assert not comm_tmp.exists() and comm_target.is_file()
    assert "Committed" in comm_target.read_text(encoding="utf-8")
    assert not del_target.exists()

    with recovered.store._conn() as conn:
        states = dict(conn.execute("SELECT tx_id, state FROM write_journal").fetchall())
    assert states["tx-prep"] == "rolled_back"
    assert states["tx-comm"] == "done"
    assert states["tx-del"] == "done"
