# FreeHand Subagents MCP

Run child FreeHand sessions through a standalone MCP server. FreeHand connects
to the server with its existing MCP client commands; a separate supervisor
manages child processes and their lifecycle.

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

See the [MCP guide](docs/mcp.md) for all tool arguments, configuration,
architecture, lifecycle details, and troubleshooting. It also explains how to
remove the registration and how to migrate existing installations.

## Before updating a patch-enabled package

Updating to an MCP-only package does not restore changes already applied to an
installed FreeHand copy. If you want upstream files, use the old package to
check both patch states and restore only IDs reported as `patched` before
updating:

```bash
freehand-subagent-patch status subagents
freehand-subagent-patch status async-shell-steering
# Example when both are active:
freehand-subagent-patch restore subagents async-shell-steering
```

These commands exist only in the old package and support only the documented
FreeHand 0.1.5 Ubuntu `uv tool` installation. Read the [migration guide](docs/mcp.md#migrating-from-a-patch-enabled-package)
before updating.
