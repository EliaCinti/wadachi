"""R2-04: forma wire rigorosa dei comandi JWS del piano di controllo (§§3.3, 3.5–3.6).

Verifica per ogni comando (heartbeat, revocation, emergency_stop, resume):
- tutti i campi elencati dal contratto sono obbligatori (campo mancante → 400);
- qualunque campo in più → 400 (inclusi `revoked_at`, `reason` e voci dict
  dentro `principals` sulle revoche: il cutoff è sempre l'`iat` firmato);
- coerenza interna fra `issued_at`/`expires_at` e `iat`/`exp` (tempi incoerenti → 400);
- asimmetria fail-safe dello STOP: firma valida con `exp` passato o clock
  sfasato ±1 h resta accettata;
- le fixture JSON condivise con Go (`docs/fixtures/control-commands-v1.json`)
  passano end-to-end sugli endpoint reali.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from server_test_helpers import ServerHarness

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "docs" / "fixtures" / "control-commands-v1.json"


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _sign_raw(key, claims: dict, *, typ: str) -> str:
    return key.sign(claims, typ=typ)


# ── Heartbeat (§3.5) ──────────────────────────────────────────

@pytest.mark.parametrize("missing_field", ["seq", "issued_at", "state", "min_valid_epoch", "policy_version"])
def test_heartbeat_requires_all_contract_fields(tmp_path, missing_field):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    now = int(time.time())
    claims = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-supervisor",
        "iat": now, "nbf": now, "exp": now + 60,
        "seq": 2, "issued_at": now, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1",
    }
    claims.pop(missing_field)
    tok = _sign_raw(h.sovereign_key, claims, typ="paios-heartbeat+jwt")
    r = ad.post("/v1/internal/heartbeat", headers=_bearer(tok))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_PAYLOAD"


def test_heartbeat_rejects_extra_field_and_inconsistent_issued_at(tmp_path):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    now = int(time.time())
    base = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-supervisor",
        "iat": now, "nbf": now, "exp": now + 60,
        "seq": 2, "issued_at": now, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1",
    }
    tok_extra = _sign_raw(h.sovereign_key, {**base, "extra": 1}, typ="paios-heartbeat+jwt")
    assert ad.post("/v1/internal/heartbeat", headers=_bearer(tok_extra)).status_code == 400

    tok_skew = _sign_raw(h.sovereign_key, {**base, "issued_at": now - 5}, typ="paios-heartbeat+jwt")
    assert ad.post("/v1/internal/heartbeat", headers=_bearer(tok_skew)).status_code == 400

    tok_empty_pol = _sign_raw(h.sovereign_key, {**base, "policy_version": ""}, typ="paios-heartbeat+jwt")
    assert ad.post("/v1/internal/heartbeat", headers=_bearer(tok_empty_pol)).status_code == 400


# ── Emergency Stop (§3.6) ─────────────────────────────────────

@pytest.mark.parametrize("missing_field", ["stop_id", "nonce", "issued_at", "expires_at", "reason"])
def test_emergency_stop_requires_all_contract_fields(tmp_path, missing_field):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    now = int(time.time())
    claims = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": now, "nbf": now, "exp": now + 60,
        "stop_id": "stop_req", "nonce": "n_stop_1",
        "issued_at": now, "expires_at": now + 60, "reason": "test",
    }
    claims.pop(missing_field)
    tok = _sign_raw(h.sovereign_key, claims, typ="paios-emergency-stop+jwt")
    r = ad.post("/v1/internal/emergency-stop", headers=_bearer(tok))
    assert r.status_code == 400
    assert h.store.current_effective_state() == "RUNNING"


def test_emergency_stop_checks_internal_time_coherence_but_accepts_skewed_clock(tmp_path):
    """Coerenza interna (issued_at==iat, expires_at==exp) obbligatoria; nessun confronto con wall clock."""
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    now = int(time.time())

    # issued_at != iat → 400
    bad_iat = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": now, "exp": now + 60,
        "stop_id": "stop_bad_1", "nonce": "n1",
        "issued_at": now - 10, "expires_at": now + 60, "reason": "test",
    }
    assert ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, bad_iat, typ="paios-emergency-stop+jwt"))).status_code == 400

    # expires_at != exp → 400
    bad_exp = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": now, "exp": now + 60,
        "stop_id": "stop_bad_2", "nonce": "n2",
        "issued_at": now, "expires_at": now + 120, "reason": "test",
    }
    assert ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, bad_exp, typ="paios-emergency-stop+jwt"))).status_code == 400

    # Campo extra → 400
    bad_extra = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": now, "exp": now + 60,
        "stop_id": "stop_bad_3", "nonce": "n3",
        "issued_at": now, "expires_at": now + 60, "reason": "test", "extra": 1,
    }
    assert ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, bad_extra, typ="paios-emergency-stop+jwt"))).status_code == 400
    assert h.store.current_effective_state() == "RUNNING"

    # Clock sfasato -1 ora (exp nel passato) con firma valida e coerenza interna → ACCETTATO!
    t_past = now - 3600
    past_stop = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": t_past, "exp": t_past + 60,
        "stop_id": "stop_past", "nonce": "n_past",
        "issued_at": t_past, "expires_at": t_past + 60, "reason": "clock_behind",
    }
    r_past = ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, past_stop, typ="paios-emergency-stop+jwt")))
    assert r_past.status_code == 200
    assert h.store.current_effective_state() == "EMERGENCY_STOP"

    # Clock sfasato +1 ora (iat nel futuro) con firma valida e coerenza interna → ACCETTATO!
    t_fut = now + 3600
    fut_stop = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": t_fut, "exp": t_fut + 60,
        "stop_id": "stop_future", "nonce": "n_fut",
        "issued_at": t_fut, "expires_at": t_fut + 60, "reason": "clock_ahead",
    }
    r_fut = ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, fut_stop, typ="paios-emergency-stop+jwt")))
    assert r_fut.status_code == 200


# ── Resume (§3.6) ─────────────────────────────────────────────

@pytest.mark.parametrize("missing_field", ["stop_id", "nonce", "issued_at", "expires_at", "approved_by", "amr"])
def test_resume_requires_all_contract_fields(tmp_path, missing_field):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    now = int(time.time())
    stop_claims = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": now, "exp": now + 60,
        "stop_id": "stop_res", "nonce": "n_s",
        "issued_at": now, "expires_at": now + 60, "reason": "test",
    }
    assert ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, stop_claims, typ="paios-emergency-stop+jwt"))).status_code == 200

    res_claims = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "owner",
        "iat": now, "nbf": now, "exp": now + 60,
        "stop_id": "stop_res", "nonce": "n_r",
        "issued_at": now, "expires_at": now + 60,
        "approved_by": "owner", "amr": ["webauthn", "step_up"],
    }
    res_claims.pop(missing_field)
    tok = _sign_raw(h.sovereign_key, res_claims, typ="paios-resume+jwt")
    r = ad.post("/v1/internal/resume", headers=_bearer(tok))
    assert r.status_code in (400, 403)
    if missing_field != "amr":
        assert r.status_code == 400
    assert h.store.current_effective_state() == "EMERGENCY_STOP"


def test_resume_rejects_extra_field_and_inconsistent_times(tmp_path):
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    now = int(time.time())
    stop_claims = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": now, "exp": now + 60,
        "stop_id": "stop_r2", "nonce": "n_s2",
        "issued_at": now, "expires_at": now + 60, "reason": "test",
    }
    assert ad.post("/v1/internal/emergency-stop", headers=_bearer(_sign_raw(h.sovereign_key, stop_claims, typ="paios-emergency-stop+jwt"))).status_code == 200

    base = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "owner",
        "iat": now, "nbf": now, "exp": now + 60,
        "stop_id": "stop_r2", "nonce": "n_r2",
        "issued_at": now, "expires_at": now + 60,
        "approved_by": "owner", "amr": ["webauthn", "step_up"],
    }
    for mutated in (
        {**base, "extra": "nope"},
        {**base, "issued_at": now - 1},
        {**base, "expires_at": now + 59},
    ):
        r = ad.post("/v1/internal/resume", headers=_bearer(_sign_raw(h.sovereign_key, mutated, typ="paios-resume+jwt")))
        assert r.status_code == 400


# ── Revocation (§3.3) ─────────────────────────────────────────

def test_revocation_rejects_extra_fields_and_dict_principals_and_uses_signed_iat(tmp_path):
    """§3.3: solo lease_ids, principals (list[str]), task_ids (list[str]), min_valid_epoch.
    `revoked_at` e `reason` e voci dict dentro `principals` → 400. Cutoff = `iat` firmato."""
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    now = int(time.time())

    # Campo extra `revoked_at` → 400
    tok_rev_at = _sign_raw(h.broker_key, {
        "iss": "paios-broker", "aud": "wadachi-v1", "sub": "paios-broker",
        "iat": now, "nbf": now, "exp": now + 60,
        "lease_ids": ["L1"], "revoked_at": now,
    }, typ="paios-revocation+jwt")
    assert op.post("/v1/internal/revocations", headers=_bearer(tok_rev_at)).status_code == 400

    # Campo extra `reason` → 400
    tok_reason = _sign_raw(h.broker_key, {
        "iss": "paios-broker", "aud": "wadachi-v1", "sub": "paios-broker",
        "iat": now, "nbf": now, "exp": now + 60,
        "lease_ids": ["L1"], "reason": "nota",
    }, typ="paios-revocation+jwt")
    assert op.post("/v1/internal/revocations", headers=_bearer(tok_reason)).status_code == 400

    # Voce dict dentro `principals` → 400 (solo list[str])
    tok_dict_p = _sign_raw(h.broker_key, {
        "iss": "paios-broker", "aud": "wadachi-v1", "sub": "paios-broker",
        "iat": now, "nbf": now, "exp": now + 60,
        "principals": [{"sub": "agent:a", "revoked_at": now}],
    }, typ="paios-revocation+jwt")
    assert op.post("/v1/internal/revocations", headers=_bearer(tok_dict_p)).status_code == 400

    # Lista vuota senza altre forme → 400
    tok_empty = _sign_raw(h.broker_key, {
        "iss": "paios-broker", "aud": "wadachi-v1", "sub": "paios-broker",
        "iat": now, "nbf": now, "exp": now + 60,
        "lease_ids": [],
    }, typ="paios-revocation+jwt")
    assert op.post("/v1/internal/revocations", headers=_bearer(tok_empty)).status_code == 400

    # Cutoff usa l'`iat` firmato del JWS di revoca (NON time.time() del server!)
    cutoff = now - 50
    lease_before = h.make_lease(sub="agent:cutoff", iat_offset=-60)
    lease_exact = h.make_lease(sub="agent:cutoff", iat_offset=-50)
    lease_after = h.make_lease(sub="agent:cutoff", iat_offset=-20)

    tok_ok = _sign_raw(h.broker_key, {
        "iss": "paios-broker", "aud": "wadachi-v1", "sub": "paios-broker",
        "iat": cutoff, "nbf": cutoff, "exp": now + 60,
        "principals": ["agent:cutoff"],
    }, typ="paios-revocation+jwt")
    r_ok = op.post("/v1/internal/revocations", headers=_bearer(tok_ok))
    assert r_ok.status_code == 200

    assert op.post("/v1/search", headers=_bearer(lease_before), json={"query": "x"}).status_code == 401
    assert op.post("/v1/search", headers=_bearer(lease_exact), json={"query": "x"}).status_code == 401
    # Emesso dopo `cutoff` (iat = now - 20 > now - 50): DEVE restare valido!
    assert op.post("/v1/search", headers=_bearer(lease_after), json={"query": "x"}).status_code == 200


# ── Fixture JSON condivise con Go ─────────────────────────────

def test_go_wire_fixtures_execute_end_to_end(tmp_path):
    """Ogni comando nel file fixture JSON condiviso con Go è accettato sugli endpoint reali."""
    doc = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert doc["contract_version"] == "v1.0-frozen"
    cmds = doc["commands"]
    assert set(cmds) == {"heartbeat", "revocation_op", "revocation_admin", "emergency_stop", "resume"}

    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    ad = TestClient(h.admin_app)
    now = int(time.time())

    def _rebase(entry: dict, **overrides) -> tuple[str, dict]:
        reg = dict(entry["registered_claims"])
        cmd = dict(entry["command"])
        ttl = reg["exp"] - reg["iat"]
        reg["iat"] = now
        if "nbf" in reg:
            reg["nbf"] = now
        reg["exp"] = now + ttl
        if "issued_at" in cmd:
            cmd["issued_at"] = now
        if "expires_at" in cmd:
            cmd["expires_at"] = now + ttl
        cmd.update(overrides)
        key = h.broker_key if entry["plane"] == "op" else h.sovereign_key
        tok = key.sign({**reg, **cmd}, typ=entry["header"]["typ"])
        return tok, cmd

    def _path(entry: dict) -> str:
        return entry["endpoint"].split(" ", 1)[1]

    # 1. heartbeat (seq > 1 perché auto_heartbeat usa 1)
    tok, cmd = _rebase(cmds["heartbeat"], seq=2)
    assert ad.post(_path(cmds["heartbeat"]), headers=_bearer(tok), json=cmd).status_code == 200

    # 2. revocation_op
    tok, cmd = _rebase(cmds["revocation_op"])
    assert op.post(_path(cmds["revocation_op"]), headers=_bearer(tok), json=cmd).status_code == 200

    # 3. revocation_admin
    tok, cmd = _rebase(cmds["revocation_admin"])
    assert ad.post(_path(cmds["revocation_admin"]), headers=_bearer(tok), json=cmd).status_code == 200

    # 4. emergency_stop
    tok, cmd = _rebase(cmds["emergency_stop"])
    assert ad.post(_path(cmds["emergency_stop"]), headers=_bearer(tok), json=cmd).status_code == 200

    # 5. resume
    tok, cmd = _rebase(cmds["resume"])
    assert ad.post(_path(cmds["resume"]), headers=_bearer(tok), json=cmd).status_code == 200


# ── R3-02: confronto esatto dei tempi JWS (nessun troncamento al secondo) ──

def test_exact_timestamp_equality_accepts_equivalent_utc_and_rejects_subsecond_drift(tmp_path):
    """R3-02: accetta rappresentazioni UTC esatte equivalenti, rifiuta drift frazionario e naive."""
    from datetime import datetime, timezone

    from wadachi.auth import AuthError, extract_signed_command

    t0 = 1796544000  # 2026-12-06T08:00:00Z
    dt_utc = datetime.fromtimestamp(t0, tz=timezone.utc)
    iso_z = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_off0 = dt_utc.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    iso_off1 = datetime.fromtimestamp(t0 + 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+01:00")
    iso_zero_ms = dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    iso_half_s = dt_utc.strftime("%Y-%m-%dT%H:%M:%S.500Z")
    iso_naive = dt_utc.strftime("%Y-%m-%dT%H:%M:%S")

    base_hb = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-supervisor",
        "iat": t0, "nbf": t0, "exp": t0 + 60,
        "seq": 1, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1",
    }

    # Rappresentazioni esatte equivalenti → accettate
    for ok_val in (t0, iso_z, iso_off0, iso_off1, iso_zero_ms):
        cmd = extract_signed_command({**base_hb, "issued_at": ok_val}, "heartbeat")
        assert cmd["issued_at"] == ok_val

    # Drift sub-secondo o stringa naive → 400 INVALID_PAYLOAD
    for bad_val in (t0 + 0.5, t0 - 0.1, iso_half_s, iso_naive, float("nan"), float("inf")):
        with pytest.raises(AuthError) as ei:
            extract_signed_command({**base_hb, "issued_at": bad_val}, "heartbeat")
        assert ei.value.status_code == 400

    # STOP con clock sfasato (-1h) ma stringhe UTC esatte → accettato; +0.5s su expires_at → 400
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    t_past = int(time.time()) - 3600
    t_past_exp = t_past + 60
    dt_p = datetime.fromtimestamp(t_past, tz=timezone.utc)
    dt_pe = datetime.fromtimestamp(t_past_exp, tz=timezone.utc)

    stop_bad = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": t_past, "exp": t_past_exp,
        "stop_id": "stop_drift", "nonce": "n_drift",
        "issued_at": t_past, "expires_at": t_past_exp + 0.5, "reason": "drift",
    }
    assert ad.post(
        "/v1/internal/emergency-stop",
        headers=_bearer(_sign_raw(h.sovereign_key, stop_bad, typ="paios-emergency-stop+jwt")),
    ).status_code == 400
    assert h.store.current_effective_state() == "RUNNING"

    stop_ok = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": t_past, "exp": t_past_exp,
        "stop_id": "stop_exact_utc", "nonce": "n_exact",
        "issued_at": dt_p.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": dt_pe.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": "clock_skew_exact",
    }
    assert ad.post(
        "/v1/internal/emergency-stop",
        headers=_bearer(_sign_raw(h.sovereign_key, stop_ok, typ="paios-emergency-stop+jwt")),
    ).status_code == 200
    assert h.store.current_effective_state() == "EMERGENCY_STOP"


# ── R4-03: precisione esatta RFC 3339 oltre il microsecondo (nanosecondi) ──

def test_exact_timestamp_equality_preserves_nanosecond_precision(tmp_path):
    """R4-03: nessun troncamento a microsecondi — `.000000000Z` coincide col secondo intero,
    mentre `.000000001Z` (1 ns) o `.0000001Z` (100 ns) è rifiutato con 400 INVALID_PAYLOAD."""
    from datetime import datetime, timezone

    from wadachi.auth import AuthError, extract_signed_command

    t0 = 1796544000  # 2026-12-06T08:00:00Z
    dt_utc = datetime.fromtimestamp(t0, tz=timezone.utc)
    dt_plus1 = datetime.fromtimestamp(t0 + 3600, tz=timezone.utc)

    base_hb = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-supervisor",
        "iat": t0, "nbf": t0, "exp": t0 + 60,
        "seq": 1, "state": "RUNNING", "min_valid_epoch": 1, "policy_version": "pol-1",
    }

    # Zeri esatti ai nanosecondi e offset equivalente → accettati
    for ok_val in (
        dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000000000000Z"),
        dt_plus1.strftime("%Y-%m-%dT%H:%M:%S.000000000+01:00"),
    ):
        cmd = extract_signed_command({**base_hb, "issued_at": ok_val}, "heartbeat")
        assert cmd["issued_at"] == ok_val

    # Qualsiasi frazione non nulla (1 ns, 100 ns, 1 ps, anche con offset) → 400
    for bad_val in (
        dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000000001Z"),
        dt_utc.strftime("%Y-%m-%dT%H:%M:%S.0000001Z"),
        dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000000000001Z"),
        dt_plus1.strftime("%Y-%m-%dT%H:%M:%S.000000001+01:00"),
        "2026-02-30T08:00:00.000000000Z",
    ):
        with pytest.raises(AuthError) as ei:
            extract_signed_command({**base_hb, "issued_at": bad_val}, "heartbeat")
        assert ei.value.status_code == 400

    # STOP con clock sfasato (-1h): 1 ns di drift rifiutato (400), `.000000000Z` accettato (200)
    h = ServerHarness(tmp_path)
    ad = TestClient(h.admin_app)
    t_past = int(time.time()) - 3600
    t_past_exp = t_past + 60
    dt_p = datetime.fromtimestamp(t_past, tz=timezone.utc)
    dt_pe = datetime.fromtimestamp(t_past_exp, tz=timezone.utc)

    stop_ns_bad = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": t_past, "exp": t_past_exp,
        "stop_id": "stop_ns_bad", "nonce": "n_ns_bad",
        "issued_at": dt_p.strftime("%Y-%m-%dT%H:%M:%S.000000001Z"),
        "expires_at": dt_pe.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "reason": "ns_drift",
    }
    assert ad.post(
        "/v1/internal/emergency-stop",
        headers=_bearer(_sign_raw(h.sovereign_key, stop_ns_bad, typ="paios-emergency-stop+jwt")),
    ).status_code == 400
    assert h.store.current_effective_state() == "RUNNING"

    stop_ns_ok = {
        "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-sovereign",
        "iat": t_past, "exp": t_past_exp,
        "stop_id": "stop_ns_ok", "nonce": "n_ns_ok",
        "issued_at": dt_p.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "expires_at": dt_pe.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        "reason": "ns_exact",
    }
    assert ad.post(
        "/v1/internal/emergency-stop",
        headers=_bearer(_sign_raw(h.sovereign_key, stop_ns_ok, typ="paios-emergency-stop+jwt")),
    ).status_code == 200
    assert h.store.current_effective_state() == "EMERGENCY_STOP"
