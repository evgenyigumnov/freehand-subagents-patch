import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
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
    cleanup_tmux = _install_isolated_tmux(tmp_path, env)

    def cleanup():
        cleanup_tmux()
        if short_home:
            shutil.rmtree(home, ignore_errors=True)

    return (home, root, env), cleanup


def _install_isolated_tmux(tmp_path, env):
    """Make tmux calls in this test fail closed unless they use an isolated -L server."""
    tmux_binary = shutil.which("tmux")
    if not tmux_binary:
        pytest.skip("tmux is required for supervisor lifecycle scenarios")
    # Keep the UNIX socket below Linux's sockaddr_un limit even when pytest gives
    # this test a deeply nested temporary directory.
    socket_dir = tmp_path.parent / ("tm-" + uuid.uuid4().hex[:8])
    socket_dir.mkdir(mode=0o700)
    socket_dir.chmod(0o700)
    command_log = tmp_path / "tmux-commands.jsonl"
    wrapper = Path(env["PATH"].split(os.pathsep, 1)[0]) / "tmux"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"real = {tmux_binary!r}\n"
        f"log_path = {str(command_log)!r}\n"
        "args = sys.argv[1:]\n"
        "if args == ['-V']:\n"
        "    os.execv(real, [real, *args])\n"
        "try:\n"
        "    index = args.index('-L')\n"
        "    name = args[index + 1]\n"
        "except (ValueError, IndexError):\n"
        "    raise SystemExit(97)\n"
        "if name in {'default', 'my'}:\n"
        "    raise SystemExit(98)\n"
        "with open(log_path, 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps({'args': args, 'tmux_env_present': 'TMUX' in os.environ}) + '\\n')\n"
        "os.execv(real, [real, *args])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env["TMUX_TMPDIR"] = str(socket_dir)
    env["FREEHAND_TEST_TMUX_LOG"] = str(command_log)
    env.setdefault("FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S", "0.2")

    def cleanup():
        cleanup_env = env.copy()
        cleanup_env.pop("TMUX", None)
        names = set()
        if command_log.exists():
            for line in command_log.read_text(encoding="utf-8").splitlines():
                try:
                    args = json.loads(line)["args"]
                    names.add(args[args.index("-L") + 1])
                except (ValueError, KeyError, IndexError, json.JSONDecodeError):
                    continue
        for name in names:
            # The directory is unique to this test and every cleanup command is namespaced.
            subprocess.run([tmux_binary, "-L", name, "kill-server"], env=cleanup_env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
        shutil.rmtree(socket_dir, ignore_errors=True)

    return cleanup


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
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _tmux_command_rows(env):
    path = env.get("FREEHAND_TEST_TMUX_LOG")
    if not path or not Path(path).exists():
        return []
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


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
            "spawn_agent", "send_message", "wait_agent", "stop_agent", "list_agents",
        }
        assert _tmux_command_rows(env) == []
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
        assert _tmux_command_rows(env) == []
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
        assert _tmux_command_rows(env) == []
    finally:
        client.close()


def test_tools_call_returns_useful_error_when_tmux_is_missing_or_unsupported(runtime, tmp_path):
    _, _, env = runtime
    missing_env = env.copy()
    missing_path = tmp_path / "without-tmux"
    missing_path.mkdir()
    missing_env["PATH"] = str(missing_path)
    missing = start_server(runtime, env=missing_env)
    try:
        result = missing.request("tools/call", {"name": "list_agents", "arguments": {}})["result"]
        assert result["isError"] is True
        assert "tmux is required" in result["content"][0]["text"]
    finally:
        missing.close()

    _, _, supported_env = runtime
    supported_env = supported_env.copy()
    wrapper = Path(supported_env["PATH"].split(os.pathsep, 1)[0]) / "tmux"
    wrapper.write_text("#!/bin/sh\necho 'tmux 1.8'\n", encoding="utf-8")
    wrapper.chmod(0o755)
    unsupported = start_server(runtime, env=supported_env)
    try:
        result = unsupported.request("tools/call", {"name": "list_agents", "arguments": {}})["result"]
        assert result["isError"] is True
        assert "tmux 2.6 or newer is required" in result["content"][0]["text"]
    finally:
        unsupported.close()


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


def test_tools_call_starts_isolated_tmux_daemon_and_uses_its_ipc_socket(runtime):
    home, _, env = runtime
    client = start_server(runtime)
    spawned = None
    try:
        spawned = client.call("spawn_agent", {"task": "HOLD while checking service routing"})
        assert spawned["status"] == "running"
        service_sockets = list((home / "subagents" / "svc").glob("*/s"))
        assert len(service_sockets) == 1 and service_sockets[0].is_socket()
        rows = _tmux_command_rows(env)
        assert rows
        assert all("-L" in row["args"] for row in rows)
        assert all(row["args"][row["args"].index("-L") + 1] == "freehand-subagents-supervisor" for row in rows)
        assert all(row["tmux_env_present"] is False for row in rows)
        assert any("new-session" in row["args"] for row in rows)
        assert all(row["args"][row["args"].index("-L") + 1] not in {"default", "my"} for row in rows)
    finally:
        if spawned is not None and client.process.poll() is None:
            try:
                client.call("stop_agent", {"agent_id": spawned["agent_id"]})
            except (BrokenPipeError, OSError):
                pass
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
        first.close()
        assert _pid_is_running(grandchild), "adapter EOF stopped its active child process group"

        second = start_server(runtime)
        listed = second.call("list_agents")["agents"]
        row = next(item for item in listed if item["agent_id"] == spawned["agent_id"])
        assert row["status"] == "running"
        assert second.call("stop_agent", {"agent_id": spawned["agent_id"]})["status"] == "stopped"
        assert _eventually(lambda: not _pid_is_running(grandchild))
        starts = [row for row in _tmux_command_rows(runtime[2]) if "new-session" in row["args"]]
        assert len(starts) == 1, "a fresh adapter started a duplicate supervisor daemon"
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
