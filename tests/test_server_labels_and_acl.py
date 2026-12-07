"""W11-11: etichetta high-water e autorizzazione per oggetto uniformi
fra create, patch, desk e retry idempotente (requisiti v1.0 sul singolo grant)."""

from __future__ import annotations

from starlette.testclient import TestClient

from server_test_helpers import ServerHarness


def _grant(max_s: str, ns: str = "project/alpha") -> list[dict]:
    return [{"namespace": ns, "capabilities": ["read", "propose", "write", "delete"], "max_sensitivity": max_s}]


def _h(tok: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}", **extra}


def _create(op, h, *, max_s="internal", key="k1", body=None, sub="agent:a"):
    body = body or {"namespace": "project/alpha", "title": "Nota", "content": "contenuto sintetico"}
    return op.post("/v1/memories", headers=_h(h.make_lease(grants=_grant(max_s), sub=sub), **{"Idempotency-Key": key}), json=body)


def test_patch_applies_high_water_of_the_writing_grant(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    r = _create(op, h)
    uid, rev = r.json()["data"]["uid"], r.json()["revision"]
    assert r.json()["data"]["sensitivity"] == "internal"

    # Un agente con grant 'personal' riscrive il contenuto: l'etichetta sale
    personal = h.make_lease(grants=_grant("personal"), sub="agent:b")
    r = op.patch(f"/v1/memories/{uid}", headers=_h(personal), json={"expected_revision": rev, "content": "dati letti a livello personal"})
    assert r.status_code == 200, r.text
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT sensitivity FROM memories WHERE uid=?", (uid,)).fetchone()[0] == "personal"
    # Chi ha solo 'internal' non vede più il record
    assert op.get(f"/v1/memories/{uid}", headers=_h(h.make_lease(grants=_grant("internal")))).status_code == 404

    # Etichetta chiesta sotto il livello del grant: rifiutata anche in patch, come in create
    rev2 = r.json()["revision"]
    r = op.patch(f"/v1/memories/{uid}", headers=_h(h.make_lease(grants=_grant("restricted"), sub="agent:c")),
                 json={"expected_revision": rev2, "content": "x", "sensitivity": "personal"})
    assert r.status_code == 403
    r = _create(op, h, max_s="restricted", key="k-low", body={"namespace": "project/alpha", "title": "T", "content": "c", "sensitivity": "personal"})
    assert r.status_code == 403


def test_desk_visibility_checked_before_revision(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    base = {"namespace": "project/alpha", "slug": "piano-x", "objective": "obiettivo sintetico", "task_id": "task_01"}

    personal = h.make_lease(grants=_grant("personal"), sub="agent:p")
    r = op.post("/v1/handoffs", headers=_h(personal, **{"Idempotency-Key": "d1"}), json=base)
    assert r.status_code == 201, r.text

    internal = h.make_lease(grants=_grant("internal"), sub="agent:i")
    # Revisione sbagliata e revisione giusta: per chi non vede il desk sono entrambe 404
    for rev, key in ((7, "d2"), (1, "d3")):
        r = op.post("/v1/handoffs", headers=_h(internal, **{"Idempotency-Key": key}), json={**base, "expected_revision": rev})
        assert r.status_code == 404, r.text
        assert "current_revision" not in r.text
    # Inesistente con revisione: stesso 404 (nessun oracolo)
    r = op.post("/v1/handoffs", headers=_h(internal, **{"Idempotency-Key": "d4"}), json={**base, "slug": "mai-creato", "expected_revision": 1})
    assert r.status_code == 404
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT revision FROM desk_meta WHERE slug='piano-x'").fetchone()[0] == 1

    # Chi lo vede e sbaglia revisione: 409 con la revisione corrente
    r = op.post("/v1/handoffs", headers=_h(personal, **{"Idempotency-Key": "d5"}), json={**base, "expected_revision": 9})
    assert r.status_code == 409 and r.json()["error"]["current_revision"] == 1


def test_desk_update_raises_label_and_namespace_collision_is_404(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    base = {"namespace": "project/alpha", "slug": "s", "objective": "obiettivo", "task_id": "task_01"}
    internal = h.make_lease(grants=_grant("internal"), sub="agent:i")
    assert op.post("/v1/handoffs", headers=_h(internal, **{"Idempotency-Key": "a"}), json=base).status_code == 201
    personal = h.make_lease(grants=_grant("personal"), sub="agent:p")
    r = op.post("/v1/handoffs", headers=_h(personal, **{"Idempotency-Key": "b"}), json={**base, "expected_revision": 1})
    assert r.status_code == 200
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT sensitivity FROM desk_meta WHERE slug='s'").fetchone()[0] == "personal"

    # shared/global e project/global finiscono nello stesso progetto "global"
    both = [
        {"namespace": "shared/global", "capabilities": ["read", "propose", "write"], "max_sensitivity": "internal"},
        {"namespace": "project/global", "capabilities": ["read", "propose", "write"], "max_sensitivity": "internal"},
    ]
    lease = h.make_lease(grants=both)
    g = {"slug": "comune", "objective": "o", "task_id": "task_01"}
    assert op.post("/v1/handoffs", headers=_h(lease, **{"Idempotency-Key": "g1"}), json={**g, "namespace": "shared/global"}).status_code == 201
    r = op.post("/v1/handoffs", headers=_h(lease, **{"Idempotency-Key": "g2"}), json={**g, "namespace": "project/global", "expected_revision": 1})
    assert r.status_code == 404
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT namespace FROM desk_meta WHERE slug='comune'").fetchone()[0] == "shared/global"


def test_idempotent_replay_reauthorized_on_current_object_state(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    body = {"namespace": "project/alpha", "title": "Nota", "content": "contenuto sintetico"}
    r1 = _create(op, h, key="same", body=body)
    assert r1.status_code == 201
    uid, rev = r1.json()["data"]["uid"], r1.json()["revision"]
    assert _create(op, h, key="same", body=body).status_code == 201  # replay normale

    # L'oggetto ora è etichettato 'personal' (patch di un altro agente)
    op.patch(f"/v1/memories/{uid}", headers=_h(h.make_lease(grants=_grant("personal"), sub="agent:b")),
             json={"expected_revision": rev, "content": "contenuto rivisto"})
    r = _create(op, h, key="same", body=body)
    assert r.status_code == 404 and "contenuto" not in r.text

    # Oggetto cancellato: la propagazione del DELETE (§7) rimuove anche il record
    # di idempotenza, quindi il retry non restituisce mai la risposta salvata né
    # l'UID cancellato: al più è una nuova creazione legittima del chiamante.
    r2 = _create(op, h, key="other", body={**body, "title": "Altra"})
    uid2 = r2.json()["data"]["uid"]
    assert op.delete(f"/v1/memories/{uid2}", headers=_h(h.make_lease(grants=_grant("internal"), sub="agent:a"))).status_code == 200
    r3 = _create(op, h, key="other", body={**body, "title": "Altra"})
    assert r3.status_code == 404 or r3.json()["data"]["uid"] != uid2
