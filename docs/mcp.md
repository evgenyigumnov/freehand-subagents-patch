# FreeHand Subagents MCP Guide

This guide covers setup, tool calls, configuration, architecture, process
lifecycle, upgrades from an earlier MCP server version, and troubleshooting.

## Install and register

Requirements:

- Python 3.9 or newer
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

The service launches a detached daemon in a new OS process session for each
FreeHand session. Root and nested sessions have separate daemons but share
their tree's state ledger and limits.

This server does not add native subagent tools to FreeHand's model loop. The
model still has FreeHand's normal `bash` tool and reaches MCP through the
existing `freehand mcp` commands.

FreeHand's `--persistent` option is optional. It changes how FreeHand manages
the stdio adapter proxy; it is not needed to keep the supervisor alive while
it owns child work.

## MCP tools

The server exposes six tools. Use the `agent_id` returned by `spawn_agent`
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
`-`. Write line breaks as `\n` inside the JSON string. JSON booleans use
lowercase `true` and `false`:

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/.\nReport concrete issues with file paths and line numbers.","fork_context":true}
JSON
```

The `-` argument reads JSON from standard input; it does not convert plain
text into JSON. Send a non-empty `task` in the same object as any optional
arguments. This avoids passing a JSON boolean such as `true` as a Python
literal or accidentally reading an empty task from stdin.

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
contains its current status and `wait_timed_out: true`. After a timeout, call
`get_agent_activity` once before deciding whether to stop the child. Use the
activity and its timestamp as context, then request another bounded wait,
queue a checkpoint with `send_message`, or explicitly stop it. A queued message
runs after the active turn finishes; do not loop over calls in Bash.

For example, if the activity shows a recent bash command, return that snapshot
and wait again later when appropriate. If the child needs to report a
checkpoint, queue that request with `send_message`; if you decide its work
should end, call `stop_agent` explicitly.

| Argument | Type | Required | Meaning |
| --- | --- | --- | --- |
| `agent_id` | string | Yes | Child identifier. |
| `timeout_s` | number | No | Non-negative wait duration; default 10, maximum 30. |

```bash
freehand mcp call subagents wait_agent - <<'JSON'
{"agent_id":"agent-0123456789ab","timeout_s":10}
JSON
```

### `get_agent_activity`

Reads a bounded, read-only snapshot of a child’s recent visible activity. Use
it after `wait_agent` returns `wait_timed_out: true` and before deciding
whether to call `stop_agent`. It does not change or stop the child.

| Argument | Type | Required | Meaning |
| --- | --- | --- | --- |
| `agent_id` | string | Yes | Child identifier from `spawn_agent`. |
| `after_seq` | integer | No | Non-negative cursor; return events whose sequence is greater than this value. |
| `limit` | integer | No | Maximum events to return, from 1 to 50; defaults to 20. |

Without `after_seq`, the response contains the most recent event tail. With a
cursor, events are returned in sequence order and `next_seq` is the cursor for
the next call:

```bash
freehand mcp call subagents get_agent_activity - <<'JSON'
{"agent_id":"agent-0123456789ab","after_seq":8,"limit":20}
JSON
```

Example response:

```json
{
  "agent_id": "agent-0123456789ab",
  "status": "running",
  "last_activity_at": 1797350400.25,
  "current_activity": {
    "type": "tool",
    "name": "bash",
    "summary": "pytest -q tests/test_server_protocol.py",
    "started_at": 1797350390.0
  },
  "events": [
    {
      "seq": 9,
      "at": 1797350390.0,
      "type": "tool_start",
      "name": "bash",
      "summary": "pytest -q tests/test_server_protocol.py"
    }
  ],
  "next_seq": 9,
  "history_truncated": false
}
```

The response contains the child `status`, `last_activity_at` (Unix timestamp
or `null`), `current_activity` (the current model call or tool, or `null`),
normalized `events`, `next_seq`, and `history_truncated`. Each event has an
increasing per-agent `seq`, timestamp `at`, and type. Text checkpoints and tool
previews may also have a `summary`; tool events include the tool `name`.

The ledger retains at most 100 events per child. A `limit` smaller than the
available tail returns only that page. `history_truncated: true` means older
events were omitted by the default tail or were evicted from the ring; when
using `after_seq`, it signals a gap before the oldest retained event. Pass the
returned `next_seq` to retrieve later events.

Only visible text, model-call markers, and tool start/end markers are kept.
Private reasoning and complete tool results are excluded, and activity is read
from the child’s `freehand --json` event stream rather than its
provider-specific `transcript.json`. Text summaries are capped at 320
characters; bash command previews are capped at 240 characters and redact
common credential patterns. Redaction is limited to known formats, so previews
should not be treated as a general secret scrubber. `current_activity` and
`last_activity_at` are clues about work, not a health check.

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

Nested children run under separate session daemons. Their records, depth, and
concurrency are tracked in a shared tree ledger so the limits apply across the
tree.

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
socket and diagnostic log are mode `0600`. Startup is serialized per FreeHand
session. The daemon inherits the FreeHand environment directly and runs in a
new OS process session, independently of the stdio adapter.

Normal shutdown, including `SIGTERM`, `SIGINT`, or `SIGHUP`, terminates owned
child process groups and records their statuses. `SIGKILL` cannot run cleanup.
After a daemon crash, the next startup checks recorded owner PID and
process-start metadata and tries to recover stale child groups when those
processes still exist. This recovery is best effort. The daemon does not
restart automatically after a host reboot, container teardown, or uncatchable
termination; a later MCP request starts a new daemon and attempts recovery.

When upgrading from a previous daemon version, a healthy daemon already
serving the session socket is reused so its active child work keeps its owner.
It exits after that work ends and the idle grace expires; a later request
starts a daemon with the current launcher.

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

## Troubleshooting and limits

### `FREEHAND_SESSION` is empty

Register the server with:

```bash
--env 'FREEHAND_SESSION=${FREEHAND_SESSION}'
```

FreeHand expands that variable when it launches the MCP server. The session
directory must still exist.

### FreeHand reports an unknown tool

List the registered tools with `freehand mcp tools subagents` and use one of
the exact names: `spawn_agent`, `send_message`, `wait_agent`,
`get_agent_activity`, `stop_agent`, or `list_agents`.

### A tool call reports invalid JSON

Tool arguments must be a JSON object. The `-` argument reads JSON from stdin;
it does not wrap plain task text. For multiline text, use the JSON here-document
example in [the `spawn_agent` section](#spawn_agent).

### The daemon or socket is unavailable

Inspect the daemon log in the service directory below
`$FREEHAND_HOME/subagents/svc/`. If the socket exists but fails its health
check, startup refuses to create a duplicate daemon. Read the reported error
and log before taking action; do not remove a socket by hand. Keep active
child work in mind before stopping a daemon, since graceful shutdown stops
its children.

If the error says the Unix socket path is too long, choose a shorter
`FREEHAND_HOME` path. The path limit comes from the operating system's Unix
socket address size.

### Concurrent agents edit the same files

All children use the parent workdir by default, and the supervisor does not
lock project files. Assign separate files or directories, use an explicit
workdir, or serialize edits when tasks may overlap.
