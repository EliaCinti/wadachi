"""W11-13: sessione MCP standard, catalogo §4.5 con schemi, tool limitati allo scope,
vincoli dell'adapter per profilo."""

from __future__ import annotations

import io
import json

import pytest
from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from wadachi.mcp_catalog import CATALOG
from wadachi.remote_adapter import AdapterConfigError, RemoteAdapter, run_stdio_adapter

FROZEN_45 = {
    "store_memory", "store_decision", "recall", "get_memory", "list_memories", "expand_memory", "get_context",
    "update_memory", "flag_stale", "delete_memory", "related_memories", "recall_associative", "memory_graph",
    "why", "as_of", "memory_history", "desk", "desk_read", "desk_log", "brain_watermark", "changed_since",
    "brain_status", "list_projects", "list_decisions", "manual",
}
BOTH = [
    {"namespace": "project/alpha", "capabilities": ["read", "propose", "write", "delete"], "max_sensitivity": "internal"},
    {"namespace": "project/beta", "capabilities": ["read", "propose", "write", "delete"], "max_sensitivity": "internal"},
]


def _h(tok: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}", **extra}


def _rpc(op, tok, method, params=None, rpc_id=1, **headers):
    msg = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        msg["params"] = params
    return op.post("/mcp", headers=_h(tok, **headers), json=msg)


