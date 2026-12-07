"""W11-09: custodia e separazione dei keyring (§3.8).

Limite onesto: senza privilegi non si può creare un file `root:wheel 0444`,
quindi il profilo produzione è provato solo in negativo (un file dell'utente
viene rifiutato). Il caricamento positivo usa il profilo di sviluppo.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from server_test_helpers import KeyPair, ServerHarness
from wadachi.auth import Ed25519Keyring, KeyringError, load_keyring_pair


def _write(path: Path, ring: dict, mode: int = 0o644) -> Path:
    path.write_text(json.dumps(ring), encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_symlink_fifo_and_writable_keyrings_rejected(tmp_path):
    k = KeyPair("k1")
    real = _write(tmp_path / "real.jwks", k.jwks())
    Ed25519Keyring.from_file(real)

    link = tmp_path / "link.jwks"
    link.symlink_to(real)
    with pytest.raises(KeyringError, match="symlink"):
        Ed25519Keyring.from_file(link)

    fifo = tmp_path / "fifo.jwks"
    os.mkfifo(fifo)
    with pytest.raises(KeyringError, match="regolare"):
        Ed25519Keyring.from_file(fifo)

    for mode in (0o664, 0o646, 0o666):
        os.chmod(real, mode)
        with pytest.raises(KeyringError, match="scrivibile"):
            Ed25519Keyring.from_file(real)
    os.chmod(real, 0o644)

    big = _write(tmp_path / "big.jwks", {"keys": [], "pad": "x" * 70_000})
    with pytest.raises(KeyringError, match="grande"):
        Ed25519Keyring.from_file(big)


def test_production_profile_requires_root_owned_readonly(tmp_path):
    k = KeyPair("k1")
    p = _write(tmp_path / "ring.jwks", k.jwks(), mode=0o444)
    if os.geteuid() == 0:
        pytest.skip("eseguito come root: il negativo non è significativo")
    with pytest.raises(KeyringError, match="owner"):
        Ed25519Keyring.from_file(p, production=True)


def test_rings_must_not_share_kid_or_key(tmp_path):
    a, b = KeyPair("broker-1"), KeyPair("sovereign-1")
    bp = _write(tmp_path / "b.jwks", a.jwks())
    sp = _write(tmp_path / "s.jwks", b.jwks())
    load_keyring_pair(bp, sp)

    # Stesso kid in entrambi i ring (chiavi diverse)
    clash = KeyPair("broker-1")
    _write(sp, {"keys": [b.jwk_dict(), clash.jwk_dict()]})
    with pytest.raises(KeyringError, match="kid"):
        load_keyring_pair(bp, sp)

    # Stessa chiave pubblica sotto un kid diverso
    same_key = dict(a.jwk_dict(), kid="sovereign-2")
    _write(sp, {"keys": [b.jwk_dict(), same_key]})
    with pytest.raises(KeyringError, match="stessa chiave"):
        load_keyring_pair(bp, sp)


def test_reload_is_all_or_nothing_and_stops_on_error(tmp_path):
    h = ServerHarness(tmp_path)
    old_broker, old_sovereign = h.ctx.broker_keyring, h.ctx.sovereign_keyring

    # Broker ruotato correttamente, Sovereign corrotto: nessuno dei due cambia
    rotated = KeyPair("broker-2026-02")
    _write(h.broker_jwks_path, {"keys": [h.broker_key.jwk_dict(), rotated.jwk_dict()]})
    h.sovereign_jwks_path.write_text("{rotto", encoding="utf-8")
    with pytest.raises(KeyringError):
        h.ctx.reload_keyrings()
    assert h.ctx.broker_keyring is old_broker
    assert h.ctx.sovereign_keyring is old_sovereign
    assert "broker-2026-02" not in h.ctx.broker_keyring.kids
    assert h.store.health_status_string() == "emergency_stop"

    # Coppia valida: pubblicata insieme
    _write(h.sovereign_jwks_path, h.sovereign_key.jwks())
    h.ctx.reload_keyrings()
    assert "broker-2026-02" in h.ctx.broker_keyring.kids
    assert h.ctx.sovereign_keyring is not old_sovereign


def test_entry_point_rejects_overlapping_rings_and_stops(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from wadachi.serve_entry import build_server, config_from_args
    from wadachi.server_store import ServerStore

    h = ServerHarness(tmp_path)
    _write(h.sovereign_jwks_path, {"keys": [h.sovereign_key.jwk_dict(), h.broker_key.jwk_dict()]})
    monkeypatch.setenv("WADACHI_ENV", "development")
    args = SimpleNamespace(
        brain_dir=str(h.brain_dir), broker_keyring=str(h.broker_jwks_path),
        sovereign_keyring=str(h.sovereign_jwks_path),
        op_socket="/run/w/op/s", admin_socket="/run/w/admin/s",
        op_uid=601, admin_uid=602, op_gid=701, admin_gid=702,
        dev_tcp=None, dev_admin_tcp=None,
        tombstone_log=str(h.tombstone_log), init_tombstone_log=False,
    )
    with pytest.raises(KeyringError):
        build_server(config_from_args(args))
    reopened = ServerStore(h.brain_dir, tombstone_log_path=h.tombstone_log, export_dir=h.export_dir)
    assert reopened.health_status_string() == "emergency_stop"
