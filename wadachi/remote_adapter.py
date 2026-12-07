"""
remote_adapter.py — Adapter MCP stdio sottile (`wadachi --remote unix://...`).

Contratto v1.0-frozen §2.2 (correzione W11-13):
  - In produzione (`WADACHI_ENV=production`) si collega SOLO al socket per-task
    esposto dal Broker dentro la sandbox del worker:
    `unix:///var/run/paios/tasks/<task_id>/memory.sock`.
  - Mai ai socket di Wadachi (`wadachi-op.sock`, `wadachi-admin.sock`, o quelli
    configurati in `WADACHI_OP_SOCKET` / `WADACHI_ADMIN_SOCKET`), in nessun profilo.
  - HTTP solo su loopback, solo fuori produzione e solo con opt-in esplicito
    `WADACHI_ADAPTER_DEV_HTTP=1`.
  - Il token di lease NON entra mai nel worker (né argv, né env, né file): lo
    aggiunge il Broker. L'adapter non invia mai `Authorization`.
  - stdout porta SOLO messaggi JSON-RPC: le notifiche (risposta 202) non
    producono output, la diagnostica va su stderr.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import PurePosixPath
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx

_TASK_SOCKET_RE = re.compile(r"^/var/run/paios/tasks/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}/memory\.sock$")
_WADACHI_SOCKET_NAMES = frozenset({"wadachi-op.sock", "wadachi-admin.sock"})
_ACCEPT = "application/json, text/event-stream"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class AdapterConfigError(ValueError):
    """Endpoint non ammesso per il profilo corrente."""


def _is_production(env: dict[str, str]) -> bool:
    return env.get("WADACHI_ENV", "").strip().lower() == "production"


def _check_unix_path(path: str, env: dict[str, str]) -> str:
    if not path or not path.startswith("/"):
        raise AdapterConfigError("percorso UDS assoluto obbligatorio")
    if ".." in PurePosixPath(path).parts:
        raise AdapterConfigError("percorso UDS con '..' non ammesso")
    forbidden = {env.get("WADACHI_OP_SOCKET", ""), env.get("WADACHI_ADMIN_SOCKET", "")} - {""}
    if PurePosixPath(path).name in _WADACHI_SOCKET_NAMES or path in forbidden:
        raise AdapterConfigError("l'adapter non si collega mai ai socket di Wadachi: usare il socket per-task del Broker")
    if _is_production(env) and not _TASK_SOCKET_RE.match(path):
        raise AdapterConfigError(
            "in produzione è ammesso solo unix:///var/run/paios/tasks/<task_id>/memory.sock"
        )
    return path


def _build_client(remote_url: str, env: dict[str, str] | None = None) -> tuple[httpx.Client, str]:
    env = dict(os.environ) if env is None else env
    parsed = urlparse(remote_url)
    if parsed.scheme == "unix":
        uds_path = parsed.path if not parsed.netloc else f"/{parsed.netloc}{parsed.path}"
        uds_path = _check_unix_path(uds_path, env)
        transport = httpx.HTTPTransport(uds=uds_path)
        return httpx.Client(transport=transport, base_url="http://localhost", timeout=15.0), "/mcp"
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        if _is_production(env):
            raise AdapterConfigError("HTTP vietato con WADACHI_ENV=production")
        if env.get("WADACHI_ADAPTER_DEV_HTTP") != "1":
            raise AdapterConfigError("HTTP su loopback solo in sviluppo con WADACHI_ADAPTER_DEV_HTTP=1")
        return httpx.Client(base_url=remote_url.rstrip("/"), timeout=15.0), "/mcp"
    raise AdapterConfigError(
        "adapter --remote consente solo unix:///... (socket per-task del Broker) "
        "o http://127.0.0.1:... in sviluppo con opt-in"
    )


def _sse_messages(text: str) -> Iterable[dict[str, Any]]:
    """Messaggi JSON-RPC dagli eventi SSE (campo `data`, anche su più righe)."""
    for block in re.split(r"\r?\n\r?\n", text):
        data = [ln[5:].lstrip() for ln in re.split(r"\r?\n", block) if ln.startswith("data:")]
        if data:
            try:
                yield json.loads("\n".join(data))
            except json.JSONDecodeError:
                continue


def _error(rpc_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


class RemoteAdapter:
    """Inoltra messaggi JSON-RPC MCP al socket per-task del Broker, senza credenziali."""

    def __init__(self, remote_url: str, env: dict[str, str] | None = None):
        self.client, self.endpoint = _build_client(remote_url, env)
        self.protocol_version: str | None = None

    def forward(self, msg: Any) -> list[dict[str, Any]]:
        """Messaggi da scrivere su stdout per `msg` (nessuno per le notifiche)."""
        rpc_id = msg.get("id") if isinstance(msg, dict) else None
        is_request = isinstance(msg, dict) and "method" in msg and "id" in msg
        headers = {"Content-Type": "application/json", "Accept": _ACCEPT}
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        resp = self.client.post(self.endpoint, content=json.dumps(msg).encode("utf-8"), headers=headers)
        if len(resp.content) > MAX_RESPONSE_BYTES:
            return [_error(rpc_id, -32000, "risposta troppo grande")] if is_request else []
        if resp.status_code == 202:
            return []
        if resp.status_code == 200 and "text/event-stream" in resp.headers.get("content-type", ""):
            out = list(_sse_messages(resp.text))
        else:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("jsonrpc") == "2.0":
                out = [body]
            else:
                # Diniego del Broker o di Wadachi (401/403/429/503…) → errore JSON-RPC
                err = body.get("error") if isinstance(body, dict) else None
                code = err.get("code") if isinstance(err, dict) else None
                out = [_error(rpc_id, -32001, f"richiesta rifiutata: {code or resp.status_code}",
                              {"status": resp.status_code, "code": code})] if is_request else []
        if is_request and msg.get("method") == "initialize":
            for m in out:
                if m.get("id") == rpc_id and isinstance(m.get("result"), dict):
                    self.protocol_version = m["result"].get("protocolVersion")
        if is_request and not any(m.get("id") == rpc_id and ("result" in m or "error" in m) for m in out):
            # Stream interrotto (es. lease revocato fra i chunk): il client non resta appeso
            out.append(_error(rpc_id, -32001, "risposta interrotta dal server"))
        return out

    def forward_jsonrpc(self, payload: dict) -> dict:
        """La risposta alla richiesta `payload`."""
        msgs = self.forward(payload)
        for m in msgs:
            if m.get("id") == payload.get("id") and ("result" in m or "error" in m):
                return m
        return msgs[-1] if msgs else {}

    def close(self) -> None:
        self.client.close()


def run_stdio_adapter(remote_url: str, stdin=None, stdout=None, stderr=None) -> int:
    """Loop stdio JSON-RPC (un messaggio per riga) verso il socket per-task del Broker."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    try:
        adapter = RemoteAdapter(remote_url)
    except AdapterConfigError as exc:
        print(f"wadachi --remote: {exc}", file=stderr)
        return 2
    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                out = [_error(None, -32700, "parse error")]
            else:
                try:
                    out = adapter.forward(msg)
                except Exception as exc:  # trasporto: mai traceback su stdout
                    print(f"wadachi --remote: {type(exc).__name__}", file=stderr)
                    is_request = isinstance(msg, dict) and "method" in msg and "id" in msg
                    out = [_error(msg.get("id"), -32000, f"adapter error: {type(exc).__name__}")] if is_request else []
            for m in out:
                stdout.write(json.dumps(m, ensure_ascii=False) + "\n")
            stdout.flush()
    finally:
        adapter.close()
    return 0
