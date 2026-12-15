"""Bounded local RPC contract plus an end-to-end daemon startup scenario."""

import json
import os
import socket
import stat
import threading
import time
from pathlib import Path

import pytest

from freehand_subagent_patch.server.ipc import (
    IPCError,
    IPCRemoteError,
    IPCServer,
    IPCTimeoutError,
    call_tool,
    health_check,
    remove_stale_socket,
)
from test_server_protocol import _eventually


def _raw_exchange(path, payload, *, timeout=1.0):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(str(path))
    client.sendall(payload)
    response = bytearray()
    while b"\n" not in response:
        chunk = client.recv(4096)
        if not chunk:
            break
        response.extend(chunk)
    client.close()
    if not response:
        return None
    return json.loads(response.split(b"\n", 1)[0].decode("utf-8"))


@pytest.fixture
def ipc_server(tmp_path):
    path = tmp_path / "private" / "supervisor.sock"
    gates = {"wait": threading.Event(), "entered": threading.Event()}

    def dispatch(name, arguments):
        if name == "list_agents":
            return {"agents": []}
        if name == "get_agent_activity":
            return {"agent_id": arguments["agent_id"], "status": "running", "events": []}
        if name == "wait_agent":
            if arguments.get("agent_id") == "slow":
                time.sleep(0.25)
            else:
                gates["entered"].set()
                gates["wait"].wait(2)
            return {"status": "running"}
        if name == "stop_agent":
            return {"status": "stopped", "agent_id": arguments["agent_id"]}
        raise ValueError("unknown MCP tool.")

    server = IPCServer(path, dispatch, timeout_s=0.15, max_workers=4)
    server.start()
    try:
        yield path, server, gates
    finally:
        gates["wait"].set()
        server.close()


def test_ipc_health_and_valid_tool_dispatch(ipc_server):
    path, _, _ = ipc_server
    assert health_check(path, timeout_s=1) == {"ok": True}
    assert call_tool(path, "list_agents", {}, timeout_s=1) == {"agents": []}


def test_ipc_dispatches_agent_activity(ipc_server):
    path, _, _ = ipc_server
    assert call_tool(path, "get_agent_activity", {"agent_id": "agent-1", "after_seq": 4,
                                                    "limit": 10}, timeout_s=1) == {
        "agent_id": "agent-1", "status": "running", "events": [],
    }


def test_ipc_rejects_unexpected_agent_activity_argument(ipc_server):
    path, _, _ = ipc_server
    with pytest.raises(IPCRemoteError, match="unexpected argument"):
        call_tool(path, "get_agent_activity", {"agent_id": "agent-1", "unexpected": True}, timeout_s=1)


@pytest.mark.parametrize(
    "payload,expected",
    [
        (b"{not json}\n", "malformed JSON"),
        (b'{"version":2,"id":"x","method":"health"}\n', "unsupported IPC version"),
        (b'{"version":1,"id":"x","method":"unknown"}\n', "unknown IPC method"),
        (b'{"version":1,"id":"x","method":"tool","name":"missing","arguments":{}}\n',
         "unknown MCP tool"),
    ],
)
def test_ipc_rejects_malformed_and_unknown_requests(ipc_server, payload, expected):
    path, _, _ = ipc_server
    response = _raw_exchange(path, payload)
    assert response["version"] == 1
    assert expected.lower() in response["error"]["message"].lower()


def test_ipc_client_surfaces_unknown_tool_as_remote_error(ipc_server):
    path, _, _ = ipc_server
    with pytest.raises(IPCRemoteError, match="unknown MCP tool"):
        call_tool(path, "missing", {}, timeout_s=1)


def test_ipc_rejects_oversized_json_line(ipc_server):
    path, server, _ = ipc_server
    payload = json.dumps({"version": 1, "id": "x", "method": "tool", "name": "list_agents",
                          "arguments": {"padding": "x" * (server.max_message_bytes + 1)}}).encode() + b"\n"
    response = _raw_exchange(path, payload, timeout=1)
    assert response["error"]["code"] == "message_too_large"


def test_ipc_timeout_and_client_disconnect_are_bounded(ipc_server):
    path, _, _ = ipc_server
    with pytest.raises(IPCTimeoutError):
        call_tool(path, "wait_agent", {"agent_id": "slow"}, timeout_s=0.03)

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))
    client.close()
    assert call_tool(path, "list_agents", {}, timeout_s=1) == {"agents": []}


def test_ipc_wait_does_not_block_a_concurrent_stop(ipc_server):
    path, _, gates = ipc_server
    wait_result = {}
    wait_thread = threading.Thread(
        target=lambda: wait_result.setdefault("value", call_tool(
            path, "wait_agent", {"agent_id": "agent-1"}, timeout_s=1)),
        daemon=True,
    )
    wait_thread.start()
    assert gates["entered"].wait(1)
    assert call_tool(path, "stop_agent", {"agent_id": "agent-1"}, timeout_s=0.5) == {
        "status": "stopped", "agent_id": "agent-1",
    }
    gates["wait"].set()
    wait_thread.join(1)
    assert wait_result["value"] == {"status": "running"}


def test_ipc_uses_private_directory_and_socket_modes(ipc_server):
    path, _, _ = ipc_server
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_ipc_client_refuses_a_socket_with_open_permissions(ipc_server):
    path, _, _ = ipc_server
    os.chmod(path, 0o660)
    with pytest.raises(IPCError, match="not private"):
        call_tool(path, "list_agents", {}, timeout_s=1)
    os.chmod(path, 0o600)


def test_ipc_refuses_stale_socket_without_lock_and_removes_it_with_lock(tmp_path):
    path = tmp_path / "private" / "stale.sock"
    path.parent.mkdir(mode=0o700)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()

    with pytest.raises(IPCError, match="service lock"):
        remove_stale_socket(path, lock_held=False)
    assert path.exists()
    assert remove_stale_socket(path, lock_held=True) is True
    assert not path.exists()


def test_ipc_rejects_paths_beyond_unix_socket_limit(tmp_path):
    too_long = tmp_path / ("p" * 120) / "service.sock"
    with pytest.raises(IPCError, match="Unix socket path is too long"):
        IPCServer(too_long, lambda _name, _arguments: None)
