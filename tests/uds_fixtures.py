"""Directory UDS sintetiche per i test di W11-08.

Percorsi brevi in `/tmp` (limite di 104 byte di `sun_path` su macOS). Le due
directory dei piani ricevono due gruppi distinti fra quelli dell'utente che
esegue i test: l'owner può assegnarli senza privilegi.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from pathlib import Path

import pytest


def two_groups() -> tuple[int, int]:
    gids = sorted({g for g in os.getgroups() if g != os.getegid()} | {os.getegid()})
    if len(gids) < 2:
        pytest.skip("servono almeno due gruppi per l'utente che esegue i test")
    return gids[0], gids[1]


def make_plane_dir(path: Path, gid: int, mode: int = 0o750) -> Path:
    path.mkdir()
    os.chown(path, -1, gid)
    os.chmod(path, mode)
    return path


@contextlib.contextmanager
def uds_root(prefix: str = "wdc-"):
    gid_op, gid_admin = two_groups()
    root = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
    os.chmod(root, 0o700)
    try:
        make_plane_dir(root / "op", gid_op)
        make_plane_dir(root / "admin", gid_admin)
        yield root, gid_op, gid_admin
    finally:
        shutil.rmtree(root, ignore_errors=True)
