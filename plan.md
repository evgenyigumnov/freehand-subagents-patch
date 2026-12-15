# Plan: FreeHand Subagent Patcher

> **Архивный план:** описывает прежнюю реализацию с TUI/async-shell патчами для FreeHand. Эти патчи и patcher удалены; текущий проект поддерживает только standalone MCP-сервер. Для актуальных инструкций используйте [README](README.md) и [MCP guide](docs/mcp.md).

**Статус:** все шесть шагов были завершены для прежней версии проекта; описанная здесь patch-функциональность больше не поддерживается.
**Target:** Microsoft FreeHand `0.1.5`, official `install.sh` / `uv tool` installation on Ubuntu.
**Patch catalog:** `https://github.com/evgenyigumnov/freehand-subagents-patch`.

## Goal

Build two separate components in this repository:

1. A standalone subagent MCP server, installed as its own command and registered with FreeHand using `freehand mcp add`. FreeHand's MCP client keeps the stdio server in the background. The server owns child processes and stops all subagents when it exits or restarts.
2. An optional small versioned FreeHand patch limited to the terminal TUI. It adds `/subagents` so a person can inspect server-managed child sessions in a read-only activity view while keeping the root orchestrator active. The MCP server works without this patch. When selected, the patch does not change FreeHand's agent loop, runtime, tool schemas, session lifecycle, web, desktop, ACP, or headless behavior.

Server plus MCP registration is a complete supported setup. The TUI patch is a separate optional convenience for people who want to inspect subagents from the interactive terminal UI; it is not required for orchestration or MCP use.

The MCP server is the only model-facing interface for collaboration. FreeHand's existing `freehand mcp tools` / `freehand mcp call` route is used from Bash; no direct native subagent tools are added to the Agent loop.

## Acceptance criteria

