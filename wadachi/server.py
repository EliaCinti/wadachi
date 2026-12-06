"""
Wadachi MCP Server — persistent memory + semantic search for Claude Code / Desktop.

Tools (31), grouped by area:
  Memory:       store_memory, get_memory, list_memories, update_memory, delete_memory, memory_history
  Search/Ctx:   recall, get_context, expand_memory, brain_status
  Decisions:    store_decision, list_decisions
  Projects:     register_project, list_projects
  Constellation: recall_associative, related_memories, memory_graph, rebuild_entity_graph
  Beliefs:      review_beliefs, set_belief, flag_stale
  Reflection:   reflect, list_insights, accept_insight, reject_insight
  Procedural:   review_procedures
  Consolidation: consolidate, merge_memories, sleep
  Provenance/Time: why, as_of
"""

import functools
import json
import os
import sys
import time

# Add parent dir to path so imports work when run directly
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp.server.fastmcp import FastMCP
from wadachi import __version__
from wadachi.log import setup as _log_setup
from wadachi.store import MemoryStore
from wadachi import desk as D
from wadachi.search import SearchEngine
from wadachi.graph import MemoryGraph
from wadachi.entities import EntityGraph
from wadachi.beliefs import BeliefReviewer
from wadachi.reflect import Reflector
from wadachi.procedural import ProceduralReviewer

# ── Init ──────────────────────────────────────────────────────

# default: ~/.wadachi, ma se esiste un brain legacy in ~/.engram continua a usarlo
_legacy_brain = os.path.expanduser("~/.engram")
_default_brain = _legacy_brain if os.path.isdir(_legacy_brain) else os.path.expanduser("~/.wadachi")
brain_dir = os.environ.get("BRAIN_DIR", _default_brain)
log = _log_setup(brain_dir)
store = MemoryStore(brain_dir)
search_engine = SearchEngine(store)
log.info("wadachi %s — brain: %s, search: %s", __version__, brain_dir,
         "semantic" if search_engine.semantic_available else "keyword")


def _instrumented(fn):
    """Ogni tool loggato: durata a DEBUG, eccezioni con traceback a ERROR.

    Le eccezioni vengono ri-alzate (il protocollo MCP le riporta al client);
    il log su file è ciò che l'utente può allegare a una segnalazione.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            out = fn(*args, **kwargs)
            log.debug("tool %s ok (%.0f ms)", fn.__name__, (time.perf_counter() - t0) * 1000)
            return out
        except Exception:
            # W15: mai loggare i valori grezzi di args/kwargs (possono contenere
            # contenuto personale o segreti) — solo nome tool, conteggio e chiavi.
            log.exception(
                "tool %s FALLITO (n_args=%d, kwargs_keys=%s)",
                fn.__name__, len(args), sorted(kwargs.keys()),
            )
            raise
    return wrapper


# ── Toolset: quali strumenti stanno in menù ───────────────────
#
# Misurato su 741 trascrizioni (D40): 19 strumenti su 33 non erano mai stati
# chiamati. Classificati per *momento d'uso* invece che per funzione, quelli di
# manutenzione erano 1 usato su 11 — non perché descritti male, ma perché
# chiedono il momento in cui ci si siede a curare il brain, che dentro una
# sessione di lavoro non arriva mai. Sono in menù al pasto sbagliato.
#
# La ricerca 2026 misura la scelta dello strumento degradare da >90% con pochi
# strumenti a ~13% con molti, con la soglia intorno ai 20-25. Il pattern è
# quello dei *toolsets* del GitHub MCP Server: gruppi abilitabili, non tutto
# sempre. Qui il gruppo `maintenance` resta invocabile — dal CLI (`wadachi
# sleep`) e attraverso il manuale — ma non occupa contesto in ogni sessione.

WORK = "work"              # mentre si lavora: in menù
MAINTENANCE = "maintenance"  # il rituale di cura del brain: fuori menù

_TOOLSETS: dict[str, str] = {}   # nome dello strumento → toolset
_EXPOSED: list[str] = []          # nomi effettivamente registrati su MCP

_ENABLED = {
    t.strip()
    for t in os.environ.get("WADACHI_TOOLSETS", WORK).split(",")
    if t.strip()
}


def _dumps(obj, **kwargs) -> str:
    """Serializza JSON in UTF-8 leggibile: niente escape ASCII (\\u00e8) sul filo MCP."""
    kwargs.setdefault("ensure_ascii", False)
    return json.dumps(obj, **kwargs)


def tool(*dargs, toolset: str = WORK, **dkwargs):
    """Come @mcp.tool(), ma con logging trasparente e un toolset.

    Uno strumento fuori dai toolset attivi resta una funzione normale del
    modulo — chiamabile dal CLI, dai test e dal manuale — semplicemente non
    viene registrato su MCP, quindi non costa contesto.

    `structured_output=False` di default: tutti gli strumenti restituiscono
    già testo (markdown o JSON); senza quel flag FastMCP li ri-avvolge in
    `{"result": "<stringa escaped>"}`, raddoppiando gli escape sul filo.
    """
    dkwargs.setdefault("structured_output", False)

    def deco(fn):
        _TOOLSETS[fn.__name__] = toolset
        wrapped = _instrumented(fn)
        if toolset in _ENABLED:
            _EXPOSED.append(fn.__name__)
            return mcp.tool(*dargs, **dkwargs)(wrapped)
        return wrapped
    return deco


def exposed_tool_names() -> list[str]:
    """I nomi degli strumenti effettivamente in menù, in ordine di registrazione."""
    return list(_EXPOSED)


def tools_in(toolset: str) -> list[str]:
    """I nomi degli strumenti di un toolset, esposti o no."""
    return [n for n, t in _TOOLSETS.items() if t == toolset]

mcp = FastMCP(
    "wadachi",
    instructions="""A persistent Brain that survives across sessions: memories, decisions, and
desks — a desk being a plan you can put down and pick back up.

**Start here.** `get_context` loads what this project already knows. Before
investigating anything, `recall` — it may already be stored. Always pass `cwd`:
the server cannot see where it is called from, and without it scopes to the
wrong project.

**A desk is for work that outlives one reply.** `desk(action="open", …)` records
the objective, what "done" means, and a plan of steps. `desk_log(done=…, note=…)`
ticks a step and **returns the next unfinished one** — the desk is the cursor of
the work, not a report written afterwards. Put the failures in `note`: they are
what stops the next attempt from repeating this one. `desk_read` picks the work
back up; `desk(action="close", distil=…)` turns it into memory.

**Store what cost you time** — a decision and its why, a pattern, a bug and its
fix, a config detail that took digging. Use `store_decision` when you chose
between alternatives: what you picked, why, and what you rejected. Categories:
`architecture`, `bugfix`, `config`, `pattern`, `context`, `reference`, `note`.

