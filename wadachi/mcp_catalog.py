"""
mcp_catalog.py — Catalogo dei tool MCP del piano operativo (contratto v1.0-frozen §4.5).

Esattamente i 25 tool dell'allowlist, ognuno con `inputSchema` (JSON Schema) e
mappato sullo stesso metodo di `ServerStore` dell'endpoint `/v1` corrispondente,
con la stessa autorizzazione. I parametri seguono il Server Mode (UID stringa,
namespace, `expected_revision`), non gli id numerici del server legacy.

Il toolset `maintenance` e `register_project` non compaiono: sono solo admin.
Un nome fuori catalogo riceve un errore JSON-RPC, mai un'esecuzione.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from wadachi.acl import VALID_KINDS, VALID_ORIGINS, VALID_SENSITIVITIES, VALID_SOURCE_TRUST, VALID_STATUSES
from wadachi.auth import LeaseClaims
from wadachi.server_store import ApiError, ServerStore
from wadachi.uid import canonical_body_sha256, canonical_json

PEER_ROLE = "paios-broker"

Handler = Callable[[ServerStore, LeaseClaims, dict[str, Any], str], dict[str, Any]]


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    is_write: bool
    handler: Handler

    def descriptor(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema}


# ── Schemi ────────────────────────────────────────────────────

def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


S = {"type": "string"}
UID = {"type": "string", "description": "UID della memoria (mem_…)"}
NS = {"type": "string", "description": "Namespace, es. project/alpha"}
NS_LIST = {"type": "array", "items": {"type": "string"}, "description": "Sottoinsieme dei namespace del lease"}
REV = {"type": "integer", "minimum": 1, "description": "Revisione attesa (OCC)"}
IKEY = {"type": "string", "description": "Chiave di idempotenza per i retry"}
TAGS = {"type": "array", "items": {"type": "string"}}


def _int(lo: int, hi: int, default: int) -> dict[str, Any]:
    return {"type": "integer", "minimum": lo, "maximum": hi, "default": default}


def _enum(values: frozenset[str]) -> dict[str, Any]:
    return {"type": "string", "enum": sorted(values)}


_MEMORY_PROPS = {
    "namespace": NS, "title": S, "content": S, "tags": TAGS, "kind": _enum(VALID_KINDS), "category": S,
    "sensitivity": _enum(VALID_SENSITIVITIES), "status": _enum(VALID_STATUSES),
    "origin": _enum(VALID_ORIGINS), "source_trust": _enum(VALID_SOURCE_TRUST), "idempotency_key": IKEY,
}
_HANDOFF_PROPS = {
    "namespace": NS, "slug": S, "objective": S, "next_action": S, "task_id": S,
    "expected_revision": REV, "state": S, "from_runtime": S, "recipient": S,
    "artifact_refs": {"type": "array", "items": {"type": "object"}},
    "limits": {"type": "array", "items": {"type": "string"}},
    "outcome": {"type": ["string", "null"], "enum": ["done", "abandoned", None]},
    "idempotency_key": IKEY,
}


# ── Argomenti ─────────────────────────────────────────────────

def check_arguments(tool: McpTool, args: Any) -> dict[str, Any]:
    """Controllo strutturale minimo contro lo schema: oggetto, campi noti, obbligatori, tipi base."""
    if not isinstance(args, dict):
        raise ApiError(400, "INVALID_PAYLOAD", "arguments deve essere un oggetto")
    props = tool.input_schema.get("properties", {})
    unknown = set(args) - set(props)
    if unknown:
        raise ApiError(400, "INVALID_PAYLOAD", f"argomenti sconosciuti: {sorted(unknown)}")
    missing = [k for k in tool.input_schema.get("required", []) if args.get(k) in (None, "")]
    if missing:
        raise ApiError(400, "INVALID_PAYLOAD", f"argomenti obbligatori mancanti: {missing}")
    py = {"string": str, "integer": int, "array": list, "object": dict, "boolean": bool}
    for k, v in args.items():
        t = props[k].get("type")
        types = t if isinstance(t, list) else [t]
        if v is None and "null" in types:
            continue
        ok = any(
            isinstance(v, py[x]) and not (x == "integer" and isinstance(v, bool))
            for x in types if x in py
        )
        if not ok:
            raise ApiError(400, "INVALID_PAYLOAD", f"tipo non valido per {k!r}")
    return args


def _digest(name: str, args: dict[str, Any]) -> str:
    return canonical_body_sha256(canonical_json({"tool": name, "arguments": args}))


def _ikey(args: dict[str, Any], rid: str) -> str:
    return str(args.get("idempotency_key") or rid)


# ── Handler ───────────────────────────────────────────────────

def _store_memory(store, lease, args, rid):
    payload = {k: v for k, v in args.items() if k != "idempotency_key"}
    return store.create_memory(
        lease, payload=payload, idempotency_key=_ikey(args, rid), body_digest=_digest("store_memory", args),
        owner_attested=False, peer_uid_role=PEER_ROLE, request_id=rid,
    )[1]


def _store_decision(store, lease, args, rid):
    parts = [args["decision"].strip()]
    for label, key in (("Motivazione", "rationale"), ("Alternative scartate", "alternatives"), ("Contesto", "context")):
        if args.get(key):
            parts.append(f"## {label}\n\n{args[key].strip()}")
    payload = {
        "namespace": args["namespace"], "title": args.get("title") or args["decision"].strip()[:120],
        "content": "\n\n".join(parts), "tags": args.get("tags") or [], "category": "decision",
    }
    return store.create_memory(
        lease, payload=payload, idempotency_key=_ikey(args, rid), body_digest=_digest("store_decision", args),
        owner_attested=False, peer_uid_role=PEER_ROLE, request_id=rid,
    )[1]


def _recall(store, lease, args, rid):
    return store.search(
        lease, query=args["query"], allowed_namespaces=args.get("allowed_namespaces"),
        limit=args.get("limit", 5), cursor=args.get("cursor", 0), peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _get_memory(store, lease, args, rid):
    return store.get_memory(lease, uid=args["uid"], peer_uid_role=PEER_ROLE, request_id=rid)


def _expand_memory(store, lease, args, rid):
    out = []
    for uid in args["uids"][:10]:
        try:
            out.append(store.get_memory(lease, uid=str(uid), peer_uid_role=PEER_ROLE, request_id=rid)["data"])
        except ApiError as exc:
            if exc.status_code == 503:
                # R6-01: mai assorbire un degrado di integrità canonica in una risposta 200
                raise
            out.append({"uid": str(uid), "error": exc.code})
    return store._envelope(lease, rid, {"memories": out, "count": len(out)})


def _list_memories(store, lease, args, rid):
    return store.scoped_list(
        lease, namespace=args.get("namespace"), category=args.get("category"),
        limit=args.get("limit", 50), cursor=args.get("cursor", 0), peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _list_decisions(store, lease, args, rid):
    return store.scoped_list(
        lease, namespace=args.get("namespace"), category="decision", limit=args.get("limit", 20),
        peer_uid_role=PEER_ROLE, request_id=rid, operation="MCP list_decisions",
    )


def _get_context(store, lease, args, rid):
    payload = {
        "task_id": lease.task_id,
        "query": args.get("task_description") or args.get("query") or "context",
        "max_tokens": args.get("max_tokens", 600),
    }
    if args.get("allowed_namespaces") is not None:
        payload["allowed_namespaces"] = args["allowed_namespaces"]
    return store.compile_context(lease, payload=payload, peer_uid_role=PEER_ROLE, request_id=rid)


def _update_memory(store, lease, args, rid):
    patch = {k: args[k] for k in ("expected_revision", "content", "tags", "sensitivity", "valid_from", "valid_to") if k in args}
    return store.patch_memory(lease, uid=args["uid"], payload=patch, peer_uid_role=PEER_ROLE, request_id=rid)


def _flag_stale(store, lease, args, rid):
    from wadachi.server_store import _utcnow

    patch = {"expected_revision": args["expected_revision"], "valid_to": args.get("valid_to") or _utcnow()}
    return store.patch_memory(lease, uid=args["uid"], payload=patch, peer_uid_role=PEER_ROLE, request_id=rid)


def _delete_memory(store, lease, args, rid):
    return store.delete_memory(lease, uid=args["uid"], actor=lease.sub, peer_uid_role=PEER_ROLE, request_id=rid)


def _related(store, lease, args, rid):
    return store._envelope(lease, rid, store.scoped_related(lease, args["uid"], args.get("limit", 5)))


def _recall_associative(store, lease, args, rid):
    return store.scoped_recall_associative(
        lease, query=args["query"], namespace=args.get("namespace"), limit=args.get("limit", 5),
        peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _memory_graph(store, lease, args, rid):
    return store.scoped_memory_graph(
        lease, namespace=args.get("namespace"), focus_uid=args.get("focus_uid"),
        peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _why(store, lease, args, rid):
    return store.scoped_why(
        lease, question=args["question"], namespace=args.get("namespace"), limit=args.get("limit", 2),
        peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _as_of(store, lease, args, rid):
    return store.scoped_as_of(
        lease, date=args["date"], uid=args.get("uid"), namespace=args.get("namespace"),
        limit=args.get("limit", 15), peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _memory_history(store, lease, args, rid):
    return store.scoped_history(lease, uid=args["uid"], peer_uid_role=PEER_ROLE, request_id=rid)


def _handoff(name):
    def run(store, lease, args, rid):
        payload = {k: v for k, v in args.items() if k != "idempotency_key"}
        return store.upsert_handoff(
            lease, payload=payload, idempotency_key=_ikey(args, rid), body_digest=_digest(name, args),
            peer_uid_role=PEER_ROLE, request_id=rid,
        )[1]
    return run


def _desk_read(store, lease, args, rid):
    payload = {"task_id": lease.task_id, "query": args.get("slug") or "handoff", "max_tokens": 256,
               "include_handoff": True}
    if args.get("allowed_namespaces") is not None:
        payload["allowed_namespaces"] = args["allowed_namespaces"]
    return store.compile_context(lease, payload=payload, peer_uid_role=PEER_ROLE, request_id=rid)


def _brain_watermark(store, lease, args, rid):
    return store.scoped_watermark(lease, namespace=args.get("namespace"), peer_uid_role=PEER_ROLE, request_id=rid)


def _changed_since(store, lease, args, rid):
    return store.scoped_changed_since(
        lease, watermark=args["watermark"], namespace=args.get("namespace"), limit=args.get("limit", 50),
        peer_uid_role=PEER_ROLE, request_id=rid,
    )


def _brain_status(store, lease, args, rid):
    return store._envelope(lease, rid, store.scoped_status(lease))


def _list_projects(store, lease, args, rid):
    return store.scoped_projects(lease, peer_uid_role=PEER_ROLE, request_id=rid)


def _manual(store, lease, args, rid):
    return {"data": {"tools": [{"name": t.name, "description": t.description, "write": t.is_write}
                               for t in CATALOG.values()],
                     "note": "Toolset maintenance e register_project: solo piano admin."}}


# ── Catalogo ──────────────────────────────────────────────────

_TOOLS = [
    McpTool("store_memory", "Salva una memoria nel namespace indicato (POST /v1/memories).",
            _obj(_MEMORY_PROPS, ["namespace", "title", "content"]), True, _store_memory),
    McpTool("store_decision", "Salva una decisione con motivazione e alternative (POST /v1/memories, category decision).",
            _obj({"namespace": NS, "decision": S, "title": S, "rationale": S, "alternatives": S, "context": S,
                  "tags": TAGS, "idempotency_key": IKEY}, ["namespace", "decision"]), True, _store_decision),
    McpTool("recall", "Cerca nelle memorie leggibili dal lease (POST /v1/search).",
            _obj({"query": S, "allowed_namespaces": NS_LIST, "limit": _int(1, 50, 5), "cursor": _int(0, 10_000, 0)},
                 ["query"]), False, _recall),
    McpTool("get_memory", "Legge una memoria per UID (GET /v1/memories/{uid}).",
            _obj({"uid": UID}, ["uid"]), False, _get_memory),
    McpTool("list_memories", "Elenca le memorie in scope, più recenti prima.",
            _obj({"namespace": NS, "category": S, "limit": _int(1, 200, 50), "cursor": _int(0, 100_000, 0)}),
            False, _list_memories),
    McpTool("expand_memory", "Legge per intero fino a 10 memorie per UID.",
            _obj({"uids": {"type": "array", "items": {"type": "string"}, "maxItems": 10}}, ["uids"]),
            False, _expand_memory),
    McpTool("get_context", "ContextPack per il task del lease (POST /v1/context).",
            _obj({"task_description": S, "query": S, "allowed_namespaces": NS_LIST,
                  "max_tokens": _int(64, 16_000, 600)}), False, _get_context),
    McpTool("update_memory", "Aggiorna contenuto o tag con revisione attesa (PATCH /v1/memories/{uid}).",
            _obj({"uid": UID, "expected_revision": REV, "content": S, "tags": TAGS,
                  "sensitivity": _enum(VALID_SENSITIVITIES), "valid_from": S, "valid_to": S},
                 ["uid", "expected_revision"]), True, _update_memory),
    McpTool("flag_stale", "Segna una memoria come non più valida da ora (PATCH valid_to).",
            _obj({"uid": UID, "expected_revision": REV, "valid_to": S}, ["uid", "expected_revision"]),
            True, _flag_stale),
    McpTool("delete_memory", "Cancella una memoria (DELETE /v1/memories/{uid}).",
            _obj({"uid": UID}, ["uid"]), True, _delete_memory),
    McpTool("related_memories", "Vicini nel grafo costruito sui soli nodi in scope.",
            _obj({"uid": UID, "limit": _int(1, 50, 5)}, ["uid"]), False, _related),
    McpTool("recall_associative", "Ricerca più vicini nel grafo in scope.",
            _obj({"query": S, "namespace": NS, "limit": _int(1, 20, 5)}, ["query"]), False, _recall_associative),
    McpTool("memory_graph", "Forma del grafo in scope: archi, hub, isolati.",
            _obj({"namespace": NS, "focus_uid": UID}), False, _memory_graph),
    McpTool("why", "Decisioni pertinenti alla domanda, con le memorie collegate.",
            _obj({"question": S, "namespace": NS, "limit": _int(1, 10, 2)}, ["question"]), False, _why),
    McpTool("as_of", "Memorie com'erano a una data, dalla storia delle versioni.",
            _obj({"date": S, "uid": UID, "namespace": NS, "limit": _int(1, 50, 15)}, ["date"]), False, _as_of),
    McpTool("memory_history", "Date delle modifiche di una memoria.",
            _obj({"uid": UID}, ["uid"]), False, _memory_history),
    McpTool("desk", "Apre o aggiorna un handoff (POST /v1/handoffs).",
            _obj(_HANDOFF_PROPS, ["namespace", "slug"]), True, _handoff("desk")),
    McpTool("desk_read", "Rilegge l'handoff nel ContextPack del task.",
            _obj({"slug": S, "allowed_namespaces": NS_LIST}), False, _desk_read),
    McpTool("desk_log", "Aggiorna stato e prossimo passo di un handoff (POST /v1/handoffs).",
            _obj(_HANDOFF_PROPS, ["namespace", "slug"]), True, _handoff("desk_log")),
    McpTool("brain_watermark", "Posizione corrente fra le memorie in scope.",
            _obj({"namespace": NS}), False, _brain_watermark),
    McpTool("changed_since", "Memorie in scope aggiornate dopo una posizione.",
            _obj({"watermark": {"type": "object"}, "namespace": NS, "limit": _int(1, 200, 50)}, ["watermark"]),
            False, _changed_since),
    McpTool("brain_status", "Namespace e conteggio delle memorie in scope.", _obj({}), False, _brain_status),
    McpTool("list_projects", "Namespace leggibili dal lease con il numero di memorie.", _obj({}), False, _list_projects),
    McpTool("list_decisions", "Decisioni in scope, più recenti prima.",
            _obj({"namespace": NS, "limit": _int(1, 200, 20)}), False, _list_decisions),
    McpTool("manual", "Descrizione statica dei tool disponibili.", _obj({}), False, _manual),
]

CATALOG: dict[str, McpTool] = {t.name: t for t in _TOOLS}
assert len(CATALOG) == 25

# Toolset riservato al piano admin (§4.5): nominato solo per distinguere il diniego.
ADMIN_ONLY_TOOLS = frozenset({
    "set_belief", "accept_insight", "reject_insight", "merge_memories", "sleep", "consolidate", "reflect",
    "rebuild_entity_graph", "review_beliefs", "review_procedures", "list_insights", "register_project",
})