- The patcher runs on Ubuntu against FreeHand installed by the official script, which installs FreeHand through `uv tool`.
- The patcher cross-checks the installed package and runtime versions before writing. Only FreeHand `0.1.5` is accepted initially.
- Installing and registering the MCP server requires no changes to the FreeHand installation.
- TUI patching is optional and is applied only through an explicit `patch-tui` command.
- The exact version's patch is fetched from this project's public GitHub repository. A missing catalog entry or checksum mismatch fails before application.
- The FreeHand patch changes only the TUI source file needed for `/subagents` inspection. It does not patch `runtime/agent.py`, `session.py`, `prompt.md`, or other agent-loop/runtime code.
- MCP clients can call `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, and `list_agents` through the separate local server registered with `freehand mcp add`.
- The MCP server manages its own child FreeHand processes and persists the tree/status needed by the TUI. A normal server shutdown or restart terminates all child process groups and records their stopped status.
- Each child has a separate FreeHand session and transcript. It receives the task and shared project instructions by default. If full context is requested, the server copies the selected parent FreeHand session context; it cannot inspect unrelated MCP host conversation history.
- Children use the parent session's resolved model and reasoning effort unless spawn or agent-file settings override them. Agent-file values win over conflicting spawn values.
- The parent's workdir is the default. A spawn may set a different absolute path.
- Maximum depth defaults to `1`; tree-wide concurrency defaults to `3`. Agent Markdown files and spawn settings may raise the effective limit as specified below.
- Agent files load from `~/.freehand/agents/*.md` and project `.freehand/agents/*.md`; a project file wins for a duplicate name.
- `freehand mcp add subagents --persistent --env FREEHAND_SESSION='${FREEHAND_SESSION}' -- freehand-subagents-mcp` registers a background server scoped to the current FreeHand session. TUI inspection uses that same MCP server and session.
- `/subagents` lists active and completed child sessions. A selected child is read-only: there is no message input or cancel action, Escape returns to the orchestrator without stopping the child, and `/resume` hides child sessions from its picker.
- User instructions go to the root orchestrator. Follow-ups and child cancellation go through the orchestrator's existing MCP operations.

## Confirmed architecture decisions

- The MCP server is a separate process and remains independent of FreeHand's Agent loop. Restarting or stopping the server stops all child agents it owns.
- The installed FreeHand patch is TUI-only. The expected patch payload is a diff to `src/freehand/ui.py` only.
- The TUI patch is optional; the MCP server remains fully usable when it is not applied.
- Install the patcher and MCP-server commands from this repository's package, then register the server with FreeHand's existing `mcp add --persistent` support.
- The server is scoped by `FREEHAND_SESSION`; the variable is passed in the MCP server config so FreeHand starts a separate persistent server for each root session.
- MCP schemas and returned summaries still consume some caller context. The main context saving comes from separate child sessions and sending only task/project instructions by default.
- Server lifecycle is owned by the MCP process. On normal shutdown, idle shutdown, or restart, terminate child process groups and mark the stored records as stopped. Recovery after an uncatchable process kill is not guaranteed.
- Keep the initial patch compatible with FreeHand `0.1.5` only. Users rerun the patcher after upgrading FreeHand; the payload remains limited to the UI integration.

## Source facts

The design targets upstream commit [`50ffa8842478ff61982d1b2b543fe8486412566c`](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c), tagged `v0.1.5`.

- FreeHand's `src/freehand/mcp.py` supports stdio MCP servers and a `persistent` mode. Its persistent daemon is started on demand by `freehand mcp tools/call` and exits after an idle timeout. A server should stop owned children when its stdio closes.
- `freehand mcp add NAME -- COMMAND ...` stores the server command in FreeHand settings; `--persistent` opts into the background daemon. `${VAR}` values in the MCP environment are expanded from the calling process.
- FreeHand's Bash subprocess inherits `FREEHAND_SESSION`, so a configured server can be scoped to the active terminal session.
- FreeHand sessions already store independent `session.json`, `config.json`, transcript, state, and lock files under the FreeHand home.
- `src/freehand/ui.py` owns the interactive terminal command menu and session switching. The TUI can use FreeHand's existing MCP client to query the registered server and watch a returned child journal without replacing the active root session.
- The Agent loop currently advertises and dispatches only `bash`. This patch must leave that behavior unchanged.

See [ARCHITECTURE.md](ARCHITECTURE.md) for component boundaries and lifecycle details.

## Superseded implementation work

On 2026-12-13, initial subagent work was implemented and tested inside `/tmp/freehand-subagents-v015`. It changed FreeHand runtime/session files and added direct model-tool wiring. The user then chose a separate MCP server and a TUI-only patch. Those runtime/session changes were superseded and excluded from the final payload; the versioned TUI-only patch was generated from a clean pinned checkout.

The superseded work passed its then-current focused checks. Recorded stage results:

- **Old step 1 (runtime manager):** 9 subagent scenarios passed; focused upstream runtime/terminal suite passed 98 tests with 1 skipped; pyflakes, compileall, diff-check, and CPython 3.9.25 import passed.
- **Old step 2 (session and agent settings):** 11 settings scenarios passed; combined targeted upstream suite passed 244 tests with 1 skipped; pyflakes, compileall, diff-check, and CPython 3.9.25 import passed. A broader run was stopped at 407 passed, 2 Chromium `DevToolsActivePort` failures, and 1 related browser setup error; the initial ACP regression was fixed and its focused check passed.
- **Old step 3 (TUI with runtime manager):** its focused runtime/settings/UI suite passed 255 tests with 1 skipped; pyflakes, compileall, diff-check, and CPython 3.9.25 checks passed. This work was halted when the independent-server/TUI-only architecture was confirmed.

These results do not verify the revised architecture and none of those runtime/session changes belong in the final payload.

## Planned repository files

- `pyproject.toml` — package metadata and console commands for `freehand-subagent-patch` and `freehand-subagents-mcp`.
- `src/freehand_subagent_patch/` — version detection, catalog access, transactional patching, and CLI.
- `src/freehand_subagent_patch/server/` — standalone MCP protocol, process supervisor, session creation, agent-file parsing, and persistent state.
- `patches/manifest.json` and `patches/freehand/0.1.5/freehand-subagents.patch` — the UI-only FreeHand patch and exact source/patched checksums.
- `tests/` — offline tests for server lifecycle/MCP transport and patcher detection, validation, rollback, and idempotency.
- `README.md` — installation, `freehand mcp add`, TUI inspection, configuration, restore, and support matrix.
- `ARCHITECTURE.md` — component boundaries, data flow, and lifecycle.

## Implementation steps

1. **Build the standalone MCP server and process supervisor.**

   **Files:** Server package under `src/freehand_subagent_patch/server/`; console entry point added when packaging in step 5.

   **Action:** Implement stdio MCP initialization, tool discovery/calls, validation, a session-scoped tree, child process launch, result/status collection, messaging, stopping, and shutdown cleanup. Launch children using the installed FreeHand CLI/runtime without changing FreeHand source. The server owns every child process group and stops them when the MCP stdio connection closes. Keep server state under `FREEHAND_HOME` and isolate trees by `FREEHAND_SESSION`.

   **Validation:** TDD tests with a fake FreeHand executable and local MCP client cover initialize/list/call, malformed requests, spawn/wait/result, follow-up, stop, process groups, persisted status, and shutdown/restart cleanup. Run Python 3.9 compatibility checks for the server.

2. **Add session configuration and agent-file support to the server.**

   **Files:** Server settings/session helpers under `src/freehand_subagent_patch/server/`.

   **Action:** Read the selected FreeHand session's resolved configuration and workdir. Load global `~/.freehand/agents/<name>.md` and project `.freehand/agents/<name>.md`, with project-over-global resolution. Parse front matter fields `name`, `description`, `model`, `reasoning_effort`, and `max_concurrent`, plus Markdown instructions. A set file field wins over spawn; unset model/effort fall back to the selected parent session. Global defaults live in `~/.freehand/config.json` under `subagents`, defaulting to `max_depth: 1` and `max_concurrent: 3`.

   **Validation:** TDD tests use temporary homes/projects to check resolution, scalar/block front matter, locked fields, inherited model/effort, workdir validation, concurrency/depth limits, and state across server restarts.

3. **Implement the optional TUI-only inspection patch.**

   **Files:** In a clean temporary checkout of FreeHand `v0.1.5`, update `src/freehand/ui.py` only. Keep UI tests outside the installed patch payload.

   **Action:** Add `/subagents` to the command menu. Use the existing FreeHand MCP client and configured server to list active/completed children for the current `FREEHAND_SESSION`, then show a selected child's journal in a read-only activity view. Keep the root session active, provide no child message input or cancel action, and make Escape return to the orchestrator while leaving the child running. If the server is absent or unavailable, show a clear message without changing Agent tools or runtime behavior. This patch is a separate opt-in and is never required for MCP operation.

   **Validation:** TDD pseudo-terminal tests cover empty/list/open/error cases and confirm the model's tool list remains `bash` only. Verify the generated diff changes only `src/freehand/ui.py`; leave web, desktop, ACP, and headless behavior untouched.

4. **Create and verify the optional UI-only versioned patch payload.**

   **Files:** `patches/manifest.json`, `patches/freehand/0.1.5/freehand-subagents.patch`.

   **Action:** Generate a clean diff from the pinned `v0.1.5` checkout. Record exact original and patched checksums for `src/freehand/ui.py`. Reject any payload that touches non-TUI source files.

   **Validation:** Run `git apply --check` against a fresh checkout, apply to a second disposable checkout, inspect the diff paths, and verify both checksums.

5. **Implement the optional TUI patcher command and package both commands.**

   **Files:** `pyproject.toml`, `src/freehand_subagent_patch/cli.py`, `detect.py`, `patcher.py`, the server entry point, and tests.

   **Action:** Add Ubuntu/official uv-tool detection and exact FreeHand version cross-checks for the explicit `patch-tui` command. Fetch only the matching patch over HTTPS, validate original checksums, make recoverable backups, stage and atomically replace the UI file, verify patched checksums, roll back on failure, and recognize an already-applied patch. Installing the package exposes `freehand-subagents-mcp` without modifying FreeHand; expose `freehand-subagent-patch patch-tui` as the opt-in UI patch command.

   **Validation:** With fake installations and a local HTTP fixture, verify supported/unsupported versions, catalog absence, checksum failure, backup/rollback, repeat application, and status output. Run compileall, pyflakes, and the full patcher/server tests.

6. **Document install and maintenance.**

   **Files:** `README.md`, `ARCHITECTURE.md`, and `plan.md`.

   **Action:** Document package installation, server-only setup with `freehand mcp add subagents --persistent`, current-session scoping, server shutdown behavior, agent Markdown/default settings, optional `patch-tui` use and `/subagents`, restore, and the supported matrix. State clearly that MCP works without modifying FreeHand and the optional patch changes only the TUI.

   **Validation:** Check each documented command and path against the implementation and compare compatibility claims with the manifest.

## Stage results

- **Step 1 — standalone MCP server and process supervisor (complete, 2026-12-13):** Added a stdlib JSON-lines MCP server with `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, and `list_agents`. It scopes persisted state by `FREEHAND_SESSION`, launches children through the installed FreeHand CLI, reads the child session ID/path from the CLI's JSON session event, queues follow-ups with `--resume`, and terminates owned process groups on stop, EOF, or termination signals. The server returns bounded summaries and does not expose transcripts. Tests cover MCP discovery/calls, invalid arguments and malformed JSON, spawn/wait/follow-up, result bounds, stop/shutdown cleanup, restart state, and session isolation.
  - **Verification:** `PYTHONPATH=src pytest -q tests/test_server_protocol.py` — 11 passed on CPython 3.14.4; CPython 3.9.25 — 11 passed. `compileall`, `pyflakes`, and `git diff --check` passed.
  - **Deferred to step 5:** the `freehand-subagents-mcp` console entry point and package metadata. The server currently runs as `python -m freehand_subagent_patch.server`.
- **Step 2 — session settings and agent files (complete, 2026-12-13):** Added global/project agent Markdown lookup with project precedence, scalar and block front matter parsing, role instructions, and file-locked model/effort/concurrency fields. Children inherit provider/model/effort and the parent workdir by default, accept allowed spawn overrides, and use FreeHand's native `session.fork()` for an optional full-context copy of the selected FreeHand session. Depth and concurrency are enforced against a root-shared file-locked ledger across nested MCP instances; stopping an agent cascades to its descendants, and root shutdown terminates all recorded process groups.
  - **TDD:** Initial settings scenarios — 6 failed for missing behavior; a nested-stop scenario also failed while leaving its descendant running. Both failures were resolved in the implementation.
  - **Verification:** Combined server suite — 19 passed on CPython 3.14.4 and 19 passed on CPython 3.9.25. Pyflakes, compileall, Python 3.9 import/grammar checks, and `git diff --check` passed. Tests use a fake FreeHand CLI and fake `session.fork`; no provider/API calls were made.
  - **Follow-up:** Final combined verification exposed a race where a nested worker could overwrite a newer root shutdown status while saving its own process fields. Field-level, baseline-aware merges now preserve newer disk values; late workers also retain terminal `stopping`/`stopped` states. TDD regressions reproduced the error before the fix. Root/nested shutdown stress passed 30/30 runs.
- **Step 3 — optional TUI-only inspection (complete, 2026-12-13):** In a clean FreeHand `v0.1.5` worktree, added `/subagents` to the command menu and dispatch. It calls `list_agents` through FreeHand's MCP client, displays child task/status rows, opens a validated child session, and reports missing, unavailable, or failing servers. For persistent MCP, the UI temporarily supplies the active `FREEHAND_SESSION` while the proxy starts/calls, then restores the previous environment. Upstream changes are limited to `src/freehand/ui.py`; no Agent/native tools or runtime code changed.
  - **TDD:** Four initial terminal scenarios failed because `/subagents` was unknown. A persistent-proxy regression then failed with `the persistent server did not start in time` when `FREEHAND_SESSION` was absent; the scoped environment fix resolved it.
  - **Verification:** `tests/test_subagents_ui.py` plus `tests/test_terminal.py` — 33 passed, 1 deselected. The deselected upstream test requires changing `docs/usage.md`, which is outside the UI-only patch payload. Pyflakes, compileall, and `git diff --check` passed; the persistent daemon was stopped in test teardown.
  - **Worktree:** `/tmp/freehand-subagents-stage3-v015`, pinned to `50ffa8842478ff61982d1b2b543fe8486412566c`; retained as the source for the verified payload.
- **Step 4 — versioned UI-only patch payload (complete, 2026-12-13):** Added `patches/freehand/0.1.5/freehand-subagents.patch` and a schema-versioned `patches/manifest.json`. The manifest pins upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c`, the relative payload path and SHA256, and source/patched SHA256 values for only `src/freehand/ui.py`.
  - **TDD:** Two payload validation tests initially failed because the manifest/artifact were missing; they pass with the catalog entry.
  - **Verification:** `tests/test_patch_payload.py` — 2 passed. Independent SHA256 checks matched source, patched source, and payload. `git apply --check` and apply succeeded in a fresh pinned worktree; the result changed exactly `src/freehand/ui.py` and matched its patched checksum. `git diff --check` passed.
- **Step 5 — package, patcher, and entry points (complete, 2026-12-13):** Added a dependency-free Python package with `freehand-subagents-mcp` and `freehand-subagent-patch` commands. The explicit `patch-tui`, `status`, and `restore-tui` actions detect the official Ubuntu `uv tool` installation, cross-check CLI/package/runtime versions, fetch only the pinned HTTPS catalog artifact, and enforce the single-file TUI path and source/patched/payload checksums. Patching uses a protected backup, staging, atomic replacement, rollback, and idempotency checks. Status and restore reject an unsupported upgraded FreeHand version before accessing patch state or changing files.

  - **TDD:** Initial patcher/detector tests failed because their modules were missing. Two upgrade-safety scenarios then failed because `status` and `restore-tui` accepted 0.1.5 state for a 0.1.6 installation; the shared version guard resolved both.
  - **Verification:** Full suite — 37 passed on CPython 3.14.4 and 37 passed on CPython 3.9.25. Patcher/detection/payload subset — 16 passed. Pyflakes, compileall on both Python versions, wheel build, CLI help/status, and `git diff --check` passed. The installed official FreeHand detector identified version 0.1.5; `status` reported `not patched`, and its UI file was not modified.
- **Step 6 — documentation (complete, 2026-12-13):** Added `README.md` for package installation, server-only MCP registration/use, lifecycle and idle timeout, agent definitions/defaults, optional TUI inspection, status, and restore. Both this plan and `ARCHITECTURE.md` state that MCP plus the server is a complete supported setup; the optional patch only adds TUI inspection and never changes FreeHand's agent loop or native tools.
  - **Verification:** Checked `freehand mcp add`, `tools`, `call`, and `remove` examples against the installed FreeHand CLI help; checked package entry points and supported version against `pyproject.toml` and the manifest; verified Markdown code fences and whitespace. No FreeHand registration or TUI installation was performed.

- **Follow-up — read-only child inspection (2026-12-14):** Changed the selected `/subagents` view so it watches the child's journal without replacing the root `Agent` or showing a message composer. Escape returns to the orchestrator and only closes the viewer. Removed `/resume` from FreeHand's busy-command allowlist so the native behavior puts it back in the input until the active turn ends. The `/resume` picker also hides MCP-managed child sessions.
  - **TDD RED:** Payload scenarios failed for `/resume` being allowed mid-turn, the child view replacing the root session, and `/resume` listing a child. FreeHand terminal scenarios in `tmux` failed because `app.dir` changed to the child session and because the resume picker included a child.
  - **GREEN:** The pinned FreeHand `/subagents` and terminal suite ran in `tmux`: 36 passed, 1 deselected. The full repository suite also ran in `tmux`: 62 passed. Focused payload tests passed (5 passed).
  - **Artifact verification:** `git apply --check` and application succeeded in a clean worktree at the pinned upstream commit. It changed only `src/freehand/ui.py`; the resulting SHA256 matched the manifest (`bf4930c8327b2a0661692d3dc4c7c5dd8f01bc3f38fcfbbcd8b7795d0e578e60`).
  - **Other checks:** `compileall`, targeted pyflakes on changed Python files, and `git diff --check` passed. A broader pyflakes sweep reported two existing unused imports in `tests/test_detection.py`; that file was unchanged. No FreeHand process remained after the E2E runs.

## Verification commands

```bash
python3 -m compileall -q src/freehand_subagent_patch
uv run pyflakes src/freehand_subagent_patch
uv run pytest -q
```

In the disposable FreeHand `v0.1.5` checkout:

```bash
uv run pyflakes src/freehand/ui.py
uv run pytest -q tests/test_subagents_ui.py tests/test_interactive.py tests/test_terminal.py
```

Also run an end-to-end patcher check against a copied installation. Confirm unsupported-version and source-mismatch runs leave all target files byte-for-byte unchanged. Never patch the active FreeHand install during verification.
