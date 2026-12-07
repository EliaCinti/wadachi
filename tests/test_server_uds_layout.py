"""W11-08: precondizioni del §2.1 prima di qualsiasi bind, e peer per connessione.

Limite onesto: un solo account sul Mac di sviluppo. Gli UID "altri" sono
numeri configurati, non processi reali di un altro utente; il rifiuto è
provato confrontando l'UID osservato (il nostro) con quello atteso.
"""

from __future__ import annotations

import asyncio
import os
import socket
import stat
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from server_test_helpers import ServerHarness
from uds_fixtures import make_plane_dir, two_groups, uds_root
from wadachi.http_server import build_uds_servers, create_op_app
from wadachi.serve_entry import ServeConfigError, config_from_args, validate_config
from wadachi.uds_layout import (
    PlaneSpec,
    UdsLayoutError,
    bind_plane_socket,
    make_peer_checked_protocol,
    validate_layout,
)

ME = os.geteuid()


def _specs(root: Path, gid_op: int, gid_admin: int, *, op_uid: int = ME, admin_uid: int = ME):
    return (
        PlaneSpec("op", root / "op" / "op.sock", op_uid, gid_op),
        PlaneSpec("admin", root / "admin" / "admin.sock", admin_uid, gid_admin),
    )


def test_valid_layout_and_identity_rules():
    with uds_root() as (root, g1, g2):
        op, ad = _specs(root, g1, g2)
        real_op, real_ad = validate_layout(op, ad, service_uid=ME, strict_identities=False)
        assert real_op != real_ad and real_op.name == "op"

        # Produzione: identità distinte e diverse dal servizio
        with pytest.raises(UdsLayoutError, match="identici"):
            validate_layout(*_specs(root, g1, g2, op_uid=601, admin_uid=601), service_uid=ME, strict_identities=True)
        with pytest.raises(UdsLayoutError, match="servizio"):
            validate_layout(*_specs(root, g1, g2, op_uid=ME, admin_uid=602), service_uid=ME, strict_identities=True)
        validate_layout(*_specs(root, g1, g2, op_uid=601, admin_uid=602), service_uid=ME, strict_identities=True)

        # Owner atteso diverso da quello reale
        with pytest.raises(UdsLayoutError, match="owner"):
            validate_layout(op, ad, service_uid=ME + 1, strict_identities=False)
        # Gruppi uguali
        with pytest.raises(UdsLayoutError, match="gruppi distinti"):
            os.chown(root / "admin", -1, g1)
            validate_layout(*_specs(root, g1, g1), service_uid=ME, strict_identities=False)


@pytest.mark.parametrize("mode", [0o755, 0o770, 0o700, 0o751])
def test_dir_mode_must_be_0750(mode):
    with uds_root() as (root, g1, g2):
        os.chmod(root / "op", mode)
        with pytest.raises(UdsLayoutError, match="permessi"):
            validate_layout(*_specs(root, g1, g2), service_uid=ME, strict_identities=False)


def test_wrong_group_symlink_same_dir_and_relative_path():
    with uds_root() as (root, g1, g2):
        # Gruppo della directory diverso da quello atteso per il piano
        with pytest.raises(UdsLayoutError, match="gruppo"):
            validate_layout(*_specs(root, g2, g1), service_uid=ME, strict_identities=False)
        # Directory del piano come symlink
        (root / "op-link").symlink_to(root / "op")
        op = PlaneSpec("op", root / "op-link" / "op.sock", ME, g1)
        with pytest.raises(UdsLayoutError, match="symlink"):
            validate_layout(op, _specs(root, g1, g2)[1], service_uid=ME, strict_identities=False)
        # Stessa directory per i due piani
        same = PlaneSpec("admin", root / "op" / "admin.sock", ME, g2)
        with pytest.raises(UdsLayoutError):
            validate_layout(_specs(root, g1, g2)[0], same, service_uid=ME, strict_identities=False)
        # Percorso relativo
        with pytest.raises(UdsLayoutError, match="assoluto"):
            validate_layout(PlaneSpec("op", Path("op.sock"), ME, g1), _specs(root, g1, g2)[1],
                            service_uid=ME, strict_identities=False)


def test_untrusted_ancestor_rejected():
    with uds_root() as (root, g1, g2):
        mid = root / "mid"
        mid.mkdir()
        make_plane_dir(mid / "op", g1)
        make_plane_dir(mid / "admin", g2)
        specs = (PlaneSpec("op", mid / "op" / "s", ME, g1), PlaneSpec("admin", mid / "admin" / "s", ME, g2))
        os.chmod(mid, 0o755)
        validate_layout(*specs, service_uid=ME, strict_identities=False)
        for bad in (0o775, 0o757, 0o1777):  # scrivibile da altri; sticky non basta se non è di root
            os.chmod(mid, bad)
            with pytest.raises(UdsLayoutError, match="antenato"):
                validate_layout(*specs, service_uid=ME, strict_identities=False)
        os.chmod(mid, 0o755)


