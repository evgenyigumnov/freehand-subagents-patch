import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from freehand_subagent_patch.server import supervisor as supervisor_module
from freehand_subagent_patch.server.protocol import _dispatch_tool
from freehand_subagent_patch.server.supervisor import AgentSupervisor


REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"


FAKE_FREEHAND = r'''#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

args = sys.argv[1:]
home = Path(os.environ["FREEHAND_HOME"])
sessions = home / "sessions"
sessions.mkdir(parents=True, exist_ok=True)
log = home / "fake-freehand.jsonl"

if args[:2] == ["mcp", "call"]:
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "mcp_keepalive", "args": args}) + "\n")
    raise SystemExit(0)

resume = None
task = ""
for i, arg in enumerate(args):
    if arg == "--resume" and i + 1 < len(args):
        resume = args[i + 1]
    if arg in ("-p", "--print") and i + 1 < len(args):
        task = args[i + 1]

if resume:
    matches = [p for p in sessions.iterdir() if p.is_dir() and p.name.startswith(resume)]
    if len(matches) != 1:
        raise SystemExit(2)
    session = matches[0]
    sid = session.name
else:
    sid = "fake-" + uuid.uuid4().hex[:12]
    session = sessions / sid
    session.mkdir()
    (session / "config.json").write_text(json.dumps({"workdir": os.getcwd()}))
    (session / "session.json").write_text(json.dumps({"id": sid, "cwd": os.getcwd()}))
    (session / "transcript.json").write_text("[]")

with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "task": task, "session": sid}) + "\n")
print(json.dumps({"type": "session", "id": sid, "path": str(session), "version": "0.1.5"}), flush=True)

if task.startswith("HOLD"):
    child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"])
    (home / (sid + ".grandchild.pid")).write_text(str(child.pid))
    while True:
        time.sleep(1)

if task.startswith("DELAY"):
    time.sleep(0.35)

summary = "x" * 10000 if task.startswith("LONG") else "result: " + task
print(json.dumps({"type": "result", "status": "done", "summary": summary,
                  "session": str(session)}), flush=True)
'''


class McpProcess:
    def __init__(self, process):
        self.process = process
        self.next_id = 1
        response = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "test-client", "version": "1"}})
        assert response["result"]["protocolVersion"] == "2025-06-18"
        self.notify("notifications/initialized")

    def notify(self, method, params=None):
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                                              "params": params or {}}) + "\n").encode())
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        assert line, "MCP server closed stdout before responding"
        response = json.loads(line)
        assert response.get("id") == request_id
        return response

    def call(self, name, arguments=None):
        response = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        assert "result" in response, response
        result = response["result"]
        assert result.get("content") and result["content"][0]["type"] == "text", result
        return json.loads(result["content"][0]["text"])

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)


@pytest.fixture
def runtime(tmp_path):
    home = tmp_path / "freehand-home"
    root = home / "sessions" / "root-session"
    root.mkdir(parents=True)
    (root / "config.json").write_text(json.dumps({"workdir": str(tmp_path), "model": "test-model",
                                                   "reasoning_effort": "low"}))
    (root / "session.json").write_text(json.dumps({"id": "root-session", "cwd": str(tmp_path)}))
    fake = tmp_path / "bin" / "freehand"
    fake.parent.mkdir()
    fake.write_text(FAKE_FREEHAND)
    fake.chmod(0o755)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PATH"] = str(fake.parent) + os.pathsep + env.get("PATH", "")
    env["FREEHAND_HOME"] = str(home)
    env["FREEHAND_SESSION"] = str(root)
    return home, root, env


def start_server(runtime):
    home, root, env = runtime
    process = subprocess.Popen([sys.executable, "-m", "freehand_subagent_patch.server"], cwd=REPO,
                               env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, bufsize=0)
    return McpProcess(process)


