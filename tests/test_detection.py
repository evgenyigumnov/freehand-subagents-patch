"""Offline checks for locating the official Ubuntu uv-tool installation."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

import pytest

from freehand_subagent_patch.detect import DetectionError, detect_freehand


def make_install(tmp_path, *, package_version="0.1.5", runtime_version="0.1.5", tool_version="0.1.5"):
    tool_root = tmp_path / "uv-tools" / "freehand-ai"
    python = tool_root / "bin" / "python"
    python.parent.mkdir(parents=True)
    shared_python = tmp_path / "shared-uv-python" / "python"
    shared_python.parent.mkdir(parents=True)
    site = tool_root / "lib" / "python3.12" / "site-packages"
    package = site / "freehand"
    (package / "runtime").mkdir(parents=True)
    (package / "__init__.py").write_text(f'__version__ = "{package_version}"\n')
    (package / "runtime" / "__init__.py").write_text("")
    (package / "runtime" / "agent.py").write_text(f'VERSION = "{runtime_version}"\n')
    (package / "ui.py").write_text("# TUI\n")
    shared_python.write_text(
        "#!/bin/sh\n"
        + "PYTHONPATH=" + shlex.quote(str(site)) + " exec " + shlex.quote(sys.executable) + " \"$@\"\n"
    )
    shared_python.chmod(0o755)
    python.symlink_to(shared_python)

    bin_dir = tmp_path / "local-bin"
    bin_dir.mkdir()
    executable = bin_dir / "freehand"
    executable.write_text(f"#!{python}\n")
    executable.chmod(0o755)

    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        "cat <<'FREEHAND_TOOL_LIST'\n"
        f"freehand-ai v{tool_version} ({tool_root})\n"
        f"- freehand ({executable})\n"
        "FREEHAND_TOOL_LIST\n"
    )
    uv.chmod(0o755)
    os_release = tmp_path / "os-release"
    os_release.write_text('ID=ubuntu\nID_LIKE="debian"\n')
    return executable, uv, os_release, tool_root, package


def test_detects_matching_official_ubuntu_uv_tool(tmp_path):
    executable, uv, os_release, tool_root, package = make_install(tmp_path)
    install = detect_freehand(executable=executable, uv_executable=uv, os_release_path=os_release)
    assert install.executable == executable.resolve()
    assert install.tool_root == tool_root.resolve()
    assert install.interpreter == (tool_root / "bin" / "python")
    assert install.package_root == package.resolve()
    assert install.ui_path == (package / "ui.py").resolve()
    assert install.version == "0.1.5"


def test_detection_rejects_non_ubuntu_and_non_uv_install(tmp_path):
    executable, uv, os_release, *_ = make_install(tmp_path)
    os_release.write_text("ID=debian\n")
    with pytest.raises(DetectionError, match="Ubuntu"):
        detect_freehand(executable=executable, uv_executable=uv, os_release_path=os_release)

    os_release.write_text("ID=ubuntu\n")
    with pytest.raises(DetectionError, match="uv tool"):
        detect_freehand(executable=executable, uv_executable=None, os_release_path=os_release,
                        path=str(executable.parent))


@pytest.mark.parametrize("package_version,runtime_version", [("0.1.4", "0.1.5"), ("0.1.5", "0.1.4")])
def test_detection_cross_checks_package_and_runtime_versions(tmp_path, package_version, runtime_version):
    executable, uv, os_release, *_ = make_install(
        tmp_path, package_version=package_version, runtime_version=runtime_version)
    with pytest.raises(DetectionError, match="version mismatch"):
        detect_freehand(executable=executable, uv_executable=uv, os_release_path=os_release)
