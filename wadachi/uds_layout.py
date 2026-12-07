"""
uds_layout.py — precondizioni del §2.1 per i due listener UDS (W11-08).

Tre barriere, nell'ordine del contratto, tutte verificate da Wadachi prima di
servire una sola richiesta:

1. **Directory** di ciascun piano: owner = account del servizio, gruppo =
   gruppo del peer atteso, modo `0750`, nessun symlink, antenati fidati
   (root o servizio, mai scrivibili da altri salvo sticky di root). Le due
   directory, i due gruppi e i due UID peer sono distinti; in produzione
   gli UID peer sono anche diversi dall'EUID del servizio.
2. **Socket**: un file preesistente si rimuove solo se è un socket del
   servizio con modo `0660`, altrimenti l'avvio è rifiutato (§2.1.2: non si
   corregge in silenzio). Dopo il bind si ricontrollano tipo, owner, gruppo
   e modo. Le operazioni per nome (unlink, bind) sono sicure perché la
   directory, già verificata, è scrivibile solo dal servizio.
3. **Peer**: `getpeereid()` su `accept()` e di nuovo nel protocollo HTTP
   (`connection_made`), che inietta nello scope l'UID letto **su quella
   connessione**. Nessun UID configurato viene mai iniettato al posto di
   quello osservato.
"""

from __future__ import annotations

import os
import socket
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SOCKET_MODE = 0o660
DIR_MODE = 0o750
_SUN_PATH_MAX = 103  # macOS: sun_path 104 byte, NUL incluso


class UdsLayoutError(PermissionError):
    """Layout UDS non conforme al §2.1: il servizio non parte."""


@dataclass(frozen=True)
class PlaneSpec:
    plane: str            # "op" | "admin"
    socket_path: Path
    peer_uid: int         # UID ammesso su questo piano
    group_gid: int        # gruppo della directory (es. paios-broker / paios-supervisor)


def _fail(msg: str) -> None:
    raise UdsLayoutError(msg)


