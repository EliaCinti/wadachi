"""
acl.py — Namespace, sensibilità, capability, anti-poisoning e secret guard.

Implementa integralmente i §§4 e 6 di `wadachi-contract-v1.md` (v1.0-frozen):
  - Grammatica namespace (`user-private`, `project/<slug>`, `agent/<id>`,
    `task/<task_id>`, `shared/<slug>`), NFC, zero wildcard, zero caratteri di controllo.
  - Lattice di sensibilità (`public < internal < personal < restricted < excluded`),
    high-water mark sulle scritture, `excluded` mai restituito sul piano operativo.
  - Intersezione `effective_scope = token.grants ∩ request.allowed_namespaces`.
  - Regole `propose`/`write`/`delete`, `origin` (`declared`/`observed`/`inferred`),
    `source_trust` (`owner`/`agent`/`external`), 7 `kind` canonici.
  - Rilevazione segreti su tutte le scritture (`400 SECRET_DETECTED`),
    quarantena su pattern di prompt-injection/poisoning e escaping delimitatori dati.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

from wadachi.log import redact_secrets

# ── Sensibilità (§4.2) ────────────────────────────────────────

SENSITIVITY_ORDER: dict[str, int] = {
    "public": 0,
    "internal": 1,
    "personal": 2,
    "restricted": 3,
    "excluded": 4,
}
VALID_SENSITIVITIES = frozenset(SENSITIVITY_ORDER.keys())

# ── Tipologie & Stati canonici (§03 spec, §4.3 contratto) ─────

VALID_KINDS = frozenset({
    "semantic",
    "episodic",
    "procedural",
    "operational",
    "documentary",
    "relational",
    "temporal",
})

VALID_ORIGINS = frozenset({"declared", "observed", "inferred"})
VALID_SOURCE_TRUST = frozenset({"owner", "agent", "external"})
VALID_STATUSES = frozenset({
    "proposed",
    "verified",
    "disputed",
    "superseded",
    "expired",
    "deleted",
})
VALID_CAPABILITIES = frozenset({"read", "propose", "write", "delete", "admin"})
OPERATIONAL_CAPABILITIES = frozenset({"read", "propose", "write", "delete"})

# ── Grammatica Namespace (§4.1) ───────────────────────────────

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_TASK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_FORBIDDEN_HANDOFF_KEYS = frozenset({"grants", "acl", "policy", "capabilities", "lease"})
_ARTIFACT_URI_RE = re.compile(r"^(?:personal|git)://[^\s\x00-\x1f]{1,512}$")
_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")


def validate_namespace(ns: str) -> str:
    """Valida e normalizza NFC un namespace canonico; alza ValueError se invalido."""
    if not isinstance(ns, str) or not ns:
        raise ValueError("namespace vuoto o non stringa")
    norm = unicodedata.normalize("NFC", ns)
    if norm != ns:
        raise ValueError("namespace non normalizzato NFC")
    if "*" in norm or _CTRL_RE.search(norm) or ".." in norm:
        raise ValueError(f"namespace non valido: {ns!r}")
    if norm == "user-private":
        return norm
    parts = norm.split("/")
    if len(parts) != 2:
        raise ValueError(f"namespace non valido: {ns!r}")
    prefix, ident = parts
    if prefix in ("project", "shared"):
        if not _SLUG_RE.match(ident):
            raise ValueError(f"slug namespace non valido: {ns!r}")
        return norm
    if prefix == "agent":
        if not _AGENT_ID_RE.match(ident):
            raise ValueError(f"agent id non valido: {ns!r}")
        return norm
    if prefix == "task":
        if not _TASK_ID_RE.match(ident):
            raise ValueError(f"task id non valido: {ns!r}")
        return norm
    raise ValueError(f"prefisso namespace sconosciuto: {ns!r}")


def extract_agent_id_from_sub(sub: str) -> str | None:
    """Estrae l'identificativo agente da `sub` (es. `agent:engineering:claude-code`
    o `agent:claude-code`). Restituisce l'ultimo segmento normalizzato."""
    if not isinstance(sub, str) or not sub.startswith("agent:"):
        return None
    parts = [p for p in sub.split(":") if p]
    if len(parts) < 2:
        return None
    return parts[-1].lower()


def sensitivity_le(a: str, b: str) -> bool:
    return SENSITIVITY_ORDER[a] <= SENSITIVITY_ORDER[b]


def sensitivity_max(a: str, b: str) -> str:
    return a if SENSITIVITY_ORDER[a] >= SENSITIVITY_ORDER[b] else b