**Link memories** with `[[#42]]` or `[[file-slug]]`. Links are graph edges:
associative recall, provenance and consolidation all travel on them. The brain
dir is a valid Obsidian vault and an OKF bundle.
""",
)


def _collisions_for(*, kind, row_id, text, project, watermark):
    """Collision candidates for a write (ADR-0026), or [] when unavailable.

    Never raises into the write path: a memory that was stored successfully must
    not be reported as failed because the *advisory* check tripped. A failure
    here costs a warning, not a write.
    """
    if not watermark or not row_id:
        return []
    try:
        from wadachi.collisions import find_collisions
        return find_collisions(store, kind=kind, row_id=row_id, text=text,
                               project=project, watermark=watermark)
    except Exception as e:  # noqa: BLE001 — advisory only, see docstring
        log.warning("collision check failed: %s", e)
        return []


# ── Memory Tools ──────────────────────────────────────────────


@tool()
def brain_watermark(project: str | None = None) -> str:
    """Where the brain is right now — take this before starting work.

    Returns the highest id in each table, which is a position you can come back
    to: `changed_since` will tell you everything that appeared after it, and
    passing it to `store_memory` lets the brain warn you if somebody else wrote
    something close while you were working.

    Cheap on purpose (an index lookup, nothing embedded), so taking one at the
    start of every task costs nothing.

    Args:
        project: Scope the position to one project. Use the SAME value here and
            in `changed_since` — a project-scoped position means nothing when
            compared against another project's ids.
    """
    return _dumps(store.watermark(project), indent=2)


@tool()
def changed_since(watermark: dict, project: str | None = None, limit: int = 50) -> str:
    """What appeared in the brain after a position you took earlier.

    Answers "what did I miss while I was working?" without a search: no query,
    no embeddings, just the rows that came after. Use it when resuming, before
    concluding, or any time a decision depends on the state of things.

    Args:
        watermark: the object returned by `brain_watermark`.
        project: same scope you used when taking the watermark.
        limit: maximum rows per table.
    """
    return _dumps(store.changed_since(watermark, project, limit), indent=2)


@tool()
def store_memory(
    content: str,
    title: str,
    project: str = "global",
    tags: list[str] | None = None,
    category: str = "note",
    since_watermark: dict | None = None,
) -> str:
    """Use this the moment you figure something out — a bug, a config quirk, a pattern — so the next session starts knowing it.

    Args:
        content: The information to remember (markdown supported).
        title: Short descriptive title for this memory.
        project: Project name (use 'global' for cross-project knowledge).
        tags: Keywords for easier retrieval (e.g. ["python", "fastapi", "auth"]).
        category: One of: architecture, bugfix, config, pattern, context, reference, note.
        since_watermark: the position from `brain_watermark` when you started.
            Supply it and the reply carries `collisions`: anything written by
            somebody else since then that is close to what you just stored.
            The memory is saved either way — this warns, it never blocks.
    """
    result = store.store_memory(content, title, project, tags, category)
    result["collisions"] = _collisions_for(
        kind="memories", row_id=result.get("id"),
        text=f"{title}. Tags: {', '.join(tags or [])}. {content[:1000]}",
        project=project, watermark=since_watermark,
    )
    return _dumps(result, indent=2)


@tool()
def recall(
    query: str,
    project: str | None = None,
    limit: int = 5,
    neighbors: bool = False,
) -> str:
    """Search the Brain semantically. Use this to find relevant memories before starting work.

    Args:
        query: Natural language query describing what you're looking for.
        project: Scope search to a specific project (None = search all).
        limit: Maximum number of results to return.
        neighbors: Attach each result's strongest graph neighbours (1 hop, typed) —
            graph-aware recall: what's CONNECTED surfaces even if not textually similar.
    """
    results = search_engine.search(query, project=project, limit=limit)
    results = _annotate_beliefs(results)
    if project:
        # evidence scoping: chi legge sa se l'evidenza è del progetto o cross-cutting
        for r in results:
            if r.get("type") == "memory":
                r["scope"] = "global" if r.get("project") == "global" else "project"
    if neighbors and results:
        g = _assoc_graph(project)
        for r in results:
            if r.get("type") == "memory" and r["id"] in g.nodes:
                linked = g.related(r["id"], limit=3)
                if linked:
                    r["linked"] = [{"label": x["label"], "rel": x["rel"],
                                    "title": x["title"][:70]} for x in linked]
    if not results:
        mode = "semantic" if search_engine.semantic_available else "keyword"
        return _dumps({
            "results": [],
            "message": f"No relevant memories found (search mode: {mode}). Consider storing useful information as you work.",
        })

    return _dumps({
        "results": results,
        "search_mode": "semantic" if search_engine.semantic_available else "keyword",
        "count": len(results),
    }, indent=2)


@tool()
def get_memory(memory_id: int) -> str:
    """Use this when you already have a memory id and want everything it says.

    Args:
        memory_id: The numeric ID of the memory to retrieve.
    """
    result = store.get_memory(memory_id)
    if result is None:
        return _dumps({"error": f"Memory #{memory_id} not found."})
    return _dumps(result, indent=2)


@tool()
def list_memories(
    project: str | None = None,
    category: str | None = None,
) -> str:
    """Use this to browse what a project holds when you do not have a query to search for.

    Args:
        project: Filter by project name.
        category: Filter by category (architecture, bugfix, config, pattern, context, reference, note).
    """
    results = store.list_memories(project, category)
    return _dumps({"memories": results, "count": len(results)}, indent=2)


@tool()
def update_memory(
    memory_id: int,
    content: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Use this when something you already stored turns out to be incomplete or wrong. Prior versions are kept.

    Args:
        memory_id: The numeric ID of the memory to update.
        content: New content (replaces existing). Pass None to keep current content.
        tags: New tags (replaces existing). Pass None to keep current tags.
    """
    success = store.update_memory(memory_id, content, tags)
    if success:
        return _dumps({"status": "updated", "id": memory_id})
    return _dumps({"error": f"Memory #{memory_id} not found."})


@tool()
def delete_memory(memory_id: int) -> str:
    """Use this only when a memory was a mistake. If it is merely outdated, flag_stale keeps it recoverable.

    Args:
        memory_id: The numeric ID of the memory to delete.
    """
    success = store.delete_memory(memory_id)
    if success:
        return _dumps({"status": "deleted", "id": memory_id})
    return _dumps({"error": f"Memory #{memory_id} not found."})


# ── Decision Tools ────────────────────────────────────────────