def check_trusted_ancestors(real_dir: Path, service_uid: int) -> None:
    """Ogni antenato (già risolto) è di root o del servizio e non scrivibile da altri.

    Eccezione: una directory di root con sticky bit (es. `/private/tmp`), dove
    nessuno può rinominare o rimuovere voci altrui.
    """
    for anc in real_dir.parents:
        st = os.lstat(anc)
        if not stat.S_ISDIR(st.st_mode):
            _fail(f"antenato non directory: {anc}")
        if st.st_uid not in (0, service_uid):
            _fail(f"antenato con owner non fidato ({st.st_uid}): {anc}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            if not (st.st_mode & stat.S_ISVTX and st.st_uid == 0):
                _fail(f"antenato scrivibile da altri: {anc} ({oct(stat.S_IMODE(st.st_mode))})")


def check_plane_dir(spec: PlaneSpec, service_uid: int) -> Path:
    """Verifica la directory del piano e restituisce il suo percorso reale."""
    sp = spec.socket_path
    if not sp.is_absolute():
        _fail(f"socket {spec.plane} non assoluto: {sp}")
    d = sp.parent
    try:
        lst = os.lstat(d)
    except FileNotFoundError:
        _fail(f"directory UDS mancante: {d}")
    if stat.S_ISLNK(lst.st_mode):
        _fail(f"directory UDS non può essere un symlink: {d}")
    if not stat.S_ISDIR(lst.st_mode):
        _fail(f"non è una directory: {d}")
    real = Path(os.path.realpath(d))
    st = os.lstat(real)
    if st.st_uid != service_uid:
        _fail(f"owner directory {spec.plane} inatteso ({st.st_uid} != {service_uid}): {real}")
    if st.st_gid != spec.group_gid:
        _fail(f"gruppo directory {spec.plane} inatteso ({st.st_gid} != {spec.group_gid}): {real}")
    if stat.S_IMODE(st.st_mode) != DIR_MODE:
        _fail(f"permessi directory {spec.plane} non sicuri ({oct(stat.S_IMODE(st.st_mode))} != 0o750): {real}")
    check_trusted_ancestors(real, service_uid)
    if len(str(real / sp.name).encode()) > _SUN_PATH_MAX:
        _fail(f"percorso socket troppo lungo per AF_UNIX: {real / sp.name}")
    return real


def validate_layout(
    op: PlaneSpec,
    admin: PlaneSpec,
    *,
    service_uid: int,
    strict_identities: bool,
) -> tuple[Path, Path]:
    """Tutte le precondizioni del §2.1 prima di qualsiasi bind. Restituisce le directory reali."""
    if op.plane != "op" or admin.plane != "admin":
        _fail("piani UDS non riconosciuti")
    if not op.socket_path.name or not admin.socket_path.name:
        _fail("nome del socket mancante")
    real_op = check_plane_dir(op, service_uid)
    real_admin = check_plane_dir(admin, service_uid)
    if real_op == real_admin:
        _fail("i due piani devono stare in directory distinte (§2.1)")
    if op.group_gid == admin.group_gid:
        _fail("i due piani devono avere gruppi distinti (§2.1)")
    if strict_identities:
        if op.peer_uid == admin.peer_uid:
            _fail("UID peer dei due piani identici: le identità di Broker e Supervisor devono essere distinte")
        if service_uid in (op.peer_uid, admin.peer_uid):
            _fail("un UID peer coincide con l'account del servizio")
    return real_op, real_admin


def _socket_is_stale(path: Path) -> bool:
    """`connect()` non bloccante: solo `ECONNREFUSED` prova che nessuno ascolta.

    Connessione accettata, in corso o coda piena → listener attivo. `ENOENT`
    → il file è sparito nel frattempo (nulla da rimuovere). Qualunque altro
    errore lascia lo stato indeterminato, e nel dubbio non si rimuove niente.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.setblocking(False)
    try:
        probe.connect(str(path))
    except ConnectionRefusedError:
        return True
    except FileNotFoundError:
        return False
    except (BlockingIOError, InterruptedError):
        _fail(f"socket preesistente con un listener attivo: {path}")
    except OSError as exc:
        _fail(f"stato del socket preesistente non determinabile ({exc.strerror}): {path}")
    finally:
        probe.close()
    _fail(f"socket preesistente con un listener attivo: {path}")
    return False  # pragma: no cover - _fail solleva sempre


def _prepare_socket_path(path: Path, service_uid: int, group_gid: int) -> None:
    """Un socket preesistente si rimuove solo se è nostro, del piano giusto e obsoleto (R2-03)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        _fail(f"percorso socket occupato da un file non socket: {path}")
    if st.st_uid != service_uid:
        _fail(f"socket preesistente di un altro owner ({st.st_uid}): {path}")
    if st.st_gid != group_gid:
        _fail(f"socket preesistente con gruppo inatteso ({st.st_gid} != {group_gid}): {path}")
    if stat.S_IMODE(st.st_mode) != SOCKET_MODE:
        _fail(f"socket preesistente con modo inatteso ({oct(stat.S_IMODE(st.st_mode))}): {path}")
    if _socket_is_stale(path):
        path.unlink()


def bind_plane_socket(
    spec: PlaneSpec,
    real_dir: Path,
    *,
    service_uid: int,
    sock: socket.socket | None = None,
) -> socket.socket:
    """Bind del socket del piano con verifica prima e dopo. Chiude e rimuove se il controllo fallisce."""
    path = real_dir / spec.socket_path.name
    _prepare_socket_path(path, service_uid, spec.group_gid)
    s = sock or socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # umask di processo: siamo all'avvio, prima di servire, nessun altro thread crea file
    old = os.umask(0o117)
    try:
        s.bind(str(path))
    except BaseException:
        s.close()
        raise
    finally:
        os.umask(old)
    try:
        st = os.lstat(path)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != service_uid:
            _fail(f"socket {spec.plane} dopo il bind non è del servizio: {path}")
        if st.st_gid != spec.group_gid:
            # Su Linux il gruppo segue l'egid del processo: lo impostiamo sul socket appena creato.
            os.chown(path, -1, spec.group_gid)
            st = os.lstat(path)
        if st.st_gid != spec.group_gid:
            _fail(f"gruppo del socket {spec.plane} inatteso ({st.st_gid} != {spec.group_gid})")
        if stat.S_IMODE(st.st_mode) != SOCKET_MODE:
            os.chmod(path, SOCKET_MODE)
            if stat.S_IMODE(os.lstat(path).st_mode) != SOCKET_MODE:
                _fail(f"modo del socket {spec.plane} inatteso")
        s.listen(128)
        s.setblocking(False)
    except BaseException:
        s.close()
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return s


# ── Peer per connessione nel protocollo HTTP ──────────────────

class _PeerScopeApp:
    """Inietta nello scope l'UID osservato su questa connessione (mai un valore configurato)."""

    def __init__(self, app: Any, peer_uid: int):
        self.app = app
        self.peer_uid = peer_uid

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "peer_uid": self.peer_uid}
        await self.app(scope, receive, send)


def make_peer_checked_protocol(*, expected_uid: int | None, plane: str, server_store: Any):
    """Classe di protocollo uvicorn (h11) con `getpeereid()` in `connection_made`."""
    from uvicorn.protocols.http.h11_impl import H11Protocol

    from wadachi.http_server import check_peer_uid_policy, get_peer_uid

    class PeerCheckedH11Protocol(H11Protocol):
        def connection_made(self, transport):  # type: ignore[override]
            super().connection_made(transport)
            try:
                sock = transport.get_extra_info("socket")
                uid = get_peer_uid(sock)
                check_peer_uid_policy(uid, expected_uid, plane=plane, server_store=server_store)
            except Exception:
                # Chiusura prima di leggere un solo byte di HTTP
                transport.abort()
                return
            self.app = _PeerScopeApp(self.app, uid)

    PeerCheckedH11Protocol.__name__ = f"PeerCheckedH11Protocol_{plane}"
    return PeerCheckedH11Protocol
