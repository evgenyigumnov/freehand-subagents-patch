"""Launch and supervise unmodified FreeHand CLI child sessions."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .agentfiles import AgentDefinition, load_agent_definition

try:
    import fcntl
except ImportError:  # pragma: no cover - the supported installation is Ubuntu
    fcntl = None


ACTIVE_STATUSES = {"starting", "running", "queued", "stopping"}
MAX_RESULT_CHARS = 8192
MAX_TASK_CHARS = 512
MAX_ACTIVITY_EVENTS = 100
MAX_ACTIVITY_TEXT_CHARS = 320
MAX_ACTIVITY_COMMAND_CHARS = 240
MAX_ACTIVITY_RAW_TEXT_CHARS = 2048
DEFAULT_ACTIVITY_LIMIT = 20
MAX_ACTIVITY_LIMIT = 50
ACTIVITY_TEXT_FLUSH_INTERVAL_S = 0.5
DEFAULT_WAIT_TIMEOUT_S = 10.0
MAX_WAIT_TIMEOUT_S = 30.0
REASONING_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}
REASONING_EFFORT_ORDER = ("none", "low", "medium", "high", "xhigh", "max")
_MISSING = object()
_ACTIVITY_EVENT_TYPES = {"text", "model_call", "tool_start", "tool_end"}
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(\b[\w.-]*(?:api[_-]?(?:key|token)|access[_-]?token|token|auth(?:orization)?|password|passwd|"
    r"secret|credential)[\w.-]*\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_BEARER_CREDENTIAL = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_KNOWN_CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}|"
    r"AKIA[0-9A-Z]{16})\b"
)


def _activity_preview(value: str, max_chars: int) -> str:
    """Return a short, single-line preview with common credential forms removed."""
    text = _CONTROL_CHARS.sub(" ", value)
    text = _BEARER_CREDENTIAL.sub("Bearer [redacted]", text)
    text = _CREDENTIAL_ASSIGNMENT.sub(lambda match: match.group(1) + "[redacted]", text)
    text = _KNOWN_CREDENTIAL.sub("[redacted]", text)
    text = " ".join(text.split())
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text


class SupervisorError(ValueError):
    """An invalid supervisor operation or unavailable FreeHand executable."""


def _fit_effort(effort: str, supported: list[str]) -> str:
    """Match FreeHand's nearest-level rule when the service publishes a non-empty set."""
    choices = [value for value in supported if value in REASONING_EFFORT_ORDER and value != "none"]
    if not choices:
        choices = [value for value in supported if value in REASONING_EFFORT_ORDER]
    if not choices:
        return effort
    requested_index = REASONING_EFFORT_ORDER.index(effort)
    return min(
        choices,
        key=lambda value: (
            abs(REASONING_EFFORT_ORDER.index(value) - requested_index),
            -REASONING_EFFORT_ORDER.index(value),
        ),
    )


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, str(path))
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _terminate_group(pgid: int | None, sig: int) -> None:
    if not pgid or pgid <= 1:
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _group_exists(pgid: int | None) -> bool:
    if not pgid or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _process_start_time(pid: int) -> str | None:
    """Return Linux's process start-time tick count, which distinguishes reused PIDs."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return None
    # The comm field is parenthesized and may itself contain spaces or parentheses.
    fields = stat[stat.rfind(")") + 2 :].split()
    # The first field here is proc stat field 3 (state); starttime is field 22.
    return fields[19] if len(fields) > 19 else None


def _process_matches(pid: Any, start_time: Any) -> bool:
    if type(pid) is not int or pid <= 1:
        return False
    observed = _process_start_time(pid)
    if isinstance(start_time, str) and start_time and observed is not None:
        return observed == start_time
    # /proc is available on the supported Ubuntu target. Keep a liveness fallback for
    # environments that do not expose it, while persisted Linux start times still guard
    # against PID reuse wherever they are available.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cleanup_group(pgid: int | None, grace_s: float) -> None:
    if not _group_exists(pgid):
        return
    _terminate_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while _group_exists(pgid) and time.monotonic() < deadline:
        time.sleep(0.02)
    if _group_exists(pgid):
        _terminate_group(pgid, signal.SIGKILL)


class AgentSupervisor:
    """Owns child processes and persisted agent records for one FreeHand session."""

    def __init__(self, environ: dict[str, str] | None = None, shutdown_grace_s: float = 0.25) -> None:
        self.environ = dict(os.environ if environ is None else environ)
        raw_home = self.environ.get("FREEHAND_HOME") or str(Path.home() / ".freehand")
        self.home = Path(raw_home).expanduser().resolve()
        self.environ["FREEHAND_HOME"] = str(self.home)
        raw_session = (self.environ.get("FREEHAND_SESSION") or "").strip()
        if not raw_session:
            raise SupervisorError("FREEHAND_SESSION is required; register this server with --env FREEHAND_SESSION='${FREEHAND_SESSION}'.")
        session_path = Path(raw_session).expanduser()
        if not session_path.is_absolute():
            session_path = self.home / "sessions" / session_path
        self.current_session = session_path.resolve()
        self.current_session_id = self.current_session.name
        current_info = _read_json(self.current_session / "session.json", {})
        current_info = current_info if isinstance(current_info, dict) else {}
        self.current_info = current_info
        self.server_pid = os.getpid()
        self.server_start_time = _process_start_time(self.server_pid)
        self.server_instance_id = uuid.uuid4().hex
        inherited_tree_owner = (self.environ.get("FREEHAND_SUBAGENT_TREE_OWNER") or
                                current_info.get("tree_owner_id"))
        self.tree_owner_id = (inherited_tree_owner if isinstance(inherited_tree_owner, str) and inherited_tree_owner
                              else self.server_instance_id)
        self.environ["FREEHAND_SESSION"] = str(self.current_session)
        inherited_root = current_info.get("root_id")
        inherited_root_path = current_info.get("root_session")
        sessions_root = (self.home / "sessions").resolve()
        if isinstance(inherited_root_path, str) and inherited_root_path:
            candidate_root = Path(inherited_root_path).expanduser().resolve()
        elif isinstance(inherited_root, str) and inherited_root:
            candidate_root = (sessions_root / inherited_root).resolve()
        else:
            candidate_root = self.current_session
        try:
            candidate_root.relative_to(sessions_root)
        except ValueError:
            candidate_root = self.current_session
        self.root_session = candidate_root
        try:
            self.depth = max(0, int(current_info.get("depth", 0)))
        except (TypeError, ValueError):
            self.depth = 0
        self.parent_session_id = str(current_info.get("parent_id") or self.root_session.name)
        self.root_session_id = self.root_session.name
        self.tree_key = hashlib.sha256(str(self.root_session).encode("utf-8")).hexdigest()[:32]
        self.state_path = self.home / "subagents" / self.tree_key / "state.json"
        self.state_lock_path = self.state_path.with_suffix(".lock")
        self.shutdown_grace_s = shutdown_grace_s
        self.condition = threading.Condition(threading.RLock())
        self.records: dict[str, dict[str, Any]] = {}
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.ready_events: dict[str, threading.Event] = {}
        self.stop_events: dict[str, threading.Event] = {}
        self._activity_text: dict[str, str] = {}
        self._activity_text_dirty: set[str] = set()
        self._activity_text_pending_at: dict[str, float] = {}
        self._activity_text_last_flush: dict[str, float] = {}
        self.shutting_down = False
        self.current_config = self._session_config(self.current_session)
        self.root_config = self._session_config(self.root_session)
        self.workdir = self._workdir(self.current_config)
        limits = self._limits()
        self.max_depth = limits["max_depth"]
        self.max_concurrent = limits["max_concurrent"]
        self._baseline: dict[str, dict[str, Any]] = {}
        self._load_state()

    @staticmethod
    def _session_config(session_path: Path) -> dict[str, Any]:
        config = _read_json(session_path / "config.json", {})
        return config if isinstance(config, dict) else {}

    @staticmethod
    def _workdir(config: dict[str, Any]) -> str:
        workdir = config.get("workdir") if isinstance(config, dict) else None
        if isinstance(workdir, str) and workdir:
            path = Path(workdir).expanduser()
            if path.is_absolute():
                return str(path)
        return str(Path.cwd())

    @staticmethod
    def _positive_int(value: Any, default: int) -> int:
        if type(value) is int and value > 0:
            return value
        return default

    def _limits(self) -> dict[str, int]:
        raw = self.root_config.get("subagents")
        if not isinstance(raw, dict):
            global_config = _read_json(self.home / "config.json", {})
            raw = global_config.get("subagents") if isinstance(global_config, dict) else None
        raw = raw if isinstance(raw, dict) else {}
        return {
            "max_depth": self._positive_int(raw.get("max_depth"), 1),
            "max_concurrent": max(
                self._positive_int(raw.get("max_concurrent"), 3),
                self._positive_int(self.current_info.get("max_concurrent"), 1),
            ),
        }

    @contextmanager
    def _state_lock(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.state_lock_path.open("a+", encoding="utf-8") as stream:
            if fcntl is not None:
                fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _disk_agents_locked(self) -> dict[str, dict[str, Any]]:
        data = self._disk_state_locked()
        agents = data.get("agents") if isinstance(data, dict) else None
        if not isinstance(agents, dict):
            return {}
        return {str(key): value for key, value in agents.items() if isinstance(value, dict)}

    def _disk_state_locked(self) -> dict[str, Any]:
        data = _read_json(self.state_path, {})
        return data if isinstance(data, dict) else {}

    def _refresh_state_locked(self) -> None:
        with self._state_lock():
            disk = self._disk_agents_locked()
        for key in set(self.records) | set(disk):
            if key not in disk:
                self.records.pop(key, None)
                continue
            current = self.records.get(key)
            if current is None:
                self.records[key] = copy.deepcopy(disk[key])
            else:
                current.clear()
                current.update(copy.deepcopy(disk[key]))
        self._baseline = copy.deepcopy(disk)

    def _save_locked(self) -> None:
        dirty = {key for key, value in self.records.items() if self._baseline.get(key) != value}
        dirty.update(key for key in self._baseline if key not in self.records)
        with self._state_lock():
            state = self._disk_state_locked()
            disk = self._disk_agents_locked()
            disk_owner = state.get("tree_owner_id")
            if isinstance(disk_owner, str) and disk_owner and disk_owner != self.tree_owner_id:
                raise SupervisorError("root ledger tree owner id changed; refusing to write with a stale supervisor.")
            for key in dirty:
                local_record = self.records.get(key)
                baseline_record = self._baseline.get(key)
                disk_record = disk.get(key)
                if local_record is None:
                    if baseline_record is not None and disk_record == baseline_record:
                        disk.pop(key, None)
                    continue
                if baseline_record is None:
                    disk[key] = copy.deepcopy(local_record)
                    continue
                if disk_record is None:
                    disk_record = copy.deepcopy(baseline_record)
                    disk[key] = disk_record
                for field in set(baseline_record) | set(local_record):
                    previous = baseline_record.get(field, _MISSING)
                    local = local_record.get(field, _MISSING)
                    current = disk_record.get(field, _MISSING)
                    if local == previous or current != previous:
                        continue
                    if local is _MISSING:
                        disk_record.pop(field, None)
                    else:
                        disk_record[field] = copy.deepcopy(local)
            _atomic_json(self.state_path, {
                "version": 1,
                "root_session": str(self.root_session),
                "tree_owner_id": self.tree_owner_id,
                "agents": disk,
            })
        for key in set(self.records) | set(disk):
            if key not in disk:
                self.records.pop(key, None)
                continue
            current = self.records.get(key)
            if current is None:
                self.records[key] = copy.deepcopy(disk[key])
            else:
                current.clear()
                current.update(copy.deepcopy(disk[key]))
        self._baseline = copy.deepcopy(disk)

    def _reserve_record_locked(self, agent_id: str, record: dict[str, Any], requested_budget: int) -> None:
        with self._state_lock():
            state = self._disk_state_locked()
            disk = self._disk_agents_locked()
            disk_owner = state.get("tree_owner_id")
            if isinstance(disk_owner, str) and disk_owner and disk_owner != self.tree_owner_id:
                raise SupervisorError("root ledger tree owner id changed; refusing to write with a stale supervisor.")
            active = [item for item in disk.values()
                      if item.get("status") in ACTIVE_STATUSES and item.get("worker_active")]
            budget = max([self.max_concurrent, requested_budget] + [
                self._positive_int(item.get("max_concurrent"), self.max_concurrent) for item in active
            ])
            if len(active) >= budget:
                raise SupervisorError("tree concurrency limit " + str(budget) + " reached.")
            disk[agent_id] = copy.deepcopy(record)
            _atomic_json(self.state_path, {
                "version": 1,
                "root_session": str(self.root_session),
                "tree_owner_id": self.tree_owner_id,
                "agents": disk,
            })
        self.records[agent_id] = record
        for key in set(self.records) | set(disk):
            if key == agent_id:
                continue
            if key not in disk:
                self.records.pop(key, None)
            elif key in self.records:
                current = self.records[key]
                current.clear()
                current.update(copy.deepcopy(disk[key]))
            else:
                self.records[key] = copy.deepcopy(disk[key])
        self._baseline = copy.deepcopy(disk)

    def _load_state(self) -> None:
        with self._state_lock():
            state = self._disk_state_locked()
            agents = self._disk_agents_locked()
            stored_owner = state.get("tree_owner_id")
            if stored_owner is not None and (not isinstance(stored_owner, str) or not stored_owner):
                raise SupervisorError("root ledger contains an invalid tree owner id.")
            legacy_owners = {
                record["tree_owner_id"]
                for record in agents.values()
                if isinstance(record.get("tree_owner_id"), str) and record.get("tree_owner_id")
            }
            if stored_owner is None and len(legacy_owners) > 1:
                raise SupervisorError("root ledger has conflicting tree owner ids; refusing migration before writes.")
            active_legacy_owners = {
                record["tree_owner_id"]
                for record in agents.values()
                if record.get("worker_active") and record.get("status") in ACTIVE_STATUSES
                and isinstance(record.get("tree_owner_id"), str) and record.get("tree_owner_id")
            }
            if stored_owner is not None and any(owner != stored_owner for owner in active_legacy_owners):
                raise SupervisorError("root ledger has active records with conflicting tree owner ids.")
            if len(active_legacy_owners) > 1:
                raise SupervisorError("root ledger has conflicting active tree owner ids.")
            selected_owner = stored_owner or next(iter(legacy_owners), self.tree_owner_id)
            self.tree_owner_id = selected_owner
            self.environ["FREEHAND_SUBAGENT_TREE_OWNER"] = selected_owner
            metadata_needs_save = state.get("tree_owner_id") != selected_owner
        self.records = copy.deepcopy(agents)
        self._baseline = copy.deepcopy(agents)
        changed = False
        for record in self.records.values():
            owned_here = record.get("owner_session") == str(self.current_session)
            stale_scope = self.depth == 0 or owned_here
            if record.get("status") in ACTIVE_STATUSES and stale_scope:
                if _process_matches(record.get("owner_server_pid"), record.get("owner_server_start_time")):
                    continue
                pgid = record.get("pgid")
                _cleanup_group(pgid if isinstance(pgid, int) else None, self.shutdown_grace_s)
                record.update(status="stopped", result=record.get("result") or "server restarted",
                              error="server restarted", updated_at=time.time(), pgid=None, pid=None)
                record["worker_active"] = False
                record["current_activity"] = None
                changed = True
        if changed or metadata_needs_save:
            self._save_locked()

    def _executable(self) -> str:
        explicit = self.environ.get("FREEHAND_EXECUTABLE")
        executable = explicit or shutil.which("freehand", path=self.environ.get("PATH"))
        if not executable:
            raise SupervisorError("FreeHand CLI executable was not found on PATH.")
        return executable

    def _snapshot(self, record: dict[str, Any]) -> dict[str, Any]:
        visible = ("agent_id", "task", "status", "created_at", "updated_at", "session_id", "session_path",
                   "workdir", "result", "error", "returncode", "agent", "description", "depth",
                   "parent_id", "max_concurrent", "warning")
        snapshot = {key: record.get(key) for key in visible}
        snapshot["queued_message_count"] = len(record.get("queued_messages") or [])
        task = snapshot.get("task")
        if isinstance(task, str) and len(task) > MAX_TASK_CHARS:
            snapshot["task"] = task[:MAX_TASK_CHARS] + "\n[task summary truncated]"
        result = snapshot.get("result")
        if isinstance(result, str) and len(result) > MAX_RESULT_CHARS:
            snapshot["result"] = result[:MAX_RESULT_CHARS] + "\n[summary truncated]"
        error = snapshot.get("error")
        if isinstance(error, str) and len(error) > 2048:
            snapshot["error"] = error[:2048] + "\n[error truncated]"
        return snapshot

    @staticmethod
    def _append_activity_locked(record: dict[str, Any], event_type: str, at: float,
                                **fields: Any) -> dict[str, Any]:
        sequence = record.get("activity_seq")
        sequence = sequence if type(sequence) is int and sequence >= 0 else 0
        sequence += 1
        event = {"seq": sequence, "at": at, "type": event_type}
        event.update(fields)
        events = record.get("activity_events")
        events = list(events) if isinstance(events, list) else []
        events.append(event)
        record["activity_events"] = events[-MAX_ACTIVITY_EVENTS:]
        record["activity_seq"] = sequence
        record["last_activity_at"] = at
        return event

    def _flush_activity_text_locked(self, agent_id: str, record: dict[str, Any], *, force: bool) -> bool:
        if agent_id not in self._activity_text_dirty:
            return False
        now = time.monotonic()
        last_flush = self._activity_text_last_flush.get(agent_id, now)
        if not force and now - last_flush < ACTIVITY_TEXT_FLUSH_INTERVAL_S:
            return False
        raw = self._activity_text.get(agent_id, "")
        summary = _activity_preview(raw, MAX_ACTIVITY_TEXT_CHARS)
        self._activity_text_dirty.discard(agent_id)
        self._activity_text_last_flush[agent_id] = now
        if not summary:
            return False
        at = self._activity_text_pending_at.pop(agent_id, time.time())
        self._append_activity_locked(record, "text", at, summary=summary)
        current = record.get("current_activity")
        if isinstance(current, dict):
            current = dict(current)
            current["summary"] = summary
            record["current_activity"] = current
        return True

    def _clear_activity_locked(self, agent_id: str, record: dict[str, Any]) -> None:
        record["current_activity"] = None
        self._activity_text.pop(agent_id, None)
        self._activity_text_dirty.discard(agent_id)
        self._activity_text_pending_at.pop(agent_id, None)
        self._activity_text_last_flush.pop(agent_id, None)

    def _record_activity_event_locked(self, agent_id: str, record: dict[str, Any],
                                      source: dict[str, Any]) -> bool:
        event_type = source.get("type")
        if not isinstance(event_type, str) or event_type not in _ACTIVITY_EVENT_TYPES:
            return False
        if event_type == "text":
            delta = source.get("delta")
            if not isinstance(delta, str) or not delta:
                return False
            current = self._activity_text.get(agent_id, "")
            self._activity_text[agent_id] = (current + delta)[-MAX_ACTIVITY_RAW_TEXT_CHARS:]
            self._activity_text_dirty.add(agent_id)
            self._activity_text_pending_at[agent_id] = time.time()
            return self._flush_activity_text_locked(agent_id, record, force=False)

        changed = self._flush_activity_text_locked(agent_id, record, force=True)
        at = time.time()
        if event_type == "model_call":
            self._activity_text[agent_id] = ""
            self._activity_text_last_flush[agent_id] = time.monotonic()
            current = {"type": "model", "started_at": at}
            turn = source.get("turn")
            if type(turn) is int:
                current["turn"] = turn
            record["current_activity"] = current
            self._append_activity_locked(record, "model_call", at, **({"turn": turn} if type(turn) is int else {}))
            return True

        name = source.get("name")
        if not isinstance(name, str) or not name.strip():
            return changed
        name = _activity_preview(name, 80)
        if not name:
            return changed
        if event_type == "tool_start":
            args = source.get("args")
            command = args.get("command") if isinstance(args, dict) else None
            summary = _activity_preview(command, MAX_ACTIVITY_COMMAND_CHARS) if isinstance(command, str) else ""
            current = {"type": "tool", "name": name, "started_at": at}
            fields = {"name": name}
            if summary:
                current["summary"] = summary
                fields["summary"] = summary
            record["current_activity"] = current
            self._append_activity_locked(record, "tool_start", at, **fields)
            return True

        self._append_activity_locked(record, "tool_end", at, name=name)
        current = record.get("current_activity")
        if isinstance(current, dict) and current.get("type") == "tool" and current.get("name") == name:
            record["current_activity"] = None
        return True

    def get_agent_activity(self, agent_id: Any, after_seq: Any = None,
                           limit: Any = None) -> dict[str, Any]:
        if after_seq is not None and (type(after_seq) is not int or after_seq < 0):
            raise SupervisorError("after_seq must be a non-negative integer.")
        if limit is None:
            limit_value = DEFAULT_ACTIVITY_LIMIT
        elif type(limit) is not int or not 1 <= limit <= MAX_ACTIVITY_LIMIT:
            raise SupervisorError("limit must be an integer from 1 to " + str(MAX_ACTIVITY_LIMIT) + ".")
        else:
            limit_value = limit
        with self.condition:
            self._refresh_state_locked()
            record = self._get_record(agent_id)
            changed = self._flush_activity_text_locked(agent_id, record, force=True)
            if record.get("status") in {"completed", "error", "stopped"} and record.get("current_activity") is not None:
                self._clear_activity_locked(agent_id, record)
                changed = True
            if changed:
                record["updated_at"] = time.time()
                self._save_locked()

            raw_events = record.get("activity_events")
            events = [copy.deepcopy(event) for event in raw_events if isinstance(event, dict)] \
                if isinstance(raw_events, list) else []
            sequence = record.get("activity_seq")
            latest_seq = sequence if type(sequence) is int and sequence >= 0 else 0
            if after_seq is None:
                selected = events[-limit_value:]
                first_seq = events[0].get("seq") if events else None
                history_truncated = bool((type(first_seq) is int and first_seq > 1) or len(events) > len(selected))
            else:
                available = [event for event in events
                             if type(event.get("seq")) is int and event["seq"] > after_seq]
                selected = available[:limit_value]
                first_seq = events[0].get("seq") if events else None
                history_truncated = bool(type(first_seq) is int and after_seq < first_seq - 1)
            next_seq = selected[-1]["seq"] if selected else (after_seq if after_seq is not None else latest_seq)
            return {
                "agent_id": record.get("agent_id"),
                "status": record.get("status"),
                "last_activity_at": record.get("last_activity_at"),
                "current_activity": copy.deepcopy(record.get("current_activity")),
                "events": selected,
                "next_seq": next_seq,
                "history_truncated": history_truncated,
            }

    def _get_record(self, agent_id: Any) -> dict[str, Any]:
        if not isinstance(agent_id, str) or not agent_id:
            raise SupervisorError("agent_id must be a non-empty string.")
        with self.condition:
            record = self.records.get(agent_id)
            if record is None:
                raise SupervisorError("unknown agent_id.")
            return record

    def spawn(self, task: Any, workdir: Any = None, ready_timeout_s: float = 30.0, *, agent: Any = None,
              model: Any = None, reasoning_effort: Any = None, max_concurrent: Any = None,
              fork_context: Any = False) -> dict[str, Any]:
        if not isinstance(task, str) or not task.strip():
            raise SupervisorError("task must be a non-empty string.")
        if agent is not None and not isinstance(agent, str):
            raise SupervisorError("agent must be a name string.")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise SupervisorError("model must be a non-empty string.")
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            raise SupervisorError("reasoning_effort must be one of: " + ", ".join(sorted(REASONING_EFFORTS)) + ".")
        if max_concurrent is not None and (type(max_concurrent) is not int or max_concurrent < 1):
            raise SupervisorError("max_concurrent must be a positive integer.")
        if type(fork_context) is not bool:
            raise SupervisorError("fork_context must be true or false.")
        selected_workdir = self.workdir
        if workdir is not None:
            if not isinstance(workdir, str) or not Path(workdir).is_absolute():
                raise SupervisorError("workdir must be an absolute path.")
            path = Path(workdir).expanduser()
            try:
                path.mkdir(parents=True, exist_ok=True)
            except FileExistsError:
                raise SupervisorError("workdir must be a directory.") from None
            except OSError as exc:
                raise SupervisorError("workdir could not be created: " + (exc.strerror or str(exc))) from None
            if not path.is_dir():
                raise SupervisorError("workdir must be a directory.")
            selected_workdir = str(path.resolve())
        definition: AgentDefinition | None = None
        if agent:
            definition = load_agent_definition(agent, Path(selected_workdir), self.home)
            if definition is None:
                raise SupervisorError("no agent definition named " + repr(agent) + ".")
        if definition and "reasoning_effort" in definition.locked_fields:
            selected_effort = definition.reasoning_effort
        else:
            selected_effort = (reasoning_effort if reasoning_effort is not None
                               else self.current_config.get("reasoning_effort"))
        if selected_effort is not None and selected_effort not in REASONING_EFFORTS:
            raise SupervisorError("reasoning_effort must be one of: " + ", ".join(sorted(REASONING_EFFORTS)) + ".")
        if definition and "model" in definition.locked_fields:
            selected_model = definition.model
        else:
            selected_model = model or self.current_config.get("model")
        if not isinstance(selected_model, str) or not selected_model.strip():
            raise SupervisorError("parent session does not have a usable model; set model or define one in agent Markdown.")
        selected_budget = self.max_concurrent
        if definition and "max_concurrent" in definition.locked_fields:
            selected_budget = definition.max_concurrent or self.max_concurrent
        elif max_concurrent is not None:
            selected_budget = max_concurrent
        task_prompt = self._task_prompt(task.strip(), definition)
        agent_id = "agent-" + uuid.uuid4().hex[:12]
        now = time.time()
        record: dict[str, Any] = {
            "agent_id": agent_id,
            "task": task.strip(),
            "status": "starting",
            "created_at": now,
            "updated_at": now,
            "session_id": None,
            "session_path": None,
            "workdir": selected_workdir,
            "owner_session": str(self.current_session),
            "owner_server_pid": self.server_pid,
            "owner_server_start_time": self.server_start_time,
            "tree_owner_id": self.tree_owner_id,
            "parent_id": self.current_session_id,
            "root_id": self.root_session_id,
            "depth": self.depth + 1,
            "agent": definition.name if definition else None,
            "description": definition.description if definition else None,
            "max_concurrent": selected_budget,
            "fork_context": fork_context,
            "config_overrides": {
                "model": selected_model,
                "reasoning_effort": selected_effort,
                "provider": self.current_config.get("provider"),
                "api_base": self.current_config.get("api_base"),
                "api_key_env": self.current_config.get("api_key_env"),
            },
            "pid": None,
            "pgid": None,
            "returncode": None,
            "result": None,
            "error": None,
            "activity_events": [],
            "activity_seq": 0,
            "last_activity_at": None,
            "current_activity": None,
            "queued_messages": [],
            "worker_active": True,
        }
        ready = threading.Event()
        stopped = threading.Event()
        with self.condition:
            if self.shutting_down:
                raise SupervisorError("server is shutting down.")
            if self.depth >= self.max_depth:
                raise SupervisorError("maximum nesting depth " + str(self.max_depth) + " reached.")
            self._reserve_record_locked(agent_id, record, selected_budget)
            self.ready_events[agent_id] = ready
            self.stop_events[agent_id] = stopped
            self._start_worker_locked(agent_id, task_prompt, None)
        if not ready.wait(ready_timeout_s):
            self.stop(agent_id)
            raise SupervisorError("FreeHand did not announce its child session within the startup timeout.")
        with self.condition:
            return self._snapshot(self.records[agent_id])

    @staticmethod
    def _task_prompt(task: str, definition: AgentDefinition | None) -> str:
        if definition is None:
            return task
        heading = "Agent role: " + definition.name
        if definition.description:
            heading += "\nDescription: " + definition.description
        sections = [heading]
        if definition.instructions:
            sections.append("Agent instructions:\n" + definition.instructions)
        sections.append("Assigned task:\n" + task)
        return "\n\n".join(sections)

    def _start_worker_locked(self, agent_id: str, task: str, resume_id: str | None) -> None:
        thread = threading.Thread(target=self._worker, args=(agent_id, task, resume_id), daemon=True,
                                  name="freehand-subagent-" + agent_id)
        self.threads[agent_id] = thread
        thread.start()

    def _owns_active_agents_locked(self) -> bool:
        return any(
            record.get("worker_active") and record.get("tree_owner_id") == self.tree_owner_id and
            (self.depth == 0 or record.get("owner_session") == str(self.current_session))
            for record in self.records.values()
        )

    def has_owned_active_agents(self) -> bool:
        """Whether this supervisor still owns work that requires its daemon."""
        with self.condition:
            self._refresh_state_locked()
            return self._owns_active_agents_locked()

    def _emit_session(self, agent_id: str, event: dict[str, Any]) -> None:
        session_id = event.get("id")
        session_path = event.get("path")
        if not isinstance(session_id, str) or not session_id or not isinstance(session_path, str):
            raise SupervisorError("FreeHand emitted an invalid session event.")
        path = Path(session_path).expanduser().resolve()
        sessions_root = (self.home / "sessions").resolve()
        try:
            path.relative_to(sessions_root)
        except ValueError:
            raise SupervisorError("FreeHand child session is outside FREEHAND_HOME/sessions.") from None
        with self.condition:
            record = self.records[agent_id]
            info = _read_json(path / "session.json", {})
            info = info if isinstance(info, dict) else {}
            info.update(
                id=session_id,
                cwd=record["workdir"],
                project=record["workdir"],
                parent_id=self.current_session_id,
                root_id=self.root_session_id,
                root_session=str(self.root_session),
                tree_owner_id=self.tree_owner_id,
                depth=record["depth"],
                agent=record.get("agent"),
                task=record["task"][:MAX_TASK_CHARS],
                max_concurrent=record["max_concurrent"],
            )
            _atomic_json(path / "session.json", info)
            config = _read_json(path / "config.json", {})
            if isinstance(config, dict):
                limits = config.get("subagents")
                limits = dict(limits) if isinstance(limits, dict) else {}
                limits.update(max_depth=self.max_depth,
                              max_concurrent=max(self.max_concurrent, int(record["max_concurrent"])))
                config["subagents"] = limits
                _atomic_json(path / "config.json", config)
            record.update(session_id=session_id, session_path=str(path), status="running", updated_at=time.time())
            self._save_locked()
            self.ready_events[agent_id].set()
            self.condition.notify_all()

    def _python_for(self, executable: str) -> str:
        try:
            with open(executable, "r", encoding="utf-8", errors="replace") as stream:
                first = stream.readline().strip()
        except OSError as exc:
            raise SupervisorError("cannot read the FreeHand executable shebang: " + str(exc)) from None
        if not first.startswith("#!"):
            raise SupervisorError("FreeHand executable has no Python shebang; cannot create a native session fork.")
        parts = shlex.split(first[2:])
        if not parts:
            raise SupervisorError("FreeHand executable has an invalid shebang.")
        if Path(parts[0]).name == "env":
            command = next((part for part in parts[1:] if not part.startswith("-")), None)
            interpreter = shutil.which(command, path=self.environ.get("PATH")) if command else None
        else:
            interpreter = parts[0]
        if not interpreter:
            raise SupervisorError("cannot resolve the Python interpreter used by FreeHand.")
        return interpreter

    def _supported_efforts(self, executable: str, config: dict[str, Any]) -> list[str] | None:
        """Ask this FreeHand installation which reasoning levels its model accepts, without an API request."""
        try:
            interpreter = self._python_for(executable)
        except SupervisorError:
            return None
        helper = (
            "import json, sys; from freehand.session import model_efforts; "
            "print(json.dumps(model_efforts(json.loads(sys.argv[1]))))"
        )
        model_config = {key: config.get(key) for key in ("api_base", "model")}
        try:
            completed = subprocess.run(
                [interpreter, "-c", helper, json.dumps(model_config)],
                cwd=self.workdir, env=self.environ, check=False, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        try:
            efforts = json.loads(completed.stdout)
        except (TypeError, ValueError):
            return None
        if not isinstance(efforts, list) or not all(isinstance(item, str) for item in efforts):
            return None
        return efforts

    def _fork_session(self, executable: str) -> Path:
        helper = (
            "import sys; from pathlib import Path; from freehand.session import fork; "
            "print(fork(Path(sys.argv[1])))"
        )
        try:
            completed = subprocess.run(
                [self._python_for(executable), "-c", helper, str(self.current_session)],
                cwd=self.workdir, env=self.environ, check=True, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", "")
            raise SupervisorError("FreeHand could not fork the selected parent session: " +
                                  (detail.strip() or str(exc))) from None
        lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        if not lines:
            raise SupervisorError("FreeHand session.fork did not return a child session path.")
        path = Path(lines[-1]).expanduser().resolve()
        try:
            path.relative_to((self.home / "sessions").resolve())
        except ValueError:
            raise SupervisorError("FreeHand forked a session outside FREEHAND_HOME/sessions.") from None
        if not path.is_dir():
            raise SupervisorError("FreeHand session.fork returned a missing child session.")
        return path

    def _prepare_forked_session(self, path: Path, record: dict[str, Any]) -> None:
        config = _read_json(path / "config.json", {})
        config = config if isinstance(config, dict) else {}
        config.update(record["config_overrides"])
        config["workdir"] = record["workdir"]
        limits = config.get("subagents")
        limits = dict(limits) if isinstance(limits, dict) else {}
        limits.update(max_depth=self.max_depth,
                      max_concurrent=max(self.max_concurrent, int(record["max_concurrent"])))
        config["subagents"] = limits
        _atomic_json(path / "config.json", config)
        info = _read_json(path / "session.json", {})
        info = info if isinstance(info, dict) else {}
        info.update(
            id=path.name,
            cwd=record["workdir"],
            project=record["workdir"],
            parent_id=self.current_session_id,
            root_id=self.root_session_id,
            root_session=str(self.root_session),
            tree_owner_id=self.tree_owner_id,
            depth=record["depth"],
            agent=record.get("agent"),
            task=record["task"][:MAX_TASK_CHARS],
            max_concurrent=record["max_concurrent"],
        )
        _atomic_json(path / "session.json", info)

    def _event(self, agent_id: str, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "session":
            self._emit_session(agent_id, event)
        elif event_type == "result":
            with self.condition:
                record = self.records[agent_id]
                self._flush_activity_text_locked(agent_id, record, force=True)
                record["result"] = str(event.get("summary") or "")
                record["child_status"] = str(event.get("status") or "unknown")
                now = time.time()
                record["last_activity_at"] = now
                record["updated_at"] = now
                self._save_locked()
        elif isinstance(event_type, str) and event_type in _ACTIVITY_EVENT_TYPES:
            with self.condition:
                record = self.records.get(agent_id)
                if record is None or not self._record_activity_event_locked(agent_id, record, event):
                    return
                record["updated_at"] = time.time()
                self._save_locked()

    def _worker(self, agent_id: str, task: str, resume_id: str | None) -> None:
        current_task = task
        current_resume = resume_id
        while True:
            try:
                returncode, child_status, result = self._run_child(agent_id, current_task, current_resume)
                error = None
            except Exception as exc:  # noqa: BLE001
                returncode, child_status, result = None, "error", ""
                error = str(exc)
            with self.condition:
                self._refresh_state_locked()
                record = self.records[agent_id]
                stop_event = self.stop_events[agent_id]
                shutdown_requested = stop_event.is_set() or self.shutting_down or record.get("status") in {
                    "stopping", "stopped"
                }
                previous_error = record.get("error")
                record.update(returncode=returncode, result=result or record.get("result"),
                              child_status=child_status,
                              error=previous_error if shutdown_requested else error, updated_at=time.time())
                if shutdown_requested:
                    record.update(status="stopped", result=record.get("result") or "stopped",
                                  error=previous_error or "stopped", pgid=None, pid=None)
                    record["queued_messages"] = []
                    record["worker_active"] = False
                    self._clear_activity_locked(agent_id, record)
                    self._save_locked()
                    self.ready_events[agent_id].set()
                    self.condition.notify_all()
                    return
                queue = record.get("queued_messages") or []
                if queue:
                    current_task = queue.pop(0)
                    record["queued_messages"] = queue
                    current_resume = record.get("session_id")
                    record.update(status="queued", updated_at=time.time())
                    self._save_locked()
                    continue
                status = "completed" if returncode == 0 and child_status not in {"error", "interrupted"} else "error"
                record.update(status=status, pgid=None, pid=None, worker_active=False, updated_at=time.time())
                self._clear_activity_locked(agent_id, record)
                self._save_locked()
                self.ready_events[agent_id].set()
                self.condition.notify_all()
                return

    def _run_child(self, agent_id: str, task: str, resume_id: str | None) -> tuple[int, str, str]:
        executable = self._executable()
        with self.condition:
            record = self.records[agent_id]
            workdir = record["workdir"]
            fork_context = bool(record.get("fork_context")) and resume_id is None
            config_overrides = dict(record["config_overrides"])
        if resume_id is None and config_overrides.get("reasoning_effort") is not None:
            efforts = self._supported_efforts(executable, config_overrides)
            requested = config_overrides["reasoning_effort"]
            model = config_overrides.get("model") or "selected model"
            warning = None
            if efforts == []:
                config_overrides["reasoning_effort"] = None
                warning = (f"FreeHand reports no configurable reasoning-effort levels for model {model!r}; "
                           f"not passing requested value {requested!r} as a CLI override.")
            elif efforts is not None:
                fitted = _fit_effort(requested, efforts)
                if fitted != requested:
                    config_overrides["reasoning_effort"] = fitted
                    warning = (f"FreeHand reports supported reasoning-effort levels {efforts!r} for model {model!r}; "
                               f"mapped requested value {requested!r} to {fitted!r}.")
            if warning:
                with self.condition:
                    record = self.records[agent_id]
                    record["config_overrides"]["reasoning_effort"] = config_overrides["reasoning_effort"]
                    record["warning"] = warning
                    self._save_locked()
        child_path = self._fork_session(executable) if fork_context else None
        if child_path is not None:
            with self.condition:
                self._prepare_forked_session(child_path, record)
                record.update(session_id=child_path.name, session_path=str(child_path), updated_at=time.time())
                self._save_locked()
        if resume_id is not None:
            argv = [executable, "-p", task, "--json", "--resume", resume_id]
        elif child_path is not None:
            argv = [executable, "-p", task, "--json", "--resume", child_path.name]
        else:
            argv = [executable]
            for field, flag in (("model", "--model"), ("reasoning_effort", "--effort"),
                                ("provider", "--provider"), ("api_base", "--api-base"),
                                ("api_key_env", "--api-key-env")):
                value = config_overrides.get(field)
                if value:
                    argv.extend([flag, str(value)])
            argv.extend(["-p", task, "--json"])
        with self.condition:
            if self.shutting_down or self.stop_events[agent_id].is_set():
                raise SupervisorError("agent stopped before its process started.")
            child_env = dict(self.environ)
            child_env.update({
                "FREEHAND_SUBAGENT_ROOT": str(self.root_session),
                "FREEHAND_SUBAGENT_PARENT": self.current_session_id,
                "FREEHAND_SUBAGENT_DEPTH": str(record["depth"]),
                "FREEHAND_SUBAGENT_TREE_OWNER": self.tree_owner_id,
            })
            process = subprocess.Popen(argv, cwd=workdir, env=child_env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                       bufsize=0)
            assert process.stdout is not None
            assert process.stderr is not None
            self.processes[agent_id] = process
            record = self.records[agent_id]
            record.update(pid=process.pid, pgid=process.pid, status="running", updated_at=time.time())
            self._save_locked()
            self.condition.notify_all()
        stderr_thread = threading.Thread(target=self._drain_stderr, args=(process.stderr,), daemon=True)
        stderr_thread.start()
        result = ""
        child_status = "unknown"
        saw_session = False
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                ready = selector.select(timeout=0.1)
                if ready:
                    line = process.stdout.readline()
                    if not line:
                        break
                    try:
                        event = json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        event_type = event.get("type")
                        if event_type == "session":
                            self._event(agent_id, event)
                            saw_session = True
                        elif event_type == "result":
                            result = str(event.get("summary") or "")
                            child_status = str(event.get("status") or "unknown")
                            self._event(agent_id, event)
                        elif isinstance(event_type, str) and event_type in _ACTIVITY_EVENT_TYPES:
                            self._event(agent_id, event)
                if process.poll() is not None and not ready:
                    # Read a final buffered line before treating EOF as the end of the stream.
                    line = process.stdout.readline()
                    if not line:
                        break
                    try:
                        event = json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        event_type = event.get("type")
                        if event_type == "session":
                            self._event(agent_id, event)
                            saw_session = True
                        elif event_type == "result":
                            result = str(event.get("summary") or "")
                            child_status = str(event.get("status") or "unknown")
                            self._event(agent_id, event)
                        elif isinstance(event_type, str) and event_type in _ACTIVITY_EVENT_TYPES:
                            self._event(agent_id, event)
        returncode = process.wait()
        _cleanup_group(process.pid, self.shutdown_grace_s)
        stderr_thread.join(timeout=0.5)
        with self.condition:
            self.processes.pop(agent_id, None)
            record = self.records[agent_id]
            self._flush_activity_text_locked(agent_id, record, force=True)
            record.update(pid=None, pgid=None, returncode=returncode, updated_at=time.time())
            self._save_locked()
            self.condition.notify_all()
        if not saw_session:
            raise SupervisorError("FreeHand exited before announcing its session path.")
        return returncode, child_status, result

    @staticmethod
    def _drain_stderr(stream: Any) -> None:
        try:
            while stream.read(4096):
                pass
        finally:
            stream.close()

    def send_message(self, agent_id: Any, message: Any) -> dict[str, Any]:
        if not isinstance(message, str) or not message.strip():
            raise SupervisorError("message must be a non-empty string.")
        with self.condition:
            self._refresh_state_locked()
            record = self.records.get(agent_id) if isinstance(agent_id, str) else None
            if record is None:
                raise SupervisorError("unknown agent_id.")
            if record.get("status") in {"stopped", "stopping", "error"}:
                raise SupervisorError("cannot send a message to a stopped or failed agent.")
            queue = record.setdefault("queued_messages", [])
            queue.append(message.strip())
            if not record.get("worker_active"):
                record["worker_active"] = True
                record.update(status="queued", error=None, updated_at=time.time())
                record["owner_session"] = str(self.current_session)
                record["owner_server_pid"] = self.server_pid
                record["owner_server_start_time"] = self.server_start_time
                record["tree_owner_id"] = self.tree_owner_id
                self.ready_events.setdefault(agent_id, threading.Event())
                self.stop_events[agent_id] = threading.Event()
                self._start_worker_locked(agent_id, queue.pop(0), record.get("session_id"))
            else:
                record.update(status="running", updated_at=time.time())
            self._save_locked()
            self.condition.notify_all()
            return {"agent_id": agent_id, "queued": True, "queued_messages": len(record.get("queued_messages", []))}

    def wait(self, agent_id: Any, timeout_s: Any = None) -> dict[str, Any]:
        if timeout_s is None:
            timeout = DEFAULT_WAIT_TIMEOUT_S
        else:
            if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or
                    not math.isfinite(timeout_s) or timeout_s < 0):
                raise SupervisorError("timeout_s must be a non-negative number.")
            timeout = min(float(timeout_s), MAX_WAIT_TIMEOUT_S)
        deadline = time.monotonic() + timeout
        wait_timed_out = False
        with self.condition:
            self._refresh_state_locked()
            record = self._get_record(agent_id)
            while record.get("worker_active"):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    wait_timed_out = True
                    break
                self.condition.wait(min(0.1, remaining))
                self._refresh_state_locked()
                record = self.records[agent_id]
            snapshot = self._snapshot(record)
            if wait_timed_out and record.get("worker_active"):
                snapshot["wait_timed_out"] = True
                snapshot["wait_timeout_s"] = timeout
            return snapshot

    def _subtree_ids_locked(self, agent_id: str) -> list[str]:
        root = self.records.get(agent_id)
        if root is None:
            raise SupervisorError("unknown agent_id.")
        selected = {agent_id}
        parent_sessions = {root.get("session_id")} if root.get("session_id") else set()
        changed = True
        while changed:
            changed = False
            for child_id, record in self.records.items():
                if child_id in selected or record.get("parent_id") not in parent_sessions:
                    continue
                selected.add(child_id)
                if record.get("session_id"):
                    parent_sessions.add(record["session_id"])
                changed = True
        return sorted(selected, key=lambda value: 0 if value == agent_id else 1)

    def stop(self, agent_id: Any) -> dict[str, Any]:
        with self.condition:
            self._refresh_state_locked()
            record = self._get_record(agent_id)
            subtree = self._subtree_ids_locked(agent_id)
            active = [key for key in subtree if self.records[key].get("worker_active")]
            if not active:
                return self._snapshot(record)
            pgids: set[int] = set()
            for key in active:
                stop_event = self.stop_events.get(key)
                if stop_event:
                    stop_event.set()
                item = self.records[key]
                item.update(status="stopping", queued_messages=[], updated_at=time.time())
                process = self.processes.get(key)
                pgid = process.pid if process else item.get("pgid")
                if isinstance(pgid, int) and pgid > 1:
                    pgids.add(pgid)
            self._save_locked()
            for pgid in pgids:
                _terminate_group(pgid, signal.SIGTERM)
        deadline = time.monotonic() + self.shutdown_grace_s
        with self.condition:
            while time.monotonic() < deadline:
                self._refresh_state_locked()
                if not any(self.records[key].get("worker_active") for key in active):
                    break
                self.condition.wait(min(0.05, max(0.0, deadline - time.monotonic())))
            still_active = [key for key in active if self.records[key].get("worker_active")]
            if still_active:
                for pgid in pgids:
                    _terminate_group(pgid, signal.SIGKILL)
                self.condition.wait(self.shutdown_grace_s + 0.25)
                self._refresh_state_locked()
            for key in active:
                current = self.records[key]
                current.update(status="stopped", result=current.get("result") or "stopped", error="stopped",
                                pgid=None, pid=None, worker_active=False, updated_at=time.time())
                self._clear_activity_locked(key, current)
            self._save_locked()
            self.condition.notify_all()
            return self._snapshot(self.records[agent_id])

    def list_agents(self) -> dict[str, Any]:
        with self.condition:
            self._refresh_state_locked()
            agents = [self._snapshot(record) for record in self.records.values()]
            agents.sort(key=lambda item: item.get("created_at") or 0)
            return {"agents": agents}

    def shutdown(self) -> None:
        with self.condition:
            if self.shutting_down:
                return
            self.shutting_down = True
            self._refresh_state_locked()
            active = [agent_id for agent_id, record in self.records.items()
                      if record.get("worker_active") and record.get("tree_owner_id") == self.tree_owner_id and
                      (self.depth == 0 or record.get("owner_session") == str(self.current_session))]
            pgids: list[int] = []
            for agent_id in active:
                stop_event = self.stop_events.get(agent_id)
                if stop_event:
                    stop_event.set()
                record = self.records[agent_id]
                record.update(status="stopping", queued_messages=[], updated_at=time.time())
                process = self.processes.get(agent_id)
                pgid = process.pid if process else record.get("pgid")
                if isinstance(pgid, int):
                    pgids.append(pgid)
                    _terminate_group(pgid, signal.SIGTERM)
            self._save_locked()
        deadline = time.monotonic() + self.shutdown_grace_s
        for agent_id in active:
            thread = self.threads.get(agent_id)
            if thread:
                thread.join(max(0.0, deadline - time.monotonic()))
        for pgid in pgids:
            _terminate_group(pgid, signal.SIGKILL)
        for agent_id in active:
            thread = self.threads.get(agent_id)
            if thread:
                thread.join(self.shutdown_grace_s + 0.5)
        with self.condition:
            self._refresh_state_locked()
            for agent_id in active:
                record = self.records.get(agent_id)
                if record:
                    record.update(status="stopped", result=record.get("result") or "stopped",
                                  error="server shutdown", pgid=None, pid=None, worker_active=False,
                                  updated_at=time.time())
                    self._clear_activity_locked(agent_id, record)
            self._save_locked()
            self.condition.notify_all()
