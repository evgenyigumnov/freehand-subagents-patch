"""Lifecycle scenarios for detached supervisor daemons."""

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

import pytest

from freehand_subagent_patch.server import supervisor_service
from freehand_subagent_patch.server.ipc import IPCRemoteError, call_tool, health_check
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
    return supervisor_service.ensure_service(environ=env)


def test_service_starts_detached_daemon_with_private_socket_and_log(isolated_runtime):
    home, root, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "5"

    handle = _ensure_service(env)

    assert handle.session_path == root.resolve()
    assert handle.socket_path.is_socket()
    assert stat.S_IMODE(handle.socket_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(handle.socket_path.parent.stat().st_mode) == 0o700
    assert not list(home.rglob("bootstrap-*.json"))

    health = health_check(handle.socket_path, timeout_s=2)
    assert health["session_path"] == str(root.resolve())
    assert health["service_key"] == handle.service_key
    assert os.getsid(health["pid"]) == health["pid"]
    assert stat.S_IMODE((handle.socket_path.parent / "daemon.log").stat().st_mode) == 0o600


def test_service_starts_when_path_has_no_external_commands(isolated_runtime, tmp_path):
    _, _, env = isolated_runtime
    no_external_commands = tmp_path / "empty-path"
    no_external_commands.mkdir()
    env["PATH"] = str(no_external_commands)

    handle = _ensure_service(env)

    assert call_tool(handle.socket_path, "list_agents", {}) == {"agents": []}
    assert os.getsid(health_check(handle.socket_path, timeout_s=2)["pid"]) > 0


def test_service_reuses_daemon_and_idle_restart_keeps_tree_owner_id(isolated_runtime):
    _, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "0.25"

    first = _ensure_service(env)
    first_health = health_check(first.socket_path, timeout_s=2)
    second = _ensure_service(env)
    second_health = health_check(second.socket_path, timeout_s=2)
    assert second.socket_path == first.socket_path
    assert second_health["pid"] == first_health["pid"]
    assert second_health["tree_owner_id"] == first_health["tree_owner_id"]
    assert _eventually(lambda: not _pid_is_running(first_health["pid"]), timeout=5), "idle daemon did not exit"

    restarted = _ensure_service(env)
    restarted_health = health_check(restarted.socket_path, timeout_s=2)
    assert restarted_health["pid"] != first_health["pid"]
    assert restarted_health["tree_owner_id"] == first_health["tree_owner_id"]


def test_concurrent_service_startup_creates_only_one_daemon(isolated_runtime):
    _, _, env = isolated_runtime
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
    assert len({health_check(handle.socket_path, timeout_s=2)["pid"] for handle in handles}) == 1


def test_interprocess_service_startup_lock_creates_only_one_daemon(isolated_runtime):
    _, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "5"
    script = (
        "import json; "
        "from freehand_subagent_patch.server.supervisor_service import ensure_service; "
        "handle = ensure_service(); "
        "print(json.dumps({'socket_path': str(handle.socket_path)}))"
    )

    def start_service():
        return subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1], env=env,
                              text=True, capture_output=True, timeout=20, check=False)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _index: start_service(), range(4)))

    assert all(result.returncode == 0 for result in results), [result.stderr for result in results]
    handles = [json.loads(result.stdout) for result in results]
    assert len({handle["socket_path"] for handle in handles}) == 1
    service_pid = health_check(handles[0]["socket_path"], timeout_s=2)["pid"]
    assert service_pid > 1


def test_active_child_survives_idle_window_and_daemon_shutdown_cleans_it(isolated_runtime):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "0.2"
    handle = _ensure_service(env)
    daemon_pid = health_check(handle.socket_path, timeout_s=2)["pid"]
    spawned = call_tool(handle.socket_path, "spawn_agent", {"task": "HOLD while supervisor is idle"})
    pid_file = home / (spawned["session_id"] + ".grandchild.pid")
    assert _eventually(pid_file.exists), "fake child did not start"
    grandchild = int(pid_file.read_text())

    time.sleep(0.7)
    assert _pid_is_running(grandchild), "daemon idle monitor stopped active child work"
    assert _pid_is_running(daemon_pid), "daemon exited while it still owned active work"
    rows = call_tool(handle.socket_path, "list_agents", {})["agents"]
    assert next(item for item in rows if item["agent_id"] == spawned["agent_id"])["status"] == "running"

    os.kill(daemon_pid, signal.SIGTERM)
    assert _eventually(lambda: not _pid_is_running(grandchild), timeout=5), (
        "graceful daemon shutdown did not clean up the owned process group"
    )
    state_path = next((home / "subagents").rglob("state.json"))
    assert _eventually(lambda: json.loads(state_path.read_text())["agents"][spawned["agent_id"]]["status"] == "stopped")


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
    assert _eventually(lambda: not _pid_is_running(daemon_pid), timeout=5), "hard-killed daemon remained alive"
    assert _pid_is_running(grandchild), "test did not leave an orphan to be recovered"

    restarted = _ensure_service(env)
    restarted_health = health_check(restarted.socket_path, timeout_s=2)
    assert restarted_health["pid"] != daemon_pid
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
    assert nested_service.socket_path != root_service.socket_path
    root_health = health_check(root_service.socket_path, timeout_s=2)
    nested_health = health_check(nested_service.socket_path, timeout_s=2)
    assert root_health["tree_owner_id"] == nested_health["tree_owner_id"]

    with pytest.raises(IPCRemoteError, match="tree concurrency limit 2"):
        call_tool(root_service.socket_path, "spawn_agent", {"task": "third branch"})

    pid_files = [home / (item["session_id"] + ".grandchild.pid") for item in (first, second)]
    assert _eventually(lambda: all(path.exists() for path in pid_files))
    pids = [int(path.read_text()) for path in pid_files]
    os.kill(root_health["pid"], signal.SIGTERM)
    assert _eventually(lambda: all(not _pid_is_running(pid) for pid in pids), timeout=5), (
        "root daemon shutdown did not stop nested process groups"
    )
    state_path = next((home / "subagents").rglob("state.json"))
    assert _eventually(lambda: all(
        json.loads(state_path.read_text())["agents"][agent_id]["status"] == "stopped"
        for agent_id in (first["agent_id"], second["agent_id"])
    ))


def test_tools_call_starts_daemon_without_external_commands(isolated_runtime, tmp_path):
    home, _, env = isolated_runtime
    env["FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S"] = "5"
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    env["PATH"] = str(empty_path)
    client = start_server(isolated_runtime, env=env)
    try:
        assert client.call("list_agents") == {"agents": []}
        assert _eventually(lambda: bool(_unix_sockets(home))), (
            "tools/call returned without creating the per-session Unix IPC socket"
        )
        socket_path = _unix_sockets(home)[0]
        health = health_check(socket_path, timeout_s=2)
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
        client.close()
        assert _pid_is_running(health["pid"]), "adapter EOF stopped the detached supervisor daemon"
    finally:
        client.close()