def _eventually(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _pid_is_running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_initialize_and_tools_list_expose_only_mcp_operations(runtime):
    client = start_server(runtime)
    try:
        response = client.request("tools/list")
        names = {tool["name"] for tool in response["result"]["tools"]}
        assert names == {"spawn_agent", "send_message", "wait_agent", "stop_agent", "list_agents"}
        assert client.call("list_agents") == {"agents": []}
    finally:
        client.close()


def test_spawn_tool_explains_json_object_for_multiline_shell_calls(runtime):
    client = start_server(runtime)
    try:
        tools = client.request("tools/list")["result"]["tools"]
        spawn = next(tool for tool in tools if tool["name"] == "spawn_agent")
        description = spawn["description"].lower()
        assert "list_agents keepalive every 60 seconds" in description
        assert "freehand mcp call subagents spawn_agent -" in description
        assert "stdin" in description
        assert "json object" in description
        assert "raw task text by itself is invalid" in description
        assert "python3 -c" in description
        assert "json.dumps" in description
    finally:
        client.close()


def test_spawn_creates_a_missing_workdir_before_launch(runtime):
    home, _, _ = runtime
    workdir = home.parent / "new-project" / "server"
    assert not workdir.exists()
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "inspect the new project directory", "workdir": str(workdir)})
        assert isinstance(spawned, dict), spawned
        assert workdir.is_dir()
        assert spawned["workdir"] == str(workdir.resolve())
        result = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert result["status"] == "completed"
    finally:
        client.close()


def test_list_agents_tool_recommends_a_standalone_status_call(runtime):
    client = start_server(runtime)
    try:
        tools = client.request("tools/list")["result"]["tools"]
        list_agents = next(tool for tool in tools if tool["name"] == "list_agents")
        description = list_agents["description"].lower()
        assert "freehand mcp call subagents list_agents" in description
        assert "no arguments" in description
        assert "standalone" in description
        assert "polling loop" in description
    finally:
        client.close()


def test_wait_agent_tool_recommends_one_bounded_wait(runtime):
    client = start_server(runtime)
    try:
        tools = client.request("tools/list")["result"]["tools"]
        wait_agent = next(tool for tool in tools if tool["name"] == "wait_agent")
        description = wait_agent["description"].lower()
        assert "once" in description
        assert "do not poll in a bash loop" in description
        assert "return the current status" in description
    finally:
        client.close()


def test_invalid_tool_arguments_are_reported_as_tool_errors(runtime):
    client = start_server(runtime)
    try:
        result = client.request("tools/call", {"name": "spawn_agent", "arguments": {}})["result"]
        assert result["isError"] is True
        assert "task" in result["content"][0]["text"]
    finally:
        client.close()


def test_spawn_wait_and_result_use_the_cli_session_event(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "inspect source"})
        assert spawned["status"] in {"running", "completed"}
        assert spawned["session_id"].startswith("fake-")
        assert Path(spawned["session_path"]).is_dir()
        waited = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert waited["status"] == "completed"
        assert waited["result"] == "result: inspect source"
        listed = client.call("list_agents")["agents"]
        assert listed[0]["agent_id"] == spawned["agent_id"]
    finally:
        client.close()


def test_send_message_reuses_child_session_for_follow_up(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "first task"})
        first = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert first["status"] == "completed"
        queued = client.call("send_message", {"agent_id": spawned["agent_id"], "message": "follow-up"})
        assert queued["queued"] is True
        final = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert final["status"] == "completed"
        assert final["result"] == "result: follow-up"
        assert final["session_id"] == spawned["session_id"]
        log = [json.loads(line) for line in (home / "fake-freehand.jsonl").read_text().splitlines()]
        assert len(log) == 2
        assert "--resume" in log[1]["args"]
        assert log[1]["session"] == spawned["session_id"]
    finally:
        client.close()


def test_send_message_during_active_turn_queues_follow_up(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "DELAY first task"})
        queued = client.call("send_message", {"agent_id": spawned["agent_id"], "message": "second task"})
        assert queued["queued"] is True
        row = client.call("list_agents")["agents"][0]
        assert row["queued_message_count"] == 1
        assert "queued_messages" not in row
        final = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert final["status"] == "completed"
        assert final["result"] == "result: second task"
        log = [json.loads(line) for line in (home / "fake-freehand.jsonl").read_text().splitlines()]
        assert len(log) == 2
        assert log[0]["task"] == "DELAY first task"
        assert log[1]["task"] == "second task"
        assert log[1]["session"] == spawned["session_id"]
    finally:
        client.close()


