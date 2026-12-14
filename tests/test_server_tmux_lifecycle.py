"""Shared isolated tmux runtime for supervisor lifecycle E2E cases."""

import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from freehand_subagent_patch.server.ipc import IPCRemoteError, call_tool, health_check
from freehand_subagent_patch.server.tmux_service import TmuxServiceError
from freehand_subagent_patch.server import tmux_service
from test_server_protocol import _create_runtime, _eventually, _pid_is_running, start_server


@pytest.fixture
def isolated_runtime(tmp_path):
    runtime, cleanup = _create_runtime(tmp_path, short_home=True)
    try:
        yield runtime
    finally:
        cleanup()


def _unix_sockets(home):
    sockets = []
    for path in home.rglob("*"):
        try:
            if stat.S_ISSOCK(path.lstat().st_mode):
                sockets.append(path)
        except FileNotFoundError:
            continue
    return sockets


def _ensure_service(env):
    from freehand_subagent_patch.server.tmux_service import ensure_service

    return ensure_service(environ=env)


def _tmux(env, server_name, *arguments):
    tmux = Path(env["PATH"].split(os.pathsep, 1)[0]) / "tmux"
    command_env = env.copy()
    command_env.pop("TMUX", None)
    return subprocess.run([str(tmux), "-L", server_name, *arguments], env=command_env,
                          text=True, capture_output=True, timeout=3, check=False)


def _session_exists(env, handle):
    return _tmux(env, handle.tmux_server_name, "has-session", "-t", handle.tmux_session_name).returncode == 0


def test_service_starts_detached_daemon_with_private_bootstrap(isolated_runtime):
    home, root, env = isolated_runtime
    env["TMUX"] = "user-default:1.0"
    env["PROVIDER_SECRET_FOR_TEST"] = "stage3-secret-value"

    handle = _ensure_service(env)

    assert handle.session_path == root.resolve()
    assert handle.socket_path.is_socket()
    assert stat.S_IMODE(handle.socket_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(handle.socket_path.parent.stat().st_mode) == 0o700
    assert not list(home.rglob("bootstrap-*.json")), "daemon did not remove its environment bootstrap"

    health = health_check(handle.socket_path, timeout_s=2)
    assert health["session_path"] == str(root.resolve())
    assert health["service_key"] == handle.service_key
    assert _session_exists(env, handle)

    log_path = Path(env["FREEHAND_TEST_TMUX_LOG"])
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert rows and all("-L" in row["args"] for row in rows)
    assert all(row["args"][row["args"].index("-L") + 1] not in {"default", "my"} for row in rows)
    assert all(not row["tmux_env_present"] for row in rows), "TMUX leaked into a service command environment"
    assert all("stage3-secret-value" not in repr(row["args"]) for row in rows)

    panes = _tmux(env, handle.tmux_server_name, "list-panes", "-t", handle.tmux_session_name,
                  "-F", "#{pane_start_command}")
    assert panes.returncode == 0 and panes.stdout.strip()
    assert "stage3-secret-value" not in panes.stdout

    global_env = _tmux(env, handle.tmux_server_name, "show-environment", "-g")
    assert "stage3-secret-value" not in global_env.stdout


def test_service_reports_missing_or_too_old_tmux(isolated_runtime, monkeypatch):
    _, _, env = isolated_runtime
    monkeypatch.setattr(tmux_service.shutil, "which", lambda *_args, **_kwargs: None)
    with pytest.raises(TmuxServiceError, match="tmux is required"):
        tmux_service.ensure_service(environ=env)

    monkeypatch.setattr(tmux_service.shutil, "which", lambda *_args, **_kwargs: "/fake/tmux")
    monkeypatch.setattr(
        tmux_service.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="tmux 2.5\n", stderr=""),
    )
    with pytest.raises(TmuxServiceError, match="tmux 2.6 or newer is required"):
        tmux_service.ensure_service(environ=env)


