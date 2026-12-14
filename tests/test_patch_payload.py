"""Local validation for the pinned /subagents patch catalog entry."""

import hashlib
import json
import re
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
VERSION = "0.1.5"
UPSTREAM_COMMIT = "50ffa8842478ff61982d1b2b543fe8486412566c"
UI_PATH = "src/freehand/ui.py"
PATCH_ID = "subagents"


def _entry():
    manifest = json.loads((REPO / "patches" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    version = manifest["versions"][VERSION]
    assert version["upstream_commit"] == UPSTREAM_COMMIT
    return version["patches"][PATCH_ID]


def test_manifest_describes_exactly_the_supported_ui_patch():
    entry = _entry()
    assert entry["patch_path"] == "patches/freehand/0.1.5/freehand-subagents.patch"
    assert set(entry["files"]) == {UI_PATH}
    for name in ("source_sha256", "patched_sha256"):
        assert re.fullmatch(r"[0-9a-f]{64}", entry["files"][UI_PATH][name])


def test_patch_checksum_and_paths_match_manifest():
    entry = _entry()
    payload_path = REPO / entry["patch_path"]
    payload = payload_path.read_bytes()
    assert hashlib.sha256(payload).hexdigest() == entry["patch_sha256"]

    changed = {
        new_path.decode("ascii")
        for _, new_path in re.findall(rb"^diff --git a/(.+?) b/(.+?)$", payload, re.MULTILINE)
    }
    assert changed == {UI_PATH}


def test_subagents_command_is_allowed_while_tui_is_busy():
    payload = (REPO / _entry()["patch_path"]).read_text(encoding="utf-8")
    hunks = re.split(r"(?m)(?=^@@ )", payload)
    assert any(
        "BUSY_OK" in hunk and re.search(r'(?m)^\+.*"/subagents"', hunk)
        for hunk in hunks
    ), "/subagents must be added to FreeHand's commands that can run mid-turn"


def test_resume_command_keeps_freehands_busy_turn_behavior():
    payload = (REPO / _entry()["patch_path"]).read_text(encoding="utf-8")
    hunks = re.split(r"(?m)(?=^@@ )", payload)
    busy_hunk = next(hunk for hunk in hunks if "BUSY_OK" in hunk)
    assert not re.search(r'(?m)^\+.*"/resume"', busy_hunk), (
        "/resume should stay in the input until the active model turn finishes"
    )


def test_subagent_view_is_read_only_and_returns_to_the_orchestrator():
    payload = (REPO / _entry()["patch_path"]).read_text(encoding="utf-8")
    assert "read-only" in payload.lower()
    assert "Esc returns to the orchestrator" in payload
    assert "self.open(child)" not in payload, "the viewer must not replace the orchestrator's Agent"
    assert "tree_owner_id" in payload, "ordinary session resume must not open child sessions interactively"
