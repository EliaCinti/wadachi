"""R2-02: lo slot di concorrenza di /mcp in SSE segue il lavoro del tool, non lo stream.

Dopo un timeout la risposta SSE parte e lo stream si chiude, ma il thread del tool
lavora ancora: lo slot deve restare occupato finché il thread non finisce, anche se
il client si disconnette a metà stream. Il rilascio avviene una sola volta.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from unittest.mock import patch

from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from wadachi.http_server import ConcurrencyLimiter

SUB = "agent:claude-code"


def _bearer(tok: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}", **extra}


def _wait(cond, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _recall_msg(query: str = "x") -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "recall", "arguments": {"query": query}}}


class _Blocked:
    """`store.search` fermo su un evento: il thread del tool resta vivo."""

    def __init__(self, h: ServerHarness):
        self.entered = threading.Event()
        self.release = threading.Event()
        self._orig = h.store.search

    def __call__(self, *a, **k):
        self.entered.set()
        assert self.release.wait(15)
        return self._orig(*a, **k)


def _count_releases(h: ServerHarness) -> list[str]:
    calls: list[str] = []
    orig = h.ctx.limiter.release

    def counted(sub: str) -> None:
        calls.append(sub)
        orig(sub)

    h.ctx.limiter.release = counted
    return calls


def test_sse_timeout_keeps_slot_until_tool_thread_ends(tmp_path):
    h = ServerHarness(tmp_path)
    h.ctx.limiter = ConcurrencyLimiter(max_total=16, max_per_sub=1)
    h.ctx.op_timeout_s = 0.3
    blocked = _Blocked(h)
    releases = _count_releases(h)
    tok = h.make_lease()
    with patch.object(h.store, "search", side_effect=blocked), TestClient(h.op_app) as op:
        r = op.post("/mcp", headers=_bearer(tok, Accept="text/event-stream"), json=_recall_msg())
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert "DEGRADED" in r.text and "timeout operativo" in r.text  # stream concluso
        assert blocked.entered.is_set() and not blocked.release.is_set()
        # Il thread del tool è vivo: lo slot resta occupato
        assert h.ctx.limiter._total == 1 and releases == []
        r2 = op.post("/v1/search", headers=_bearer(tok), json={"query": "x"})
        assert r2.status_code == 429 and r2.json()["error"]["code"] == "RATE_LIMITED"
        blocked.release.set()
        assert _wait(lambda: h.ctx.limiter._total == 0)
        h.ctx.op_timeout_s = 10.0
        assert op.post("/v1/search", headers=_bearer(tok), json={"query": "x"}).status_code == 200
    # Un rilascio per la richiesta SSE e uno per la ricerca finale (la 429 non aveva slot)
    assert releases == [SUB, SUB]


def _asgi_scope(tok: str, body: bytes) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/mcp", "raw_path": b"/mcp", "query_string": b"", "root_path": "", "client": ("t", 0),
        "server": ("localhost", 80),
        "headers": [(b"authorization", f"Bearer {tok}".encode()), (b"accept", b"text/event-stream"),
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
    }


def test_sse_client_disconnect_mid_stream_keeps_slot_for_work(tmp_path):
    """ASGI diretto: il client sparisce al primo frame. Il loop resta vivo finché
    il thread del tool finisce, come in un server reale."""
    h = ServerHarness(tmp_path)
    h.ctx.op_timeout_s = 0.3
    blocked = _Blocked(h)
    releases = _count_releases(h)
    body = json.dumps(_recall_msg()).encode()
    scope = _asgi_scope(h.make_lease(), body)
    seen: dict = {}

    async def run():
        first = {"done": False}

        async def receive():
            if not first["done"]:
                first["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(3600)

        async def send(msg):
            if msg["type"] == "http.response.body" and msg.get("body"):
                raise OSError("client disconnesso")

        try:
            await h.op_app(scope, receive, send)
        except OSError:
            pass
        seen["after_close"] = (h.ctx.limiter._total, list(releases))
        blocked.release.set()
        end = time.monotonic() + 10
        while h.ctx.limiter._total and time.monotonic() < end:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # eventuali rilasci doppi arriverebbero qui

    with patch.object(h.store, "search", side_effect=blocked):
        asyncio.run(run())
    assert seen["after_close"] == (1, [])  # stream chiuso, lavoro vivo: slot occupato
    assert h.ctx.limiter._total == 0 and releases == [SUB]


def test_sse_with_finished_work_releases_exactly_once(tmp_path):
    h = ServerHarness(tmp_path)
    releases = _count_releases(h)
    tok = h.make_lease()
    with TestClient(h.op_app) as op:
        r = op.post("/mcp", headers=_bearer(tok, Accept="text/event-stream"), json=_recall_msg())
        assert r.status_code == 200 and '"result"' in r.text
        assert _wait(lambda: len(releases) >= 1)
        time.sleep(0.05)
    assert releases == [SUB] and h.ctx.limiter._total == 0


def test_rest_timeout_releases_exactly_once(tmp_path):
    h = ServerHarness(tmp_path)
    h.ctx.op_timeout_s = 0.3
    blocked = _Blocked(h)
    releases = _count_releases(h)
    with patch.object(h.store, "search", side_effect=blocked), TestClient(h.op_app) as op:
        r = op.post("/v1/search", headers=_bearer(h.make_lease()), json={"query": "x"})
        assert r.status_code == 503
        assert h.ctx.limiter._total == 1 and releases == []
        blocked.release.set()
        assert _wait(lambda: h.ctx.limiter._total == 0)
        time.sleep(0.05)
    assert releases == [SUB]


def test_slot_guard_releases_once_when_all_holders_finish():
    from wadachi.http_server import _SlotGuard

    lim = ConcurrencyLimiter(max_total=4, max_per_sub=4)
    assert lim.acquire("a") and lim.acquire("b")
    g = _SlotGuard(lim, "a")
    g.hold("stream")
    g.done("handler")
    assert lim._total == 2  # lo stream tiene ancora lo slot
    g.done("stream")
    assert lim._total == 1 and lim._per_sub == {"b": 1}
    # Doppio rilascio, detentore sconosciuto, hold dopo il rilascio: nessun effetto
    g.done("stream")
    g.done("handler")
    g.done("work")
    assert lim._total == 1 and lim._per_sub == {"b": 1}
    assert g.hold("work") is False
    assert lim._total == 1