@tool()
def store_decision(
    decision: str,
    rationale: str = "",
    alternatives: str = "",
    context: str = "",
    project: str = "global",
    since_watermark: dict | None = None,
) -> str:
    """Use this whenever you choose between real alternatives, so a future session sees the reasoning instead of re-debating it.

    Args:
        decision: What was decided.
        rationale: Why this choice was made.
        alternatives: What other options were considered and why they were rejected.
        context: Surrounding context that influenced the decision.
        project: Project this decision belongs to.
        since_watermark: the position from `brain_watermark` when you started.
            Supply it and the reply carries `collisions`: anything written by
            somebody else since then that is close to what you just decided —
            which is exactly how two agents deciding opposite things gets
            caught. The decision is saved either way.
    """
    result = store.store_decision(decision, rationale, alternatives, context, project)
    result["collisions"] = _collisions_for(
        kind="decisions", row_id=result.get("id"),
        text=f"{decision}. {rationale} {context}",
        project=project, watermark=since_watermark,
    )
    return _dumps(result, indent=2)


@tool()
def list_decisions(
    project: str | None = None,
    limit: int = 20,
) -> str:
    """Use this before making a call that feels familiar — the choice may already have been made and argued.

    Args:
        project: Filter by project name.
        limit: Maximum number of decisions to return.
    """
    results = store.list_decisions(project, limit)
    return _dumps({"decisions": results, "count": len(results)}, indent=2)


# ── Project Tools ─────────────────────────────────────────────


@tool()
def register_project(
    name: str,
    description: str = "",
    paths: list[str] | None = None,
) -> str:
    """Use this once per project, so later sessions detect it from the working directory and memories land in the right scope.

    Args:
        name: Short project identifier (e.g. 'feynotes', 'laplacebo').
        description: What this project is about.
        paths: Filesystem paths associated with this project (for auto-detection).
    """
    result = store.register_project(name, description, paths)
    return _dumps(result, indent=2)


@tool()
def list_projects() -> str:
    """Use this when you need to know which project names exist before scoping a memory."""
    results = store.list_projects()
    return _dumps({"projects": results, "count": len(results)}, indent=2)


# ── Context Tool (the killer feature) ────────────────────────


def _est_tokens(text: str) -> int:
    """Stima grossolana ma stabile: ~4 caratteri per token."""
    return len(text) // 4


def _brain_proposals() -> list[str]:
    """Le proposte del brain — la filosofia in azione: il software PROPONE
    (spiegando cosa e perché), l'umano decide. Appare in ogni get_context.
    Best-effort e a buon mercato: SQL + una cache scritta dal sonno.
    """
    props = []
    try:
        ins = store.list_insights(status="proposed")
        if ins:
            props.append(f"{len(ins)} insight proposti in attesa del tuo giudizio "
                         "→ list_insights(), poi accept_insight/reject_insight")
    except Exception:  # noqa: BLE001
        pass
    try:
        from datetime import datetime, timezone
        from pathlib import Path as _Path
        cache_p = _Path(store.brain_dir) / "logs" / "sleep-cache.json"
        if cache_p.exists():
            c = json.loads(cache_p.read_text())
            age = (datetime.now(timezone.utc)
                   - datetime.fromisoformat(c["ts"])).days
            found = []
            if c.get("merge"):
                found.append(f"{c['merge']} gruppi di memorie ridondanti da fondere")
            if c.get("decay"):
                found.append(f"{c['decay']} memorie in decadimento da rivedere")
            if found and age <= 14:
                props.append(f"dal sonno di {age}g fa: " + " e ".join(found) +
                             " → sleep() per il dettaglio (read-only)")
            elif age > 7:
                props.append(f"il sonno non gira da {age} giorni → sleep() "
                             "o `wadachi sleep` (propone, non tocca nulla)")
        else:
            props.append("il sonno non è mai girato su questo brain → sleep() "
                         "(report read-only: propone consolidamenti, decidi tu)")
    except Exception:  # noqa: BLE001
        pass
    return props


def _clip(s: str | None, n: int = 80) -> str:
    """Accorcia una stringa a n caratteri, con ellissi se tagliata."""
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _desk_block(project: str | None, budget: int) -> str:
    """Il riassunto della scrivania, con un tetto proprio.

    Entra nel bilancio di `get_context` come prima voce ma limitato, così una
    scrivania lunga non svuota la lista delle memorie. Sotto il minimo si
    riduce a titolo e prossimo passo, che è quanto basta per riprendere — e
    ogni ramo, incluso quello con più scrivanie aperte, rispetta `budget`:
    titolo e prossimo passo sono accorciati, e in ultima istanza il blocco
    viene tagliato di netto piuttosto che sforare.
    """
    def cap(s: str) -> str:
        """Rete di sicurezza: se anche la forma degradata sfora, taglia netto.

        Un taglio cieco può cadere a metà di uno slug — ed è proprio lo slug
        che il lettore incolla in desk_read(slug): fallirebbe in silenzio
        ("scrivania non trovata") invece che in modo palese. Un'ellissi alla
        fine rende il taglio visibile: una stringa tagliata non si spaccia
        mai per una intera.
        """
        if _est_tokens(s) <= budget:
            return s
        return s[: max(budget * 4 - 1, 0)].rstrip() + "…"

    if not project:
        # Nessun progetto rilevato dalla cwd: `list_desks(None)` non filtra
        # nulla e mostrerebbe scrivanie di progetti altrui — il §3 della
        # spec è netto («nessuna → non dice niente»). Zero è la sola
        # risposta onesta quando non sappiamo di quale progetto si tratti.
        return ""

    open_ones = store.list_desks(project=project, status="open")
    if not open_ones:
        return ""

    if len(open_ones) > 1:
        names = " · ".join(f"`{d['slug']}` ({_clip(d['title'], 40)})" for d in open_ones)
        full = f"## 🖿 scrivanie aperte\n{names}\n→ desk_read(slug)\n\n"
        if _est_tokens(full) <= budget:
            return full
        # list_desks ordina già per updated_at DESC: la prima è la più recente
        latest = open_ones[0]["slug"]
        brief = (f"## 🖿 {len(open_ones)} scrivanie aperte, la più recente è "
                 f"`{latest}` — desk_read(slug)\n\n")
        if _est_tokens(brief) <= budget:
            return brief
        return cap(f"## 🖿 {len(open_ones)} scrivanie aperte\n\n")

    got = store.read_desk(open_ones[0]["slug"], project)
    if not got:
        return ""
    if got.get("missing_file"):
        # Il file dietro la riga indicizzata è sparito (cancellato a mano,
        # per esempio in Obsidian — il progetto lo invita esplicitamente).
        # read_desk ha già tolto la riga dall'indice: qui si dice la cosa
        # onesta invece di sollevare un KeyError su `got["title"]`, che è
        # esattamente il crash che bloccava get_context per l'intera sessione.
        return cap(f"## 🖿 scrivania `{got['slug']}` — il file non c'è più, "
                    f"rimossa dall'indice\n\n")
    title = _clip(got["title"], 80)
    next_step = _clip(got["next_step"] or "— piano finito, valuta di chiudere", 80)
    head = (f"## 🖿 scrivania aperta — `{got['slug']}`\n"
            f"**{title}**\n"
            f"Prossimo passo: **{next_step}**\n")
    if _est_tokens(head) > budget:
        fallback = (f"## 🖿 scrivania `{got['slug']}` — prossimo: "
                    f"{_clip(got['next_step'] or 'finito', 60)}\n\n")
        return cap(fallback)

    body = ""
    for label, marker in (("Obiettivo", D.OBJECTIVE), ("Registro", D.LOG)):
        chunk = D.section_text(got["text"], marker)
        first = _clip(next((l for l in chunk.split("\n") if l.strip()), ""), 80)
        if first and _est_tokens(head + body + first) <= budget:
            body += f"{label}: {first}\n"
    return cap(head + body + "→ desk_read() per il resto\n\n")


