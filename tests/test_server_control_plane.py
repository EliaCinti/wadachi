"""Piano di controllo dopo la review W-P1.1: W11-05, W11-06, W11-07, W11-16.

Tutto su brain sintetici (`tmp_path` + marker `.synthetic-brain` dell'harness).
"""

from __future__ import annotations

import time

from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from wadachi.server_store import ServerStore


def _restart(h: ServerHarness) -> ServerStore:
    return ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _search(op: TestClient, lease: str, **headers: str):
    return op.post("/v1/search", headers={**_bearer(lease), **headers}, json={"query": "x"})


# ── W11-05: si applica solo il comando firmato ────────────────

def test_heartbeat_body_must_match_signed_command_without_mutation(tmp_path):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    seq0, epoch0 = h.store._last_heartbeat_seq, h.store._min_valid_epoch

    signed = {"seq": 10, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"}
    forged = {**signed, "min_valid_epoch": 0, "state": "FROZEN"}
    r = ad.post("/v1/internal/heartbeat", headers=_bearer(h.make_heartbeat_token(command=signed)), json=forged)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PAYLOAD"
    assert (h.store._last_heartbeat_seq, h.store._min_valid_epoch) == (seq0, epoch0)
    assert h.store.current_effective_state() == "RUNNING"

    # Comando solo nel body, token senza comando: 400, nessun effetto
    r = ad.post("/v1/internal/heartbeat", headers=_bearer(h.make_heartbeat_token()), json=signed)
    assert r.status_code == 400
    assert h.store._last_heartbeat_seq == seq0

    # Claim sconosciuto nel comando firmato: 400
    r = ad.post(
        "/v1/internal/heartbeat",
        headers=_bearer(h.make_heartbeat_token(command={**signed, "grant_all": True})),
    )
    assert r.status_code == 400
    assert h.store._last_heartbeat_seq == seq0

    # issued_at diverso da iat: 400 (una sola verità temporale, quella firmata)
    r = ad.post(
        "/v1/internal/heartbeat",
        headers=_bearer(h.make_heartbeat_token(command={**signed, "issued_at": 1})),
    )
    assert r.status_code == 400

    # Body vuoto: vale il comando firmato. Body identico: idem.
    r = ad.post("/v1/internal/heartbeat", headers=_bearer(h.make_heartbeat_token(command=signed)))
    assert r.status_code == 200 and r.json()["data"]["seq"] == 10
    nxt = {**signed, "seq": 11}
    r = ad.post("/v1/internal/heartbeat", headers=_bearer(h.make_heartbeat_token(command=nxt)), json=nxt)
    assert r.status_code == 200


def test_revocation_applies_only_signed_targets(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    lease_a = h.make_lease(jti="lease_A")
    lease_b = h.make_lease(jti="lease_B")

    tok = h.make_revocation_token(plane="op", command={"lease_ids": ["lease_A"]})
    r = op.post("/v1/internal/revocations", headers=_bearer(tok), json={"lease_ids": ["lease_B"]})
    assert r.status_code == 400
    # Nessuna mutazione: né il bersaglio firmato né quello del body
    assert _search(op, lease_a).status_code == 200
    assert _search(op, lease_b).status_code == 200
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM revoked_leases").fetchone()[0] == 0

    # Revoca firmata senza alcuna forma restrittiva: 400
    r = op.post("/v1/internal/revocations", headers=_bearer(h.make_revocation_token(plane="op", command={"reason": "x"})))
    assert r.status_code == 400

    r = op.post("/v1/internal/revocations", headers=_bearer(tok))
    assert r.status_code == 200
    assert _search(op, lease_a).status_code == 401
    assert _search(op, lease_b).status_code == 200


def test_stop_and_resume_bind_body_to_signed_command(tmp_path):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)

    tok = h.make_emergency_stop_token(command={"stop_id": "stop_A"})
    r = ad.post("/v1/internal/emergency-stop", headers=_bearer(tok), json={"stop_id": "stop_B"})
    assert r.status_code == 400
    assert h.store.current_effective_state() == "RUNNING"

    # Asimmetria fail-safe conservata: token scaduto da un'ora, comando firmato → 200
    tok_old = h.make_emergency_stop_token(exp_offset=-3600, command={"stop_id": "stop_A", "issued_at": 1})
    r = ad.post("/v1/internal/emergency-stop", headers=_bearer(tok_old))
    assert r.status_code == 200
    assert h.store.current_effective_state() == "EMERGENCY_STOP"

    # Resume: body con un nonce diverso da quello firmato → 400, resta fermo
    rtok = h.make_resume_token(stop_id="stop_A", nonce="n-signed")
    r = ad.post("/v1/internal/resume", headers=_bearer(rtok), json={"stop_id": "stop_A", "nonce": "n-other"})
    assert r.status_code == 400
    assert h.store.current_effective_state() == "EMERGENCY_STOP"
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM used_nonces WHERE scope='resume'").fetchone()[0] == 0

    r = ad.post("/v1/internal/resume", headers=_bearer(rtok))
    assert r.status_code == 200


# ── W11-06: revoche monotone su disco come in RAM ─────────────

def _denied(op: TestClient, leases: dict[str, str]) -> set[str]:
    return {name for name, tok in leases.items() if _search(op, tok).status_code == 401}


def test_out_of_order_and_duplicate_revocations_survive_restart(tmp_path):
    from wadachi.auth import Ed25519Keyring
    from wadachi.http_server import ServerContext, create_op_app

    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    now = int(time.time())
    t_old, t_new = now - 200, now - 20

    leases = {
        "p_before_old": h.make_lease(sub="agent:p", iat_offset=-300),
        "p_between": h.make_lease(sub="agent:p", iat_offset=-100),
        "p_after": h.make_lease(sub="agent:p", iat_offset=5),
        "t_between": h.make_lease(task_id="task_T", iat_offset=-100),
        "t_after": h.make_lease(task_id="task_T", iat_offset=5),
        "other": h.make_lease(sub="agent:q", task_id="task_U"),
    }

    def revoke(cmd):
        tok = h.make_revocation_token(plane="op", command=cmd)
        assert op.post("/v1/internal/revocations", headers=_bearer(tok)).status_code == 200

    # Ordine di consegna: recente, duplicato del recente, poi il più vecchio per ultimo.
    # Con una sostituzione "ultimo vince" il disco resterebbe a t_old.
    revoke({"principals": [{"sub": "agent:p", "revoked_at": t_new}], "task_ids": ["task_T"], "revoked_at": t_new})
    revoke({"principals": [{"sub": "agent:p", "revoked_at": t_new}], "task_ids": ["task_T"], "revoked_at": t_new})
    revoke({"principals": [{"sub": "agent:p", "revoked_at": t_old}], "task_ids": ["task_T"], "revoked_at": t_old})

    before = _denied(op, leases)
    assert before == {"p_before_old", "p_between", "t_between"}

    with h.store.store._conn() as conn:
        rows = {
            (r["kind"], r["target"]): (r["revoked_at"], r["expires_at"])
            for r in conn.execute("SELECT kind, target, revoked_at, expires_at FROM revoked_leases")
        }
    assert rows[("principal", "agent:p")] == (t_new, t_new + 930)
    assert rows[("task", "task_T")] == (t_new, t_new + 930)

    store2 = _restart(h)
    store2.apply_heartbeat(
        {"seq": 99, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"},
        actor="paios-supervisor", peer_uid_role="paios-supervisor",
    )
    ctx2 = ServerContext(
        store2,
        broker_keyring=Ed25519Keyring.from_file(h.broker_jwks_path),
        sovereign_keyring=Ed25519Keyring.from_file(h.sovereign_jwks_path),
    )
    assert _denied(TestClient(create_op_app(ctx2)), leases) == before


def test_lease_revocation_expiry_is_monotone(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    now = int(time.time())
    for rev_at in (now, now - 500, now):
        tok = h.make_revocation_token(plane="op", command={"lease_ids": ["L1"], "revoked_at": rev_at})
        assert op.post("/v1/internal/revocations", headers=_bearer(tok)).status_code == 200
    with h.store.store._conn() as conn:
        exp = conn.execute("SELECT expires_at FROM revoked_leases WHERE kind='lease' AND target='L1'").fetchone()[0]
    assert exp == now + 960 == h.store._revoked_leases_ram["L1"]


# ── W11-07: STOP idempotente per stop_id ──────────────────────

def test_duplicate_stop_keeps_epoch_and_identity_also_after_restart(tmp_path):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)

    def stop(stop_id: str, client: TestClient = ad):
        tok = h.make_emergency_stop_token(command={"stop_id": stop_id})
        r = client.post("/v1/internal/emergency-stop", headers=_bearer(tok))
        assert r.status_code == 200
        return r.json()["data"]

    first = stop("stop_A")
    again = stop("stop_A")
    assert again["min_valid_epoch"] == first["min_valid_epoch"]
    assert again.get("replayed") is True
    assert h.store._min_valid_epoch == first["min_valid_epoch"]
    assert h.store._stop_id == "stop_A"

    # Dopo un riavvio il replay resta senza effetti
    store2 = _restart(h)
    epoch_before = store2._min_valid_epoch
    from wadachi.auth import Ed25519Keyring
    from wadachi.http_server import ServerContext, create_admin_app

    ctx2 = ServerContext(
        store2,
        broker_keyring=Ed25519Keyring.from_file(h.broker_jwks_path),
        sovereign_keyring=Ed25519Keyring.from_file(h.sovereign_jwks_path),
    )
    ad2 = TestClient(create_admin_app(ctx2))
    replay = stop("stop_A", ad2)
    assert replay["min_valid_epoch"] == first["min_valid_epoch"]
    assert store2._min_valid_epoch == epoch_before
    assert store2._stop_id == "stop_A"

    # Uno stop nuovo alza l'epoch; il replay del vecchio non cambia lo stop attivo
    second = stop("stop_B", ad2)
    assert second["min_valid_epoch"] == epoch_before + 1
    stop("stop_A", ad2)
    assert store2._stop_id == "stop_B"
    assert store2._min_valid_epoch == epoch_before + 1

    # Ripreso lo stop B, un suo replay non riattiva lo stop
    rtok = h.make_resume_token(stop_id="stop_B", nonce="nonce-B")
    assert ad2.post("/v1/internal/resume", headers=_bearer(rtok)).status_code == 200
    out = stop("stop_B", ad2)
    assert out["replayed"] is True and "resumed_at" in out
    assert store2._system_state == "RUNNING"
    assert store2._min_valid_epoch == epoch_before + 1


# ── W11-16: precedenza degli errori nell'ordine del §3.2 ──────

def _err(r) -> tuple[int, str, str]:
    e = r.json()["error"]
    return r.status_code, e["code"], e["message"]


def test_jws_double_error_vectors_follow_normative_order(tmp_path):
    from wadachi.auth import AuthError, parse_and_validate_lease
    import pytest

    h = ServerHarness(tmp_path)
    ring = h.ctx.broker_keyring

    def first_error(tok: str) -> str:
        with pytest.raises(AuthError) as ei:
            parse_and_validate_lease(tok, ring)
        return str(ei.value)

    # kid sconosciuto (passo 3) + typ errato (passo 5) → vince il kid
    assert "kid sconosciuto" in first_error(h.make_lease(typ="paios-admin+jwt", extra_headers={"kid": "ignoto"}))
    # firma di un'altra chiave (passo 4) + typ errato (passo 5) → vince la firma
    assert "firma" in first_error(h.make_lease(typ="paios-admin+jwt", key=h.sovereign_key, extra_headers={"kid": "broker-2026-01"}))
    # firma errata (passo 4) + aud errata (passo 5) → vince la firma
    assert "firma" in first_error(h.make_lease(aud="altro", key=h.sovereign_key, extra_headers={"kid": "broker-2026-01"}))
    # iss errato (passo 5) + scaduto (passo 6) → vince iss
    assert "iss" in first_error(h.make_lease(iss="paios-sovereign", iat_offset=-2000))
    # typ errato (passo 5) + scaduto (passo 6) → vince typ
    assert "typ" in first_error(h.make_lease(typ="paios-admin+jwt", iat_offset=-2000))
    # header vietato (passo 2) + kid sconosciuto (passo 3) → vince l'header
    assert "vietato" in first_error(h.make_lease(extra_headers={"kid": "ignoto", "jku": "https://x"}))


def test_policy_header_checked_after_dynamic_steps_rest_and_mcp(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    wrong_pol = {"X-Policy-Version": "pol-OTHER"}

    # Solo l'header sbagliato → 400
    assert _search(op, h.make_lease(), **wrong_pol).status_code == 400

    # Revocato (passo 8) + header sbagliato (passo 10) → 401 LEASE_REVOKED
    revoked = h.make_lease(jti="lease_rev")
    tok = h.make_revocation_token(plane="op", command={"lease_ids": ["lease_rev"]})
    assert op.post("/v1/internal/revocations", headers=_bearer(tok)).status_code == 200
    assert _err(_search(op, revoked, **wrong_pol))[:2] == (401, "LEASE_REVOKED")
    mcp = op.post(
        "/mcp",
        headers={**_bearer(revoked), **wrong_pol},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp.status_code == 401

    # Epoch superato (passo 7) + header sbagliato → 401
    stale = h.make_lease(epoch=0)
    assert _err(_search(op, stale, **wrong_pol))[:2] == (401, "LEASE_REVOKED")

    # EMERGENCY_STOP (passo 9) + header sbagliato → 503
    stok = h.make_emergency_stop_token(command={"stop_id": "stop_pol"})
    assert ad.post("/v1/internal/emergency-stop", headers=_bearer(stok)).status_code == 200
    fresh = h.make_lease(epoch=10)
    assert _err(_search(op, fresh, **wrong_pol))[:2] == (503, "EMERGENCY_STOP_ACTIVE")
    mcp = op.post(
        "/mcp",
        headers={**_bearer(fresh), **wrong_pol},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp.status_code == 503