def test_service_reuses_daemon_and_idle_restart_keeps_tree_owner_id(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "0.25"

    first = _ensure_service(env)
    first_health = health_check(first.socket_path, timeout_s=2)
    second = _ensure_service(env)
    assert second.socket_path == first.socket_path
    assert second.tmux_session_name == first.tmux_session_name
    assert health_check(second.socket_path, timeout_s=2)["tree_owner_id"] == first_health["tree_owner_id"]

    log_path = Path(env["FREEHAND_TEST_TMUX_LOG"])
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    starts = [row for row in rows if "new-session" in row["args"]]
    assert len(starts) == 1, f"one session started more than one daemon: {starts!r}"
    assert _eventually(lambda: not _session_exists(env, first), timeout=5), "idle daemon did not exit"

    restarted = _ensure_service(env)
    restarted_health = health_check(restarted.socket_path, timeout_s=2)
    assert restarted.tmux_session_name == first.tmux_session_name
    assert restarted_health["tree_owner_id"] == first_health["tree_owner_id"]
    assert _session_exists(env, restarted)


def test_concurrent_service_startup_creates_only_one_daemon(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "5"
    handles = []
    errors = []

    def start():
        try:
            handles.append(_ensure_service(env))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=start) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)

    assert not errors, errors
    assert all(not worker.is_alive() for worker in workers)
    assert len({handle.socket_path for handle in handles}) == 1
    assert len({handle.tmux_session_name for handle in handles}) == 1
    rows = [json.loads(line) for line in Path(env["FREEHAND_TEST_TMUX_LOG"]).read_text().splitlines()]
    starts = [row for row in rows if "new-session" in row["args"]]
    assert len(starts) == 1, f"concurrent startup launched duplicate daemon sessions: {starts!r}"
    assert _session_exists(env, handles[0])


def test_interprocess_service_startup_lock_creates_only_one_daemon(isolated_runtime):
    _, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "5"
    script = (
        "import json; "
        "from freehand_subagent_patch.server.tmux_service import ensure_service; "
        "handle = ensure_service(); "
        "print(json.dumps({'socket_path': str(handle.socket_path), "
        "'session_name': handle.tmux_session_name}))"
    )

    def start_service():
        return subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1], env=env,
                              text=True, capture_output=True, timeout=20, check=False)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _index: start_service(), range(4)))

    assert all(result.returncode == 0 for result in results), [result.stderr for result in results]
    handles = [json.loads(result.stdout) for result in results]
    assert len({handle["socket_path"] for handle in handles}) == 1
    assert len({handle["session_name"] for handle in handles}) == 1

    rows = [json.loads(line) for line in Path(env["FREEHAND_TEST_TMUX_LOG"]).read_text().splitlines()]
    starts = [row for row in rows if "new-session" in row["args"]]
    assert len(starts) == 1, f"concurrent processes launched duplicate daemon sessions: {starts!r}"


