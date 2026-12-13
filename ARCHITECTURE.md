# Architecture

## Purpose

`freehand-subagent-patch` contains two independent components:

- A standalone MCP server that supervises child FreeHand processes. It is registered with FreeHand through the existing `freehand mcp add` command and runs as a background stdio server.
- An optional small version-specific patch that adds `/subagents` inspection to FreeHand's terminal UI. The patch changes only `src/freehand/ui.py`; the MCP server works without it.

The MCP server does not modify or inject code into FreeHand. FreeHand's agent loop, runtime, native tool schemas, session lifecycle, web, desktop, ACP, and headless behavior stay upstream. FreeHand reaches the server through its existing MCP client commands from Bash. The TUI patch uses the same server to list and open child sessions.

The server-only setup is complete on its own: install and register the MCP server to use subagent orchestration. The TUI patch is a separate optional convenience for people who want to inspect subagents in FreeHand's interactive terminal UI.

The initial support matrix is Ubuntu, the official FreeHand `uv tool` installation, and FreeHand `0.1.5`.

## Confirmed decisions

- The subagent orchestration and lifecycle live entirely in a separate MCP server process.
- Register the server with FreeHand using:

  ```bash
  freehand mcp add subagents --persistent \
    --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
    -- freehand-subagents-mcp
  ```

  FreeHand expands `FREEHAND_SESSION` from the process that makes each MCP request. Its persistent MCP proxy therefore scopes the server instance to the active root session.
- The server owns every child process group it starts. On normal shutdown, idle shutdown, or restart, it stops those processes and records their statuses. Cleanup after an uncatchable process kill is not guaranteed.
- The FreeHand patch changes only `src/freehand/ui.py`. It adds `/subagents` inspection and does not change `runtime/agent.py`, `session.py`, `prompt.md`, or other runtime files.
- TUI patching is opt-in through `freehand-subagent-patch patch-tui`; installing and registering the MCP server does not modify FreeHand.
- Subagent operations are exposed only as MCP tools. FreeHand's native `Agent.tools` continues to advertise only `bash`.
- A child gets its task and shared project instructions by default, in its own FreeHand session/transcript. If full context is requested, it can copy the selected root FreeHand session transcript; the server cannot inspect a separate MCP host's conversation history.
- MCP schemas and returned summaries still consume caller context. Separate child sessions and task-only context are the main context-saving mechanism.

## Source facts from FreeHand `v0.1.5`

The target source is pinned to upstream commit [`50ffa8842478ff61982d1b2b543fe8486412566c`](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c), tagged `v0.1.5`.

| Existing source | Verified behavior | Architectural consequence |
| --- | --- | --- |
| `src/freehand/mcp.py`, `PersistentClient`, `serve_daemon` | FreeHand can launch an stdio MCP server on demand and proxy calls through a background daemon. The daemon closes after an idle timeout. | Register the external server with `--persistent`; treat stdio closure as server shutdown and stop its children. |
| `src/freehand/cli.py`, `cmd_mcp` | `freehand mcp add NAME -- COMMAND ...` stores a server command; `--persistent` enables the background proxy; `--env NAME=VALUE` accepts `${VAR}` substitutions. `freehand mcp tools` and `freehand mcp call` reach tools from Bash. | The model uses MCP through the existing Bash path. No FreeHand model-tool registration is needed. |
| `src/freehand/runtime/shellenv.py` and `runtime/agent.py`, `tool_bash` | Bash subprocesses receive `FREEHAND_SESSION` and `FREEHAND_HOME`. | The MCP server command can select and isolate the current FreeHand root session. |
| `src/freehand/session.py`, `sessions_dir`, `create` | Sessions and transcripts are stored separately under the FreeHand home. A session config contains its workdir and resolved provider/model settings. | The external server can launch independent sessions and default their workdir/model from the selected root session. |
| `src/freehand/ui.py`, `run_headless`; `src/freehand/runtime/agent.py`, `Agent.run`; `src/freehand/cli.py`, `main` | In `freehand -p --json`, the `session` event is emitted immediately before `Agent.run()` loads the session config, task, and transcript. The CLI accepts model/provider/effort overrides before creating the session. | Pass inherited and agent-selected model settings as CLI arguments before launch; include agent instructions in the task text. Use the event to capture the exact child session ID/path, not as a synchronization barrier for changing files. Follow-ups resume that same session through `freehand -p --resume`; the server does not edit provider transcripts directly. |
| `src/freehand/ui.py`, `Interactive`, `COMMAND_GROUPS` | The terminal command menu and session switching are implemented in `ui.py`; the UI can open an existing session directory. | Keep the installed patch confined to this TUI file. It calls the configured MCP server for metadata, then opens the returned child session. |

## Components and ownership

### Patcher command

`freehand-subagent-patch` owns:

1. Ubuntu and official `uv tool` installation detection.
2. Package/runtime version cross-checks.
3. HTTPS manifest and patch retrieval for the exact version.
4. Original checksum validation, backup, staging, atomic replacement, post-patch validation, rollback, and idempotency.

