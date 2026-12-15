# Plan 2: Independent TUI Patches and Asynchronous Bash Steering

> **Archived plan:** this records FreeHand patch features that were later removed. The current project supports only the standalone MCP server; use [README](README.md) and [docs/mcp.md](docs/mcp.md) for current setup.

**Status:** Complete; stages 1–6 are complete.
**Target:** Microsoft FreeHand `0.1.5`, pinned upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c`, official Ubuntu `uv tool` installation.

This plan adds async shell steering to the completed baseline documented in [plan.md](plan.md); it does not replace the standalone MCP server or the existing `/subagents` patch.

## Goal

Keep the standalone subagent MCP server and add a second optional FreeHand integration for steering an interactive root agent while an agent-issued Bash command is still running. The existing `/subagents` inspection patch and the new async shell-steering patch must be independently installable and restorable; users may select either or both.

## Acceptance criteria

- The server-only setup and the current `/subagents` patch continue to work without the async shell-steering patch.
- Preserve the existing `patch-tui` behavior for `/subagents`; expose the new patch through its own explicit selection.
- Agent-issued Bash calls remain synchronous unless a user message arrives while that call is running. Then only that call moves to a session-managed background job and the root agent loop resumes with the queued message.
- The Bash tool call that was moved to the background receives a bounded result explaining that the command is still running. If the same model response contains later tool calls, do not start those calls before delivering the queued user message; close the provider tool-call sequence with explicit results for work that was deferred.
- Deliver all user messages to the root session in arrival order. Do not broadcast them to active child sessions; the root agent chooses whether to message a subagent.
- When a background Bash command exits, automatically queue its captured output, exit status, and duration for the next safe model boundary. Do not interrupt a model request or another active tool call to deliver that result.
- Session cancellation or close stops every background Bash process group and its descendants. No detached process remains owned by a closed session.
- A patch can be applied or restored without removing the other patch, regardless of which patch was applied first. Rollback restores the exact state that existed before that individual operation.
- Tests use fake providers and controlled child processes; they make no live model/API calls.
- Continue to reject unsupported FreeHand versions and source drift before writing. Do not patch the active installation during verification.

## Confirmed decisions

- The two patches are independently selectable: subagent TUI inspection and asynchronous shell steering.
- The async behavior is opt-in and applies to an agent-issued Bash command only after a user message arrives during that command. Other Bash calls remain synchronous.
- The active Bash process continues after the agent resumes. Its eventual output is automatically added at a safe boundary, not delivered by a new model-facing polling tool.
- A running model/tool operation is not interrupted to deliver completed background output.
- User messages go to the root session, in order. Subagents receive a message only if the root agent chooses to send one.
- Session cancellation and close terminate background Bash process groups and descendants.
- Support remains pinned to the official FreeHand `0.1.5` Ubuntu `uv tool` installation until another upstream source revision is reviewed.

## Verified source facts

- `Interactive.send()` in FreeHand's `src/freehand/ui.py` already queues text to the active root `Agent` while the agent is busy.
- `Agent.queue_message()` preserves inbox order, and `Agent.run_turn()` drains pending messages before a model request. The wait is delayed because `Agent.tool_bash()` blocks on `Popen.wait()` before returning to `run_turn()`.
- `tool_bash()` starts Bash in a new process group, merges stdout and stderr into a per-turn output file, and records the exit code and duration after the process exits. `Agent.cancel()` currently kills the active group.
- The current patch catalog and `FreeHandPatcher` accept one artifact targeting only `src/freehand/ui.py`, and keep one file backup/state record. Independent patch selection requires per-patch state and safe composition/restore.
- The existing `/subagents` payload is `patches/freehand/0.1.5/freehand-subagents.patch`; its manifest entry is in `patches/manifest.json`.

## Scope and constraints

- The async patch targets the interactive terminal session. Keep web, desktop, ACP, and headless behavior unchanged in this phase.
- Preserve FreeHand's native model tool list as `bash`; do not add `spawn_agent`, `wait_agent`, or shell-job polling tools to provider schemas.
- Keep subagent ownership in the standalone MCP server. The async runtime patch only changes how the root session handles its own in-flight Bash call and inbox.
- The TUI already accepts and queues messages during a turn. Begin by changing the runtime wait/job lifecycle; make additional `ui.py` changes only if integration tests require status or output presentation.
- The patcher must validate exact upstream and patched checksums for every selected artifact. Because independently installed features may share a target file, tests must cover both application orders and restoring one while preserving the other.
- Background Bash can overlap with later agent work in the same workdir. The implementation must preserve process and output ownership; the plan does not introduce workdir-wide file locking.

## Planned files

- `ARCHITECTURE.md` — current architectural decisions, source facts, process ownership, and patch application model.
- `plan2.md` — this implementation plan.
- `src/freehand_subagent_patch/patcher.py` and `src/freehand_subagent_patch/cli.py` — existing patcher and command surface to generalize per feature.
- `patches/manifest.json` — existing catalog to extend with independent patch metadata.
- `patches/freehand/0.1.5/freehand-subagents.patch` — existing subagent UI artifact; preserve it.
- `patches/freehand/0.1.5/freehand-async-shell.patch` — planned new async shell-steering artifact.
- `tests/test_patcher.py` and `tests/test_patch_payload.py` — existing suites to extend for multi-patch selection, composition, checksums, restore, and rollback.
- `tests/test_async_patch_payload.py` — planned new offline scenarios for the async artifact and its declared target paths.
- A clean disposable checkout of FreeHand at the pinned commit — planned workspace for runtime/TUI behavior tests and patch generation; it is not a new tracked directory in this repository.
- In the disposable FreeHand checkout, `tests/test_async_shell_steering.py` — planned upstream regression scenarios; the test file is not included in the installed patch payload.
- `README.md` — update installation, patch selection, status, restore, lifecycle, and scope after implementation.

## Implementation steps

1. **Add failing end-to-end scenarios for inbox steering and background job behavior.**

   **Files:** Planned `tests/test_async_shell_steering.py` in the disposable pinned FreeHand checkout; existing FreeHand tests `tests/test_interactive.py` and `tests/test_terminal.py` for integration coverage.

   **Action:** Use a fake provider and controlled Bash child processes. Verify no incoming message leaves Bash synchronous; a message during Bash moves only that process to the background and reaches the root model before the child exits; multiple messages remain ordered; later tool calls from the same model response do not run ahead of the message; process completion queues output/status/duration until the next safe boundary; delivery does not interrupt an active call; cancellation and close kill the process group and descendants.

   **Validation:** Run the new focused scenarios before changing upstream code and record that each fails for the expected missing behavior. Do not use network-backed model calls.

2. **Implement session-owned background Bash handling in the FreeHand runtime.**

   **Files:** In the disposable pinned checkout, start with `src/freehand/runtime/agent.py`; change `src/freehand/ui.py` only if step 1's integration scenarios prove it necessary. The generated source changes will later be represented by the new patch artifact.

   **Action:** Add the smallest session-owned job tracking needed to detach a running process after an inbox message arrives, resolve its pending Bash tool call, resume the loop with queued user messages in order, and collect output on completion. Queue completion data for the next safe model boundary. Extend cancellation/close cleanup to stop every owned background process group and descendants. Preserve the current synchronous path when no message arrives.

   **Validation:** Rerun step 1 scenarios, then run the focused upstream runtime/interactive tests and `uv tool run --with pyflakes pyflakes` on every changed FreeHand source file. Verify that native provider tool schemas still contain only `bash` and that no user message is lost or duplicated in the transcript.

3. **Generate and validate the versioned async patch payload.**

   **Files:** Planned `patches/freehand/0.1.5/freehand-async-shell.patch`; planned new entry in `patches/manifest.json`.

   **Action:** Generate the payload from a clean checkout at the pinned upstream commit. Record the exact target paths and source/patched SHA256 values. Keep tests out of the installed payload. Review the diff for unrelated changes and confirm it does not modify web, desktop, ACP, or headless paths.

   **Validation:** Run `git apply --check` against a fresh checkout, apply to a second disposable checkout, inspect all changed paths, verify source/patched/payload checksums, and rerun the async shell scenarios against the applied patch.

4. **Generalize the patch catalog and transactional patcher for independent features.**

   **Files:** Existing `src/freehand_subagent_patch/patcher.py`, `src/freehand_subagent_patch/cli.py`, `patches/manifest.json`, `tests/test_patcher.py`, and `tests/test_patch_payload.py`; planned `tests/test_async_patch_payload.py`.

   **Action:** Add per-patch selection, status, backup, restore, checksum validation, and rollback while retaining the existing `patch-tui` behavior. Represent each patch's target path set explicitly. Handle shared target files so patch order does not matter and restoring one feature preserves the other. Reject unknown patch IDs, unsupported versions, mismatched source files, and unexpected paths before writes.

   **Validation:** TDD scenarios cover subagent-only, async-only, both application orders, repeated apply, restoring either patch while the other remains, and failures during multi-file replacement. Assert every target byte-for-byte matches its pre-operation state after a failed apply/restore.

5. **Verify combined runtime, patcher, and lifecycle behavior.**

   **Files:** The planned async patch tests and extended `tests/test_patcher.py` / `tests/test_patch_payload.py`; both versioned patch artifacts and `patches/manifest.json`.

   **Action:** Apply each supported patch combination to clean copies of FreeHand `0.1.5`. Verify the server-only setup is unaffected, both optional patches coexist, the async behavior stays root-session scoped, and process cleanup remains complete across cancellation and session close.

   **Validation:** Run the full repository suite and the focused upstream runtime/TUI suite on clean patched checkouts. Run `python3 -m compileall`, `uv tool run --with pyflakes pyflakes` for the changed package/source files, `git diff --check`, and checksum/path review. Do not modify the active FreeHand installation.

6. **Document patch selection and behavior.**

   **Files:** `README.md`, `ARCHITECTURE.md`, and `plan2.md`.

   **Action:** Document how the two patches can be selected independently or together, the existing `/subagents` view, message-triggered Bash backgrounding, FIFO message delivery, deferred completion output, root-only message routing, shutdown cleanup, the shared-workdir concurrency limitation, and the supported FreeHand version.

   **Validation:** Check documented commands against the final CLI, compatibility claims against the manifest, and target paths against the payloads. Run `git diff --check` and inspect the final documentation diff.

## Verification commands

In this repository:

```bash
PYTHONPATH=src pytest -q
python3 -m compileall -q src/freehand_subagent_patch
uv tool run --with pyflakes pyflakes src/freehand_subagent_patch
git diff --check
```

In the disposable FreeHand `v0.1.5` checkout:

```bash
uv run pytest -q tests/test_async_shell_steering.py tests/test_interactive.py tests/test_terminal.py
uv tool run --with pyflakes pyflakes src/freehand/runtime/agent.py src/freehand/ui.py
git diff --check
```

Also verify the generated artifacts with `git apply --check`, independent SHA256 checks, and patcher tests for each individual and combined patch state. All model calls in tests must use the fake provider.

## Execution log

### Stage 1 — failing end-to-end scenarios

- **Result:** Complete. Added six offline scenarios to the disposable FreeHand checkout at `/tmp/freehand-plan2-step1` (`50ffa8842478ff61982d1b2b543fe8486412566c`); upstream runtime and UI remain unchanged.
- **Coverage:** synchronous Bash without a message; FIFO user messages and deferral of later tool calls; completion output/status/duration at the next safe model boundary; completion while another tool is active; cancellation of a process group and descendants; terminal close cleanup.
- **RED verification:** `uv run pytest -q tests/test_async_shell_steering.py` exited 1 with `5 failed, 1 passed in 16.62s`. The no-message synchronous scenario passed. The five async scenarios timed out waiting for the next model request before Bash exited, confirming the missing steering behavior on the pinned upstream.
- **Other checks:** `uv run pyflakes tests/test_async_shell_steering.py` and `git diff --check` exited 0. The first test run exposed an orphaned test process on timeout; test cleanup was corrected, the RED run was repeated, and no Bash/sleep test processes remained.

### Stage 2 — session-owned background Bash handling

- **Result:** Complete in `/tmp/freehand-plan2-step1`. Updated `src/freehand/runtime/agent.py` and made a minimal `src/freehand/ui.py` change so closing an idle interactive session cancels its detached Bash jobs. `Agent.async_shell_steering` defaults to false and is enabled only by `Interactive`; ordinary Agent, web Controller, headless, and ACP paths retain synchronous behavior. The native provider tool schema remains `['bash']`.
- **Behavior:** A TUI Bash call remains synchronous until an inbox message arrives during that call. The root loop then resumes with FIFO messages, returns a bounded background notice for the Bash call, and returns explicit deferred results for later tool calls. A waiter captures the command result and queues it for the next safe model boundary. Cancellation and idle TUI close stop owned process groups. Synchronous Bash output, including its existing timeout text, remains compatible.
- **TDD RED:** On a clean baseline worktree at the pinned upstream commit, the corrected scenario file exited 1 with `7 failed, 1 passed`; failures exercised missing steering, deferred calls, and background completion metadata. No test fixture errors or Bash/sleep processes remained.
- **GREEN verification:** After the TUI-only opt-in gate, `uv run pytest -q tests/test_async_shell_steering.py tests/test_runtime.py tests/test_interactive.py tests/test_terminal.py tests/test_snapshots.py tests/test_acp.py tests/test_acp_mcp.py` exited 0 with `151 passed, 2 skipped`.
- **Other checks:** `uv tool run --with pyflakes pyflakes src/freehand/runtime/agent.py src/freehand/ui.py tests/test_async_shell_steering.py` and `git diff --check` exited 0. Provider schema inspection returned only `bash`. No live model/API calls or test processes remained.
- **Environment limitation:** `tests/test_web_retry.py` could not run because its six browser fixtures failed setup with `Chrome did not write DevToolsActivePort` for `/snap/bin/chromium`; this browser suite is excluded from the final green command.

### Stage 3 — versioned async patch payload

- **Result:** Complete. Added `patches/freehand/0.1.5/freehand-async-shell.patch`, `patches.async-shell-steering` metadata in the `0.1.5` manifest entry, and `tests/test_async_patch_payload.py`. Existing `/subagents` manifest fields remain intact.
- **TDD RED/GREEN:** Before the manifest entry, `PYTHONPATH=src pytest -q tests/test_async_patch_payload.py` exited 1 with 2 failures for the missing patch ID. Afterward the same command exited 0 with 2 passed.
- **Clean application:** On `/tmp/freehand-plan2-patchcheck` at the pinned upstream commit, `git apply --check` exited 0; applying the artifact changed only `src/freehand/runtime/agent.py` and `src/freehand/ui.py`. The async shell scenarios on the applied artifact exited 0 with 10 passed.
- **Checksums:** Payload `d2842d953d5799011f2ce65f1f89164f68e0de1bdfda0ba17037eb2f30ec23f9`. Source SHA256 (`agent.py`, `ui.py`): `0b518e3ca16cd681bd0204f107400dcc62686e461b53aef1703b69719939abba`, `dbfcd154f081042235c7082825f1cc152f25c08b5f16acfd2ac8a6cff25539e7`. Patched SHA256 (`agent.py`, `ui.py`): `5b2ed4bed98e80e1d1cfebafe786ed9cf6326810c3019a6a185370cb47f12995`, `99422da2c974ff00ad6ca3af6bbd81c2b326f8359f553d7e8ed3fef63620a324`.
- **Other checks:** `uv tool run --with pyflakes pyflakes tests/test_async_patch_payload.py` and `git diff --check` exited 0. No active FreeHand installation was modified.

### Stage 4 — independent patch selection and transactional patcher

- **Result:** Complete. Manifest schema 2 now stores both `subagents` and `async-shell-steering` as independent patch entries. The patcher supports multi-target validation/composition, per-feature status/apply/restore, legacy schema 1 state migration, and multi-file transactional rollback. The CLI adds `patch`, `restore`, and `status [PATCH_ID]`; `patch-tui` and `restore-tui` remain compatible aliases for `subagents`.
- **TDD RED:** Before implementation, `PYTHONPATH=src pytest -q tests/test_patcher.py` exited 1 with expected failures for missing multi-patch API/CLI behavior (9 failures, then 10 after adding CLI coverage).
- **GREEN verification:** `PYTHONPATH=src pytest -q tests/test_patcher.py tests/test_patch_payload.py tests/test_async_patch_payload.py` exited 0 with 25 passed.
- **Composition and rollback:** Tests cover each patch alone, both apply orders, repeated apply, restoring either patch while the other remains, legacy state migration, unknown IDs, drift, unexpected paths, and byte-for-byte target rollback after a simulated replacement failure. A real-payload localhost check on pinned upstream sources also passed in both API orders, restored each feature independently, and returned all targets byte-for-byte to upstream.
- **Other checks:** `uv tool run --with pyflakes pyflakes src/freehand_subagent_patch/patcher.py src/freehand_subagent_patch/cli.py tests/test_patcher.py tests/test_patch_payload.py tests/test_async_patch_payload.py`, `python3 -m compileall -q src/freehand_subagent_patch`, and `git diff --check` all exited 0.

### Stage 5 — combined runtime, patcher, and lifecycle verification

- **Repository suite:** `PYTHONPATH=src pytest -q` exited 0 with 51 passed. `python3 -m compileall -q src/freehand_subagent_patch`, `uv tool run --with pyflakes pyflakes src/freehand_subagent_patch`, and `git diff --check` exited 0.
- **Clean patched copies:** The real patcher/local HTTP catalog verified `subagents-only`, `async-shell-only`, and combined application in both requested orders. Restoring one feature preserved the other; final restoration returned all targets byte-for-byte to pinned upstream. Both combined orders produced identical targets: `ui.py` SHA256 `c907afc820a64b2050c4764b942b7fdc56aeb4b3697e162520a9c16e66eaa72e`, `agent.py` SHA256 `5b2ed4bed98e80e1d1cfebafe786ed9cf6326810c3019a6a185370cb47f12995`. Standalone payload hashes and exact target paths match the manifest.
- **Focused upstream suites:** Async-only: 100 passed, 1 skipped. Subagents-only: 89 passed, 1 skipped, 1 deselected. Combined in both orders: 99 passed, 1 skipped, 1 deselected. The deselected `test_every_command_is_in_a_help_group_and_in_the_usage_document` passes on clean upstream but fails with the existing `/subagents` UI patch because that patch adds the command to `COMMAND_GROUPS` without adding it to upstream `docs/usage.md`.
- **Process/API review:** After verification, no test Bash, `sleep`, ACP, or pytest processes remained. Providers were fake; the active FreeHand installation was not changed.
- **Environment limitation:** Chromium-dependent `tests/test_web_retry.py` fixtures cannot initialize `/snap/bin/chromium` because it does not write `DevToolsActivePort`; this browser setup is unavailable in the environment.

### Stage 6 — patch documentation

- **Result:** Complete. Updated `README.md` and `ARCHITECTURE.md` to document independent `subagents` and `async-shell-steering` selection, applying both together, `patch`/`restore`/`status [PATCH_ID]`, and the `patch-tui`/`restore-tui` aliases. The docs describe interactive-TUI-only, message-triggered Bash backgrounding; FIFO root inbox delivery; deferred tool-call results; completion output, exit status, and duration at a safe boundary; no child-session broadcast; cancellation/close cleanup; and shared-workdir concurrency limits.
- **Compatibility review:** The docs pin Ubuntu, the official FreeHand `uv tool` installation, version `0.1.5`, and upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c`. Manifest schema 2 and payload paths match the documentation: `subagents` targets `src/freehand/ui.py`; `async-shell-steering` targets `src/freehand/runtime/agent.py` and `src/freehand/ui.py`. CLI examples, aliases, manifest checksums, and artifact target headers were checked by `PYTHONPATH=src python3 /tmp/plan2-doc-verify.py` (exit 0; `CLI examples, aliases, support claims, manifest, payload checksums, and target paths match.`).
- **Diff review:** Reviewed the final README and architecture changes. `git diff --check` exited 0.
- **Retained stage 5 caveats:** The existing `/subagents` patch still triggers the documented upstream help/usage test mismatch (`test_every_command_is_in_a_help_group_and_in_the_usage_document`); Chromium-dependent `tests/test_web_retry.py` setup still fails because `/snap/bin/chromium` does not write `DevToolsActivePort`. Both limitations remain recorded above; no active FreeHand installation was changed.