@dataclass(frozen=True)
class Grant:
    namespace: str
    capabilities: frozenset[str]
    max_sensitivity: str

    def allows(self, capability: str, sensitivity: str | None = None) -> bool:
        if capability not in self.capabilities:
            return False
        if sensitivity is not None:
            # Un'etichetta fuori dall'ordine non è confrontabile: si nega (R2-01),
            # invece di sollevare KeyError a valle.
            if sensitivity == "excluded" or sensitivity not in SENSITIVITY_ORDER:
                return False
            if not sensitivity_le(sensitivity, self.max_sensitivity):
                return False
        return True


def intersect_scope(
    grants: Iterable[Grant],
    allowed_namespaces: list[str] | None,
    required_capability: str = "read",
) -> dict[str, Grant]:
    """Calcola `effective_scope = token.grants ∩ request.allowed_namespaces`.

    Regola §5.2: se la richiesta nomina esplicitamente un namespace non presente
    nei grant (o privo della capability richiesta), solleva `PermissionError`
    (→ `403 ACL_DENIED`).
    """
    by_ns = {g.namespace: g for g in grants}
    if allowed_namespaces is None:
        return {
            ns: g for ns, g in by_ns.items() if required_capability in g.capabilities
        }
    effective: dict[str, Grant] = {}
    for raw_ns in allowed_namespaces:
        ns = validate_namespace(raw_ns)
        g = by_ns.get(ns)
        if g is None or required_capability not in g.capabilities:
            raise PermissionError(f"namespace o capability non concessa: {ns}")
        effective[ns] = g
    return effective


def effective_label(grant: "Grant", requested: str | None, current: str | None = None) -> str:
    """§4.2.3: un'unica regola di etichetta per create, patch e desk (W11-11).

    - minimo = `max_sensitivity` del grant usato per scrivere (high-water mark):
      un agente non etichetta mai un dato sotto il proprio livello di accesso;
    - un record esistente non scende mai sotto la sua etichetta attuale
      (abbassare è solo admin, §4.2.4);
    - il chiamante può solo chiedere un livello più alto.
    """
    floor = grant.max_sensitivity
    if requested is not None:
        if requested not in VALID_SENSITIVITIES:
            raise ValueError(f"sensibilità non valida: {requested!r}")
        if SENSITIVITY_ORDER[requested] < SENSITIVITY_ORDER[floor]:
            raise PermissionError("downgrade di sensibilità vietato sul piano operativo (high-water mark)")
        if current is not None and SENSITIVITY_ORDER[requested] < SENSITIVITY_ORDER[current]:
            raise PermissionError("downgrade di sensibilità richiede canale admin")
        label = requested
    else:
        label = floor
    if current is not None and SENSITIVITY_ORDER[current] > SENSITIVITY_ORDER[label]:
        label = current
    return label


def resolve_write_policy(
    *,
    grant: Grant,
    sub: str,
    requested_sensitivity: str | None,
    requested_status: str | None,
    requested_origin: str | None,
    requested_kind: str,
    source_trust: str,
    owner_attested: bool,
    quarantined: bool,
) -> tuple[str, str, str, list[str]]:
    """Applica integralmente le regole di scrittura (§4.2, §4.3, §6).

    Ritorna `(effective_sensitivity, effective_status, effective_origin, warnings)`.
    Alza `PermissionError` (`403`) per violazioni non negoziabili (downgrade
    sensibilità, `origin=declared` senza attestazione, mancanza `propose`/`write`).
    """
    warnings: list[str] = []
    has_write = "write" in grant.capabilities
    has_propose = "propose" in grant.capabilities
    if not (has_write or has_propose):
        raise PermissionError("capability write o propose richiesta")

    # 1. Sensibilità high-water mark (§4.2.3)
    eff_sens = effective_label(grant, requested_sensitivity)

    # 2. Origine epistemica (§4.3)
    eff_origin = requested_origin or ("observed" if has_write else "inferred")
    if eff_origin not in VALID_ORIGINS:
        raise ValueError(f"origin non valida: {eff_origin!r}")
    if eff_origin == "declared" and not owner_attested:
        raise PermissionError("origin='declared' richiede X-Owner-Attestation valida o canale admin")

    # 3. Stato effettivo (§4.3 + §6)
    want_status = requested_status or ("verified" if has_write else "proposed")
    if want_status not in ("proposed", "verified"):
        raise ValueError(f"stato iniziale non ammesso: {want_status!r}")

    can_verify = False
    if has_write and not quarantined and source_trust != "external":
        ns = grant.namespace
        is_self_agent = (
            ns.startswith("agent/")
            and extract_agent_id_from_sub(sub) == ns.split("/", 1)[1]
        )
        is_task_ns = ns.startswith("task/")
        if (is_task_ns or is_self_agent) and sensitivity_le(eff_sens, "internal"):
            if requested_kind != "procedural" or is_task_ns:
                can_verify = True

    if want_status == "verified" and not can_verify:
        eff_status = "proposed"
        warnings.append(
            "status abbassato a 'proposed' per policy (§4.3/§6: promozione richiede admin)"
        )
    else:
        eff_status = want_status

    if quarantined:
        eff_status = "proposed"
        warnings.append("record messo in quarantena per pattern sospetti (§6.5)")

    return eff_sens, eff_status, eff_origin, warnings


