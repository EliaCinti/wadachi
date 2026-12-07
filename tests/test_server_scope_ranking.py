"""W11-10: lo scope delimita il corpus prima di ranking, grafo e ContextPack.

Proprietà verificata: cambiare dati FUORI scope non cambia risultati, ordine,
bucket, conteggi, cursori o omissioni di chi ha uno scope ristretto.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

import wadachi.server_store as server_store
from server_test_helpers import ServerHarness
from wadachi.auth import parse_and_validate_lease

GRANT_ALL = [
    {"namespace": "project/alpha", "capabilities": ["read", "propose", "write", "delete"], "max_sensitivity": "internal"},
    {"namespace": "project/beta", "capabilities": ["read", "propose", "write", "delete"], "max_sensitivity": "internal"},
]


def _create(op: TestClient, h: ServerHarness, ns: str, title: str, content: str, key: str) -> str:
    r = op.post(
        "/v1/memories",
        headers={"Authorization": "Bearer " + h.make_lease(grants=GRANT_ALL), "Idempotency-Key": key},
        json={"namespace": ns, "title": title, "content": content},
    )
    assert r.status_code == 201, r.text
    return r.json()["data"]["uid"]


def _search(op: TestClient, h: ServerHarness, query: str, limit: int = 10, cursor: int = 0) -> dict:
    r = op.post(
        "/v1/search",
        headers={"Authorization": "Bearer " + h.make_lease()},  # solo project/alpha
        json={"query": query, "limit": limit, "cursor": cursor},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _context(op: TestClient, h: ServerHarness, query: str) -> dict:
    r = op.post(
        "/v1/context",
        headers={"Authorization": "Bearer " + h.make_lease()},
        json={"task_id": "task_01", "query": query, "max_tokens": 120},
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    return {k: d[k] for k in ("entries", "citations", "omissions", "token_estimate")}


def test_out_of_scope_corpus_does_not_change_in_scope_ranking(tmp_path, monkeypatch):
    monkeypatch.setattr(server_store, "_FASTEMBED_AVAILABLE", False)
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    a = _create(op, h, "project/alpha", "Nota A", "zeta zeta zeta appunti di lavoro", "a")
    b = _create(op, h, "project/alpha", "Nota B", "omega omega appunti di lavoro", "b")
    _create(op, h, "project/alpha", "Nota C", "zeta omega " + "testo lungo " * 60, "c")

    q = "zeta omega"
    before = (_search(op, h, q), _search(op, h, q, limit=1), _search(op, h, q, limit=1, cursor=1), _context(op, h, q))
    assert [e["uid"] for e in before[0]["results"]][:2] == [a, b]

    # Fuori scope: molti documenti col primo termine (IDF globale di "zeta" ≈ 0)
    # e documenti molto lunghi (lunghezza media globale diversa)
    for i in range(30):
        _create(op, h, "project/beta", f"Beta {i}", "zeta " * 8 + "riempitivo " * (5 * i), f"beta-{i}")

    after = (_search(op, h, q), _search(op, h, q, limit=1), _search(op, h, q, limit=1, cursor=1), _context(op, h, q))
    assert after == before


def test_context_pack_uses_one_snapshot_without_unchecked_second_read(tmp_path, monkeypatch):
    monkeypatch.setattr(server_store, "_FASTEMBED_AVAILABLE", False)
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    uid = _create(op, h, "project/alpha", "Piano", "piano di rilascio sintetico", "p")

    orig = h.store._rank_in_scope
    state = {"done": False}

    def rank_then_concurrent_change(conn, *a, **k):
        out = orig(conn, *a, **k)
        if not state["done"]:
            state["done"] = True
            # Un altro scrittore alza la sensibilità oltre il grant e mette in quarantena
            with h.store.store._write() as w:
                w.execute(
                    "UPDATE memories SET sensitivity = 'restricted', quarantine = 1, revision = revision + 1 WHERE uid = ?",
                    (uid,),
                )
        return out

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(h.store, "_rank_in_scope", rank_then_concurrent_change)
        pack = _context(op, h, "piano rilascio")
    # La risposta è coerente con lo snapshot in cui il record era autorizzato:
    # nessun campo arriva dallo stato successivo (prima: seconda lettura senza ricontrollo)
    assert [e["uid"] for e in pack["entries"]] == [uid]
    assert pack["entries"][0]["sensitivity"] == "internal"
    assert pack["citations"][0]["revision"] == pack["entries"][0]["revision"]

    # Una nuova richiesta vede il nuovo stato e non include più il record
    h.store._context_cache.clear()
    assert _context(op, h, "piano rilascio")["entries"] == []
    assert _search(op, h, "piano rilascio")["results"] == []


def test_graph_neighbours_built_from_authorized_nodes_only(tmp_path):
    if not server_store._FASTEMBED_AVAILABLE:
        pytest.skip("modello di embedding non disponibile: il grafo semantico non si costruisce")
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    a = _create(op, h, "project/alpha", "Gatto", "Il gatto dorme sul divano rosso del salotto.", "ga")
    b = _create(op, h, "project/alpha", "Gatto bis", "Il gatto riposa sul divano rosso in salotto.", "gb")
    claims = parse_and_validate_lease(h.make_lease(), h.ctx.broker_keyring)

    before = h.store.scoped_related(claims, a, limit=5)
    assert b in [x["uid"] for x in before]

    # Fuori scope: quasi-duplicati di A che nel grafo globale occupano tutti i posti kNN
    for i in range(8):
        _create(op, h, "project/beta", "Gatto", "Il gatto dorme sul divano rosso del salotto.", f"dup-{i}")

    after = h.store.scoped_related(claims, a, limit=5)
    assert after == before
    assert all(x["namespace"] == "project/alpha" for x in after)
