# FreeHand Subagents MCP Guide

This guide covers setup, tool calls, configuration, architecture, process
lifecycle, migration, and troubleshooting for the standalone MCP server.

## Install and register

Requirements:

- Python 3.9 or newer
- tmux 2.6 or newer
- An installed FreeHand command available as `freehand`

The package has no runtime dependencies. From a checkout of this repository,
install the MCP command with:

```bash
uv tool install .
```

Register it with the current FreeHand installation:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

FreeHand expands `${FREEHAND_SESSION}` when it starts the MCP command. The
server needs this value to select the current FreeHand session. Check the
registered tools with:

```bash
freehand mcp tools subagents
```

Remove the registration with:

```bash
freehand mcp remove subagents
```

Removing a registration prevents later MCP requests from reaching the server.
It does not stop child work already running. Stop that work first if it should
not continue, or let it finish and allow the supervisor to exit after its idle
grace period.

## How requests flow

FreeHand is the MCP host and client. `freehand-subagents-mcp` is the MCP
server, launched over standard input and output. A supervisor daemon owns the
child FreeHand processes independently from that short-lived adapter.

For a tool call, the path is:

1. The FreeHand model uses its existing Bash tool to run
   `freehand mcp call subagents <tool>`.
2. FreeHand's MCP client starts the stdio adapter and sends the MCP request.
   The adapter handles initialization, ping, and tool discovery itself.
3. For `tools/call`, the adapter validates the tool name, requires an argument
   object, and rejects unknown argument keys.
4. The adapter locates or starts the supervisor daemon for the canonical
   `FREEHAND_SESSION`. It forwards the request over a private Unix socket.
5. The daemon's supervisor performs the operation and, when needed, starts or
   resumes a child FreeHand session.

The dedicated tmux server is named `freehand-subagents-supervisor`. The
service uses a distinct tmux session for each FreeHand session and does not
use the user's default tmux server. Root and nested sessions have separate
daemons but share their tree's state ledger and limits.

This server does not add native subagent tools to FreeHand's model loop. The
model still has FreeHand's normal `bash` tool and reaches MCP through the
existing `freehand mcp` commands.

FreeHand's `--persistent` option is optional. It changes how FreeHand manages
the stdio adapter proxy; it is not needed to keep the separate tmux supervisor
alive while it owns child work.

## MCP tools

The server exposes five tools. Use the `agent_id` returned by `spawn_agent`
for operations on that child. In the examples below, `-` tells
`freehand mcp call` to read a JSON object from standard input.

### `spawn_agent`

Starts a child FreeHand session for a non-empty task. It returns an `agent_id`
and the child session status.

| Argument | Type | Required | Meaning |
| --- | --- | --- | --- |
| `task` | string | Yes | Task instructions for the child. |
| `agent` | string | No | Named agent definition to apply. |
| `workdir` | string | No | Absolute working directory; created if missing. |
| `model` | string | No | Model override. |
| `reasoning_effort` | string | No | Effort override supported by the selected FreeHand model. |
| `max_concurrent` | integer | No | Positive concurrency budget for the agent tree. |
| `fork_context` | boolean | No | Copy the selected FreeHand parent transcript; defaults to `false`. |

Example with a JSON object:

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review error handling in src/ and report concrete issues.","workdir":"/home/me/project"}
JSON
```

For multiline task text, encode the object instead of placing raw text after
`-`. Python preserves quotes, punctuation, and newlines:

```bash
python3 -c 'import json,sys; print(json.dumps({"task":sys.stdin.read()}, ensure_ascii=False))' \
  <<'TASK' | freehand mcp call subagents spawn_agent -
