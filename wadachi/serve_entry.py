"""
serve_entry.py — normale entry point di `wadachi serve` (Server Mode v1.0-frozen).

Il CLI costruisce un `ServeConfig` e chiama `build_server()`: è lo stesso
percorso che i test esercitano, così le precondizioni di produzione (registro
tombstone esterno, gate di integrità, keyring protetti, identità dei due piani)
non dipendono dal ricordarsi di chiamare qualcosa a mano (W11-02, W11-08, W11-09).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


class ServeConfigError(RuntimeError):
    """Configurazione di `wadachi serve` rifiutata prima di toccare brain o socket."""


@dataclass
class ServeConfig:
    brain_dir: Path
    broker_keyring: Path | None
    sovereign_keyring: Path | None
    op_socket: str | None = None
    admin_socket: str | None = None
    op_uid: int | None = None
    admin_uid: int | None = None
    op_gid: int | None = None
    admin_gid: int | None = None
    service_uid: int | None = None
    tombstone_log: Path | None = None
    init_tombstone_log: bool = False
    dev_tcp: str | None = None
    dev_admin_tcp: str | None = None
    production: bool = False
    strict: bool = True


def _env_int(env: Mapping[str, str], key: str) -> int | None:
    raw = env.get(key)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ServeConfigError(f"{key} deve essere un intero") from exc


def config_from_args(args, env: Mapping[str, str] | None = None, *, default_brain: Path | None = None) -> ServeConfig:
    env = os.environ if env is None else env
    production = env.get("WADACHI_ENV", "").strip().lower() == "production"
    strict = True if production else (env.get("WADACHI_STRICT_BROKER", "1") != "0")
    brain = args.brain_dir or env.get("BRAIN_DIR") or (str(default_brain) if default_brain else None)
    if not brain:
        raise ServeConfigError("brain non indicato (--brain-dir o BRAIN_DIR)")
    tlog = getattr(args, "tombstone_log", None) or env.get("WADACHI_TOMBSTONE_LOG")

    def pick(attr: str, key: str) -> int | None:
        val = getattr(args, attr, None)
        return val if val is not None else _env_int(env, key)

    return ServeConfig(
        brain_dir=Path(brain),
        broker_keyring=Path(args.broker_keyring) if args.broker_keyring else None,
        sovereign_keyring=Path(args.sovereign_keyring) if args.sovereign_keyring else None,
        op_socket=args.op_socket,
        admin_socket=args.admin_socket,
        op_uid=pick("op_uid", "WADACHI_OP_UID"),
        admin_uid=pick("admin_uid", "WADACHI_ADMIN_UID"),
        op_gid=pick("op_gid", "WADACHI_OP_GID"),
        admin_gid=pick("admin_gid", "WADACHI_ADMIN_GID"),
        service_uid=pick("service_uid", "WADACHI_SERVICE_UID"),
        tombstone_log=Path(tlog) if tlog else None,
        init_tombstone_log=bool(getattr(args, "init_tombstone_log", False)),
        dev_tcp=args.dev_tcp,
        dev_admin_tcp=args.dev_admin_tcp,
        production=production,
        strict=strict,
    )


def validate_config(cfg: ServeConfig) -> None:
    """Precondizioni fail-closed verificate prima di aprire il brain."""
    if not cfg.broker_keyring or not cfg.sovereign_keyring:
        raise ServeConfigError("--broker-keyring e --sovereign-keyring sono obbligatori in Server Mode")
    if cfg.strict and cfg.tombstone_log is None:
        raise ServeConfigError(
            "WADACHI_TOMBSTONE_LOG (o --tombstone-log) obbligatorio: il registro tombstone "
            "vive fuori dal brain (§7.3, ADR 0002)"
        )
    if not (cfg.dev_tcp or cfg.dev_admin_tcp):
        # UDS: la verifica del peer è obbligatoria su entrambi i piani (§2.1.1)
        missing = [
            name for name, val in (
                ("--op-socket", cfg.op_socket), ("--admin-socket", cfg.admin_socket),
                ("--op-uid", cfg.op_uid), ("--admin-uid", cfg.admin_uid),
                ("--op-gid", cfg.op_gid), ("--admin-gid", cfg.admin_gid),
            ) if val is None
        ]
        if missing:
            raise ServeConfigError(f"Server Mode su UDS richiede: {', '.join(missing)} (§2.1)")
    if cfg.production:
        if cfg.dev_tcp or cfg.dev_admin_tcp:
            raise ServeConfigError("--dev-tcp vietato con WADACHI_ENV=production")
        missing = [
            name for name, val in (
                ("--op-socket", cfg.op_socket), ("--admin-socket", cfg.admin_socket),
                ("--op-uid", cfg.op_uid), ("--admin-uid", cfg.admin_uid),
                ("--op-gid", cfg.op_gid), ("--admin-gid", cfg.admin_gid),
            ) if val is None
        ]
        if missing:
            raise ServeConfigError(f"in produzione sono obbligatori: {', '.join(missing)} (§2.1)")


SERVE_LOCK_NAME = ".serve.lock"


class ServeLockError(ServeConfigError):
    """Un altro `wadachi serve` tiene già questo brain: un solo writer per brain (R2-03)."""


def acquire_serve_lock(brain_dir: Path) -> int:
    """`flock(LOCK_EX|LOCK_NB)` su `brain_dir/.serve.lock`; restituisce il descrittore.

    Va preso prima di qualunque apertura del brain (migrazioni, recovery del
    journal, gate): due processi non devono mai recuperare né scrivere lo
    stesso brain insieme. Il kernel rilascia il lock alla morte del processo,
    anche con `kill -9`, quindi un riavvio dopo un crash non resta bloccato.
    """
    import fcntl

    brain_dir.mkdir(parents=True, exist_ok=True)
    path = brain_dir / SERVE_LOCK_NAME
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise ServeLockError(f"impossibile aprire il lock del brain {path}: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise ServeLockError(
            f"un altro `wadachi serve` tiene già il brain {brain_dir} ({SERVE_LOCK_NAME}): "
            "avvio rifiutato, un solo writer per brain"
        ) from None
    except OSError as exc:
        os.close(fd)
        raise ServeLockError(f"lock del brain non acquisibile su {path}: {exc}") from exc
    return fd


def build_server(cfg: ServeConfig):
    """Costruisce store + contesto. Il gate di integrità gira dentro `ServerStore`.

    Ordine (R2-03): configurazione → lock del brain → store (migrazioni,
    recovery, gate) → keyring. Il lock resta nel `ServerContext` per tutta la
    vita del servizio.
    """
    from wadachi.auth import KeyringError, load_keyring_pair
    from wadachi.http_server import ServerContext
    from wadachi.server_store import ServerStore

    validate_config(cfg)
    lock_fd = acquire_serve_lock(cfg.brain_dir)
    try:
        sstore = ServerStore(
            cfg.brain_dir,
            strict_broker=cfg.strict,
            tombstone_log_path=cfg.tombstone_log,
            tombstone_log_init=cfg.init_tombstone_log,
        )
        try:
            bk, sk = load_keyring_pair(cfg.broker_keyring, cfg.sovereign_keyring, production=cfg.production)
        except KeyringError:
            sstore.force_emergency_stop_on_keyring_error()
            raise
        return ServerContext(
            sstore,
            broker_keyring=bk,
            sovereign_keyring=sk,
            broker_keyring_path=cfg.broker_keyring,
            sovereign_keyring_path=cfg.sovereign_keyring,
            allowed_op_uid=cfg.op_uid,
            allowed_admin_uid=cfg.admin_uid,
            production=cfg.production,
            serve_lock_fd=lock_fd,
        )
    except BaseException:
        os.close(lock_fd)
        raise


def serve_main(args, *, default_brain: Path | None = None) -> int:
    import asyncio
    import sys

    from wadachi.auth import KeyringError
    from wadachi.http_server import run_dual_server
    from wadachi.uds_layout import UdsLayoutError

    try:
        cfg = config_from_args(args, default_brain=default_brain)
        ctx = build_server(cfg)
    except (ServeConfigError, ValueError) as exc:
        print(f"  ✗ {exc}", file=sys.stderr)
        return 1
    except KeyringError as exc:
        print(f"  ✗ errore keyring (fail-closed EMERGENCY_STOP): {exc}", file=sys.stderr)
        return 1
    st = ctx.store.integrity_status()
    if not st["open"]:
        # Il servizio parte comunque (il piano admin serve all'intervento), ma il
        # piano operativo resta 503 finché il gate non si apre a un nuovo avvio.
        for reason in st["reasons"]:
            print(f"  ! gate di integrità chiuso: {reason}", file=sys.stderr)
    try:
        asyncio.run(
            run_dual_server(
                ctx,
                op_socket=cfg.op_socket,
                admin_socket=cfg.admin_socket,
                dev_tcp=cfg.dev_tcp,
                dev_admin_tcp=cfg.dev_admin_tcp,
                op_gid=cfg.op_gid,
                admin_gid=cfg.admin_gid,
                service_uid=cfg.service_uid,
                production=cfg.production,
            )
        )
    except UdsLayoutError as exc:
        # §2.1.2: layout o socket non conformi → il servizio non parte
        print(f"  ✗ {exc}", file=sys.stderr)
        return 1
    finally:
        ctx.close_serve_lock()
    return 0
