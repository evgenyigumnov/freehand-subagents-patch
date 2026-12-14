"""End-to-end settings and agent-file scenarios for the MCP server."""

import json
import hashlib
import os
import signal
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

import pytest

from test_server_protocol import SRC, _eventually, _install_isolated_tmux, _pid_is_running, start_server
from freehand_subagent_patch.server.supervisor import AgentSupervisor, SupervisorError


FAKE_FREEHAND = r'''#!/usr/bin/env python3
import json
import os
import sys
import time
import uuid
from pathlib import Path

args = sys.argv[1:]
home = Path(os.environ["FREEHAND_HOME"])
sessions = home / "sessions"
sessions.mkdir(parents=True, exist_ok=True)
resume = None
task = ""
options = {}
for i, arg in enumerate(args):
    if arg == "--resume" and i + 1 < len(args):
        resume = args[i + 1]
    if arg in ("-p", "--print") and i + 1 < len(args):
        task = args[i + 1]
    if arg in ("--model", "--effort", "--provider", "--api-base", "--api-key-env") and i + 1 < len(args):
        options[arg] = args[i + 1]

if resume:
    matches = [p for p in sessions.iterdir() if p.is_dir() and p.name.startswith(resume)]
    if len(matches) != 1:
        raise SystemExit(2)
    session = matches[0]
    sid = session.name
else:
    sid = "settings-" + uuid.uuid4().hex[:12]
    session = sessions / sid
    session.mkdir()
    config = {
        "workdir": os.getcwd(),
        "provider": options.get("--provider", "cli-provider"),
        "model": options.get("--model", "cli-model"),
        "reasoning_effort": options.get("--effort", "low"),
        "api_base": options.get("--api-base"),
        "api_key_env": options.get("--api-key-env"),
        "subagents": {"max_depth": 1, "max_concurrent": 3},
    }
    (session / "config.json").write_text(json.dumps(config))
    (session / "session.json").write_text(json.dumps({"id": sid, "cwd": os.getcwd(), "interactive": False}))
    (session / "transcript.json").write_text(json.dumps({"items": []}))
    (session / "task.md").write_text(task)

if (options.get("--model") == "qwen4-35b-a3b-130k" and "--effort" in options
        and options["--effort"] != "xhigh"):
    print("The reasoning effort of qwen4-35b-a3b-130k cannot be set.", file=sys.stderr)
    raise SystemExit(2)

print(json.dumps({"type": "session", "id": sid, "path": str(session), "version": "0.1.5"}), flush=True)
if "HOLD" in task:
    while True:
        time.sleep(1)
observed = {
    "args": args,
    "cwd": os.getcwd(),
    "config": json.loads((session / "config.json").read_text()),
    "session": json.loads((session / "session.json").read_text()),
    "task_file": (session / "task.md").read_text(encoding="utf-8"),
    "transcript": json.loads((session / "transcript.json").read_text(encoding="utf-8")),
}
(home / (sid + ".observed.json")).write_text(json.dumps(observed), encoding="utf-8")
print(json.dumps({"type": "result", "status": "done", "summary": "done", "session": str(session)}), flush=True)
'''