def _render_context_dense(context: dict, max_tokens: int, project: str | None = None) -> str:
    """Formato a livelli (Fase 4.12/4.14): righe compatte con puntatori #id.

    Se il budget non basta, si tronca PER RILEVANZA (le memorie sono già
    ordinate per score): prima si accorciano needs_review e decisioni,
    poi le memorie dalla coda. Header, stats e footer restano sempre.
    """
    proj = context["project"].get("name", "unknown")
    head = [f"# wadachi · project: {proj} · search: {context['search_mode'].split()[0]}"]
    if "note" in context["project"]:
        head.append(f"({context['project']['note']})")

    mem_lines = []
    for m in context.get("relevant_memories", []):
        mark = ""
        if m.get("belief"):
            mark = f" ⚠{m['belief']['status']}"
        score = f" ·{m['score']}·" if "score" in m else " ·"
        kind = "D" if m.get("type") == "decision" else "#"
        label = m.get("title") or m.get("decision", "")
        mem_lines.append(f"{kind}{m['id']} {m.get('category', 'decision')}{score} {label[:95]}{mark}")
    for m in context.get("recent_memories", []):
        mem_lines.append(f"#{m['id']} {m['category']} · {m['title'][:95]}")

    dec_lines = [f"D{d['id']} {d['created_at'][:10]} · {d['decision'][:100]}"
                 for d in context.get("recent_decisions", [])]
    rev_lines = [f"#{f['memory_id']} [{','.join(f.get('signals', []))}] {f.get('reason', '')[:75]}"
                 for f in context.get("needs_review", [])]

    prop_lines = [f"💡 {p}" for p in context.get("proposals", [])]

    s = context["stats"]
    footer = ((["## il brain propone"] + prop_lines) if prop_lines else []) + \
        [f"stats: {s['memories']} mem · {s['decisions']} dec · {s['projects']} prog",
         "→ contenuto completo: expand_memory(ids=[…])"]

    def assemble(n_mem, n_dec, n_rev):
        parts = list(head)
        if mem_lines[:n_mem]:
            parts += ["## memorie (rilevanza ↓)"] + mem_lines[:n_mem]
        if dec_lines[:n_dec]:
            parts += ["## decisioni recenti"] + dec_lines[:n_dec]
        if rev_lines[:n_rev]:
            parts += ["## da rivedere"] + rev_lines[:n_rev]
        return "\n".join(parts + footer)

    desk = _desk_block(project, max_tokens // 4)

    n_mem, n_dec, n_rev = len(mem_lines), len(dec_lines), len(rev_lines)
    out = desk + assemble(n_mem, n_dec, n_rev)
    while _est_tokens(out) > max_tokens:
        if n_rev > 1:
            n_rev -= 1
        elif n_dec > 2:
            n_dec -= 1
        elif n_mem > 1:
            n_mem -= 1
        else:
            break                      # sotto il minimo utile non si scende
        out = desk + assemble(n_mem, n_dec, n_rev)
    return out


@tool()
def get_context(
    cwd: str = "",
    task_description: str = "",
    limit: int = 8,
    max_tokens: int = 600,
    format: str = "dense",
) -> str:
    """Auto-inject relevant context at the start of a session. Call this FIRST.

    Detects the current project from cwd, then returns a COMPACT overview
    (~300-600 tokens): memory/decision pointers with ids, what needs review,
    stats. Drill into anything with expand_memory(ids=[...]).

    Args:
        cwd: Current working directory (for project auto-detection).
        task_description: Brief description of what you're about to do (improves relevance).
        limit: Max memories to include.
        max_tokens: Token budget for the dense format — truncated by relevance, not by age.
        format: "dense" (default, compact markdown) or "json" (full previews, verbose).
    """
    # Detect project
    project = None
    project_info = None
    if cwd:
        project = store.detect_project(cwd)
    if project:
        projects = store.list_projects()
        project_info = next((p for p in projects if p["name"] == project), None)

    context = {
        "project": project_info or {"name": project or "unknown", "note": "No project detected. Use register_project to set up project auto-detection."},
        "search_mode": "semantic" if search_engine.semantic_available else "keyword (install fastembed for semantic search)",
    }

    # Get relevant memories
    if task_description:
        search_results = search_engine.search(task_description, project=project, limit=limit)
        context["relevant_memories"] = _annotate_beliefs(search_results)
    else:
        # Just get recent memories for this project
        memories = store.list_memories(project=project)
        context["recent_memories"] = memories[:limit]

    # Get recent decisions
    decisions = store.list_decisions(project=project, limit=5)
    context["recent_decisions"] = decisions

    # Beliefs needing review (so a session opens knowing what's stale)
    try:
        context["needs_review"] = BeliefReviewer(store).scan(project=project, limit=5)
    except Exception:  # noqa: BLE001 — review is best-effort, never block context
        context["needs_review"] = []

    # Le proposte del brain: il software propone, l'umano decide
    context["proposals"] = _brain_proposals()

    # Stats
    context["stats"] = store.stats()

    if format == "json":
        return _dumps(context, indent=2)
    return _render_context_dense(context, max_tokens, project)


@tool()
def expand_memory(ids: list[int]) -> str:
    """Use this right after get_context, when a one-line pointer looks relevant and you want the whole memory.

    Args:
        ids: Gli id (max 10) presi dai puntatori #id di get_context/recall.
    """
    out = []
    for mid in ids[:10]:
        m = store.get_memory(mid)
        out.append(m if m else {"id": mid, "error": "not found"})
    return _dumps({"memories": out, "count": len(out)}, indent=2)


# ── Status Tool ───────────────────────────────────────────────


@tool()
def brain_status() -> str:
    """Use this when something looks wrong — nothing recalled, a project missing — to see what the brain actually holds."""
    stats = store.stats()
    payload = {
        "brain_dir": str(store.brain_dir),
        "search_mode": "semantic (fastembed)" if search_engine.semantic_available else "keyword (fastembed not installed)",
        "stats": stats,
        "projects": store.list_projects(),
    }
    if not search_engine.semantic_available and sys.version_info >= (3, 15):
        payload["search_note"] = (
            "Python 3.15: onnxruntime non pubblica ancora wheel cp315, quindi "
            "l'extra semantic degrada a keyword. Per la ricerca semantica: "
            "uv tool install --python 3.14 'wadachi[semantic]'."
        )
    return _dumps(payload, indent=2)


# ── Constellation: graph-aware recall (the differentiator) ───


def _assoc_graph(project: str | None) -> MemoryGraph:
    """Build the memory graph (citations + semantic kNN), enriched with the
    cached Graphify entity edges if an entity graph has been built."""
    g = MemoryGraph(store).build(project)
    eg = EntityGraph(store)
    if eg.graph_json.exists():
        try:
            g.load_entity_edges(str(eg.graph_json))
        except Exception:  # noqa: BLE001 — entity enrichment is best-effort
            pass
    return g


@tool()
def recall_associative(query: str, project: str | None = None, limit: int = 5) -> str:
    """Use this when recall comes back thin and you suspect there is a connected memory that simply does not share its words.

    Unlike `recall` (pure cosine top-k), this seeds the query's best matches and
    propagates activation along citation, semantic, and shared-entity edges, so
    strongly-connected memories surface even when not textually similar. Returns
    the associative ranking AND the plain-cosine baseline for comparison.

    Args:
        query: Natural language query.
        project: Scope to a project (None = whole brain).
        limit: Number of results.
    """
    g = _assoc_graph(project)
    try:
        return _dumps(g.associative_recall(query, limit=limit), indent=2)
    except RuntimeError as e:
        # senza fastembed il recall associativo non può embeddare la query:
        # niente crash MCP — errore chiaro + fallback keyword utilizzabile
        return _dumps({
            "error": str(e),
            "hint": "recall_associative richiede la ricerca semantica: pip install 'wadachi[semantic]'.",
            "keyword_fallback": json.loads(recall(query, project=project, limit=limit)),
        }, indent=2)


@tool()
def related_memories(memory_id: int, limit: int = 8) -> str:
    """Use this when one memory turned out to matter and you want the rest of its story.

    Args:
        memory_id: The memory to expand from.
        limit: Max neighbours to return.
    """
    g = _assoc_graph(None)
    return _dumps({"id": memory_id, "related": g.related(memory_id, limit)}, indent=2)


@tool()
def memory_graph(project: str | None = None, focus_id: int | None = None,
                 include_entities: bool = True) -> str:
    """Use this when you want to see the shape of what the brain holds — what is central, what is isolated — rather than search it. Hubs, orphans, components, a Mermaid
    diagram of the citation backbone, and (if built) the Graphify entity graph
    with communities, god-nodes and surprising connections.

    Args:
        project: Scope to a project (None = whole brain).
        focus_id: If set, the Mermaid diagram is centred on this memory.
        include_entities: Include the Graphify entity-graph summary.
    """
    g = _assoc_graph(project)
    out = g.stats()
    out["mermaid"] = g.to_mermaid(focus=focus_id)
    if include_entities:
        out["entity_graph"] = EntityGraph(store).summary()
    return _dumps(out, indent=2)


@tool(toolset=MAINTENANCE)
def rebuild_entity_graph(project: str | None = None) -> str:
    """(Re)build the Graphify entity knowledge graph over the brain.

    Runs extraction via the local `claude` CLI (free; uses your Claude plan).
    Requires `graphifyy` installed (pip install graphifyy). Cached under
    BRAIN_DIR/.constellation so other tools read it instantly.
    """
    return _dumps(EntityGraph(store).rebuild(), indent=2)


@tool()
def memory_history(memory_id: int) -> str:
    """Use this when a memory says something different from what you remember, to see what it used to say and when it changed.

    Args:
        memory_id: The memory whose edit history to retrieve.
    """
    return _dumps({"id": memory_id, "history": store.get_memory_history(memory_id)}, indent=2)


# ── Belief revision (Phase 2) ────────────────────────────────


def _annotate_beliefs(results: list[dict]) -> list[dict]:
    """Attach belief status to memory results and hide retired ones. Additive."""
    out = []
    for r in results:
        if r.get("type") == "memory":
            b = store.get_belief(r["id"])
            if b["status"] == "retired":
                continue
            if b["status"] != "active" or b["superseded_by"] or b["confidence"] < 0.7:
                note = {"status": b["status"], "confidence": b["confidence"]}
                if b["superseded_by"]:
                    note["superseded_by"] = b["superseded_by"]
                if b["review_reason"]:
                    note["reason"] = b["review_reason"]
                r["belief"] = note
        out.append(r)
    return out


@tool(toolset=MAINTENANCE)
def review_beliefs(project: str | None = None) -> str:
    """Scan the brain for memories that have likely gone stale and need review:
    superseded by a newer memory, past a temporal deadline, conditional/provisional,
    or already flagged. Read-only — it suggests, never deletes. Confirm with flag_stale.

    Args:
        project: Scope to a project (None = whole brain).
    """
    flagged = BeliefReviewer(store).scan(project=project)
    return _dumps({"flagged": flagged, "count": len(flagged)}, indent=2)


@tool(toolset=MAINTENANCE)
def set_belief(memory_id: int, confidence: float | None = None, status: str | None = None,
               valid_until: str | None = None, review_reason: str | None = None,
               superseded_by: int | None = None) -> str:
    """Update a memory's belief envelope. None args keep the current value.

    Args:
        memory_id: The memory.
        confidence: 0..1 how sure we are.
        status: active | stale | retired.
        valid_until: ISO date after which the claim expires.
        review_reason: why the status/confidence changed.
        superseded_by: id of the memory that replaced this one.
    """
    return _dumps(store.set_belief(memory_id, confidence=confidence, status=status,
                                       valid_until=valid_until, review_reason=review_reason,
                                       superseded_by=superseded_by), indent=2)


@tool()
def flag_stale(memory_id: int, reason: str, superseded_by: int | None = None) -> str:
    """Use this when a memory is no longer true but was not a mistake — it stays readable and starts warning whoever recalls it.

    Args:
        memory_id: The memory to flag.
        reason: Why it's stale.
        superseded_by: id of the memory that replaced it, if any.
    """
    return _dumps(store.set_belief(memory_id, status="stale", review_reason=reason,
                                       superseded_by=superseded_by), indent=2)


# ── Reflection & procedural (Phase 3) ────────────────────────


@tool(toolset=MAINTENANCE)
def reflect(project: str | None = None, limit: int = 15, store_them: bool = True) -> str:
    """Think across memories: surface cross-project analogies and non-obvious
    connections that recall cannot reach (reuses the Graphify graph — no extra LLM
    cost). Candidates are saved as `proposed` insights (unless store_them=False)
    for you to accept_insight / reject_insight.

    Args:
        project: Scope to a project (None = whole brain).
        limit: Max candidates.
        store_them: Persist candidates as proposed insights.
    """
    cands = Reflector(store).candidates(project=project, limit=limit)
    saved = [store.store_insight(c["claim"], c["itype"], c["evidence_ids"]) for c in cands] if store_them else []
    return _dumps({"candidates": cands, "stored": len(saved), "count": len(cands)}, indent=2)


@tool(toolset=MAINTENANCE)
def list_insights(status: str | None = "proposed") -> str:
    """List reflection insights, optionally by status (proposed | accepted | rejected)."""
    items = store.list_insights(status=status)
    return _dumps({"insights": items, "count": len(items)}, indent=2)


@tool(toolset=MAINTENANCE)
def accept_insight(insight_id: int, project: str = "global") -> str:
    """Accept an insight: mark it accepted and promote it to a real memory linked
    to its source memories.

    Args:
        insight_id: The insight to accept.
        project: Project for the promoted memory.
    """
    ins = store.get_insight(insight_id)
    if not ins:
        return _dumps({"error": f"Insight #{insight_id} not found."})
    store.set_insight_status(insight_id, "accepted")
    refs = " ".join(f"[[#{m}]]" for m in ins["evidence_ids"])
    mem = store.store_memory(
        content=f"{ins['claim']}\n\nDeriva da: {refs}",
        title=f"Insight: {ins['claim'][:60]}",
        project=project, tags=["insight", ins["itype"]], category="context")
    return _dumps({"status": "accepted", "insight_id": insight_id, "memory": mem}, indent=2)


@tool(toolset=MAINTENANCE)
def reject_insight(insight_id: int) -> str:
    """Reject an insight (kept on record, marked rejected).

    Args:
        insight_id: The insight to reject.
    """
    ok = store.set_insight_status(insight_id, "rejected")
    return _dumps({"status": "rejected" if ok else "not_found", "insight_id": insight_id})


# ── Provenienza e tempo (Fase 7.B) ───────────────────────────


@tool()
def why(question: str, project: str | None = None, limit: int = 2) -> str:
    """Use this when you are about to change something and want to know why it is the way it is before touching it.

    Ask "why do we use X and not Y?" — returns the matching decision(s) with
    rationale, the rejected alternatives, the context, plus the memories that
    cite each decision (its evidence in the graph) and what supersedes what.

    Args:
        question: The "why" question, natural language.
        project: Scope to a project (None = whole brain).
        limit: Max decisions to explain.
    """
    hits = [r for r in search_engine.search(question, project=project,
                                            limit=limit * 4, include_decisions=True)
            if r.get("type") == "decision"][:limit]
    if not hits:
        return _dumps({"answers": [], "message":
                           "Nessuna decisione registrata corrisponde. Prova recall(), "
                           "o registra la scelta con store_decision la prossima volta."})

    g = _assoc_graph(project)
    answers = []
    for h in hits:
        d = store.get_decision(h["id"])
        nid = -h["id"]
        evidence = [{"label": g.nodes[e.src].label, "rel": e.rel,
                     "title": g.nodes[e.src].title[:80]}
                    for e in g.edges
                    if e.dst == nid and e.kind == "citation" and e.src in g.nodes]
        answers.append({
            "decision_id": d["id"],
            "decided": d["decision"],
            "why": d["rationale"],
            "rejected_alternatives": d["alternatives"],
            "context": d["context"],
            "when": d["created_at"],
            "project": d["project"],
            "cited_by": evidence,
            "score": h["score"],
        })
    return _dumps({"question": question, "answers": answers}, indent=2)


@tool()
def as_of(date: str, query: str | None = None, project: str | None = None,
          limit: int = 15) -> str:
    """Use this when reconstructing a past decision: what the brain knew on that date, without today's hindsight mixed in.

    Memories that existed then, with their content AS IT WAS (reconstructed from
    the non-destructive version history), and which of them were already
    superseded or expired at that date.

    Args:
        date: ISO date ("2026-03-01") — the point in time to reconstruct.
        query: Optional filter — only memories relevant to this (searched today,
            content returned as of the date).
        project: Scope to a project.
        limit: Max memories.
    """
    if len(date) == 10:
        date = date + "T23:59:59+00:00"        # fine giornata, comodo per date pure

    candidates = store.list_memories(project=project)
    existed = [m for m in candidates if m["created_at"] <= date]

    if query:
        found = search_engine.search(query, project=project, limit=limit * 3)
        keep = {r["id"] for r in found if r.get("type") == "memory"}
        existed = [m for m in existed if m["id"] in keep]

    supers = dict(store.list_supersessions())   # old_id -> new_id
    created = {m["id"]: m["created_at"] for m in candidates}

    out = []
    for m in existed[:limit]:
        b = store.get_belief(m["id"])
        status = "active"
        new_id = supers.get(m["id"])
        if new_id and created.get(new_id, "9999") <= date:
            status = f"already superseded by #{new_id}"
        elif b["valid_until"] and b["valid_until"] < date:
            status = "expired"
        entry = {"id": m["id"], "title": m["title"], "created_at": m["created_at"],
                 "status_at_date": status}
        if query:                               # col filtro: anche il contenuto d'epoca
            content = store.get_content_as_of(m["id"], date)
            if content:
                entry["content_as_of"] = content[:1500]
        out.append(entry)

    return _dumps({"as_of": date, "memories": out, "count": len(out)}, indent=2)


@tool(toolset=MAINTENANCE)
def sleep(project: str | None = None, min_similarity: float = 0.78) -> str:
    """The brain's "sleep": walk the graph and PROPOSE housekeeping (read-only).

    Like consolidation during sleep: finds dense communities whose memories are
    near-duplicates (→ merge candidates), leaves never recalled and fading
    (→ decay candidates for flag_stale), and disconnected orphans. Nothing is
    changed — you (or your agent) act with merge_memories / flag_stale.

    Args:
        project: Scope to a project (None = whole brain).
        min_similarity: Cosine threshold for merge candidates inside a community.
    """
    import numpy as np
    from wadachi.search import decay_penalty

    g = _assoc_graph(project)
    meta = {m["id"]: m for m in store.get_memories_for_embedding(project)}

    # 1 · community → candidati alla fusione (solo memorie attive, simili davvero)
    merge_candidates = []
    for comm in g.communities():
        mems = [n for n in comm if n > 0 and g.nodes[n].emb is not None
                and store.get_belief(n)["status"] == "active"]
        if len(mems) < 2:
            continue
        vecs = np.vstack([g.nodes[n].emb for n in mems])
        vecs = vecs / (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9)
        sims = vecs @ vecs.T
        group = set()
        for i in range(len(mems)):
            for k in range(i + 1, len(mems)):
                if sims[i, k] >= min_similarity:
                    group.update((mems[i], mems[k]))
        if len(group) >= 2:
            merge_candidates.append({
                "ids": sorted(group),
                "titles": [g.nodes[n].title[:70] for n in sorted(group)],
                "community_size": len(comm),
            })

    # 2 · foglie in decadimento: mai richiamate, vecchie, senza link ESPLICITI
    # (il grado conta citation/entity: i kNN semantici sono automatici e
    #  darebbero grado a tutto, nascondendo le foglie vere)
    deg: dict[int, int] = {}
    for e in g.edges:
        if e.kind == "semantic":
            continue
        deg[e.src] = deg.get(e.src, 0) + 1
        deg[e.dst] = deg.get(e.dst, 0) + 1
    decay_candidates = []
    for mid, m in meta.items():
        if store.get_belief(mid)["status"] != "active":
            continue
        pen = decay_penalty(m)
        if pen >= 0.08 and deg.get(mid, 0) <= 1 and (m.get("access_count") or 0) == 0:
            decay_candidates.append({"id": mid, "title": m["title"][:70],
                                     "decay": round(pen, 3), "degree": deg.get(mid, 0)})
    decay_candidates.sort(key=lambda x: -x["decay"])

    st = g.stats()

    # cache del report: get_context la usa per PROPORRE all'utente a inizio
    # sessione ("il brain propone: …") senza ricostruire il grafo ogni volta
    try:
        from datetime import datetime, timezone
        from pathlib import Path as _Path
        cache_dir = _Path(store.brain_dir) / "logs"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "sleep-cache.json").write_text(_dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "merge": len(merge_candidates), "decay": len(decay_candidates),
            "orphans": len(st["orphans"]),
        }))
    except OSError:
        pass

    return _dumps({
        "merge_candidates": merge_candidates[:8],
        "decay_candidates": decay_candidates[:12],
        "orphans": st["orphans"][:12],
        "communities": len(g.communities()),
        "actions": {
            "merge": "scrivi la sintesi e chiama merge_memories(source_ids, title, content)",
            "decay": "se davvero superate: flag_stale(id, reason) — restano recuperabili",
            "orphans": "collegale: aggiungi [[wikilink]] nel contenuto o update_memory",
        },
    }, indent=2)


