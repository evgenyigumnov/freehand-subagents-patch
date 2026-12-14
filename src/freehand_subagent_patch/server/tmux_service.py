"""Start and locate per-FreeHand-session supervisor daemons in a private tmux server."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .ipc import IPCError, health_check, remove_stale_socket


TMUX_SERVER_NAME = "freehand-subagents-supervisor"
MIN_TMUX_VERSION = (2, 6)
DEFAULT_STARTUP_TIMEOUT_S = 10.0
DEFAULT_LOCK_TIMEOUT_S = 12.0
_TMUX_COMMAND_TIMEOUT_S = 3.0
_VERSION_RE = re.compile(r"\btmux\s+(\d+)\.(\d+)")


class TmuxServiceError(RuntimeError):
    """The supervisor service could not be located or started safely."""


@dataclass(frozen=True)
class ServiceHandle:
    session_path: Path
    service_key: str
    socket_path: Path
    tmux_server_name: str
    tmux_session_name: str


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
        raise TmuxServiceError(
            "FREEHAND_SESSION is required; register this server with "
            "--env FREEHAND_SESSION='${FREEHAND_SESSION}'."
        )
    session = Path(raw_session).expanduser()
    if not session.is_absolute():
        session = home / "sessions" / session
    session = session.resolve()
    if not session.is_dir():
        raise TmuxServiceError("FreeHand session directory does not exist: " + str(session))
    result["FREEHAND_HOME"] = str(home)
    result["FREEHAND_SESSION"] = str(session)
    return result


def _private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise TmuxServiceError("Cannot create supervisor service directory: " + str(exc)) from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise TmuxServiceError("Supervisor service directory must be a real directory owned by this user.")
    try:
        os.chmod(path, 0o700)
        info = path.lstat()
    except OSError as exc:
        raise TmuxServiceError("Cannot secure supervisor service directory: " + str(exc)) from None
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise TmuxServiceError("Supervisor service directory permissions must be 0700.")


def _paths(environ: dict[str, str]) -> ServiceHandle:
    home = Path(environ["FREEHAND_HOME"])
    session_path = Path(environ["FREEHAND_SESSION"])
    service_key = hashlib.sha256(os.fsencode(str(session_path))).hexdigest()[:24]
    service_dir = home / "subagents" / "svc" / service_key
    socket_path = service_dir / "s"
    if len(os.fsencode(str(socket_path))) >= 108:
        raise TmuxServiceError(
            "Supervisor Unix socket path exceeds Linux's 107-byte limit; choose a shorter FREEHAND_HOME path."
        )
    _private_directory(home / "subagents")
    _private_directory(home / "subagents" / "svc")
    _private_directory(service_dir)
    return ServiceHandle(
        session_path=session_path,
        service_key=service_key,
        socket_path=socket_path,
        tmux_server_name=TMUX_SERVER_NAME,
        tmux_session_name="fhsa-" + service_key,
    )


def _tmux_environment(environ: dict[str, str]) -> dict[str, str]:
    """Keep provider credentials and arbitrary caller variables out of tmux."""
    values = {
        "PATH": environ.get("PATH") or os.defpath,
        "HOME": environ.get("HOME") or str(Path.home()),
        "TMUX_TMPDIR": environ.get("TMUX_TMPDIR") or "/tmp",
    }
    for key in ("USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL", "LC_CTYPE"):
        value = environ.get(key)
        if value:
            values[key] = value
    values.pop("TMUX", None)
    return values


def _tmux_executable(environ: dict[str, str], command_env: dict[str, str]) -> str:
    executable = shutil.which("tmux", path=environ.get("PATH"))
    if not executable:
        raise TmuxServiceError("tmux is required to run the supervisor service (minimum supported version: 2.6).")
    try:
        completed = subprocess.run([executable, "-V"], env=command_env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, timeout=_TMUX_COMMAND_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TmuxServiceError("Could not check the installed tmux version: " + str(exc)) from None
    match = _VERSION_RE.search(completed.stdout or "")
    if completed.returncode != 0 or not match:
        raise TmuxServiceError("Could not determine the installed tmux version; tmux 2.6 or newer is required.")
    version = (int(match.group(1)), int(match.group(2)))
    if version < MIN_TMUX_VERSION:
        raise TmuxServiceError(
            "tmux 2.6 or newer is required; found " + match.group(1) + "." + match.group(2) + "."
        )
    return executable


def _tmux_run(executable: str, server_name: str, arguments: list[str], command_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    argv = [executable, "-f", "/dev/null", "-L", server_name, *arguments]
    try:
        return subprocess.run(argv, env=command_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=_TMUX_COMMAND_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise TmuxServiceError("tmux command timed out while managing the supervisor service.") from None
    except OSError as exc:
        raise TmuxServiceError("Could not run tmux: " + str(exc)) from None


def _session_exists(executable: str, handle: ServiceHandle, command_env: dict[str, str]) -> bool:
    result = _tmux_run(executable, handle.tmux_server_name,
                       ["has-session", "-t", handle.tmux_session_name], command_env)
    return result.returncode == 0


def _validate_health(handle: ServiceHandle) -> dict[str, Any]:
    try:
        health = health_check(handle.socket_path, timeout_s=2.0)
    except IPCError as exc:
        raise TmuxServiceError("Supervisor IPC health check failed: " + str(exc)) from None
    if health.get("service_key") != handle.service_key or health.get("session_path") != str(handle.session_path):
        raise TmuxServiceError("Supervisor IPC socket belongs to a different FreeHand session.")
    return health


@contextmanager
def _startup_lock(lock_path: Path, timeout_s: float) -> Iterator[None]:
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            os.close(fd)
            raise TmuxServiceError("Supervisor startup lock must be a regular file owned by this user.")
    except OSError as exc:
        raise TmuxServiceError("Cannot open supervisor startup lock: " + str(exc)) from None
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
            raise TmuxServiceError("Timed out waiting for the supervisor startup lock.")
        yield
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_bootstrap(service_dir: Path, environ: dict[str, str]) -> Path:
    try:
        fd, raw_path = tempfile.mkstemp(prefix="bootstrap-", dir=str(service_dir))
        os.fchmod(fd, 0o600)
        path = Path(raw_path)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(environ, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        return path
    except OSError as exc:
        raise TmuxServiceError("Cannot create the private supervisor environment bootstrap: " + str(exc)) from None


def _daemon_command(bootstrap_path: Path) -> list[str]:
    source_root = Path(__file__).resolve().parents[2]
    launcher = (
        "import sys; sys.path.insert(0, " + repr(str(source_root)) + "); "
        "from freehand_subagent_patch.server.supervisor_daemon import main; "
        "raise SystemExit(main())"
    )
    return [sys.executable, "-c", launcher, "--bootstrap-file", str(bootstrap_path)]


def _wait_for_daemon(executable: str, handle: ServiceHandle, command_env: dict[str, str],
                     deadline: float) -> bool:
    while time.monotonic() < deadline:
        try:
            _validate_health(handle)
            return True
        except TmuxServiceError:
            if not _session_exists(executable, handle, command_env):
                return False
            time.sleep(0.05)
    return False


def _cleanup_failed_start(executable: str, handle: ServiceHandle, command_env: dict[str, str],
                          timeout_s: float = 3.0) -> None:
    if _session_exists(executable, handle, command_env):
        _tmux_run(executable, handle.tmux_server_name,
                  ["kill-session", "-t", handle.tmux_session_name], command_env)
        deadline = time.monotonic() + timeout_s
        while _session_exists(executable, handle, command_env) and time.monotonic() < deadline:
            time.sleep(0.05)
    if handle.socket_path.exists():
        try:
            remove_stale_socket(handle.socket_path, lock_held=True)
        except IPCError:
            pass


def ensure_service(environ: dict[str, str] | None = None, *, startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
                   lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S) -> ServiceHandle:
    """Return a healthy session daemon, starting one in detached tmux if needed."""
    if not (0 < startup_timeout_s < float("inf")):
        raise TmuxServiceError("Supervisor startup timeout must be a positive finite number.")
    if not (0 < lock_timeout_s < float("inf")):
        raise TmuxServiceError("Supervisor lock timeout must be a positive finite number.")
    env = _environment(environ)
    handle = _paths(env)
    command_env = _tmux_environment(env)
    executable = _tmux_executable(env, command_env)
    lock_path = handle.socket_path.parent / "l"

    with _startup_lock(lock_path, lock_timeout_s):
        if handle.socket_path.exists() or handle.socket_path.is_socket():
            try:
                _validate_health(handle)
                return handle
            except TmuxServiceError as exc:
                if _session_exists(executable, handle, command_env):
                    raise TmuxServiceError(
                        "A tmux supervisor session exists but its IPC health check failed; "
                        "refusing to start a duplicate daemon: " + str(exc)
                    ) from None
                if handle.socket_path.exists():
                    try:
                        remove_stale_socket(handle.socket_path, lock_held=True)
                    except IPCError as stale_exc:
                        raise TmuxServiceError("Cannot safely recover stale supervisor socket: " + str(stale_exc)) from None

        if _session_exists(executable, handle, command_env):
            raise TmuxServiceError(
                "A tmux supervisor session exists without a healthy IPC socket; refusing to start a duplicate daemon."
            )

        bootstrap_path = _write_bootstrap(handle.socket_path.parent, env)
        started = False
        ready = False
        try:
            daemon_command = shlex.join(_daemon_command(bootstrap_path))
            result = _tmux_run(executable, handle.tmux_server_name, [
                "new-session", "-d", "-s", handle.tmux_session_name, "-c", str(handle.socket_path.parent),
                daemon_command,
            ], command_env)
            if result.returncode != 0:
                detail = (result.stderr or "").strip()
                raise TmuxServiceError(
                    "tmux could not start the supervisor session (exit code " + str(result.returncode) + ")"
                    + (": " + detail if detail else ".")
                )
            started = True
            ready = _wait_for_daemon(executable, handle, command_env, time.monotonic() + startup_timeout_s)
            if not ready:
                raise TmuxServiceError("Supervisor daemon did not become healthy before the startup timeout.")
            return handle
        finally:
            if started and not ready:
                _cleanup_failed_start(executable, handle, command_env)
            try:
                bootstrap_path.unlink()
            except FileNotFoundError:
                pass
