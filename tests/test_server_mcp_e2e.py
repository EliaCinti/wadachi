"""W11-13 / W11-14 su listener UDS reali (richiedono il bind di socket Unix).

1. Client MCP ufficiale (SDK `mcp`) → `wadachi --remote` in stdio → Broker
   finto sul socket per-task → socket operativo di Wadachi. Il Broker finto
   aggiunge il lease: il processo dell'adapter non lo vede mai.
2. Revoca e STOP reali, inviati dai normali endpoint firmati mentre un tool MCP
   lento gira nel suo thread: il loop resta reattivo, la risposta non porta dati
   e lo stato su disco è verificato a parte.
3. In SSE lo slot di concorrenza resta occupato finché lo stream non finisce.

Limite onesto: un solo account sul Mac; peer UID = quello del test.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from uds_fixtures import uds_root
from wadachi.http_server import build_uds_servers

ME = os.geteuid()
REPO = Path(__file__).resolve().parents[1]


def _broker_stub(op_path: Path, lease_for_task):
    """Broker minimo: riceve dal socket per-task, aggiunge il lease, inoltra al piano op."""

    async def mcp(request: Request) -> Response:
        hdrs = {k: v for k, v in request.headers.items()
                if k.lower() in ("content-type", "accept", "mcp-protocol-version")}
        hdrs["Authorization"] = f"Bearer {lease_for_task()}"
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(op_path)), timeout=30) as c:
            r = await c.post("http://localhost/mcp", content=await request.body(), headers=hdrs)
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    return Starlette(routes=[Route("/mcp", mcp, methods=["POST"])])


@contextlib.contextmanager
def running_stack(h: ServerHarness, lease_for_task=None):
    with uds_root() as (root, g_op, g_admin):
        h.ctx.allowed_op_uid = ME
        h.ctx.allowed_admin_uid = ME
        op_path, admin_path = root / "op" / "op.sock", root / "admin" / "admin.sock"
        pairs = list(build_uds_servers(h.ctx, op_socket=op_path, admin_socket=admin_path,
                                       op_gid=g_op, admin_gid=g_admin, log_level="critical"))
        task_dir = root / "tasks" / "task_01"
        task_dir.mkdir(parents=True, mode=0o700)
        task_path = task_dir / "memory.sock"
        if lease_for_task is not None:
            bsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            bsock.bind(str(task_path))
            bsock.listen(16)
            pairs.append((uvicorn.Server(uvicorn.Config(_broker_stub(op_path, lease_for_task), log_level="critical")), bsock))

        loop_ready = threading.Event()

        async def main():
            tasks = [asyncio.create_task(srv.serve(sockets=[s])) for srv, s in pairs]
            loop_ready.set()
            await asyncio.gather(*tasks)

        th = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
        th.start()
        loop_ready.wait(5)
        deadline = time.monotonic() + 10
        while not all(srv.started for srv, _ in pairs) and time.monotonic() < deadline:
            time.sleep(0.02)
        try:
            yield SimpleNamespace(op=op_path, admin=admin_path, task=task_path)
        finally:
            for srv, _ in pairs:
                srv.should_exit = True
            th.join(timeout=10)
            for _, s in pairs:
                s.close()


def _client(path: Path) -> httpx.Client:
    return httpx.Client(transport=httpx.HTTPTransport(uds=str(path)), base_url="http://localhost", timeout=30)


def _create(h: ServerHarness, title: str, content: str) -> str:
    r = TestClient(h.op_app).post("/v1/memories", headers={"Authorization": f"Bearer {h.make_lease()}",
                                                           "Idempotency-Key": title},
                                  json={"namespace": "project/alpha", "title": title, "content": content})
    assert r.status_code == 201, r.text
    return r.json()["data"]["uid"]


def test_official_mcp_client_over_stdio_adapter_and_broker(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.shared.exceptions import McpError
    from mcp.client.stdio import stdio_client

    h = ServerHarness(tmp_path)
    uid = _create(h, "Piano rilascio", "il rilascio sintetico avviene il venerdì")
    lease = h.make_lease()
    home = tmp_path / "adapter-home"
    home.mkdir()

    with running_stack(h, lease_for_task=lambda: lease) as st:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "PYTHONPATH": str(REPO),
               "WADACHI_ENV": "development", "PYTHONDONTWRITEBYTECODE": "1"}
        params = StdioServerParameters(command=sys.executable,
                                       args=["-m", "wadachi.cli", "--remote", f"unix://{st.task}"],
                                       env=env, cwd=str(home))
        assert lease not in json.dumps([params.args, env])  # il worker non riceve il lease

        async def session():
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    init = await s.initialize()
                    tools = await s.list_tools()
                    found = await s.call_tool("recall", {"query": "rilascio venerdì"})
                    got = await s.call_tool("get_memory", {"uid": uid})
                    await s.send_ping()
                    with pytest.raises(McpError):
                        await s.call_tool("consolidate", {})
                    return init, tools, found, got

        init, tools, found, got = asyncio.run(asyncio.wait_for(session(), 60))

    assert init.serverInfo.name == "wadachi" and init.protocolVersion in ("2025-06-18", "2025-03-26")
    assert len(tools.tools) == 25 and all(t.inputSchema["type"] == "object" for t in tools.tools)
    assert not found.isError and uid in found.content[0].text
    assert not got.isError
    assert json.loads(got.content[0].text)["data"]["content"] == "il rilascio sintetico avviene il venerdì"
    assert list(home.iterdir()) == []  # l'adapter non crea brain né configurazioni


def _slow(monkeypatch, obj, name):
    """Ferma il thread del tool dopo il lavoro, finché il test non lo libera."""
    started, go = threading.Event(), threading.Event()
    orig = getattr(obj, name)

    def wrapper(*a, **k):
        out = orig(*a, **k)
        started.set()
        go.wait(15)
        return out

    monkeypatch.setattr(obj, name, wrapper)
    return started, go


def test_real_revocation_during_slow_mcp_read(tmp_path, monkeypatch):
    h = ServerHarness(tmp_path)
    _create(h, "Nota", "contenuto riservato sintetico")
    started, go = _slow(monkeypatch, h.store, "search")
    victim = h.make_lease(jti="lease_slow")
    result = {}

    with running_stack(h) as st:
        def call():
            with _client(st.op) as c:
                result["r"] = c.post("/mcp", headers={"Authorization": f"Bearer {victim}", "Accept": "application/json, text/event-stream"},
                                     json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                           "params": {"name": "recall", "arguments": {"query": "contenuto"}}})

        th = threading.Thread(target=call)
        th.start()
        assert started.wait(10)
        # Il tool è fermo nel suo thread: il loop serve la revoca firmata subito
        t0 = time.monotonic()
        with _client(st.op) as c:
            rv = c.post("/v1/internal/revocations",
                        headers={"Authorization": f"Bearer {h.make_revocation_token(plane='op', command={'lease_ids': ['lease_slow']})}"})
        latency = time.monotonic() - t0
        assert rv.status_code == 200, rv.text
        go.set()
        th.join(15)

    r = result["r"]
    assert latency < 2.0
    assert r.status_code == 401 and r.json()["error"]["code"] == "LEASE_REVOKED"
    assert "riservato" not in r.text
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT 1 FROM revoked_leases WHERE target = 'lease_slow'").fetchone()
    assert h.ctx.limiter._total == 0


def test_real_stop_during_slow_mcp_write(tmp_path, monkeypatch):
    h = ServerHarness(tmp_path)
    started, go = _slow(monkeypatch, h.store, "_stage_projection")
    result = {}

    with running_stack(h) as st:
        def call():
            with _client(st.op) as c:
                result["r"] = c.post("/mcp", headers={"Authorization": f"Bearer {h.make_lease()}"},
                                     json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                                         "name": "store_memory",
                                         "arguments": {"namespace": "project/alpha", "title": "Mai scritta", "content": "x"}}})

        th = threading.Thread(target=call)
        th.start()
        assert started.wait(10)

        # Lo STOP vale subito in RAM; il suo 200 arriva dopo il commit, che
        # attende il lock dello scrittore fermo (stessa semantica di W11-14).
        def stop():
            with _client(st.admin) as c:
                result["s"] = c.post("/v1/internal/emergency-stop", headers={
                    "Authorization": f"Bearer {h.make_emergency_stop_token(command={'stop_id': 'stop_e2e'})}"})

        ts = threading.Thread(target=stop)
        ts.start()
        deadline = time.monotonic() + 10
        while h.store.current_effective_state() != "EMERGENCY_STOP" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert h.store.current_effective_state() == "EMERGENCY_STOP"
        t0 = time.monotonic()
        with _client(st.admin) as c:
            assert c.get("/v1/health").status_code == 200  # piano admin reattivo
        latency = time.monotonic() - t0
        go.set()
        th.join(15)
        ts.join(15)

    r = result["r"]
    assert latency < 2.0
    assert result["s"].status_code == 200, result["s"].text
    assert r.status_code == 503, r.text
    with h.store.store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE title = 'Mai scritta'").fetchone()[0] == 0
    assert not any(p.suffix == ".tmp" for p in h.brain_dir.rglob("*"))
    assert h.ctx.limiter._total == 0


def test_sse_slot_held_until_stream_ends(tmp_path):
    """ASGI diretto: lo slot è ancora occupato mentre il corpo dello stream viene inviato."""
    h = ServerHarness(tmp_path)
    _create(h, "Nota", "contenuto")
    tok = h.make_lease()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "recall", "arguments": {"query": "contenuto"}, "_meta": {"progressToken": 7}}}).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/mcp", "raw_path": b"/mcp", "query_string": b"", "root_path": "", "client": ("t", 0),
        "server": ("localhost", 80),
        "headers": [(b"authorization", f"Bearer {tok}".encode()), (b"accept", b"text/event-stream"),
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
    }
    seen, sent = [], []

    async def run():
        first = {"done": False}

        async def receive():
            if not first["done"]:
                first["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(3600)

        async def send(msg):
            if msg["type"] == "http.response.body" and msg.get("body"):
                seen.append(h.ctx.limiter._per_sub.get("agent:claude-code", 0))
                sent.append(msg["body"])

        await h.op_app(scope, receive, send)

    asyncio.run(run())
    assert len(sent) == 2 and b"notifications/progress" in sent[0] and b'"result"' in sent[1]
    assert seen == [1, 1]  # occupato durante ogni chunk
    assert h.ctx.limiter._total == 0  # liberato a fine stream
