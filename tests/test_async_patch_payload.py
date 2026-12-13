"""Offline validation for the pinned asynchronous shell-steering patch artifact."""

import hashlib
import json
import re
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
VERSION = "0.1.5"
UPSTREAM_COMMIT = "50ffa8842478ff61982d1b2b543fe8486412566c"
PATCH_ID = "async-shell-steering"
PATCH_PATH = "patches/freehand/0.1.5/freehand-async-shell.patch"
TARGETS = {
    "src/freehand/runtime/agent.py",
    "src/freehand/ui.py",
}
SOURCE_SHA256 = {
    "src/freehand/runtime/agent.py": "0b518e3ca16cd681bd0204f107400dcc62686e461b53aef1703b69719939abba",
    "src/freehand/ui.py": "dbfcd154f081042235c7082825f1cc152f25c08b5f16acfd2ac8a6cff25539e7",
}
PATCHED_SHA256 = {
    "src/freehand/runtime/agent.py": "5b2ed4bed98e80e1d1cfebafe786ed9cf6326810c3019a6a185370cb47f12995",
    "src/freehand/ui.py": "99422da2c974ff00ad6ca3af6bbd81c2b326f8359f553d7e8ed3fef63620a324",
}


def _entry():
    manifest = json.loads((REPO / "patches" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    version = manifest["versions"][VERSION]
    patches = version.get("patches")
    assert isinstance(patches, dict) and PATCH_ID in patches, (
        f"manifest is missing the {PATCH_ID} patch entry"
    )
    entry = patches[PATCH_ID]
    assert entry["upstream_commit"] == UPSTREAM_COMMIT
    return entry


def test_manifest_describes_exact_async_patch_targets_and_pinned_sources():
    entry = _entry()
    assert entry["patch_path"] == PATCH_PATH
    assert set(entry["files"]) == TARGETS
    for path in TARGETS:
        file_entry = entry["files"][path]
        assert file_entry["source_sha256"] == SOURCE_SHA256[path]
        assert file_entry["patched_sha256"] == PATCHED_SHA256[path]
        assert re.fullmatch(r"[0-9a-f]{64}", file_entry["patched_sha256"])
        assert file_entry["patched_sha256"] != file_entry["source_sha256"]


def test_async_payload_checksum_and_diff_paths_match_manifest():
    entry = _entry()
    payload = (REPO / entry["patch_path"]).read_bytes()
    assert hashlib.sha256(payload).hexdigest() == entry["patch_sha256"]

    changed = {
        new_path.decode("ascii")
        for _, new_path in re.findall(rb"^diff --git a/(.+?) b/(.+?)$", payload, re.MULTILINE)
    }
    assert changed == TARGETS
