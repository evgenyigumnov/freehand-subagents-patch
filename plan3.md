# Plan 3: Separate the MCP adapter from the tmux supervisor

> **Archived plan:** this records a completed MCP lifecycle change and refers to older patch payloads only as out-of-scope history. The current project supports only the standalone MCP server; use [README](README.md) and [docs/mcp.md](docs/mcp.md) for current setup.

**Status:** implementation and final verification complete; all 6 stages complete.
**Research checked:** 2026-12-14.
**Scope:** this repository only. Do not modify the separate test project, temporary FreeHand checkouts, or the upstream FreeHand installation.

## Goal

Replace the current lifecycle coupling between the stdio MCP process and its child-agent supervisor.

- Keep `freehand-subagents-mcp` as a short-lived stdio adapter. It handles MCP initialization, ping, and tool discovery itself, then forwards `tools/call` requests to the supervisor over a local Unix domain socket.
- Run the process-owning supervisor as a separate daemon in a detached tmux session. The daemon owns `AgentSupervisor`, child process groups, and the shared state ledger. Closing an MCP pipe or FreeHand's persistent MCP proxy must not stop active child agents.
- Keep one daemon per resolved `FREEHAND_SESSION` so each daemon can continue using that session's own config, workdir, model settings, and depth. Root and nested daemons continue to use the same root-tree ledger and enforce the existing tree-wide limits.
- Keep the daemon while it owns active work. After a configurable idle grace period with no active work, shut it down cleanly so the tmux session and, when empty, the dedicated tmux server can exit.

The MCP tool names and argument/result contracts remain unchanged. The existing `/subagents` and async shell-steering patch payloads are outside this change.

## Research findings

### Verified repository facts

- `server/protocol.py::main()` currently constructs `AgentSupervisor` in the stdio process and calls `supervisor.shutdown()` when stdin closes. This is the direct coupling to remove.
- `server/supervisor.py::AgentSupervisor` resolves the current session and root session, stores state under `$FREEHAND_HOME/subagents/<tree-key>/state.json`, and records process-group and owner-PID metadata. Nested sessions share the root ledger. A root supervisor shutdown stops active work in its tree; a nested supervisor is scoped to its own session.
- The supervisor currently starts a keepalive thread that calls `freehand mcp call ... list_agents`. `README.md`, `ARCHITECTURE.md`, the MCP tool description, and `test_active_agent_keeps_persistent_mcp_proxy_alive` document or test that workaround.
- `tests/test_server_protocol.py::start_server()` starts the stdio module directly. Existing shutdown and nested-tree tests cover process-group cleanup and shared-ledger behavior; they need to be adapted to distinguish adapter EOF from supervisor shutdown.
- `pyproject.toml` already exposes `freehand-subagents-mcp` as the protocol entry point. The package has no runtime dependencies.

### Verified external behavior