def test_results_are_capped_and_do_not_return_transcripts(runtime):
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "LONG result"})
        result = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert len(result["result"]) <= 8212
        assert result["result"].endswith("[summary truncated]")
        assert "transcript" not in result
    finally:
        client.close()


def test_stop_agent_kills_its_entire_process_group(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "HOLD while I inspect"})
        pid_file = home / (spawned["session_id"] + ".grandchild.pid")
        assert _eventually(pid_file.exists)
        grandchild = int(pid_file.read_text())
        stopped = client.call("stop_agent", {"agent_id": spawned["agent_id"]})
        assert stopped["status"] == "stopped"
        assert _eventually(lambda: not _pid_is_running(grandchild))
    finally:
        client.close()


def test_sessions_are_isolated_and_shutdown_reaps_process_group(runtime):
    home, _, env = runtime
    first = start_server(runtime)
    spawned = first.call("spawn_agent", {"task": "HOLD until server exits"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists)
    grandchild = int(pid_file.read_text())
    state_path = next((home / "subagents").rglob("state.json"))
    first.close()
    assert _eventually(lambda: not _pid_is_running(grandchild))
    second = start_server(runtime)
    try:
        listed = second.call("list_agents")["agents"]
        assert listed[0]["status"] == "stopped"
    finally:
        second.close()

    isolated_env = env.copy()
    isolated_env["FREEHAND_SESSION"] = "another-root-session"
    isolated = start_server((home, Path("/nonexistent"), isolated_env))
    try:
        assert isolated.call("list_agents") == {"agents": []}
    finally:
        isolated.close()
    assert json.loads(state_path.read_text())["agents"][spawned["agent_id"]]["status"] == "stopped"


def test_active_agent_keeps_persistent_mcp_proxy_alive(runtime):
    home, root, env = runtime
    env = env.copy()
    env["FREEHAND_SUBAGENT_KEEPALIVE_INTERVAL_S"] = "0.05"
    client = start_server((home, root, env))
    spawned = None
    try:
        spawned = client.call("spawn_agent", {"task": "HOLD until explicitly stopped"})
        pid_file = home / (spawned["session_id"] + ".grandchild.pid")
        assert _eventually(pid_file.exists)

        def keepalive_was_sent():
            if not (home / "fake-freehand.jsonl").exists():
                return False
            rows = [json.loads(line) for line in (home / "fake-freehand.jsonl").read_text().splitlines()]
            return any(row.get("kind") == "mcp_keepalive" for row in rows)

        assert _eventually(keepalive_was_sent), "active child did not keep its persistent MCP proxy alive"
        assert _pid_is_running(int(pid_file.read_text()))
        stopped = client.call("stop_agent", {"agent_id": spawned["agent_id"]})
        assert stopped["status"] == "stopped"
    finally:
        if spawned is not None and client.process.poll() is None:
            try:
                client.call("stop_agent", {"agent_id": spawned["agent_id"]})
            except (BrokenPipeError, OSError):
                pass
        client.close()


def test_second_server_does_not_stop_agent_owned_by_first_server(runtime):
    home, _, _ = runtime
    first = start_server(runtime)
    second = None
    grandchild = None
    try:
        spawned = first.call("spawn_agent", {"task": "HOLD while another server starts"})
        pid_file = home / (spawned["session_id"] + ".grandchild.pid")
        assert _eventually(pid_file.exists)
        grandchild = int(pid_file.read_text())

        second = start_server(runtime)
        rows = second.call("list_agents")["agents"]
        assert rows[0]["status"] == "running"
        assert _pid_is_running(grandchild)

        second.close()
        second = None
        assert _pid_is_running(grandchild)
        assert first.call("list_agents")["agents"][0]["status"] == "running"
    finally:
        if second is not None:
            second.close()
        first.close()

    if grandchild is not None:
        assert _eventually(lambda: not _pid_is_running(grandchild))


def test_server_restart_reaps_orphaned_process_group(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    restarted = None
    grandchild = None
    process_group = None
    try:
        spawned = client.call("spawn_agent", {"task": "HOLD until the server crashes"})
        pid_file = home / (spawned["session_id"] + ".grandchild.pid")
        assert _eventually(pid_file.exists)
        grandchild = int(pid_file.read_text())
        process_group = os.getpgid(grandchild)
        state_path = next((home / "subagents").rglob("state.json"))

        client.process.send_signal(signal.SIGKILL)
        assert client.process.wait(timeout=5) == -signal.SIGKILL
        assert _pid_is_running(grandchild)

        restarted = start_server(runtime)
        rows = restarted.call("list_agents")["agents"]
        row = next(item for item in rows if item["agent_id"] == spawned["agent_id"])
        assert row["status"] == "stopped"
        assert row["error"] == "server restarted"
        assert _eventually(lambda: not _pid_is_running(grandchild))
        state = json.loads(state_path.read_text())
        assert state["agents"][spawned["agent_id"]]["status"] == "stopped"
        assert state["agents"][spawned["agent_id"]]["error"] == "server restarted"
    finally:
        if client.process.poll() is None:
            client.process.send_signal(signal.SIGKILL)
            client.process.wait(timeout=5)
        if restarted is not None:
            restarted.close()
        if process_group is not None and _pid_is_running(grandchild):
            try:
                os.killpg(process_group, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("signal_number", [15, 2])
def test_termination_signals_stop_process_groups_and_persist_status(runtime, signal_number):
    home, _, _ = runtime
    client = start_server(runtime)
    spawned = client.call("spawn_agent", {"task": "HOLD until signalled"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists)
    grandchild = int(pid_file.read_text())
    state_path = next((home / "subagents").rglob("state.json"))
    client.process.send_signal(signal_number)
    client.process.wait(timeout=5)
    assert _eventually(lambda: not _pid_is_running(grandchild))
    assert json.loads(state_path.read_text())["agents"][spawned["agent_id"]]["status"] == "stopped"


def test_malformed_json_gets_parse_error_and_server_keeps_running(runtime):
    client = start_server(runtime)
    try:
        client.process.stdin.write(b"{not json}\n")
        client.process.stdin.flush()
        response = json.loads(client.process.stdout.readline())
        assert response["error"]["code"] == -32700
        assert client.call("list_agents") == {"agents": []}
    finally:
        client.close()


def test_wait_agent_defaults_to_bounded_poll_and_caps_explicit_timeout(runtime, monkeypatch):
    _, _, env = runtime
    monkeypatch.setattr(supervisor_module, "DEFAULT_WAIT_TIMEOUT_S", 0.05, raising=False)
    monkeypatch.setattr(supervisor_module, "MAX_WAIT_TIMEOUT_S", 0.1, raising=False)
    supervisor = AgentSupervisor(environ=env, shutdown_grace_s=0.05)
    spawned = supervisor.spawn("HOLD while checking bounded wait")
    agent_id = spawned["agent_id"]
    result = {}
    done = threading.Event()

    def wait_without_timeout():
        result.update(_dispatch_tool(supervisor, "wait_agent", {"agent_id": agent_id}))
        done.set()

    waiter = threading.Thread(target=wait_without_timeout, daemon=True)
    try:
        waiter.start()
        assert done.wait(1), "wait_agent without timeout blocked instead of returning a status snapshot"
        assert result["status"] == "running"
        assert result["wait_timed_out"] is True
        assert result["wait_timeout_s"] == pytest.approx(0.05)

        capped = _dispatch_tool(supervisor, "wait_agent", {"agent_id": agent_id, "timeout_s": 30})
        assert capped["status"] == "running"
        assert capped["wait_timed_out"] is True
        assert capped["wait_timeout_s"] == pytest.approx(0.1)
    finally:
        supervisor.shutdown()
        waiter.join(timeout=3)
