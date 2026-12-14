"""Run one FreeHand-session supervisor inside a detached tmux session."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .ipc import IPCServer
from .supervisor import AgentSupervisor, SupervisorError
from .tmux_service import ServiceHandle, TmuxServiceError, _environment, _paths


DEFAULT_IDLE_GRACE_S = 60.0
_IDLE_CHECK_INTERVAL_S = 0.1


def _read_bootstrap(path: Path) -> dict[str, str]:
    try:
        info = path.lstat()
        parent_info = path.parent.lstat()
    except OSError as exc:
        raise TmuxServiceError("Cannot inspect the private supervisor bootstrap file: " + str(exc)) from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise TmuxServiceError("Supervisor bootstrap must be a regular file owned by this user with mode 0600.")
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise TmuxServiceError("Supervisor bootstrap directory must be owned by this user with mode 0700.")
    try:
        payload = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TmuxServiceError("Cannot read the private supervisor bootstrap file: " + str(exc)) from None
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
    try:
        value = json.loads(payload)
    except (TypeError, ValueError):
        raise TmuxServiceError("Supervisor bootstrap file contains invalid JSON.") from None
    if not isinstance(value, dict) or not all(isinstance(key, str) and isinstance(item, str)
                                             for key, item in value.items()):
        raise TmuxServiceError("Supervisor bootstrap must contain a string environment mapping.")
    return value


def _idle_grace(environ: dict[str, str]) -> float:
    raw = environ.get("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S")
    if raw is None:
        return DEFAULT_IDLE_GRACE_S
    try:
        result = float(raw)
    except (TypeError, ValueError):
        raise TmuxServiceError("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S must be a non-negative finite number.") from None
    if not math.isfinite(result) or result < 0:
        raise TmuxServiceError("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S must be a non-negative finite number.")
    return result


def _service_handle(environ: dict[str, str]) -> ServiceHandle:
    normalized = _environment(environ)
    handle = _paths(normalized)
    if handle.session_path != Path(environ["FREEHAND_SESSION"]).resolve():
        raise TmuxServiceError("Supervisor bootstrap session path did not resolve consistently.")
    return handle


def _dispatch(supervisor: AgentSupervisor, name: str, arguments: dict[str, Any]) -> Any:
    # Keep one source of truth for MCP tool schemas and argument validation.
    from .protocol import _dispatch_tool

    return _dispatch_tool(supervisor, name, arguments)


def run_daemon(bootstrap_file: Path) -> int:
    """Load the private environment and supervise requests until idle or signalled."""
    environment = _read_bootstrap(bootstrap_file)
    normalized = _environment(environment)
    os.environ.clear()
    os.environ.update(normalized)

    handle = _service_handle(normalized)
    grace_s = _idle_grace(normalized)
    supervisor = AgentSupervisor(environ=normalized)
    if supervisor.current_session != handle.session_path:
        raise TmuxServiceError("Supervisor session identity did not match its service socket.")

    stop_event = threading.Event()
    prior_handlers: dict[int, Any] = {}

    def request_shutdown(signum: int, _frame: Any) -> None:
        stop_event.set()

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        prior_handlers[signum] = signal.signal(signum, request_shutdown)

    server = IPCServer(
        handle.socket_path,
        lambda name, arguments: _dispatch(supervisor, name, arguments),
        health_info={
            "ok": True,
            "service_key": handle.service_key,
            "session_path": str(handle.session_path),
            "tree_owner_id": supervisor.tree_owner_id,
            "pid": os.getpid(),
            "started_at": time.time(),
        },
    )
    last_active = time.monotonic()
    try:
        server.start()
        while not stop_event.is_set():
            now = time.monotonic()
            try:
                owns_work = supervisor.has_owned_active_agents()
            except Exception:  # noqa: BLE001
                owns_work = True
            if owns_work:
                last_active = now
            elif now - last_active >= grace_s:
                break
            stop_event.wait(_IDLE_CHECK_INTERVAL_S)
    finally:
        try:
            supervisor.shutdown()
        finally:
            server.close()
            for signum, previous in prior_handlers.items():
                signal.signal(signum, previous)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="freehand-subagents-supervisor")
    parser.add_argument("--bootstrap-file", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        return run_daemon(args.bootstrap_file)
    except (SupervisorError, TmuxServiceError, OSError, ValueError) as exc:
        # Exception messages contain configuration diagnostics, never the bootstrap contents.
        print("freehand-subagents-supervisor: " + str(exc), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
