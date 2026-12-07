"""Test di sicurezza W-P1.1: JWS/Ed25519 (§3.2), Revoca (§3.3–3.4), Heartbeat/Stati (§3.5),
Kill-Switch (§3.6), Admin Token (§3.7), Keyring JWKS (§3.8).

Copre tutti i test negativi §9 relativi ad autenticazione, revoca e stato di sistema.
"""

from __future__ import annotations

import base64
import json
import time

import jwt
import pytest
from starlette.testclient import TestClient

from tests.server_test_helpers import KeyPair, ServerHarness
from wadachi.auth import Ed25519Keyring, KeyringError
from wadachi.http_server import ServerContext, create_admin_app, create_op_app
from wadachi.server_store import ServerStore


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unsigned_none_jwt(payload: dict) -> str:
    hdr = _b64u(json.dumps({"alg": "none", "typ": "wadachi-lease+jwt", "kid": "broker-2026-01"}).encode())
    body = _b64u(json.dumps(payload).encode())
    return f"{hdr}.{body}."


# ── §3.2 Validazione JWS in 10 passi (test negativi obbligatori) ──

def test_jws_valid_lease_accepted(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    token = h.make_lease()
    r = op.post(
        "/v1/search",
        headers={"Authorization": f"Bearer {token}", "X-Policy-Version": "pol-1"},
        json={"query": "anything"},
    )
    assert r.status_code == 200
    assert r.headers["X-Correlation-Id"] == "corr_01"
    assert r.headers["X-Policy-Version"] == "pol-1"


def test_jws_rejects_alg_none(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    now = int(time.time())
    tok = _unsigned_none_jwt({
        "iss": "paios-broker", "aud": "wadachi-op", "jti": "l1", "sub": "agent:x",
        "task_id": "t1", "correlation_id": "c1", "policy_version": "pol-1",
        "epoch": 1, "iat": now, "nbf": now, "exp": now + 60, "grants": [],
    })
    r = op.post("/v1/search", headers={"Authorization": f"Bearer {tok}"}, json={"query": "x"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "AUTH_INVALID"


def test_jws_rejects_hs256_algorithm_confusion_with_pubkey_bytes(tmp_path):
    """Attacco classico HS256 firmato usando i byte grezzi della chiave pubblica Ed25519."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    now = int(time.time())
    payload = {
        "iss": "paios-broker", "aud": "wadachi-op", "jti": "l-hs", "sub": "agent:x",
        "task_id": "t1", "correlation_id": "c1", "policy_version": "pol-1",
        "epoch": 1, "iat": now, "nbf": now, "exp": now + 60,
        "grants": [{"namespace": "project/alpha", "capabilities": ["read"], "max_sensitivity": "internal"}],
    }
    tok = jwt.encode(
        payload,
        h.broker_key.raw_pub,
        algorithm="HS256",
        headers={"alg": "HS256", "typ": "wadachi-lease+jwt", "kid": h.broker_key.kid},
    )
    r = op.post("/v1/search", headers={"Authorization": f"Bearer {tok}"}, json={"query": "x"})
    assert r.status_code == 401


def test_jws_rejects_unknown_kid_and_forbidden_headers(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)

    # kid sconosciuto
    other = KeyPair("unknown-kid-99")
    tok_unknown = h.make_lease(key=other)
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok_unknown}"}, json={"query": "x"}).status_code == 401

    # header vietati: jwk, jku, x5u, x5c, crit
    for hdr_name, hdr_val in [
        ("jwk", h.broker_key.jwk_dict()),
        ("jku", "https://evil.example/jwks.json"),
        ("x5u", "https://evil.example/cert.pem"),
        ("x5c", ["AAAA"]),
        ("crit", ["exp"]),
    ]:
        tok = h.make_lease(extra_headers={hdr_name: hdr_val})
        r = op.post("/v1/search", headers={"Authorization": f"Bearer {tok}"}, json={"query": "x"})
        assert r.status_code == 401, f"header {hdr_name} doveva essere rifiutato"


def test_jws_rejects_excessive_ttl_future_nbf_wrong_aud_iss_typ_and_sovereign_key(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)

    # exp - iat > 900s
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(ttl=901)}"}, json={"query": "x"}).status_code == 401
    # nbf futuro (oltre skew 30s)
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(nbf_offset=120)}"}, json={"query": "x"}).status_code == 401
    # aud errata
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(aud='wadachi-admin')}"}, json={"query": "x"}).status_code == 401
    # iss errato
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(iss='paios-sovereign')}"}, json={"query": "x"}).status_code == 401
    # typ errato
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(typ='JWT')}"}, json={"query": "x"}).status_code == 401
    # chiave Sovereign usata per firmare un lease operativo → RIFIUTATA!
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(key=h.sovereign_key)}"}, json={"query": "x"}).status_code == 401
    # X-Policy-Version incoerente → 400
    r = op.post(
        "/v1/search",
        headers={"Authorization": f"Bearer {h.make_lease(policy_version='pol-1')}", "X-Policy-Version": "pol-FAKE"},
        json={"query": "x"},
    )
    assert r.status_code == 400


def test_jws_rejects_admin_cap_wildcard_over16_grants_and_foreign_agent_write(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)

    # grant con capability admin → intero lease 401
    tok_adm = h.make_lease(grants=[{"namespace": "project/alpha", "capabilities": ["read", "admin"], "max_sensitivity": "internal"}])
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok_adm}"}, json={"query": "x"}).status_code == 401

    # wildcard nel namespace
    tok_wc = h.make_lease(grants=[{"namespace": "project/*", "capabilities": ["read"], "max_sensitivity": "internal"}])
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok_wc}"}, json={"query": "x"}).status_code == 401

    # > 16 grants
    grants17 = [{"namespace": f"project/p{i}", "capabilities": ["read"], "max_sensitivity": "internal"} for i in range(17)]
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(grants=grants17)}"}, json={"query": "x"}).status_code == 401

    # write su agent/<altro> non coincide con sub
    tok_other_agent = h.make_lease(
        sub="agent:claude-code",
        grants=[{"namespace": "agent/codex", "capabilities": ["write"], "max_sensitivity": "internal"}],
    )
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok_other_agent}"}, json={"query": "x"}).status_code == 401

    # write su agent/<self> con sub="agent:claude-code" → accettato
    tok_self_agent = h.make_lease(
        sub="agent:claude-code",
        grants=[{"namespace": "agent/claude-code", "capabilities": ["read", "write"], "max_sensitivity": "internal"}],
    )
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok_self_agent}"}, json={"query": "x"}).status_code == 200


def test_jwks_rejects_private_key_material_and_supports_rotation(tmp_path):
    k1 = KeyPair("k1")
    k2 = KeyPair("k2")
    bad = k1.jwk_dict()
    bad["d"] = "PRIVATE_MATERIAL_MUST_FAIL"
    bad_file = tmp_path / "bad.jwks"
    bad_file.write_text(json.dumps({"keys": [bad]}), encoding="utf-8")
    with pytest.raises(KeyringError):
        Ed25519Keyring.from_file(bad_file)

    # Rotazione seamless con 2 chiavi attive nello stesso JWKS
    rot_file = tmp_path / "rot.jwks"
    rot_file.write_text(json.dumps({"keys": [k1.jwk_dict(), k2.jwk_dict()]}), encoding="utf-8")
    kr = Ed25519Keyring.from_file(rot_file)
    assert kr.get("k1") is not None
    assert kr.get("k2") is not None


# ── §3.3–3.4 Revoca (W03, W25) & Startup Gate ─────────────────

def test_startup_degraded_until_first_heartbeat_with_epoch(tmp_path):
    """§3.3: al boot Wadachi parte in DEGRADED_AWAITING_SUPERVISOR e rifiuta il piano op finché
    non riceve l'heartbeat firmato Sovereign con `min_valid_epoch`."""
    h = ServerHarness(tmp_path, auto_heartbeat=False)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)

    assert op.get("/v1/health").json() == {"status": "degraded"}
    tok_old = h.make_lease(epoch=1)
    r = op.post("/v1/search", headers={"Authorization": f"Bearer {tok_old}"}, json={"query": "x"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "DEGRADED"

    # Heartbeat firmato Sovereign porta min_valid_epoch = 5 → revoca emessa mentre Wadachi era spento!
    hb_cmd = {"seq": 1, "state": "RUNNING", "min_valid_epoch": 5, "policy_version": "pol-5"}
    hb_tok = h.make_heartbeat_token(command=hb_cmd)
    r_hb = ad.post(
        "/v1/internal/heartbeat",
        headers={"Authorization": f"Bearer {hb_tok}"},
        json=hb_cmd,
    )
    assert r_hb.status_code == 200
    assert op.get("/v1/health").json() == {"status": "ok"}

    # Lease emesso con epoch < 5 resta rifiutato (401 LEASE_REVOKED)
    r_old = op.post("/v1/search", headers={"Authorization": f"Bearer {tok_old}"}, json={"query": "x"})
    assert r_old.status_code == 401
    assert r_old.json()["error"]["code"] == "LEASE_REVOKED"

    # Lease con epoch == 5 passa
    tok_new = h.make_lease(epoch=5, policy_version="pol-5")
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {tok_new}"}, json={"query": "x"}).status_code == 200


def test_revocations_by_lease_principal_task_epoch_and_persistence_across_restart(tmp_path):
    """W25: tutte e 4 le forme di revoca + persistenza dopo riavvio + separazione chiavi op/admin."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)

    # 1. Chiave Sovereign NON può chiamare /v1/internal/revocations sul piano op (solo Broker)
    r_wrong = op.post(
        "/v1/internal/revocations",
        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='op', key=h.sovereign_key, command={"lease_ids": ["lease_x"]})}"},
        json={"lease_ids": ["lease_x"]},
    )
    assert r_wrong.status_code == 401
    # E chiave Broker NON può chiamare /v1/internal/revocations sul piano admin (solo Sovereign)
    r_wrong2 = ad.post(
        "/v1/internal/revocations",
        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='admin', key=h.broker_key, command={"lease_ids": ["lease_x"]})}"},
        json={"lease_ids": ["lease_x"]},
    )
    assert r_wrong2.status_code == 401

    # 2. Revoca per lease_id sul piano op (firmato Broker)
    l_id = h.make_lease(jti="lease_target_1")
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {l_id}"}, json={"query": "x"}).status_code == 200
    r_rev = op.post(
        "/v1/internal/revocations",
        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='op', command={"lease_ids": ["lease_target_1"]})}"},
        json={"lease_ids": ["lease_target_1"]},
    )
    assert r_rev.status_code == 200
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {l_id}"}, json={"query": "x"}).status_code == 401

    # 3. Revoca per principal: invalida iat <= revoked_at, ma un nuovo lease (iat > revoked_at) passa
    l_old_sub = h.make_lease(sub="agent:worker-a", iat_offset=-10)
    rev_ts = int(time.time())
    op.post(
        "/v1/internal/revocations",
        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='op', command={"principals": [{"sub": "agent:worker-a", "revoked_at": rev_ts}]})}"},
        json={"principals": [{"sub": "agent:worker-a", "revoked_at": rev_ts}]},
    )
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {l_old_sub}"}, json={"query": "x"}).status_code == 401
    l_new_sub = h.make_lease(sub="agent:worker-a", iat_offset=5)
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {l_new_sub}"}, json={"query": "x"}).status_code == 200

    # 4. Revoca per task_id + epoch monotono (non decrementabile)
    l_task = h.make_lease(task_id="task_doomed")
    op.post(
        "/v1/internal/revocations",
        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='op', command={"task_ids": ["task_doomed"], "min_valid_epoch": 3})}"},
        json={"task_ids": ["task_doomed"], "min_valid_epoch": 3},
    )
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {l_task}"}, json={"query": "x"}).status_code == 401
    # Tentativo di decrementare min_valid_epoch → 409 EPOCH_REGRESSION
    r_dec = op.post(
        "/v1/internal/revocations",
        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='op', command={"min_valid_epoch": 2})}"},
        json={"min_valid_epoch": 2},
    )
    assert r_dec.status_code == 409

    # 5. Restart simulato: le revoche sopravvivono in SQLite (W25)!
    store2 = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    ctx2 = ServerContext(
        store2,
        broker_keyring=Ed25519Keyring.from_file(h.broker_jwks_path),
        sovereign_keyring=Ed25519Keyring.from_file(h.sovereign_jwks_path),
    )
    store2.apply_heartbeat(
        {"seq": 99, "state": "RUNNING", "min_valid_epoch": 3, "policy_version": "pol-1"},
        actor="paios-supervisor",
        peer_uid_role="paios-supervisor",
    )
    op2 = TestClient(create_op_app(ctx2))
    assert op2.post("/v1/search", headers={"Authorization": f"Bearer {l_id}"}, json={"query": "x"}).status_code == 401
    assert op2.post("/v1/search", headers={"Authorization": f"Bearer {l_task}"}, json={"query": "x"}).status_code == 401


def test_in_flight_revocation_blocks_rest_and_mcp_sse_and_mcp_session_id_is_not_auth(tmp_path):
    """W03: revoca durante search/context/streaming blocca la risposta (zero dati restituiti)."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)

    # Mcp-Session-Id senza Bearer valido → 401 (mai credenziale §3.4)
    r_no_auth = op.post(
        "/mcp",
        headers={"Mcp-Session-Id": "sess-12345"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r_no_auth.status_code == 401

    # Inserisci una memoria visibile
    tok_setup = h.make_lease(jti="lease_setup")
    r_c = op.post(
        "/v1/memories",
        headers={"Authorization": f"Bearer {tok_setup}", "Idempotency-Key": "ik-w03"},
        json={"namespace": "project/alpha", "title": "Segreto progetto", "content": "architettura interna alpha"},
    )
    assert r_c.status_code == 201

    # Revoca in-flight su REST (/v1/search) subito prima di serializzare la risposta
    tok_victim = h.make_lease(jti="lease_inflight_rest")
    h.ctx.pre_response_hook = lambda lease: h.store.apply_revocations(
        {"lease_ids": [lease.jti]}, actor="paios-broker", peer_uid_role="paios-broker"
    )
    r_search = op.post(
        "/v1/search",
        headers={"Authorization": f"Bearer {tok_victim}"},
        json={"query": "architettura"},
    )
    assert r_search.status_code == 401
    assert r_search.json()["error"]["code"] == "LEASE_REVOKED"
    assert "architettura" not in r_search.text

    # Revoca tra chunk 1 (progress) e chunk 2 (dati) nello streaming MCP SSE!
    calls = {"n": 0}
    tok_sse = h.make_lease(jti="lease_inflight_sse")

    def _revoke_on_third_check(lease):
        calls["n"] += 1
        # check 1 = prima di aprire stream, check 2 = prima chunk progress, check 3 = prima chunk dati
        if calls["n"] >= 3:
            h.store.apply_revocations(
                {"lease_ids": [lease.jti]}, actor="paios-broker", peer_uid_role="paios-broker"
            )

    h.ctx.pre_response_hook = _revoke_on_third_check
    r_sse = op.post(
        "/mcp",
        headers={"Authorization": f"Bearer {tok_sse}", "Accept": "text/event-stream"},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "recall", "arguments": {"query": "architettura"}, "_meta": {"progressToken": "p-1"}}},
    )
    assert r_sse.status_code == 200
    # Chunk di progress emesso, ma il chunk con i dati NON deve essere emesso!
    assert "notifications/progress" in r_sse.text
    assert "architettura interna alpha" not in r_sse.text


# ── §3.5 Heartbeat, FROZEN, Timeout, Corrupt State ────────────

def test_heartbeat_seq_frozen_timeout_and_corrupt_state(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    lease = h.make_lease()

    # seq ripetuto/decrescente → 409 STALE_HEARTBEAT
    r_stale = ad.post(
        "/v1/internal/heartbeat",
        headers={"Authorization": f"Bearer {h.make_heartbeat_token(command={"seq": 1, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"})}"},
        json={"seq": 1, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"},
    )
    assert r_stale.status_code == 409

    # Stato FROZEN → letture 200, scritture 503 FROZEN
    r_frz = ad.post(
        "/v1/internal/heartbeat",
        headers={"Authorization": f"Bearer {h.make_heartbeat_token(command={"seq": 2, "state": "FROZEN", "min_valid_epoch": 1, "policy_version": "pol-1"})}"},
        json={"seq": 2, "state": "FROZEN", "min_valid_epoch": 1, "policy_version": "pol-1"},
    )
    assert r_frz.status_code == 200
    assert op.get("/v1/health").json() == {"status": "frozen"}
    assert op.post("/v1/search", headers={"Authorization": f"Bearer {lease}"}, json={"query": "x"}).status_code == 200
    r_wr = op.post(
        "/v1/memories",
        headers={"Authorization": f"Bearer {lease}", "Idempotency-Key": "ik-frz"},
        json={"namespace": "project/alpha", "title": "t", "content": "c"},
    )
    assert r_wr.status_code == 503
    assert r_wr.json()["error"]["code"] == "FROZEN"

    # Torna RUNNING poi simula timeout heartbeat > 15s → 503 DEGRADED
    ad.post(
        "/v1/internal/heartbeat",
        headers={"Authorization": f"Bearer {h.make_heartbeat_token(command={"seq": 3, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"})}"},
        json={"seq": 3, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1"},
    )
    h.store._last_heartbeat_mono -= 20.0
    r_deg = op.post("/v1/search", headers={"Authorization": f"Bearer {lease}"}, json={"query": "x"})
    assert r_deg.status_code == 503
    assert r_deg.json()["error"]["code"] == "DEGRADED"

    # system_state corrotto al riavvio → EMERGENCY_STOP (fail-closed)
    with h.store.store._write() as conn:
        conn.execute("INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('state', 'CORRUPT_XYZ', '2026-12-06T00:00:00Z')")
    store_bad = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    assert store_bad.health_status_string() == "emergency_stop"

    # Keyring corrotto su SIGHUP reload → EMERGENCY_STOP
    h.broker_jwks_path.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(KeyringError):
        h.ctx.reload_keyrings()
    assert h.store.health_status_string() == "emergency_stop"


# ── §3.6 Kill-Switch Sovereign (W18, A52) ─────────────────────

def test_emergency_stop_fail_safe_asymmetry_persistence_and_strict_resume(tmp_path):
    """W18 / A52: stop accettato anche con clock sfasato (exp scaduto), sopravvive a restart;
    resume rifiutato con stop_id errato, nonce riusato, chiave Broker, senza step_up o TTL > 120s."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)

    # Chiave Broker NON può attivare emergency-stop
    r_brk = ad.post(
        "/v1/internal/emergency-stop",
        headers={"Authorization": f"Bearer {h.make_emergency_stop_token(key=h.broker_key, command={"stop_id": "stop_bad"})}"},
        json={"stop_id": "stop_bad"},
    )
    assert r_brk.status_code == 401

    # Emergency-stop con exp scaduto da 1 ora (clock sfasato) → ACCETTATO (asimmetria fail-safe §3.6!)
    r_stop = ad.post(
        "/v1/internal/emergency-stop",
        headers={"Authorization": f"Bearer {h.make_emergency_stop_token(exp_offset=-3600, command={"stop_id": "stop_01", "reason": "incidente test"})}"},
        json={"stop_id": "stop_01", "reason": "incidente test"},
    )
    assert r_stop.status_code == 200
    assert op.get("/v1/health").json() == {"status": "emergency_stop"}

    # Qualsiasi richiesta operativa ritorna 503 EMERGENCY_STOP_ACTIVE
    r_op = op.post("/v1/search", headers={"Authorization": f"Bearer {h.make_lease(epoch=10)}"}, json={"query": "x"})
    assert r_op.status_code == 503
    assert r_op.json()["error"]["code"] == "EMERGENCY_STOP_ACTIVE"

    # Heartbeat RUNNING NON sblocca mai EMERGENCY_STOP!
    ad.post(
        "/v1/internal/heartbeat",
        headers={"Authorization": f"Bearer {h.make_heartbeat_token(command={"seq": 50, "state": "RUNNING", "min_valid_epoch": 2, "policy_version": "pol-1"})}"},
        json={"seq": 50, "state": "RUNNING", "min_valid_epoch": 2, "policy_version": "pol-1"},
    )
    assert op.get("/v1/health").json() == {"status": "emergency_stop"}

    # Restart dopo crash (kill -9 simulato): EMERGENCY_STOP sopravvive in SQLite!
    store2 = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    assert store2.health_status_string() == "emergency_stop"
    ctx2 = ServerContext(
        store2,
        broker_keyring=Ed25519Keyring.from_file(h.broker_jwks_path),
        sovereign_keyring=Ed25519Keyring.from_file(h.sovereign_jwks_path),
    )
    op2 = TestClient(create_op_app(ctx2))
    ad2 = TestClient(create_admin_app(ctx2))

    # Resume negativi obbligatori:
    # 1. stop_id sbagliato → 409
    assert ad2.post(
        "/v1/internal/resume",
        headers={"Authorization": f"Bearer {h.make_resume_token(stop_id='stop_OLD', nonce='n1')}"},
    ).status_code == 409
    # 2. chiave Broker → 401
    assert ad2.post(
        "/v1/internal/resume",
        headers={"Authorization": f"Bearer {h.make_resume_token(stop_id='stop_01', nonce='n2', key=h.broker_key)}"},
    ).status_code == 401
    # 3. senza step_up → 403
    assert ad2.post(
        "/v1/internal/resume",
        headers={"Authorization": f"Bearer {h.make_resume_token(stop_id='stop_01', nonce='n3', amr=['session'])}"},
    ).status_code == 403
    # 4. TTL > 120s → 401
    assert ad2.post(
        "/v1/internal/resume",
        headers={"Authorization": f"Bearer {h.make_resume_token(stop_id='stop_01', nonce='n4', ttl=300)}"},
    ).status_code == 401

    # Resume valido → 200 + sistema torna RUNNING
    r_ok = ad2.post(
        "/v1/internal/resume",
        headers={"Authorization": f"Bearer {h.make_resume_token(stop_id='stop_01', nonce='nonce_valid_1')}"},
    )
    assert r_ok.status_code == 200
    assert op2.get("/v1/health").json() == {"status": "ok"}

    # Nuovo stop e tentativo di riusare lo STESSO nonce `nonce_valid_1` → 409 NONCE_REPLAY!
    ad2.post(
        "/v1/internal/emergency-stop",
        headers={"Authorization": f"Bearer {h.make_emergency_stop_token(command={"stop_id": "stop_02"})}"},
        json={"stop_id": "stop_02"},
    )
    r_replay = ad2.post(
        "/v1/internal/resume",
        headers={"Authorization": f"Bearer {h.make_resume_token(stop_id='stop_02', nonce='nonce_valid_1')}"},
    )
    assert r_replay.status_code == 409
    assert r_replay.json()["error"]["code"] == "NONCE_REPLAY"


# ── §3.7 Admin Token (single-use, req_digest, step_up, export path) ──

def test_admin_token_single_use_digest_ttl_step_up_and_export_path(tmp_path):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)

    # 1. Export senza step_up → 403
    body = b"{}"
    tok_no_su = h.make_admin_token(method="POST", path="/v1/admin/exports", body=body, step_up=False)
    r = ad.post("/v1/admin/exports", headers={"Authorization": f"Bearer {tok_no_su}"}, content=body)
    assert r.status_code == 403

    # 2. Export con path fornito dal client → 400
    bad_body = json.dumps({"path": "/tmp/evil"}).encode()
    tok_bad_path = h.make_admin_token(method="POST", path="/v1/admin/exports", body=bad_body, step_up=True)
    r = ad.post("/v1/admin/exports", headers={"Authorization": f"Bearer {tok_bad_path}"}, content=bad_body)
    assert r.status_code == 400

    # 3. Digest non corrispondente al corpo → 403
    tok_bad_dig = h.make_admin_token(
        method="POST", path="/v1/admin/exports", body=body, step_up=True, override_digest="0" * 64
    )
    r = ad.post("/v1/admin/exports", headers={"Authorization": f"Bearer {tok_bad_dig}"}, content=body)
    assert r.status_code == 403

    # 4. TTL > 60s → 401
    tok_long = h.make_admin_token(method="POST", path="/v1/admin/exports", body=body, step_up=True, ttl=120)
    r = ad.post("/v1/admin/exports", headers={"Authorization": f"Bearer {tok_long}"}, content=body)
    assert r.status_code == 401

    # 5. Export valido → 200 e scrive SOLO in export_dir; replay dello STESSO jti → 401!
    tok_ok = h.make_admin_token(method="POST", path="/v1/admin/exports", body=body, step_up=True, jti="adm_once_1")
    r1 = ad.post("/v1/admin/exports", headers={"Authorization": f"Bearer {tok_ok}"}, content=body)
    assert r1.status_code == 200
    export_id = r1.json()["data"]["export_id"]
    assert (h.export_dir / export_id / "MANIFEST.json").is_file()

    r2 = ad.post("/v1/admin/exports", headers={"Authorization": f"Bearer {tok_ok}"}, content=body)
    assert r2.status_code == 401
