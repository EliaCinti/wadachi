"""R3-01: durabilità del writer su record legacy migrati e recupero journal `committed` (D1, W22).

Copre:
1. Promozione admin (`POST /v1/admin/promote`) e `PATCH` su brain legacy v4 migrato a v5:
   contenuto preservato, `content_hash` valorizzato, journal `done`, proiezione Markdown
   aggiornata, gate aperto subito e dopo riapertura di `ServerStore`.
2. Recupero deterministico di un DB già rimasto con riga `write_journal.state = 'committed'`
   e `memories.content_hash = ''` (esito lasciato dal bug `9adce2f`): alla riapertura
   `_recover_journal()` verifica `file_hash` contro il rendering da `memories_fts`,
   completa la proiezione, valorizza `content_hash`, marca `done` e apre il gate.
3. Assenza di fonte canonica verificabile (nessuna riga `memories_fts` né file su disco):
   né `admin_promote`, né `patch_memory` (senza `content`), né `_recover_journal()`
   inventano contenuto vuoto; fallimento fail-closed prima del commit o gate chiuso.
4. Proiezione non finalizzabile a runtime dopo COMMIT SQLite (`OSError`):
   `_finalize_or_close_gate` chiude il gate E solleva 503 `DEGRADED` (con `committed=True`
   e `tx_id`), mai un falso 200; risolta la causa su disco, la riapertura recupera
   deterministcamente il journal `committed` e riapre il gate.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from server_test_helpers import ServerHarness
from test_server_legacy_history import legacy_brain  # noqa: F401
from wadachi.server_store import ServerStore
from wadachi.uid import sha256_hex


def _promote(admin: TestClient, h: ServerHarness, uid: str, *, status: str = "verified", sensitivity: str = "personal"):
    path = "/v1/admin/promote"
    body = json.dumps({"uid": uid, "status": status, "sensitivity": sensitivity}).encode("utf-8")
    tok = h.make_admin_token(method="POST", path=path, body=body, step_up=True)
    return admin.post(path, content=body, headers={"Authorization": f"Bearer {tok}"})


def test_legacy_promote_updates_hash_projection_journal_and_survives_reopen(tmp_path, legacy_brain):
    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._conn() as conn:
        row0 = conn.execute("SELECT filepath, revision FROM memories WHERE uid = ?", (uid,)).fetchone()
    proj = h.brain_dir / row0["filepath"]
    before_bytes = proj.read_bytes()

    lease = h.make_lease(grants=[{
        "namespace": "project/alpha", "capabilities": ["read", "write"], "max_sensitivity": "restricted",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op, TestClient(h.admin_app) as admin:
        r = _promote(admin, h, uid, status="verified", sensitivity="personal")
        assert r.status_code == 200
        g = op.get(f"/v1/memories/{uid}", headers=hdrs)
        assert g.status_code == 200
        assert g.json()["data"]["content"] == "versione C legacy"
        assert g.json()["data"]["sensitivity"] == "personal"

    with h.store.store._conn() as conn:
        j_state = conn.execute("SELECT state FROM write_journal WHERE uid = ? AND op = 'promote'", (uid,)).fetchone()
        row_after = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
    assert j_state[0] == "done"
    assert row_after["revision"] == row0["revision"] + 1
    assert row_after["content_hash"] == sha256_hex("versione C legacy".encode("utf-8"))
    assert proj.read_bytes() != before_bytes
    assert proj.read_text(encoding="utf-8") == h.store._render_projection(row_after, "versione C legacy")
    assert h.store.integrity_status()["open"] is True

    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is True


def test_reopen_recovers_preexisting_committed_legacy_promote_journal(tmp_path, legacy_brain):
    """Simula un brain già rimasto con promote `committed` e `content_hash == ''` (bug `9adce2f`)."""
    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._conn() as conn:
        row = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
        fts = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchone()
    assert fts is not None and fts["content"] == "versione C legacy"

    new_fields = dict(row)
    new_fields.update(status="verified", sensitivity="personal", updated_at="2026-12-08T00:00:00Z")
    expected_md = h.store._render_projection(new_fields, fts["content"])
    expected_file_hash = sha256_hex(expected_md.encode("utf-8"))

    # Forza lo stato corrotto lasciato dal vecchio bug: content_hash='', journal='committed',
    # file su disco non aggiornato e gate chiuso.
    with h.store.store._write() as conn:
        conn.execute(
            "UPDATE memories SET status = 'verified', sensitivity = 'personal', "
            "revision = revision + 1, updated_at = '2026-12-08T00:00:00Z', content_hash = '' WHERE uid = ?",
            (uid,),
        )
        conn.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at, "
            "target_rel, temp_name, uid, file_hash) VALUES ('tx-legacy-stuck', 'promote', '', '', "
            "'committed', '2026-12-08T00:00:00Z', ?, '', ?, ?)",
            (row["filepath"], uid, expected_file_hash),
        )
        conn.execute(
            "INSERT OR REPLACE INTO system_state (key, value, updated_at) "
            "VALUES ('integrity_gate', 'closed', '2026-12-08T00:00:00Z')"
        )

    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is True
    with reopened.store._conn() as conn:
        j_state = conn.execute("SELECT state FROM write_journal WHERE tx_id = 'tx-legacy-stuck'").fetchone()[0]
        chash = conn.execute("SELECT content_hash FROM memories WHERE uid = ?", (uid,)).fetchone()[0]
    assert j_state == "done"
    assert chash == sha256_hex("versione C legacy".encode("utf-8"))
    proj = h.brain_dir / row["filepath"]
    assert proj.read_text(encoding="utf-8") == expected_md


def test_missing_canonical_source_never_invents_empty_content(tmp_path, legacy_brain):
    """Se mancano FTS e file canonico, promote e recovery falliscono fail-closed senza inventare ''."""
    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._conn() as conn:
        row = conn.execute("SELECT filepath, revision FROM memories WHERE uid = ?", (uid,)).fetchone()
    # Rimuovi sia FTS sia il file Markdown e azzera content_hash
    (h.brain_dir / row["filepath"]).unlink()
    with h.store.store._write() as conn:
        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
        conn.execute("UPDATE memories SET content_hash = '' WHERE uid = ?", (uid,))

    with TestClient(h.admin_app) as admin:
        r = _promote(admin, h, uid, status="verified", sensitivity="personal")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "DEGRADED"

    # Nessuna mutazione SQLite e nessun file vuoto creato
    with h.store.store._conn() as conn:
        rev = conn.execute("SELECT revision FROM memories WHERE uid = ?", (uid,)).fetchone()[0]
        j_n = conn.execute("SELECT COUNT(*) FROM write_journal WHERE uid = ?", (uid,)).fetchone()[0]
    assert rev == row["revision"]
    assert j_n == 0
    assert not (h.brain_dir / row["filepath"]).exists()

    # Anche con una riga journal `committed` ma FTS mancante, il recovery NON inventa '' e tiene il gate chiuso
    with h.store.store._write() as conn:
        conn.execute(
            "INSERT INTO write_journal (tx_id, op, target_path, temp_path, state, created_at, "
            "target_rel, temp_name, uid, file_hash) VALUES ('tx-no-source', 'promote', '', '', "
            "'committed', '2026-12-08T00:00:00Z', ?, '', ?, ?)",
            (row["filepath"], uid, sha256_hex(b"anything")),
        )
    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is False
    assert not (h.brain_dir / row["filepath"]).exists()


def test_runtime_finalization_failure_returns_503_and_reopen_recovers_deterministically(tmp_path, legacy_brain):
    """Se la finalizzazione fallisce dopo il COMMIT SQLite, l'handler risponde 503 (mai 200),
    chiude il gate, e la riapertura dello store completa deterministcamente la proiezione."""
    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._conn() as conn:
        row0 = conn.execute("SELECT filepath, revision FROM memories WHERE uid = ?", (uid,)).fetchone()

    with patch.object(h.store, "_finalize_journal_row", side_effect=OSError("simulated disk error")):
        with TestClient(h.admin_app) as admin:
            r = _promote(admin, h, uid, status="verified", sensitivity="personal")
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "DEGRADED"
    assert err.get("committed") is True
    assert err.get("tx_id")
    assert h.store.integrity_status()["open"] is False

    # SQLite ha fatto commit e il journal è `committed`
    with h.store.store._conn() as conn:
        j_state = conn.execute("SELECT state FROM write_journal WHERE uid = ? AND op = 'promote'", (uid,)).fetchone()[0]
        rev = conn.execute("SELECT revision FROM memories WHERE uid = ?", (uid,)).fetchone()[0]
    assert j_state == "committed"
    assert rev == row0["revision"] + 1

    # Risolto l'errore I/O, la riapertura dello store completa la proiezione e riapre il gate
    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is True
    with reopened.store._conn() as conn:
        j_after = conn.execute("SELECT state FROM write_journal WHERE uid = ? AND op = 'promote'", (uid,)).fetchone()[0]
        row_after = conn.execute("SELECT * FROM memories WHERE uid = ?", (uid,)).fetchone()
    assert j_after == "done"
    assert (h.brain_dir / row0["filepath"]).read_text(encoding="utf-8") == reopened._render_projection(
        row_after, "versione C legacy"
    )


# ── R4-01: errori SQLite post-commit nella finalizzazione del journal ──

def test_sqlite_error_during_journal_completion_returns_503_closes_gate_and_recovers(tmp_path, legacy_brain):
    """R4-01: errore SQLite sull'UPDATE `write_journal.state = 'done'` → 503 DEGRADED
    con committed=True + tx_id, gate chiuso (anche verso richieste operative), e
    recovery deterministico alla riapertura una volta rimosso il guasto."""
    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._write() as conn:
        conn.execute(
            """CREATE TRIGGER fail_journal_done_r4
               BEFORE UPDATE OF state ON write_journal
               WHEN NEW.state = 'done'
               BEGIN
                   SELECT RAISE(ABORT, 'simulated sqlite journal completion error');
               END;"""
        )

    lease = h.make_lease(grants=[{
        "namespace": "project/alpha", "capabilities": ["read", "write"], "max_sensitivity": "restricted",
    }])
    with TestClient(h.admin_app, raise_server_exceptions=False) as admin, TestClient(h.op_app) as op:
        r = _promote(admin, h, uid, status="verified", sensitivity="personal")
        assert r.status_code == 503
        err = r.json()["error"]
        assert err["code"] == "DEGRADED"
        assert err.get("committed") is True
        assert err.get("tx_id")
        assert h.store.integrity_status()["open"] is False

        # Il gate chiuso deve bloccare subito il piano operativo
        g = op.get(f"/v1/memories/{uid}", headers={"Authorization": f"Bearer {lease}"})
        assert g.status_code == 503
        assert g.json()["error"]["code"] == "DEGRADED"

    with h.store.store._conn() as conn:
        j_state = conn.execute(
            "SELECT state FROM write_journal WHERE uid = ? AND op = 'promote'", (uid,)
        ).fetchone()[0]
    assert j_state == "committed"

    # Rimosso il guasto SQLite, la riapertura completa la finalizzazione e riapre il gate
    with h.store.store._write() as conn:
        conn.execute("DROP TRIGGER fail_journal_done_r4")
    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is True
    with reopened.store._conn() as conn:
        j_after = conn.execute(
            "SELECT state FROM write_journal WHERE uid = ? AND op = 'promote'", (uid,)
        ).fetchone()[0]
    assert j_after == "done"


def test_sqlite_error_in_finalize_and_persist_gate_still_closes_in_memory_gate(tmp_path):
    """R4-01: anche se falliscono sia la finalizzazione SQLite sia `_persist_gate()`,
    la risposta resta 503 DEGRADED (committed=True, tx_id) e il gate in memoria si chiude."""
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app, raise_server_exceptions=False) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r4-01-create"},
            json={
                "namespace": "task/t1", "title": "Nota R4-01", "content": "corpo iniziale",
                "sensitivity": "internal",
            },
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

        with (
            patch.object(h.store, "_finalize_journal_row", side_effect=sqlite3.OperationalError("database is locked")),
            patch.object(h.store, "_persist_gate", side_effect=sqlite3.OperationalError("readonly database")),
        ):
            r = op.patch(
                f"/v1/memories/{uid}",
                headers=hdrs,
                json={"expected_revision": 1, "tags": ["r4-test"]},
            )
            assert r.status_code == 503
            err = r.json()["error"]
            assert err["code"] == "DEGRADED"
            assert err.get("committed") is True
            assert err.get("tx_id")
            assert h.store.integrity_status()["open"] is False

            # Richiesta successiva bloccata dal gate in memoria anche se il DB non ha persistito 'closed'
            g = op.get(f"/v1/memories/{uid}", headers=hdrs)
            assert g.status_code == 503
            assert g.json()["error"]["code"] == "DEGRADED"


def test_sqlite_error_reading_journal_in_finalize_or_close_gate_returns_503(tmp_path):
    """R4-01: anche un errore SQLite già nella SELECT iniziale di `_finalize_or_close_gate`
    chiude il gate e solleva ApiError 503 DEGRADED con committed=True e tx_id."""
    from wadachi.server_store import ApiError

    h = ServerHarness(tmp_path)
    with patch.object(h.store.store, "_conn", side_effect=sqlite3.OperationalError("disk I/O error")):
        with pytest.raises(ApiError) as ei:
            h.store._finalize_or_close_gate("tx-select-fail")
    assert ei.value.status_code == 503
    assert ei.value.code == "DEGRADED"
    assert ei.value.extra == {"tx_id": "tx-select-fail", "committed": True}
    assert h.store.integrity_status()["open"] is False


# ── R4-02: verifica del contenuto canonico in backfill FTS e storia PATCH ──

def test_fts_backfill_rejects_mismatched_disk_projection_and_closes_gate(tmp_path, legacy_brain):
    """R4-02: con `content_hash` già presente ma riga `memories_fts` mancante, se il file
    Markdown su disco ha digest diverso da `content_hash`, il backfill NON lo indicizza
    e tiene chiuso il gate. Con file coerente (controllo positivo), ricostruisce FTS e apre."""
    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._conn() as conn:
        row = conn.execute("SELECT filepath, content_hash FROM memories WHERE uid = ?", (uid,)).fetchone()
    assert row["content_hash"] == sha256_hex("versione C legacy".encode("utf-8"))
    proj = h.brain_dir / row["filepath"]
    original_md = proj.read_text(encoding="utf-8")

    # Simula perdita FTS + manomissione del Markdown su disco
    proj.write_text(original_md.replace("versione C legacy", "testo alterato su disco"), encoding="utf-8")
    with h.store.store._write() as conn:
        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))

    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is False
    with reopened.store._conn() as conn:
        fts = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchone()
    assert fts is None

    # Ripristinato il file coerente con `content_hash`, la riapertura ricostruisce FTS e apre il gate
    proj.write_text(original_md, encoding="utf-8")
    reopened_ok = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened_ok.integrity_status()["open"] is True
    with reopened_ok.store._conn() as conn:
        fts_ok = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchone()
    assert fts_ok is not None
    assert fts_ok["content"] == "versione C legacy"


def test_patch_with_new_content_verifies_previous_version_without_inventing_empty(tmp_path, legacy_brain):
    """R4-02: `PATCH` con nuovo `content` e riga `memories_fts` mancante:
    - se il Markdown su disco coincide con `content_hash`, preserva il vecchio contenuto
      reale in `memory_versions` (mai `""`);
    - se manca o discorda anche il Markdown, fallisce 503 DEGRADED prima del commit
      senza archiviare una versione vuota né avanzare la revisione."""
    from wadachi.mdio import parse_memory_file

    uid = legacy_brain
    h = ServerHarness(tmp_path)
    with h.store.store._write() as conn:
        conn.execute("UPDATE memories SET status = 'proposed' WHERE uid = ?", (uid,))
        row = conn.execute("SELECT id, filepath, revision, content_hash FROM memories WHERE uid = ?", (uid,)).fetchone()
        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))

    lease = h.make_lease(grants=[{
        "namespace": "project/alpha", "capabilities": ["read", "write"], "max_sensitivity": "restricted",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    proj = h.brain_dir / row["filepath"]
    original_md = proj.read_text(encoding="utf-8")

    # Caso 1: FTS assente e Markdown manomesso → 503 prima del commit, nessuna versione vuota
    proj.write_text(original_md.replace("versione C legacy", "file manomesso"), encoding="utf-8")
    with TestClient(h.op_app) as op:
        r_bad = op.patch(
            f"/v1/memories/{uid}",
            headers=hdrs,
            json={"expected_revision": row["revision"], "content": "nuova versione"},
        )
        assert r_bad.status_code == 503
        assert r_bad.json()["error"]["code"] == "DEGRADED"

    with h.store.store._conn() as conn:
        rev_after_bad = conn.execute("SELECT revision FROM memories WHERE uid = ?", (uid,)).fetchone()[0]
        vers_count_bad = conn.execute("SELECT COUNT(*) FROM memory_versions WHERE memory_id = ?", (row["id"],)).fetchone()[0]
    assert rev_after_bad == row["revision"]

    # Caso 2: FTS assente ma Markdown su disco coerente con `content_hash` → 200 e storia preservata
    proj.write_text(original_md, encoding="utf-8")
    with TestClient(h.op_app) as op:
        r_ok = op.patch(
            f"/v1/memories/{uid}",
            headers=hdrs,
            json={"expected_revision": row["revision"], "content": "nuova versione verificata"},
        )
        assert r_ok.status_code == 200

    with h.store.store._conn() as conn:
        rev_after_ok = conn.execute("SELECT revision FROM memories WHERE uid = ?", (uid,)).fetchone()[0]
        last_ver = conn.execute(
            "SELECT content FROM memory_versions WHERE memory_id = ? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()[0]
        vers_count_ok = conn.execute("SELECT COUNT(*) FROM memory_versions WHERE memory_id = ?", (row["id"],)).fetchone()[0]
    assert rev_after_ok == row["revision"] + 1
    assert vers_count_ok == vers_count_bad + 1
    assert parse_memory_file(last_ver).content == "versione C legacy"


def test_legitimately_empty_document_distinguished_from_missing_source(tmp_path):
    """R4-02: un documento con contenuto legittimamente vuoto (`content_hash == sha256('')`)
    resta patchabile quando la fonte vuota è verificabile, ma fallisce 503 se mancano sia FTS sia il file."""
    from wadachi.mdio import parse_memory_file

    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r4-02-empty"},
            json={
                "namespace": "task/t1", "title": "Vuota legittima", "content": "",
                "sensitivity": "internal",
            },
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

        with h.store.store._conn() as conn:
            row = conn.execute("SELECT id, filepath, content_hash FROM memories WHERE uid = ?", (uid,)).fetchone()
        assert row["content_hash"] == sha256_hex(b"")

        # 1) Se mancano sia FTS sia il file su disco, NON inventa '': fallisce 503
        proj = h.brain_dir / row["filepath"]
        saved_md = proj.read_text(encoding="utf-8")
        proj.unlink()
        with h.store.store._write() as conn:
            conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
        r_missing = op.patch(
            f"/v1/memories/{uid}",
            headers=hdrs,
            json={"expected_revision": 1, "content": "ora popolata"},
        )
        assert r_missing.status_code == 503

        # 2) Ripristinato il file legittimamente vuoto (hash == sha256('')), il PATCH riesce e archivia ''
        proj.write_text(saved_md, encoding="utf-8")
        r_ok = op.patch(
            f"/v1/memories/{uid}",
            headers=hdrs,
            json={"expected_revision": 1, "content": "ora popolata"},
        )
        assert r_ok.status_code == 200
        with h.store.store._conn() as conn:
            last_ver = conn.execute(
                "SELECT content FROM memory_versions WHERE memory_id = ? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()[0]
        assert parse_memory_file(last_ver).content == ""


# ── R5-01: preservazione esatta dei byte del contenuto nel recupero da proiezione integra ──

@pytest.mark.parametrize(
    "content",
    [
        "testo",
        "    esempio indentato",
        "prima\r\nseconda",
        "ultima riga\n",
        "\nprima riga\n\n---\n\ndopo separatore\n",
    ],
    ids=["semplice", "markdown-indentato", "crlf", "newline-finale", "separatore-interno"],
)
def test_r5_01_backfill_preserves_exact_content_bytes_from_intact_projection(tmp_path, content):
    """R5-01: la ricostruzione FTS al riavvio da proiezione integra preserva spazi esterni,
    CRLF interni e newline finali; una modifica anche di un solo byte di whitespace resta rifiutata."""
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r5-01-backfill"},
            json={"namespace": "task/t1", "title": "Nota R5-01", "content": content, "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

    with h.store.store._write() as conn:
        row = conn.execute("SELECT filepath, content_hash FROM memories WHERE uid = ?", (uid,)).fetchone()
        assert row["content_hash"] == sha256_hex(content.encode("utf-8"))
        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))

    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is True, reopened.integrity_status()
    with reopened.store._conn() as conn:
        fts = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchone()
    assert fts is not None
    assert fts["content"] == content

    # Controllo negativo: alterare anche un solo carattere su disco resta rifiutato fail-closed
    proj = h.brain_dir / row["filepath"]
    proj.write_bytes(proj.read_bytes() + b" ")
    with reopened.store._write() as conn:
        conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
    reopened_bad = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened_bad.integrity_status()["open"] is False
    with reopened_bad.store._conn() as conn:
        assert conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchone() is None


@pytest.mark.parametrize(
    "content",
    ["    esempio indentato", "prima\r\nseconda", "ultima riga\n"],
    ids=["markdown-indentato", "crlf", "newline-finale"],
)
def test_r5_01_patch_recovery_preserves_exact_content_bytes_when_fts_missing(tmp_path, content):
    """R5-01: `PATCH` (con o senza nuovo `content`) con FTS assente e proiezione integra
    recupera esattamente i byte originali verificati contro `content_hash`."""
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r5-01-patch"},
            json={"namespace": "task/t1", "title": "Nota R5-01 PATCH", "content": content, "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

        # 1) PATCH solo tag con FTS assente: preserva i byte esatti
        with h.store.store._write() as conn:
            row = conn.execute("SELECT id, filepath FROM memories WHERE uid = ?", (uid,)).fetchone()
            conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
        r_tags = op.patch(f"/v1/memories/{uid}", headers=hdrs, json={"expected_revision": 1, "tags": ["r5"]})
        assert r_tags.status_code == 200
        with h.store.store._conn() as conn:
            fts1 = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchone()
        assert fts1 is not None and fts1["content"] == content

        # 2) PATCH sostitutivo con FTS assente: archivia in `memory_versions` i byte originali esatti
        with h.store.store._write() as conn:
            conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
        r_rep = op.patch(
            f"/v1/memories/{uid}",
            headers=hdrs,
            json={"expected_revision": 2, "content": "nuovo contenuto"},
        )
        assert r_rep.status_code == 200
        with h.store.store._conn() as conn:
            last_ver = conn.execute(
                "SELECT content FROM memory_versions WHERE memory_id = ? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()[0]
        assert last_ver.split("\n---\n\n", 1)[1] == content


# ── R5-02: verifica dell'indice FTS già presente contro `content_hash` prima di aprire il gate ──

def test_r5_02_existing_mismatched_fts_without_verifiable_disk_keeps_gate_closed(tmp_path):
    """R5-02: se `memories_fts` esiste ma il suo digest discorda da `memories.content_hash`
    e manca una proiezione integra su disco che confermi `content_hash`, il gate resta chiuso."""
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r5-02-closed"},
            json={"namespace": "task/t1", "title": "Nota R5-02", "content": "revisione canonica", "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

    with h.store.store._write() as conn:
        row = conn.execute("SELECT filepath, content_hash FROM memories WHERE uid = ?", (uid,)).fetchone()
        proj = h.brain_dir / row["filepath"]
        proj.write_bytes(proj.read_bytes().replace(b"revisione canonica", b"altra revisione"))
        conn.execute("UPDATE memories_fts SET content = ? WHERE uid = ?", ("altra revisione", uid))

    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened.integrity_status()["open"] is False

    # Anche eliminando il file su disco con FTS discordante il gate resta chiuso
    proj.unlink()
    reopened_missing = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened_missing.integrity_status()["open"] is False


def test_r5_02_existing_mismatched_fts_repaired_from_verified_intact_projection(tmp_path):
    """R5-02: se `memories_fts` è corrotto ma la proiezione Markdown su disco coincide
    byte per byte con `content_hash`, la riapertura ripara FTS e apre il gate; un indice
    già sano riapre normalmente (controllo positivo)."""
    canonical = "    revisione canonica\r\n"
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r5-02-repair"},
            json={"namespace": "task/t1", "title": "Nota R5-02 Repair", "content": canonical, "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

    # Corrompi solo memories_fts mantenendo intatta la proiezione su disco
    with h.store.store._write() as conn:
        conn.execute("UPDATE memories_fts SET content = ? WHERE uid = ?", ("altra revisione", uid))

    repaired = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert repaired.integrity_status()["open"] is True, repaired.integrity_status()
    with repaired.store._conn() as conn:
        rows = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["content"] == canonical

    # Controllo positivo: riapertura successiva con indice sano
    healthy = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert healthy.integrity_status()["open"] is True


def test_r5_02_duplicate_fts_rows_rejected_or_deduplicated_against_digest(tmp_path):
    """R5-02: righe duplicate in `memories_fts` per lo stesso `uid` (una divergente)
    non bypassano il controllo digest: chiudono il gate senza fonte verificabile e vengono
    bonificate a una sola riga coerente quando la proiezione su disco è integra."""
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r5-02-dup"},
            json={"namespace": "task/t1", "title": "Nota Dup", "content": "testo canonico", "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

    with h.store.store._write() as conn:
        row = conn.execute("SELECT filepath FROM memories WHERE uid = ?", (uid,)).fetchone()
        # Inserisci una riga divergente prima/dopo quella buona
        conn.execute(
            "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
            (uid, "Nota Dup", "contenuto spurio", ""),
        )
        # Re-inserisci anche una copia buona come ultima riga per verificare che il dict non nasconda quella spuria
        conn.execute(
            "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
            (uid, "Nota Dup", "testo canonico", ""),
        )

    proj = h.brain_dir / row["filepath"]
    saved_md = proj.read_bytes()
    proj.write_bytes(saved_md.replace(b"testo canonico", b"disco alterato"))

    reopened_bad = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened_bad.integrity_status()["open"] is False

    # Ripristinata la proiezione integra, deduplica a una sola riga coerente e apre il gate
    proj.write_bytes(saved_md)
    reopened_ok = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log)
    assert reopened_ok.integrity_status()["open"] is True
    with reopened_ok.store._conn() as conn:
        rows = conn.execute("SELECT content FROM memories_fts WHERE uid = ?", (uid,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["content"] == "testo canonico"


# ── R6-01: lettura canonica centralizzata (D1) su tutti i lettori ed export ──

@pytest.mark.parametrize("projection", ["precedente", "assente"])
def test_r6_01_all_readers_return_canonical_content_when_projection_stale_or_missing(tmp_path, projection):
    """R6-01 (D1): dopo restore parziale con SQLite/FTS alla rev 2 ma proiezione Markdown
    obsoleta (rev 1) o assente, TUTTI i lettori (GET, Inspector, Export, Search, Context,
    MCP get_memory/expand_memory/as_of) restituiscono contenuto e revisione canonici."""
    h = ServerHarness(tmp_path)
    previous = "Prima revisione obsoleta"
    current = "    Seconda revisione canonica\r\n"
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r6-01-all"},
            json={"namespace": "task/t1", "title": "Nota R6", "content": previous, "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]
        with h.store.store._conn() as conn:
            rel = conn.execute("SELECT filepath FROM memories WHERE uid = ?", (uid,)).fetchone()[0]
        proj = h.brain_dir / rel
        rev1_bytes = proj.read_bytes()
        p = op.patch(f"/v1/memories/{uid}", headers=hdrs, json={"expected_revision": 1, "content": current})
        assert p.status_code == 200

    if projection == "precedente":
        proj.write_bytes(rev1_bytes)
    else:
        proj.unlink()

    reopened = ServerHarness(tmp_path, auto_heartbeat=False)
    reopened._hb_seq = h._hb_seq
    reopened.send_heartbeat_direct()
    assert reopened.store.integrity_status()["open"] is True
    expected_hash = sha256_hex(current.encode("utf-8"))
    op_hdrs = {"Authorization": f"Bearer {reopened.make_lease(task_id='task_1', grants=[{'namespace': 'task/t1', 'capabilities': ['read', 'write'], 'max_sensitivity': 'internal'}])}"}

    with TestClient(reopened.op_app) as op, TestClient(reopened.admin_app) as admin:
        # 1. GET /v1/memories/{uid}
        r_get = op.get(f"/v1/memories/{uid}", headers=op_hdrs)
        assert r_get.status_code == 200
        assert r_get.json()["data"]["revision"] == 2
        assert r_get.json()["data"]["content"] == current

        # 2. GET /v1/admin/inspect/{uid}
        insp_path = f"/v1/admin/inspect/{uid}"
        insp_tok = reopened.make_admin_token(method="GET", path=insp_path, body=b"", step_up=False)
        r_insp = admin.get(insp_path, headers={"Authorization": f"Bearer {insp_tok}"})
        assert r_insp.status_code == 200
        assert r_insp.json()["data"]["revision"] == 2
        assert r_insp.json()["data"]["content_hash"] == expected_hash
        assert r_insp.json()["data"]["content"] == current

        # 3. POST /v1/admin/exports
        exp_tok = reopened.make_admin_token(method="POST", path="/v1/admin/exports", body=b"{}", step_up=True)
        r_exp = admin.post("/v1/admin/exports", headers={"Authorization": f"Bearer {exp_tok}"}, content=b"{}")
        assert r_exp.status_code == 200
        manifest = r_exp.json()["data"]
        jsonl = reopened.export_dir / manifest["export_id"] / "memories.jsonl"
        assert sha256_hex(jsonl.read_bytes()) == manifest["sha256"]["memories.jsonl"]
        rec = json.loads(jsonl.read_text(encoding="utf-8").strip())
        assert rec["uid"] == uid and rec["revision"] == 2
        assert rec["content_hash"] == expected_hash
        assert rec["content"] == current

        # 4. POST /v1/search
        r_srch = op.post("/v1/search", headers=op_hdrs, json={"query": "Seconda revisione canonica"})
        assert r_srch.status_code == 200
        res = r_srch.json()["data"]["results"]
        assert len(res) == 1 and res[0]["revision"] == 2 and "Seconda revisione canonica" in res[0]["excerpt"]

        # 5. POST /v1/context
        r_ctx = op.post(
            "/v1/context", headers=op_hdrs,
            json={"task_id": "task_1", "query": "Seconda revisione canonica", "max_tokens": 512},
        )
        assert r_ctx.status_code == 200
        entries = r_ctx.json()["data"]["entries"]
        assert any(e["uid"] == uid and e["revision"] == 2 and "Seconda revisione canonica" in e["excerpt"] for e in entries)

        # 6. MCP get_memory, expand_memory, as_of
        for tool_name, tool_args in (
            ("get_memory", {"uid": uid}),
            ("expand_memory", {"uids": [uid]}),
            ("as_of", {"date": "2999-01-01", "uid": uid}),
        ):
            r_mcp = op.post(
                "/mcp", headers=op_hdrs,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": tool_name, "arguments": tool_args}},
            )
            assert r_mcp.status_code == 200
            mcp_res = r_mcp.json()["result"]
            assert mcp_res["isError"] is False
            payload = json.loads(mcp_res["content"][0]["text"])["data"]
            if tool_name == "get_memory":
                assert payload["content"] == current and payload["revision"] == 2
            else:
                assert payload["memories"][0]["content"] == current


@pytest.mark.parametrize("fault", ["corrupt_fts", "delete_fts", "duplicate_fts"])
def test_r6_01_all_readers_fail_closed_503_on_unverifiable_canonical_content(tmp_path, fault):
    """R6-01: se a runtime `memories_fts` viene corrotto, eliminato o duplicato rispetto a
    `content_hash`, NESSUN lettore né l'export restituiscono dati incoerenti o stringa vuota:
    rispondono tutti 503 DEGRADED e l'export non crea alcuna directory sul disco."""
    h = ServerHarness(tmp_path)
    lease = h.make_lease(task_id="task_1", grants=[{
        "namespace": "task/t1", "capabilities": ["read", "write"], "max_sensitivity": "internal",
    }])
    hdrs = {"Authorization": f"Bearer {lease}"}
    with TestClient(h.op_app) as op:
        c = op.post(
            "/v1/memories",
            headers={**hdrs, "Idempotency-Key": "ik-r6-01-fault"},
            json={"namespace": "task/t1", "title": "Nota R6 Fault", "content": "testo canonico", "sensitivity": "internal"},
        )
        assert c.status_code == 201
        uid = c.json()["data"]["uid"]

    with h.store.store._write() as conn:
        if fault == "corrupt_fts":
            conn.execute("UPDATE memories_fts SET content = ? WHERE uid = ?", ("testo alterato", uid))
        elif fault == "delete_fts":
            conn.execute("DELETE FROM memories_fts WHERE uid = ?", (uid,))
        else:
            conn.execute(
                "INSERT INTO memories_fts (uid, title, content, tags) VALUES (?, ?, ?, ?)",
                (uid, "Nota R6 Fault", "duplicato spurio", ""),
            )

    exports_before = set(h.export_dir.iterdir()) if h.export_dir.exists() else set()

    with TestClient(h.op_app) as op, TestClient(h.admin_app) as admin:
        # GET operativo → 503 DEGRADED
        r_get = op.get(f"/v1/memories/{uid}", headers=hdrs)
        assert r_get.status_code == 503 and r_get.json()["error"]["code"] == "DEGRADED"

        # Inspector admin → 503 DEGRADED
        insp_path = f"/v1/admin/inspect/{uid}"
        insp_tok = h.make_admin_token(method="GET", path=insp_path, body=b"", step_up=False)
        r_insp = admin.get(insp_path, headers={"Authorization": f"Bearer {insp_tok}"})
        assert r_insp.status_code == 503 and r_insp.json()["error"]["code"] == "DEGRADED"

        # Export admin → 503 DEGRADED e nessuna directory creata
        exp_tok = h.make_admin_token(method="POST", path="/v1/admin/exports", body=b"{}", step_up=True)
        r_exp = admin.post("/v1/admin/exports", headers={"Authorization": f"Bearer {exp_tok}"}, content=b"{}")
        assert r_exp.status_code == 503 and r_exp.json()["error"]["code"] == "DEGRADED"
        exports_after = set(h.export_dir.iterdir()) if h.export_dir.exists() else set()
        assert exports_after == exports_before

        # Search e Context → 503 DEGRADED
        r_srch = op.post("/v1/search", headers=hdrs, json={"query": "Nota"})
        assert r_srch.status_code == 503 and r_srch.json()["error"]["code"] == "DEGRADED"
        r_ctx = op.post("/v1/context", headers=hdrs, json={"task_id": "task_1", "query": "Nota", "max_tokens": 512})
        assert r_ctx.status_code == 503 and r_ctx.json()["error"]["code"] == "DEGRADED"

        # MCP expand_memory e as_of → isError True con DEGRADED 503
        for tool_name, tool_args in (
            ("expand_memory", {"uids": [uid]}),
            ("as_of", {"date": "2999-01-01", "uid": uid}),
        ):
            r_mcp = op.post(
                "/mcp", headers=hdrs,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": tool_name, "arguments": tool_args}},
            )
            assert r_mcp.status_code == 200
            mcp_res = r_mcp.json()["result"]
            assert mcp_res["isError"] is True
            err = json.loads(mcp_res["content"][0]["text"])["error"]
            assert err["code"] == "DEGRADED" and err["status"] == 503