It applies a patch only when the user explicitly runs `freehand-subagent-patch patch-tui`. That optional payload changes one file: `src/freehand/ui.py`. The versioned payload must fail review if it contains another path.

### MCP server command

`freehand-subagents-mcp` is a separate stdlib-only process. It owns:

- MCP initialize, tool discovery, and tool calls for `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, and `list_agents`.
- A session-scoped tree and status store below `FREEHAND_HOME`.
- Child FreeHand process groups, session directories, logs, results, and shutdown cleanup.
- Agent Markdown lookup and global depth/concurrency defaults.

The server receives the current FreeHand session through `FREEHAND_SESSION`. It reads that session's config and workdir. Child sessions keep separate transcripts; inherited provider/model settings are passed to the FreeHand CLI before it creates the child. Agent-role instructions are added to the assigned task. A requested full-context fork uses FreeHand's existing `session.fork()` to copy only the selected FreeHand session transcript; the server cannot access a separate MCP host conversation.

Each child session records its parent, tree root, depth, and concurrency budget. Nested MCP server instances resolve that lineage and share a file-locked ledger keyed by the tree root. This lets depth and concurrency limits apply across the tree and lets stopping an agent or shutting down the root server terminate its descendants' process groups.

Follow-up messages are queued by the server and delivered by launching `freehand -p --resume <child-session-id>` after the active child turn finishes. FreeHand serializes the follow-up in its normal provider/session format. The server does not directly edit transcripts.

The FreeHand MCP proxy starts the stdio process on demand and may stop it after its idle timeout. The server must treat EOF and termination signals as shutdown: stop all child process groups, update persisted statuses, and exit. On a later MCP request FreeHand may start a fresh server process; no child from the previous process should remain active.

### TUI inspection patch

`/subagents` is a human inspection feature, not an orchestration implementation. It:

1. Resolves the configured MCP server from FreeHand settings.
2. Calls the server's `list_agents` for the current root session.
3. Shows active and completed child IDs, statuses, and task summaries.
4. Opens a selected child session for transcript inspection.
5. Shows a clear message if the server is absent or unavailable.

When it calls FreeHand's persistent MCP client, the UI temporarily supplies the current session in `FREEHAND_SESSION` so the background proxy expands the saved `${FREEHAND_SESSION}` value correctly. It restores the prior environment afterward and does not change saved MCP settings.

The TUI does not spawn, stop, or message children directly. The MCP server owns those operations. The patch must not add provider tool schemas or dispatch branches.

## Agent definitions and defaults

Load agent definitions from:

- `~/.freehand/agents/<name>.md`
- `<workdir>/.freehand/agents/<name>.md`

Project-local definitions win when both locations contain the same name. Markdown front matter supports `name`, `description`, `model`, `reasoning_effort`, and `max_concurrent`; the body supplies instructions. A field set by the selected definition wins over a conflicting spawn value. Otherwise spawn values apply, then model/effort inherit from the selected root session.

Global defaults live in `~/.freehand/config.json` under `subagents`, with `max_depth: 1` and `max_concurrent: 3`. Depth counts the root as level zero. Agent-specific concurrency may raise the effective tree budget above the global default.

## Process lifecycle and shutdown

The server records child process groups before returning from `spawn_agent`, so a simultaneous shutdown can find every launched child. On shutdown it sends `SIGTERM`, waits briefly, then uses `SIGKILL` for any remaining process group. It records `stopped` status and the shutdown reason before exiting. The persistent state is for TUI inspection and recovery; it does not transfer child ownership to a new server process.

A hard crash or `SIGKILL` of the server can bypass cleanup. At startup, the new server checks recorded PIDs, marks dead children stopped/crashed, and may terminate any surviving recorded process groups from the previous server generation before accepting work.

## Patch application flow

1. Confirm Ubuntu and locate the official `uv tool` FreeHand installation.
2. Cross-check the installed CLI, package, and runtime versions.
3. Fetch the exact `0.1.5` manifest entry and patch over HTTPS.
4. Verify the source checksum for `ui.py`; detect an already-applied patch.
5. Back up `ui.py` under the FreeHand home.
6. Apply in a staging copy, verify the patched checksum, and atomically replace `ui.py`.
7. On failure, restore the backup. On FreeHand upgrade, rerun the patcher; unsupported versions are rejected before writes.

## Tradeoffs and limits

- The separate server survives independently from a FreeHand terminal turn, but its process lifetime owns its subagents. A server shutdown stops all children.
- FreeHand's persistent MCP proxy has an idle timeout. An idle shutdown also stops children; active work should use MCP wait/status calls as needed.
- A child shares the selected workdir by default. Concurrent writers can conflict; the caller should assign separate files or serialize edits.
- The patch is intentionally small and version-specific. The external server package can change without altering FreeHand's agent-loop patch.
- If a child is configured to fork full context, only the calling FreeHand session transcript is available; a separate MCP host conversation is not visible to the server.