Review the error handling in src/.
Report concrete issues with file paths and line numbers.
TASK
```

The `-` argument reads JSON from standard input; it does not convert plain
text into JSON.

### `send_message`

Queues a follow-up for a child. If a turn is active, the message runs after
that turn finishes. Follow-ups are queued in arrival order.

| Argument | Type | Required | Meaning |
| --- | --- | --- | --- |
| `agent_id` | string | Yes | Child identifier from `spawn_agent`. |
| `message` | string | Yes | Non-empty follow-up instructions. |

```bash
freehand mcp call subagents send_message - <<'JSON'
{"agent_id":"agent-0123456789ab","message":"Also check the input validation path."}
JSON
```

### `wait_agent`

Waits for a child or queued follow-up once. The default wait is 10 seconds and
each call is capped at 30 seconds. If work is still active, the response
contains its current status and `wait_timed_out: true`. Return that status to
the orchestrator and request another bounded check later; do not loop over
calls in Bash.

| Argument | Type | Required | Meaning |
| --- | --- | --- | --- |
| `agent_id` | string | Yes | Child identifier. |
| `timeout_s` | number | No | Non-negative wait duration; default 10, maximum 30. |

```bash
freehand mcp call subagents wait_agent - <<'JSON'
{"agent_id":"agent-0123456789ab","timeout_s":10}
JSON
```

### `stop_agent`

Stops the child and its descendant process groups. Stopping a child discards
its queued follow-ups.

| Argument | Type | Required | Meaning |
| --- | --- | --- | --- |
| `agent_id` | string | Yes | Child identifier. |

```bash
freehand mcp call subagents stop_agent - <<'JSON'
{"agent_id":"agent-0123456789ab"}
JSON
```

### `list_agents`

Lists child sessions owned by the current root session. It takes an empty
object, so call it without an arguments parameter:

```bash
freehand mcp call subagents list_agents
```

## Sessions, workdirs, and context

Every child gets a separate FreeHand session and transcript. By default, its
working directory is the parent's workdir, so multiple agents can still edit
the same project files. Set `workdir` to an absolute path for a different
directory; the server creates it and missing parent directories.

By default, the child receives the assigned task and project instructions,
not a copy of the parent's transcript. Set `fork_context` to `true` to copy
the selected FreeHand parent session's transcript. The server cannot read an
unrelated MCP host conversation.

Nested children run under separate session daemons in the same dedicated tmux
server. Their records, depth, and concurrency are tracked in a shared tree
ledger so the limits apply across the tree.

## Configuration

### Environment variables

| Variable | Behavior |
| --- | --- |
| `FREEHAND_SESSION` | Required. Selects the current FreeHand session and its supervisor daemon. The registration command above asks FreeHand to expand it. |
| `FREEHAND_HOME` | FreeHand data directory. Defaults to `~/.freehand`; service state and the tree ledger are stored below it. |
| `FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S` | How long an idle daemon waits after owned work ends before shutting down. Defaults to 60 seconds. |

To set a longer idle grace in the MCP registration, add another `--env`:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  --env 'FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S=120' \
  -- freehand-subagents-mcp
```

### Depth and concurrency defaults

The root session's `subagents` object in its session configuration takes
precedence. If it is absent, settings come from `$FREEHAND_HOME/config.json`
(by default `~/.freehand/config.json`):

```json
{
  "subagents": {
    "max_depth": 1,
    "max_concurrent": 3
  }
}
```

The root is depth zero. A `max_depth` of `1` permits direct children but no
grandchildren. The default tree concurrency budget is three. A named agent's
`max_concurrent` setting or a spawn override can raise the effective tree
budget.

### Named agent definitions

Definitions can be stored in either location:

- `$FREEHAND_HOME/agents/<name>.md` (by default `~/.freehand/agents/<name>.md`)
- `<workdir>/.freehand/agents/<name>.md`

The project-local file takes precedence when both locations define the same
name. Front matter supports `name`, `description`, `model`,
`reasoning_effort`, and `max_concurrent`; the Markdown body provides the
agent's instructions.

```markdown
---
name: reviewer
description: Review code changes for correctness and maintainability.
reasoning_effort: medium
max_concurrent: 3
---
Check edge cases and report findings with file paths and line numbers.
```

A value for `model`, `reasoning_effort`, or `max_concurrent` set in the
selected definition takes precedence over a conflicting spawn argument.
Otherwise spawn values apply, then model and effort inherit from the selected
parent FreeHand session. FreeHand's model metadata determines which effort
values are available.

## Supervisor lifecycle and recovery

The stdio adapter may exit when a request finishes. The daemon stays alive
while it owns child work. Once no work remains, it waits for the configured
idle grace (60 seconds by default), performs normal supervisor cleanup,
records terminal statuses, closes IPC, removes its socket, and exits.

