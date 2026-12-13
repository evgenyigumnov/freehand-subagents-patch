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
from typing import Any, Optional, Union

from .detect import FreeHandInstall, detect_freehand


SUPPORTED_VERSION = "0.1.5"
SUPPORTED_COMMIT = "50ffa8842478ff61982d1b2b543fe8486412566c"
UI_PATH = "src/freehand/ui.py"
PATCH_PATH = "patches/freehand/0.1.5/freehand-subagents.patch"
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


def _safe_catalog_path(value: Any) -> str:
    if not isinstance(value, str):
        raise PatchError("catalog patch path is invalid")
    if value != PATCH_PATH or value.startswith("/") or "\\" in value:
        raise PatchError("catalog patch path must select the supported TUI artifact")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise PatchError("catalog patch path is invalid")
    return value


def _hash_value(value: Any, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise PatchError(f"catalog {label} checksum is invalid")
    return value


def _apply_git_patch(source: bytes, patch: bytes) -> bytes:
    """Apply one text-only unified Git diff after enforcing its exact target path."""
    try:
        lines = patch.decode("utf-8").splitlines(keepends=True)
        source_text = source.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError("patch is not valid UTF-8 text") from exc
    git_headers = [line.rstrip("\r\n") for line in lines if line.startswith("diff --git ")]
    if git_headers != [f"diff --git a/{UI_PATH} b/{UI_PATH}"]:
        raise PatchError("patch must modify only src/freehand/ui.py")

    old_header = f"--- a/{UI_PATH}"
    new_header = f"+++ b/{UI_PATH}"
    old_headers = [line.rstrip("\r\n") for line in lines if line.startswith("--- ")]
    new_headers = [line.rstrip("\r\n") for line in lines if line.startswith("+++ ")]
    if old_headers != [old_header] or new_headers != [new_header]:
        raise PatchError("patch must modify only src/freehand/ui.py")
    if any(line.startswith(("Binary files ", "GIT binary patch")) for line in lines):
        raise PatchError("binary patches are not supported")
    if any(
        line.startswith(("old mode ", "new mode ", "new file mode ", "deleted file mode ",
                         "rename from ", "rename to ", "copy from ", "copy to "))
        for line in lines
    ):
        raise PatchError("patch may change only the contents of src/freehand/ui.py")

    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    source_lines = source_text.splitlines(keepends=True)
    output: list[str] = []
    source_cursor = 0
    hunk_count = 0
    i = 0
    while i < len(lines):
        match = hunk_re.match(lines[i].rstrip("\r\n"))
        if not match:
            i += 1
            continue
        hunk_count += 1
        old_start = int(match.group(1))
        old_count = int(match.group(2) or "1")
        expected_new_count = int(match.group(4) or "1")
        hunk_source_start = old_start - 1 if old_count else old_start
        if hunk_source_start < source_cursor or hunk_source_start > len(source_lines):
            raise PatchError("patch hunk does not match the installed TUI source")
        output.extend(source_lines[source_cursor:hunk_source_start])
        source_cursor = hunk_source_start
        consumed_old = 0
        produced_new = 0
        i += 1
        while i < len(lines) and not lines[i].startswith("@@ "):
            line = lines[i]
            if line.startswith("\\ No newline at end of file"):
                raise PatchError("patches without newline-terminated text are not supported")
            if not line or line[0] not in " +-":
                if consumed_old == old_count and produced_new == expected_new_count:
                    break
                raise PatchError("patch contains an invalid unified diff hunk")
            content = line[1:]
            if line[0] in " -":
                if source_cursor >= len(source_lines) or source_lines[source_cursor] != content:
                    raise PatchError("patch hunk does not match the installed TUI source")
                source_cursor += 1
                consumed_old += 1
            if line[0] in " +":
                output.append(content)
                produced_new += 1
            i += 1
            if consumed_old == old_count and produced_new == expected_new_count:
                break
        if consumed_old != old_count or produced_new != expected_new_count:
            raise PatchError("patch contains an incomplete unified diff hunk")
    if hunk_count == 0:
        raise PatchError("patch contains no unified diff hunks")
    output.extend(source_lines[source_cursor:])
    return "".join(output).encode("utf-8")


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

    def _catalog_entry(self, version: str) -> tuple[dict[str, Any], bytes]:
        raw_manifest = _fetch(self.catalog_base, "patches/manifest.json", _MAX_CATALOG_BYTES)
        try:
            manifest = json.loads(raw_manifest.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PatchError(f"catalog manifest is invalid: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
            raise PatchError("catalog manifest schema is unsupported")
        versions = manifest.get("versions")
        if not isinstance(versions, dict) or version not in versions:
            raise PatchError(f"catalog has no catalog entry for FreeHand {version}")
        entry = versions[version]
        if not isinstance(entry, dict):
            raise PatchError("catalog version entry is invalid")
        if entry.get("upstream_commit") != SUPPORTED_COMMIT:
            raise PatchError("catalog upstream commit does not match the supported FreeHand release")
        patch_path = _safe_catalog_path(entry.get("patch_path"))
        files = entry.get("files")
        if not isinstance(files, dict) or set(files) != {UI_PATH} or not isinstance(files[UI_PATH], dict):
            raise PatchError("catalog file list must contain only src/freehand/ui.py")
        file_entry = files[UI_PATH]
        source_hash = _hash_value(file_entry.get("source_sha256"), "source")
        patched_hash = _hash_value(file_entry.get("patched_sha256"), "patched")
        patch_hash = _hash_value(entry.get("patch_sha256"), "patch")
        patch = _fetch(self.catalog_base, patch_path, _MAX_PATCH_BYTES)
        if _sha256(patch) != patch_hash:
            raise PatchError("patch checksum does not match the catalog")
        return {
            "patch_path": patch_path,
            "source_sha256": source_hash,
            "patched_sha256": patched_hash,
        }, patch

    def patch_tui(self) -> PatchResult:
        install = self._install()
        self._require_supported_version(install)
        try:
            current = install.ui_path.read_bytes()
            mode = install.ui_path.stat().st_mode & 0o777
        except OSError as exc:
            raise PatchError(f"could not read the installed TUI file: {exc}") from exc
        entry, patch = self._catalog_entry(install.version)
        current_hash = _sha256(current)
        if current_hash == entry["patched_sha256"]:
            state = self._load_state(install)
            backup = Path(str(state.get("backup_path", ""))) if state else None
            return PatchResult("already_patched", backup if backup and backup.is_file() else None)
        if current_hash != entry["source_sha256"]:
            raise PatchError("installed TUI source checksum does not match the supported upstream file")

        patched = _apply_git_patch(current, patch)
        if _sha256(patched) != entry["patched_sha256"]:
            raise PatchError("patched TUI checksum does not match the catalog")

        state_dir = self._state_dir(install)
        backup_dir = state_dir / "backups"
        backup_path = backup_dir / "ui.py"
        backup_dir.mkdir(parents=True, exist_ok=True)
        if backup_path.exists():
            if _sha256(backup_path.read_bytes()) != entry["source_sha256"]:
                raise PatchError("existing backup checksum does not match the original TUI")
        else:
            _atomic_metadata(backup_path, current, 0o600)

        state = {
            "schema_version": 1,
            "version": install.version,
            "ui_path": str(install.ui_path.resolve()),
            "source_mode": mode,
            "source_sha256": entry["source_sha256"],
            "patched_sha256": entry["patched_sha256"],
            "backup_path": str(backup_path.resolve()),
        }
        state_path = self._state_path(install)
        _atomic_json(state_path, state)
        try:
            _atomic_replace(install.ui_path, patched, mode)
            if _sha256(install.ui_path.read_bytes()) != entry["patched_sha256"]:
                raise OSError("installed TUI checksum changed after replacement")
        except Exception as exc:
            rollback_error = None
            try:
                _atomic_replace(install.ui_path, current, mode)
                if _sha256(install.ui_path.read_bytes()) != entry["source_sha256"]:
                    raise OSError("restored TUI checksum does not match original")
            except Exception as rollback_exc:  # noqa: BLE001 - report both write and rollback failures
                rollback_error = rollback_exc
            if rollback_error is None:
                try:
                    state_path.unlink()
                except FileNotFoundError:
                    pass
                raise PatchError(f"patch failed and was rolled back: {exc}") from exc
            raise PatchError(f"patch failed and rollback also failed: {rollback_error}") from exc
        return PatchResult("patched", backup_path)

    def status(self) -> PatchResult:
        install = self._install()
        self._require_supported_version(install)
        state = self._load_state(install)
        if state is None:
            return PatchResult("not_patched")
        if state.get("ui_path") != str(install.ui_path.resolve()):
            raise PatchError("patch state refers to a different FreeHand TUI path")
        if state.get("schema_version") != 1 or state.get("version") != SUPPORTED_VERSION:
            raise PatchError("patch state schema or FreeHand version is unsupported")
        try:
            current_hash = _sha256(install.ui_path.read_bytes())
        except OSError as exc:
            raise PatchError(f"could not read the installed TUI file: {exc}") from exc
        backup = Path(str(state.get("backup_path", "")))
        if current_hash != state.get("patched_sha256"):
            return PatchResult(
                "modified", backup if backup.is_file() else None,
                "the TUI checksum differs from the installed patch"
            )
        if not backup.is_file() or _sha256(backup.read_bytes()) != state.get("source_sha256"):
            return PatchResult("modified", None, "the original TUI backup is missing or has changed")
        return PatchResult("patched", backup)

    def restore_tui(self) -> PatchResult:
        install = self._install()
        self._require_supported_version(install)
        state = self._load_state(install)
        if state is None:
            raise PatchError("no recorded TUI patch is available to restore")
        if state.get("ui_path") != str(install.ui_path.resolve()):
            raise PatchError("patch state refers to a different FreeHand TUI path")
        if state.get("schema_version") != 1 or state.get("version") != SUPPORTED_VERSION:
            raise PatchError("patch state schema or FreeHand version is unsupported")
        state_dir = self._state_dir(install).resolve()
        backup = Path(str(state.get("backup_path", ""))).expanduser().resolve()
        if not _is_relative_to(backup, (state_dir / "backups").resolve()):
            raise PatchError("recorded TUI backup path is outside the patch backup directory")
        try:
            current = install.ui_path.read_bytes()
            current_mode = install.ui_path.stat().st_mode & 0o777
            backup_bytes = backup.read_bytes()
        except OSError as exc:
            raise PatchError(f"could not read TUI or its backup: {exc}") from exc
        if _sha256(current) != state.get("patched_sha256"):
            raise PatchError("current TUI does not match the patched checksum; refusing to restore")
        if _sha256(backup_bytes) != state.get("source_sha256"):
            raise PatchError("backup checksum does not match the original TUI")
        source_mode = state.get("source_mode")
        if not isinstance(source_mode, int) or source_mode < 0 or source_mode > 0o777:
            raise PatchError("recorded original TUI permissions are invalid")
        try:
            _atomic_replace(install.ui_path, backup_bytes, source_mode)
            if _sha256(install.ui_path.read_bytes()) != state.get("source_sha256"):
                raise OSError("restored TUI checksum does not match backup")
        except Exception as exc:
            try:
                _atomic_replace(install.ui_path, current, current_mode)
            except Exception as rollback_exc:  # noqa: BLE001
                raise PatchError(f"restore failed and rollback also failed: {rollback_exc}") from exc
            raise PatchError(f"restore failed and original patched file was reinstated: {exc}") from exc
        try:
            self._state_path(install).unlink()
        except OSError as exc:
            raise PatchError(f"TUI was restored, but patch state cleanup failed: {exc}") from exc
        return PatchResult("restored", backup)
