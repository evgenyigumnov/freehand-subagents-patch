"""Start and locate per-FreeHand-session supervisor daemons."""

from __future__ import annotations

import fcntl
import hashlib
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .ipc import IPCError, health_check, remove_stale_socket


DEFAULT_STARTUP_TIMEOUT_S = 10.0
DEFAULT_LOCK_TIMEOUT_S = 12.0
_DAEMON_CLEANUP_TIMEOUT_S = 3.0


class SupervisorServiceError(RuntimeError):
    """The supervisor service could not be located or started safely."""


@dataclass(frozen=True)
class ServiceHandle:
    session_path: Path
    service_key: str
    socket_path: Path


def _environment(environ: dict[str, str] | None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    result: dict[str, str] = {}
    for key, value in source.items():
        if isinstance(key, str) and isinstance(value, str):
            result[key] = value
    raw_home = result.get("FREEHAND_HOME") or str(Path.home() / ".freehand")
    home = Path(raw_home).expanduser().resolve()
    raw_session = (result.get("FREEHAND_SESSION") or "").strip()
    if not raw_session:
        raise SupervisorServiceError(
            "FREEHAND_SESSION is required; register this server with "
            "--env FREEHAND_SESSION='${FREEHAND_SESSION}'."
        )
    session = Path(raw_session).expanduser()
    if not session.is_absolute():
        session = home / "sessions" / session
    session = session.resolve()
    if not session.is_dir():
        raise SupervisorServiceError("FreeHand session directory does not exist: " + str(session))
    result["FREEHAND_HOME"] = str(home)
    result["FREEHAND_SESSION"] = str(session)
    return result


def _private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise SupervisorServiceError("Cannot create supervisor service directory: " + str(exc)) from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise SupervisorServiceError("Supervisor service directory must be a real directory owned by this user.")
    try:
        os.chmod(path, 0o700)
        info = path.lstat()
    except OSError as exc:
        raise SupervisorServiceError("Cannot secure supervisor service directory: " + str(exc)) from None
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise SupervisorServiceError("Supervisor service directory permissions must be 0700.")


def _paths(environ: dict[str, str]) -> ServiceHandle:
    home = Path(environ["FREEHAND_HOME"])
    session_path = Path(environ["FREEHAND_SESSION"])
    service_key = hashlib.sha256(os.fsencode(str(session_path))).hexdigest()[:24]
    service_dir = home / "subagents" / "svc" / service_key
    socket_path = service_dir / "s"
    if len(os.fsencode(str(socket_path))) >= 108:
        raise SupervisorServiceError(
            "Supervisor Unix socket path exceeds Linux's 107-byte limit; choose a shorter FREEHAND_HOME path."
        )
    _private_directory(home / "subagents")
    _private_directory(home / "subagents" / "svc")
    _private_directory(service_dir)
    return ServiceHandle(session_path=session_path, service_key=service_key, socket_path=socket_path)


def _validate_health(handle: ServiceHandle) -> dict[str, Any]:
    try:
        health = health_check(handle.socket_path, timeout_s=2.0)
    except (IPCError, OSError) as exc:
        raise SupervisorServiceError("Supervisor IPC health check failed: " + str(exc)) from None
    if health.get("service_key") != handle.service_key or health.get("session_path") != str(handle.session_path):
        raise SupervisorServiceError("Supervisor IPC socket belongs to a different FreeHand session.")
    return health


@contextmanager
def _startup_lock(lock_path: Path, timeout_s: float) -> Iterator[None]:
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            os.close(fd)
            raise SupervisorServiceError("Supervisor startup lock must be a regular file owned by this user.")
    except OSError as exc:
        raise SupervisorServiceError("Cannot open supervisor startup lock: " + str(exc)) from None
    deadline = time.monotonic() + timeout_s
    locked = False
    try:
        while time.monotonic() < deadline:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                time.sleep(0.025)
        if not locked:
            raise SupervisorServiceError("Timed out waiting for the supervisor startup lock.")
        yield
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _daemon_command() -> list[str]:
    source_root = Path(__file__).resolve().parents[2]
    launcher = (
        "import sys; sys.path.insert(0, " + repr(str(source_root)) + "); "
        "from freehand_subagent_patch.server.supervisor_daemon import main; "
        "raise SystemExit(main())"
    )
    return [sys.executable, "-c", launcher]


def _open_daemon_log(service_dir: Path) -> int:
    path = service_dir / "daemon.log"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            os.close(fd)
            raise SupervisorServiceError("Supervisor log must be a regular file owned by this user.")
        os.fchmod(fd, 0o600)
        return fd
    except SupervisorServiceError:
        raise
    except OSError as exc:
        raise SupervisorServiceError("Cannot open supervisor log: " + str(exc)) from None


def _reap_process(process: subprocess.Popen[bytes]) -> None:
    threading.Thread(target=process.wait, name="freehand-supervisor-reaper", daemon=True).start()


def _start_daemon(handle: ServiceHandle, environ: dict[str, str]) -> subprocess.Popen[bytes]:
    log_fd = _open_daemon_log(handle.socket_path.parent)
    try:
        with os.fdopen(log_fd, "ab", closefd=True) as log_stream:
            process = subprocess.Popen(
                _daemon_command(),
                cwd=str(handle.socket_path.parent),
                env=environ,
                stdin=subprocess.DEVNULL,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
            )
    except OSError as exc:
        raise SupervisorServiceError("Could not start supervisor daemon: " + str(exc)) from None
    return process


def _wait_for_daemon(handle: ServiceHandle, process: subprocess.Popen[bytes], deadline: float) -> bool:
    while time.monotonic() < deadline:
        try:
            _validate_health(handle)
            return True
        except SupervisorServiceError:
            if process.poll() is not None:
                return False
            time.sleep(0.05)
    return False


def _cleanup_failed_start(handle: ServiceHandle, process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=_DAEMON_CLEANUP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                process.wait(timeout=_DAEMON_CLEANUP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                pass
    if handle.socket_path.is_socket():
        try:
            remove_stale_socket(handle.socket_path, lock_held=True)
        except IPCError:
            pass


def ensure_service(environ: dict[str, str] | None = None, *, startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
                   lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S) -> ServiceHandle:
    """Return a healthy session daemon, starting one in a detached process session if needed."""
    if not (0 < startup_timeout_s < float("inf")):
        raise SupervisorServiceError("Supervisor startup timeout must be a positive finite number.")
    if not (0 < lock_timeout_s < float("inf")):
        raise SupervisorServiceError("Supervisor lock timeout must be a positive finite number.")
    env = _environment(environ)
    handle = _paths(env)
    lock_path = handle.socket_path.parent / "l"

    with _startup_lock(lock_path, lock_timeout_s):
        if handle.socket_path.exists() or handle.socket_path.is_socket():
            try:
                _validate_health(handle)
                return handle
            except SupervisorServiceError:
                try:
                    remove_stale_socket(handle.socket_path, lock_held=True)
                except IPCError as stale_exc:
                    raise SupervisorServiceError(
                        "An existing supervisor socket is active or cannot be recovered safely; "
                        "refusing to start a duplicate daemon: " + str(stale_exc)
                    ) from None

        process = _start_daemon(handle, env)
        ready = False
        try:
            ready = _wait_for_daemon(handle, process, time.monotonic() + startup_timeout_s)
            if not ready:
                raise SupervisorServiceError("Supervisor daemon did not become healthy before the startup timeout.")
            _reap_process(process)
            return handle
        finally:
            if not ready:
                _cleanup_failed_start(handle, process)
