"""R2-05: precedenza combinata dei dinieghi (passi 7–10 di §3.2 + precedenza globale EMERGENCY_STOP).

Ordine normativo dopo la verifica del token (passi 1–6 in `parse_and_validate_lease`):
  1. EMERGENCY_STOP (precedenza globale §3.5/§3.6: 503 EMERGENCY_STOP_ACTIVE su tutto tranne /v1/health)
  2. scadenza in volo (401 LEASE_REVOKED)
  3. passo 7: epoch < min_valid_epoch (401 LEASE_REVOKED)
  4. passo 8: revoca jti/sub/task_id (401 LEASE_REVOKED)
  5. passo 9: stato operativo (DEGRADED -> 503 DEGRADED; FROZEN su scrittura -> 503 FROZEN)
  6. passo 10: X-Policy-Version incoerente (400 INVALID_PAYLOAD)

Copre tutte le combinazioni rilevanti su REST e `/mcp`.
"""

from __future__ import annotations

from starlette.testclient import TestClient

from server_test_helpers import ServerHarness


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _err(r) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


def _rest_write(op: TestClient, tok: str, **extra_headers: str):
    return op.post(
        "/v1/memories",
        headers={**_bearer(tok), "Idempotency-Key": "ik-prec", **extra_headers},
        json={"namespace": "project/alpha", "title": "t", "content": "c"},
    )


def _rest_read(op: TestClient, tok: str, **extra_headers: str):
    return op.post("/v1/search", headers={**_bearer(tok), **extra_headers}, json={"query": "x"})


def _mcp_write(op: TestClient, tok: str, **extra_headers: str):
    return op.post(
        "/mcp",
        headers={**_bearer(tok), **extra_headers},
        json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "store_memory",
                "arguments": {"namespace": "project/alpha", "title": "t", "content": "c"},
            },
        },
    )


def _mcp_read(op: TestClient, tok: str, **extra_headers: str):
    return op.post(
        "/mcp",
        headers={**_bearer(tok), **extra_headers},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )


def test_frozen_yields_to_revoked_and_stale_epoch_on_rest_and_mcp(tmp_path):
    """In FROZEN, una scrittura con lease revocato (passo 8) o epoch superato (passo 7) dà 401, non 503."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)

    revoked = h.make_lease(jti="lease_rev_frz", epoch=2)
    stale_epoch = h.make_lease(jti="lease_stale_frz", epoch=1)
    valid = h.make_lease(jti="lease_ok_frz", epoch=2)

    # Alza min_valid_epoch a 2 e porta lo stato in FROZEN; revoca anche `lease_rev_frz`
    assert ad.post(
        "/v1/internal/heartbeat",
        headers=_bearer(h.make_heartbeat_token(command={"seq": 2, "state": "FROZEN", "min_valid_epoch": 2, "policy_version": "pol-1"})),
    ).status_code == 200
    assert op.post(
        "/v1/internal/revocations",
        headers=_bearer(h.make_revocation_token(plane="op", command={"lease_ids": ["lease_rev_frz"]})),
    ).status_code == 200

    # Passo 8 (revoca) batte passo 9 (FROZEN) su REST e MCP
    assert _err(_rest_write(op, revoked)) == (401, "LEASE_REVOKED")
    assert _err(_mcp_write(op, revoked)) == (401, "LEASE_REVOKED")

    # Passo 7 (epoch) batte passo 9 (FROZEN) su REST e MCP
    assert _err(_rest_write(op, stale_epoch)) == (401, "LEASE_REVOKED")
    assert _err(_mcp_write(op, stale_epoch)) == (401, "LEASE_REVOKED")

    # Lease valido in FROZEN su scrittura + X-Policy-Version errato → passo 9 (503 FROZEN) batte passo 10 (400)
    assert _err(_rest_write(op, valid, **{"X-Policy-Version": "pol-WRONG"})) == (503, "FROZEN")
    assert _err(_mcp_write(op, valid, **{"X-Policy-Version": "pol-WRONG"})) == (503, "FROZEN")


def test_degraded_yields_to_revoked_and_stale_epoch_on_rest_and_mcp(tmp_path):
    """In DEGRADED (timeout heartbeat), passo 7 (epoch) e passo 8 (revoca) precedono passo 9 (503 DEGRADED)."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)

    revoked = h.make_lease(jti="lease_rev_deg", epoch=2)
    stale_epoch = h.make_lease(jti="lease_stale_deg", epoch=1)
    valid = h.make_lease(jti="lease_ok_deg", epoch=2)

    assert op.post(
        "/v1/internal/revocations",
        headers=_bearer(h.make_revocation_token(plane="op", command={"lease_ids": ["lease_rev_deg"], "min_valid_epoch": 2})),
    ).status_code == 200

    # Simula perdita heartbeat → DEGRADED_NO_SUPERVISOR
    h.store._last_heartbeat_mono -= 25.0

    assert _err(_rest_read(op, revoked)) == (401, "LEASE_REVOKED")
    assert _err(_mcp_read(op, revoked)) == (401, "LEASE_REVOKED")
    assert _err(_rest_read(op, stale_epoch)) == (401, "LEASE_REVOKED")
    assert _err(_mcp_read(op, stale_epoch)) == (401, "LEASE_REVOKED")

    # Lease valido in DEGRADED + X-Policy-Version errato → passo 9 (503 DEGRADED) batte passo 10 (400)
    assert _err(_rest_read(op, valid, **{"X-Policy-Version": "pol-WRONG"})) == (503, "DEGRADED")
    assert _err(_mcp_read(op, valid, **{"X-Policy-Version": "pol-WRONG"})) == (503, "DEGRADED")


