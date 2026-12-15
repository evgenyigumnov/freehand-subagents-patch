"""Run one FreeHand-session supervisor in a detached process session."""

from __future__ import annotations

import math
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .ipc import IPCServer
from .supervisor import AgentSupervisor, SupervisorError
from .supervisor_service import ServiceHandle, SupervisorServiceError, _environment, _paths


DEFAULT_IDLE_GRACE_S = 60.0
_IDLE_CHECK_INTERVAL_S = 0.1


def _idle_grace(environ: dict[str, str]) -> float:
    raw = environ.get("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S")
    if raw is None:
        return DEFAULT_IDLE_GRACE_S
    try:
        result = float(raw)
    except (TypeError, ValueError):
        raise SupervisorServiceError("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S must be a non-negative finite number.") from None
    if not math.isfinite(result) or result < 0:
        raise SupervisorServiceError("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S must be a non-negative finite number.")
    return result


def _service_handle(environ: dict[str, str]) -> ServiceHandle:
    normalized = _environment(environ)
    handle = _paths(normalized)
    if handle.session_path != Path(environ["FREEHAND_SESSION"]).resolve():
        raise SupervisorServiceError("Supervisor session path did not resolve consistently.")
    return handle


def _dispatch(supervisor: AgentSupervisor, name: str, arguments: dict[str, Any]) -> Any:
    # Keep one source of truth for MCP tool schemas and argument validation.
    from .protocol import _dispatch_tool

    return _dispatch_tool(supervisor, name, arguments)


def run_daemon(environ: dict[str, str] | None = None) -> int:
    """Supervise requests until idle or signalled."""
    normalized = _environment(os.environ if environ is None else environ)
    os.environ.clear()
    os.environ.update(normalized)

    handle = _service_handle(normalized)
    grace_s = _idle_grace(normalized)
    supervisor = AgentSupervisor(environ=normalized)
    if supervisor.current_session != handle.session_path:
        raise SupervisorServiceError("Supervisor session identity did not match its service socket.")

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


def main() -> int:
    try:
        return run_daemon()
    except (SupervisorError, SupervisorServiceError, OSError, ValueError) as exc:
        print("freehand-subagents-supervisor: " + str(exc), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
