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
ASYNC_ID = "async-shell-steering"
ASYNC_PATCH_PATH = "patches/freehand/0.1.5/freehand-async-shell.patch"
AGENT_PATH = "src/freehand/runtime/agent.py"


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


def multi_git_patch(before: dict[str, bytes], after: dict[str, bytes]) -> bytes:
    import difflib

    parts = []
    for path in sorted(after):
        parts.append(f"diff --git a/{path} b/{path}\n")
        parts.extend(difflib.unified_diff(before[path].decode().splitlines(True), after[path].decode().splitlines(True),
                                          fromfile=f"a/{path}", tofile=f"b/{path}"))
    return "".join(parts).encode()


class MultiCatalog:
    """Local catalog with the real two-feature shape and overlapping TUI target."""

    def __init__(self, *, unexpected_async_path: bool = False) -> None:
        self.before = {
            UI_PATH: b"original terminal UI\n",
            AGENT_PATH: b"original agent runtime\n",
        }
        self.subagents_after = {UI_PATH: b"original terminal UI\n# subagents command\n"}
        self.async_after = {
            UI_PATH: b"original terminal UI\n# async shell steering\n",
            AGENT_PATH: b"original agent runtime\n# async shell steering\n",
        }
        self.subagents_patch = git_patch(self.before[UI_PATH], self.subagents_after[UI_PATH])
        self.async_patch = multi_git_patch(self.before, self.async_after)
        subagents_entry = {
            "upstream_commit": SUPPORTED_COMMIT,
            "patch_path": PATCH_PATH,
            "patch_sha256": sha256(self.subagents_patch),
            "files": {UI_PATH: {
                "source_sha256": sha256(self.before[UI_PATH]),
                "patched_sha256": sha256(self.subagents_after[UI_PATH]),
            }},
        }
        async_files = {
            path: {"source_sha256": sha256(self.before[path]), "patched_sha256": sha256(content)}
            for path, content in self.async_after.items()
        }
        if unexpected_async_path:
            async_files["src/freehand/extra.py"] = {
                "source_sha256": "0" * 64,
                "patched_sha256": "1" * 64,
            }
        subagents_entry["patches"] = {
            ASYNC_ID: {
                "upstream_commit": SUPPORTED_COMMIT,
                "patch_path": ASYNC_PATCH_PATH,
                "patch_sha256": sha256(self.async_patch),
                "files": async_files,
            }
        }
        self.manifest = {"schema_version": 1, "versions": {SUPPORTED_VERSION: subagents_entry}}
        self.requests: list[str] = []
        self.payloads = {
            "/repo/patches/manifest.json": json.dumps(self.manifest).encode(),
            "/repo/" + PATCH_PATH: self.subagents_patch,
            "/repo/" + ASYNC_PATCH_PATH: self.async_patch,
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
    (package / "runtime").mkdir(parents=True)
    ui = package / "ui.py"
    ui.write_bytes(b"original terminal UI\n")
    (package / "runtime" / "agent.py").write_bytes(b"original agent runtime\n")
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


@pytest.fixture
def multi_catalog():
    server = MultiCatalog()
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


def _multi_patcher(fake_install, catalog, tmp_path):
    return FreeHandPatcher(fake_install, freehand_home=tmp_path / "home", catalog_base=catalog.base_url)


def _target_bytes(fake_install):
    return {
        UI_PATH: fake_install.ui_path.read_bytes(),
        AGENT_PATH: (fake_install.package_root / "runtime" / "agent.py").read_bytes(),
    }


def test_async_patch_is_explicit_idempotent_status_and_restorable(fake_install, multi_catalog, tmp_path):
    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    original = _target_bytes(fake_install)

    first = patcher.apply_patches([ASYNC_ID])
    assert first[0].status == "patched"
    assert patcher.status(ASYNC_ID).status == "patched"
    assert patcher.status("subagents").status == "not_patched"
    assert _target_bytes(fake_install) == multi_catalog.async_after

    second = patcher.apply_patches([ASYNC_ID])
    assert second[0].status == "already_patched"
    assert _target_bytes(fake_install) == multi_catalog.async_after

    restored = patcher.restore_patches([ASYNC_ID])
    assert restored[0].status == "restored"
    assert _target_bytes(fake_install) == original


@pytest.mark.parametrize("order", [
    ("subagents", ASYNC_ID),
    (ASYNC_ID, "subagents"),
])
@pytest.mark.parametrize("restore_id", ["subagents", ASYNC_ID])
def test_both_patches_apply_in_either_order_and_restore_independently(
    fake_install, multi_catalog, tmp_path, order, restore_id
):
    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    for patch_id in order:
        assert patcher.apply_patches([patch_id])[0].status == "patched"
    assert patcher.status("subagents").status == "patched"
    assert patcher.status(ASYNC_ID).status == "patched"

    patcher.apply_patches([order[0]])
    assert patcher.status(order[0]).status == "patched"
    assert patcher.restore_patches([restore_id])[0].status == "restored"

    remaining = ASYNC_ID if restore_id == "subagents" else "subagents"
    assert patcher.status(restore_id).status == "not_patched"
    assert patcher.status(remaining).status == "patched"
    expected = multi_catalog.async_after if remaining == ASYNC_ID else {
        **multi_catalog.before,
        **multi_catalog.subagents_after,
    }
    assert _target_bytes(fake_install) == expected


def test_both_patches_can_be_selected_in_one_transaction(fake_install, multi_catalog, tmp_path):
    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    results = patcher.apply_patches(["subagents", ASYNC_ID])
    assert [result.status for result in results] == ["patched", "patched"]
    assert patcher.status("subagents").status == "patched"
    assert patcher.status(ASYNC_ID).status == "patched"
    assert [result.status for result in patcher.restore_patches(["subagents", ASYNC_ID])] == [
        "restored", "restored"
    ]
    assert _target_bytes(fake_install) == multi_catalog.before


def test_multi_file_replace_failure_restores_every_target_byte_for_byte(
    fake_install, multi_catalog, tmp_path, monkeypatch
):
    import freehand_subagent_patch.patcher as patcher_module

    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    original = _target_bytes(fake_install)
    real_replace = patcher_module._atomic_replace
    calls = 0

    def fail_after_one_target(target, content, mode):
        nonlocal calls
        calls += 1
        real_replace(target, content, mode)
        if calls == 1:
            raise OSError("simulated second-target failure")

    monkeypatch.setattr(patcher_module, "_atomic_replace", fail_after_one_target)
    with pytest.raises(PatchError, match="rolled back"):
        patcher.apply_patches([ASYNC_ID])
    assert _target_bytes(fake_install) == original
    assert patcher.status(ASYNC_ID).status == "not_patched"


def test_unknown_patch_id_and_unexpected_target_path_fail_before_writes(fake_install, multi_catalog, tmp_path):
    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    original = _target_bytes(fake_install)
    requests_before = len(multi_catalog.requests)
    with pytest.raises(PatchError, match="unknown patch"):
        patcher.apply_patches(["typo"])
    assert _target_bytes(fake_install) == original
    assert len(multi_catalog.requests) == requests_before

    bad_catalog = MultiCatalog(unexpected_async_path=True)
    try:
        bad_patcher = _multi_patcher(fake_install, bad_catalog, tmp_path / "bad")
        with pytest.raises(PatchError, match="target paths"):
            bad_patcher.apply_patches([ASYNC_ID])
        assert _target_bytes(fake_install) == original
        assert not list((tmp_path / "bad").rglob("*.py"))
    finally:
        bad_catalog.close()

    malicious_catalog = MultiCatalog()
    try:
        extra_path = "src/freehand/extra.py"
        extra_diff = (
            f"diff --git a/{extra_path} b/{extra_path}\n"
            f"--- a/{extra_path}\n+++ b/{extra_path}\n@@ -1 +1,2 @@\n"
            "existing file\n+unexpected target\n"
        ).encode()
        malicious_catalog.async_patch += extra_diff
        entry = malicious_catalog.manifest["versions"][SUPPORTED_VERSION]["patches"][ASYNC_ID]
        entry["patch_sha256"] = sha256(malicious_catalog.async_patch)
        malicious_catalog.payloads["/repo/patches/manifest.json"] = json.dumps(
            malicious_catalog.manifest
        ).encode()
        malicious_catalog.payloads["/repo/" + ASYNC_PATCH_PATH] = malicious_catalog.async_patch
        malicious_patcher = _multi_patcher(fake_install, malicious_catalog, tmp_path / "malicious")
        with pytest.raises(PatchError, match="target paths"):
            malicious_patcher.apply_patches([ASYNC_ID])
        assert _target_bytes(fake_install) == original
        assert not list((tmp_path / "malicious").rglob("*.py"))
    finally:
        malicious_catalog.close()


def test_async_source_drift_and_unsupported_version_fail_before_writes(fake_install, multi_catalog, tmp_path):
    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    agent_path = fake_install.package_root / "runtime" / "agent.py"
    agent_path.write_bytes(b"local drift\n")
    changed = _target_bytes(fake_install)
    with pytest.raises(PatchError, match="source checksum"):
        patcher.apply_patches([ASYNC_ID])
    assert _target_bytes(fake_install) == changed
    assert not list((tmp_path / "home").rglob("*.py"))

    fake_install.version = "0.1.6"
    with pytest.raises(PatchError, match="supports FreeHand 0.1.5"):
        patcher.apply_patches([ASYNC_ID])
    assert _target_bytes(fake_install) == changed


def test_legacy_tui_state_migrates_when_async_patch_is_added(fake_install, multi_catalog, tmp_path):
    patcher = _multi_patcher(fake_install, multi_catalog, tmp_path)
    original_ui = fake_install.ui_path.read_bytes()
    subagents_patch = patcher.patch_tui()
    backup_path = subagents_patch.backup_path
    assert backup_path is not None

    # State written by the previous patcher schema for an existing /subagents installation.
    legacy = {
        "schema_version": 1,
        "version": SUPPORTED_VERSION,
        "ui_path": str(fake_install.ui_path.resolve()),
        "source_mode": fake_install.ui_path.stat().st_mode & 0o777,
        "source_sha256": sha256(original_ui),
        "patched_sha256": sha256(multi_catalog.subagents_after[UI_PATH]),
        "backup_path": str(backup_path.resolve()),
    }
    patcher._state_path(fake_install).write_text(json.dumps(legacy), encoding="utf-8")

    result = patcher.apply_patches([ASYNC_ID])
    assert result[0].status == "patched"
    assert patcher.status("subagents").status == "patched"
    assert patcher.status(ASYNC_ID).status == "patched"
    assert _target_bytes(fake_install)[AGENT_PATH] == multi_catalog.async_after[AGENT_PATH]


def test_cli_selects_async_patch_and_preserves_legacy_tui_command(monkeypatch, capsys):
    from freehand_subagent_patch import cli

    calls = []

    class StubPatcher:
        def patch_tui(self):
            calls.append(("patch_tui",))
            return SimpleNamespace(status="patched", backup_path=None, message="")

        def restore_tui(self):
            calls.append(("restore_tui",))
            return SimpleNamespace(status="restored", backup_path=None, message="")

        def apply_patches(self, patch_ids):
            calls.append(("apply_patches", tuple(patch_ids)))
            return [SimpleNamespace(status="patched", backup_path=None, message="") for _ in patch_ids]

        def restore_patches(self, patch_ids):
            calls.append(("restore_patches", tuple(patch_ids)))
            return [SimpleNamespace(status="restored", backup_path=None, message="") for _ in patch_ids]

        def status(self, patch_id):
            calls.append(("status", patch_id))
            return SimpleNamespace(status="patched", backup_path=None, message="")

    monkeypatch.setattr(cli, "FreeHandPatcher", StubPatcher)
    assert cli.main(["patch", ASYNC_ID, "subagents"]) == 0
    assert calls == [("apply_patches", (ASYNC_ID, "subagents"))]
    assert capsys.readouterr().out.splitlines() == [
        f"{ASYNC_ID}: patched",
        "subagents: patched",
    ]

    assert cli.main(["restore", ASYNC_ID]) == 0
    assert calls[-1] == ("restore_patches", (ASYNC_ID,))
    assert cli.main(["status", ASYNC_ID]) == 0
    assert calls[-1] == ("status", ASYNC_ID)

    assert cli.main(["patch-tui"]) == 0
    assert calls[-1] == ("patch_tui",)
    assert cli.main(["restore-tui"]) == 0
    assert calls[-1] == ("restore_tui",)
    assert cli.main(["status"]) == 0
    assert calls[-1] == ("status", "subagents")
    assert capsys.readouterr().out.splitlines()[-1] == "patched"
