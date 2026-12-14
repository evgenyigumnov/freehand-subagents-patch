# FreeHand Subagents

Run child FreeHand sessions through a standalone MCP server. The server owns
the orchestration and child process lifecycle. It is registered with FreeHand
using FreeHand's existing `freehand mcp add` command.

The MCP server works without changing the FreeHand installation and does not
require either optional patch. The version-specific patcher can add a
`/subagents` view, asynchronous steering of a running Bash command in the
interactive terminal, or both. These features are selected independently.

## Support

The supported patch target is Ubuntu with FreeHand `0.1.5` installed as an
official `uv tool`, from upstream commit
[`50ffa8842478ff61982d1b2b543fe8486412566c`](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c).
Before writing, the patcher checks the installation type, CLI/package/runtime
versions, and the source checksums declared by the patch catalog. Other
platforms, installation types, and FreeHand versions are unsupported.

The package requires Python 3.9 or newer and has no runtime dependencies.

## Install the package

Install from a local checkout of this repository:

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

This installs two commands:

- `freehand-subagents-mcp` — the standalone MCP server.
- `freehand-subagent-patch` — the optional TUI patch manager.

Installing the package does not modify FreeHand.

## Configure MCP only

Register the server with the current FreeHand installation:

```bash
freehand mcp add subagents --persistent \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  --env 'FREEHAND_SUBAGENT_MCP_NAME=subagents' \
  -- freehand-subagents-mcp
```

FreeHand expands `${FREEHAND_SESSION}` for each MCP request. The server keeps
one child-agent tree per root FreeHand session. The persistent MCP process is
started on demand and runs in the background. The first request can inspect
the registered tools:

```bash
freehand mcp tools subagents
```

The collaboration API is exposed through MCP. From FreeHand, MCP calls use its
existing Bash path and `freehand mcp call`; no native subagent tools are added
to the agent loop. The `freehand mcp call` arguments value must be a JSON object;
raw task text by itself is invalid. FreeHand reads that JSON from stdin when the
arguments argument is `-`. For multiline task text, let Python encode the JSON
object so quotes, punctuation, and newlines are preserved:

```bash
python3 -c 'import json,sys; print(json.dumps({"task":sys.stdin.read()}, ensure_ascii=False))' \
  <<'FREEHAND_TASK_7D4A91' | freehand mcp call subagents spawn_agent -
Review the error handling in src/ and report concrete issues.
FREEHAND_TASK_7D4A91

freehand mcp call subagents list_agents
freehand mcp call subagents wait_agent - <<'FREEHAND_ARGS_7D4A91'
{"agent_id":"<agent_id-from-spawn_agent>","timeout_s":10}
FREEHAND_ARGS_7D4A91
```

`wait_agent` waits 10 seconds by default and caps a request at 30 seconds. If
the returned status is still `running`, it includes `wait_timed_out: true`.
Return that status to the orchestrator instead of running repeated
`list_agents` or `wait_agent` calls in a long Bash polling loop. A later MCP
request can check again when needed.

To apply a named agent definition, include its name in the spawn arguments:

```bash
freehand mcp call subagents spawn_agent - <<'FREEHAND_ARGS_7D4A91'
{"task":"Review this change for regressions.","agent":"reviewer"}
FREEHAND_ARGS_7D4A91
```

The server provides `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`,
and `list_agents`. `spawn_agent` accepts a required `task`, plus optional
`agent`, `workdir`, `model`, `reasoning_effort`, `max_concurrent`, and
`fork_context` fields. `workdir` must be absolute; the server creates it and
its parent directories when needed. A child receives the task and project
instructions in a separate FreeHand session. Set `fork_context` to `true` to
copy the selected FreeHand parent session transcript as context. The server
cannot read an unrelated MCP host conversation. The server fits a requested
reasoning effort to the nearest level FreeHand reports for the model. If the
service metadata has no levels, it omits the `--effort` CLI override and returns
a warning; the child uses settings from its FreeHand session configuration.

The server owns each child process group. While any owned agent is active, it
sends a lightweight `list_agents` keepalive every 60 seconds to the configured
persistent MCP proxy. This prevents FreeHand's five-minute idle timeout from
stopping long-running agents. The keepalive stops when the owned agents finish;
an explicit server shutdown or termination still stops its child process
groups. The default MCP registration name is `subagents`; set
`FREEHAND_SUBAGENT_MCP_NAME` in the server registration if you use another
name. The optional `FREEHAND_SUBAGENT_KEEPALIVE_INTERVAL_S` setting can lower
the interval, but must be less than 240 seconds.

