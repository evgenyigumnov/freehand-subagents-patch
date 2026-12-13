# FreeHand Subagents

Run child FreeHand sessions through a standalone MCP server. The server owns
the orchestration and child process lifecycle. It is registered with FreeHand
using FreeHand's existing `freehand mcp add` command.

The MCP server works without changing the FreeHand installation. It does not
change FreeHand's agent loop, runtime, native tool schemas, or session
lifecycle. An optional, version-specific patch adds a `/subagents` view to the
terminal UI; that patch changes only the TUI source file and is never required
to use MCP.

## Support

The current supported target is Ubuntu with FreeHand `0.1.5` installed by the
official installer as a `uv tool`. The optional TUI patcher checks the
installed CLI, package, and runtime versions before writing. It rejects
unsupported installation types and versions.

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
to the agent loop. For example, start a child task, then use its returned
`agent_id` to wait for a result:

```bash
freehand mcp call subagents spawn_agent \
  '{"task":"Review the error handling in src/ and report concrete issues."}'

freehand mcp call subagents list_agents
freehand mcp call subagents wait_agent \
  '{"agent_id":"<agent_id-from-spawn_agent>","timeout_s":30}'
```

To apply a named agent definition, include its name in the spawn arguments:

```bash
freehand mcp call subagents spawn_agent \
  '{"task":"Review this change for regressions.","agent":"reviewer"}'
```

The server provides `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`,
and `list_agents`. `spawn_agent` accepts a required `task`, plus optional
`agent`, `workdir`, `model`, `reasoning_effort`, `max_concurrent`, and
`fork_context` fields. A child receives the task and project instructions in a
separate FreeHand session. Set `fork_context` to `true` to copy the selected
FreeHand parent session transcript as context. The server cannot read an
unrelated MCP host conversation.

The server owns each child process group. Stopping or restarting the MCP
server stops its child agents and records them as stopped. FreeHand's
persistent MCP proxy has a five-minute idle timeout; idle shutdown also stops
the server's children. Keep work that must continue active under observation
with periodic MCP calls such as `wait_agent`.

To remove the registration later:

```bash
freehand mcp remove subagents
```

Removing the registration prevents later requests from using this server. An
already-running persistent daemon may remain until its five-minute idle
timeout; when its stdio server shuts down, it stops the child processes it
owns.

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

## Optional terminal UI patch

The MCP server is fully usable without patching FreeHand. To add `/subagents`
to the FreeHand terminal UI, opt in explicitly:

```bash
freehand-subagent-patch patch-tui
```

The patch adds a list of child tasks and statuses and lets you open a selected
child session to inspect its transcript. It changes only FreeHand's
`src/freehand/ui.py`; the agent loop, runtime, native tools, web, desktop, ACP,
and headless behavior stay unchanged. The patcher fetches the matching
versioned artifact over HTTPS, verifies source and patch checksums, makes a
backup, and applies the change transactionally.

Inspect patch state or restore the original TUI file:

```bash
freehand-subagent-patch status
freehand-subagent-patch restore-tui
```

`restore-tui` restores the verified backup only when the installed file still
matches the patch checksum. It refuses to overwrite a file that has changed
since patching.

## Development checks

```bash
python3 -m compileall -q src/freehand_subagent_patch
uv run pyflakes src/freehand_subagent_patch
uv run pytest -q
```
