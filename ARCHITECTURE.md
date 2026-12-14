# Architecture

## Purpose

`freehand-subagent-patch` contains two independent components:

- A standalone MCP server that supervises child FreeHand processes. It is registered with FreeHand through the existing `freehand mcp add` command and runs as a background stdio server.
- A version-specific patcher for optional FreeHand integrations. It offers two independently installable patches: `/subagents` inspection and asynchronous steering of a running Bash tool call.

The MCP server does not modify FreeHand. The `/subagents` inspection patch changes only `src/freehand/ui.py`. The async shell-steering patch changes `src/freehand/runtime/agent.py` and `src/freehand/ui.py`. Neither patch adds native model tools. The MCP server remains reachable through FreeHand's existing MCP client commands from Bash.

The server-only setup is complete on its own. Each patch can be applied without the other, or both can be applied together. The subagent patch is for inspecting child sessions; the async shell-steering patch is for changing the active task while an agent-issued Bash command is still running.

The patcher currently supports only Ubuntu with the official FreeHand `uv tool` installation of version `0.1.5`, pinned to upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c`.

## Confirmed decisions

- The subagent orchestration and lifecycle live entirely in a separate MCP server process.
- The user sends instructions only to the root orchestrator. A selected child opens in a read-only activity view with no message input or cancellation action; Escape returns to the orchestrator and leaves the child running.
- The `/subagents` inspection patch and the async shell-steering patch are independently installable and restorable.
- Register the server with FreeHand using:

  ```bash
  freehand mcp add subagents --persistent \
    --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
    -- freehand-subagents-mcp
  ```

  FreeHand expands `FREEHAND_SESSION` from the process that makes each MCP request. Its persistent MCP proxy therefore scopes the server instance to the active root session.
- The server owns every child process group it starts. While any child is active, it sends a lightweight keepalive through the configured persistent MCP proxy every 60 seconds so the proxy's five-minute idle timeout does not stop the work. Explicit shutdown or termination still leads to child cleanup and recorded statuses. If keepalives fail long enough for the proxy to shut down, the normal cleanup applies. Cleanup after an uncatchable process kill is not guaranteed.
- The `/subagents` inspection patch changes only `src/freehand/ui.py`. The separate async shell-steering patch changes the agent runtime and TUI; it does not add native model tools or change the MCP server's ownership of subagents.
- Patching remains opt-in. The existing `patch-tui` operation continues to mean `/subagents` inspection; the async shell-steering patch has its own selection and state.
- Agent-issued Bash calls remain synchronous unless a user message arrives while one is running. Then that call continues in the background, the root agent receives the message, and subsequent Bash calls are synchronous unless they are steered the same way.
- All user messages are delivered to the root session in arrival order. They are not broadcast to child sessions; the root agent decides whether to use `send_message` or another subagent operation.
- A background Bash completion is added to the root agent's context automatically at the next safe boundary. It does not interrupt an active model or tool operation.
- Closing or cancelling the FreeHand session stops background Bash process groups and their descendants.
- Subagent operations are exposed only as MCP tools. FreeHand's native `Agent.tools` continues to advertise only `bash`.
- A child gets its task and shared project instructions by default, in its own FreeHand session/transcript. If full context is requested, it can copy the selected root FreeHand session transcript; the server cannot inspect a separate MCP host's conversation history.
- MCP schemas and returned summaries still consume caller context. Separate child sessions and task-only context are the main context-saving mechanism.

## Source facts from FreeHand `v0.1.5`

The target source is pinned to upstream commit [`50ffa8842478ff61982d1b2b543fe8486412566c`](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c), tagged `v0.1.5`.

| Existing source | Verified behavior | Architectural consequence |
| --- | --- | --- |
| `src/freehand/mcp.py`, `PersistentClient`, `serve_daemon` | FreeHand can launch an stdio MCP server on demand and proxy calls through a background daemon. The persistent proxy serializes requests, its client timeout defaults to 120 seconds, and it shuts down after five minutes without a request. | Register with `--persistent`; keep blocking tool calls bounded, send periodic keepalive requests while children run, and treat stdio closure as server shutdown. |
| `src/freehand/cli.py`, `cmd_mcp` | `freehand mcp add NAME -- COMMAND ...` stores a server command; `--persistent` enables the background proxy; `--env NAME=VALUE` accepts `${VAR}` substitutions. `freehand mcp tools` and `freehand mcp call` reach tools from Bash. | The model uses MCP through the existing Bash path. No FreeHand model-tool registration is needed. |
| `src/freehand/runtime/shellenv.py` and `runtime/agent.py`, `tool_bash` | Bash subprocesses receive `FREEHAND_SESSION` and `FREEHAND_HOME`. | The MCP server command can select and isolate the current FreeHand root session. |
| `src/freehand/session.py`, `sessions_dir`, `create` | Sessions and transcripts are stored separately under the FreeHand home. A session config contains its workdir and resolved provider/model settings. | The external server can launch independent sessions and default their workdir/model from the selected root session. |
| `src/freehand/ui.py`, `run_headless`; `src/freehand/runtime/agent.py`, `Agent.run`; `src/freehand/cli.py`, `main`; `src/freehand/session.py`, `model_efforts` | In `freehand -p --json`, the `session` event is emitted immediately before `Agent.run()` loads the session config, task, and transcript. The CLI accepts model/provider/effort overrides before creating the session, and `session.model_efforts()` reports known service capabilities offline. | Pass inherited and agent-selected model settings as CLI arguments before launch; include agent instructions in the task text. Fit a requested effort to the nearest level when FreeHand reports a non-empty list. If its service metadata lists no levels, omit the `--effort` CLI override and return a warning; the child uses its FreeHand session configuration. Use the event to capture the exact child session ID/path, not as a synchronization barrier for changing files. Follow-ups resume that same session through `freehand -p --resume`; the server does not edit provider transcripts directly. |
| `src/freehand/ui.py`, `Interactive`, `COMMAND_GROUPS` | The terminal command menu and session switching are implemented in `ui.py`; `export.timeline()` reads a session journal. | Keep the `/subagents` patch confined to this TUI file. It calls the configured MCP server for metadata, then watches a child journal read-only without replacing the root `Agent`. |
| `src/freehand/ui.py`, `Interactive.send`; `src/freehand/runtime/agent.py`, `Agent.queue_message`, `take_pending` | While the interactive agent is busy, the TUI already queues text in the root agent's inbox. `run_turn` drains that inbox before a model request. | The observed delay is inside a running tool call; preserve the existing input path and connect the inbox to the Bash lifecycle. |
| `src/freehand/runtime/agent.py`, `Agent.tool_bash`, `run_turn`, `cancel` | `tool_bash` starts Bash in a new process group, writes merged output to a session output file, and waits synchronously for exit. `run_turn` dispatches tool calls in order; `cancel` kills the active process group. | The async patch adds session-owned background tracking after `tool_bash` returns control, queues completion data for a safe boundary, and stops its process groups on session shutdown. |
| `src/freehand_subagent_patch/patcher.py`, `apply_patches`, `restore_patches`, `status` | Manifest schema 2 maps independent patch IDs to versioned artifacts, complete target paths, and source/patched SHA256 values. State schema 2 records active patch IDs and original backups for each target; schema 1 state is migrated as `subagents`. | Validate and compose selected artifacts in a stable order. Applying or restoring one feature preserves the other, including when both artifacts update `src/freehand/ui.py`; source drift is rejected before writes. |

## Components and ownership

### Patcher command

`freehand-subagent-patch` owns:

1. Ubuntu and official `uv tool` installation detection.
2. Package/runtime version cross-checks.
3. HTTPS manifest and patch retrieval for each selected feature and exact FreeHand version.
4. Per-feature source checksums, backup, staging, replacement, post-patch validation, rollback, status, restore, and idempotency.

Each patch is selected explicitly. The `patch` and `restore` commands accept one or both IDs, and `status` accepts an optional ID (default: `subagents`). `patch-tui` and `restore-tui` remain aliases for applying and restoring `subagents`. For example:

```bash
freehand-subagent-patch patch subagents
freehand-subagent-patch patch async-shell-steering
freehand-subagent-patch patch subagents async-shell-steering
freehand-subagent-patch status async-shell-steering
freehand-subagent-patch restore async-shell-steering
```

The catalog is manifest schema 2, with each patch declaring its complete target-path set and source/patched checksums. The patcher rejects unexpected paths and source drift, validates the composed state, and preserves the other active feature when applying or restoring a patch that shares a file.

For the supported FreeHand `0.1.5` release, the catalog pins upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c` and declares these artifacts:

