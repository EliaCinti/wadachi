"""
uid.py — identificatori pubblici UUIDv7 (RFC 9562) e digest canonici.

Contratto v1.0-frozen §5.2:
  - L'API espone solo `uid` (UUIDv7, 74 bit casuali). L'`id` intero di SQLite
    resta interno e non compare in risposte, citazioni né `omissions`.
  - `request_digest` (§3.7): `sha256(METHOD || path || sha256(body canonico))`
    per legare gli admin token alla singola richiesta e ai suoi parametri.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any


def uuid7(now_ms: int | None = None) -> str:
    """Genera un UUIDv7 conforme a RFC 9562 (48 bit ms + 74 bit casuali)."""
    ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    ms &= (1 << 48) - 1
    rand = os.urandom(10)
    rand_a = int.from_bytes(rand[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand[2:], "big") & ((1 << 62) - 1)

    val = (ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    h = f"{val:032x}"
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> bytes:
    """Serializzazione JSON deterministica per digest e hash-chain audit."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def canonical_body_sha256(body: bytes) -> str:
    """SHA-256 del body JSON canonico (o dei byte grezzi se vuoto/non-JSON)."""
    if not body or not body.strip():
        return sha256_hex(b"")
    try:
        parsed = json.loads(body.decode("utf-8"))
        return sha256_hex(canonical_json(parsed))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return sha256_hex(body)


def request_digest(method: str, path: str, body: bytes) -> str:
    """§3.7: `sha256(METHOD || path || sha256(body canonico JSON))`."""
    body_hash = canonical_body_sha256(body)
    material = f"{method.upper()}{path}{body_hash}".encode("utf-8")
    return sha256_hex(material)