- The pinned FreeHand `v0.1.5` implementation starts its persistent MCP proxy on demand and shuts the stdio server down after idle time. Its server close path closes stdin and then terminates the direct MCP process if needed. That makes a supervisor owned by the stdio process vulnerable to proxy lifecycle. See [the pinned FreeHand MCP implementation](https://github.com/microsoft/FreeHand/blob/50ffa8842478ff61982d1b2b543fe8486412566c/src/freehand/mcp.py).
- tmux separates clients from its server-managed sessions; detached sessions can continue after the client disconnects. The tmux server is still a host process and does not survive a host reboot. See the [tmux Getting Started guide](https://github.com/tmux/tmux/wiki/Getting-Started) and [tmux(1)](https://man7.org/linux/man-pages/man1/tmux.1.html).
- The host checked for this plan has tmux 3.6 and an existing default-server session named `my`. The implementation and E2E tests must use a dedicated tmux server namespace and must not operate on that default session.

### Design inference and decision

A dedicated tmux server keeps the supervisor independent from both the MCP pipe and FreeHand's persistent proxy. A per-FreeHand-session daemon preserves the current supervisor's session-specific configuration, while the existing shared ledger preserves root/nested concurrency and shutdown semantics. The root tree owner ID must become durable across daemon restarts; generating a new ID at each root daemon startup could split a still-live nested tree into different ownership scopes.

## Acceptance criteria

1. `initialize`, `ping`, and `tools/list` work in the stdio adapter without starting a supervisor. Each `tools/call` starts or connects to the correct per-session daemon and forwards one bounded RPC request. Concurrent requests are supported so a bounded `wait_agent` call does not prevent another adapter from calling `stop_agent` or `list_agents`.
2. Closing the adapter's stdin, terminating its process, or allowing FreeHand's persistent MCP proxy to idle out does not stop a running child. A later adapter process can call `list_agents`, `wait_agent`, `send_message`, or `stop_agent` against the same daemon.
3. Each resolved FreeHand session has at most one supervisor daemon, protected by an inter-process startup lock. Root and nested-session daemons use distinct tmux sessions but the same root-tree ledger and stable tree owner ID.
4. The root daemon remains available while any active child in its tree needs supervision. A nested daemon remains available while it owns active work. After no work remains for the configured idle grace (default: 60 seconds, configurable with `FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S`), the daemon runs normal cleanup and exits.
5. A graceful daemon stop, including `SIGTERM`, `SIGINT`, or `SIGHUP` from a killed tmux session, terminates its owned process groups and records terminal statuses. Startup after a daemon crash reaps recorded groups whose owner PID/start time is no longer alive. Recovery after host reboot is best-effort and must not be described as guaranteed survival.
6. IPC uses a private Unix socket below `FREEHAND_HOME`, with private directory/socket permissions, bounded JSON-line sizes, request timeouts, health checks, and safe stale-socket handling. Invalid or unavailable IPC returns a useful MCP tool error.
7. Provider credentials and the rest of the caller environment do not appear in tmux command arguments, pane commands, or logs. If a temporary bootstrap file is used, it is created with mode `0600` in a `0700` directory and removed once the daemon has loaded it.
8. The service uses a dedicated tmux server namespace, never the default tmux server. Tests run under an isolated `TMUX_TMPDIR`/`-L` namespace and never attach to or kill the user's `my` session.
9. The 60-second keepalive mechanism, setting, test, and related MCP tool-description text are removed. Registration documentation no longer requires `--persistent`; existing `--persistent` registrations remain usable but are unnecessary for supervisor lifetime.
10. Migration instructions explain how to drain active agents and restart the old persistent proxy before switching versions. Old in-memory proxy processes must not be treated as if they were the new daemon or allowed to supervise the same tree concurrently.

## Proposed design details

### Process boundaries and request flow

```mermaid
flowchart LR
    F[FreeHand MCP client or persistent proxy] -->|stdio JSON-RPC| A[Short-lived MCP adapter]
    A -->|private Unix socket| D[Per-session supervisor daemon]
    D --> S[AgentSupervisor]
    S -->|owned process groups| C[Child FreeHand sessions]
    T[Dedicated detached tmux server] -. hosts .-> D
```

- The adapter retains the MCP protocol surface and tool schemas. `tools/call` is validated locally, converted to a versioned IPC request, and the supervisor result is wrapped in the existing MCP response shape.
- A new `tmux_service.py` module resolves a service key from the canonical current-session path, takes a file lock, health-checks the socket, and starts the daemon with `tmux -L <dedicated-name> new-session -d ...` only when needed. Use a short hash-derived tmux session name. Do not use `send-keys`, pane scraping, or the user's default tmux server for RPC.
- The daemon binds a Unix socket and dispatches validated requests to one `AgentSupervisor` through a bounded worker pool. It handles idle monitoring and signals independently of the adapter. The MCP client timeout must allow the existing bounded `wait_agent` call plus IPC overhead.
- Persist the root `tree_owner_id` in the root ledger (or adjacent locked tree metadata), initializing it atomically under the existing file lock and migrating it from consistent existing records when present. Root and nested daemons must read the same value. Keep per-session socket/daemon identity separate from root-tree state identity.
- Keep the root daemon alive while there is active work anywhere in its tree, and keep a nested daemon alive while there is active work owned by its current session. A background idle monitor checks the shared ledger. After the idle grace expires with no owned active records, invoke `AgentSupervisor.shutdown()` and exit.
- Treat the daemon's shutdown as the ownership boundary. EOF in `protocol.py` closes only the adapter. Supervisor `SIGTERM`, `SIGINT`, and `SIGHUP` trigger orderly child cleanup; uncatchable termination is handled by the existing PID/start-time recovery on next service startup.

### Bootstrap, IPC, and filesystem safety

- Create service and socket directories below the selected `FREEHAND_HOME` with mode `0700`; create the socket with mode `0600`. Check Unix socket path length and either use a short private runtime path or return a clear configuration error.
- The tmux server may have been started by another shell and cannot be assumed to have the MCP caller's environment. Pass the daemon a private bootstrap-file path, not environment values or secrets in tmux arguments. Store the environment needed by the supervisor in a temporary JSON file with mode `0600`, load it before constructing `AgentSupervisor`, then remove it. Do not write bootstrap contents to stderr or logs.
- Serialize startup per session with `fcntl`; while holding the lock, probe the existing service, validate its identity/health, and remove a stale socket only after confirming the old daemon is gone. Bound startup wait and report failures through the adapter.
- Use one request per socket connection with a versioned JSON-line envelope, a maximum message size, and finite read/write timeouts. Reject malformed, oversized, or unknown requests. Socket permissions and parent-directory permissions are the local access boundary.
- Handle `SIGTERM`, `SIGINT`, and `SIGHUP` in the daemon. Do not promise survival of machine reboot, user/container teardown, or `SIGKILL`; document that next startup performs stale-process recovery when the host still has the recorded processes.

## Planned files

- **Planned new:** `src/freehand_subagent_patch/server/ipc.py` — bounded Unix-socket client/server framing, request dispatch, and IPC errors.
- **Planned new:** `src/freehand_subagent_patch/server/tmux_service.py` — service paths, locks, health checks, detached tmux startup, and bounded readiness wait.
- **Planned new:** `src/freehand_subagent_patch/server/supervisor_daemon.py` — bootstrap loading, `AgentSupervisor` construction, IPC accept loop, idle grace, and signal-driven shutdown.
- `src/freehand_subagent_patch/server/protocol.py` — keep MCP framing and schemas; forward calls over IPC; remove supervisor construction and shutdown from the adapter.
- `src/freehand_subagent_patch/server/supervisor.py` — remove MCP keepalive code; expose/check owned active work; persist stable tree owner identity; preserve root/nested cleanup and stale-process recovery.
- **Planned new:** `tests/test_server_ipc.py` — RPC framing, validation, size/time limits, permissions, and stale-socket behavior.
- **Planned new:** `tests/test_server_tmux_lifecycle.py` — isolated tmux startup, one-daemon locking, adapter disconnect/reconnect, idle exit, graceful tmux-session shutdown, and stale-daemon recovery.
- `tests/test_server_protocol.py` — replace the keepalive and adapter-EOF ownership expectations with adapter/supervisor separation scenarios.
- `tests/test_server_settings.py` — preserve settings, nested ownership, shared limits, and root shutdown behavior across separate tmux daemons.
- `README.md` and `ARCHITECTURE.md` — document tmux prerequisite, process ownership, registration without `--persistent`, environment handling, idle shutdown, recovery, migration, and host/reboot limits.

No new Python runtime dependency is planned. tmux becomes an OS-level runtime prerequisite for `freehand-subagents-mcp`; missing tmux must produce a clear startup error.

## Implementation steps

1. **Add failing lifecycle and IPC scenarios first.**

   **Files:** Planned new `tests/test_server_ipc.py`, planned new `tests/test_server_tmux_lifecycle.py`, and targeted updates to `tests/test_server_protocol.py` / `tests/test_server_settings.py`.

   **Action:** Build test helpers around a unique `TMUX_TMPDIR` and a dedicated `tmux -L` server. Add E2E scenarios proving that an active fake child survives adapter EOF and can be controlled by a fresh adapter; a blocked `wait_agent` request does not block a concurrent `stop_agent`; root/nested daemons share tree limits and cleanup; one session does not start duplicate daemons; idle expiry removes its manager; and the default tmux server is never selected. Assert the current implementation fails for the expected reason: adapter EOF currently calls supervisor shutdown and the IPC/tmux service does not exist. Keep API/model calls fake and offline.

   **Validation:** Run the focused command and record the expected red failures before implementation: `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_tmux_lifecycle.py tests/test_server_protocol.py tests/test_server_settings.py`. Tests must create and tear down only their isolated tmux namespace.

   **Result (2026-12-14):** Added `tests/test_server_ipc.py`, the isolated tmux fixture in `tests/test_server_tmux_lifecycle.py`, and the adapter EOF/reconnect scenario in `tests/test_server_protocol.py`. The fixture uses a unique `TMUX_TMPDIR`; its tmux wrapper rejects calls without `-L` and rejects `default`/`my`. Verified RED with the command above: **2 failed, 31 passed** (10.45s). The IPC scenario failed because no socket was created; the EOF scenario failed because the active fake child was stopped. `git diff --check` passed. No production code was changed.

2. **Implement and test the local IPC contract.**

   **Files:** Planned new `src/freehand_subagent_patch/server/ipc.py` and `tests/test_server_ipc.py`.

   **Action:** Add the versioned one-request-per-connection JSON-line protocol, strict message bounds, finite timeouts, dispatch to the existing supervisor operations, and conversion of supervisor errors into structured IPC responses. Create private socket directories, set/check permissions, and handle stale sockets only while holding the service lock.

   **Validation:** Re-run `tests/test_server_ipc.py`; cover valid tool calls, malformed JSON, unknown methods/tools, oversized requests, timeout/disconnect, concurrent requests, permission checks, and stale socket refusal/recovery. Run `git diff --check`.

   **Result (2026-12-14):** Added `server/ipc.py` and contract tests in `tests/test_server_ipc.py`. The tests cover valid tool/health calls, malformed JSON, unknown version/method/tool, size bounds, timeout/disconnect, concurrent wait/stop, private permissions, stale-socket refusal/recovery, and overlong socket paths. RED before implementation: import collection failed because `server.ipc` did not exist (exit 2). GREEN after implementation: `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py` — **13 passed** (1.31s). `python3 -m compileall -q src/freehand_subagent_patch/server/ipc.py`, `git diff --check`, and a whitespace scan passed. The daemon-start E2E scenario remains pending stages 3–4.

3. **Add the tmux-hosted supervisor daemon and stable tree identity.**

   **Files:** Planned new `src/freehand_subagent_patch/server/tmux_service.py`, planned new `src/freehand_subagent_patch/server/supervisor_daemon.py`, `src/freehand_subagent_patch/server/supervisor.py`, and `tests/test_server_tmux_lifecycle.py` / `tests/test_server_settings.py`.

   **Action:** Start one daemon per canonical FreeHand session in a dedicated tmux server namespace. Serialize startup with `fcntl`, health-check before reuse, load and remove a private mode-`0600` environment bootstrap file, and never put secret values in tmux arguments or output. Implement signal-aware daemon shutdown and a configurable idle grace (proposed default 60 seconds). Persist one stable tree owner ID per root ledger so root and nested daemons share ownership across restarts. Preserve root-wide shutdown, nested-session scoping, concurrency limits, and PID/start-time recovery.

   **Validation:** Run isolated tmux lifecycle and settings tests. Verify adapter-side startup is bounded, repeated concurrent startup produces one daemon, client disconnection leaves the daemon alive, concurrent tool calls do not block cleanup, idle expiry cleans up, killing a tmux session triggers group cleanup, nested children are stopped by root shutdown, and daemon restart reaps only stale owner groups. Confirm the user's default tmux server/session is not read, modified, attached to, or killed.

   **Result (2026-12-14):** Added `tmux_service.py` and `supervisor_daemon.py`; updated `AgentSupervisor` to persist and migrate one root-ledger `tree_owner_id`, reject conflicting legacy IDs before writing, and expose owned-active-work checks. Startup uses a per-session `fcntl` lock, a dedicated `tmux -L freehand-subagents-supervisor` server, bounded readiness/health checks, a private bootstrap, and a 60-second default idle grace. Signals trigger normal supervisor cleanup; dead-owner groups are recovered on restart. The service keeps caller credentials and `TMUX` out of tmux's environment and command arguments. Selected and enforced minimum tmux version: **2.6**; the [tmux 2.6 manual](https://github.com/tmux/tmux/blob/2.6/tmux.1) documents the required `-L` namespace and detached `new-session` behavior. The host version is 3.6.

   TDD RED before implementation: this command completed with **6 failed** (exit 1) for the expected missing service, unstable/missing owner metadata, and stale nested owner ID:

   ```bash
   PYTHONPATH=src python3 -m pytest -q \
     tests/test_server_tmux_lifecycle.py::test_service_starts_detached_daemon_with_private_bootstrap \
     tests/test_server_tmux_lifecycle.py::test_service_reuses_daemon_and_idle_restart_keeps_tree_owner_id \
     tests/test_server_settings.py::test_root_tree_owner_id_is_persisted_and_reused \
     tests/test_server_settings.py::test_tree_owner_id_migrates_from_consistent_legacy_records \
     tests/test_server_settings.py::test_tree_owner_migration_rejects_conflicting_legacy_ids_before_write \
     tests/test_server_settings.py::test_nested_supervisor_uses_root_ledger_tree_owner_id
   ```

   GREEN: `PYTHONPATH=src python3 -m pytest -q tests/test_server_tmux_lifecycle.py -k 'not tools_call' tests/test_server_settings.py` — **24 passed, 1 deselected** (6.52s); the deselected `tools/call` integration scenario awaits stage 4. Follow-up coverage for true inter-process startup locking and killing the whole dedicated tmux server: `PYTHONPATH=src python3 -m pytest -q tests/test_server_tmux_lifecycle.py::test_interprocess_service_startup_lock_creates_only_one_daemon tests/test_server_tmux_lifecycle.py::test_killing_dedicated_tmux_server_cleans_active_children_without_default_server_calls` — **2 passed** (0.95s). `python3 -m compileall -q src/freehand_subagent_patch/server`, `git diff --check`, and a whitespace scan passed. All tmux E2E cases used an isolated `TMUX_TMPDIR` and explicit `-L`; no default namespace was used.

4. **Turn the stdio process into a stateless adapter and remove keepalive.**

   **Files:** `src/freehand_subagent_patch/server/protocol.py`, `src/freehand_subagent_patch/server/supervisor.py`, `tests/test_server_protocol.py`, and `tests/test_server_settings.py`. Documentation updates are handled in stage 5.

   **Action:** Keep initialize, ping, and tools/list local. Route validated tools/call through `tmux_service` and IPC. On stdin EOF or adapter signal, close the IPC connection and exit without calling supervisor shutdown. Remove `DEFAULT_KEEPALIVE_INTERVAL_S`, keepalive thread/process invocation, related environment settings, and stale tool-description wording. Retain the existing MCP tool schemas and result shape.

   **Validation:** Run the focused protocol, IPC, tmux lifecycle, and settings tests. Specifically prove that closing an adapter leaves an active child alive, a new adapter can find and stop it, explicit daemon shutdown stops it, and no `freehand mcp call ... list_agents` keepalive is emitted.

   **Result (2026-12-14):** Made the stdio process stateless: `initialize`, `ping`, and `tools/list` work without `FREEHAND_SESSION` or daemon startup; `tools/call` validates locally, then forwards through `tmux_service`/IPC with useful startup and IPC errors. Adapter EOF and signals no longer shut down child processes. Removed the keepalive thread, settings, invocation, and tool-description text; updated protocol/settings lifecycle tests.

   TDD RED: the three new adapter lifecycle/routing scenarios failed for the expected reasons (adapter closed without a session, no service socket was created, and EOF stopped the active child): **3 failed** (0.78s).

   GREEN: `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_tmux_lifecycle.py tests/test_server_protocol.py tests/test_server_settings.py` — **64 passed** (24.12s; independently rerun). `python3 -m compileall -q src/freehand_subagent_patch/server tests/test_server_protocol.py tests/test_server_settings.py` and `git diff --check` passed. A targeted `rg` check found no remaining keepalive references in `protocol.py`, `supervisor.py`, or the protocol/settings tests. No commits were made.

5. **Document installation, migration, and operational limits.**

   **Files:** `README.md` and `ARCHITECTURE.md`.

   **Action:** Change the recommended registration to omit `--persistent`; explain that keeping it is optional and unrelated to supervisor lifetime. Document tmux as a prerequisite, per-session daemon and root-tree ownership, the 60-second default idle grace and `FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S`, private IPC/bootstrap behavior, graceful shutdown, restart recovery, and that tmux does not survive host reboot or uncatchable termination. Provide a migration sequence: stop spawning work with the old version, wait for or explicitly stop active children, stop/restart the old persistent FreeHand MCP proxy so its in-memory old server is gone, install the new package, and then register/use the stateless adapter. Do not claim existing in-memory proxies transfer child ownership.

   **Validation:** Check every command and setting against implementation and tests. Verify documentation no longer describes the keepalive as required and clearly distinguishes MCP adapter lifetime from supervisor daemon lifetime.

   **Result (2026-12-14):** Updated `README.md` and `ARCHITECTURE.md` with the stateless adapter and tmux daemon model, tmux 2.6 prerequisite, per-session daemons and shared root ledger, 60-second default idle grace and its setting, private IPC/bootstrap, graceful shutdown, best-effort stale recovery, reboot/`SIGKILL` limits, registration without `--persistent`, and a migration sequence that drains old work and stops the old persistent proxy before switching versions. The docs do not claim that an old in-memory proxy transfers ownership. All current registration examples omit `--persistent`; there are no keepalive references in either document. `git diff --check -- README.md ARCHITECTURE.md` passed. No commits were made.

6. **Run final verification and review the complete change.**

   **Files:** All implementation and test files above.

   **Action:** Run focused tests first, then the full repository suite. Inspect the final diff for unintended changes, especially upstream patch payloads, optional patch behavior, the user's tmux namespace, and changes outside this repository.

   **Validation:** Run `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_tmux_lifecycle.py tests/test_server_protocol.py tests/test_server_settings.py`; then `PYTHONPATH=src python3 -m pytest -q`; then `python3 -m compileall -q src/freehand_subagent_patch`; and `git diff --check`. E2E cases must run under their isolated tmux namespace. Record exact outcomes and any platform-dependent skips.

   **Result (2026-12-14):** Final verification found no regressions or out-of-scope tracked changes. Focused suite — **64 passed** (23.29s); full suite — **96 passed** (34.04s); no skips. `python3 -m compileall -q src/freehand_subagent_patch` and `git diff --check` both exited 0. E2E cases used the unique `TMUX_TMPDIR` and explicit `-L` namespace enforced by the fixtures. Patch payloads were unchanged. Pre-existing untracked build artifacts (`build/`, `uv.lock`, egg-info, and pycache) were preserved. No commits were made.

## Implementation checks resolved

- tmux minimum 2.6 is enforced; command behavior is documented by the pinned manual and lifecycle cleanup was exercised on host tmux 3.6.
- Socket paths use a short hashed service directory below `FREEHAND_HOME`; paths at or above Linux's 108-byte `sun_path` limit fail with a clear error.
- Legacy migration adopts one consistent recorded tree owner and rejects conflicting IDs before any ledger write.
- Both `kill-session` and `kill-server` cleanup, plus SIGKILL restart recovery, have isolated E2E coverage.
