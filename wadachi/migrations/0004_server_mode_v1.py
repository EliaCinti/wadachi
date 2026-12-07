"""
Migrazione v4 — Server Mode v1.0-frozen (additiva e 100% retrocompatibile con Standalone).

Aggiunge:
  - Colonne `MemoryRecord` su `memories` (`uid` UUIDv7, `namespace`, `kind`,
    `origin`, `source_trust`, `source_ref`, `source_hash`, `sensitivity`,
    `status`, `revision`, `quarantine`, `valid_from`, `valid_to`,
    `retention_until`, `owner`, `embedding_model`, `content_hash`) + backfill
    deterministico per i record preesistenti.
  - Colonne handoff v1 su `desks` (`uid`, `namespace`, `revision`, `task_id`,
    `from_runtime`, `recipient`, `state`, `artifact_refs`, `limits`).
  - Tabelle di controllo/sicurezza Server Mode: `system_state`,
    `revoked_leases`, `used_nonces`, `idempotency_records`, `tombstones`,
    `audit_events`, `feedback`, `write_journal`.
  - Indice lessicale FTS5 `memories_fts` per ricerca ibrida FTS5 + semantica.

REGOLA FERREA (`migrations/__init__.py`): una `conn.execute()` per statement,
mai `executescript()`, per preservare il rollback transazionale.
"""

from wadachi.uid import uuid7

VERSION = 4
DESCRIPTION = (
    "server_mode_v1: uid/namespace/ACL/revision su memories & desks, "
    "system_state, revocations, nonces, idempotency, tombstones, audit hash-chain, FTS5"
)


def _has_column(conn, table: str, col: str) -> bool:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return col in cols


def _default_namespace(project: str | None) -> str:
    p = (project or "global").strip().lower()
    if not p or p == "global":
        return "shared/global"
    # Sanitizza eventuali caratteri non ammessi in slug legacy
    slug = "".join(ch if (ch.isalnum() or ch == "-") else "-" for ch in p).strip("-")
    slug = slug[:63] or "legacy"
    return f"project/{slug}"


