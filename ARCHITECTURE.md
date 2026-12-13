# Architecture

## Purpose

`freehand-subagent-patch` is an Ubuntu CLI that patches the official `uv tool` installation of Microsoft FreeHand in place. The first patch supports FreeHand `0.1.5` only. It downloads the matching patch payload from this public repository, validates the installation, keeps a backup, and reports an error without changing files when the installed version is unsupported.

The FreeHand patch adds Codex-style native subagent orchestration to the terminal CLI. The web and desktop interfaces are outside the first release.

## Confirmed behavior

- The root agent exposes collaboration tools and creates child agent threads. Required operations are `spawn_agent`, `send_message`, `wait_agent`, and `stop_agent`; `list_agents` provides the status needed to answer user questions.
- The root delegates only when the user asks directly or applicable project/skill instructions request delegation.
- Each child has its own FreeHand session and context. It receives the task message plus shared project instructions by default. `fork_context: true` also copies the parent conversation context.
- A child uses the parent's model and reasoning effort unless overridden. An agent Markdown file's values take precedence over values passed in `spawn`.
- All agents use the parent's working directory by default. `spawn_agent` may specify another absolute path. Agents share filesystem changes when their paths overlap.
- Root configuration defaults to maximum depth `1` and maximum concurrency `3` across the tree. A role-specific concurrency setting in an agent Markdown file can raise the effective limit above `3`. Spawn-level settings apply when the selected agent file does not set that value.
- Any agent may spawn children when the configured maximum depth permits it.
- The root waits for all active children before its final response and incorporates their results. While it waits, the CLI remains steerable: the user can ask for status or change the task, and the root can route follow-up messages or stop agents.
- Agent definitions are discovered globally at `~/.freehand/agents/*.md` and per project at `.freehand/agents/*.md`.

## FreeHand `v0.1.5` facts

The design is based on upstream commit [`50ffa8842478ff61982d1b2b543fe8486412566c`](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c), tagged `v0.1.5`.

| Existing source | Verified behavior | Architectural consequence |
| --- | --- | --- |
| [`src/freehand/runtime/agent.py`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/runtime/agent.py), `tool_specs`, `_tool_specs`, `Agent.run_turn` | The runtime advertises one function tool, `bash`, and dispatches only `bash`; unknown tool names return an error. | Native tools must be added to the schema and the runtime dispatch path. |
| `src/freehand/runtime/agent.py`, `Agent.tool_bash`, `_session_lock`, `Agent.run` | Bash runs as a subprocess in the session's configured `workdir`; each session has its own directory and lock. | A child must get a distinct session directory and process, while using the selected workdir. |
| [`src/freehand/session.py`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/session.py), `sessions_dir`, `new_config`, `create` | Sessions live below `~/.freehand/sessions`; a new session config is normally derived from global settings and stores its working directory. | Spawn must copy the parent's resolved provider/model configuration, then apply allowed role overrides; rebuilding only from global defaults could change the active model or provider. |
| [`src/freehand/ui.py`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/ui.py), `Interactive`, `COMMAND_GROUPS`, `BUSY_OK` | The terminal input stays available while a model turn runs; messages can steer the running agent. Slash commands are registered in `COMMAND_GROUPS`. | Add CLI thread/status controls there and ensure a subagent wait yields to user steering. |
| [`src/freehand/control.py`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/control.py), `Controller.send`, `Controller.interrupt` | The web controller has queued/steering message and interrupt handling, but web support is excluded from this release. | Reuse the behavioral pattern, while limiting integration to the terminal. |
| [`src/freehand/cli.py`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/cli.py), `run_interactive`, `--version` | The interactive session is created through `session.create`; the CLI prints the installed package version. | The patcher can validate the version before touching package files. |
| [`src/freehand/prompt.md`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/prompt.md) | The system prompt explicitly describes one `bash` tool. | The runtime prompt must describe the collaboration tools and their lifecycle rules. |
| [`AGENTS.md`](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/AGENTS.md) | Upstream project guidance says not to add a sub-agent tool. | This remains an out-of-tree patch maintained by this repository; it does not change or propose an upstream contribution. |

The upstream runtime is standard-library-only and supports Python 3.9 because it is copied into benchmark containers. New runtime code must preserve that constraint. The FreeHand project is alpha and runs shell commands with the user's permissions without a sandbox, so child agents inherit the same process-level authority.

## Component boundaries

### Patcher CLI

