"""R2-06: profilo keyring di produzione esattamente `root:wheel 0444` (§3.8).

Produce evidenza sia positiva sia negativa senza modificare permessi dell'host:
(a) funzione pura `validate_keyring_stat` su `os.stat_result` sintetici per
    `PRODUCTION_KEYRING_PROFILE` (`uid=0, gid=0, mode=0o444`);
(b) percorso reale su disco (`os.open(O_NOFOLLOW)` → `os.fstat` →
    `check_trusted_ancestors` → `load_keyring_pair`) in `tmp_path` con profilo
    iniettato `(euid, egid, 0o444)`;
(c) test comportamentale su `Ed25519Keyring.from_file(..., production=True)`
    con `os.fstat` sintetico (funziona anche in mutazione sul codice precedente
    senza dipendere dai nuovi simboli).
"""

from __future__ import annotations

import json
import os
import stat as st_mod
from pathlib import Path

import pytest

from server_test_helpers import KeyPair
from wadachi.auth import Ed25519Keyring, KeyringError, load_keyring_pair


def _fake_stat(*, mode: int, uid: int = 0, gid: int = 0, size: int = 256) -> os.stat_result:
    return os.stat_result((mode, 1, 1, 1, uid, gid, size, 0, 0, 0))


def _write_ring(path: Path, ring: dict, mode: int) -> Path:
    path.write_text(json.dumps(ring), encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_production_from_file_rejects_wrong_gid_and_non_0444_mode_behaviorally(tmp_path, monkeypatch):
    """Test comportamentale puro su `Ed25519Keyring.from_file(..., production=True)`:
    fallisce sulla base (che accettava `gid=20` e `0440`/`0400`) e passa sul fix."""
    p = _write_ring(tmp_path / "broker.pub.jwks", KeyPair("b-beh").jwks(), mode=0o644)
    monkeypatch.setattr("wadachi.uds_layout.check_trusted_ancestors", lambda *_a, **_kw: None)

    # Conforme: root:wheel (0:0) modo 0444 -> accettato
    monkeypatch.setattr(os, "fstat", lambda _fd: _fake_stat(mode=st_mod.S_IFREG | 0o444, uid=0, gid=0))
    ring = Ed25519Keyring.from_file(p, production=True)
    assert ring.kids == ["b-beh"]

    # Gruppo != wheel (es. staff gid=20) con modo 0444 -> RIFIUTATO!
    monkeypatch.setattr(os, "fstat", lambda _fd: _fake_stat(mode=st_mod.S_IFREG | 0o444, uid=0, gid=20))
    with pytest.raises(KeyringError):
        Ed25519Keyring.from_file(p, production=True)

    # Modo 0440 o 0400 (non 0444 esatto) con root:wheel -> RIFIUTATO!
    for bad_mode in (0o440, 0o400, 0o555, 0o644):
        monkeypatch.setattr(os, "fstat", lambda _fd, m=bad_mode: _fake_stat(mode=st_mod.S_IFREG | m, uid=0, gid=0))
        with pytest.raises(KeyringError):
            Ed25519Keyring.from_file(p, production=True)

    # UID != root -> RIFIUTATO!
    monkeypatch.setattr(os, "fstat", lambda _fd: _fake_stat(mode=st_mod.S_IFREG | 0o444, uid=501, gid=0))
    with pytest.raises(KeyringError):
        Ed25519Keyring.from_file(p, production=True)


def test_production_constant_matches_contract_root_wheel_0444():
    from wadachi.auth import PRODUCTION_KEYRING_PROFILE, KeyringProfile

    assert PRODUCTION_KEYRING_PROFILE == KeyringProfile(uid=0, gid=0, mode=0o444)


def test_validate_keyring_stat_accepts_exact_root_wheel_0444():
    from wadachi.auth import validate_keyring_stat

    st = _fake_stat(mode=st_mod.S_IFREG | 0o444, uid=0, gid=0)
    validate_keyring_stat(st, Path("/Library/PAIOS/keys/broker.pub.jwks"), production=True)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"mode": st_mod.S_IFREG | 0o444, "uid": 501, "gid": 0}, "owner"),
        ({"mode": st_mod.S_IFREG | 0o444, "uid": 0, "gid": 20}, "gruppo"),
        ({"mode": st_mod.S_IFREG | 0o644, "uid": 0, "gid": 0}, "modo"),
        ({"mode": st_mod.S_IFREG | 0o440, "uid": 0, "gid": 0}, "modo"),
        ({"mode": st_mod.S_IFREG | 0o400, "uid": 0, "gid": 0}, "modo"),
        ({"mode": st_mod.S_IFREG | 0o555, "uid": 0, "gid": 0}, "modo"),
        ({"mode": st_mod.S_IFDIR | 0o444, "uid": 0, "gid": 0}, "regolare"),
    ],
)
def test_validate_keyring_stat_rejects_non_conforming_production_profiles(kwargs, reason):
    from wadachi.auth import validate_keyring_stat

    st = _fake_stat(**kwargs)
    with pytest.raises(KeyringError, match=reason):
        validate_keyring_stat(st, Path("/Library/PAIOS/keys/broker.pub.jwks"), production=True)


def test_real_disk_path_enforces_exact_profile_without_changing_host_permissions(tmp_path):
    """Percorso reale `os.open` + `fstat` + `load_keyring_pair` in `tmp_path` con profilo iniettato."""
    from wadachi.auth import KeyringProfile

    b_path = _write_ring(tmp_path / "broker.pub.jwks", KeyPair("b-r206").jwks(), mode=0o444)
    s_path = _write_ring(tmp_path / "sovereign.pub.jwks", KeyPair("s-r206").jwks(), mode=0o444)
    st_b = os.stat(b_path)
    exact_profile = KeyringProfile(uid=st_b.st_uid, gid=st_b.st_gid, mode=0o444)

    try:
        # Conforme: accettato
        bk, sk = load_keyring_pair(b_path, s_path, production=True, _profile=exact_profile)
        assert bk.kids == ["b-r206"] and sk.kids == ["s-r206"]

        # Modo 0644 (scrivibile) → rifiutato
        os.chmod(b_path, 0o644)
        with pytest.raises(KeyringError, match="modo"):
            load_keyring_pair(b_path, s_path, production=True, _profile=exact_profile)

        # Modo 0440 (non 0444 esatto) → rifiutato
        os.chmod(b_path, 0o440)
        with pytest.raises(KeyringError, match="modo"):
            load_keyring_pair(b_path, s_path, production=True, _profile=exact_profile)

        # Ripristina 0444: GID errato → rifiutato
        os.chmod(b_path, 0o444)
        wrong_gid = KeyringProfile(uid=st_b.st_uid, gid=st_b.st_gid + 1, mode=0o444)
        with pytest.raises(KeyringError, match="gruppo"):
            Ed25519Keyring.from_file(b_path, production=True, _profile=wrong_gid)

        # UID errato → rifiutato
        wrong_uid = KeyringProfile(uid=st_b.st_uid + 1, gid=st_b.st_gid, mode=0o444)
        with pytest.raises(KeyringError, match="owner"):
            Ed25519Keyring.from_file(b_path, production=True, _profile=wrong_uid)
    finally:
        os.chmod(b_path, 0o644)
        os.chmod(s_path, 0o644)