def up(conn):
    mem_cols = [
        ("uid", "TEXT"),
        ("namespace", "TEXT NOT NULL DEFAULT 'shared/global'"),
        ("kind", "TEXT NOT NULL DEFAULT 'semantic'"),
        ("origin", "TEXT NOT NULL DEFAULT 'declared'"),
        ("source_trust", "TEXT NOT NULL DEFAULT 'owner'"),
        ("source_ref", "TEXT NOT NULL DEFAULT ''"),
        ("source_hash", "TEXT NOT NULL DEFAULT ''"),
        ("sensitivity", "TEXT NOT NULL DEFAULT 'internal'"),
        ("status", "TEXT NOT NULL DEFAULT 'verified'"),
        ("revision", "INTEGER NOT NULL DEFAULT 1"),
        ("quarantine", "INTEGER NOT NULL DEFAULT 0"),
        ("valid_from", "TEXT"),
        ("valid_to", "TEXT"),
        ("retention_until", "TEXT"),
        ("owner", "TEXT NOT NULL DEFAULT 'owner'"),
        ("embedding_model", "TEXT"),
        ("content_hash", "TEXT NOT NULL DEFAULT ''"),
    ]
    for col, spec in mem_cols:
        if not _has_column(conn, "memories", col):
            conn.execute(f"ALTER TABLE memories ADD COLUMN {col} {spec}")

    # Backfill deterministico uid + namespace sulle memorie preesistenti
    for row in conn.execute("SELECT id, project, uid FROM memories").fetchall():
        mid, project, existing_uid = row[0], row[1], row[2]
        uid = existing_uid or uuid7()
        ns = _default_namespace(project)
        conn.execute(
            "UPDATE memories SET uid = ?, namespace = ? WHERE id = ?",
            (uid, ns, mid),
        )

    # Tabella estesa 1-a-1 per Desk/Handoff Server Mode (preserva lo schema
    # esatto di `desks` v3 per retrocompatibilità Standalone W24).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS desk_meta (
            project       TEXT NOT NULL,
            slug          TEXT NOT NULL,
            uid           TEXT NOT NULL UNIQUE,
            namespace     TEXT NOT NULL DEFAULT 'shared/global',
            revision      INTEGER NOT NULL DEFAULT 1,
            task_id       TEXT NOT NULL DEFAULT '',
            from_runtime  TEXT NOT NULL DEFAULT '',
            recipient     TEXT NOT NULL DEFAULT '',
            state         TEXT NOT NULL DEFAULT 'open',
            artifact_refs TEXT NOT NULL DEFAULT '[]',
            limits        TEXT NOT NULL DEFAULT '[]',
            sensitivity   TEXT NOT NULL DEFAULT 'internal',
            PRIMARY KEY (project, slug)
        )
        """
    )

    for row in conn.execute("SELECT project, slug, status FROM desks").fetchall():
        project, slug, status = row[0], row[1], row[2]
        ns = _default_namespace(project)
        conn.execute(
            """INSERT OR IGNORE INTO desk_meta
               (project, slug, uid, namespace, revision, state)
               VALUES (?, ?, ?, ?, 1, ?)""",
            (project, slug, uuid7(), ns, status or "open"),
        )

    ddl_statements = [
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_uid ON memories(uid)",
        "CREATE INDEX IF NOT EXISTS idx_memories_ns_sens ON memories(namespace, sensitivity, status)",
        "CREATE INDEX IF NOT EXISTS idx_desk_meta_ns ON desk_meta(namespace, state)",
        """
        CREATE TABLE IF NOT EXISTS system_state (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS revoked_leases (
            kind       TEXT NOT NULL,
            target     TEXT NOT NULL,
            revoked_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            reason     TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (kind, target)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS used_nonces (
            scope      TEXT NOT NULL,
            nonce      TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            PRIMARY KEY (scope, nonce)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS idempotency_records (
            effective_key TEXT PRIMARY KEY,
            body_digest   TEXT NOT NULL,
            status_code   INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            namespace     TEXT NOT NULL DEFAULT '',
            sensitivity   TEXT NOT NULL DEFAULT 'internal',
            object_uid    TEXT NOT NULL DEFAULT '',
            expires_at    INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tombstones (
            uid        TEXT PRIMARY KEY,
            namespace  TEXT NOT NULL,
            deleted_at TEXT NOT NULL,
            reason_code TEXT NOT NULL DEFAULT 'owner_delete',
            actor_role TEXT NOT NULL DEFAULT 'agent'
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            seq            INTEGER PRIMARY KEY AUTOINCREMENT,
            id             TEXT NOT NULL UNIQUE,
            timestamp      TEXT NOT NULL,
            actor          TEXT NOT NULL,
            peer_uid_role  TEXT NOT NULL,
            lease_id       TEXT NOT NULL DEFAULT '',
            operation      TEXT NOT NULL,
            object_uid     TEXT NOT NULL DEFAULT '',
            namespaces     TEXT NOT NULL DEFAULT '[]',
            policy_version TEXT NOT NULL DEFAULT '',
            result         TEXT NOT NULL,
            status_code    INTEGER NOT NULL,
            correlation_id TEXT NOT NULL DEFAULT '',
            request_id     TEXT NOT NULL DEFAULT '',
            prev_hash      TEXT NOT NULL,
            hash           TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS feedback (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            uid         TEXT NOT NULL UNIQUE,
            memory_uid  TEXT NOT NULL,
            namespace   TEXT NOT NULL,
            actor       TEXT NOT NULL,
            rating      TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS write_journal (
            tx_id       TEXT PRIMARY KEY,
            op          TEXT NOT NULL,
            target_path TEXT NOT NULL,
            temp_path   TEXT NOT NULL DEFAULT '',
            backup_path TEXT NOT NULL DEFAULT '',
            state       TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )
        """,
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
            uid UNINDEXED,
            title,
            content,
            tags
        )
        """,
    ]
    for stmt in ddl_statements:
        conn.execute(stmt)
