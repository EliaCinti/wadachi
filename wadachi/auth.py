"""
auth.py — Keyring JWKS Ed25519 e validazione normativa JWS/JWT (v1.0-frozen §3).

Implementa:
  - Caricamento fail-closed dei keyring JWKS (`broker.pub.jwks` e `sovereign.pub.jwks`),
    solo chiavi OKP Ed25519, con `kid` multipli e ricarica su `SIGHUP`.
  - Validazione in 10 passi (§3.2): solo `alg == "EdDSA"`, rifiuto di header
    `jwk`/`jku`/`x5u`/`x5c`/`crit`, `kid` noto nel keyring corretto (mai Broker
    al posto di Sovereign o viceversa), `typ`/`iss`/`aud`, skew 30 s, TTL max.
  - Verifica lease operativi (`paios-lease+jwt`), revoche (`paios-revocation+jwt`),
    heartbeat Sovereign (`paios-heartbeat+jwt`), emergency-stop (asimmetria
    fail-safe: firma valida accettata anche se `expires_at` scaduto), resume
    (stretto: `stop_id`, `nonce` monouso, TTL ≤ 120 s, `step_up`), admin token
    (`paios-admin+jwt`, TTL ≤ 60 s, `jti` monouso, `req_digest`, `step_up`) e
    `X-Owner-Attestation`.
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from wadachi.acl import (
    Grant,
    OPERATIONAL_CAPABILITIES,
    VALID_SENSITIVITIES,
    extract_agent_id_from_sub,
    validate_namespace,
)
from wadachi.uid import request_digest, sha256_hex

CLOCK_SKEW_SECONDS = 30
MAX_LEASE_TTL_SECONDS = 900
MAX_RESUME_TTL_SECONDS = 120
MAX_ADMIN_TTL_SECONDS = 60
MAX_ATTESTATION_TTL_SECONDS = 60
MAX_GRANTS_PER_LEASE = 16

_FORBIDDEN_JWS_HEADERS = frozenset({"jwk", "jku", "x5u", "x5c", "crit"})


class AuthError(Exception):
    """Errore di autenticazione/validazione token con codice HTTP e code contratto."""

    def __init__(self, code: str, message: str, status_code: int = 401):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class KeyringError(RuntimeError):
    """Errore nel caricamento di un keyring JWKS (causa fail-closed EMERGENCY_STOP)."""


class Ed25519Keyring:
    """Keyring in sola lettura di chiavi pubbliche Ed25519 caricato da JWKS JSON."""

    def __init__(self, keys: dict[str, Ed25519PublicKey], source: str = ""):
        if not keys:
            raise KeyringError(f"keyring vuoto: {source}")
        self._keys = dict(keys)
        self.source = source

    @classmethod
    def from_jwks_dict(cls, data: dict[str, Any], source: str = "<memory>") -> "Ed25519Keyring":
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise KeyringError(f"JWKS non valido ({source}): manca lista 'keys'")
        for raw_entry in data["keys"]:
            if not isinstance(raw_entry, dict):
                raise KeyringError(f"voce JWKS non valida ({source})")
            if "d" in raw_entry:
                raise KeyringError(f"chiave privata vietata nel keyring pubblico {source}")
        try:
            jwk_set = jwt.PyJWKSet.from_dict(data)
        except Exception as exc:
            raise KeyringError(f"JWKS non caricabile ({source}): {exc}") from exc
        keys: dict[str, Ed25519PublicKey] = {}
        for jwk_obj in jwk_set.keys:
            raw = jwk_obj._jwk_data
            if raw.get("kty") != "OKP" or raw.get("crv") != "Ed25519":
                raise KeyringError(f"chiave non Ed25519 nel keyring {source}: {raw.get('kid')!r}")
            if "d" in raw:
                raise KeyringError(f"chiave privata vietata nel keyring pubblico {source}")
            kid = jwk_obj.key_id
            if not kid or not isinstance(kid, str):
                raise KeyringError(f"chiave senza kid nel keyring {source}")
            pub = jwk_obj.key
            if not isinstance(pub, Ed25519PublicKey):
                raise KeyringError(f"chiave {kid!r} non è Ed25519PublicKey")
            keys[kid] = pub
        return cls(keys, source=source)

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        *,
        production: bool = False,
        _profile: "KeyringProfile | None" = None,
    ) -> "Ed25519Keyring":
        """§3.8 (W11-09, R2-06): il file si apre senza seguire symlink e si controlla
        sullo stesso descrittore da cui si legge (nessuna finestra fra controllo e uso)."""
        p = Path(path)
        try:
            data = json.loads(
                _read_protected_file(p, production=production, _profile=_profile).decode("utf-8")
            )
        except KeyringError:
            raise
        except Exception as exc:
            raise KeyringError(f"impossibile leggere keyring {p}: {exc}") from exc
        return cls.from_jwks_dict(data, source=str(p))

    def raw_public_keys(self) -> dict[str, bytes]:
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        return {kid: k.public_bytes(Encoding.Raw, PublicFormat.Raw) for kid, k in self._keys.items()}

    def get(self, kid: str) -> Ed25519PublicKey | None:
        return self._keys.get(kid)

    @property
    def kids(self) -> list[str]:
        return sorted(self._keys.keys())


MAX_KEYRING_BYTES = 64 * 1024


@dataclass(frozen=True)
class KeyringProfile:
    """Profilo di protezione atteso sul file keyring (§3.8, R2-06)."""

    uid: int
    gid: int
    mode: int


# Profilo congelato dal contratto §3.8: `root:wheel 0444` (su macOS/BSD gid 0 = wheel).
PRODUCTION_KEYRING_PROFILE = KeyringProfile(uid=0, gid=0, mode=0o444)


def validate_keyring_stat(
    st: Any,
    path: Path,
    *,
    production: bool,
    profile: KeyringProfile | None = None,
) -> None:
    """Valida i metadati `fstat` di un keyring rispetto al profilo contrattuale (§3.8, R2-06).

    Funzione pura su `os.stat_result`: verificabile sia con stat sintetici
    (`root:wheel 0444`) sia sul descrittore reale in `_read_protected_file`.
    """
    import os
    import stat as st_mod

    if not st_mod.S_ISREG(st.st_mode):
        raise KeyringError(f"keyring non è un file regolare: {path}")
    if st.st_size > MAX_KEYRING_BYTES:
        raise KeyringError(f"keyring troppo grande: {path}")

    if production or profile is not None:
        eff = profile if profile is not None else PRODUCTION_KEYRING_PROFILE
        if st.st_uid != eff.uid:
            raise KeyringError(f"owner del keyring non fidato ({st.st_uid} != {eff.uid}): {path}")
        if st.st_gid != eff.gid:
            raise KeyringError(f"gruppo del keyring inatteso ({st.st_gid} != {eff.gid}): {path}")
        actual_mode = st_mod.S_IMODE(st.st_mode)
        if actual_mode != eff.mode:
            raise KeyringError(
                f"modo del keyring non conforme ({oct(actual_mode)} != {oct(eff.mode)}): {path}"
            )
        return

    if st.st_mode & (st_mod.S_IWGRP | st_mod.S_IWOTH):
        raise KeyringError(
            f"keyring scrivibile da gruppo o altri ({oct(st_mod.S_IMODE(st.st_mode))}): {path}"
        )
    if st.st_uid not in {0, os.geteuid()}:
        raise KeyringError(f"owner del keyring non fidato ({st.st_uid}): {path}")


def _read_protected_file(
    path: Path,
    *,
    production: bool,
    _profile: KeyringProfile | None = None,
) -> bytes:
    """Lettura di un keyring pubblico con i controlli del §3.8.

    Sempre: `O_NOFOLLOW`, file regolare, dimensione limitata.
    Produzione: profilo esatto `root:wheel 0444` (`PRODUCTION_KEYRING_PROFILE`)
    e antenati fidati non scrivibili da altri.
    """
    import os

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise KeyringError(f"keyring non apribile (symlink o mancante?) {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        validate_keyring_stat(st, path, production=production, profile=_profile)
        if production:
            from wadachi.uds_layout import UdsLayoutError, check_trusted_ancestors

            trusted_uid = _profile.uid if _profile is not None else PRODUCTION_KEYRING_PROFILE.uid
            try:
                check_trusted_ancestors(Path(os.path.realpath(path)), trusted_uid)
            except UdsLayoutError as exc:
                raise KeyringError(f"antenati del keyring non fidati: {exc}") from exc
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_KEYRING_BYTES:
                raise KeyringError(f"keyring troppo grande: {path}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_keyring_pair(
    broker_path: str | Path,
    sovereign_path: str | Path,
    *,
    production: bool = False,
    _profile: KeyringProfile | None = None,
) -> tuple["Ed25519Keyring", "Ed25519Keyring"]:
    """Carica entrambi i ring e li verifica come coppia, oppure solleva (W11-09, R2-06).

    Una chiave Broker non è mai accettata per messaggi Sovereign e viceversa
    (§3.8): nessun `kid` e nessun materiale di chiave in comune. Chi chiama
    pubblica la coppia solo dopo che questa funzione è tornata.
    """
    bk = Ed25519Keyring.from_file(broker_path, production=production, _profile=_profile)
    sk = Ed25519Keyring.from_file(sovereign_path, production=production, _profile=_profile)
    shared_kids = set(bk.kids) & set(sk.kids)
    if shared_kids:
        raise KeyringError(f"kid presenti in entrambi i keyring: {sorted(shared_kids)}")
    if set(bk.raw_public_keys().values()) & set(sk.raw_public_keys().values()):
        raise KeyringError("la stessa chiave pubblica compare nel keyring Broker e in quello Sovereign")
    return bk, sk


@dataclass(frozen=True)
class LeaseClaims:
    jti: str
    sub: str
    task_id: str
    correlation_id: str
    policy_version: str
    epoch: int
    grants: tuple[Grant, ...]
    iat: int
    nbf: int
    exp: int


@dataclass(frozen=True)
class AdminClaims:
    jti: str
    sub: str
    req_digest: str
    amr: tuple[str, ...]
    iat: int
    exp: int


def _decode_jws_strict(
    token: str,
    keyring: Ed25519Keyring,
    *,
    expected_typ: str,
    expected_iss: str,
    expected_aud: str,
    now: float | None = None,
    allow_expired: bool = False,
    max_ttl: int | None = None,
) -> dict[str, Any]:
    """Passi 1–6 di §3.2: validazione crittografica e temporale stretta."""
    if not token or not isinstance(token, str) or token.count(".") != 2:
        raise AuthError("AUTH_INVALID", "JWS compatto mancante o malformato", 401)
    try:
        header = jwt.get_unverified_header(token)
    except Exception as exc:
        raise AuthError("AUTH_INVALID", f"header JWS non valido: {exc}", 401) from exc

    # Passo 1: solo EdDSA esatto
    if header.get("alg") != "EdDSA":
        raise AuthError("AUTH_INVALID", "algoritmo JWS non consentito (richiesto EdDSA)", 401)

    # Passo 2: rifiuta chiavi incorporate o header critici
    if _FORBIDDEN_JWS_HEADERS.intersection(header.keys()):
        raise AuthError("AUTH_INVALID", "header JWS vietato presente", 401)

    # Passo 3: kid noto nel keyring corretto
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise AuthError("AUTH_INVALID", "kid mancante", 401)
    pub = keyring.get(kid)
    if pub is None:
        raise AuthError("AUTH_INVALID", "kid sconosciuto nel keyring", 401)

    # Passo 4: solo la firma Ed25519. iss/aud/typ al passo 5, tempi al passo 6:
    # l'ordine conta per la precedenza degli errori (§3.2, W11-16).
    try:
        payload = jwt.decode(
            token,
            key=pub,
            algorithms=["EdDSA"],
            options={
                "verify_signature": True,
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
                "verify_iss": False,
                "verify_aud": False,
            },
        )
    except Exception as exc:
        raise AuthError("AUTH_INVALID", f"verifica firma fallita: {exc}", 401) from exc

    if not isinstance(payload, dict):
        raise AuthError("AUTH_INVALID", "payload JWS non oggetto JSON", 401)

    # Passo 5: iss, aud, typ
    if payload.get("iss") != expected_iss:
        raise AuthError("AUTH_INVALID", f"iss errato (atteso {expected_iss})", 401)
    aud = payload.get("aud")
    if not (aud == expected_aud or (isinstance(aud, list) and aud == [expected_aud])):
        raise AuthError("AUTH_INVALID", f"aud errato (atteso {expected_aud})", 401)
    if header.get("typ") != expected_typ:
        raise AuthError("AUTH_INVALID", f"typ JWS errato (atteso {expected_typ})", 401)

    # Passo 6: controlli temporali (esclusi solo per emergency-stop fail-safe)
    if not allow_expired:
        ts = time.time() if now is None else float(now)
        iat = payload.get("iat")
        exp = payload.get("exp")
        nbf = payload.get("nbf", iat)
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (iat, exp, nbf)):
            raise AuthError("AUTH_INVALID", "claim temporali iat/nbf/exp mancanti o non numerici", 401)
        if iat > ts + CLOCK_SKEW_SECONDS:
            raise AuthError("AUTH_INVALID", "iat nel futuro oltre clock skew", 401)
        if ts < nbf - CLOCK_SKEW_SECONDS:
            raise AuthError("AUTH_INVALID", "token non ancora valido (nbf)", 401)
        if ts >= exp + CLOCK_SKEW_SECONDS:
            raise AuthError("AUTH_INVALID", "token scaduto (exp)", 401)
        if exp <= iat:
            raise AuthError("AUTH_INVALID", "exp <= iat", 401)
        if max_ttl is not None and (exp - iat) > max_ttl:
            raise AuthError("AUTH_INVALID", f"TTL token supera il massimo ({max_ttl}s)", 401)

    return payload


def parse_and_validate_lease(
    token: str,
    broker_keyring: Ed25519Keyring,
    *,
    now: float | None = None,
) -> LeaseClaims:
    """Valida firma, header, tempi e struttura dei grant di un lease operativo (§3.1–3.2)."""
    p = _decode_jws_strict(
        token,
        broker_keyring,
        expected_typ="paios-lease+jwt",
        expected_iss="paios-broker",
        expected_aud="wadachi-v1",
        now=now,
        allow_expired=False,
        max_ttl=MAX_LEASE_TTL_SECONDS,
    )

    for req in ("jti", "sub", "task_id", "correlation_id", "policy_version"):
        val = p.get(req)
        if not isinstance(val, str) or not val.strip():
            raise AuthError("AUTH_INVALID", f"claim obbligatorio mancante: {req}", 401)

    epoch = p.get("epoch")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise AuthError("AUTH_INVALID", "claim epoch mancante o invalido", 401)

    raw_grants = p.get("grants")
    if not isinstance(raw_grants, list) or not raw_grants or len(raw_grants) > MAX_GRANTS_PER_LEASE:
        raise AuthError("AUTH_INVALID", "grants mancanti o oltre il limite (1..16)", 401)

    sub = p["sub"]
    agent_id = extract_agent_id_from_sub(sub)
    parsed_grants: list[Grant] = []
    seen_ns: set[str] = set()
    for rg in raw_grants:
        if not isinstance(rg, dict):
            raise AuthError("AUTH_INVALID", "grant non oggetto", 401)
        try:
            ns = validate_namespace(rg.get("namespace", ""))
        except ValueError as exc:
            raise AuthError("AUTH_INVALID", str(exc), 401) from exc
        if ns in seen_ns:
            raise AuthError("AUTH_INVALID", f"namespace duplicato nei grants: {ns}", 401)
        seen_ns.add(ns)

        caps = rg.get("capabilities")
        if not isinstance(caps, list) or not caps or not all(isinstance(c, str) for c in caps):
            raise AuthError("AUTH_INVALID", "capabilities grant non valide", 401)
        cap_set = frozenset(caps)
        # §4.3: 'admin' in un lease Broker invalida l'INTERO lease (401)
        if "admin" in cap_set or not cap_set.issubset(OPERATIONAL_CAPABILITIES):
            raise AuthError("AUTH_INVALID", "capability non consentita in un lease operativo", 401)

        # §3.1: grant su agent/<id> con write valido solo se <id> coincide con sub
        if ns.startswith("agent/") and "write" in cap_set:
            ns_agent = ns.split("/", 1)[1]
            if not agent_id or ns_agent != agent_id:
                raise AuthError("AUTH_INVALID", "write su agent/<altro> vietato nel lease", 401)

        max_sens = rg.get("max_sensitivity")
        if max_sens not in VALID_SENSITIVITIES or max_sens == "excluded":
            raise AuthError("AUTH_INVALID", "max_sensitivity non valida nel lease", 401)

        parsed_grants.append(Grant(namespace=ns, capabilities=cap_set, max_sensitivity=max_sens))

    iat = int(p["iat"])
    nbf = int(p.get("nbf", iat))
    exp = int(p["exp"])
    return LeaseClaims(
        jti=p["jti"],
        sub=sub,
        task_id=p["task_id"],
        correlation_id=p["correlation_id"],
        policy_version=p["policy_version"],
        epoch=epoch,
        grants=tuple(parsed_grants),
        iat=iat,
        nbf=nbf,
        exp=exp,
    )


# ── Comandi firmati del piano di controllo (W11-05) ───────────

_REGISTERED_CLAIMS = frozenset({"iss", "aud", "sub", "iat", "nbf", "exp", "jti"})

COMMAND_FIELDS: dict[str, frozenset[str]] = {
    # §3.3 (R2-04): SOLO le quattro forme restrittive; qualunque altro campo → 400.
    # Il cutoff temporale `revoked_at` è sempre l'`iat` firmato del JWS.
    "revocation": frozenset({"lease_ids", "principals", "task_ids", "min_valid_epoch"}),
    # §3.5 (R2-04): tutti i 5 campi del contratto
    "heartbeat": frozenset({"seq", "issued_at", "state", "min_valid_epoch", "policy_version"}),
    # §3.6 (R2-04): tutti i 5 campi del contratto
    "emergency_stop": frozenset({"stop_id", "nonce", "issued_at", "expires_at", "reason"}),
    # §3.6 (R2-04): tutti i 6 campi del contratto
    "resume": frozenset({"stop_id", "nonce", "issued_at", "expires_at", "approved_by", "amr"}),
}

COMMAND_REQUIRED: dict[str, frozenset[str]] = {
    "revocation": frozenset(),
    "heartbeat": frozenset({"seq", "issued_at", "state", "min_valid_epoch", "policy_version"}),
    "emergency_stop": frozenset({"stop_id", "nonce", "issued_at", "expires_at", "reason"}),
    "resume": frozenset({"stop_id", "nonce", "issued_at", "expires_at", "approved_by", "amr"}),
}


_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:\d{2})$"
)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _as_exact_epoch(value: Any, field: str) -> Fraction:
    """R3-02 / R4-03: converte un istante in `Fraction` esatto (secondi da epoch UTC) senza troncare.

    Accetta:
      - `int` (non `bool`)
      - `float` finito (conservando la parte frazionaria per rilevare drift sub-secondo)
      - stringa RFC 3339 con timezone esplicita (`Z`/`z` o offset `±HH:MM`) e frazione
        decimale di lunghezza arbitraria (ms, µs, ns, ...) senza mai passare attraverso
        `datetime.microseconds`.
    """
    if isinstance(value, bool):
        raise AuthError("INVALID_PAYLOAD", f"{field} non è un istante valido", 400)
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AuthError("INVALID_PAYLOAD", f"{field} non è un istante finito", 400)
        return Fraction(Decimal(str(value)))
    if isinstance(value, str) and value and len(value) <= 64:
        m = _RFC3339_RE.match(value)
        if m is not None:
            date_part, time_part, frac_part, tz_part = m.groups()
            tz_norm = "+00:00" if tz_part in ("Z", "z") else tz_part
            try:
                dt = datetime.fromisoformat(f"{date_part}T{time_part}{tz_norm}")
            except ValueError:
                dt = None
            if dt is not None and dt.tzinfo is not None:
                delta = dt.astimezone(timezone.utc) - _EPOCH_UTC
                whole_secs = int(delta // timedelta(seconds=1))
                if not frac_part:
                    return Fraction(whole_secs)
                return Fraction(whole_secs) + Fraction(int(frac_part), 10 ** len(frac_part))
    raise AuthError("INVALID_PAYLOAD", f"{field} non è un istante valido", 400)


def _require_nonempty_str(command: dict[str, Any], *fields: str) -> None:
    for f in fields:
        v = command.get(f)
        if not isinstance(v, str) or not v.strip():
            raise AuthError("INVALID_PAYLOAD", f"{f} deve essere una stringa non vuota", 400)


def extract_signed_command(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    """Il comando da applicare è il payload JWS firmato, non il body (W11-05, R2-04, R3-02).

    Campi ammessi e obbligatori seguono esattamente la forma wire del contratto:
    - claim sconosciuto o mancante → 400 senza mutazioni;
    - `issued_at`/`expires_at` devono coincidere **esattamente** (senza
      troncamento al secondo) con `iat`/`exp` firmati (anche per lo STOP, che
      però NON viene mai confrontato con l'orologio di sistema per l'asimmetria
      fail-safe del §3.6);
    - per `revocation` sono ammesse solo le 4 forme restrittive (almeno una
      valorizzata); `principals` e `task_ids` sono liste di stringhe e il cutoff
      è sempre l'`iat` firmato del JWS.
    """
    allowed = COMMAND_FIELDS[kind]
    extra = set(payload) - allowed - _REGISTERED_CLAIMS
    if extra:
        raise AuthError("INVALID_PAYLOAD", f"claim non ammessi nel comando {kind}: {sorted(extra)}", 400)
    command = {k: payload[k] for k in allowed if k in payload}
    missing = [k for k in sorted(COMMAND_REQUIRED[kind]) if k not in command]
    if missing:
        raise AuthError("INVALID_PAYLOAD", f"claim obbligatori mancanti nel comando {kind}: {missing}", 400)

    if kind == "revocation":
        has_form = False
        for list_field in ("lease_ids", "principals", "task_ids"):
            if list_field in command:
                vals = command[list_field]
                if not isinstance(vals, list) or not all(isinstance(v, str) and v for v in vals):
                    raise AuthError("INVALID_PAYLOAD", f"{list_field} deve essere una lista di stringhe non vuote", 400)
                if vals:
                    has_form = True
        if "min_valid_epoch" in command:
            ep = command["min_valid_epoch"]
            if not isinstance(ep, int) or isinstance(ep, bool) or ep < 0:
                raise AuthError("INVALID_PAYLOAD", "min_valid_epoch deve essere intero >= 0", 400)
            has_form = True
        if not has_form:
            raise AuthError("INVALID_PAYLOAD", "revoca senza alcuna forma restrittiva", 400)
        return command

    if kind == "heartbeat":
        _require_nonempty_str(command, "policy_version")
    elif kind == "emergency_stop":
        _require_nonempty_str(command, "stop_id", "nonce", "reason")
    elif kind == "resume":
        _require_nonempty_str(command, "stop_id", "nonce", "approved_by")

    # Coerenza interna esatta fra tempi applicativi e claim JWS `iat`/`exp` (senza clock check per STOP)
    iat_raw = payload.get("iat")
    if not isinstance(iat_raw, (int, float)) or isinstance(iat_raw, bool):
        raise AuthError("INVALID_PAYLOAD", "claim iat mancante o non numerico", 400)
    iat_exact = _as_exact_epoch(iat_raw, "iat")
    if "issued_at" in command and _as_exact_epoch(command["issued_at"], "issued_at") != iat_exact:
        raise AuthError("INVALID_PAYLOAD", "issued_at non coincide esattamente con iat firmato", 400)

    if "expires_at" in command:
        exp_raw = payload.get("exp")
        if not isinstance(exp_raw, (int, float)) or isinstance(exp_raw, bool):
            raise AuthError("INVALID_PAYLOAD", "claim exp mancante o non numerico", 400)
        exp_exact = _as_exact_epoch(exp_raw, "exp")
        if _as_exact_epoch(command["expires_at"], "expires_at") != exp_exact:
            raise AuthError("INVALID_PAYLOAD", "expires_at non coincide esattamente con exp firmato", 400)
        if exp_exact <= iat_exact:
            raise AuthError("INVALID_PAYLOAD", "expires_at deve essere > issued_at", 400)

    return command


def verify_revocation_jws(
    token: str,
    keyring: Ed25519Keyring,
    *,
    plane: str,
    now: float | None = None,
) -> dict[str, Any]:
    """Valida JWS di revoca (`paios-revocation+jwt`) su piano operativo o admin (§3.3)."""
    if plane == "op":
        iss, aud = "paios-broker", "wadachi-v1"
    else:
        iss, aud = "paios-sovereign", "wadachi-admin"
    return _decode_jws_strict(
        token,
        keyring,
        expected_typ="paios-revocation+jwt",
        expected_iss=iss,
        expected_aud=aud,
        now=now,
        allow_expired=False,
        max_ttl=300,
    )


def verify_heartbeat_jws(
    token: str,
    sovereign_keyring: Ed25519Keyring,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    return _decode_jws_strict(
        token,
        sovereign_keyring,
        expected_typ="paios-heartbeat+jwt",
        expected_iss="paios-sovereign",
        expected_aud="wadachi-admin",
        now=now,
        allow_expired=False,
        max_ttl=120,
    )


def verify_emergency_stop_jws(
    token: str,
    sovereign_keyring: Ed25519Keyring,
) -> dict[str, Any]:
    """§3.6.5 Asimmetria fail-safe: accetta firma Sovereign valida anche se scaduto."""
    return _decode_jws_strict(
        token,
        sovereign_keyring,
        expected_typ="paios-emergency-stop+jwt",
        expected_iss="paios-sovereign",
        expected_aud="wadachi-admin",
        allow_expired=True,
    )


def verify_resume_jws(
    token: str,
    sovereign_keyring: Ed25519Keyring,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """§3.6 Resume stretto: TTL ≤ 120 s, `stop_id`, `nonce`, `amr` con `step_up`."""
    p = _decode_jws_strict(
        token,
        sovereign_keyring,
        expected_typ="paios-resume+jwt",
        expected_iss="paios-sovereign",
        expected_aud="wadachi-admin",
        now=now,
        allow_expired=False,
        max_ttl=MAX_RESUME_TTL_SECONDS,
    )
    amr = p.get("amr")
    if not isinstance(amr, list) or "step_up" not in amr:
        raise AuthError("AUTH_INVALID", "resume richiede step_up in amr", 403)
    for req in ("stop_id", "nonce", "approved_by"):
        if not isinstance(p.get(req), str) or not p[req].strip():
            raise AuthError("AUTH_INVALID", f"claim resume mancante: {req}", 400)
    return p


def verify_admin_jws(
    token: str,
    sovereign_keyring: Ed25519Keyring,
    *,
    method: str,
    path: str,
    body: bytes,
    require_step_up: bool = False,
    now: float | None = None,
) -> AdminClaims:
    """§3.7 Admin token monouso legato al digest della richiesta."""
    p = _decode_jws_strict(
        token,
        sovereign_keyring,
        expected_typ="paios-admin+jwt",
        expected_iss="paios-sovereign",
        expected_aud="wadachi-admin",
        now=now,
        allow_expired=False,
        max_ttl=MAX_ADMIN_TTL_SECONDS,
    )
    jti = p.get("jti")
    sub = p.get("sub")
    req_dig = p.get("req_digest")
    if not all(isinstance(v, str) and v.strip() for v in (jti, sub, req_dig)):
        raise AuthError("AUTH_INVALID", "claim admin obbligatori mancanti (jti/sub/req_digest)", 401)
    expected_dig = request_digest(method, path, body)
    if req_dig != expected_dig:
        raise AuthError("AUTH_INVALID", "req_digest non corrisponde alla richiesta", 403)
    raw_amr = p.get("amr") or []
    if not isinstance(raw_amr, list) or not all(isinstance(x, str) for x in raw_amr):
        raise AuthError("AUTH_INVALID", "amr non valido", 401)
    amr = tuple(raw_amr)
    if require_step_up and "step_up" not in amr:
        raise AuthError("ACL_DENIED", "operazione admin richiede step_up", 403)
    return AdminClaims(
        jti=jti,
        sub=sub,
        req_digest=req_dig,
        amr=amr,
        iat=int(p["iat"]),
        exp=int(p["exp"]),
    )


def verify_owner_attestation(
    token: str,
    broker_keyring: Ed25519Keyring,
    *,
    body: bytes,
    now: float | None = None,
) -> bool:
    """§4.3 Attestazione Broker `X-Owner-Attestation` per `origin='declared'`."""
    p = _decode_jws_strict(
        token,
        broker_keyring,
        expected_typ="paios-owner-attestation+jwt",
        expected_iss="paios-broker",
        expected_aud="wadachi-v1",
        now=now,
        allow_expired=False,
        max_ttl=MAX_ATTESTATION_TTL_SECONDS,
    )
    expected = sha256_hex(body)
    if p.get("payload_digest") != expected:
        raise AuthError("ACL_DENIED", "payload_digest di X-Owner-Attestation non corrisponde", 403)
    return True
