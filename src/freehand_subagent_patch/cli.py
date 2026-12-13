"""Command line interface for explicitly patching, restoring, or inspecting the TUI."""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from .detect import DetectionError
from .patcher import FreeHandPatcher, PatchError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="freehand-subagent-patch")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("patch-tui", help="download and install the optional FreeHand TUI patch")
    commands.add_parser("restore-tui", help="restore the checksum-verified original TUI backup")
    commands.add_parser("status", help="show the optional TUI patch state")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    patcher = FreeHandPatcher()
    try:
        if args.command == "patch-tui":
            result = patcher.patch_tui()
        elif args.command == "restore-tui":
            result = patcher.restore_tui()
        else:
            result = patcher.status()
    except (DetectionError, PatchError) as exc:
        print(f"freehand-subagent-patch: {exc}", file=sys.stderr)
        return 1
    print(result.status.replace("_", " "))
    if result.backup_path is not None:
        print(f"backup: {result.backup_path}")
    if result.message:
        print(result.message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
