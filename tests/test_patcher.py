"""Offline end-to-end scenarios for the explicit TUI patch command."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from types import SimpleNamespace

import pytest

from freehand_subagent_patch.patcher import FreeHandPatcher, PatchError, SUPPORTED_COMMIT, SUPPORTED_VERSION


UI_PATH = "src/freehand/ui.py"
PATCH_PATH = "patches/freehand/0.1.5/freehand-subagents.patch"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_patch(before: bytes, after: bytes) -> bytes:
    import difflib

    lines = [
        "diff --git a/src/freehand/ui.py b/src/freehand/ui.py\n",
    ]
    lines.extend(difflib.unified_diff(before.decode().splitlines(True), after.decode().splitlines(True),
                                     fromfile="a/src/freehand/ui.py", tofile="b/src/freehand/ui.py"))
    return "".join(lines).encode()


class Catalog:
    def __init__(self, tmp_path: Path, entry_version: str = SUPPORTED_VERSION,
                 patch_hash_override: Optional[str] = None, patched_hash_override: Optional[str] = None,
                 include_version: bool = True) -> None:
        self.before = b"original terminal UI\n"
        self.after = b"original terminal UI\n# subagents command\n"
        self.patch = git_patch(self.before, self.after)
        entry = {
            "upstream_commit": SUPPORTED_COMMIT,
            "patch_path": PATCH_PATH,
            "patch_sha256": patch_hash_override or sha256(self.patch),
            "files": {UI_PATH: {
                "source_sha256": sha256(self.before),
                "patched_sha256": patched_hash_override or sha256(self.after),
            }},
        }
        self.manifest = {"schema_version": 1, "versions": {}}
        if include_version:
            self.manifest["versions"][entry_version] = entry
        self.requests: list[str] = []
        self.payloads = {
            "/repo/patches/manifest.json": json.dumps(self.manifest).encode(),
            "/repo/" + PATCH_PATH: self.patch,
        }

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append(self.path)
                body = owner.payloads.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}/repo/"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def fake_install(tmp_path):
    tool_root = tmp_path / "uv" / "tools" / "freehand-ai"
    package = tool_root / "lib" / "python3.12" / "site-packages" / "freehand"
    package.mkdir(parents=True)
    ui = package / "ui.py"
    ui.write_bytes(b"original terminal UI\n")
    return SimpleNamespace(
        executable=tmp_path / "bin" / "freehand",
        interpreter=tool_root / "bin" / "python",
        tool_root=tool_root,
        package_root=package,
        ui_path=ui,
        version=SUPPORTED_VERSION,
    )


@pytest.fixture
def catalog(tmp_path):
    server = Catalog(tmp_path)
    try:
        yield server
    finally:
        server.close()


def test_patch_is_explicit_idempotent_status_and_recoverably_restorable(fake_install, catalog, tmp_path):
    patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
    original = fake_install.ui_path.read_bytes()

    first = patcher.patch_tui()
    assert first.status == "patched"
    assert fake_install.ui_path.read_bytes() == catalog.after
    assert first.backup_path.read_bytes() == original
    assert patcher.status().status == "patched"

    second = patcher.patch_tui()
    assert second.status == "already_patched"
    assert second.backup_path == first.backup_path

    restored = patcher.restore_tui()
    assert restored.status == "restored"
    assert fake_install.ui_path.read_bytes() == original
    assert patcher.status().status == "not_patched"


def test_unsupported_version_and_missing_entry_fail_before_writes(fake_install, tmp_path):
    catalog = Catalog(tmp_path, include_version=False)
    try:
        original = fake_install.ui_path.read_bytes()
        fake_install.version = "0.1.6"
        patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
        with pytest.raises(PatchError, match="supports FreeHand 0.1.5"):
            patcher.patch_tui()
        assert catalog.requests == []
        assert fake_install.ui_path.read_bytes() == original

        fake_install.version = SUPPORTED_VERSION
        with pytest.raises(PatchError, match="no catalog entry"):
            patcher.patch_tui()
        assert fake_install.ui_path.read_bytes() == original
    finally:
        catalog.close()


@pytest.mark.parametrize("override", ["patch", "patched"])
def test_checksum_mismatch_fails_before_target_or_backup_changes(fake_install, tmp_path, override):
    catalog = Catalog(
        tmp_path,
        patch_hash_override="0" * 64 if override == "patch" else None,
        patched_hash_override="0" * 64 if override == "patched" else None,
    )
    try:
        original = fake_install.ui_path.read_bytes()
        patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
        with pytest.raises(PatchError, match="checksum"):
            patcher.patch_tui()
        assert fake_install.ui_path.read_bytes() == original
        assert not list((tmp_path / "home").rglob("ui.py"))
    finally:
        catalog.close()


def test_post_replace_failure_rolls_back_from_backup(fake_install, catalog, tmp_path, monkeypatch):
    import freehand_subagent_patch.patcher as patcher_module

    patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
    original = fake_install.ui_path.read_bytes()
    real_replace = patcher_module._atomic_replace
    calls = 0

    def fail_after_install(target, content, mode):
        nonlocal calls
        calls += 1
        real_replace(target, content, mode)
        if calls == 1:
            raise OSError("simulated post-replace failure")

    monkeypatch.setattr(patcher_module, "_atomic_replace", fail_after_install)
    with pytest.raises(PatchError, match="rolled back"):
        patcher.patch_tui()
    assert fake_install.ui_path.read_bytes() == original
    assert list((tmp_path / "home").rglob("ui.py"))


def test_restore_refuses_to_overwrite_a_locally_modified_ui(fake_install, catalog, tmp_path):
    patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
    patcher.patch_tui()
    fake_install.ui_path.write_bytes(b"local change\n")
    with pytest.raises(PatchError, match="does not match the patched checksum"):
        patcher.restore_tui()
    assert fake_install.ui_path.read_bytes() == b"local change\n"


def test_restore_refuses_old_patch_state_after_freehand_upgrade(fake_install, catalog, tmp_path):
    patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
    result = patcher.patch_tui()
    patched = fake_install.ui_path.read_bytes()
    backup = result.backup_path.read_bytes()
    state_path = patcher._state_path(fake_install)
    state = state_path.read_bytes()

    fake_install.version = "0.1.6"
    with pytest.raises(PatchError, match="supports FreeHand 0.1.5"):
        patcher.restore_tui()

    assert fake_install.ui_path.read_bytes() == patched
    assert result.backup_path.read_bytes() == backup
    assert state_path.read_bytes() == state


def test_status_refuses_to_report_old_patch_state_after_freehand_upgrade(fake_install, catalog, tmp_path):
    patcher = FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)
    patcher.patch_tui()
    fake_install.version = "0.1.6"

    with pytest.raises(PatchError, match="supports FreeHand 0.1.5"):
        patcher.status()


def test_payload_download_is_https_or_local_test_fixture_only(fake_install, tmp_path):
    from freehand_subagent_patch.patcher import DEFAULT_CATALOG_BASE

    assert DEFAULT_CATALOG_BASE.startswith("https://")
    assert fake_install.ui_path.read_bytes() == b"original terminal UI\n"


def test_console_scripts_are_declared_without_freehand_dependencies():
    project = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r"(?ms)^dependencies\s*=\s*\[\s*\]", project)
    assert re.search(r'(?m)^freehand-subagent-patch\s*=\s*"freehand_subagent_patch\.cli:main"$', project)
    assert re.search(
        r'(?m)^freehand-subagents-mcp\s*=\s*"freehand_subagent_patch\.server\.protocol:main"$', project)
