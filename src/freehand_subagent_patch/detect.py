"""Locate the official Ubuntu uv-tool installation of FreeHand."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union


class DetectionError(RuntimeError):
    """The active FreeHand executable is not a supported official install."""


@dataclass(frozen=True)
class FreeHandInstall:
    executable: Path
    interpreter: Path
    tool_root: Path
    package_root: Path
    ui_path: Path
    version: str


_TOOL_LINE = re.compile(r"^freehand-ai\s+v([^\s]+)\s+\((.+)\)\s*$")
_COMMAND_LINE = re.compile(r"^\s*-\s+freehand\s+\((.+)\)\s*$")


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _ubuntu_id(os_release_path: Path) -> str:
    try:
        lines = os_release_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise DetectionError(f"cannot read operating system identity: {exc}") from exc
    values = {}
    for line in lines:
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value.strip().strip('"').strip("'")
    return values.get("ID", "").lower()


def _listed_install(output: str, selected: Path) -> tuple[str, Path]:
    version: Optional[str] = None
    tool_root: Optional[Path] = None
    for line in output.splitlines():
        match = _TOOL_LINE.match(line.strip())
        if match:
            version, raw_root = match.groups()
            tool_root = Path(raw_root).expanduser().resolve()
            continue
        command = _COMMAND_LINE.match(line)
        if command and tool_root is not None:
            command_path = Path(command.group(1)).expanduser().resolve()
            if selected == command_path:
                return version or "", tool_root
    raise DetectionError("the selected freehand command is not listed as a uv tool executable")


def detect_freehand(
    executable: Optional[Union[os.PathLike, str]] = None,
    uv_executable: Optional[Union[os.PathLike, str]] = None,
    os_release_path: Union[os.PathLike, str] = "/etc/os-release",
    path: Optional[str] = None,
) -> FreeHandInstall:
    """Validate and return the active official FreeHand uv-tool installation."""
    if _ubuntu_id(Path(os_release_path)) != "ubuntu":
        raise DetectionError("the TUI patcher currently supports Ubuntu only")

    selected_raw = str(executable) if executable is not None else shutil.which("freehand", path=path)
    if not selected_raw:
        raise DetectionError("cannot find the freehand executable")
    selected = Path(selected_raw).expanduser().resolve()

    uv_raw = str(uv_executable) if uv_executable is not None else shutil.which("uv", path=path)
    if not uv_raw:
        raise DetectionError("cannot find uv; the supported installation must be a uv tool")
    try:
        completed = subprocess.run(
            [uv_raw, "tool", "list", "--show-paths"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DetectionError(f"could not inspect installed uv tools: {exc}") from exc
    tool_version, tool_root = _listed_install(completed.stdout, selected)

    try:
        with selected.open("r", encoding="utf-8") as launcher:
            shebang = launcher.readline().strip()
    except OSError as exc:
        raise DetectionError(f"cannot read the FreeHand launcher: {exc}") from exc
    if not shebang.startswith("#!"):
        raise DetectionError("the FreeHand launcher has no interpreter shebang")
    # Keep the launcher path: uv's per-tool interpreter can be a symlink to its shared Python cache.
    interpreter = Path(shebang[2:].split()[0]).expanduser().absolute()
    if not _is_relative_to(interpreter, tool_root) or not interpreter.is_file():
        raise DetectionError("the FreeHand launcher does not use its official uv-tool interpreter")

    probe = (
        "import json, pathlib, freehand, freehand.runtime.agent; "
        "print(json.dumps({'package_version': getattr(freehand, '__version__', None), "
        "'runtime_version': getattr(freehand.runtime.agent, 'VERSION', None), "
        "'package_file': str(pathlib.Path(freehand.__file__).resolve())}))"
    )
    try:
        result = subprocess.run(
            [str(interpreter), "-c", probe],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        details = json.loads(result.stdout)
        package_file = Path(details["package_file"]).resolve()
        package_root = package_file.parent
        package_version = details.get("package_version")
        runtime_version = details.get("runtime_version")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise DetectionError(f"could not inspect the installed FreeHand package: {exc}") from exc

    if package_version != runtime_version or package_version != tool_version:
        raise DetectionError(
            "FreeHand version mismatch between uv tool, package, and runtime "
            f"({tool_version}, {package_version}, {runtime_version})"
        )
    if not _is_relative_to(package_root, tool_root):
        raise DetectionError("the imported FreeHand package is outside its official uv tool")
    ui_path = (package_root / "ui.py").resolve()
    if not _is_relative_to(ui_path, package_root) or not ui_path.is_file():
        raise DetectionError("the installed FreeHand TUI file could not be located")

    return FreeHandInstall(
        executable=selected,
        interpreter=interpreter,
        tool_root=tool_root,
        package_root=package_root,
        ui_path=ui_path,
        version=str(package_version),
    )
