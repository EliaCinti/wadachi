"""Scenari di arresto brusco per i test di durabilità (W11-01, W11-04).

Eseguito come processo figlio: `python tests/crash_scenarios.py <tmp> <fase>`.
Il figlio termina con `os._exit(73)` esattamente nel punto indicato, senza
cleanup né finally: è l'equivalente di un `kill -9` deterministico.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

from starlette.testclient import TestClient  # noqa: E402

from server_test_helpers import ServerHarness  # noqa: E402

CRASH = 73


def _create(h: ServerHarness, title: str, key: str):
    with TestClient(h.op_app) as c:
        return c.post(
            "/v1/memories",
            headers={"Authorization": "Bearer " + h.make_lease(), "Idempotency-Key": key},
            json={"namespace": "project/alpha", "title": title, "content": f"contenuto sintetico {key}"},
        )


def _delete(h: ServerHarness, uid: str):
    with TestClient(h.op_app) as c:
        return c.delete("/v1/memories/" + uid, headers={"Authorization": "Bearer " + h.make_lease()})


def main(tmp: Path, phase: str) -> None:
    h = ServerHarness(tmp)
    die = lambda *a, **k: os._exit(CRASH)  # noqa: E731

    if phase == "create-before-commit":
        # Dentro la transazione, dopo lo staging del temporaneo e prima del COMMIT.
        orig = h.store._append_audit_in_tx

        def at_audit(*a, **k):
            if k.get("operation") == "POST /v1/memories":
                os._exit(CRASH)
            return orig(*a, **k)

        with patch.object(h.store, "_append_audit_in_tx", side_effect=at_audit):
            _create(h, "Checkpoint", "k0")

    elif phase in ("create-after-commit", "create-after-commit-temp-lost"):
        with patch.object(h.store, "_finalize_or_close_gate", side_effect=die):
            _create(h, "Checkpoint", "k0")

    elif phase == "delete-after-log-before-commit":
        uid = _create(h, "Da cancellare", "k0").json()["data"]["uid"]
        (tmp / "uid.txt").write_text(uid)
        real_append = h.store._tlog.append

        def append_then_die(event):
            real_append(event)
            os._exit(CRASH)

        with patch.object(h.store._tlog, "append", side_effect=append_then_die):
            _delete(h, uid)

    elif phase == "delete-after-commit":
        uid = _create(h, "Da cancellare", "k0").json()["data"]["uid"]
        (tmp / "uid.txt").write_text(uid)
        with patch.object(h.store, "_finalize_or_close_gate", side_effect=die):
            _delete(h, uid)

    elif phase == "delete-commit-fails":
        # Fallimento del COMMIT senza crash: dopo l'append un hook successivo solleva.
        uid = _create(h, "Resta", "k0").json()["data"]["uid"]
        (tmp / "uid.txt").write_text(uid)
        real = h.store._append_tombstone_event

        def append_then_fail(event, hooks):
            real(event, hooks)
            raise RuntimeError("commit simulato fallito")

        with patch.object(h.store, "_append_tombstone_event", side_effect=append_then_fail):
            with TestClient(h.op_app, raise_server_exceptions=False) as c:
                r = c.delete("/v1/memories/" + uid, headers={"Authorization": "Bearer " + h.make_lease()})
        (tmp / "status.txt").write_text(str(r.status_code))
        os._exit(0)

    raise SystemExit(f"checkpoint {phase} non raggiunto")


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