@pytest.fixture
def settings_runtime(tmp_path):
    home = tmp_path.parent / ("fh-" + uuid.uuid4().hex[:8])
    workdir = tmp_path / "project"
    workdir.mkdir()
    root = home / "sessions" / "root-session"
    root.mkdir(parents=True)
    (root / "config.json").write_text(json.dumps({
        "workdir": str(workdir),
        "provider": "openai-chat",
        "model": "parent-model",
        "reasoning_effort": "medium",
        "api_base": "https://api.example.test/v1",
        "api_key_env": "EXAMPLE_API_KEY",
        "subagents": {"max_depth": 1, "max_concurrent": 3},
    }))
    (root / "session.json").write_text(json.dumps({"id": "root-session", "cwd": str(workdir)}))
    fake = tmp_path / "bin" / "freehand"
    fake.parent.mkdir()
    fake.write_text(FAKE_FREEHAND)
    fake.chmod(0o755)
    fake_package = tmp_path / "fake-python-path" / "freehand"
    fake_package.mkdir(parents=True)
    (fake_package / "__init__.py").write_text("", encoding="utf-8")
    (fake_package / "session.py").write_text(
        "import json, shutil, time, uuid\n"
        "from pathlib import Path\n"
        "def fork(parent):\n"
        "    parent = Path(parent)\n"
        "    home = Path(__import__('os').environ['FREEHAND_HOME'])\n"
        "    target = home / 'sessions' / ('forked-' + uuid.uuid4().hex[:12])\n"
        "    shutil.copytree(parent, target)\n"
        "    info = json.loads((target / 'session.json').read_text())\n"
        "    info['id'] = target.name\n"
        "    (target / 'session.json').write_text(json.dumps(info))\n"
        "    (target / 'task.md').write_text('forked task')\n"
        "    return target\n"
        "def model_efforts(config, model=None):\n"
        "    name = model or config.get('model')\n"
        "    if name == 'qwen4-35b-a3b-130k':\n"
        "        return ['xhigh'] if config.get('api_base') == 'https://effort-enabled.example/v1' else []\n"
        "    return ['low', 'medium', 'high']\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + str(fake_package.parent) + os.pathsep + env.get("PYTHONPATH", "")
    env["PATH"] = str(fake.parent) + os.pathsep + env.get("PATH", "")
    env["FREEHAND_HOME"] = str(home)
    env["FREEHAND_SESSION"] = str(root)
    cleanup_tmux = _install_isolated_tmux(tmp_path, env)
    try:
        yield home, root, workdir, env
    finally:
        cleanup_tmux()
        shutil.rmtree(home, ignore_errors=True)


def _state_path(home, root):
    tree_key = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:32]
    return home / "subagents" / tree_key / "state.json"


def test_root_tree_owner_id_is_persisted_and_reused(settings_runtime):
    home, root, _, env = settings_runtime
    first = AgentSupervisor(environ=env)
    state_path = _state_path(home, root)
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    owner_id = first.tree_owner_id
    assert saved["tree_owner_id"] == owner_id
    first.shutdown()

    restarted = AgentSupervisor(environ=env)
    try:
        assert restarted.tree_owner_id == owner_id
        assert json.loads(state_path.read_text(encoding="utf-8"))["tree_owner_id"] == owner_id
    finally:
        restarted.shutdown()


def test_tree_owner_id_migrates_from_consistent_legacy_records(settings_runtime):
    home, root, _, env = settings_runtime
    state_path = _state_path(home, root)
    state_path.parent.mkdir(parents=True, mode=0o700)
    legacy = {
        "version": 1,
        "root_session": str(root.resolve()),
        "agents": {
            "legacy-agent": {
                "agent_id": "legacy-agent",
                "tree_owner_id": "legacy-tree-owner",
                "status": "completed",
                "worker_active": False,
            },
        },
    }
    state_path.write_text(json.dumps(legacy), encoding="utf-8")

    supervisor = AgentSupervisor(environ=env)
    try:
        assert supervisor.tree_owner_id == "legacy-tree-owner"
        migrated = json.loads(state_path.read_text(encoding="utf-8"))
        assert migrated["tree_owner_id"] == "legacy-tree-owner"
    finally:
        supervisor.shutdown()


def test_tree_owner_migration_rejects_conflicting_legacy_ids_before_write(settings_runtime):
    home, root, _, env = settings_runtime
    state_path = _state_path(home, root)
    state_path.parent.mkdir(parents=True, mode=0o700)
    legacy = {
        "version": 1,
        "root_session": str(root.resolve()),
        "agents": {
            "legacy-one": {"tree_owner_id": "owner-one", "status": "completed", "worker_active": False},
            "legacy-two": {"tree_owner_id": "owner-two", "status": "completed", "worker_active": False},
        },
    }
    original = json.dumps(legacy, sort_keys=True)
    state_path.write_text(original, encoding="utf-8")

    with pytest.raises(SupervisorError, match="conflicting tree owner ids"):
        AgentSupervisor(environ=env)

    assert state_path.read_text(encoding="utf-8") == original


