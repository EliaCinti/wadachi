"""R2-01: versioni storiche senza etichetta (scritte prima della migrazione 0005).

Un'etichetta che non si può dimostrare vale `excluded` per l'autorizzazione:
`memory_history` non ne mostra nemmeno la data, `as_of` non ripiega sull'etichetta
corrente. Il DB è portato a v4 dal vero runner, popolato dal server legacy
(`memory_versions.sensitivity` non esiste ancora), poi migrato a v5 dal ServerStore.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from starlette.testclient import TestClient

import wadachi.migrations as migrations
from server_test_helpers import ServerHarness
from wadachi.acl import Grant
from wadachi.server_store import ServerStore
from wadachi.store import MemoryStore


def _call(op, tok, name, args):
    r = op.post("/mcp", headers={"Authorization": f"Bearer {tok}"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args},
    })
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return res["isError"], json.loads(res["content"][0]["text"])


@pytest.fixture
def legacy_brain(tmp_path, monkeypatch):
    """Brain a v4 con due versioni storiche scritte dal server legacy (etichetta assente)."""
    brain = tmp_path / "brain"
    full = migrations._discover
    monkeypatch.setattr(migrations, "_discover", lambda: [m for m in full() if m[0] <= 4])
    legacy = MemoryStore(str(brain), create=True)
    legacy.store_memory("versione A", "Legacy", project="alpha")
    with legacy._conn() as conn:
        mem_id, uid = conn.execute("SELECT id, uid FROM memories").fetchone()
        assert "sensitivity" not in {r[1] for r in conn.execute("PRAGMA table_info(memory_versions)")}
    legacy.update_memory(mem_id, content="versione B legacy")
    legacy.update_memory(mem_id, content="versione C legacy")
    monkeypatch.setattr(migrations, "_discover", full)
    return uid


def test_legacy_versions_are_closed_to_operational_grants(tmp_path, legacy_brain):
    uid = legacy_brain
    h = ServerHarness(tmp_path)  # stesso brain: il ServerStore applica la 0005
    with sqlite3.connect(h.brain_dir / "brain.db") as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] >= 5
        legacy_labels = [r[0] for r in conn.execute("SELECT sensitivity FROM memory_versions ORDER BY id")]
    assert legacy_labels == [None, None]

    op = TestClient(h.op_app)
    tok = h.make_lease(grants=[{"namespace": "project/alpha", "capabilities": ["read", "propose", "write"],
                                "max_sensitivity": "restricted"}])
    with h.store.store._conn() as conn:
        legacy_stamps = [r[0] for r in conn.execute("SELECT replaced_at FROM memory_versions ORDER BY id")]

    # Nemmeno il grant più alto vede le date delle versioni non classificate
    err, d = _call(op, tok, "memory_history", {"uid": uid})
    assert not err, d
    assert d["data"]["history"] == []

    # Alla data fra le due modifiche legacy valeva la versione B (non classificata):
    # niente ripiego sull'etichetta corrente, né per UID né nella scansione
    seen = _call(op, tok, "as_of", {"date": legacy_stamps[0], "uid": uid})[1]["data"]["memories"]
    assert seen == []
    seen = _call(op, tok, "as_of", {"date": legacy_stamps[0]})[1]["data"]["memories"]
    assert all(m["uid"] != uid for m in seen)
    # Il contenuto corrente ha l'etichetta del record: resta leggibile
    seen = _call(op, tok, "as_of", {"date": "2999-01-01", "uid": uid})[1]["data"]["memories"]
    assert [m["content"] for m in seen] == ["versione C legacy"]

    # Controllo positivo sullo stesso brain migrato: versioni scritte dal server,
    # quindi classificate, restano visibili con la loro etichetta
    _, d = _call(op, tok, "store_memory", {"namespace": "project/alpha", "title": "Nuova", "content": "v1"})
    new_uid = d["data"]["uid"]
    _, d = _call(op, tok, "update_memory", {"uid": new_uid, "expected_revision": 1, "content": "v2"})
    assert d["data"]["revision"] == 2
    hist = _call(op, tok, "memory_history", {"uid": new_uid})[1]["data"]["history"]
    assert len(hist) == 1
    with h.store.store._conn() as conn:
        created = conn.execute("SELECT created_at FROM memories WHERE uid = ?", (new_uid,)).fetchone()[0]
    assert created < hist[0]["replaced_at"]
    seen = _call(op, tok, "as_of", {"date": created, "uid": new_uid})[1]["data"]["memories"]
    # senza etichetta esplicita il server scrive al massimo del grant
    assert [(m["content"], m["sensitivity_then"]) for m in seen] == [("v1", "restricted")]


@pytest.mark.parametrize(("stored", "effective"), [
    (None, "excluded"), ("", "excluded"), ("secret", "excluded"),
    ("internal", "internal"), ("restricted", "restricted"), ("excluded", "excluded"),
])
def test_version_label_never_invents_a_readable_level(stored, effective):
    assert ServerStore._version_label({"sensitivity": stored, "content": ""})[0] == effective


@pytest.mark.parametrize("label", ["", "secret", "RESTRICTED", "unclassified"])
def test_grant_rejects_unknown_labels(label):
    g = Grant(namespace="project/alpha", capabilities=frozenset({"read"}), max_sensitivity="restricted")
    assert g.allows("read", label) is False
