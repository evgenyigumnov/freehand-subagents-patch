# Architecture

## Purpose

The project provides a standalone MCP server and a tmux-hosted supervisor for
child FreeHand sessions. It does not modify the FreeHand installation.
FreeHand connects to the server through its existing `freehand mcp` client
commands; MCP calls run through FreeHand's normal Bash path and do not add
native tools to the model loop.

The MCP surface consists of five tools: `spawn_agent`, `send_message`,
`wait_agent`, `stop_agent`, and `list_agents`. The stdio adapter is stateless;
a separate daemon owns child processes and their lifecycle.

## Request flow

```mermaid
flowchart LR
    M[FreeHand model] --> B[Bash: freehand mcp call]
    B --> A[stdio MCP adapter]
    A --> V[Validate tool call]
    V --> I[Private Unix socket]
    I --> D[Supervisor daemon in dedicated tmux server]
    D --> S[AgentSupervisor]
    S --> C[Child FreeHand session]
```

The MCP adapter handles `initialize`, `ping`, and `tools/list` directly. For
`tools/call`, it validates the tool name, requires an argument object, rejects
unknown argument keys, and forwards a bounded JSON-line request over IPC. The
supervisor validates operation-specific values. Closing the adapter's input
or ending the adapter process closes that request; it does not stop the
daemon.

Register the adapter with the current FreeHand session:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

FreeHand expands `FREEHAND_SESSION` when it starts the adapter. The optional
`--persistent` setting changes the lifetime of FreeHand's stdio adapter
proxy. It is not required for the supervisor daemon, which remains alive
independently while it owns child work.

## Components and ownership

- `server/protocol.py` implements the stdio MCP endpoint and tool schemas.
- `server/tmux_service.py` resolves a session-specific service, validates
  tmux, and starts or reuses its daemon.
- `server/ipc.py` implements the private Unix socket protocol.
- `server/supervisor_daemon.py` runs the service loop and idle shutdown.
- `server/supervisor.py` owns child processes, session records, tree limits,
  follow-up queues, and cleanup.
- `server/agentfiles.py` resolves named agent definitions.

Each canonical `FREEHAND_SESSION` gets a detached tmux session in the
dedicated tmux server named `freehand-subagents-supervisor`. The service
never connects to the user's default tmux server. Root and nested FreeHand
sessions have separate daemons, while their children share a tree ledger and
stable `tree_owner_id` so limits and shutdown can cover the whole tree.

The adapter passes daemon environment through a temporary mode-`0600`
bootstrap file in a mode-`0700` service directory and removes it after the
daemon loads it. tmux commands receive a filtered environment: provider
credentials, arbitrary caller variables, and `TMUX` are not passed in tmux
command arguments or stored in the tmux server environment. The Unix socket
is mode `0600`; service state is stored below `$FREEHAND_HOME`.

## Sessions, workdirs, and context

`FREEHAND_SESSION` is required. `FREEHAND_HOME` defaults to `~/.freehand`.
The adapter uses the selected FreeHand session's config and workdir when it
creates a child. Every child has its own FreeHand session and transcript; its
workdir defaults to the parent's workdir. An explicit `workdir` must be an
absolute path and is created if needed. Workdir files are not locked, so
concurrent children can conflict when they edit the same files.

By default a child receives its assigned task and project instructions, not a
copy of its parent's conversation. `fork_context: true` copies the selected
FreeHand parent session's transcript. The server cannot read an unrelated MCP
host conversation. Follow-up messages are queued and later delivered by
resuming the same child session through FreeHand; the server does not edit
provider transcripts directly.

Named agent definitions can be stored in either:

- `$FREEHAND_HOME/agents/<name>.md` (normally `~/.freehand/agents/<name>.md`)
- `<workdir>/.freehand/agents/<name>.md`

Project-local definitions take precedence. Front matter supports `name`,
`description`, `model`, `reasoning_effort`, and `max_concurrent`; the Markdown
body provides instructions. Values for model, effort, or concurrency set by
the selected definition take precedence over conflicting spawn arguments.
Otherwise spawn values apply, then model and effort inherit from the selected
FreeHand session.

Depth and concurrency settings are read from the root session's `subagents`
config object, or from `$FREEHAND_HOME/config.json` when the session config
does not define it. Defaults are `max_depth: 1` and `max_concurrent: 3`; the
root is depth zero. A named definition or spawn override can raise the
effective concurrency budget. `wait_agent` waits 10 seconds by default and
caps each call at 30 seconds; a still-running child returns its current
status and `wait_timed_out: true` for a later bounded check.

## Process lifecycle and recovery

The MCP server requires tmux 2.6 or newer. The first tool call starts a
detached supervisor daemon for the selected session. The root daemon stays
alive while active work in its tree needs supervision; a nested daemon stays
alive while it owns active work. When no owned work remains, a daemon waits
for the idle grace period, which defaults to 60 seconds and can be set with
`FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S`.

Normal shutdown, including `SIGTERM`, `SIGINT`, `SIGHUP`, or tmux session
shutdown, terminates owned child process groups, records terminal statuses,
closes IPC, and removes the socket. Cleanup sends `SIGTERM` first and uses
`SIGKILL` for groups that do not stop within the grace period. A daemon
`SIGKILL` or host crash can bypass this cleanup. At the next service startup,
the supervisor checks recorded owner PID and process-start metadata and tries
to recover child groups whose owner is no longer alive. Recovery is best
effort: tmux does not survive a host reboot, and process ownership cannot be
guaranteed after reboot, container teardown, or uncatchable termination.

When upgrading from a version that ran the supervisor inside the stdio MCP
process, drain or stop agents owned by that old process and let its
persistent proxy exit before switching versions. The old in-memory
supervisor's process ownership is not transferred to the new daemon. See the
[MCP guide](docs/mcp.md#migrating-an-existing-registration) for the upgrade
procedure.

## Tradeoffs and limits

- The supervisor is independent of a FreeHand terminal turn, but its daemon
  owns the child process lifetimes; graceful daemon shutdown stops them.
- `--persistent` only manages the stdio adapter proxy. The supervisor's idle
  grace controls daemon lifetime.
- Subagent operations are reached through FreeHand's existing Bash and MCP
  client path. The MCP server does not add direct model tools.
- Child work shares the selected workdir by default. Assign separate files,
  select another workdir, or serialize edits when tasks may overlap.
- A full-context fork can copy only a FreeHand session transcript, not the
  unrelated conversation of an MCP host.
- The service can recover some child process groups after a daemon crash, but
  it does not guarantee recovery after reboot or container teardown.
