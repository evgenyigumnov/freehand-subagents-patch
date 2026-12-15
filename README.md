# FreeHand Subagents MCP

Languages: [English](README.md) | [Русский](README.ru.md) | [Español](README.es.md) | [中文](README.zh-CN.md) | [हिन्दी](README.hi.md) | [Français](README.fr.md) | [العربية](README.ar.md)

Run child FreeHand sessions through a standalone MCP server. FreeHand connects
to the server with its existing MCP client commands; a separate supervisor
manages child processes and their lifecycle.

This repository currently supports the MCP server only. It does not include a
FreeHand patcher or patch FreeHand's installed files.

## Requirements

- Python 3.9 or newer
- FreeHand installed and available as `freehand`
- `uv` to use the install command below

The Python package has no runtime dependencies. Installing it does not modify
the FreeHand installation.

## Install

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

## Quick Start

Register the server with FreeHand:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

Check that FreeHand can discover its tools:

```bash
freehand mcp tools subagents
```

Call a tool from FreeHand's Bash path. The arguments must be a JSON object.
Pass the complete object to `-` with a quoted here-document:

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/ and report concrete issues.","fork_context":true}
JSON
```

For multiline task text, encode line breaks as `\n` inside the JSON string.
Use JSON boolean values (`true` or `false`); the `-` argument does not convert
plain text into JSON.

## MCP tools

The server provides six tools:

- `spawn_agent` — starts a child FreeHand session for a task and returns its
  `agent_id`.
- `send_message` — queues follow-up instructions for a child; they run after
  its current turn finishes.
- `wait_agent` — waits for a child or queued follow-up and returns its current
  status if the wait times out.
- `get_agent_activity` — reads a bounded, read-only snapshot of a child's
  recent visible activity.
- `stop_agent` — stops a child and its descendant process groups, discarding
  queued follow-ups.
- `list_agents` — lists child sessions owned by the current root session.

See the [MCP guide](docs/mcp.md) for arguments, examples, configuration,
architecture, lifecycle details, troubleshooting, registration removal, and
upgrading from the earlier in-process supervisor version. Calls use JSON
objects; `list_agents` takes an empty object.
