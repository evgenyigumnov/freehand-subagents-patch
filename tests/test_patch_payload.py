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