def _call(op, tok, name, args=None):
    r = _rpc(op, tok, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return res["isError"], json.loads(res["content"][0]["text"])


def test_standard_lifecycle(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    tok = h.make_lease()

    r = _rpc(op, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "0"}})
    assert r.status_code == 200, r.text
    init = r.json()["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert init["capabilities"]["tools"] == {"listChanged": False}
    assert init["serverInfo"]["name"] == "wadachi"
    assert "mcp-session-id" not in {k.lower() for k in r.headers}
    # Versione non supportata: il server propone la sua
    r = _rpc(op, tok, "initialize", {"protocolVersion": "1999-01-01", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    assert r.json()["result"]["protocolVersion"] == "2025-06-18"

    r = op.post("/mcp", headers=_h(tok), json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202 and r.content == b""
    assert _rpc(op, tok, "ping").json()["result"] == {}

    tools = _rpc(op, tok, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == FROZEN_45 and len(tools) == 25
    for t in tools:
        assert t["inputSchema"]["type"] == "object" and t["description"]
    assert set(CATALOG) == FROZEN_45

    # Errori di protocollo
    assert _rpc(op, tok, "resources/list").json()["error"]["code"] == -32601
    assert op.post("/mcp", headers=_h(tok), json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).status_code == 400
    assert op.post("/mcp", headers=_h(tok), content=b"{rotto").json()["error"]["code"] == -32700
    assert _rpc(op, tok, "ping", **{"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert _rpc(op, tok, "ping", **{"MCP-Protocol-Version": "2025-03-26"}).status_code == 200
    # Nessuno stream lato server e nessuna sessione da chiudere
    assert op.get("/mcp", headers=_h(tok)).status_code == 405
    assert op.delete("/mcp", headers=_h(tok)).status_code == 405
    # Senza bearer anche initialize è rifiutato
    assert op.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).status_code == 401

    # Argomenti fuori schema: errore del tool, nessuna esecuzione
    err, body = _call(op, tok, "recall", {"query": "x", "project": "beta"})
    assert err and body["error"]["code"] == "INVALID_PAYLOAD"
    err, body = _call(op, tok, "get_memory", {})
    assert err and "uid" in body["error"]["message"]


def test_catalog_tools_see_only_the_effective_scope(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    both, alpha = h.make_lease(grants=BOTH), h.make_lease()  # make_lease: solo project/alpha

    err, d = _call(op, alpha, "store_decision", {"namespace": "project/alpha", "decision": "Usare SQLite WAL",
                                                  "rationale": "un solo scrittore", "alternatives": "Postgres"})
    assert not err, d
    dec_uid = d["data"]["uid"]
    err, d = _call(op, alpha, "store_memory", {"namespace": "project/alpha", "title": "Nota A", "content": "note sul database WAL"})
    a_uid, a_rev = d["data"]["uid"], d["revision"]

    wm_before = _call(op, alpha, "brain_watermark")[1]["data"]["watermark"]
    status_before = _call(op, alpha, "brain_status")[1]["data"]
    # Attività in un altro namespace
    err, d = _call(op, both, "store_decision", {"namespace": "project/beta", "decision": "BETA_SEGRETO database WAL"})
    b_uid = d["data"]["uid"]
    _call(op, both, "store_memory", {"namespace": "project/beta", "title": "BETA_SEGRETO", "content": "database WAL beta"})

    # Posizione e stato non cambiano per chi non vede beta
    assert _call(op, alpha, "brain_watermark")[1]["data"]["watermark"] == wm_before
    assert _call(op, alpha, "brain_status")[1]["data"] == status_before
    assert _call(op, alpha, "changed_since", {"watermark": wm_before})[1]["data"]["memories"] == []

    outputs = {
        name: _call(op, alpha, name, args)[1]
        for name, args in (
            ("list_memories", {}), ("list_decisions", {}), ("list_projects", {}), ("memory_graph", {}),
            ("why", {"question": "database WAL"}), ("as_of", {"date": "2999-01-01"}),
            ("recall_associative", {"query": "database WAL"}), ("recall", {"query": "database WAL"}),
            ("changed_since", {"watermark": {"updated_at": ""}}), ("manual", {}),
        )
    }
    blob = json.dumps(outputs)
    assert "BETA_SEGRETO" not in blob and b_uid not in blob and "project/beta" not in blob
    assert [m["uid"] for m in outputs["list_decisions"]["data"]["memories"]] == [dec_uid]
    assert outputs["why"]["data"]["decisions"][0]["uid"] == dec_uid
    assert outputs["list_projects"]["data"]["namespaces"] == [{"namespace": "project/alpha", "memories": 2}]
    # Namespace nominato fuori dal lease: 403, come nel REST
    err, d = _call(op, alpha, "list_memories", {"namespace": "project/beta"})
    assert err and d["error"]["code"] == "ACL_DENIED"

    # expand_memory e memory_history su un UID di beta: come inesistente
    err, d = _call(op, alpha, "expand_memory", {"uids": [a_uid, b_uid]})
    assert [m.get("error") for m in d["data"]["memories"]] == [None, "NOT_FOUND"]
    err, d = _call(op, alpha, "memory_history", {"uid": b_uid})
    assert err and d["error"]["code"] == "NOT_FOUND"

    # flag_stale passa da PATCH con revisione attesa
    err, d = _call(op, alpha, "flag_stale", {"uid": a_uid, "expected_revision": a_rev})
    assert not err and d["revision"] == a_rev + 1
    err, d = _call(op, alpha, "flag_stale", {"uid": a_uid, "expected_revision": a_rev})
    assert err and d["error"]["code"] == "REVISION_CONFLICT"


def test_history_and_as_of_respect_the_label_of_the_time(tmp_path):
    h = ServerHarness(tmp_path)
    op = TestClient(h.op_app)
    g = lambda s: [{"namespace": "project/alpha", "capabilities": ["read", "propose", "write"], "max_sensitivity": s}]
    internal, personal = h.make_lease(grants=g("internal")), h.make_lease(grants=g("personal"), sub="agent:p")

    _, d = _call(op, internal, "store_memory", {"namespace": "project/alpha", "title": "T", "content": "versione A"})
    uid = d["data"]["uid"]
    _, d = _call(op, personal, "update_memory", {"uid": uid, "expected_revision": 1, "content": "versione B personale"})
    _, d = _call(op, personal, "update_memory", {"uid": uid, "expected_revision": 2, "content": "versione C"})
    # Il proprietario declassa il record (step-up): il passato 'personal' resta chiuso
    h.store.admin_promote(uid=uid, target_status="proposed", target_sensitivity="internal", has_step_up=True,
                          actor="owner", peer_uid_role="paios-supervisor", request_id="r")
    with h.store.store._conn() as conn:
        stamps = [r[0] for r in conn.execute("SELECT replaced_at FROM memory_versions ORDER BY id")]
    assert len(stamps) == 2

    hist = _call(op, internal, "memory_history", {"uid": uid})[1]["data"]["history"]
    assert hist == [{"replaced_at": stamps[0]}]  # la versione 'personal' non compare
    assert len(_call(op, personal, "memory_history", {"uid": uid})[1]["data"]["history"]) == 2

    # Fra la prima e la seconda modifica il contenuto era la versione B (personal)
    between = stamps[0]
    seen = _call(op, internal, "as_of", {"date": between, "uid": uid})[1]["data"]["memories"]
    assert seen == []
    seen = _call(op, personal, "as_of", {"date": between, "uid": uid})[1]["data"]["memories"]
    assert seen[0]["content"] == "versione B personale" and seen[0]["sensitivity_then"] == "personal"


# ── Adapter: trasporto vincolato al profilo ───────────────────

def test_adapter_transport_rules_per_profile():
    dev, prod = {}, {"WADACHI_ENV": "production"}
    for url, env in (
        ("unix:///var/run/paios/wadachi-op.sock", dev),
        ("unix:///tmp/x/wadachi-admin.sock", dev),
        ("unix:///run/w/op/s", {"WADACHI_OP_SOCKET": "/run/w/op/s"}),
        ("unix:///tmp/broker/memory.sock", prod),
        ("unix:///var/run/paios/tasks/../wadachi/memory.sock", prod),
        ("unix:///var/run/paios/tasks/t1/other.sock", prod),
        ("http://127.0.0.1:8765", dev),  # senza opt-in
        ("http://127.0.0.1:8765", {**prod, "WADACHI_ADAPTER_DEV_HTTP": "1"}),
        ("https://evil.example/mcp", dev),
    ):
        with pytest.raises(AdapterConfigError):
            RemoteAdapter(url, env=env)
    RemoteAdapter("unix:///var/run/paios/tasks/task_01/memory.sock", env=prod).close()
    RemoteAdapter("unix:///tmp/broker/memory.sock", env=dev).close()
    RemoteAdapter("http://127.0.0.1:8765", env={"WADACHI_ADAPTER_DEV_HTTP": "1"}).close()


def test_adapter_stdio_keeps_stdout_pure(monkeypatch):
    """Notifiche: nessun output. Errori di trasporto: JSON-RPC su stdout, diagnosi su stderr."""
    monkeypatch.setenv("WADACHI_ENV", "development")
    sent = []

    class FakeResp:
        def __init__(self, status, body, ctype="application/json"):
            self.status_code, self.content = status, body.encode()
            self.text, self.headers = body, {"content-type": ctype}

        def json(self):
            return json.loads(self.text)

    def fake_post(self, endpoint, content, headers):
        msg = json.loads(content)
        sent.append((msg, headers))
        if "id" not in msg:
            return FakeResp(202, "")
        if msg["method"] == "initialize":
            return FakeResp(200, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18"}}))
        if msg["method"] == "tools/call":
            frames = [{"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 1, "progress": 1}},
                      {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": []}}]
            return FakeResp(200, "".join(f"event: message\ndata: {json.dumps(f)}\n\n" for f in frames), "text/event-stream")
        return FakeResp(401, json.dumps({"error": {"code": "LEASE_REVOKED", "message": "x"}}))

    import httpx
    monkeypatch.setattr(httpx.Client, "post", fake_post)
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "recall"}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    ]
    out, err = io.StringIO(), io.StringIO()
    rc = run_stdio_adapter("unix:///tmp/broker/memory.sock",
                           stdin=io.StringIO("\n".join(json.dumps(m) for m in lines) + "\nnon json\n"),
                           stdout=out, stderr=err)
    assert rc == 0
    msgs = [json.loads(ln) for ln in out.getvalue().splitlines()]
    assert [m.get("id") for m in msgs] == [1, None, 2, 3, None]
    assert msgs[1]["method"] == "notifications/progress"
    assert msgs[3]["error"]["data"] == {"status": 401, "code": "LEASE_REVOKED"}
    assert msgs[4]["error"]["code"] == -32700
    assert all("authorization" not in {k.lower() for k in hd} for _, hd in sent)
    assert sent[2][1]["MCP-Protocol-Version"] == "2025-06-18"

    # Endpoint vietato: codice 2, niente su stdout
    out = io.StringIO()
    assert run_stdio_adapter("unix:///run/wadachi-op.sock", stdin=io.StringIO(""), stdout=out, stderr=io.StringIO()) == 2
    assert out.getvalue() == ""
