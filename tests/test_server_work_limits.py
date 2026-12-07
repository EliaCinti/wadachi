"""W11-14: limiti, revoca e STOP seguono la durata reale del lavoro.

Le scritture lente sono simulate fermando il thread dello scrittore *dentro*
la transazione (prima dello staging della proiezione). Revoca e STOP arrivano
dal normale endpoint firmato, da un altro thread: nessun hook sul percorso di
risposta. Esito HTTP ed esito su disco sono verificati separatamente.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from wadachi.http_server import MAX_PAYLOAD_BYTES, ConcurrencyLimiter, _read_bounded_body
from wadachi.server_store import ApiError


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _wait(cond, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _memory_rows(h: ServerHarness) -> int:
    with h.store.store._conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]


def _md_files(h: ServerHarness) -> set[Path]:
    return {p for p in h.brain_dir.rglob("*.md")}


def _staging_files(h: ServerHarness) -> list[Path]:
    d = h.brain_dir / ".staging"
    return list(d.iterdir()) if d.exists() else []


class _SlowStaging:
    """Ferma lo scrittore dentro la transazione finché il test non lo rilascia."""

    def __init__(self, h: ServerHarness):
        self.entered = threading.Event()
        self.release = threading.Event()
        self._orig = h.store._stage_projection

    def __call__(self, *a, **k):
        self.entered.set()
        assert self.release.wait(15), "scrittore mai rilasciato"
        return self._orig(*a, **k)


# ── Limite del body durante la lettura ────────────────────────

def test_body_limit_enforced_while_reading(tmp_path):
    h = ServerHarness(tmp_path)
    lease = h.make_lease()
    with TestClient(h.op_app) as op:
        big = b"x" * (MAX_PAYLOAD_BYTES + 1)
        r = op.post("/v1/memories", headers={**_bearer(lease), "Idempotency-Key": "big"}, content=big)
        assert r.status_code == 429 and r.json()["error"]["code"] == "QUOTA_EXCEEDED"

        # Senza Content-Length (chunked)
        def chunks():
            for _ in range(8):
                yield b"y" * 16384

        r = op.post("/v1/memories", headers={**_bearer(lease), "Idempotency-Key": "big2"}, content=chunks())
        assert r.status_code == 429
    assert h.ctx.limiter._total == 0


def test_body_reader_stops_at_first_byte_over_limit():
    """Stream senza Content-Length da 2 MB: la lettura si ferma appena oltre il limite.

    (Con uno stream infinito il vecchio `await request.body()` non cede mai il
    loop e cresce in memoria fino all'uccisione del processo: verificato a mano
    su babdf3e, exit 137. Qui lo stream è finito per non rischiare l'host.)
    """
    pulled = {"n": 0}
    total_chunks = 128

    async def receive():
        pulled["n"] += 1
        return {"type": "http.request", "body": b"z" * 16384, "more_body": pulled["n"] < total_chunks}

    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)
    with pytest.raises(ApiError) as ei:
        asyncio.run(asyncio.wait_for(_read_bounded_body(req), timeout=5))
    assert ei.value.status_code == 429
    assert pulled["n"] == MAX_PAYLOAD_BYTES // 16384 + 1


def test_declared_oversize_content_length_rejected_without_reading():
    pulled = {"n": 0}

    async def receive():
        pulled["n"] += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    hdrs = [(b"content-length", str(MAX_PAYLOAD_BYTES + 1).encode())]
    req = Request({"type": "http", "method": "POST", "path": "/", "headers": hdrs}, receive)
    with pytest.raises(ApiError):
        asyncio.run(_read_bounded_body(req))
    assert pulled["n"] == 0


# ── Slot e scadenza legati al thread reale ────────────────────

def test_timeout_keeps_slot_until_thread_ends(tmp_path):
    h = ServerHarness(tmp_path)
    h.ctx.limiter = ConcurrencyLimiter(max_total=16, max_per_sub=1)
    h.ctx.op_timeout_s = 0.3
    gate = threading.Event()
    orig = h.store.search

    def slow_search(*a, **k):
        assert gate.wait(15)
        return orig(*a, **k)

    lease = h.make_lease()
    with patch.object(h.store, "search", side_effect=slow_search), TestClient(h.op_app) as op:
        r1 = op.post("/v1/search", headers=_bearer(lease), json={"query": "x"})
        assert r1.status_code == 503 and r1.json()["error"]["code"] == "DEGRADED"
        # Il thread è ancora vivo: lo slot dello stesso sub resta occupato
        r2 = op.post("/v1/search", headers=_bearer(lease), json={"query": "x"})
        assert r2.status_code == 429 and r2.json()["error"]["code"] == "RATE_LIMITED"
        gate.set()
        assert _wait(lambda: h.ctx.limiter._total == 0)
        h.ctx.op_timeout_s = 10.0
        assert op.post("/v1/search", headers=_bearer(lease), json={"query": "x"}).status_code == 200


def test_write_past_deadline_rolls_back_after_503(tmp_path):
    h = ServerHarness(tmp_path)
    h.ctx.op_timeout_s = 0.3
    slow = _SlowStaging(h)
    md_before = _md_files(h)
    with patch.object(h.store, "_stage_projection", side_effect=slow), TestClient(h.op_app) as op:
        r = op.post(
            "/v1/memories",
            headers={**_bearer(h.make_lease()), "Idempotency-Key": "late"},
            json={"namespace": "project/alpha", "title": "Tardiva", "content": "contenuto sintetico"},
        )
        assert r.status_code == 503
        assert slow.entered.is_set()
        slow.release.set()
        assert _wait(lambda: h.ctx.limiter._total == 0)
    # Su disco: nessun record, nessuna proiezione, nessun temporaneo
    assert _memory_rows(h) == 0
    assert _md_files(h) == md_before
    assert _staging_files(h) == []


# ── Revoca e STOP reali durante una scrittura lenta ───────────

def test_real_revocation_during_slow_write_aborts_commit(tmp_path):
    """Un solo client = un solo event loop, come `run_dual_server`."""
    from wadachi.auth import parse_and_validate_lease

    h = ServerHarness(tmp_path)
    slow = _SlowStaging(h)
    lease = h.make_lease(jti="lease_slow")
    claims = parse_and_validate_lease(lease, h.ctx.broker_keyring)
    md_before = _md_files(h)
    res_w: dict = {}
    res_r: dict = {}
    res_s: dict = {}

    with patch.object(h.store, "_stage_projection", side_effect=slow), TestClient(h.op_app) as op:

        def write():
            r = op.post(
                "/v1/memories",
                headers={**_bearer(lease), "Idempotency-Key": "slow-1"},
                json={"namespace": "project/alpha", "title": "Lenta", "content": "contenuto sintetico lento"},
            )
            res_w["status"], res_w["body"] = r.status_code, r.json()

        def revoke():
            tok = h.make_revocation_token(plane="op", command={"lease_ids": ["lease_slow"]})
            res_r["status"] = op.post("/v1/internal/revocations", headers=_bearer(tok)).status_code

        def denied_search():
            res_s["status"] = op.post("/v1/search", headers=_bearer(lease), json={"query": "x"}).status_code

        tw = threading.Thread(target=write)
        tw.start()
        assert slow.entered.wait(10)
        tr = threading.Thread(target=revoke)
        tr.start()
        # La revoca vale subito (RAM), mentre lo scrittore tiene ancora la transazione
        assert _wait(lambda: "lease_slow" in h.store._revoked_leases_ram)
        t0 = time.monotonic()
        with pytest.raises(Exception):
            h.store.check_operational_access(claims, is_write=False)
        assert time.monotonic() - t0 < 0.5
        # Un diniego in attesa di audit non ferma il loop condiviso
        tq = threading.Thread(target=denied_search)
        tq.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        assert op.get("/v1/health").status_code == 200
        assert time.monotonic() - t0 < 2.0
        assert "status" not in res_w  # lo scrittore è ancora fermo
        slow.release.set()
        for t in (tw, tr, tq):
            t.join(15)

    assert res_w["status"] == 401 and res_w["body"]["error"]["code"] == "LEASE_REVOKED"
    assert res_r["status"] == 200
    assert res_s["status"] == 401
    assert _memory_rows(h) == 0
    assert _md_files(h) == md_before
    assert _staging_files(h) == []
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT 1 FROM revoked_leases WHERE target='lease_slow'").fetchone()


def test_real_stop_during_slow_write_and_delete(tmp_path):
    h = ServerHarness(tmp_path)
    lease = h.make_lease()
    with TestClient(h.op_app) as op:
        uid = op.post(
            "/v1/memories",
            headers={**_bearer(lease), "Idempotency-Key": "keep"},
            json={"namespace": "project/alpha", "title": "Resta", "content": "contenuto sintetico"},
        ).json()["data"]["uid"]
    log_before = h.tombstone_log.read_bytes()

    # Una cancellazione ferma dentro la transazione; poi STOP firmato dal piano admin
    gate_entered, gate_release = threading.Event(), threading.Event()
    orig_purge = h.store._purge_uid_in_tx

    def slow_purge(*a, **k):
        gate_entered.set()
        assert gate_release.wait(15)
        return orig_purge(*a, **k)

    res_d: dict = {}
    res_s: dict = {}

    def delete():
        r = TestClient(h.op_app).delete(f"/v1/memories/{uid}", headers=_bearer(lease))
        res_d["status"], res_d["body"] = r.status_code, r.json()

    def stop():
        tok = h.make_emergency_stop_token(command={"stop_id": "stop_slow"})
        res_s["status"] = TestClient(h.admin_app).post("/v1/internal/emergency-stop", headers=_bearer(tok)).status_code

    with patch.object(h.store, "_purge_uid_in_tx", side_effect=slow_purge):
        td = threading.Thread(target=delete)
        td.start()
        assert gate_entered.wait(10)
        ts = threading.Thread(target=stop)
        ts.start()
        assert _wait(lambda: h.store.current_effective_state() == "EMERGENCY_STOP")
        # Piano admin reattivo mentre lo scrittore è fermo
        t0 = time.monotonic()
        assert TestClient(h.admin_app).get("/v1/health").status_code == 200
        assert time.monotonic() - t0 < 2.0
        gate_release.set()
        td.join(15)
        ts.join(15)

    assert res_d["status"] == 503 and res_d["body"]["error"]["code"] == "EMERGENCY_STOP_ACTIVE"
    assert res_s["status"] == 200
    # La memoria c'è ancora e il registro tombstone non ha ricevuto nulla
    assert _memory_rows(h) == 1
    assert h.tombstone_log.read_bytes() == log_before
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0] == 0