def test_nested_supervisor_uses_root_ledger_tree_owner_id(settings_runtime):
    home, root, workdir, env = settings_runtime
    root_supervisor = AgentSupervisor(environ=env)
    owner_id = root_supervisor.tree_owner_id
    child = home / "sessions" / "nested-session"
    child.mkdir()
    (child / "config.json").write_text(json.dumps({"workdir": str(workdir), "model": "child-model"}))
    (child / "session.json").write_text(json.dumps({
        "id": child.name,
        "root_id": root.name,
        "root_session": str(root.resolve()),
        "depth": 1,
        "tree_owner_id": "stale-session-owner",
    }))
    nested_env = env.copy()
    nested_env["FREEHAND_SESSION"] = str(child)

    nested = AgentSupervisor(environ=nested_env)
    try:
        assert nested.tree_owner_id == owner_id
        assert nested.state_path == root_supervisor.state_path
    finally:
        nested.shutdown()
        root_supervisor.shutdown()


def _observe(home, session_id):
    path = home / (session_id + ".observed.json")
    assert _eventually(path.exists)
    return json.loads(path.read_text(encoding="utf-8"))


def test_project_agent_definition_locks_fields_and_adds_block_instructions(settings_runtime):
    home, root, workdir, env = settings_runtime
    global_agents = home / "agents"
    global_agents.mkdir()
    (global_agents / "reviewer.md").write_text(
        "---\nname: reviewer\nmodel: global-model\n---\nUse the global instructions.\n", encoding="utf-8")
    project_agents = workdir / ".freehand" / "agents"
    project_agents.mkdir(parents=True)
    (project_agents / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: |\n  Review the patch.\n  Check edge cases.\nmodel: locked-model\n"
        "reasoning_effort: high\nmax_concurrent: 4\n---\nAlways inspect the affected tests first.\n",
        encoding="utf-8",
    )
    client = start_server((home, root, env))
    try:
        spawned = client.call("spawn_agent", {
            "task": "Find correctness bugs.", "agent": "reviewer", "model": "spawn-model",
            "reasoning_effort": "low", "max_concurrent": 8,
        })
        assert spawned["agent"] == "reviewer"
        assert spawned["description"] == "Review the patch.\nCheck edge cases.\n"
        assert client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})["status"] == "completed"
        observed = _observe(home, spawned["session_id"])
        assert observed["config"]["model"] == "locked-model"
        assert observed["config"]["reasoning_effort"] == "high"
        assert observed["config"]["provider"] == "openai-chat"
        assert observed["config"]["api_base"] == "https://api.example.test/v1"
        assert observed["config"]["api_key_env"] == "EXAMPLE_API_KEY"
        assert observed["cwd"] == str(workdir)
        assert "Always inspect the affected tests first." in observed["task_file"]
        assert "Find correctness bugs." in observed["task_file"]
        assert "Use the global instructions." not in observed["task_file"]
        info = json.loads((Path(spawned["session_path"]) / "session.json").read_text())
        assert info["depth"] == 1
        assert info["parent_id"] == "root-session"
        assert info["root_id"] == "root-session"
        assert info["max_concurrent"] == 4
    finally:
        client.close()


def test_global_agent_definition_and_spawn_overrides_inherit_parent_defaults(settings_runtime):
    home, root, workdir, env = settings_runtime
    agents = home / "agents"
    agents.mkdir()
    (agents / "fast.md").write_text(
        "---\nname: fast\ndescription: Quick scan\n---\nKeep the review focused.\n", encoding="utf-8")
    client = start_server((home, root, env))
    try:
        spawned = client.call("spawn_agent", {
            "task": "Inspect one module.", "agent": "fast", "model": "spawn-model",
            "reasoning_effort": "low", "workdir": str(workdir),
        })
        assert client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})["status"] == "completed"
        observed = _observe(home, spawned["session_id"])
        assert observed["config"]["model"] == "spawn-model"
        assert observed["config"]["reasoning_effort"] == "low"
        assert observed["config"]["provider"] == "openai-chat"
        assert observed["config"]["api_base"] == "https://api.example.test/v1"
        assert observed["config"]["api_key_env"] == "EXAMPLE_API_KEY"
        assert observed["cwd"] == str(workdir)
        assert "Keep the review focused." in observed["task_file"]
        assert spawned["max_concurrent"] == 3
    finally:
        client.close()