def test_preexisting_socket_path_rules():
    with uds_root() as (root, g1, g2):
        op, ad = _specs(root, g1, g2)
        real_op, _ = validate_layout(op, ad, service_uid=ME, strict_identities=False)
        target = real_op / "op.sock"

        # File regolare al posto del socket: rifiuto, il file resta intatto
        target.write_text("non toccare")
        with pytest.raises(UdsLayoutError, match="non socket"):
            bind_plane_socket(op, real_op, service_uid=ME)
        assert target.read_text() == "non toccare"
        target.unlink()

        # Socket preesistente con modo sbagliato: rifiuto
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(target))
        stale.close()
        os.chmod(target, 0o666)
        with pytest.raises(UdsLayoutError, match="modo"):
            bind_plane_socket(op, real_op, service_uid=ME)
        assert stat.S_ISSOCK(os.lstat(target).st_mode)

        # Socket nostro con 0660 (riavvio dopo crash): sostituito
        os.chmod(target, 0o660)
        s = bind_plane_socket(op, real_op, service_uid=ME)
        try:
            st = os.lstat(target)
            assert stat.S_ISSOCK(st.st_mode)
            assert stat.S_IMODE(st.st_mode) == 0o660
            assert st.st_uid == ME and st.st_gid == g1
        finally:
            s.close()


def test_launcher_requires_identities_and_matching_service_uid(tmp_path):
    h = ServerHarness(tmp_path)
    with uds_root() as (root, g1, g2):
        h.ctx.allowed_op_uid = ME
        h.ctx.allowed_admin_uid = ME
        with pytest.raises(UdsLayoutError, match="gruppo"):
            build_uds_servers(h.ctx, op_socket=root / "op" / "s", admin_socket=root / "admin" / "s",
                              op_gid=None, admin_gid=g2)
        with pytest.raises(UdsLayoutError, match="account del servizio"):
            build_uds_servers(h.ctx, op_socket=root / "op" / "s", admin_socket=root / "admin" / "s",
                              op_gid=g1, admin_gid=g2, service_uid=ME + 1)
        # In produzione lo stesso UID per servizio e peer è rifiutato prima del bind
        with pytest.raises(UdsLayoutError):
            build_uds_servers(h.ctx, op_socket=root / "op" / "s", admin_socket=root / "admin" / "s",
                              op_gid=g1, admin_gid=g2, production=True)
        assert not (root / "op" / "s").exists() and not (root / "admin" / "s").exists()


def test_serve_config_requires_peer_identities_for_uds(monkeypatch):
    monkeypatch.setenv("WADACHI_ENV", "development")
    for k in ("WADACHI_OP_GID", "WADACHI_ADMIN_GID", "WADACHI_OP_UID", "WADACHI_ADMIN_UID"):
        monkeypatch.delenv(k, raising=False)
    args = SimpleNamespace(
        brain_dir="/tmp/b", broker_keyring="/k/b", sovereign_keyring="/k/s",
        op_socket="/run/w/op/s", admin_socket="/run/w/admin/s", op_uid=601, admin_uid=602,
        op_gid=None, admin_gid=702, dev_tcp=None, dev_admin_tcp=None,
        tombstone_log="/var/w/t.jsonl", init_tombstone_log=False,
    )
    with pytest.raises(ServeConfigError, match="--op-gid"):
        validate_config(config_from_args(args))
    args.op_gid = 701
    validate_config(config_from_args(args))


# ── Peer letto su ogni connessione nel protocollo HTTP ────────

def _serve_once(app, sock, proto, path: Path, expect_ok: bool):
    srv = uvicorn.Server(uvicorn.Config(app, http=proto, log_level="critical") if proto
                         else uvicorn.Config(app, log_level="critical"))

    async def run():
        task = asyncio.create_task(srv.serve(sockets=[sock]))
        for _ in range(100):
            if srv.started:
                break
            await asyncio.sleep(0.05)
        try:
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(path))) as c:
                if expect_ok is None:
                    return (await c.get("http://localhost/v1/health")).status_code
                if expect_ok:
                    return (await c.get("http://localhost/v1/health")).status_code
                with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, OSError)):
                    await c.get("http://localhost/v1/health")
                return None
        finally:
            srv.should_exit = True
            await task

    try:
        return asyncio.run(run())
    finally:
        sock.close()


def test_protocol_injects_observed_peer_and_rejects_before_http(tmp_path):
    """Socket semplice (senza il controllo su accept): resta solo il protocollo."""
    h = ServerHarness(tmp_path)
    h.ctx.allowed_op_uid = ME
    g1, g2 = two_groups()
    with uds_root() as (root, g1, g2):
        op, ad = _specs(root, g1, g2)
        real_op, _ = validate_layout(op, ad, service_uid=ME, strict_identities=False)
        path = real_op / "op.sock"

        # 1. Protocollo con peer atteso = noi: lo scope riceve l'UID osservato → 200
        proto = make_peer_checked_protocol(expected_uid=ME, plane="op", server_store=h.store)
        assert _serve_once(create_op_app(h.ctx), bind_plane_socket(op, real_op, service_uid=ME), proto, path, True) == 200

        # 2. Protocollo con peer atteso diverso → chiusura prima dell'HTTP + audit
        proto_x = make_peer_checked_protocol(expected_uid=ME + 99999, plane="op", server_store=h.store)
        _serve_once(create_op_app(h.ctx), bind_plane_socket(op, real_op, service_uid=ME), proto_x, path, False)

        # 3. Senza protocollo verificato nessuno inietta un UID: l'app rifiuta (403)
        assert _serve_once(create_op_app(h.ctx), bind_plane_socket(op, real_op, service_uid=ME), None, path, None) == 403

    events = h.store.pull_audit_events(after_seq=0, limit=500)
    assert any(e["operation"] == "PEER_REJECTED" for e in events)
