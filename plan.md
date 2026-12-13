# Plan: FreeHand Subagent Patcher

**Status:** planning only. No patcher or FreeHand runtime implementation has been started.  
**Target:** Microsoft FreeHand `0.1.5`, official `install.sh` / `uv tool` installation on Ubuntu.  
**Patch catalog:** `https://github.com/evgenyigumnov/freehand-subagents-patch`.

## Goal

Create a `freehand-subagent-patch` CLI that detects the installed FreeHand version, retrieves its exact patch from the public GitHub catalog, and applies it in place. The first release supports `0.1.5`; unsupported versions return a clear error without modifying FreeHand.

The FreeHand patch adds native terminal subagents: separate sessions and context, collaboration tools, configurable nesting/concurrency, per-agent Markdown definitions, user steering while the root waits, and `/subagents` inspection in the CLI.

## Acceptance criteria

- The patcher runs on Ubuntu against FreeHand installed by the official script, which installs FreeHand through `uv tool`.
- The patcher detects and cross-checks the installed version before writing files. Only `0.1.5` is accepted initially.
- The exact version's patch is fetched from this project's public GitHub repository. A missing catalog entry or checksum mismatch fails before application.
- Patch application is idempotent, creates recoverable backups, verifies the patched files, and restores originals if application fails.
- The model can use `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, and `list_agents` from a native FreeHand session.
- A child starts with only its task and project instructions unless `fork_context: true` requests full parent history. Its default working directory is the parent's; `spawn_agent` may set a different absolute path.
- The root delegates only on direct user request or applicable project/skill instructions. It waits for active children before finalizing and combines their results.
- The terminal remains steerable during child waits. User status requests or task changes reach the root; it can message or stop children as needed.
- Maximum depth defaults to `1`; tree-wide concurrency defaults to `3`. Per-agent concurrency can be overridden in `spawn` or an agent Markdown file, and may raise the effective limit beyond `3`. Agent Markdown settings override conflicting `spawn` values.
- Agent definitions can be loaded globally from `~/.freehand/agents/*.md` and per project from `.freehand/agents/*.md`.
- The initial patch does not change FreeHand's web, desktop, ACP, or other platform support.

## Confirmed constraints and decisions

- Patch the installed FreeHand package in place. The user reruns the patcher after updating FreeHand.
- Support Ubuntu, the official `uv tool` install path, and FreeHand `0.1.5` only.
- Store both the patcher and versioned patch catalog in this repository's public GitHub repository.
- Children are separate FreeHand processes/sessions and share the chosen filesystem path. Each child may have a separate absolute workdir.
- Default model and reasoning effort inherit from the parent. Spawn may override them unless the selected agent file sets them; the file then wins.
- Nested spawning is allowed, but the default depth limit `1` permits only root-to-child spawning.
- Global concurrency `3` is the tree-wide default; agent-specific settings in Markdown may raise the effective budget.
- Spawn-level concurrency can override the default unless the selected agent Markdown file sets that field; then the file wins.
- The only user interface in the first version is FreeHand's CLI.

## Existing source facts

The target source is pinned to upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c` (`v0.1.5`). Its runtime currently advertises one tool (`bash`) and dispatches only that tool in `Agent.run_turn`. Sessions are stored under the FreeHand home and already have independent `session.json`, `config.json`, transcript, state, and lock files. `ui.Interactive` processes slash commands and already queues/steers messages while the model works. See [ARCHITECTURE.md](ARCHITECTURE.md) for the source paths and component boundaries.

## Planned files

New files in this repository:

- `pyproject.toml` — package metadata and the `freehand-subagent-patch` console entry point.
- `src/freehand_subagent_patch/__init__.py` and `__main__.py` — package and module entry points.
- `src/freehand_subagent_patch/cli.py` — command-line arguments and user-facing output.
- `src/freehand_subagent_patch/detect.py` — Ubuntu, `freehand` executable, uv environment, and version detection.
- `src/freehand_subagent_patch/catalog.py` — HTTPS manifest and artifact retrieval/checksum validation.
- `src/freehand_subagent_patch/apply.py` — staging, backup, atomic replacement, rollback, and already-patched detection.
- `patches/manifest.json` and `patches/freehand/0.1.5/freehand-subagents.patch` — exact-version patch catalog.
- `tests/` — offline tests for detection, catalog validation, patch application, rollback, and idempotency.
- `README.md` — install, run, compatibility, restore, and supported-feature instructions.

The `0.1.5` patch payload is expected to add `src/freehand/runtime/subagents.py` and update upstream `runtime/agent.py`, `session.py`, `ui.py`, and `prompt.md`. The exact diff will be finalized against the pinned upstream tree during implementation.

## Implementation steps

1. **Build the patched runtime and collaboration protocol.**

   **Files:** In a temporary checkout of FreeHand `v0.1.5`, update `src/freehand/runtime/agent.py` and `src/freehand/prompt.md`; add `src/freehand/runtime/subagents.py`. The resulting unified diff will later be stored at `patches/freehand/0.1.5/freehand-subagents.patch`.

   **Action:** Add provider-neutral function schemas and dispatch for the collaboration tools. Implement child-session creation, task-only context by default, full-context fork, model/effort resolution, absolute workdir validation, depth checks, shared-tree concurrency accounting, mailboxes, result collection, and child stop handling. Keep runtime code standard-library-only and Python 3.9-compatible.

   **Validation:** In a disposable `v0.1.5` checkout, exercise the tool schemas and dispatch with existing fake providers; verify missing/invalid arguments, depth limits, default context isolation, `fork_context: true`, and child completion without real model API calls.

2. **Add agent settings and session lifecycle integration.**

   **Files:** In the temporary FreeHand checkout, update `src/freehand/session.py`; add agent-definition loading code under `src/freehand/` if the runtime module should not own it. The exact upstream diff remains part of `patches/freehand/0.1.5/freehand-subagents.patch`.

   **Action:** Load global and project agent Markdown files, resolve project-local files before global files, parse front matter and body instructions, and lock fields set by a selected file above conflicting spawn values. Copy the parent's resolved provider/session configuration before applying permitted agent settings. Persist parent-child IDs and statuses without sharing transcript files between sessions.

   **Validation:** Use temporary home/project directories to check global and project discovery, project-over-global name resolution, file-over-spawn precedence, fallback to parent model/effort, and persistence across process restarts.

3. **Add terminal orchestration controls and live steering.**

   **Files:** In the temporary FreeHand checkout, update `src/freehand/ui.py` and any required runtime/session glue; include the changes in the same versioned patch.

   **Action:** Add `/subagents` to the CLI command menu. Show active/completed agents and permit opening a child thread for inspection. Make `wait_agent` yield to a user message without stopping children; let the root answer status questions, send follow-ups, and stop agents when the user changes scope. Keep web, desktop, and ACP untouched.

   **Validation:** Drive the terminal interaction with the existing pseudo-terminal driver and fake providers. Confirm status questions are handled while a child remains active, task changes can be sent to a child, stop works, and root finalization waits for requested child results.

4. **Create and verify the versioned patch payload.**

   **Files:** `patches/manifest.json`, `patches/freehand/0.1.5/freehand-subagents.patch`.

   **Action:** Generate a clean diff from the pinned `v0.1.5` checkout. Record exact original and patched checksums in the manifest. Ensure the payload changes only the runtime/session/prompt/CLI files needed for the agreed first-release scope.

   **Validation:** Run `git apply --check` against a fresh checkout of the pinned commit, apply the patch to a second disposable checkout, and verify the resulting diff and checksums match the manifest.

5. **Implement the Ubuntu patcher and safe in-place application.**

   **Files:** `pyproject.toml`, `src/freehand_subagent_patch/__init__.py`, `src/freehand_subagent_patch/__main__.py`, `src/freehand_subagent_patch/cli.py`, `src/freehand_subagent_patch/detect.py`, `src/freehand_subagent_patch/catalog.py`, `src/freehand_subagent_patch/apply.py`, and `tests/`.

   **Action:** Add the console command. Locate the Python environment used by the `freehand` executable, confirm it is the supported uv-tool install, and cross-check package/runtime version `0.1.5`. Fetch only the matching public catalog entry. Validate source checksums, create backups, stage patching, atomically replace files, verify output checksums, roll back on failure, and recognize an already-applied patch. Reject unsupported versions and incompatible local modifications before writes.

   **Validation:** With temporary fake installations and a local HTTP fixture, verify supported/unsupported versions, source mismatch, checksum failure, backup and rollback, repeat application, and status output. Run `python3 -m compileall -q src/freehand_subagent_patch` and `uv run pyflakes src/freehand_subagent_patch`.

6. **Document install and maintenance.**

   **Files:** `README.md`, `ARCHITECTURE.md`, `plan.md`.

   **Action:** Document how to install the patcher with `uv`, run it after each FreeHand update, inspect subagent threads, configure agent Markdown files and concurrency, and restore the backed-up upstream files. State that only Ubuntu / official uv install / FreeHand `0.1.5` is supported initially.

   **Validation:** Check every documented path and command against the implementation and compare README compatibility claims with the manifest.

## Verification commands for implementation

These commands are planned for the implementation phase; they were not run while creating this plan:

```bash
python3 -m compileall -q src/freehand_subagent_patch
uv run pyflakes src/freehand_subagent_patch
uv run pytest -q
```

In a disposable FreeHand `v0.1.5` checkout, run the focused upstream checks for changed runtime and CLI paths:

```bash
uv run pyflakes src/freehand/runtime src/freehand
uv run pytest -q tests/test_runtime.py tests/test_tool_descriptions.py tests/test_interactive.py tests/test_terminal.py
```

Also perform an end-to-end patcher run against a copied uv-tool installation or equivalent fixture. Confirm that an unsupported-version run leaves all target files byte-for-byte unchanged. Do not patch the active FreeHand install during verification.

## Open implementation assumptions

- Agent files use YAML front matter followed by Markdown instructions.
- A project-local agent file overrides a global agent file with the same name.
- The global `subagents` defaults are stored in `~/.freehand/config.json`.
- Backups live below the FreeHand home (respecting `FREEHAND_HOME`) and remain available for explicit restore.
- The exact CLI command for opening a child thread will be `/subagents`; this follows the Codex-style behavior and FreeHand's existing slash-command menu.