def test_active_child_survives_idle_window_and_tmux_session_shutdown_cleans_it(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "0.2"
    handle = _ensure_service(env)
    spawned = call_tool(handle.socket_path, "spawn_agent", {"task": "HOLD while supervisor is idle"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists), "fake child did not start"
    grandchild = int(pid_file.read_text())

    time.sleep(0.7)
    assert _pid_is_running(grandchild), "daemon idle monitor stopped active child work"
    assert _session_exists(env, handle), "daemon exited while it still owned active work"
    rows = call_tool(handle.socket_path, "list_agents", {})["agents"]
    assert next(item for item in rows if item["agent_id"] == spawned["agent_id"])["status"] == "running"

    killed = _tmux(env, handle.tmux_server_name, "kill-session", "-t", handle.tmux_session_name)
    assert killed.returncode == 0, killed.stderr
    assert _eventually(lambda: not _pid_is_running(grandchild), timeout=5), (
        "tmux session SIGHUP did not clean up the owned process group"
    )
    state_path = next((home / "subagents").rglob("state.json"))
    assert _eventually(lambda: json.loads(state_path.read_text())["agents"][spawned["agent_id"]]["status"] == "stopped")


def test_killing_dedicated_tmux_server_cleans_active_children_without_default_server_calls(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "30"
    handle = _ensure_service(env)
    spawned = call_tool(handle.socket_path, "spawn_agent", {"task": "HOLD while dedicated server stops"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists), "fake child did not start"
    grandchild = int(pid_file.read_text())
    state_path = next((home / "subagents").rglob("state.json"))

    killed = _tmux(env, handle.tmux_server_name, "kill-server")
    assert killed.returncode == 0, killed.stderr
    assert _eventually(lambda: not _pid_is_running(grandchild), timeout=5), (
        "killing the dedicated tmux server did not clean up the owned process group"
    )
    assert _eventually(lambda: json.loads(state_path.read_text())["agents"][spawned["agent_id"]]["status"] == "stopped")

    rows = [json.loads(line) for line in Path(env["FREEHAND_TEST_TMUX_LOG"]).read_text().splitlines()]
    commands = [row["args"] for row in rows]
    assert all("-L" in args for args in commands)
    assert all(args[args.index("-L") + 1] == handle.tmux_server_name for args in commands)
    assert any("kill-server" in args for args in commands)


def test_daemon_restart_reaps_process_groups_owned_by_dead_pid(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "30"
    first = _ensure_service(env)
    spawned = call_tool(first.socket_path, "spawn_agent", {"task": "HOLD across hard daemon crash"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists), "fake child did not start"
    grandchild = int(pid_file.read_text())
    daemon_pid = health_check(first.socket_path, timeout_s=2)["pid"]

    os.kill(daemon_pid, signal.SIGKILL)
    assert _eventually(lambda: not _session_exists(env, first), timeout=5), "tmux kept a dead daemon session"
    assert _pid_is_running(grandchild), "test did not leave an orphan to be recovered"

    restarted = _ensure_service(env)
    assert restarted.tmux_session_name == first.tmux_session_name
    assert _eventually(lambda: not _pid_is_running(grandchild), timeout=5), (
        "startup did not reap the process group from the dead supervisor generation"
    )
    state_path = next((home / "subagents").rglob("state.json"))
    record = json.loads(state_path.read_text())["agents"][spawned["agent_id"]]
    assert record["status"] == "stopped"
    assert record["error"] == "server restarted"


def test_root_and_nested_daemons_share_limits_tree_identity_and_shutdown(isolated_runtime):
    home, root, env = isolated_runtime
    config_path = root / "config.json"
    config = json.loads(config_path.read_text())
    config["subagents"] = {"max_depth": 2, "max_concurrent": 2}
    config_path.write_text(json.dumps(config))
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "30"
    root_service = _ensure_service(env)
    first = call_tool(root_service.socket_path, "spawn_agent", {"task": "HOLD root branch"})
    nested_session = home / "sessions" / first["session_id"]
    nested_config_path = nested_session / "config.json"
    nested_config = json.loads(nested_config_path.read_text())
    nested_config["model"] = "test-model"
    nested_config_path.write_text(json.dumps(nested_config))

    nested_env = env.copy()
    nested_env["FREEHAND_SESSION"] = str(nested_session)
    nested_service = _ensure_service(nested_env)
    second = call_tool(nested_service.socket_path, "spawn_agent", {"task": "HOLD nested branch"})
    assert nested_service.tmux_session_name != root_service.tmux_session_name
    root_health = health_check(root_service.socket_path, timeout_s=2)
    nested_health = health_check(nested_service.socket_path, timeout_s=2)
    assert root_health["tree_owner_id"] == nested_health["tree_owner_id"]

    with pytest.raises(IPCRemoteError, match="tree concurrency limit 2"):
        call_tool(root_service.socket_path, "spawn_agent", {"task": "third branch"})

    pid_files = [home / (item["session_id"] + ".grandchild.pid") for item in (first, second)]
    assert _eventually(lambda: all(path.exists() for path in pid_files))
    pids = [int(path.read_text()) for path in pid_files]
    killed = _tmux(env, root_service.tmux_server_name, "kill-session", "-t", root_service.tmux_session_name)
    assert killed.returncode == 0, killed.stderr
    assert _eventually(lambda: all(not _pid_is_running(pid) for pid in pids), timeout=5), (
        "root daemon shutdown did not stop nested process groups"
    )
    state_path = next((home / "subagents").rglob("state.json"))
    assert _eventually(lambda: all(
        json.loads(state_path.read_text())["agents"][agent_id]["status"] == "stopped"
        for agent_id in (first["agent_id"], second["agent_id"])
    ))


def test_tools_call_starts_private_ipc_and_detached_tmux_daemon(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "5"
    client = start_server(isolated_runtime)
    try:
        assert client.call("list_agents") == {"agents": []}
        assert _eventually(lambda: bool(_unix_sockets(home))), (
            "tools/call returned without creating the per-session Unix IPC socket"
        )
        socket_path = _unix_sockets(home)[0]
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700

        log_path = Path(env["FREEHAND_TEST_TMUX_LOG"])
        assert _eventually(log_path.exists), "tools/call did not start a tmux supervisor service"
        commands = [json.loads(line)["args"] for line in log_path.read_text(encoding="utf-8").splitlines()]
        starts = [args for args in commands if "new-session" in args or "new" in args]
        assert starts, f"no tmux session was started: {commands!r}"
        assert all("-L" in args for args in commands)
        assert all(args[args.index("-L") + 1] not in {"default", "my"} for args in commands)
        assert any("-d" in args for args in starts)

        client.close()
        name = next(args[args.index("-L") + 1] for args in starts)
        tmux = Path(env["PATH"].split(os.pathsep, 1)[0]) / "tmux"
        listed = subprocess.run(
            [str(tmux), "-L", name, "list-sessions", "-F", "#{session_name}"],
            env=env, text=True, capture_output=True, timeout=3, check=False,
        )
        assert listed.returncode == 0 and listed.stdout.strip(), (
            "adapter EOF removed the detached supervisor session"
        )
    finally:
        client.close()