def test_emergency_stop_has_global_precedence_after_token_validation_on_rest_and_mcp(tmp_path):
    """EMERGENCY_STOP precede epoch, revoca e X-Policy-Version (§3.5/§3.6), ma un token falso resta 401."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)

    revoked = h.make_lease(jti="lease_rev_stop", epoch=1)
    assert op.post(
        "/v1/internal/revocations",
        headers=_bearer(h.make_revocation_token(plane="op", command={"lease_ids": ["lease_rev_stop"]})),
    ).status_code == 200
    assert ad.post(
        "/v1/internal/emergency-stop",
        headers=_bearer(h.make_emergency_stop_token(command={"stop_id": "stop_prec"})),
    ).status_code == 200

    # Token falso/firmato con chiave errata → 401 AUTH_INVALID (passi 1–6 prima dello STOP)
    forged = h.make_lease(key=h.sovereign_key)
    assert _err(_rest_read(op, forged)) == (401, "AUTH_INVALID")
    assert _err(_mcp_read(op, forged)) == (401, "AUTH_INVALID")

    # Token firmato valido ma revocato + epoch superato + header policy errato → 503 EMERGENCY_STOP_ACTIVE
    assert _err(_rest_read(op, revoked, **{"X-Policy-Version": "pol-WRONG"})) == (503, "EMERGENCY_STOP_ACTIVE")
    assert _err(_mcp_read(op, revoked, **{"X-Policy-Version": "pol-WRONG"})) == (503, "EMERGENCY_STOP_ACTIVE")
    assert _err(_rest_write(op, revoked, **{"X-Policy-Version": "pol-WRONG"})) == (503, "EMERGENCY_STOP_ACTIVE")
    assert _err(_mcp_write(op, revoked, **{"X-Policy-Version": "pol-WRONG"})) == (503, "EMERGENCY_STOP_ACTIVE")


def test_inflight_expiry_precedes_frozen_and_degraded_but_yields_to_emergency_stop(tmp_path):
    """Scadenza in volo (401 LEASE_REVOKED) precede DEGRADED e FROZEN, ma cede a EMERGENCY_STOP."""
    import pytest

    from wadachi.auth import AuthError, parse_and_validate_lease
    from wadachi.server_store import ApiError

    h = ServerHarness(tmp_path)
    lease = parse_and_validate_lease(h.make_lease(epoch=1), h.ctx.broker_keyring)
    after_exp = lease.exp + 35

    # In FROZEN (scrittura): scadenza in volo -> 401 LEASE_REVOKED
    h.send_heartbeat_direct(state="FROZEN", min_valid_epoch=1)
    with pytest.raises(AuthError) as ei:
        h.store.check_operational_access(lease, is_write=True, now=after_exp)
    assert (ei.value.status_code, ei.value.code) == (401, "LEASE_REVOKED")

    # In DEGRADED: scadenza in volo -> 401 LEASE_REVOKED
    h.send_heartbeat_direct(state="RUNNING", min_valid_epoch=1)
    h.store._last_heartbeat_mono -= 25.0
    with pytest.raises(AuthError) as ei:
        h.store.check_operational_access(lease, is_write=False, now=after_exp)
    assert (ei.value.status_code, ei.value.code) == (401, "LEASE_REVOKED")

    # In EMERGENCY_STOP: precedenza globale -> 503 EMERGENCY_STOP_ACTIVE
    h.store.trigger_emergency_stop(
        {"stop_id": "stop_exp", "nonce": "n_e", "issued_at": 1, "expires_at": 2, "reason": "t"},
        actor="paios-sovereign", peer_uid_role="paios-supervisor",
    )
    with pytest.raises(ApiError) as ae:
        h.store.check_operational_access(lease, is_write=False, now=after_exp)
    assert (ae.value.status_code, ae.value.code) == (503, "EMERGENCY_STOP_ACTIVE")


def test_mcp_unknown_method_enforces_policy_header_before_dispatch(tmp_path):
    """R3-03: su metodo MCP sconosciuto, X-Policy-Version errato -> HTTP 400; se valido -> 200/-32601."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease(policy_version="pol-1")

    r_bad = op.post(
        "/mcp",
        headers={**_bearer(tok), "X-Policy-Version": "pol-WRONG"},
        json={"jsonrpc": "2.0", "id": 1, "method": "review/unsupported"},
    )
    assert _err(r_bad) == (400, "INVALID_PAYLOAD")

    r_ok = op.post(
        "/mcp",
        headers={**_bearer(tok), "X-Policy-Version": "pol-1"},
        json={"jsonrpc": "2.0", "id": 1, "method": "review/unsupported"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["error"]["code"] == -32601
