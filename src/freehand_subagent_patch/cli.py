"""Command line interface for explicitly patching, restoring, or inspecting the TUI."""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from .detect import DetectionError
from .patcher import PATCH_IDS, FreeHandPatcher, PatchError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="freehand-subagent-patch")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("patch-tui", help="download and install the optional FreeHand TUI patch")
    commands.add_parser("restore-tui", help="restore the checksum-verified original TUI backup")
    patch = commands.add_parser("patch", help="apply one or both optional FreeHand patches")
    patch.add_argument("patch_ids", nargs="+", choices=PATCH_IDS, metavar="PATCH_ID")
    restore = commands.add_parser("restore", help="restore one or both optional FreeHand patches")
    restore.add_argument("patch_ids", nargs="+", choices=PATCH_IDS, metavar="PATCH_ID")
    status = commands.add_parser("status", help="show an optional patch state")
    status.add_argument("patch_id", nargs="?", choices=PATCH_IDS, default="subagents", metavar="PATCH_ID")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    patcher = FreeHandPatcher()
    try:
        if args.command == "patch-tui":
            results = [("subagents", patcher.patch_tui())]
        elif args.command == "restore-tui":
            results = [("subagents", patcher.restore_tui())]
        elif args.command == "patch":
            results = list(zip(args.patch_ids, patcher.apply_patches(args.patch_ids)))
        elif args.command == "restore":
            results = list(zip(args.patch_ids, patcher.restore_patches(args.patch_ids)))
        else:
            results = [(args.patch_id, patcher.status(args.patch_id))]
    except (DetectionError, PatchError) as exc:
        print(f"freehand-subagent-patch: {exc}", file=sys.stderr)
        return 1
    for patch_id, result in results:
        legacy_status = args.command == "status" and args.patch_id == "subagents"
        label = "" if args.command in ("patch-tui", "restore-tui") or legacy_status else f"{patch_id}: "
        print(label + result.status.replace("_", " "))
        if result.backup_path is not None:
            print(f"backup: {result.backup_path}")
        if result.message:
            print(result.message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