# ── Consolidamento (Fase 4.15) ───────────────────────────────


@tool(toolset=MAINTENANCE)
def consolidate(project: str | None = None, threshold: float = 0.86, max_groups: int = 8) -> str:
    """Propose groups of redundant/overlapping memories to merge (READ-ONLY).

    Finds clusters of highly-similar memories. Nothing is modified: review the
    groups, write a synthesis yourself, then call merge_memories(...) — the
    sources get marked superseded (never deleted, always recoverable).

    Args:
        project: Scope to a project (None = whole brain).
        threshold: Cosine similarity above which two memories are considered redundant.
        max_groups: Max candidate groups to return.
    """
    if not search_engine.semantic_available:
        return _dumps({"error": "consolidate richiede la ricerca semantica",
                           "hint": "pip install 'wadachi[semantic]'"})
    import numpy as np
    mems = [m for m in store.get_memories_for_embedding(project)
            if store.get_belief(m["id"])["status"] == "active"]
    if len(mems) < 2:
        return _dumps({"groups": [], "count": 0})
    search_engine._ensure_memory_embeddings(mems)
    mems = [m for m in mems if m.get("embedding") is not None]

    vecs = np.vstack([np.frombuffer(m["embedding"], dtype=np.float32)
                      if isinstance(m["embedding"], bytes) else m["embedding"] for m in mems])
    vecs = vecs / (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9)
    sims = vecs @ vecs.T

    # union-find sulle coppie sopra soglia
    parent = list(range(len(mems)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pair_sims = {}
    for i in range(len(mems)):
        for k in range(i + 1, len(mems)):
            if sims[i, k] >= threshold:
                parent[find(i)] = find(k)
                pair_sims.setdefault(frozenset((i, k)), float(sims[i, k]))

    clusters: dict[int, list[int]] = {}
    for i in range(len(mems)):
        clusters.setdefault(find(i), []).append(i)

    groups = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        pair_vals = [v for key, v in pair_sims.items() if key <= set(members)]
        groups.append({
            "ids": [mems[i]["id"] for i in members],
            "similarity": round(max(pair_vals), 3) if pair_vals else threshold,
            "memories": [{"id": mems[i]["id"], "title": mems[i]["title"],
                          "preview": mems[i]["content"][:140]} for i in members],
        })
    groups.sort(key=lambda g: -g["similarity"])
    return _dumps({
        "groups": groups[:max_groups],
        "count": len(groups[:max_groups]),
        "how_to_merge": "scrivi tu la sintesi, poi: merge_memories(source_ids=[...], title=..., content=...)",
    }, indent=2)


@tool(toolset=MAINTENANCE)
def merge_memories(source_ids: list[int], title: str, content: str,
                   project: str = "global", tags: list[str] | None = None) -> str:
    """Merge redundant memories: store the synthesis as a NEW memory and mark
    the sources superseded (kept and recoverable — never deleted).

    Args:
        source_ids: The memories being consolidated (≥2).
        title: Title of the merged memory.
        content: The synthesis you wrote (the sources' provenance is appended automatically).
        project: Project for the merged memory.
        tags: Tags for the merged memory.
    """
    if len(source_ids) < 2:
        return _dumps({"error": "servono almeno 2 memorie da fondere"})
    missing = [i for i in source_ids if store.get_memory(i) is None]
    if missing:
        return _dumps({"error": f"memorie inesistenti: {missing}"})

    refs = " ".join(f"[[#{i}]]" for i in source_ids)
    mem = store.store_memory(
        content=f"{content}\n\nConsolida: {refs}",
        title=title, project=project,
        tags=(tags or []) + ["consolidata"], category="context",
    )
    for sid in source_ids:
        store.set_belief(sid, status="stale", superseded_by=mem["id"],
                         review_reason=f"consolidata in #{mem['id']}")
    return _dumps({"status": "merged", "memory": mem,
                       "superseded": source_ids}, indent=2)


@tool(toolset=MAINTENANCE)
def review_procedures(project: str | None = None) -> str:
    """Find recurring-incident clusters and propose always-on rules for review.
    Read-only — never edits your operating instructions.

    Args:
        project: Scope to a project (None = whole brain).
    """
    rules = ProceduralReviewer(store).review(project=project)
    return _dumps({"candidate_rules": rules, "count": len(rules)}, indent=2)


# ── La scrivania: lo stato del lavoro in corso ────────────────


@tool()
def desk(action: str, title: str = "", objective: str = "", done_when: str = "",
         plan: list[str] | None = None, slug: str = "", outcome: str = "done",
         distil: str = "", cwd: str = "", project: str | None = None) -> str:
    """Use this when a piece of work will outlive this conversation: open a desk
    at the start, close it when it lands.

    A desk is the working state a session cannot carry — the plan, what has been
    tried and failed, where the thread was dropped. Memories hold what you
    learned; a desk holds what you are doing.

    Args:
        action: "open", "close" or "list" (open desks only — closed ones are
            reachable by slug through desk_read once you have it).
        title: open — a short name for the thread of work.
        objective: open — what this work is for.
        done_when: open — how a machine (or you) can tell it is finished.
            Required: without it a desk is a diary, not a desk.
        plan: open — the steps, as a list. Thinking them through now is half the value.
        slug: close — which desk (the id `open` returned).
        outcome: close — "done" or "abandoned". An abandoned desk is often worth
            more than a clean one: it says what does not work.
        distil: close — the lesson worth keeping. Given, it becomes a real
            memory linked to the archived desk; omitted, nothing is stored, and
            that is a fine answer for work that taught nothing.
        cwd: the caller's working directory, used to detect which project this
            desk belongs to (the server cannot see where you are — it may have
            been started from anywhere).
        project: overrides detection — defaults to the project detected from cwd.
    """
    project = project or (store.detect_project(cwd) if cwd else None) or "global"
    try:
        if action == "open":
            return _dumps(store.open_desk(title, objective, done_when,
                                              plan or [], project), indent=2)
        if action == "close":
            return _dumps(store.close_desk(slug, outcome, project,
                                               distil or None), indent=2)
        if action == "list":
            return _dumps(store.list_desks(project, status="open"), indent=2)
        return _dumps({"error": f"action sconosciuta: {action}"}, indent=2)
    except ValueError as e:
        return _dumps({"error": str(e)}, indent=2)


@tool()
def desk_read(slug: str = "", full: bool = False, cwd: str = "",
              project: str | None = None) -> str:
    """Use this when you are picking work back up and need to know where it
    stopped — the plan, the next step, and what was already tried and failed.

    Without a slug it opens the one desk left open in this project; if several
    are open it lists them rather than guessing. By default the log is trimmed
    to the 3 most recent entries (the file on disk is untouched); pass
    `full=True` to read the entire history.

    Args:
        slug: which desk (omit to resolve the one open desk in this project).
        full: return the full log instead of the 3 most recent entries.
        cwd: the caller's working directory, used to detect which project this
            desk belongs to (the server cannot see where you are — it may have
            been started from anywhere).
        project: overrides detection — defaults to the project detected from cwd.
    """
    project = project or (store.detect_project(cwd) if cwd else None) or "global"
    got = store.read_desk(slug or None, project, full=full)
    if got is None:
        return _dumps({"desks": store.list_desks(project),
                       "note": "nessuna scrivania aperta qui"}, indent=2)
    return _dumps(got, indent=2)


@tool()
def desk_log(slug: str = "", done: str = "", note: str = "",
             open_question: str = "", add: list[str] | None = None,
             before: str = "", at_end: bool = False,
             cwd: str = "", project: str | None = None) -> str:
    """Use this after every attempt on a desk: tick the step that landed, and
    write down what failed and why.

    The failures are the point — they are what stops the next attempt from
    repeating this one. Returns the next unfinished step, so this is also how
    you ask "what now?".

    Args:
        done: the exact label of the step that is finished.
        note: what happened, especially when it did not work.
        open_question: something unresolved that is not a step.
        add: steps discovered along the way. While the plan has open steps,
            say where they go — `before` or `at_end` — or the call is refused
            and nothing is written; the reply lists the open steps in order.
        before: the open step the new ones go in front of: its label, or a
            prefix that matches only that step (e.g. "F6").
        at_end: append the new steps after every open step, on purpose.
        cwd: the caller's working directory, used to detect which project this
            desk belongs to (the server cannot see where you are — it may have
            been started from anywhere).
        project: overrides detection — defaults to the project detected from cwd.
    """
    project = project or (store.detect_project(cwd) if cwd else None) or "global"
    return _dumps(store.log_desk(slug or None, project, done or None,
                                     note or None, open_question or None,
                                     add or None, before or None, at_end),
                      indent=2)


# ── Il manuale: «tipo man», su richiesta e non in ogni sessione ──
#
# Progressive disclosure (guida MCP client best practices): la descrizione
# corta dice cosa fa e quando, sempre in contesto; il resto vive qui e si legge
# solo quando serve. Generato dal codice, così non può andare fuori sincrono
# con gli strumenti che descrive.


def _manual_text() -> str:
    lines = [
        "# wadachi — manuale degli strumenti",
        "",
        "Le descrizioni brevi degli strumenti dicono *quando* usarli. Questo è il",
        "resto: cosa fa ciascuno per intero, e cosa esiste fuori dal menù.",
        "",
        "## Regole della scrivania",
        "",
        "- **Niente passo-ombrello** sopra i sotto-passi: `desk_log` restituisce",
        "  sempre il primo passo non spuntato; un passo contenitore lasciato aperto",
        "  blocca il cursore.",
        "- **Posizione dei passi nuovi:** quando aggiungi passi con `add=[…]` su un",
        "  piano con passi aperti, indica sempre dove vanno (`before=\"etichetta o",
        "  prefisso\"` oppure `at_end=True`); il server non accoda più in silenzio.",
        "- **Ciò che non è un passo va in `open_question`:** debiti tecnici, piani",
        "  futuri o promemoria ricorrenti («dopo ogni merge…») non vanno in `## Piano`.",
        "",
        f"## In menù ({len(_EXPOSED)} strumenti — mentre si lavora)",
        "",
    ]
    for name in _EXPOSED:
        fn = globals().get(name)
        doc = (fn.__doc__ or "").strip() if fn else ""
        lines.append(f"### `{name}`")
        lines.append(doc or "_(nessuna descrizione)_")
        lines.append("")

    hidden = tools_in(MAINTENANCE)
    lines += [
        f"## Fuori menù ({len(hidden)} strumenti — la cura del brain)",
        "",
        "Questi non sono in menù per scelta: chiedono il momento in cui ci si siede",
        "a curare il brain, non quello in cui si lavora. Misurato su 741 sessioni,",
        "venivano scelti una volta in tutto — e costavano contesto in ognuna.",
        "",
        "Restano raggiungibili in due modi:",
        "",
        "- dal **CLI**: `wadachi sleep`, `wadachi doctor`, `wadachi obsidian`;",
        "- riattivandoli per una sessione con `WADACHI_TOOLSETS=work,maintenance`.",
        "",
    ]
    for name in hidden:
        fn = globals().get(name)
        doc = (fn.__doc__ or "").strip() if fn else ""
        first = doc.split("\n")[0] if doc else "_(nessuna descrizione)_"
        lines.append(f"- **`{name}`** — {first}")
    lines.append("")
    return "\n".join(lines)


@tool()
def manual() -> str:
    """Use this when you want the full description of a tool, or to find out what
    exists beyond the tools listed here — the brain-maintenance ones live outside
    the menu on purpose, and this is where they are documented."""
    return _manual_text()


# ── Entry point ───────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