The daemon uses a private Unix socket under
`$FREEHAND_HOME/subagents/svc/`; its service directory is mode `0700` and the
socket is mode `0600`. Startup is serialized per FreeHand session. The daemon
environment is passed through a temporary private bootstrap file that is
removed after loading. The service uses the dedicated tmux server namespace
and does not use the default tmux server.

Normal shutdown, including `SIGTERM`, `SIGINT`, or tmux session shutdown,
terminates owned child process groups and records their statuses. `SIGKILL`
cannot run cleanup. After a daemon crash, the next startup checks recorded
owner PID and process-start metadata and tries to recover stale child groups
when those processes still exist. This recovery is best effort. tmux does not
survive a host reboot, so process ownership cannot be guaranteed after reboot,
container teardown, or uncatchable termination.

## Migrating an existing registration

This applies when upgrading from a version that ran the supervisor inside the
stdio MCP process. Before updating, stop spawning new work. Wait for old
children to finish or explicitly stop them through the old server. Remove the
old registration to prevent new calls, then close or restart FreeHand and let
the old persistent proxy exit; its idle timeout is five minutes. The old
process's in-memory supervisor does not transfer child ownership to the new
daemon.

After the old proxy has exited, update the package and register it again
without `--persistent`:

```bash
freehand mcp remove subagents
# Close/restart FreeHand and wait for the old persistent proxy to exit.
# Update the freehand-subagent-patch package using its install method.
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

Do not run the old proxy and the new daemon as concurrent supervisors for the
same tree. Removing a registration does not itself stop an already running
daemon; stop active children first if they should not continue, or let the
daemon's idle grace expire.

## Migrating from a patch-enabled package

An MCP-only package update removes the old package's patch manager and its
patch files. It does not roll back changes already written to an installed
FreeHand copy. If you want to restore the upstream files, use the
`freehand-subagent-patch` command from the old package before updating it.

Check both states in the old package:

```bash
freehand-subagent-patch status subagents
freehand-subagent-patch status async-shell-steering
```

Restore only IDs reported as `patched`. For example, when both are active:

```bash
freehand-subagent-patch restore subagents async-shell-steering
```

If only one is active, pass only that ID. A `modified` status means the
installed files differ from the recorded patch state and cannot be safely
restored by the old tool. Investigate before updating. These status and
restore commands are available only in the old package, whose supported
target is the official Ubuntu `uv tool` installation of FreeHand 0.1.5 from
upstream commit
[`50ffa8842478ff61982d1b2b543fe8486412566c`](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c).

## Troubleshooting and limits

### tmux is missing or too old

Check the executable visible to the MCP process and its version:

```bash
tmux -V
```

The service needs tmux 2.6 or newer. Install or expose a supported version in
the environment inherited by FreeHand.

### `FREEHAND_SESSION` is empty

Register the server with:

```bash
--env 'FREEHAND_SESSION=${FREEHAND_SESSION}'
```

FreeHand expands that variable when it launches the MCP server. The session
directory must still exist.

### FreeHand reports an unknown tool

List the registered tools with `freehand mcp tools subagents` and use one of
the exact names: `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, or
`list_agents`.

### A tool call reports invalid JSON

Tool arguments must be a JSON object. The `-` argument reads JSON from stdin;
it does not wrap plain task text. For multiline text, use the Python encoding
example in [the `spawn_agent` section](#spawn_agent).

### The daemon or socket is unavailable

Check that the dedicated tmux namespace has the expected session:

```bash
tmux -L freehand-subagents-supervisor list-sessions
```

If the session is listed, use its exact name from that output to inspect the
daemon pane:

```bash
tmux -L freehand-subagents-supervisor capture-pane -pt 'fhsa-<session-hash>'
```

If a tmux session exists but its IPC health check fails, the service refuses
to start a duplicate daemon. Inspect the reported error and the dedicated
session's pane output; do not remove a socket by hand. Keep active child work
in mind before stopping a supervisor session, since graceful shutdown stops
its children.

If the error says the Unix socket path is too long, choose a shorter
`FREEHAND_HOME` path. The path limit comes from the operating system's Unix
socket address size.

### Concurrent agents edit the same files

All children use the parent workdir by default, and the supervisor does not
lock project files. Assign separate files or directories, use an explicit
workdir, or serialize edits when tasks may overlap.