To remove the registration later:

```bash
freehand mcp remove subagents
```

Removing the registration prevents later requests and keepalive calls from
using this server. Stop active agents before removing the registration if they
should not continue in the background; otherwise they can be stopped when the
proxy reaches its idle timeout.

## Agent definitions and defaults

Named agent instructions can be stored in either location:

- `~/.freehand/agents/<name>.md` for user-wide definitions.
- `<workdir>/.freehand/agents/<name>.md` for project-specific definitions.

The project definition takes precedence when both files use the same name. A
definition uses YAML-style front matter followed by Markdown instructions:

```markdown
---
name: reviewer
description: Review code changes for correctness and maintainability.
reasoning_effort: medium
max_concurrent: 3
---
Check edge cases and report findings with file paths and line numbers.
```

Front matter supports `name`, `description`, `model`, `reasoning_effort`, and
`max_concurrent`. Explicit model, effort, or concurrency values in the
definition take precedence over values passed to `spawn_agent`; unset model
and effort inherit from the selected parent FreeHand session.

The root session's `subagents` settings take precedence. Otherwise defaults
are read from `~/.freehand/config.json`:

```json
{
  "subagents": {
    "max_depth": 1,
    "max_concurrent": 3
  }
}
```

The root session is depth zero. The defaults allow one child level and three
concurrent agents in the tree.

## Optional FreeHand patches

Both patches are optional. The `subagents` patch adds a `/subagents` command
to list child tasks and statuses and watch a selected child's journal in a
read-only view. The view has no message input or cancel action; `Esc` returns
to the orchestrator and leaves the child running. Send follow-ups or stop a
child through the root orchestrator. `/subagents` is available while the root
agent is busy. `/resume` keeps FreeHand's built-in behavior: it returns to the
input and runs after the active model turn finishes; its session picker hides
managed child sessions so they stay read-only in `/subagents`. The
`async-shell-steering` patch changes only interactive TUI sessions: an
agent-issued Bash command stays synchronous unless a user message arrives
while it is running. Each feature can be applied alone, or both can be applied
in one command:

```bash
freehand-subagent-patch patch subagents
freehand-subagent-patch patch async-shell-steering
freehand-subagent-patch patch subagents async-shell-steering
```

`patch-tui` remains a legacy alias for `patch subagents`. The `/subagents`
artifact changes FreeHand's `src/freehand/ui.py`. The async artifact changes
`src/freehand/runtime/agent.py` and `src/freehand/ui.py`; it does not add native
model tools. Async steering is enabled by the interactive TUI only. Web,
desktop, ACP, headless, and other non-interactive Agent paths keep their
existing synchronous behavior.

When a user message arrives during an agent-issued Bash call in the
interactive TUI, the running command continues in the background and the
message is delivered to the root session's inbox in FIFO order. Later tool
calls from that same model response receive explicit results saying they were
deferred and were not run; the root agent can reconsider them after handling
the message. Messages are not broadcast to child sessions. The root agent
chooses whether to send a message to a child through the MCP server.

When the background Bash process finishes, its output, exit status, and
duration are added to the root agent's context at the next safe model
boundary. Completion does not interrupt an active model request or tool call.
Cancelling or closing the session kills the background process group and its
descendants.

The root session, child sessions, and background Bash jobs can share the same
workdir. The patch does not add workdir-wide file locking, so concurrent edits
to the same files can conflict; assign separate files or serialize those
changes.

Inspect state or restore one or both features:

```bash
freehand-subagent-patch status
freehand-subagent-patch status async-shell-steering
freehand-subagent-patch restore async-shell-steering
freehand-subagent-patch restore subagents async-shell-steering
```

With no ID, `status` reports the `subagents` patch. `restore-tui` remains a
legacy alias for `restore subagents`. Restoring one feature preserves the
other active feature. The patcher verifies catalog and source checksums,
backs up target files, and applies or restores changes transactionally. It
refuses to overwrite source files that no longer match the recorded patch
state.

## Development checks

```bash
python3 -m compileall -q src/freehand_subagent_patch
uv run pyflakes src/freehand_subagent_patch
uv run pytest -q
```
