"""
Migrazione v5 — durabilità Server Mode (correzioni W-P1.1, additiva).

  - `write_journal`: percorsi **relativi** al brain (`target_rel`), nome del
    temporaneo nello staging privato (`temp_name`), `uid` dell'oggetto e
    `file_hash` (SHA-256 dei byte attesi della proiezione) per verificare
    roll-forward e recovery dopo restore in un'altra directory (W11-04).
  - `tombstones.event_id`: identità stabile dell'evento nel registro esterno (W11-01).
  - `memories.disputes_uid`: la relazione `disputes` vive nel DB canonico, così la
    proiezione Markdown è rigenerabile da SQLite.
  - `emergency_stops`: STOP idempotente anche dopo un riavvio (W11-07).
  - `audit_events.hash_format`: 1 = formato v1 (seq fuori dall'hash), 2 = `seq`
    e `hash_format` dentro il payload canonico (W11-12). Le righe esistenti
    restano 1 e si verificano come tali; dopo la prima riga 2 non si torna a 1.
  - `memory_versions.sensitivity`: etichetta della versione al momento in cui è
    stata sostituita (W11-13, `memory_history`/`as_of`). NULL = non dimostrata,
    trattata come `excluded` dal piano operativo (R2-01).

REGOLA FERREA (`migrations/__init__.py`): una `conn.execute()` per statement.
"""

VERSION = 5
DESCRIPTION = "server_mode_durability: journal relativo + file_hash, event_id tombstone, emergency_stops, audit hash_format, etichetta versioni"


def _has_column(conn, table: str, col: str) -> bool:
    return col in {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def up(conn):
    for col, spec in (
        ("target_rel", "TEXT NOT NULL DEFAULT ''"),
        ("temp_name", "TEXT NOT NULL DEFAULT ''"),
        ("uid", "TEXT NOT NULL DEFAULT ''"),
        ("file_hash", "TEXT NOT NULL DEFAULT ''"),
    ):
        if not _has_column(conn, "write_journal", col):
            conn.execute(f"ALTER TABLE write_journal ADD COLUMN {col} {spec}")
    if not _has_column(conn, "tombstones", "event_id"):
        conn.execute("ALTER TABLE tombstones ADD COLUMN event_id TEXT NOT NULL DEFAULT ''")
    if not _has_column(conn, "memory_versions", "sensitivity"):
        conn.execute("ALTER TABLE memory_versions ADD COLUMN sensitivity TEXT")
    if not _has_column(conn, "audit_events", "hash_format"):
        conn.execute("ALTER TABLE audit_events ADD COLUMN hash_format INTEGER NOT NULL DEFAULT 1")
    if not _has_column(conn, "memories", "disputes_uid"):
        conn.execute("ALTER TABLE memories ADD COLUMN disputes_uid TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS emergency_stops (
            stop_id         TEXT PRIMARY KEY,
            min_valid_epoch INTEGER NOT NULL,
            created_at      TEXT NOT NULL,
            resumed_at      TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_filepath ON memories(filepath)")