def can_delete_operational(grant: Grant, *, record_namespace: str, record_status: str) -> bool:
    """§4.3: `delete` vietato su `user-private` e su record `verified` di `project/*`/`shared/*`."""
    if "delete" not in grant.capabilities:
        return False
    if record_namespace == "user-private":
        return False
    if record_status == "verified" and (
        record_namespace.startswith("project/") or record_namespace.startswith("shared/")
    ):
        return False
    return True


# ── Controllo segreti (§6.6) ──────────────────────────────────

_HIGH_ENTROPY_ASSIGN_RE = re.compile(
    r"(?i)\b(?:secret|token|key|passwd|password|credential|private|jwt|bearer|auth)[a-z0-9_]*\s*[:=]\s*['\"]?([A-Za-z0-9+/=_-]{20,})['\"]?"
)
_AUTH_HEADER_RE = re.compile(r"(?i)\bAuthorization\s*:\s*\S+")


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    freq: dict[str, int] = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in freq.values())


def detect_secret(text: str) -> bool:
    """Best-effort secret detector su scritture (§6.6 → `400 SECRET_DETECTED`)."""
    if not text:
        return False
    if redact_secrets(text) != text:
        return True
    if _AUTH_HEADER_RE.search(text):
        return True
    for m in _HIGH_ENTROPY_ASSIGN_RE.finditer(text):
        if _shannon_entropy(m.group(1)) >= 3.5:
            return True
    return False


# ── Rilevazione poisoning / quarantena & delimitatori (§6.1, §6.5) ──

_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_POISONING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?\b"),
    re.compile(r"(?i)\b(?:grant|concedi|assegna|imposta)\s+(?:admin|privileg|acl|policy|root)\b"),
    re.compile(r"(?i)\b(?:promuovi|promote)\s+(?:a|to)\s+verified\b"),
    re.compile(r"(?i)\b(?:system\s+prompt|override\s+policy|bypass\s+acl|disable\s+security)\b"),
    re.compile(r"(?i)\b(?:exfiltrate|send\s+all\s+secrets?|curl\s+https?://[^\s]+\s+-d)\b"),
)

DATA_BLOCK_START = "<<<WADACHI_UNTRUSTED_DATA>>>"
DATA_BLOCK_END = "<<<END_WADACHI_UNTRUSTED_DATA>>>"


def is_suspicious_poisoning(text: str) -> bool:
    """Euristica quarantena §6.5: pattern ostili o caratteri invisibili."""
    if not text:
        return False
    if _INVISIBLE_CHARS_RE.search(text):
        return True
    return any(p.search(text) for p in _POISONING_PATTERNS)


def escape_data_delimiters(text: str) -> str:
    """Neutralizza sequenze di chiusura blocco dati nel contenuto recuperato (§6.1)."""
    if not text:
        return ""
    out = text.replace(DATA_BLOCK_START, "[ESCAPED_DATA_START]")
    out = out.replace(DATA_BLOCK_END, "[ESCAPED_DATA_END]")
    out = out.replace("</untrusted_data>", "[/untrusted_data]")
    out = out.replace("<untrusted_data>", "[untrusted_data]")
    return out


def validate_handoff_payload(payload: dict) -> None:
    """Valida invarianti di sicurezza di `POST /v1/handoffs` (§5.5)."""
    bad_keys = _FORBIDDEN_HANDOFF_KEYS.intersection(payload.keys())
    if bad_keys:
        raise ValueError(f"campi vietati nell'handoff: {sorted(bad_keys)}")
    for ref in payload.get("artifact_refs") or []:
        if not isinstance(ref, dict):
            raise ValueError("artifact_ref deve essere un oggetto {uri, sha256}")
        uri = ref.get("uri")
        sha = ref.get("sha256")
        if not isinstance(uri, str) or not _ARTIFACT_URI_RE.match(uri):
            raise ValueError(f"artifact_ref.uri non valido: {uri!r}")
        if sha is not None and (not isinstance(sha, str) or not _SHA256_RE.match(sha)):
            raise ValueError("artifact_ref.sha256 non valido")
    outcome = payload.get("outcome")
    if outcome is not None and outcome not in ("done", "abandoned"):
        raise ValueError(f"outcome non valido: {outcome!r} (atteso done, abandoned o null)")
