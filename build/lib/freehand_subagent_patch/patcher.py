"""Opt-in, checksum-verified installer for the optional FreeHand TUI patch."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence, Union

from .detect import FreeHandInstall, detect_freehand


SUPPORTED_VERSION = "0.1.5"
SUPPORTED_COMMIT = "50ffa8842478ff61982d1b2b543fe8486412566c"
UI_PATH = "src/freehand/ui.py"
PATCH_PATH = "patches/freehand/0.1.5/freehand-subagents.patch"
ASYNC_PATCH_PATH = "patches/freehand/0.1.5/freehand-async-shell.patch"
ASYNC_PATCH_ID = "async-shell-steering"
PATCH_IDS = ("subagents", ASYNC_PATCH_ID)
PATCH_ORDER = {patch_id: index for index, patch_id in enumerate(PATCH_IDS)}
PATCH_TARGETS = {
    "subagents": {UI_PATH},
    ASYNC_PATCH_ID: {"src/freehand/runtime/agent.py", UI_PATH},
}
PATCH_PATHS = {"subagents": PATCH_PATH, ASYNC_PATCH_ID: ASYNC_PATCH_PATH}
DEFAULT_CATALOG_BASE = (
    "https://raw.githubusercontent.com/evgenyigumnov/freehand-subagents-patch/main/"
)
_MAX_CATALOG_BYTES = 256 * 1024
_MAX_PATCH_BYTES = 2 * 1024 * 1024


class PatchError(RuntimeError):
    """The optional patch could not safely be applied or restored."""


@dataclass(frozen=True)
class PatchResult:
    status: str
    backup_path: Optional[Path] = None
    message: str = ""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _atomic_replace(target: Path, content: bytes, mode: int) -> None:
    """Stage bytes beside target and atomically replace it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_staging = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".staging", dir=target.parent)
    staging = Path(raw_staging)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, target)
        try:
            directory_fd = os.open(target.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            staging.unlink()
        except FileNotFoundError:
            pass


def _atomic_metadata(target: Path, content: bytes, mode: int = 0o600) -> None:
    """Atomically write patch state and backup metadata."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_staging = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".staging", dir=target.parent)
    staging = Path(raw_staging)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, target)
    finally:
        try:
            staging.unlink()
        except FileNotFoundError:
            pass


def _atomic_json(target: Path, value: dict[str, Any]) -> None:
    payload = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")
    _atomic_metadata(target, payload)


def _validated_url(base: str, relative: str) -> str:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise PatchError("catalog path is invalid")
    pieces = relative.split("/")
    if relative.startswith("/") or any(piece in ("", ".", "..") for piece in pieces):
        raise PatchError("catalog path is invalid")
    parsed_base = urllib.parse.urlsplit(base)
    if parsed_base.scheme not in ("https", "http") or not parsed_base.netloc:
        raise PatchError("catalog URL must use HTTPS")
    if parsed_base.scheme != "https":
        try:
            host = parsed_base.hostname or ""
            local = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise PatchError("catalog URL must use HTTPS")
    url = urllib.parse.urljoin(base.rstrip("/") + "/", relative)
    parsed_url = urllib.parse.urlsplit(url)
    if parsed_url.scheme != parsed_base.scheme or parsed_url.netloc != parsed_base.netloc:
        raise PatchError("catalog path escapes the configured base URL")
    return url


def _fetch(base: str, relative: str, limit: int) -> bytes:
    url = _validated_url(base, relative)
    request = urllib.request.Request(url, headers={"User-Agent": "freehand-subagent-patch/0.1.0"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            final_url = urllib.parse.urlsplit(response.geturl())
            expected_url = urllib.parse.urlsplit(url)
            if final_url.scheme != expected_url.scheme or final_url.netloc != expected_url.netloc:
                raise PatchError("catalog fetch redirected outside its HTTPS origin")
            data = response.read(limit + 1)
    except (OSError, urllib.error.URLError) as exc:
        raise PatchError(f"could not fetch catalog artifact {relative}: {exc}") from exc
    if len(data) > limit:
        raise PatchError(f"catalog artifact {relative} exceeds the size limit")
    return data


def _safe_catalog_path(value: Any, patch_id: str) -> str:
    if not isinstance(value, str):
        raise PatchError("catalog patch path is invalid")
    if value != PATCH_PATHS[patch_id] or value.startswith("/") or "\\" in value:
        raise PatchError(f"catalog patch path is invalid for {patch_id}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise PatchError("catalog patch path is invalid")
    return value


def _hash_value(value: Any, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise PatchError(f"catalog {label} checksum is invalid")
    return value


def _safe_target_path(value: Any) -> str:
    if not isinstance(value, str) or "\\" in value or value.startswith("/"):
        raise PatchError("catalog target path is invalid")
    pieces = value.split("/")
    if any(part in ("", ".", "..") for part in pieces) or not value.startswith("src/freehand/"):
        raise PatchError("catalog target path is invalid")
    return value


def _parse_patch_sections(patch: bytes, expected_paths: set[str]) -> list[tuple[str, list[str]]]:
    try:
        lines = patch.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise PatchError("patch is not valid UTF-8 text") from exc
    sections: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.startswith("diff --git "):
            if current:
                sections.append(current)
            current = [line]
        elif current:
            current.append(line)
        elif line.strip():
            raise PatchError("patch contains data before its first file header")
    if current:
        sections.append(current)
    paths: list[str] = []
    result: list[tuple[str, list[str]]] = []
    for section in sections:
        header = section[0].rstrip("\r\n")
        match = re.fullmatch(r"diff --git a/(.+) b/(.+)", header)
        if match is None or match.group(1) != match.group(2):
            raise PatchError("patch contains an invalid or renamed file target")
        path = _safe_target_path(match.group(1))
        paths.append(path)
        result.append((path, section))
    if not result:
        raise PatchError("patch contains no file diffs")
    if len(paths) != len(set(paths)) or set(paths) != expected_paths:
        raise PatchError("patch target paths do not match the catalog file list")
    return result


def _apply_file_diff(source: bytes, path: str, section: list[str]) -> bytes:
    old_headers = [line.rstrip("\r\n") for line in section if line.startswith("--- ")]
    new_headers = [line.rstrip("\r\n") for line in section if line.startswith("+++ ")]
    if old_headers != [f"--- a/{path}"] or new_headers != [f"+++ b/{path}"]:
        raise PatchError("patch target headers do not match the catalog file list")
    if any(line.startswith(("Binary files ", "GIT binary patch")) for line in section):
        raise PatchError("binary patches are not supported")
    if any(line.startswith(("old mode ", "new mode ", "new file mode ", "deleted file mode ",
                           "rename from ", "rename to ", "copy from ", "copy to ")) for line in section):
        raise PatchError("patch may change only file contents")
    try:
        source_lines = source.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise PatchError("installed source is not valid UTF-8 text") from exc
    output: list[str] = []
    source_cursor = 0
    hunk_count = 0
    i = 0
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    while i < len(section):
        match = hunk_re.match(section[i].rstrip("\r\n"))
        if match is None:
            i += 1
            continue
        hunk_count += 1
        old_start = int(match.group(1))
        old_count = int(match.group(2) or "1")
        new_count = int(match.group(4) or "1")
        expected = old_start - 1 if old_count else old_start
        i += 1
        operations: list[str] = []
        old_lines: list[str] = []
        consumed_old = produced_new = 0
        while i < len(section) and (consumed_old < old_count or produced_new < new_count):
            line = section[i]
            if line.startswith("\\ No newline at end of file"):
                raise PatchError("patches without newline-terminated text are not supported")
            if not line or line[0] not in " +-":
                raise PatchError("patch contains an invalid unified diff hunk")
            operations.append(line)
            if line[0] in " -":
                old_lines.append(line[1:])
                consumed_old += 1
            if line[0] in " +":
                produced_new += 1
            i += 1
        if consumed_old != old_count or produced_new != new_count:
            raise PatchError("patch contains an incomplete unified diff hunk")
        if old_lines:
            candidates = [
                offset for offset in range(source_cursor, len(source_lines) - len(old_lines) + 1)
                if source_lines[offset:offset + len(old_lines)] == old_lines
            ]
            if not candidates:
                raise PatchError(f"patch hunk does not match {path}")
            hunk_start = min(candidates, key=lambda offset: abs(offset - expected))
        else:
            hunk_start = max(source_cursor, min(expected, len(source_lines)))
        output.extend(source_lines[source_cursor:hunk_start])
        source_cursor = hunk_start
        for line in operations:
            if line[0] in " -":
                if source_cursor >= len(source_lines) or source_lines[source_cursor] != line[1:]:
                    raise PatchError(f"patch hunk does not match {path}")
                source_cursor += 1
            if line[0] in " +":
                output.append(line[1:])
        if i < len(section) and section[i].startswith("\\ No newline at end of file"):
            raise PatchError("patches without newline-terminated text are not supported")
    if hunk_count == 0:
        raise PatchError("patch contains no unified diff hunks")
    output.extend(source_lines[source_cursor:])
    return "".join(output).encode("utf-8")


def _apply_git_patch(sources: dict[str, bytes], patch: bytes, expected_paths: set[str]) -> dict[str, bytes]:
    sections = _parse_patch_sections(patch, expected_paths)
    output = dict(sources)
    for path, section in sections:
        if path not in sources:
            raise PatchError(f"patch source is missing for {path}")
        output[path] = _apply_file_diff(sources[path], path, section)
    return output


class FreeHandPatcher:
    def __init__(
        self,
        install: Optional[FreeHandInstall] = None,
        freehand_home: Optional[Union[os.PathLike, str]] = None,
        catalog_base: str = DEFAULT_CATALOG_BASE,
    ) -> None:
        self.install = install
        self.freehand_home = Path(
            freehand_home or os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand")
        ).expanduser().resolve()
        self.catalog_base = catalog_base

    def _install(self) -> FreeHandInstall:
        if self.install is None:
            self.install = detect_freehand()
        return self.install

    @staticmethod
    def _require_supported_version(install: FreeHandInstall) -> None:
        if install.version != SUPPORTED_VERSION:
            raise PatchError(f"supports FreeHand {SUPPORTED_VERSION}; detected {install.version}")

    @staticmethod
    def _normalize_ids(patch_ids: Sequence[str]) -> list[str]:
        values = list(patch_ids)
        if not values:
            raise PatchError("select at least one patch ID")
        unknown = [patch_id for patch_id in values if patch_id not in PATCH_IDS]
        if unknown:
            raise PatchError(f"unknown patch ID: {unknown[0]}")
        if len(values) != len(set(values)):
            raise PatchError("duplicate patch IDs are not allowed")
        return values

    def _state_dir(self, install: FreeHandInstall) -> Path:
        key = hashlib.sha256(str(install.ui_path.resolve()).encode("utf-8")).hexdigest()[:20]
        return self.freehand_home / "subagent-patch" / key

    def _state_path(self, install: FreeHandInstall) -> Path:
        return self._state_dir(install) / "state.json"

    def _load_state(self, install: FreeHandInstall) -> Optional[dict[str, Any]]:
        path = self._state_path(install)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise PatchError(f"could not read patch state: {exc}") from exc
        if not isinstance(value, dict):
            raise PatchError("patch state is invalid")
        return value

    def _normalize_state(self, install: FreeHandInstall, value: Optional[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], bool]:
        if value is None:
            return None, False
        if value.get("version") != SUPPORTED_VERSION:
            raise PatchError("patch state schema or FreeHand version is unsupported")
        if value.get("ui_path") != str(install.ui_path.resolve()):
            raise PatchError("patch state refers to a different FreeHand TUI path")
        if value.get("schema_version") == 1:
            source_mode = value.get("source_mode")
            if not isinstance(source_mode, int) or source_mode < 0 or source_mode > 0o777:
                raise PatchError("recorded original TUI permissions are invalid")
            files = {
                UI_PATH: {
                    "source_sha256": _hash_value(value.get("source_sha256"), "state source"),
                    "patched_sha256": _hash_value(value.get("patched_sha256"), "state patched"),
                    "source_mode": source_mode,
                    "backup_path": value.get("backup_path"),
                }
            }
            state = {
                "schema_version": 2,
                "version": SUPPORTED_VERSION,
                "ui_path": str(install.ui_path.resolve()),
                "active_patches": ["subagents"],
                "files": files,
            }
            self._validate_state_paths(install, state)
            return state, True
        if value.get("schema_version") != 2:
            raise PatchError("patch state schema or FreeHand version is unsupported")
        active = value.get("active_patches")
        if (not isinstance(active, list) or not active or any(item not in PATCH_IDS for item in active)
                or len(active) != len(set(active))):
            raise PatchError("patch state active patch list is invalid")
        files = value.get("files")
        if not isinstance(files, dict):
            raise PatchError("patch state file list is invalid")
        expected_paths = self._paths_for_ids(active)
        if set(files) != expected_paths:
            raise PatchError("patch state target path list is invalid")
        state = {
            "schema_version": 2,
            "version": SUPPORTED_VERSION,
            "ui_path": str(install.ui_path.resolve()),
            "active_patches": sorted(active, key=PATCH_ORDER.__getitem__),
            "files": files,
        }
        self._validate_state_paths(install, state)
        return state, False

    def _validate_state_paths(self, install: FreeHandInstall, state: dict[str, Any]) -> None:
        backup_root = (self._state_dir(install) / "backups").resolve()
        for path, entry in state["files"].items():
            _safe_target_path(path)
            if path not in PATCH_TARGETS["subagents"] | PATCH_TARGETS[ASYNC_PATCH_ID]:
                raise PatchError("patch state contains an unexpected target path")
            if not isinstance(entry, dict):
                raise PatchError("patch state file entry is invalid")
            _hash_value(entry.get("source_sha256"), "state source")
            _hash_value(entry.get("patched_sha256"), "state patched")
            mode = entry.get("source_mode")
            if not isinstance(mode, int) or mode < 0 or mode > 0o777:
                raise PatchError("recorded original file permissions are invalid")
            self._validated_backup_path(backup_root, entry.get("backup_path"))

    @staticmethod
    def _validated_backup_path(backup_root: Path, raw_path: Any) -> Path:
        if not isinstance(raw_path, str) or not raw_path:
            raise PatchError("recorded patch backup path is invalid")
        backup = Path(raw_path).expanduser().resolve()
        if not _is_relative_to(backup, backup_root.resolve()):
            raise PatchError("recorded patch backup path is outside the patch backup directory")
        return backup

    @staticmethod
    def _paths_for_ids(patch_ids: Sequence[str]) -> set[str]:
        paths: set[str] = set()
        for patch_id in patch_ids:
            paths.update(PATCH_TARGETS[patch_id])
        return paths

    @staticmethod
    def _ordered_ids(patch_ids: Sequence[str]) -> list[str]:
        return sorted(set(patch_ids), key=PATCH_ORDER.__getitem__)

    def _catalog_patch_map(self, version: str) -> dict[str, dict[str, Any]]:
        raw_manifest = _fetch(self.catalog_base, "patches/manifest.json", _MAX_CATALOG_BYTES)
        try:
            manifest = json.loads(raw_manifest.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PatchError(f"catalog manifest is invalid: {exc}") from exc
        schema = manifest.get("schema_version") if isinstance(manifest, dict) else None
        if schema not in (1, 2):
            raise PatchError("catalog manifest schema is unsupported")
        versions = manifest.get("versions")
        if not isinstance(versions, dict) or version not in versions:
            raise PatchError(f"catalog has no catalog entry for FreeHand {version}")
        version_entry = versions[version]
        if not isinstance(version_entry, dict):
            raise PatchError("catalog version entry is invalid")
        upstream_commit = version_entry.get("upstream_commit")
        if upstream_commit != SUPPORTED_COMMIT:
            raise PatchError("catalog upstream commit does not match the supported FreeHand release")
        raw_patches = version_entry.get("patches")
        if not isinstance(raw_patches, dict):
            raw_patches = {}
        if schema == 1 and "patch_path" in version_entry:
            if "subagents" in raw_patches:
                raise PatchError("catalog has duplicate subagents patch entries")
            raw_patches = {
                **raw_patches,
                "subagents": {
                    "upstream_commit": upstream_commit,
                    "patch_path": version_entry.get("patch_path"),
                    "patch_sha256": version_entry.get("patch_sha256"),
                    "files": version_entry.get("files"),
                },
            }
        return raw_patches

    def _catalog_artifacts(self, version: str, patch_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        patch_map = self._catalog_patch_map(version)
        artifacts: dict[str, dict[str, Any]] = {}
        for patch_id in self._ordered_ids(patch_ids):
            raw_entry = patch_map.get(patch_id)
            if not isinstance(raw_entry, dict):
                raise PatchError(f"catalog has no {patch_id} patch entry for FreeHand {version}")
            if raw_entry.get("upstream_commit", SUPPORTED_COMMIT) != SUPPORTED_COMMIT:
                raise PatchError(f"catalog {patch_id} upstream commit does not match the supported FreeHand release")
            patch_path = _safe_catalog_path(raw_entry.get("patch_path"), patch_id)
            raw_files = raw_entry.get("files")
            expected_paths = PATCH_TARGETS[patch_id]
            if not isinstance(raw_files, dict) or set(raw_files) != expected_paths:
                raise PatchError(f"catalog {patch_id} target paths must be exactly {sorted(expected_paths)}")
            files: dict[str, dict[str, str]] = {}
            for path, raw_file in raw_files.items():
                _safe_target_path(path)
                if not isinstance(raw_file, dict):
                    raise PatchError("catalog file entry is invalid")
                files[path] = {
                    "source_sha256": _hash_value(raw_file.get("source_sha256"), "source"),
                    "patched_sha256": _hash_value(raw_file.get("patched_sha256"), "patched"),
                }
            patch_hash = _hash_value(raw_entry.get("patch_sha256"), "patch")
            payload = _fetch(self.catalog_base, patch_path, _MAX_PATCH_BYTES)
            if _sha256(payload) != patch_hash:
                raise PatchError(f"{patch_id} patch checksum does not match the catalog")
            _parse_patch_sections(payload, set(files))
            artifacts[patch_id] = {"patch_path": patch_path, "files": files, "payload": payload}
        return artifacts

    def _target_path(self, install: FreeHandInstall, source_path: str) -> Path:
        _safe_target_path(source_path)
        package_root = Path(install.package_root).resolve()
        relative = Path(*source_path.split("/")[2:])
        target = (package_root / relative).resolve()
        if not _is_relative_to(target, package_root):
            raise PatchError("catalog target path escapes the installed FreeHand package")
        return target

    def _read_current(self, install: FreeHandInstall, paths: Sequence[str]) -> tuple[dict[str, bytes], dict[str, int]]:
        contents: dict[str, bytes] = {}
        modes: dict[str, int] = {}
        for path in sorted(set(paths)):
            target = self._target_path(install, path)
            try:
                contents[path] = target.read_bytes()
                modes[path] = target.stat().st_mode & 0o777
            except OSError as exc:
                raise PatchError(f"could not read installed target {path}: {exc}") from exc
        return contents, modes

    def _read_base_files(
        self,
        install: FreeHandInstall,
        paths: Sequence[str],
        state: Optional[dict[str, Any]],
    ) -> tuple[dict[str, bytes], dict[str, int]]:
        base: dict[str, bytes] = {}
        modes: dict[str, int] = {}
        state_files = state["files"] if state else {}
        backup_root = (self._state_dir(install) / "backups").resolve()
        for path in sorted(set(paths)):
            saved = state_files.get(path)
            if saved is not None:
                backup = self._validated_backup_path(backup_root, saved.get("backup_path"))
                try:
                    data = backup.read_bytes()
                except OSError as exc:
                    raise PatchError(f"could not read backup for {path}: {exc}") from exc
                if _sha256(data) != saved.get("source_sha256"):
                    raise PatchError(f"backup checksum does not match the original file for {path}")
                base[path] = data
                modes[path] = saved["source_mode"]
            else:
                target = self._target_path(install, path)
                try:
                    base[path] = target.read_bytes()
                    modes[path] = target.stat().st_mode & 0o777
                except OSError as exc:
                    raise PatchError(f"could not read source target {path}: {exc}") from exc
        return base, modes

    def _compose_outputs(
        self,
        active_ids: Sequence[str],
        artifacts: dict[str, dict[str, Any]],
        base: dict[str, bytes],
    ) -> dict[str, bytes]:
        for patch_id, artifact in artifacts.items():
            files = artifact["files"]
            source_slice = {path: base[path] for path in files}
            for path, content in source_slice.items():
                if _sha256(content) != files[path]["source_sha256"]:
                    raise PatchError(f"installed source checksum does not match the supported upstream file: {path}")
            standalone = _apply_git_patch(source_slice, artifact["payload"], set(files))
            for path, content in standalone.items():
                if _sha256(content) != files[path]["patched_sha256"]:
                    raise PatchError(f"patched checksum does not match the catalog: {path}")
        output = dict(base)
        for patch_id in self._ordered_ids(active_ids):
            artifact = artifacts[patch_id]
            files = artifact["files"]
            source_slice = {path: output[path] for path in files}
            output.update(_apply_git_patch(source_slice, artifact["payload"], set(files)))
        return output

    def _backup_file_path(self, install: FreeHandInstall, source_path: str) -> Path:
        relative = Path(*source_path.split("/")[2:])
        return (self._state_dir(install) / "backups" / relative).resolve()

    def _ensure_backups(
        self,
        install: FreeHandInstall,
        paths: Sequence[str],
        base: dict[str, bytes],
        modes: dict[str, int],
        state: Optional[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        saved = dict(state["files"] if state else {})
        for path in sorted(set(paths)):
            if path in saved:
                continue
            backup = self._backup_file_path(install, path)
            if backup.exists():
                try:
                    old = backup.read_bytes()
                except OSError as exc:
                    raise PatchError(f"could not read existing backup for {path}: {exc}") from exc
                if _sha256(old) != _sha256(base[path]):
                    raise PatchError(f"existing backup checksum does not match the original file for {path}")
            else:
                _atomic_metadata(backup, base[path], 0o600)
            saved[path] = {
                "source_sha256": _sha256(base[path]),
                "patched_sha256": _sha256(base[path]),
                "source_mode": modes[path],
                "backup_path": str(backup),
            }
        return saved

    def _new_state(
        self,
        install: FreeHandInstall,
        active_ids: Sequence[str],
        target_paths: Sequence[str],
        saved_files: dict[str, dict[str, Any]],
        outputs: dict[str, bytes],
    ) -> Optional[dict[str, Any]]:
        if not active_ids:
            return None
        files = {}
        for path in sorted(set(target_paths)):
            record = saved_files[path]
            files[path] = {
                **record,
                "patched_sha256": _sha256(outputs[path]),
            }
        return {
            "schema_version": 2,
            "version": SUPPORTED_VERSION,
            "ui_path": str(install.ui_path.resolve()),
            "active_patches": self._ordered_ids(active_ids),
            "files": files,
        }

    def _commit_transaction(
        self,
        install: FreeHandInstall,
        current: dict[str, bytes],
        current_modes: dict[str, int],
        base_modes: dict[str, int],
        outputs: dict[str, bytes],
        write_paths: Sequence[str],
        new_state: Optional[dict[str, Any]],
    ) -> None:
        state_path = self._state_path(install)
        try:
            old_state = state_path.read_bytes()
        except FileNotFoundError:
            old_state = None
        except OSError as exc:
            raise PatchError(f"could not read patch state before update: {exc}") from exc
        attempted: list[str] = []
        try:
            for path in sorted(set(write_paths)):
                target = self._target_path(install, path)
                desired = outputs[path]
                mode = base_modes[path]
                if current[path] == desired and current_modes[path] == mode:
                    continue
                attempted.append(path)
                _atomic_replace(target, desired, mode)
                if target.read_bytes() != desired or (target.stat().st_mode & 0o777) != mode:
                    raise OSError(f"installed target {path} differs after replacement")
            if new_state is None:
                try:
                    state_path.unlink()
                except FileNotFoundError:
                    pass
            else:
                _atomic_json(state_path, new_state)
        except Exception as exc:
            rollback_errors = []
            for path in reversed(attempted):
                try:
                    target = self._target_path(install, path)
                    _atomic_replace(target, current[path], current_modes[path])
                    if target.read_bytes() != current[path] or (target.stat().st_mode & 0o777) != current_modes[path]:
                        raise OSError(f"rollback did not restore {path}")
                except Exception as rollback_exc:  # noqa: BLE001
                    rollback_errors.append(rollback_exc)
            try:
                if old_state is None:
                    try:
                        state_path.unlink()
                    except FileNotFoundError:
                        pass
                else:
                    _atomic_metadata(state_path, old_state)
            except Exception as rollback_exc:  # noqa: BLE001
                rollback_errors.append(rollback_exc)
            if rollback_errors:
                raise PatchError(f"patch operation failed and rollback also failed: {rollback_errors[0]}") from exc
            raise PatchError(f"patch operation failed and was rolled back: {exc}") from exc

    def _validate_current(
        self,
        current: dict[str, bytes],
        base: dict[str, bytes],
        expected: dict[str, bytes],
        paths: Sequence[str],
    ) -> None:
        for path in paths:
            wanted = expected.get(path, base[path])
            if current[path] != wanted:
                raise PatchError(f"current target {path} does not match the patched checksum; refusing to continue")

    def _backup_for_result(
        self,
        install: FreeHandInstall,
        patch_id: str,
        state: Optional[dict[str, Any]],
    ) -> Optional[Path]:
        files = state["files"] if state else {}
        paths = sorted(PATCH_TARGETS[patch_id])
        if UI_PATH in paths:
            paths.remove(UI_PATH)
            paths.insert(0, UI_PATH)
        for path in paths:
            if path in files:
                return Path(files[path]["backup_path"])
        return None

    def apply_patches(self, patch_ids: Sequence[str]) -> list[PatchResult]:
        requested = self._normalize_ids(patch_ids)
        install = self._install()
        self._require_supported_version(install)
        raw_state = self._load_state(install)
        state, _legacy_state = self._normalize_state(install, raw_state)
        active_before = state["active_patches"] if state else []
        active_after = self._ordered_ids([*active_before, *requested])
        artifacts = self._catalog_artifacts(install.version, active_after)
        target_paths = self._paths_for_ids(self._ordered_ids([*active_before, *active_after]))
        base, base_modes = self._read_base_files(install, target_paths, state)
        current, current_modes = self._read_current(install, target_paths)
        expected_before = self._compose_outputs(active_before, artifacts, base)
        self._validate_current(current, base, expected_before, sorted(target_paths))
        outputs = self._compose_outputs(active_after, artifacts, base)
        if set(active_after) == set(active_before):
            return [PatchResult("already_patched", self._backup_for_result(install, pid, state)) for pid in requested]

        saved_files = self._ensure_backups(install, self._paths_for_ids(active_after), base, base_modes, state)
        new_state = self._new_state(install, active_after, self._paths_for_ids(active_after), saved_files, outputs)
        self._commit_transaction(
            install, current, current_modes, base_modes, outputs, target_paths, new_state
        )
        results = []
        for patch_id in requested:
            status = "already_patched" if patch_id in active_before else "patched"
            results.append(PatchResult(status, self._backup_for_result(install, patch_id, new_state)))
        return results

    def restore_patches(self, patch_ids: Sequence[str]) -> list[PatchResult]:
        requested = self._normalize_ids(patch_ids)
        install = self._install()
        self._require_supported_version(install)
        raw_state = self._load_state(install)
        state, _legacy_state = self._normalize_state(install, raw_state)
        if state is None:
            raise PatchError("no recorded patch is available to restore")
        active_before = state["active_patches"]
        missing = [patch_id for patch_id in requested if patch_id not in active_before]
        if missing:
            raise PatchError(f"no recorded {missing[0]} patch is available to restore")
        active_after = [patch_id for patch_id in active_before if patch_id not in requested]
        artifacts = self._catalog_artifacts(install.version, active_before)
        target_paths = self._paths_for_ids(self._ordered_ids([*active_before, *active_after]))
        base, base_modes = self._read_base_files(install, target_paths, state)
        current, current_modes = self._read_current(install, target_paths)
        expected_before = self._compose_outputs(active_before, artifacts, base)
        self._validate_current(current, base, expected_before, sorted(target_paths))
        outputs = self._compose_outputs(active_after, artifacts, base)
        saved_files = self._ensure_backups(install, self._paths_for_ids(active_after), base, base_modes, state)
        new_state = self._new_state(install, active_after, self._paths_for_ids(active_after), saved_files, outputs)
        self._commit_transaction(
            install, current, current_modes, base_modes, outputs, target_paths, new_state
        )
        return [PatchResult("restored", self._backup_for_result(install, patch_id, state)) for patch_id in requested]

    def patch_tui(self) -> PatchResult:
        return self.apply_patches(["subagents"])[0]

    def restore_tui(self) -> PatchResult:
        return self.restore_patches(["subagents"])[0]

    def status(self, patch_id: str = "subagents") -> PatchResult:
        if patch_id not in PATCH_IDS:
            raise PatchError(f"unknown patch ID: {patch_id}")
        install = self._install()
        self._require_supported_version(install)
        raw_state = self._load_state(install)
        state, _legacy_state = self._normalize_state(install, raw_state)
        if state is None or patch_id not in state["active_patches"]:
            return PatchResult("not_patched")
        active_ids = state["active_patches"]
        artifacts = self._catalog_artifacts(install.version, active_ids)
        target_paths = self._paths_for_ids(active_ids)
        try:
            base, _base_modes = self._read_base_files(install, target_paths, state)
            current, _current_modes = self._read_current(install, target_paths)
            expected = self._compose_outputs(active_ids, artifacts, base)
        except PatchError as exc:
            return PatchResult("modified", self._backup_for_result(install, patch_id, state), str(exc))
        for path in target_paths:
            backup_path = self._validated_backup_path(
                (self._state_dir(install) / "backups").resolve(), state["files"][path].get("backup_path")
            )
            if current[path] != expected[path]:
                return PatchResult(
                    "modified", backup_path, f"the {path} checksum differs from the installed patch state"
                )
        return PatchResult("patched", self._backup_for_result(install, patch_id, state))
