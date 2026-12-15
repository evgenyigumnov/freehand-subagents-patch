import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from freehand_subagent_patch.server import supervisor as supervisor_module
from freehand_subagent_patch.server.ipc import IPCError, health_check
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

if task.startswith("ACTIVITY_FINAL_TEXT"):
    print(json.dumps({"type": "model_call", "turn": 1}), flush=True)
    print(json.dumps({"type": "text", "delta": "Final visible checkpoint before completion."}), flush=True)
    print(json.dumps({"type": "result", "status": "done", "summary": "activity complete",
                      "session": str(session)}), flush=True)
    raise SystemExit(0)

if task.startswith("HOLD"):
    child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"])
    (home / (sid + ".grandchild.pid")).write_text(str(child.pid))
    while True:
        time.sleep(1)

if task.startswith("ACTIVITY_MANY"):
    for index in range(55):
        print(json.dumps({"type": "tool_start", "name": "bash",
                          "args": {"command": "inspect-item-" + str(index) + " " + ("x" * 3000)}}), flush=True)
        print(json.dumps({"type": "tool_end", "name": "bash", "result": "PRIVATE_TOOL_OUTPUT"}), flush=True)
    (home / (sid + ".activity_ready")).write_text("ready")
    while not (home / (sid + ".activity_release")).exists():
        time.sleep(0.01)
    print(json.dumps({"type": "result", "status": "done", "summary": "activity complete",
                      "session": str(session)}), flush=True)
    raise SystemExit(0)

if task.startswith("ACTIVITY"):
    events = [
        {"type": "model_call", "turn": 1},
        {"type": "text", "delta": "Checking the requested files."},
        {"type": "text", "delta": " Waiting for the bash result."},
        {"type": "reasoning", "delta": "PRIVATE_REASONING"},
        {"type": "tool_start", "name": "bash",
         "args": {"command": "echo API_TOKEN=super-secret OPENAI_API_KEY=\"top secret\" && inspect files"}},
    ]
    for event in events:
        print(json.dumps(event), flush=True)
    (home / (sid + ".activity_ready")).write_text("ready")
    while not (home / (sid + ".activity_release")).exists():
        time.sleep(0.01)
    print(json.dumps({"type": "tool_end", "name": "bash", "result": "PRIVATE_TOOL_OUTPUT"}), flush=True)
    print(json.dumps({"type": "result", "status": "done", "summary": "activity complete",
                      "session": str(session)}), flush=True)
    raise SystemExit(0)

if task.startswith("DELAY"):
    time.sleep(0.35)

summary = "x" * 10000 if task.startswith("LONG") else "result: " + task
print(json.dumps({"type": "result", "status": "done", "summary": summary,
                  "session": str(session)}), flush=True)
