"""Helper condivisi per i test di sicurezza e contratto W-P1.1 (v1.0-frozen)."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from wadachi.auth import Ed25519Keyring
from wadachi.http_server import ServerContext, create_admin_app, create_op_app
from wadachi.server_store import ServerStore
from wadachi.uid import canonical_body_sha256, request_digest, uuid7


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class KeyPair:
    def __init__(self, kid: str):
        self.kid = kid
        self.private = Ed25519PrivateKey.generate()
        self.public = self.private.public_key()
        self.raw_pub = self.public.public_bytes(Encoding.Raw, PublicFormat.Raw)

    def jwk_dict(self) -> dict[str, Any]:
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "use": "sig",
            "alg": "EdDSA",
            "kid": self.kid,
            "x": _b64u(self.raw_pub),
        }

    def jwks(self) -> dict[str, Any]:
        return {"keys": [self.jwk_dict()]}

    def sign(
        self,
        payload: dict[str, Any],
        *,
        typ: str,
        kid: str | None = None,
        extra_headers: dict[str, Any] | None = None,
    ) -> str:
        headers: dict[str, Any] = {"alg": "EdDSA", "typ": typ, "kid": kid or self.kid}
        if extra_headers:
            headers.update(extra_headers)
        return jwt.encode(payload, self.private, algorithm="EdDSA", headers=headers)


class ServerHarness:
    """Ambiente sintetico completo con Broker key, Sovereign key, ServerStore e 2 app ASGI."""

    def __init__(self, tmp_path: Path, *, auto_heartbeat: bool = True):
        self.tmp_path = tmp_path
        self.brain_dir = tmp_path / "brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        (self.brain_dir / ".synthetic-brain").write_text("synthetic\n", encoding="utf-8")

        self.broker_key = KeyPair("broker-2026-01")
        self.sovereign_key = KeyPair("sovereign-2026-01")

        self.broker_jwks_path = tmp_path / "broker.pub.jwks"
        self.sovereign_jwks_path = tmp_path / "sovereign.pub.jwks"
        self.broker_jwks_path.write_text(json.dumps(self.broker_key.jwks()), encoding="utf-8")
        self.sovereign_jwks_path.write_text(json.dumps(self.sovereign_key.jwks()), encoding="utf-8")

        self.tombstone_log = tmp_path / "service" / "tombstones.jsonl"
        self.export_dir = tmp_path / "exports"

        self.store = ServerStore(
            self.brain_dir,
            tombstone_log_path=self.tombstone_log,
            tombstone_log_init=True,
            export_dir=self.export_dir,
        )
        self.ctx = ServerContext(
            self.store,
            broker_keyring=Ed25519Keyring.from_file(self.broker_jwks_path),
            sovereign_keyring=Ed25519Keyring.from_file(self.sovereign_jwks_path),
            broker_keyring_path=self.broker_jwks_path,
            sovereign_keyring_path=self.sovereign_jwks_path,
        )
        self.op_app = create_op_app(self.ctx)
        self.admin_app = create_admin_app(self.ctx)
        self._hb_seq = 0
        if auto_heartbeat:
            self.send_heartbeat_direct(state="RUNNING", min_valid_epoch=1)

    def send_heartbeat_direct(
        self,
        *,
        state: str = "RUNNING",
        min_valid_epoch: int = 1,
        policy_version: str = "pol-1",
    ) -> dict[str, Any]:
        self._hb_seq += 1
        return self.store.apply_heartbeat(
            {
                "seq": self._hb_seq,
                "issued_at": int(time.time()),
                "state": state,
                "min_valid_epoch": min_valid_epoch,
                "policy_version": policy_version,
            },
            actor="paios-supervisor",
            peer_uid_role="paios-supervisor",
        )

    def make_lease(
        self,
        *,
        sub: str = "agent:claude-code",
        task_id: str = "task_01",
        correlation_id: str = "corr_01",
        policy_version: str = "pol-1",
        epoch: int = 1,
        grants: list[dict[str, Any]] | None = None,
        ttl: int = 300,
        iat_offset: int = 0,
        nbf_offset: int = 0,
        jti: str | None = None,
        key: KeyPair | None = None,
        aud: str = "wadachi-v1",
        iss: str = "paios-broker",
        typ: str = "paios-lease+jwt",
        extra_headers: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        iat = now + iat_offset
        payload = {
            "iss": iss,
            "aud": aud,
            "jti": jti or f"lease_{uuid7()}",
            "sub": sub,
            "task_id": task_id,
            "correlation_id": correlation_id,
            "policy_version": policy_version,
            "epoch": epoch,
            "iat": iat,
            "nbf": iat + nbf_offset,
            "exp": iat + ttl,
            "grants": grants
            if grants is not None
            else [
                {
                    "namespace": "project/alpha",
                    "capabilities": ["read", "propose", "write", "delete"],
                    "max_sensitivity": "internal",
                }
            ],
        }
        return (key or self.broker_key).sign(payload, typ=typ, extra_headers=extra_headers)

    # W11-05: il comando del piano di controllo sta nei claim firmati.
    # Il body, se presente, deve coincidere canonicamente con `command`.

    def make_revocation_token(
        self,
        *,
        plane: str = "op",
        key: KeyPair | None = None,
        command: dict[str, Any] | None = None,
        iat: int | None = None,
        exp: int | None = None,
    ) -> str:
        now = int(time.time())
        t_iat = now if iat is None else int(iat)
        t_exp = (now + 60) if exp is None else int(exp)
        k = key or (self.broker_key if plane == "op" else self.sovereign_key)
        iss = "paios-broker" if plane == "op" else "paios-sovereign"
        aud = "wadachi-v1" if plane == "op" else "wadachi-admin"
        return k.sign(
            {"iss": iss, "aud": aud, "sub": iss, "iat": t_iat, "nbf": t_iat, "exp": t_exp, **(command or {})},
            typ="paios-revocation+jwt",
        )

    def make_heartbeat_token(
        self,
        *,
        key: KeyPair | None = None,
        command: dict[str, Any] | None = None,
        iat: int | None = None,
    ) -> str:
        now = int(time.time()) if iat is None else int(iat)
        cmd = dict(command) if command is not None else {}
        if command is not None and "issued_at" not in cmd:
            cmd["issued_at"] = now
        return (key or self.sovereign_key).sign(
            {
                "iss": "paios-sovereign", "aud": "wadachi-admin", "sub": "paios-supervisor",
                "iat": now, "nbf": now, "exp": now + 60, **cmd,
            },
            typ="paios-heartbeat+jwt",
        )

    def make_emergency_stop_token(
        self,
        *,
        exp_offset: int = 60,
        iat_offset: int | None = None,
        key: KeyPair | None = None,
        command: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        t_exp = now + exp_offset
        t_iat = (now + iat_offset) if iat_offset is not None else min(now - 10, t_exp - 60)
        cmd = dict(command) if command is not None else {}
        if command is not None:
            cmd.setdefault("nonce", f"nonce_{uuid7()}")
            cmd.setdefault("issued_at", t_iat)
            cmd.setdefault("expires_at", t_exp)
            cmd.setdefault("reason", "test_emergency_stop")
        return (key or self.sovereign_key).sign(
            {
                "iss": "paios-sovereign",
                "aud": "wadachi-admin",
                "sub": "paios-sovereign",
                "iat": t_iat,
                "exp": t_exp,
                **cmd,
            },
            typ="paios-emergency-stop+jwt",
        )

    def make_resume_token(
        self,
        *,
        stop_id: str,
        nonce: str,
        amr: list[str] | None = None,
        ttl: int = 60,
        key: KeyPair | None = None,
    ) -> str:
        now = int(time.time())
        return (key or self.sovereign_key).sign(
            {
                "iss": "paios-sovereign",
                "aud": "wadachi-admin",
                "sub": "owner",
                "approved_by": "owner",
                "stop_id": stop_id,
                "nonce": nonce,
                "issued_at": now,
                "expires_at": now + ttl,
                "amr": amr if amr is not None else ["step_up"],
                "iat": now,
                "nbf": now,
                "exp": now + ttl,
            },
            typ="paios-resume+jwt",
        )

    def make_admin_token(
        self,
        *,
        method: str,
        path: str,
        body: bytes = b"",
        step_up: bool = True,
        ttl: int = 45,
        jti: str | None = None,
        key: KeyPair | None = None,
        override_digest: str | None = None,
    ) -> str:
        now = int(time.time())
        digest = override_digest if override_digest is not None else request_digest(method, path, body)
        return (key or self.sovereign_key).sign(
            {
                "iss": "paios-sovereign",
                "aud": "wadachi-admin",
                "jti": jti or f"adm_{uuid7()}",
                "sub": "owner",
                "amr": ["step_up"] if step_up else ["session"],
                "req_digest": digest,
                "iat": now,
                "nbf": now,
                "exp": now + ttl,
            },
            typ="paios-admin+jwt",
        )

    def make_owner_attestation(self, body: bytes, *, key: KeyPair | None = None) -> str:
        from wadachi.uid import sha256_hex

        now = int(time.time())
        return (key or self.broker_key).sign(
            {
                "iss": "paios-broker",
                "aud": "wadachi-v1",
                "sub": "owner",
                "payload_digest": sha256_hex(body),
                "iat": now,
                "nbf": now,
                "exp": now + 60,
            },
            typ="paios-owner-attestation+jwt",
        )
