"""Minimal JSON-lines MCP server for FreeHand agent supervision."""

from __future__ import annotations

import json
import signal
import sys
from typing import Any

from .ipc import IPCError, call_tool
from .supervisor import AgentSupervisor, SupervisorError
from .supervisor_service import SupervisorServiceError, ensure_service


PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "freehand-subagents", "version": "0.1.0"}

TOOLS = [
    {
        "name": "spawn_agent",
        "description": ("Start a child FreeHand session for a non-empty task. Pass a complete JSON object on stdin. "
                        "For a Bash call, use a quoted here-document in this form:\n"
                        "```bash\n"
                        "freehand mcp call subagents spawn_agent - <<'JSON'\n"
                        "{\"task\":\"Implement the HTTP server.\",\"workdir\":\"/path/to/project/server\","
                        "\"fork_context\":true}\n"
                        "JSON\n```. The `-` argument reads JSON from stdin; it does not convert plain text. "
                        "Include all arguments in the object, use JSON booleans (`true` or `false`), and encode "
                        "task line breaks as `\\n`. Do not construct this JSON with a Python command."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The task for the child agent."},
                "agent": {"type": "string", "description": "Optional name of a global or project agent definition."},
                "workdir": {"type": "string",
                            "description": "Optional absolute working directory; created if it does not exist."},
                "model": {"type": "string", "description": "Optional model override."},
                "reasoning_effort": {"type": "string", "description": "Optional reasoning effort override."},
                "max_concurrent": {"type": "integer", "minimum": 1,
                                    "description": "Optional tree-wide concurrency budget override."},
                "fork_context": {"type": "boolean",
                                 "description": "Copy the selected FreeHand parent session transcript."},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_message",
        "description": "Queue a follow-up for a child; if a turn is active it runs after that turn finishes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["agent_id", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wait_agent",
        "description": ("Wait once for up to 10 seconds by default (30 seconds maximum) for a child task or queued "
                        "follow-up. If the wait times out, call `get_agent_activity` before deciding whether to "
                        "stop the child. Do not poll in a Bash loop; return the current status and let the "
                        "orchestrator decide whether to request a checkpoint, wait later, or explicitly stop it."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "timeout_s": {"type": "number", "minimum": 0,
                              "description": "Optional wait duration in seconds; defaults to 10 and is capped at 30."},
            },
            "required": ["agent_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_agent_activity",
        "description": ("Read a bounded snapshot of a child’s recent visible activity. Use this after a "
                        "`wait_agent` timeout and before deciding whether to `stop_agent`. This is observation "
                        "only: it does not change or stop the child. It excludes private reasoning and complete "
                        "tool outputs; pass `after_seq` from a previous response to continue from its cursor."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "The child identifier returned by spawn_agent."},
                "after_seq": {"type": "integer", "minimum": 0,
                              "description": "Optional cursor; return only events with a larger sequence."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20,
                          "description": "Maximum events to return; defaults to the latest 20."},
            },
            "required": ["agent_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stop_agent",
        "description": "Stop a child FreeHand process group.",
        "inputSchema": {
            "type": "object",
            "properties": {"agent_id": {"type": "string"}},
            "required": ["agent_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_agents",
        "description": ("List child FreeHand sessions owned by the current root session. For a terminal status check, "
                        "run `freehand mcp call subagents list_agents` as a standalone command; it takes no arguments. "
                        "Do not wrap repeated checks in a long Bash polling loop; use one bounded `wait_agent` call "
                        "when you need to wait."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]

_LAST_SIGNAL: int | None = None


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(value: Any, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "isError": is_error}


_TOOL_ARGUMENTS = {
    "spawn_agent": {"task", "agent", "workdir", "model", "reasoning_effort", "max_concurrent", "fork_context"},
    "send_message": {"agent_id", "message"},
    "wait_agent": {"agent_id", "timeout_s"},
    "get_agent_activity": {"agent_id", "after_seq", "limit"},
    "stop_agent": {"agent_id"},
    "list_agents": set(),
}


def _validate_tool(name: Any, arguments: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(name, str) or not name:
        raise SupervisorError("tool name must be a non-empty string.")
    if not isinstance(arguments, dict):
        raise SupervisorError("arguments must be a JSON object.")
    if name not in _TOOL_ARGUMENTS:
        raise SupervisorError("unknown MCP tool.")
    extra = set(arguments) - _TOOL_ARGUMENTS[name]
    if extra:
        raise SupervisorError("unexpected argument: " + sorted(extra)[0])
    return name, arguments


def _dispatch_tool(supervisor: AgentSupervisor, name: Any, arguments: Any) -> dict[str, Any]:
    name, arguments = _validate_tool(name, arguments)
    if name == "spawn_agent":
        return supervisor.spawn(
            arguments.get("task"), arguments.get("workdir"), agent=arguments.get("agent"),
            model=arguments.get("model"), reasoning_effort=arguments.get("reasoning_effort"),
            max_concurrent=arguments.get("max_concurrent"), fork_context=arguments.get("fork_context", False),
        )
    if name == "send_message":
        return supervisor.send_message(arguments.get("agent_id"), arguments.get("message"))
    if name == "wait_agent":
        return supervisor.wait(arguments.get("agent_id"), arguments.get("timeout_s"))
    if name == "get_agent_activity":
        return supervisor.get_agent_activity(arguments.get("agent_id"), arguments.get("after_seq"),
                                              arguments.get("limit"))
    if name == "stop_agent":
        return supervisor.stop(arguments.get("agent_id"))
    return supervisor.list_agents()


def _handle(request: Any) -> dict[str, Any] | None:
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return _rpc_error(request.get("id") if isinstance(request, dict) else None, -32600, "Invalid Request")
    has_id = "id" in request
    request_id = request.get("id")
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int, float, type(None))):
        return _rpc_error(None, -32600, "Invalid Request id") if has_id else None
    method = request["method"]
    params = request.get("params") or {}
    if not isinstance(params, dict):
        if has_id:
            return _rpc_error(request_id, -32602, "Invalid params")
        return None
    if method == "notifications/initialized" or method.startswith("notifications/"):
        return None
    if not has_id:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            name, arguments = _validate_tool(params.get("name"), params.get("arguments", {}))
            service = ensure_service()
            result = call_tool(service.socket_path, name, arguments)
            return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result(result)}
        except (SupervisorError, IPCError, SupervisorServiceError) as exc:
            return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result(str(exc), is_error=True)}
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result("server error: " + str(exc), is_error=True)}
    return _rpc_error(request_id, -32601, "Method not found")


def _write(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _signal_exit(signum: int, _frame: Any) -> None:
    global _LAST_SIGNAL
    _LAST_SIGNAL = signum
    raise KeyboardInterrupt("signal " + str(signum))


def main() -> int:
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _signal_exit)
    try:
        for raw in sys.stdin.buffer:
            try:
                request = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                _write(_rpc_error(None, -32700, "Parse error"))
                continue
            response = _handle(request)
            if response is not None:
                _write(response)
        return 0
    except KeyboardInterrupt:
        return 128 + (_LAST_SIGNAL or signal.SIGINT)


if __name__ == "__main__":
    raise SystemExit(main())