The `freehand-subagent-patch` command owns installation discovery, version checks, remote patch lookup, backup, transactional application, and status messages. Keep this code separate from the patched FreeHand runtime. It should have no dependency on FreeHand internals beyond the version and package location it validates.

The patcher supports Ubuntu and an installation created by FreeHand's official `install.sh` (`uv tool install`). It resolves the Python environment used by the `freehand` executable, imports the installed package to locate its files, and checks that the package and runtime both report `0.1.5`.

### Versioned patch catalog

The catalog is hosted in this repository on GitHub. A manifest maps an exact FreeHand version to a patch artifact and its checksums. The first catalog entry is `0.1.5`; absence of an exact match is an unsupported-version error. Fetch the manifest and artifact over HTTPS on each patch run so the public catalog can evolve independently of an installed patcher.

The patch payload is a version-specific unified diff (or an equivalent manifest-described file bundle). It changes only the installed files needed for native subagents. Never select a patch by a broad version prefix.

### Patched FreeHand runtime

Add a standard-library-only `SubagentManager` under `src/freehand/runtime/`. It owns the agent tree, depth and concurrency accounting, child process lifecycle, per-agent status, message mailboxes, and result collection. Keep tool schemas and dispatch in `runtime/agent.py`; delegate lifecycle and filesystem work to the manager.

Each child runs FreeHand in a separate process with its own session directory under the normal FreeHand sessions home. The child receives a copy of the parent's resolved config, the selected task context, and the selected workdir. The manager stores parent/child IDs, depth, role, status, process ID, and result metadata in session-local state. Messages use a mailbox rather than concurrent edits to `transcript.json`.

The root's wait operation is interruptible. It polls child state and the root's incoming user messages; on a new user message it returns control to the root model while leaving children running. This is required for status questions and task changes during parallel work.

### Agent definitions and settings

Read agent files from:

- `~/.freehand/agents/<name>.md`
- `<workdir>/.freehand/agents/<name>.md`

Use Markdown with YAML front matter for `name`, `description`, `model`, `reasoning_effort`, and per-agent concurrency. The Markdown body supplies the agent's instructions. For an identical name in both locations, the proposed rule is project-local first, then global. If an agent file sets a field, that value is locked and wins over the corresponding `spawn` value. Otherwise, explicit spawn values win over global defaults; model and reasoning effort fall back to the parent's resolved values.

Store global orchestration defaults in `~/.freehand/config.json` under `subagents`: `max_depth: 1` and `max_concurrent: 3`. Per-agent concurrency is a subtree override and may raise the effective active-agent budget above the global default. Depth counts the root as level zero; depth `1` permits direct children but no grandchildren.

### CLI interaction

Add `/subagents` to the terminal command menu. It lists active and completed child threads with status and task name, and permits opening a child thread for inspection. Keep user steering on the root thread: status requests and task changes enter the root context. The root decides which child receives a follow-up or stop request.

No web, desktop, ACP, or non-interactive CLI UI is included in the first release. Child agents still use the same provider/runtime capabilities as their parent; model and reasoning effort can be changed through role or spawn configuration.

## Patch application flow

1. Confirm Ubuntu and resolve the official `uv tool` FreeHand installation.
2. Read and cross-check the installed CLI/package/runtime version.
3. Fetch the public manifest from `evgenyigumnov/freehand-subagents-patch` and select the exact `0.1.5` artifact.
4. Verify the original-file checksums and detect an already-applied patch.
5. Back up each target file under the FreeHand home directory.
6. Apply into a temporary staging directory, verify patched checksums, then atomically replace target files.
7. On any failure, restore all backups and report the failed step. Re-running on the same patched version reports success without applying twice.

FreeHand upgrades replace the installed package files. Users rerun this patcher after upgrading; unsupported versions are rejected before writes.

## Tradeoffs and limits

- Separate child processes provide distinct model context and a clear stop boundary, but incur more token use and process overhead.
- Shared working directories are the default, matching the user's choice. Independent writers can overwrite each other's changes; the orchestrator should assign disjoint edits or serialize conflicting work.
- Only Ubuntu, the official uv-tool installation, and FreeHand `0.1.5` are in the initial support matrix.
- The patch changes an installed package in place. Checksums, backups, atomic replacement, idempotency, and an explicit restore path limit damage from stale or partial patches.
- Agent Markdown front matter, project-over-global file precedence, and the exact mechanics for switching to a child thread are proposed implementation details; they are not features verified in current FreeHand.