| Patch ID | Artifact | FreeHand source paths |
| --- | --- | --- |
| `subagents` | `patches/freehand/0.1.5/freehand-subagents.patch` | `src/freehand/ui.py` |
| `async-shell-steering` | `patches/freehand/0.1.5/freehand-async-shell.patch` | `src/freehand/runtime/agent.py`, `src/freehand/ui.py` |

### MCP server command

`freehand-subagents-mcp` is a separate stdlib-only process. It owns:

- MCP initialize, tool discovery, and tool calls for `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, and `list_agents`.
- A session-scoped tree and status store below `FREEHAND_HOME`.
- Child FreeHand process groups, session directories, logs, results, and shutdown cleanup.
- Agent Markdown lookup and global depth/concurrency defaults.

The server receives the current FreeHand session through `FREEHAND_SESSION`. It reads that session's config and workdir. Child sessions keep separate transcripts; inherited provider/model settings are passed to the FreeHand CLI before it creates the child. Agent-role instructions are added to the assigned task. Requested reasoning effort is fitted to the nearest level FreeHand reports for the model. If the service metadata lists no levels, the server omits the `--effort` CLI override and returns a warning with the child status; the child uses its FreeHand session configuration. A requested full-context fork uses FreeHand's existing `session.fork()` to copy only the selected FreeHand session transcript; the server cannot access a separate MCP host conversation.

The parent workdir is the default for a child. An explicit absolute `workdir` is created, including missing parent directories, before the child starts.

`wait_agent` uses a 10-second default wait and caps each request at 30 seconds. When the child is still active, the response carries its current status and `wait_timed_out: true`. The caller should return that status to the orchestrator instead of keeping a Bash tool call alive in a polling loop; a later MCP request can check again. This bound leaves the FreeHand persistent MCP proxy free to handle a later status or follow-up request instead of timing out behind an unbounded wait.

Each child session records its parent, tree root, depth, and concurrency budget. Nested MCP server instances resolve that lineage and share a file-locked ledger keyed by the tree root. This lets depth and concurrency limits apply across the tree and lets stopping an agent or shutting down the root server terminate its descendants' process groups.

Follow-up messages are queued by the server and delivered by launching `freehand -p --resume <child-session-id>` after the active child turn finishes. FreeHand serializes the follow-up in its normal provider/session format. The server does not directly edit transcripts.

The FreeHand MCP proxy starts the stdio process on demand and may stop it after five minutes without a request. While this supervisor owns active work, a keepalive thread sends `freehand mcp call <server-name> list_agents` every 60 seconds through the same persistent proxy. It stops sending keepalives after the owned work completes. EOF and termination signals still mean server shutdown: stop all child process groups, update persisted statuses, and exit. A failed keepalive is reported to stderr; if the proxy later shuts down, normal child cleanup applies.

### Subagent TUI inspection patch

`/subagents` is a human inspection feature, not an orchestration implementation. It:

1. Resolves the configured MCP server from FreeHand settings.
2. Calls the server's `list_agents` for the current root session.
3. Shows active and completed child IDs, statuses, and task summaries.
4. Shows a selected child's task and journal activity in a read-only view. The TUI keeps the root session active and does not provide a child message box or stop action.
5. Shows a clear message if the server is absent or unavailable.

Escape closes the activity view and returns to the orchestrator. It stops waiting for the view only; the child continues running. The orchestrator can send follow-ups or stop a child through the existing MCP operations.

When it calls FreeHand's persistent MCP client, the UI temporarily supplies the current session in `FREEHAND_SESSION` so the background proxy expands the saved `${FREEHAND_SESSION}` value correctly. It restores the prior environment afterward and does not change saved MCP settings.

The TUI does not spawn, stop, or message children directly. The user sends messages to the root orchestrator, and the orchestrator chooses whether to use MCP operations. The MCP server owns child operations. The patch must not add provider tool schemas or dispatch branches.

`/subagents` is allowed while the root agent is busy because the read-only view does not replace its `Agent`. `/resume` keeps FreeHand's built-in busy behavior: it returns to the input and runs after the active model turn finishes. Its session picker hides MCP-managed child sessions, so `/subagents` is their read-only TUI view.

### Async shell-steering patch

This patch targets the interactive terminal session only. `Agent.async_shell_steering` defaults to false and `Interactive` opts in; web, desktop, ACP, headless, and other non-interactive Agent paths retain synchronous Bash behavior. The patch does not add direct model tools or broadcast chat messages to child sessions.

1. Keep ordinary agent-issued Bash calls synchronous.
2. If a chat message arrives while an agent-issued Bash call is running, the runtime transfers that process group to session-owned background tracking and returns control to the root agent loop. The root inbox preserves message arrival order.
3. Preserve every user message in arrival order. A background transition affects only the Bash call that was active when the message arrived.
4. When a background Bash process exits, collect its existing merged output, exit status, and duration. Queue a completion note for the next safe model boundary; do not interrupt a model request or another active tool call to deliver it.
5. On session cancellation or close, stop each background Bash process group and its descendants.

The TUI queues messages to the active root `Agent` while it is busy. The async runtime checks the inbox sequence while waiting for `Agent.tool_bash` to finish; a newer message transfers the process to background ownership so `run_turn` can drain the inbox. Messages remain in the root session and reach children only if the root explicitly uses an MCP operation to send one. There is no child-session broadcast.

When a Bash call moves to the background, the current provider tool call gets a short result that says the command continues in the background. Later calls in the same model response get explicit deferred results and are not executed while a user message is waiting. The runtime preserves a valid tool-result sequence before it requests the model again.

## Agent definitions and defaults

Load agent definitions from:

- `~/.freehand/agents/<name>.md`
- `<workdir>/.freehand/agents/<name>.md`

Project-local definitions win when both locations contain the same name. Markdown front matter supports `name`, `description`, `model`, `reasoning_effort`, and `max_concurrent`; the body supplies instructions. A field set by the selected definition wins over a conflicting spawn value. Otherwise spawn values apply, then model/effort inherit from the selected root session.

Global defaults live in `~/.freehand/config.json` under `subagents`, with `max_depth: 1` and `max_concurrent: 3`. Depth counts the root as level zero. Agent-specific concurrency may raise the effective tree budget above the global default.

## Process lifecycle and shutdown

The server records child process groups before returning from `spawn_agent`, so a simultaneous shutdown can find every launched child. On shutdown it sends `SIGTERM`, waits briefly, then uses `SIGKILL` for any remaining process group. It records `stopped` status and the shutdown reason before exiting. The persistent state is for TUI inspection and recovery; it does not transfer child ownership to a new server process.

A hard crash or `SIGKILL` of the server can bypass cleanup. At startup, the new server checks recorded PIDs, marks dead children stopped/crashed, and may terminate any surviving recorded process groups from the previous server generation before accepting work.

The async shell-steering patch gives the interactive root `Agent` ownership of any Bash process it detaches. Background process groups stay tied to that session and are stopped on cancellation or close. Completed output is queued as an agent note and enters the transcript only when the loop reaches a safe boundary; the completion handler must not write concurrently into an in-flight provider request.

## Patch application flow

1. Confirm Ubuntu and locate the official `uv tool` FreeHand installation.
2. Cross-check the installed CLI, package, runtime, and upstream commit versions.
3. Fetch the selected patch metadata and payload over HTTPS.
4. Verify the selected patch's expected source state, including any other feature patches already applied.
5. Back up every target file and apply the selected artifact in a staging copy.
6. Verify all target checksums and commit the staged files with rollback if any replacement fails.
7. Record state per patch so applying or restoring one feature preserves the other. Reject unsupported versions and source drift before writes.

## Tradeoffs and limits

- The separate server survives independently from a FreeHand terminal turn, but its process lifetime owns its subagents. A server shutdown stops all children.
- FreeHand's persistent MCP proxy has a five-minute idle timeout. The supervisor keeps it active while agents are running, then allows it to idle out after work completes. Explicit server shutdown still stops children.
- A child shares the selected workdir by default. Concurrent writers can conflict; the caller should assign separate files or serialize edits.
- Background Bash can overlap with later agent work in the same workdir. The async patch preserves process/output ownership but does not introduce workdir-wide file locking, so callers should assign separate files or serialize edits.
- Both FreeHand patches are version-specific. The async shell-steering patch changes runtime behavior and therefore needs pinned source checksums, transactional rollback, and focused lifecycle tests in addition to the UI patch checks.
- If a child is configured to fork full context, only the calling FreeHand session transcript is available; a separate MCP host conversation is not visible to the server.
