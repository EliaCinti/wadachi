"""
remote_adapter.py — Adapter MCP stdio sottile (`wadachi --remote unix://...`).

Contratto v1.0-frozen §2.2:
  - Si collega SOLO al socket per-task esposto dal Broker dentro la sandbox del
    worker (`/var/run/paios/tasks/<task_id>/memory.sock`), MAI direttamente a
    `wadachi-op.sock`, a `brain.db` o ai file Markdown.
  - Il token di lease NON entra mai nel worker (né in argv, né in env, né su file):
    è il Broker che intercetta la richiesta sul socket per-task, verifica policy
    e budget, e inoltra verso Wadachi aggiungendo il lease firmato.
"""

from __future__ import annotations

import json
import sys
from urllib.parse import urlparse

import httpx


def _build_client(remote_url: str) -> tuple[httpx.Client, str]:
    parsed = urlparse(remote_url)
    if parsed.scheme == "unix":
        uds_path = parsed.path if not parsed.netloc else f"/{parsed.netloc}{parsed.path}"
        if not uds_path:
            raise ValueError(f"percorso UDS mancante in --remote: {remote_url!r}")
        transport = httpx.HTTPTransport(uds=uds_path)
        return httpx.Client(transport=transport, base_url="http://localhost", timeout=15.0), "/mcp"
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return httpx.Client(base_url=remote_url.rstrip("/"), timeout=15.0), "/mcp"
    raise ValueError(
        "adapter --remote consente solo unix:///... (socket per-task Broker) "
        "o http://127.0.0.1:... in dev"
    )


class RemoteAdapter:
    """Wrapper riusabile per inoltrare richieste JSON-RPC MCP al socket per-task del Broker."""

    def __init__(self, remote_url: str):
        self.client, self.endpoint = _build_client(remote_url)

    def forward_jsonrpc(self, payload: dict) -> dict:
        raw = forward_jsonrpc_line(self.client, self.endpoint, json.dumps(payload))
        return json.loads(raw)

    def close(self) -> None:
        self.client.close()


def forward_jsonrpc_line(client: httpx.Client, endpoint: str, raw_line: str) -> str:
    """Inoltra una singola riga JSON-RPC MCP al Broker senza aggiungere token locali."""
    payload = json.loads(raw_line)
    resp = client.post(
        endpoint,
        json=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    return resp.text


def run_stdio_adapter(remote_url: str) -> int:
    """Loop stdio JSON-RPC line-delimited verso il socket per-task del Broker."""
    client, endpoint = _build_client(remote_url)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                out = forward_jsonrpc_line(client, endpoint, line)
                sys.stdout.write(out.rstrip("\n") + "\n")
                sys.stdout.flush()
            except Exception as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32000, "message": f"adapter error: {type(exc).__name__}"},
                }
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
    finally:
        client.close()
    return 0