def test_spawn_does_not_invent_reasoning_effort_when_parent_has_none(settings_runtime):
    home, root, _, env = settings_runtime
    config_path = root / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["reasoning_effort"] = None
    config_path.write_text(json.dumps(config), encoding="utf-8")

    client = start_server((home, root, env))
    try:
        spawned = client.call("spawn_agent", {"task": "Use the model's default reasoning settings."})
        assert spawned["status"] in {"running", "completed"}
        observed = _observe(home, spawned["session_id"])
        assert "--effort" not in observed["args"]
    finally:
        client.close()


def test_spawn_omits_effort_override_when_freehand_metadata_has_no_levels(settings_runtime):
    home, _, _, env = settings_runtime
    client = start_server((home, home / "sessions" / "root-session", env))
    try:
        spawned = client.call("spawn_agent", {
            "task": "Reply with pong.",
            "model": "qwen4-35b-a3b-130k",
            "reasoning_effort": "medium",
        })

        assert spawned["status"] in {"running", "completed"}
        result = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        assert result["status"] == "completed"
        observed = _observe(home, result["session_id"])
        assert "--effort" not in observed["args"]
        assert "FreeHand reports no configurable reasoning-effort levels" in result["warning"]
        assert "not passing requested value 'medium' as a CLI override" in result["warning"]
    finally:
        client.close()


def test_spawn_maps_requested_effort_to_a_supported_service_value(settings_runtime):
    home, root, _, env = settings_runtime
    config_path = root / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["api_base"] = "https://effort-enabled.example/v1"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    client = start_server((home, root, env))
    try:
        spawned = client.call("spawn_agent", {
            "task": "Reply with pong.",
            "model": "qwen4-35b-a3b-130k",
            "reasoning_effort": "medium",
        })
        result = client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})

        assert result["status"] == "completed"
        observed = _observe(home, result["session_id"])
        effort_index = observed["args"].index("--effort")
        assert observed["args"][effort_index + 1] == "xhigh"
        assert "mapped requested value 'medium' to 'xhigh'" in result["warning"]
    finally:
        client.close()


def test_agent_files_validate_names_and_do_not_create_children_on_invalid_workdir(settings_runtime):
    home, root, workdir, env = settings_runtime
    client = start_server((home, root, env))
    try:
        result = client.request("tools/call", {"name": "spawn_agent", "arguments": {
            "task": "No child", "agent": "../secret", "workdir": str(workdir),
        }})["result"]
        assert result["isError"] is True
        assert "agent name" in result["content"][0]["text"]
        invalid_workdir = client.request("tools/call", {"name": "spawn_agent", "arguments": {
            "task": "No child", "workdir": "relative/path",
        }})["result"]
        assert invalid_workdir["isError"] is True
        assert "absolute path" in invalid_workdir["content"][0]["text"]
        assert client.call("list_agents")["agents"] == []
    finally:
        client.close()


def test_depth_and_concurrency_limits_use_session_settings(settings_runtime):
    home, root, workdir, env = settings_runtime
    config = json.loads((root / "config.json").read_text())
    config["subagents"] = {"max_depth": 1, "max_concurrent": 1}
    (root / "config.json").write_text(json.dumps(config))
    client = start_server((home, root, env))
    try:
        spawned = client.call("spawn_agent", {"task": "HOLD first child"})
        denied = client.request("tools/call", {"name": "spawn_agent", "arguments": {"task": "second child"}})["result"]
        assert denied["isError"] is True
        assert "concurrency limit 1" in denied["content"][0]["text"]
        stopped = client.call("stop_agent", {"agent_id": spawned["agent_id"]})
        assert stopped["status"] == "stopped"
    finally:
        client.close()

    nested_env = env.copy()
    nested_env["FREEHAND_SESSION"] = str(home / "sessions" / spawned["session_id"])
    nested = start_server((home, root, nested_env))
    try:
        denied = nested.request("tools/call", {"name": "spawn_agent", "arguments": {"task": "too deep"}})["result"]
        assert denied["isError"] is True
        assert "maximum nesting depth 1" in denied["content"][0]["text"]
    finally:
        nested.close()


