"""W11-12: dinieghi delle scritture registrati dopo il rollback, `seq` dentro
l'hash, continuità verificata e verificatore indipendente.

Il verificatore di questo file usa solo `hashlib` e `json` sulla forma
documentata in `docs/AUDIT_CHAIN.md`: non importa codice di Wadachi.
"""

from __future__ import annotations

import hashlib
import json

from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from wadachi.auth import AuthError

GENESIS = "sha256:" + "0" * 64
FIELDS = (
    "id", "timestamp", "actor", "peer_uid_role", "lease_id", "operation", "object_uid",
    "namespaces", "policy_version", "result", "status_code", "correlation_id", "request_id",
    "prev_hash",
)


def independent_verify(events: list[dict]) -> tuple[bool, str]:
    prev, seq = GENESIS, 1
    for ev in events:
        if ev["seq"] != seq:
            return False, f"seq {ev['seq']} != {seq}"
        if ev["prev_hash"] != prev:
            return False, f"prev_hash rotto a seq {seq}"
        payload = {k: ev[k] for k in FIELDS}
        payload["seq"] = ev["seq"]
        payload["hash_format"] = ev["hash_format"]
        if ev["hash_format"] != 2:
            return False, "formato inatteso"
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        calc = "sha256:" + hashlib.sha256(prev.encode("utf-8") + body).hexdigest()
        if calc != ev["hash"]:
            return False, f"hash errato a seq {seq}"
        prev, seq = ev["hash"], seq + 1
    return True, ""


def _h(tok: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}", **extra}


def _pull(h: ServerHarness, ad: TestClient) -> list[dict]:
    tok = h.make_admin_token(method="GET", path="/v1/admin/audit", body=b"", step_up=False)
    r = ad.get("/v1/admin/audit?after_seq=0&limit=1000", headers=_h(tok))
    assert r.status_code == 200, r.text
    return r.json()["data"]["events"]


def _denies(h: ServerHarness, operation: str, status: int) -> list[dict]:
    return [e for e in h.store.pull_audit_events(after_seq=0, limit=1000)
            if e["operation"] == operation and e["result"] == "deny" and e["status_code"] == status]


def test_write_denials_survive_rollback_once(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    r = op.post("/v1/memories", headers=_h(tok, **{"Idempotency-Key": "a"}),
                json={"namespace": "project/alpha", "title": "Nota", "content": "contenuto sintetico"})
    uid, rev = r.json()["data"]["uid"], r.json()["revision"]

    # 409 OCC: prima l'evento stava nella transazione annullata e spariva
    r = op.patch(f"/v1/memories/{uid}", headers=_h(tok), json={"expected_revision": rev + 5, "content": "x"})
    assert r.status_code == 409
    occ = _denies(h, "PATCH /v1/memories/{uid}", 409)
    assert len(occ) == 1 and occ[0]["object_uid"] == uid and occ[0]["namespaces"] == ["project/alpha"]

    # 404 su patch e delete di un oggetto invisibile
    assert op.patch("/v1/memories/mem_inesistente", headers=_h(tok), json={"expected_revision": 1, "content": "x"}).status_code == 404
    assert op.delete("/v1/memories/mem_inesistente", headers=_h(tok)).status_code == 404
    assert len(_denies(h, "PATCH /v1/memories/{uid}", 404)) == 1
    assert len(_denies(h, "DELETE /v1/memories/{uid}", 404)) == 1

    # Desk: revisione sbagliata (409) registrata
    base = {"namespace": "project/alpha", "slug": "d", "objective": "o", "task_id": "task_01"}
    assert op.post("/v1/handoffs", headers=_h(tok, **{"Idempotency-Key": "d1"}), json=base).status_code == 201
    assert op.post("/v1/handoffs", headers=_h(tok, **{"Idempotency-Key": "d2"}), json={**base, "expected_revision": 9}).status_code == 409
    assert len(_denies(h, "POST /v1/handoffs", 409)) == 1

    ok, at = h.store.verify_audit_chain()
    assert ok, at


def test_lease_revoked_before_commit_is_audited_exactly_once(tmp_path, monkeypatch):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()

    def revoked(lease):
        raise AuthError("LEASE_REVOKED", "lease revocato durante la scrittura", 401)

    monkeypatch.setattr(h.store, "_precommit_guard", revoked)
    r = op.post("/v1/memories", headers=_h(tok, **{"Idempotency-Key": "r"}),
                json={"namespace": "project/alpha", "title": "Nota", "content": "contenuto sintetico"})
    assert r.status_code == 401
    ev = _denies(h, "POST /v1/memories", 401)
    assert len(ev) == 1, ev  # né perso col rollback né duplicato dal gestore HTTP
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0


def test_independent_verifier_and_tampering(tmp_path):
    h = ServerHarness(tmp_path)
    op, ad = TestClient(h.op_app), TestClient(h.admin_app)
    tok = h.make_lease()
    sentinel = "SEGRETO_DI_CONTENUTO_SINTETICO_4242"
    for i in range(3):
        op.post("/v1/memories", headers=_h(tok, **{"Idempotency-Key": f"k{i}"}),
                json={"namespace": "project/alpha", "title": f"Titolo {sentinel}", "content": sentinel})
    op.post("/v1/search", headers=_h(tok), json={"query": sentinel})

    events = _pull(h, ad)
    assert len(events) >= 4
    ok, why = independent_verify(events)
    assert ok, why
    assert sentinel not in json.dumps(events)  # niente titoli, contenuti o query

    # Rimozione di una riga intermedia: la continuità di seq la rileva
    # anche se l'attaccante ricuce prev_hash della riga successiva.
    with h.store.store._write() as conn:
        nxt = conn.execute("SELECT prev_hash FROM audit_events WHERE seq = 2").fetchone()[0]
        conn.execute("DELETE FROM audit_events WHERE seq = 2")
        conn.execute("UPDATE audit_events SET prev_hash = ? WHERE seq = 3", (nxt,))
    assert h.store.verify_audit_chain()[0] is False
    assert independent_verify(_pull(h, ad))[0] is False


def test_renumbered_seq_breaks_hash(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()
    for i in range(2):
        op.post("/v1/memories", headers=_h(tok, **{"Idempotency-Key": f"k{i}"}),
                json={"namespace": "project/alpha", "title": "T", "content": "c sintetico"})
    with h.store.store._write() as conn:
        last = conn.execute("SELECT MAX(seq) FROM audit_events").fetchone()[0]
        conn.execute("UPDATE audit_events SET seq = ? WHERE seq = ?", (last + 10, last))
    ok, at = h.store.verify_audit_chain()
    assert ok is False and at == last + 10
    # Riallineare seq senza ricalcolare l'hash non basta: seq è nel payload
    with h.store.store._write() as conn:
        conn.execute("UPDATE audit_events SET seq = ? WHERE seq = ?", (last, last + 10))
        conn.execute("UPDATE audit_events SET hash_format = 1 WHERE seq = ?", (last,))
    assert h.store.verify_audit_chain()[0] is False