'''


class McpProcess:
    def __init__(self, process, *, initialize=True):
        self.process = process
        self.next_id = 1
        if initialize:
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
    value, cleanup = _create_runtime(tmp_path, short_home=True)
    try:
        yield value
    finally:
        cleanup()


def _create_runtime(tmp_path, *, short_home=False):
    home = (tmp_path.parent / ("fh-" + uuid.uuid4().hex[:8])) if short_home else tmp_path / "freehand-home"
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
    env.setdefault("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S", "0.2")

    def cleanup():
        _cleanup_supervisor_daemons(home)
        if short_home:
            shutil.rmtree(home, ignore_errors=True)

    return (home, root, env), cleanup


def _cleanup_supervisor_daemons(home):
    service_dir = home / "subagents" / "svc"
    if not service_dir.exists():
        return
    daemon_pids = set()
    for socket_path in service_dir.glob("*/s"):
        try:
            daemon_pids.add(health_check(socket_path, timeout_s=0.2)["pid"])
        except (IPCError, OSError, KeyError, TypeError):
            continue
    for pid in daemon_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 5
    while daemon_pids and time.monotonic() < deadline:
        daemon_pids = {pid for pid in daemon_pids if _pid_is_running(pid)}
        time.sleep(0.02)
    for pid in daemon_pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def start_server(runtime, *, env=None, initialize=True):
    home, root, runtime_env = runtime
    process_env = runtime_env if env is None else env
    process = subprocess.Popen([sys.executable, "-m", "freehand_subagent_patch.server"], cwd=REPO,
                               env=process_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, bufsize=0)
    return McpProcess(process, initialize=initialize)


def _eventually(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _pid_is_running(pid):
    try:
        status = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except ProcessLookupError:
        return False
    except FileNotFoundError:
        return False
    except OSError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    fields = status[status.rfind(")") + 2 :].split()
    if fields and fields[0] == "Z":
        return False
    return True


def test_initialize_ping_and_tools_list_need_no_session_or_daemon(runtime):
    _, _, env = runtime
    env = env.copy()
    env.pop("FREEHAND_SESSION", None)
    client = start_server(runtime, env=env, initialize=False)
    try:
        initialized = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                        "clientInfo": {"name": "test-client", "version": "1"}})
        assert initialized["result"]["protocolVersion"] == "2025-06-18"
        assert client.request("ping")["result"] == {}
        tools = client.request("tools/list")["result"]["tools"]
        assert {tool["name"] for tool in tools} == {
            "spawn_agent", "send_message", "wait_agent", "stop_agent", "list_agents", "get_agent_activity",
        }
    finally:
        client.close()


def test_tools_call_validates_unknown_name_and_extra_arguments_before_startup(runtime):
    _, _, env = runtime
    env = env.copy()
    env.pop("FREEHAND_SESSION", None)
    client = start_server(runtime, env=env)
    try:
        unknown = client.request("tools/call", {"name": "unknown_tool", "arguments": {}})["result"]
        extra = client.request("tools/call", {"name": "list_agents", "arguments": {"unexpected": True}})["result"]
        assert unknown["isError"] is True
        assert "unknown MCP tool" in unknown["content"][0]["text"]
        assert extra["isError"] is True
        assert "unexpected argument" in extra["content"][0]["text"]
    finally:
        client.close()


def test_tools_call_returns_useful_error_when_session_service_cannot_start(runtime):
    _, _, env = runtime
    env = env.copy()
    env.pop("FREEHAND_SESSION", None)
    client = start_server(runtime, env=env)
    try:
        result = client.request("tools/call", {"name": "list_agents", "arguments": {}})["result"]
        assert result["isError"] is True
        assert "FREEHAND_SESSION is required" in result["content"][0]["text"]
    finally:
        client.close()


def test_tools_call_starts_supervisor_without_external_process_manager(runtime, tmp_path):
    _, _, env = runtime
    no_external_tools = tmp_path / "no-external-tools"
    no_external_tools.mkdir()
    env = env.copy()
    env["PATH"] = str(no_external_tools)
    client = start_server(runtime, env=env)
    try:
        result = client.call("list_agents")
        assert result == {"agents": []}
    finally:
        client.close()


def test_initialize_and_tools_list_expose_only_mcp_operations(runtime):
    client = start_server(runtime)
    try:
        response = client.request("tools/list")
        names = {tool["name"] for tool in response["result"]["tools"]}
        assert names == {"spawn_agent", "send_message", "wait_agent", "stop_agent", "list_agents",
                         "get_agent_activity"}
        assert client.call("list_agents") == {"agents": []}
    finally:
        client.close()


def test_spawn_tool_explains_json_object_for_multiline_shell_calls(runtime):
    client = start_server(runtime)
    try:
        tools = client.request("tools/list")["result"]["tools"]
        spawn = next(tool for tool in tools if tool["name"] == "spawn_agent")
        description = spawn["description"].lower()
        assert "freehand mcp call subagents spawn_agent -" in description
        assert "stdin" in description
        assert "json object" in description
        assert "<<'json'" in description
        assert '"task":"' in description
        assert '"fork_context":true' in description
        assert "python3 -c" not in description
    finally:
        client.close()


def test_spawn_creates_a_missing_workdir_before_launch(runtime):
    home, _, _ = runtime
    workdir = home / "new-project" / "server"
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
        assert "get_agent_activity" in description
        assert "before deciding whether to stop" in description
    finally:
        client.close()


def test_get_agent_activity_schema_describes_cursor_and_observation_only(runtime):
    client = start_server(runtime)
    try:
        tools = client.request("tools/list")["result"]["tools"]
        activity = next(tool for tool in tools if tool["name"] == "get_agent_activity")
        schema = activity["inputSchema"]
        assert set(schema["properties"]) == {"agent_id", "after_seq", "limit"}
        assert schema["required"] == ["agent_id"]
        assert schema["properties"]["after_seq"]["minimum"] == 0
        assert schema["properties"]["limit"]["minimum"] == 1
        assert schema["properties"]["limit"]["maximum"] == 50
        description = activity["description"].lower()
        assert "after a `wait_agent` timeout" in description
        assert "before deciding whether to `stop_agent`" in description
        assert "observation only" in description
    finally:
        client.close()


@pytest.mark.parametrize(
    "arguments,expected",
    [
        ({"agent_id": "agent-1", "after_seq": -1}, "after_seq"),
        ({"agent_id": "agent-1", "after_seq": True}, "after_seq"),
        ({"agent_id": "agent-1", "limit": 0}, "limit"),
        ({"agent_id": "agent-1", "limit": 51}, "limit"),
        ({"agent_id": "agent-1", "limit": True}, "limit"),
        ({}, "agent_id"),
    ],
)
def test_get_agent_activity_rejects_invalid_arguments(runtime, arguments, expected):
    client = start_server(runtime)
    try:
        result = client.request("tools/call", {
            "name": "get_agent_activity", "arguments": arguments,
        })["result"]
        assert result["isError"] is True
        assert expected in result["content"][0]["text"]
    finally:
        client.close()


def test_get_agent_activity_observes_live_child_events_without_private_payloads(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    spawned = None
    try:
        spawned = client.call("spawn_agent", {"task": "ACTIVITY inspect source"})
        ready = home / (spawned["session_id"] + ".activity_ready")
        release = home / (spawned["session_id"] + ".activity_release")
        assert _eventually(ready.exists), "fake child did not reach its live tool call"

        observed = {}

        def tool_activity_visible():
            response = client.request("tools/call", {
                "name": "get_agent_activity",
                "arguments": {"agent_id": spawned["agent_id"], "limit": 10},
            })["result"]
            if response["isError"]:
                return False
            observed["activity"] = json.loads(response["content"][0]["text"])
            current = observed["activity"].get("current_activity")
            return isinstance(current, dict) and current.get("type") == "tool"

        assert _eventually(tool_activity_visible), "get_agent_activity did not expose the running tool"
        first = observed["activity"]
        assert first["status"] == "running"
        assert first["current_activity"]["type"] == "tool"
        assert first["current_activity"]["name"] == "bash"
        assert first["current_activity"]["summary"] == (
            "echo API_TOKEN=[redacted] OPENAI_API_KEY=[redacted] && inspect files"
        )
        assert "super-secret" not in json.dumps(first)
        assert "PRIVATE_REASONING" not in json.dumps(first)
        assert any(event["type"] == "tool_start" for event in first["events"])
        text_events = [event for event in first["events"] if event["type"] == "text"]
        assert text_events[-1]["summary"] == "Checking the requested files. Waiting for the bash result."

        release.write_text("release")
        assert _eventually(lambda: bool(client.call("get_agent_activity", {
            "agent_id": spawned["agent_id"], "after_seq": first["next_seq"], "limit": 10,
        }).get("events"))), "tool_end was not persisted after the cursor"
        later = client.call("get_agent_activity", {
            "agent_id": spawned["agent_id"], "after_seq": first["next_seq"], "limit": 10,
        })
        assert any(event["type"] == "tool_end" for event in later["events"])
        assert "PRIVATE_TOOL_OUTPUT" not in json.dumps(later)
        assert "PRIVATE_REASONING" not in json.dumps(later)
        assert later["status"] == "completed"
        assert later["current_activity"] is None

        unknown = client.request("tools/call", {
            "name": "get_agent_activity", "arguments": {"agent_id": "missing-agent"},
        })["result"]
        assert unknown["isError"] is True
        assert "unknown agent_id" in unknown["content"][0]["text"]
    finally:
        if spawned is not None:
            release = home / (spawned["session_id"] + ".activity_release")
            release.write_text("release")
        client.close()


def test_get_agent_activity_flushes_final_text_before_terminal_cleanup(runtime):
    client = start_server(runtime)
    try:
        spawned = client.call("spawn_agent", {"task": "ACTIVITY_FINAL_TEXT finish task"})
        waited = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert waited["status"] == "completed"
        assert waited["result"] == "activity complete"

        activity = client.call("get_agent_activity", {"agent_id": spawned["agent_id"]})
        assert activity["current_activity"] is None
        text_events = [event for event in activity["events"] if event["type"] == "text"]
        assert text_events[-1]["summary"] == "Final visible checkpoint before completion."
    finally:
        client.close()


def test_get_agent_activity_reports_cursor_gap_after_ring_eviction(runtime):
    home, _, _ = runtime
    client = start_server(runtime)
    spawned = None
    try:
        spawned = client.call("spawn_agent", {"task": "ACTIVITY_MANY inspect source"})
        ready = home / (spawned["session_id"] + ".activity_ready")
        release = home / (spawned["session_id"] + ".activity_release")
        assert _eventually(ready.exists), "fake child did not emit enough events to fill the activity ring"

        observed = {}

        def ring_filled():
            activity = client.call("get_agent_activity", {"agent_id": spawned["agent_id"], "limit": 10})
            if not isinstance(activity, dict):
                return False
            observed["activity"] = activity
            events = activity.get("events", [])
            return bool(activity.get("history_truncated") and events and events[0]["seq"] >= 101)

        assert _eventually(ring_filled), "activity ring did not reach its configured bound"
        recent = observed["activity"]
        assert recent["status"] == "running"
        assert recent["history_truncated"] is True
        assert len(recent["events"]) == 10
        gap = client.call("get_agent_activity", {
            "agent_id": spawned["agent_id"], "after_seq": 0, "limit": 10,
        })
        assert gap["history_truncated"] is True
        assert gap["events"][0]["seq"] > 1
        bounded_page = client.call("get_agent_activity", {
            "agent_id": spawned["agent_id"], "after_seq": 0, "limit": 50,
        })
        assert len(bounded_page["events"]) == 50
        summaries = [event["summary"] for event in bounded_page["events"] if "summary" in event]
        assert summaries and max(map(len, summaries)) <= 240
        assert len(json.dumps(bounded_page).encode("utf-8")) < 128 * 1024
    finally:
        if spawned is not None:
            release = home / (spawned["session_id"] + ".activity_release")
            release.write_text("release")
        client.close()


def test_supervisor_records_normalized_activity_in_shared_ledger(runtime):
    home, _, env = runtime
    supervisor = AgentSupervisor(environ=env)
    reader = None
    spawned = None
    try:
        spawned = supervisor.spawn("ACTIVITY inspect source")
        ready = home / (spawned["session_id"] + ".activity_ready")
        release = home / (spawned["session_id"] + ".activity_release")
        assert _eventually(ready.exists), "fake child did not reach its live tool call"

        observed = {}

        def tool_activity_visible():
            activity = supervisor.get_agent_activity(spawned["agent_id"], limit=10)
            observed["activity"] = activity
            current = activity.get("current_activity")
            return isinstance(current, dict) and current.get("type") == "tool"

        assert _eventually(tool_activity_visible), "supervisor did not capture the running tool"
        first = observed["activity"]
        assert first["status"] == "running"
        assert first["current_activity"]["name"] == "bash"
        assert first["current_activity"]["summary"] == (
            "echo API_TOKEN=[redacted] OPENAI_API_KEY=[redacted] && inspect files"
        )
        assert "PRIVATE_REASONING" not in json.dumps(first)
        assert any(event["type"] == "model_call" for event in first["events"])
        assert any(event["type"] == "text" for event in first["events"])

        reader = AgentSupervisor(environ=env)
        shared = reader.get_agent_activity(spawned["agent_id"], after_seq=0, limit=10)
        assert shared["events"] == first["events"]
        assert shared["next_seq"] == first["next_seq"]

        release.write_text("release")
        waited = supervisor.wait(spawned["agent_id"], timeout_s=5)
        assert waited["status"] == "completed"
        assert waited["result"] == "activity complete"
        final = reader.get_agent_activity(spawned["agent_id"], after_seq=first["next_seq"])
        assert final["status"] == "completed"
        assert final["current_activity"] is None
        assert all(event["type"] != "reasoning" for event in final["events"])
    finally:
        if spawned is not None:
            release = home / (spawned["session_id"] + ".activity_release")
            release.write_text("release")
        if reader is not None:
            reader.shutdown()
        supervisor.shutdown()


def test_supervisor_activity_cursor_reports_events_lost_from_bounded_ring(runtime):
    home, _, env = runtime
    supervisor = AgentSupervisor(environ=env)
    spawned = None
    try:
        spawned = supervisor.spawn("ACTIVITY_MANY inspect source")
        ready = home / (spawned["session_id"] + ".activity_ready")
        release = home / (spawned["session_id"] + ".activity_release")
        assert _eventually(ready.exists), "fake child did not emit enough events to fill the activity ring"

        latest = {}

        def all_events_consumed():
            latest["value"] = supervisor.get_agent_activity(
                spawned["agent_id"], after_seq=100, limit=50,
            )
            return latest["value"]["next_seq"] == 110

        assert _eventually(all_events_consumed), "supervisor did not consume the fake event stream"
        gap = supervisor.get_agent_activity(spawned["agent_id"], after_seq=0, limit=10)
        assert gap["history_truncated"] is True
        assert len(gap["events"]) == 10
        assert gap["events"][0]["seq"] == 11
        recent = supervisor.get_agent_activity(spawned["agent_id"], limit=10)
        assert recent["history_truncated"] is True
        assert recent["events"][0]["seq"] == 101
        assert recent["next_seq"] == 110
    finally:
        if spawned is not None:
            release = home / (spawned["session_id"] + ".activity_release")
            release.write_text("release")
        supervisor.shutdown()


def test_invalid_tool_arguments_are_reported_as_tool_errors(runtime):
    client = start_server(runtime)
    try:
        result = client.request("tools/call", {"name": "spawn_agent", "arguments": {}})["result"]
        assert result["isError"] is True
        assert "task" in result["content"][0]["text"]
    finally:
        client.close()


def test_tools_call_starts_detached_daemon_and_uses_its_ipc_socket(runtime):
    home, _, env = runtime
    client = start_server(runtime)
    try:
        assert client.call("list_agents") == {"agents": []}
        service_sockets = list((home / "subagents" / "svc").glob("*/s"))
        assert len(service_sockets) == 1 and service_sockets[0].is_socket()
        socket_path = service_sockets[0]
        health = health_check(socket_path, timeout_s=2)
        daemon_pid = health["pid"]
        assert health["session_path"] == str(Path(env["FREEHAND_SESSION"]).resolve())
        assert os.getsid(daemon_pid) == daemon_pid
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
        client.close()
        assert _pid_is_running(daemon_pid), "adapter EOF stopped the detached supervisor daemon"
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


def test_adapter_disconnect_does_not_stop_agent_and_new_adapter_can_stop_it(runtime):
    home, _, _ = runtime
    first = start_server(runtime)
    second = None
    spawned = first.call("spawn_agent", {"task": "HOLD across adapter disconnect"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    try:
        assert _eventually(pid_file.exists)
        grandchild = int(pid_file.read_text())
        socket_path = next((home / "subagents" / "svc").glob("*/s"))
        daemon_pid = health_check(socket_path, timeout_s=2)["pid"]
        first.close()
        assert _pid_is_running(grandchild), "adapter EOF stopped its active child process group"
        assert _pid_is_running(daemon_pid), "adapter EOF stopped the detached supervisor daemon"

        second = start_server(runtime)
        listed = second.call("list_agents")["agents"]
        row = next(item for item in listed if item["agent_id"] == spawned["agent_id"])
        assert row["status"] == "running"
        socket_path = next((home / "subagents" / "svc").glob("*/s"))
        assert health_check(socket_path, timeout_s=2)["pid"] == daemon_pid
        assert second.call("stop_agent", {"agent_id": spawned["agent_id"]})["status"] == "stopped"
        assert _eventually(lambda: not _pid_is_running(grandchild))
    finally:
        if second is not None:
            second.close()
        first.close()


def test_second_adapter_does_not_stop_agent_owned_by_first_adapter(runtime):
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
        assert first.call("stop_agent", {"agent_id": spawned["agent_id"]})["status"] == "stopped"
        assert _eventually(lambda: not _pid_is_running(grandchild))
    finally:
        if second is not None:
            second.close()
        first.close()

def test_adapter_sigkill_does_not_restart_orphan_supervisor(runtime):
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
        assert row["status"] == "running"
        assert _pid_is_running(grandchild)
        assert restarted.call("stop_agent", {"agent_id": spawned["agent_id"]})["status"] == "stopped"
        assert _eventually(lambda: not _pid_is_running(grandchild))
        state = json.loads(state_path.read_text())
        assert state["agents"][spawned["agent_id"]]["status"] == "stopped"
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
def test_adapter_termination_signal_leaves_daemon_and_child_running(runtime, signal_number):
    home, _, _ = runtime
    client = start_server(runtime)
    spawned = client.call("spawn_agent", {"task": "HOLD until signalled"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists)
    grandchild = int(pid_file.read_text())
    client.process.send_signal(signal_number)
    assert client.process.wait(timeout=5) == 128 + signal_number
    assert _pid_is_running(grandchild), "adapter signal stopped its daemon-owned child"
    fresh = start_server(runtime)
    try:
        row = next(row for row in fresh.call("list_agents")["agents"]
                   if row["agent_id"] == spawned["agent_id"])
        assert row["status"] == "running"
        assert fresh.call("stop_agent", {"agent_id": spawned["agent_id"]})["status"] == "stopped"
        assert _eventually(lambda: not _pid_is_running(grandchild))
    finally:
        fresh.close()


def test_bounded_wait_on_one_adapter_does_not_block_another_adapters_stop_and_list(runtime):
    home, _, _ = runtime
    waiting = start_server(runtime)
    controlling = None
    wait_result = {}
    wait_error = {}
    waiter = None
    spawned = None
    try:
        spawned = waiting.call("spawn_agent", {"task": "HOLD during bounded wait"})
        pid_file = home / (spawned["session_id"] + ".grandchild.pid")
        assert _eventually(pid_file.exists)

        def wait_for_agent():
            try:
                wait_result.update(waiting.request("tools/call", {
                    "name": "wait_agent",
                    "arguments": {"agent_id": spawned["agent_id"], "timeout_s": 30},
                })["result"])
            except Exception as exc:  # noqa: BLE001
                wait_error["error"] = exc

        waiter = threading.Thread(target=wait_for_agent, daemon=True)
        waiter.start()
        time.sleep(0.1)
        controlling = start_server(runtime)
        started = time.monotonic()
        rows = controlling.call("list_agents")["agents"]
        assert time.monotonic() - started < 2
        assert next(row for row in rows if row["agent_id"] == spawned["agent_id"])["status"] == "running"
        started = time.monotonic()
        stopped = controlling.call("stop_agent", {"agent_id": spawned["agent_id"]})
        assert time.monotonic() - started < 2
        assert stopped["status"] == "stopped"
        waiter.join(timeout=3)
        assert not waiter.is_alive(), "bounded wait remained blocked after another adapter stopped the child"
        assert not wait_error, wait_error
        assert wait_result["isError"] is False
        waited = json.loads(wait_result["content"][0]["text"])
        assert waited["status"] == "stopped"
    finally:
        if waiter is not None and waiter.is_alive() and controlling is not None and spawned is not None:
            try:
                controlling.call("stop_agent", {"agent_id": spawned["agent_id"]})
            except (BrokenPipeError, OSError):
                pass
            waiter.join(timeout=3)
        if controlling is not None:
            controlling.close()
        waiting.close()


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