def test_agent_or_spawn_can_raise_tree_budget(settings_runtime):
    home, root, workdir, env = settings_runtime
    config = json.loads((root / "config.json").read_text())
    config["subagents"] = {"max_depth": 1, "max_concurrent": 1}
    (root / "config.json").write_text(json.dumps(config))
    agents = home / "agents"
    agents.mkdir()
    (agents / "parallel.md").write_text("---\nname: parallel\nmax_concurrent: 2\n---\n", encoding="utf-8")
    client = start_server((home, root, env))
    try:
        first = client.call("spawn_agent", {"task": "HOLD first", "agent": "parallel"})
        second = client.call("spawn_agent", {"task": "HOLD second", "max_concurrent": 3})
        assert first["status"] == "running"
        assert second["status"] == "running"
        assert len(client.call("list_agents")["agents"]) == 2
        client.call("stop_agent", {"agent_id": first["agent_id"]})
        client.call("stop_agent", {"agent_id": second["agent_id"]})
    finally:
        client.close()


def test_nested_server_uses_shared_root_depth_and_concurrency_ledger(settings_runtime):
    home, root, workdir, env = settings_runtime
    config = json.loads((root / "config.json").read_text())
    config["subagents"] = {"max_depth": 2, "max_concurrent": 2}
    (root / "config.json").write_text(json.dumps(config))
    root_client = start_server((home, root, env))
    nested_client = None
    try:
        first = root_client.call("spawn_agent", {"task": "HOLD first branch"})
        child_session = home / "sessions" / first["session_id"]
        assert json.loads((child_session / "session.json").read_text())["depth"] == 1
        nested_env = env.copy()
        nested_env["FREEHAND_SESSION"] = str(child_session)
        nested_client = start_server((home, child_session, nested_env))
        second = nested_client.call("spawn_agent", {"task": "HOLD second branch"})
        assert second["status"] == "running"
        denied = root_client.request("tools/call", {"name": "spawn_agent", "arguments": {
            "task": "third branch",
        }})["result"]
        assert denied["isError"] is True
        assert "concurrency limit 2" in denied["content"][0]["text"]
        assert len(root_client.call("list_agents")["agents"]) == 2
        root_client.call("stop_agent", {"agent_id": first["agent_id"]})
        records = root_client.call("list_agents")["agents"]
        assert {item["agent_id"]: item["status"] for item in records} == {
            first["agent_id"]: "stopped", second["agent_id"]: "stopped",
        }
    finally:
        if nested_client:
            nested_client.close()
        root_client.close()


def test_root_server_shutdown_kills_nested_process_groups(settings_runtime):
    home, root, workdir, env = settings_runtime
    config = json.loads((root / "config.json").read_text())
    config["subagents"] = {"max_depth": 2, "max_concurrent": 2}
    (root / "config.json").write_text(json.dumps(config))
    root_client = start_server((home, root, env))
    nested_client = None
    try:
        first = root_client.call("spawn_agent", {"task": "HOLD first branch"})
        child_session = home / "sessions" / first["session_id"]
        nested_env = env.copy()
        nested_env["FREEHAND_SESSION"] = str(child_session)
        nested_client = start_server((home, child_session, nested_env))
        second = nested_client.call("spawn_agent", {"task": "HOLD second branch"})
        assert second["status"] == "running"
        state_path = next((home / "subagents").rglob("state.json"))
        state = json.loads(state_path.read_text())
        pids = [record["pgid"] for record in state["agents"].values()]
        root_client.close()
        service_key = hashlib.sha256(os.fsencode(str(root.resolve()))).hexdigest()[:24]
        tmux_wrapper = Path(env["PATH"].split(os.pathsep, 1)[0]) / "tmux"
        killed = subprocess.run(
            [str(tmux_wrapper), "-f", "/dev/null", "-L", "freehand-subagents-supervisor",
             "kill-session", "-t", "fhsa-" + service_key],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, check=False,
        )
        assert killed.returncode == 0, killed.stderr
        assert _eventually(lambda: all(not _pid_is_running(pid) for pid in pids))
        assert _eventually(
            lambda: all(record.get("status") == "stopped" for record in
                        json.loads(state_path.read_text())["agents"].values()),
            timeout=5,
        )
        state = json.loads(state_path.read_text())
        statuses = {
            agent_id: {
                "status": record.get("status"),
                "worker_active": record.get("worker_active"),
                "owner_session": record.get("owner_session"),
                "pid": record.get("pid"),
                "pgid": record.get("pgid"),
            }
            for agent_id, record in state["agents"].items()
        }
        assert all(record["status"] == "stopped" for record in state["agents"].values()), (
            "root shutdown left nested agent records unstopped after killing their process groups: "
            + json.dumps(statuses, sort_keys=True)
        )
    finally:
        if nested_client:
            nested_client.close()


