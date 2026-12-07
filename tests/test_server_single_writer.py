"""R2-03: one writer per brain, decided before the store is opened.

Two real `wadachi serve` processes on real Unix sockets: the second one on the
same brain must exit with 1 without opening the database or touching the
first one's sockets; after `kill -9` of the first, a restart replaces the
stale sockets. Pre-existing sockets are replaced only when they are provably
stale (`ECONNREFUSED`) and carry the plane's group.

Honest limit: one account on the dev Mac, so "another process" is another
process of the same user, not of another account.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from server_test_helpers import KeyPair
from uds_fixtures import uds_root
from wadachi.serve_entry import ServeConfig, ServeConfigError, build_server
from wadachi.uds_layout import PlaneSpec, UdsLayoutError, bind_plane_socket, validate_layout

ME = os.geteuid()
REPO = Path(__file__).resolve().parent.parent


# ── helpers ───────────────────────────────────────────────────

def _keyrings(base: Path) -> tuple[Path, Path]:
    bk, sk = base / "broker.pub.jwks", base / "sovereign.pub.jwks"
    bk.write_text(json.dumps(KeyPair("broker-r203").jwks()), encoding="utf-8")
    sk.write_text(json.dumps(KeyPair("sovereign-r203").jwks()), encoding="utf-8")
    return bk, sk


def _serve(brain: Path, root: Path, g_op: int, g_ad: int, keys: tuple[Path, Path], tlog: Path,
           *, init: bool) -> subprocess.Popen:
    cmd = [
        sys.executable, "-m", "wadachi.cli", "serve",
        "--brain-dir", str(brain),
        "--op-socket", str(root / "op" / "op.sock"),
        "--admin-socket", str(root / "admin" / "admin.sock"),
        "--broker-keyring", str(keys[0]), "--sovereign-keyring", str(keys[1]),
        "--op-uid", str(ME), "--admin-uid", str(ME),
        "--op-gid", str(g_op), "--admin-gid", str(g_ad),
        "--tombstone-log", str(tlog),
    ]
    if init:
        cmd.append("--init-tombstone-log")
    env = dict(os.environ)
    env["WADACHI_ENV"] = "development"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO), env.get("PYTHONPATH", "")]))
    return subprocess.Popen(cmd, env=env, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)


def _health(sock: Path) -> httpx.Response:
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), timeout=5) as c:
        return c.get("http://wadachi/v1/health")


def _wait_healthy(proc: subprocess.Popen, sock: Path, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"serve exited early with {proc.returncode}: {err[-2000:]}")
        try:
            if _health(sock).status_code == 200:
                return
        except (httpx.TransportError, OSError):
            pass
        time.sleep(0.2)
    pytest.fail("serve did not answer /v1/health in time")


def _wait_exit(proc: subprocess.Popen, timeout: float = 60.0) -> tuple[int | None, str]:
    """Exit code and stderr; None if it was still running (then it is killed)."""
    try:
        _out, err = proc.communicate(timeout=timeout)
        return proc.returncode, err
    except subprocess.TimeoutExpired:
        proc.kill()
        _out, err = proc.communicate()
        return None, err


@pytest.fixture()
def procs():
    started: list[subprocess.Popen] = []
    yield started
    for p in started:
        if p.poll() is None:
            p.kill()
        p.communicate()


# ── 1. lock before the store ─────────────────────────────────

def test_build_server_refuses_locked_brain_before_opening_db(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    keys = _keyrings(tmp_path)
    cfg = ServeConfig(
        brain_dir=brain, broker_keyring=keys[0], sovereign_keyring=keys[1],
        dev_tcp="127.0.0.1:1", tombstone_log=tmp_path / "svc" / "t.jsonl", init_tombstone_log=True,
    )
    # Another open file description holds the lock (flock is per description)
    holder = os.open(brain / ".serve.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ServeConfigError, match="serve.lock"):
            build_server(cfg)
        # Nothing of the store was created: no DB, no migrations, no staging, no tombstone log
        assert sorted(p.name for p in brain.iterdir()) == [".serve.lock"]
        assert not (tmp_path / "svc").exists()
    finally:
        os.close(holder)

    # Once released, the same config starts and keeps the lock for its lifetime
    ctx = build_server(cfg)
    try:
        probe = os.open(brain / ".serve.lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
    finally:
        ctx.close_serve_lock()


# ── 2. real processes on real sockets ─────────────────────────

def test_two_serves_same_brain_second_exits_and_kill9_restart(tmp_path, procs):
    keys = _keyrings(tmp_path)
    brain = tmp_path / "brain"
    tlog = tmp_path / "svc" / "tombstones.jsonl"
    with uds_root("wr3-") as (root, g_op, g_ad):
        op_sock, ad_sock = root / "op" / "op.sock", root / "admin" / "admin.sock"

        first = _serve(brain, root, g_op, g_ad, keys, tlog, init=True)
        procs.append(first)
        _wait_healthy(first, op_sock)
        inodes = (os.lstat(op_sock).st_ino, os.lstat(ad_sock).st_ino)

        # Same brain, same sockets: refused on the lock, sockets untouched
        second = _serve(brain, root, g_op, g_ad, keys, tlog, init=False)
        procs.append(second)
        code, err = _wait_exit(second, timeout=60)
        assert code == 1, f"second serve on the same brain must exit 1, got {code}: {err[-2000:]}"
        assert ".serve.lock" in err
        assert (os.lstat(op_sock).st_ino, os.lstat(ad_sock).st_ino) == inodes
        assert _health(op_sock).status_code == 200
        assert _health(ad_sock).status_code == 200

        # Crash: the kernel drops the lock, the sockets stay behind as stale files
        first.send_signal(signal.SIGKILL)
        first.wait(timeout=10)
        assert stat.S_ISSOCK(os.lstat(op_sock).st_mode)

        third = _serve(brain, root, g_op, g_ad, keys, tlog, init=False)
        procs.append(third)
        _wait_healthy(third, op_sock)
        assert os.lstat(op_sock).st_ino != inodes[0]
        assert _health(ad_sock).status_code == 200


def test_serve_on_other_brain_refuses_live_sockets(tmp_path, procs):
    keys = _keyrings(tmp_path)
    with uds_root("wr3-") as (root, g_op, g_ad):
        op_sock = root / "op" / "op.sock"
        first = _serve(tmp_path / "brain-a", root, g_op, g_ad, keys, tmp_path / "a" / "t.jsonl", init=True)
        procs.append(first)
        _wait_healthy(first, op_sock)
        ino = os.lstat(op_sock).st_ino

        # Different brain (no lock conflict) but the same socket paths: a live listener is never unlinked
        other = _serve(tmp_path / "brain-b", root, g_op, g_ad, keys, tmp_path / "b" / "t.jsonl", init=True)
        procs.append(other)
        code, err = _wait_exit(other, timeout=60)
        assert code == 1, f"serve on live sockets must exit 1, got {code}: {err[-2000:]}"
        assert "attivo" in err
        assert os.lstat(op_sock).st_ino == ino
        assert _health(op_sock).status_code == 200


# ── 3. pre-existing socket rules ─────────────────────────────

def _op_spec(root: Path, g_op: int, g_ad: int) -> tuple[PlaneSpec, Path]:
    op = PlaneSpec("op", root / "op" / "op.sock", ME, g_op)
    ad = PlaneSpec("admin", root / "admin" / "admin.sock", ME, g_ad)
    real_op, _ = validate_layout(op, ad, service_uid=ME, strict_identities=False)
    return op, real_op


def test_preexisting_socket_with_wrong_group_is_refused():
    with uds_root("wr3-") as (root, g_op, g_ad):
        op, real_op = _op_spec(root, g_op, g_ad)
        target = real_op / "op.sock"
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(target))
        stale.close()
        os.chmod(target, 0o660)
        os.chown(target, -1, g_ad)  # stale, ours, 0660, but the other plane's group
        ino = os.lstat(target).st_ino
        with pytest.raises(UdsLayoutError, match="gruppo"):
            bind_plane_socket(op, real_op, service_uid=ME)
        assert os.lstat(target).st_ino == ino


_LISTENER = r"""
import os, socket, sys, time
p, gid = sys.argv[1], int(sys.argv[2])
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.bind(p); os.chmod(p, 0o660); os.chown(p, -1, gid); s.listen(8)
print("ready", flush=True)
while True:
    c, _ = s.accept()
    try:
        c.sendall(b"alive")
    except OSError:
        pass  # the probe already hung up
    c.close()
"""


def test_live_listener_of_another_process_is_never_unlinked():
    with uds_root("wr3-") as (root, g_op, g_ad):
        op, real_op = _op_spec(root, g_op, g_ad)
        target = real_op / "op.sock"
        lst = subprocess.Popen([sys.executable, "-c", _LISTENER, str(target), str(g_op)],
                               stdout=subprocess.PIPE, text=True)
        try:
            assert lst.stdout.readline().strip() == "ready"
            ino = os.lstat(target).st_ino
            with pytest.raises(UdsLayoutError, match="attivo"):
                bind_plane_socket(op, real_op, service_uid=ME)
            assert os.lstat(target).st_ino == ino
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(5)
            try:
                c.connect(str(target))
                assert c.recv(16) == b"alive"
            finally:
                c.close()
        finally:
            lst.kill()
            lst.wait()
