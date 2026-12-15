"""Bounded JSON-line RPC over a private Unix domain socket."""

from __future__ import annotations

import errno
import json
import os
import socket
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable


IPC_VERSION = 1
MAX_MESSAGE_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 35.0
DEFAULT_MAX_WORKERS = 8
MAX_WORKERS = 32
_LINUX_SUN_PATH_BYTES = 108


class IPCError(RuntimeError):
    """Base error for local supervisor RPC failures."""


class IPCUnavailableError(IPCError):
    """The supervisor socket is absent or not accepting connections."""


class IPCProtocolError(IPCError):
    """The IPC peer sent an invalid, unsupported, or oversized message."""

    def __init__(self, message: str, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.code = code


class IPCRemoteError(IPCError):
    """The supervisor rejected a validly framed request."""

    def __init__(self, message: str, code: str = "remote_error") -> None:
        super().__init__(message)
        self.code = code


class IPCTimeoutError(IPCError):
    """A bounded socket operation exceeded its deadline."""


def _socket_path(value: str | os.PathLike[str]) -> Path:
    path = Path(value).expanduser().absolute()
    encoded = os.fsencode(str(path))
    if len(encoded) >= _LINUX_SUN_PATH_BYTES:
        raise IPCError(
            "Unix socket path is too long for Linux (maximum path length is "
            + str(_LINUX_SUN_PATH_BYTES - 1)
            + " bytes). Choose a shorter FREEHAND_HOME path."
        )
    return path


def _positive_timeout(value: Any) -> float:
    if isinstance(value, bool):
        raise IPCError("IPC timeout must be a positive finite number of seconds.")
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        raise IPCError("IPC timeout must be a positive finite number of seconds.") from None
    if not (0 < timeout < float("inf")):
        raise IPCError("IPC timeout must be a positive finite number of seconds.")
    return timeout


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise IPCTimeoutError("IPC request timed out.")
    return remaining


def _read_line(connection: socket.socket, max_message_bytes: int, deadline: float) -> bytes | None:
    """Read exactly one bounded JSON line without an unbounded readline buffer."""
    chunks = bytearray()
    while True:
        connection.settimeout(_remaining(deadline))
        try:
            chunk = connection.recv(min(4096, max_message_bytes + 2 - len(chunks)))
        except socket.timeout:
            raise IPCTimeoutError("IPC request timed out while reading a message.") from None
        if not chunk:
            if not chunks:
                return None
            raise IPCProtocolError("IPC message ended before its newline delimiter.")

        newline = chunk.find(b"\n")
        if newline >= 0:
            message = bytes(chunks) + chunk[:newline]
            trailing = chunk[newline + 1 :]
            if trailing:
                raise IPCProtocolError("IPC connection must contain one JSON line only.")
            if len(message) > max_message_bytes:
                raise IPCProtocolError("IPC message exceeds the configured size limit.", "message_too_large")
            return message

        chunks.extend(chunk)
        if len(chunks) > max_message_bytes:
            raise IPCProtocolError("IPC message exceeds the configured size limit.", "message_too_large")


def _encode_line(value: Any, max_message_bytes: int) -> bytes:
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise IPCProtocolError("IPC payload is not JSON serializable: " + str(exc)) from None
    if len(encoded) > max_message_bytes:
        raise IPCProtocolError("IPC message exceeds the configured size limit.", "message_too_large")
    return encoded + b"\n"


def _send_line(connection: socket.socket, value: Any, max_message_bytes: int, deadline: float) -> None:
    payload = _encode_line(value, max_message_bytes)
    connection.settimeout(_remaining(deadline))
    try:
        connection.sendall(payload)
    except socket.timeout:
        raise IPCTimeoutError("IPC request timed out while writing a message.") from None


def _validate_client_socket(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise IPCUnavailableError("Supervisor IPC socket does not exist: " + str(path)) from None
    if not stat.S_ISSOCK(info.st_mode):
        raise IPCError("Supervisor IPC path is not a Unix socket: " + str(path))
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise IPCError("Supervisor IPC socket is not private to the current user.")
    try:
        parent_info = path.parent.lstat()
    except OSError as exc:
        raise IPCError("Cannot inspect supervisor IPC directory: " + str(exc)) from None
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise IPCError("Supervisor IPC directory is not private to the current user.")


def _exchange(path: str | os.PathLike[str], request: dict[str, Any], *, timeout_s: float,
              max_message_bytes: int = MAX_MESSAGE_BYTES) -> Any:
    timeout = _positive_timeout(timeout_s)
    socket_path = _socket_path(path)
    _validate_client_socket(socket_path)
    request_id = uuid.uuid4().hex
    envelope = dict(request)
    envelope["version"] = IPC_VERSION
    envelope["id"] = request_id
    payload = _encode_line(envelope, max_message_bytes)
    deadline = time.monotonic() + timeout
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(_remaining(deadline))
        try:
            connection.connect(str(socket_path))
        except socket.timeout:
            raise IPCTimeoutError("IPC request timed out connecting to the supervisor.") from None
        except OSError as exc:
            raise IPCUnavailableError("Cannot connect to supervisor IPC socket: " + str(exc)) from None
        connection.settimeout(_remaining(deadline))
        try:
            connection.sendall(payload)
        except socket.timeout:
            raise IPCTimeoutError("IPC request timed out writing to the supervisor.") from None
        raw_response = _read_line(connection, max_message_bytes, deadline)
        if raw_response is None:
            raise IPCUnavailableError("Supervisor IPC connection closed without a response.")
    finally:
        connection.close()

    try:
        response = json.loads(raw_response.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise IPCProtocolError("Supervisor returned malformed JSON.") from None
    if not isinstance(response, dict) or response.get("version") != IPC_VERSION:
        raise IPCProtocolError("Supervisor returned an unsupported IPC response.")
    if response.get("id") != request_id:
        raise IPCProtocolError("Supervisor returned a mismatched IPC request id.")
    if "error" in response:
        error = response.get("error")
        if not isinstance(error, dict):
            raise IPCProtocolError("Supervisor returned an invalid IPC error.")
        message = error.get("message")
        code = error.get("code")
        if not isinstance(message, str) or not isinstance(code, str):
            raise IPCProtocolError("Supervisor returned an invalid IPC error.")
        if code == "timeout":
            raise IPCTimeoutError(message)
        raise IPCRemoteError(message, code)
    if "result" not in response:
        raise IPCProtocolError("Supervisor returned no result for the IPC request.")
    return response["result"]


def call_tool(path: str | os.PathLike[str], name: str, arguments: dict[str, Any], *,
              timeout_s: float = DEFAULT_TIMEOUT_S,
              max_message_bytes: int = MAX_MESSAGE_BYTES) -> Any:
    """Call one supervisor tool over a bounded one-request Unix connection."""
    if not isinstance(name, str) or not name:
        raise IPCProtocolError("tool name must be a non-empty string.", "unknown_tool")
    if not isinstance(arguments, dict):
        raise IPCProtocolError("arguments must be a JSON object.")
    return _exchange(path, {"method": "tool", "name": name, "arguments": arguments},
                     timeout_s=timeout_s, max_message_bytes=max_message_bytes)


def health_check(path: str | os.PathLike[str], *, timeout_s: float = 2.0) -> dict[str, Any]:
    """Return the daemon health payload or raise a useful IPC error."""
    result = _exchange(path, {"method": "health"}, timeout_s=timeout_s)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise IPCProtocolError("Supervisor returned an invalid health response.")
    return result


def remove_stale_socket(path: str | os.PathLike[str], *, lock_held: bool = False) -> bool:
    """Remove an unreachable socket only when the caller holds its service lock.

    A live socket, non-socket path, foreign-owned path, or missing lock is refused.
    The service startup code is responsible for serializing this operation with its
    per-session inter-process lock.
    """
    socket_path = _socket_path(path)
    if not lock_held:
        raise IPCError("A service lock is required before removing a stale IPC socket.")
    try:
        info = socket_path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(info.st_mode):
        raise IPCError("Refusing to remove a non-socket IPC path.")
    if info.st_uid != os.geteuid():
        raise IPCError("Refusing to remove an IPC socket owned by another user.")
    try:
        parent_info = socket_path.parent.lstat()
    except OSError as exc:
        raise IPCError("Cannot inspect IPC socket directory: " + str(exc)) from None
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise IPCError("Refusing stale-socket cleanup outside a private IPC directory.")

    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.2)
    try:
        probe.connect(str(socket_path))
    except OSError as exc:
        if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT):
            raise IPCError("Cannot verify whether IPC socket is stale: " + str(exc)) from None
    else:
        raise IPCError("IPC socket is active and cannot be removed.")
    finally:
        probe.close()

    try:
        current = socket_path.lstat()
    except FileNotFoundError:
        return False
    if current.st_dev != info.st_dev or current.st_ino != info.st_ino or not stat.S_ISSOCK(current.st_mode):
        raise IPCError("IPC socket changed during stale-socket verification; refusing to remove it.")
    try:
        socket_path.unlink()
    except FileNotFoundError:
        return False
    return True


class IPCServer:
    """Concurrent bounded Unix-socket request server for supervisor tool calls."""

    _ALLOWED_TOOLS = {
        "spawn_agent": {"task", "agent", "workdir", "model", "reasoning_effort", "max_concurrent", "fork_context"},
        "send_message": {"agent_id", "message"},
        "wait_agent": {"agent_id", "timeout_s"},
        "get_agent_activity": {"agent_id", "after_seq", "limit"},
        "stop_agent": {"agent_id"},
        "list_agents": set(),
    }

    def __init__(self, socket_path: str | os.PathLike[str], dispatcher: Callable[[str, dict[str, Any]], Any], *,
                 timeout_s: float = DEFAULT_TIMEOUT_S, max_workers: int = DEFAULT_MAX_WORKERS,
                 max_message_bytes: int = MAX_MESSAGE_BYTES,
                 health_info: dict[str, Any] | None = None) -> None:
        self.socket_path = _socket_path(socket_path)
        if not callable(dispatcher):
            raise IPCError("IPC dispatcher must be callable.")
        self.dispatcher = dispatcher
        self.timeout_s = _positive_timeout(timeout_s)
        if type(max_workers) is not int or not 1 <= max_workers <= MAX_WORKERS:
            raise IPCError("IPC max_workers must be an integer from 1 to " + str(MAX_WORKERS) + ".")
        if type(max_message_bytes) is not int or max_message_bytes < 64:
            raise IPCError("IPC max_message_bytes must be an integer of at least 64.")
        self.max_workers = max_workers
        self.max_message_bytes = max_message_bytes
        self.health_info = dict(health_info or {"ok": True})
        self._listener: socket.socket | None = None
        self._executor = ThreadPoolExecutor(max_workers=max_workers,
                                            thread_name_prefix="freehand-supervisor-ipc")
        self._slots = threading.BoundedSemaphore(max_workers)
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket_identity: tuple[int, int] | None = None
        self._close_lock = threading.Lock()
        self._executor_closed = False

    def _bind(self) -> None:
        if self._listener is not None:
            raise IPCError("IPC server is already running.")
        try:
            self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            parent_info = self.socket_path.parent.lstat()
        except OSError as exc:
            raise IPCError("Cannot create private IPC directory: " + str(exc)) from None
        if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid():
            raise IPCError("IPC directory must be a directory owned by the current user.")
        try:
            os.chmod(self.socket_path.parent, 0o700)
        except OSError as exc:
            raise IPCError("Cannot set private IPC directory permissions: " + str(exc)) from None
        if stat.S_IMODE(self.socket_path.parent.stat().st_mode) != 0o700:
            raise IPCError("IPC directory permissions must be 0700.")

        if os.path.lexists(str(self.socket_path)):
            raise IPCError("IPC socket path already exists; a service lock is required before stale cleanup.")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            info = self.socket_path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise IPCError("Bound IPC path is not a private Unix socket.")
            if stat.S_IMODE(info.st_mode) != 0o600:
                raise IPCError("IPC socket permissions must be 0600.")
            listener.listen(self.max_workers)
            listener.settimeout(0.1)
        except BaseException:
            listener.close()
            try:
                if self.socket_path.exists() and self.socket_path.is_socket():
                    self.socket_path.unlink()
            except OSError:
                pass
            raise
        self._listener = listener
        self._socket_identity = (info.st_dev, info.st_ino)

    def start(self) -> "IPCServer":
        """Bind the socket and start a daemon accept thread."""
        self._bind()
        self._thread = threading.Thread(target=self._accept_loop, name="freehand-supervisor-ipc", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        """Bind the socket and serve until :meth:`close` is called."""
        self._bind()
        self._accept_loop()

    def _accept_loop(self) -> None:
        listener = self._listener
        if listener is None:
            return
        try:
            while not self._stopping.is_set():
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stopping.is_set():
                        break
                    continue
                if not self._slots.acquire(blocking=False):
                    self._respond_busy(connection)
                    continue
                try:
                    self._executor.submit(self._handle_connection, connection)
                except RuntimeError:
                    self._slots.release()
                    connection.close()
                    if self._stopping.is_set():
                        break
        finally:
            if self._stopping.is_set():
                self._close_listener()

    def _response(self, request_id: Any, *, result: Any = None,
                  error: tuple[str, str] | None = None) -> dict[str, Any]:
        response: dict[str, Any] = {"version": IPC_VERSION, "id": request_id}
        if error is not None:
            response["error"] = {"code": error[0], "message": error[1]}
        else:
            response["result"] = result
        return response

    def _respond_busy(self, connection: socket.socket) -> None:
        try:
            _send_line(connection, self._response(None, error=("busy", "Supervisor IPC is busy; retry the request.")),
                       self.max_message_bytes, time.monotonic() + self.timeout_s)
        except (IPCError, OSError):
            pass
        finally:
            connection.close()

    def _handle_connection(self, connection: socket.socket) -> None:
        try:
            request_id: Any = None
            try:
                raw = _read_line(connection, self.max_message_bytes, time.monotonic() + self.timeout_s)
                if raw is None:
                    return
                try:
                    request = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    self._send_response(connection, self._response(None, error=("malformed_json", "Malformed JSON.")))
                    return
                request_id = request.get("id") if isinstance(request, dict) else None
                response = self._dispatch_request(request)
                self._send_response(connection, response)
            except IPCProtocolError as exc:
                self._send_response(connection, self._response(request_id, error=(exc.code, str(exc))))
            except IPCTimeoutError as exc:
                self._send_response(connection, self._response(request_id, error=("timeout", str(exc))))
            except OSError:
                return
            except Exception as exc:  # noqa: BLE001
                self._send_response(connection, self._response(request_id,
                                                               error=("internal_error", "IPC server error: " + str(exc))))
        finally:
            connection.close()
            self._slots.release()

    def _send_response(self, connection: socket.socket, response: dict[str, Any]) -> None:
        try:
            _send_line(connection, response, self.max_message_bytes, time.monotonic() + self.timeout_s)
        except IPCProtocolError as exc:
            if exc.code != "message_too_large":
                return
            fallback = self._response(response.get("id"), error=("response_too_large", "IPC response exceeds the configured size limit."))
            try:
                _send_line(connection, fallback, self.max_message_bytes, time.monotonic() + self.timeout_s)
            except (IPCError, OSError):
                pass
        except (IPCError, OSError):
            pass

    def _dispatch_request(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return self._response(None, error=("invalid_request", "IPC request must be a JSON object."))
        request_id = request.get("id")
        if not isinstance(request_id, str) or not request_id:
            return self._response(None, error=("invalid_request", "IPC request id must be a non-empty string."))
        version = request.get("version")
        if type(version) is not int or version != IPC_VERSION:
            return self._response(request_id, error=("unsupported_version", "Unsupported IPC version."))
        method = request.get("method")
        if not isinstance(method, str):
            return self._response(request_id, error=("invalid_request", "IPC method must be a string."))
        if method == "health":
            if set(request) != {"version", "id", "method"}:
                return self._response(request_id, error=("invalid_request", "Health request has unexpected fields."))
            return self._response(request_id, result=dict(self.health_info))
        if method != "tool":
            return self._response(request_id, error=("unknown_method", "Unknown IPC method."))
        if set(request) != {"version", "id", "method", "name", "arguments"}:
            return self._response(request_id, error=("invalid_request", "Tool request has missing or unexpected fields."))
        name = request.get("name")
        arguments = request.get("arguments")
        if not isinstance(name, str) or name not in self._ALLOWED_TOOLS:
            return self._response(request_id, error=("unknown_tool", "unknown MCP tool."))
        if not isinstance(arguments, dict):
            return self._response(request_id, error=("invalid_request", "arguments must be a JSON object."))
        extra = set(arguments) - self._ALLOWED_TOOLS[name]
        if extra:
            return self._response(request_id, error=("invalid_request", "unexpected argument: " + sorted(extra)[0]))
        try:
            return self._response(request_id, result=self.dispatcher(name, arguments))
        except Exception as exc:  # noqa: BLE001
            return self._response(request_id, error=("tool_error", str(exc)))

    def _close_listener(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass

    def _unlink_owned_socket(self) -> None:
        identity = self._socket_identity
        if identity is None:
            return
        self._socket_identity = None
        try:
            info = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if (stat.S_ISSOCK(info.st_mode) and info.st_dev == identity[0] and info.st_ino == identity[1]):
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass

    def close(self) -> None:
        """Stop accepting requests, finish bounded handlers, and remove our socket."""
        with self._close_lock:
            self._stopping.set()
            self._close_listener()
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=self.timeout_s + 0.5)
            if not self._executor_closed:
                self._executor_closed = True
                self._executor.shutdown(wait=True)
            self._unlink_owned_socket()

    def __enter__(self) -> "IPCServer":
        return self.start()

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.close()