def test_late_nested_worker_exit_cannot_replace_root_shutdown_status(settings_runtime):
    home, root, workdir, env = settings_runtime
    supervisor = AgentSupervisor(environ=env)
    agent_id = "agent-late-exit"
    supervisor.records[agent_id] = {
        "agent_id": agent_id,
        "task": "interrupted nested child",
        "status": "stopped",
        "worker_active": False,
        "result": "stopped",
        "error": "server shutdown",
        "queued_messages": [],
        "updated_at": 0,
    }
    supervisor._baseline = {}
    supervisor.ready_events[agent_id] = threading.Event()
    supervisor.stop_events[agent_id] = threading.Event()
    supervisor._run_child = lambda _agent_id, _task, _resume_id: (-signal.SIGKILL, "unknown", "")
    supervisor._refresh_state_locked = lambda: None

    supervisor._worker(agent_id, "interrupted nested child", None)

    assert supervisor.records[agent_id]["status"] == "stopped", (
        "a late nested worker overwrote the root server's final stopped state with "
        + repr(supervisor.records[agent_id])
    )


def test_state_merge_keeps_concurrent_shutdown_fields(settings_runtime):
    home, root, _, env = settings_runtime
    supervisor = AgentSupervisor(environ=env)
    agent_id = "agent-concurrent-state"
    baseline = {
        "agent_id": agent_id,
        "status": "running",
        "worker_active": True,
        "pid": 4242,
        "pgid": 4242,
        "returncode": None,
    }
    supervisor.records[agent_id] = json.loads(json.dumps(baseline))
    supervisor._baseline = {agent_id: json.loads(json.dumps(baseline))}
    concurrent = json.loads(json.dumps(baseline))
    concurrent["status"] = "stopping"
    supervisor.state_path.parent.mkdir(parents=True, exist_ok=True)
    supervisor.state_path.write_text(json.dumps({
        "version": 1,
        "root_session": str(root),
        "agents": {agent_id: concurrent},
    }), encoding="utf-8")

    supervisor.records[agent_id].update(pid=None, pgid=None, returncode=-signal.SIGTERM)
    supervisor._save_locked()

    saved = json.loads(supervisor.state_path.read_text())["agents"][agent_id]
    assert saved["status"] == "stopping", "stale child save overwrote the root shutdown status"
    assert saved["pid"] is None and saved["pgid"] is None and saved["returncode"] == -signal.SIGTERM


def test_fork_context_copies_only_selected_freehand_transcript(settings_runtime):
    home, root, workdir, env = settings_runtime
    parent_transcript = {"items": [
        {"role": "user", "content": "Earlier root request"},
        {"role": "assistant", "content": "Relevant prior finding"},
    ]}
    (root / "transcript.json").write_text(json.dumps(parent_transcript), encoding="utf-8")
    client = start_server((home, root, env))
    try:
        spawned = client.call("spawn_agent", {"task": "Continue this analysis.", "fork_context": True})
        client.call("wait_agent", {"agent_id": spawned["agent_id"], "timeout_s": 5})
        observed = _observe(home, spawned["session_id"])
        assert observed["transcript"] == parent_transcript
        task_arg = observed["args"][observed["args"].index("-p") + 1]
        assert "Continue this analysis." in task_arg
    finally:
        client.close()
