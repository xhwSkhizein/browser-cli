# AGENTS.md

## Project Mission

Browser CLI is a `CLI-first`, `Agent-first` browser tool for AI agents. The
repository has three durable surfaces:

- `browser-cli read` for one-shot rendered HTML or snapshot capture
- daemon-backed browser actions for persistent interactive control
- `task.py + task.meta.json + automation.toml` for reusable packaged automation
- Automation Publish Layer is a persistent local automation service with a Web
  UI primary control surface.

The job of this file is to help an agent answer: what is the contract, where is
the implementation, and where should a change land first.

## System Snapshot

- Primary interface is CLI.
- Primary implementation language is Python.
- Repository development is uv-only.
- Repository dependency resolution is pinned through `uv.lock`.
- Repository local Python selection is pinned through `.python-version`.
- Published package name is `browser-control-and-automation-cli`; the installed CLI command remains `browser-cli`.
- Published distributions must not include PEP 440 local version identifiers; `setuptools-scm` local suffixes are stripped so PyPI accepts non-tagged builds.
- `read` stays intentionally small: one URL positional plus `--snapshot`, `--scroll-bottom`, `--json`, and `--async`; async read creates daemon-memory runs for polling.
- Managed profile mode is the default browser backend.
- Managed profile mode uses Browser CLI's dedicated Chrome data root at `~/.browser-cli/default-profile`.
- `BROWSER_CLI_HOME` relocates that managed profile to `<runtime-home>/default-profile` as well as sockets and artifacts; independent runtimes must not share the default profile accidentally.
- Extension mode is the preferred real-Chrome backend when the Browser CLI extension is connected and healthy.
- Extension workspaces reuse an existing normal Chrome window and label owned tabs with a native Browser CLI tab group; create a window only when none is available. Group membership never grants tab ownership, and workspace close/rebuild must remove only owned tabs, including tabs moved to other windows.
- Extension reload/rebuild must rediscover and reuse the open green Browser CLI group; consolidate same-window duplicates without closing or adopting their pages. Ungroup only owned tabs before removing them so repeated reads/teardown do not accumulate saved-group entries. Closed saved groups are not exposed by the Chrome extension API.
- Extension tabs open in the background, fallback windows are unfocused, and adding tabs preserves an existing group's collapsed state. Agent target selection (including driver rebinding) must not activate Chrome tabs or call Playwright bring_to_front; only an explicit foreground operation may do so.
- One-shot read tabs skip eager debugger/network attachment because they close before exposing interactive commands. Interactive tabs retain network observation from the first navigation; never detach live sessions at command boundaries or lose viewport, trace, video, or network-history state. Failed opens must close their owned tab, and late screencast acknowledgements must never reattach after teardown.
- Extension `eval`, snapshot and DOM helpers evaluate through `debugger.js::evaluateExpression` in the page world. MAIN-world `scripting.executeScript` plus `eval` can silently return no result on CSP-protected sites such as x.com; use one CDP evaluation, preserve async results and exceptions, and never replay failed scripts. One-shot reads may attach lazily for DOM extraction without enabling network history.
- Extension low-level mouse, keyboard and typing commands use `native_input.js` and the existing CDP connection. Synthetic DOM events do not provide browser focus or keyboard default actions. Preserve command arguments and compact result shapes; modifiers and mouse position are per tab and reset on removal/detach. Keyboard data and macOS editing commands come from the pinned Playwright tables (see `third_party/playwright`). Do not activate tabs, add automatic snapshots, or replay input on protocol failure. `node node/smoke-input.mjs OUTPUT.json 3` compares real x.com input effects and actual wire byte counts; setup/observation traffic is separate from measured input commands and model tokens remain unmeasured.
- Extension `fill` resolves the same visible role, name, frame and occurrence used by its snapshot. Contenteditable replacements use a native edit after selecting the original control contents. Plain form controls use their prototype value setter and input events. Pass text byte-for-byte through the daemon, including the empty string. Enter requires the original focused target, and focus emulation is restored without replay.
- Native input in a background extension tab needs temporary `Emulation.setFocusEmulationEnabled` around each input command. Restore it in `finally` without reattaching a detached debugger; preserve the primary input error if cleanup also fails. Browser tab selection stays unchanged, and post-command visibility must remain hidden in the live acceptance. Reset React-controlled inputs in the acceptance fixture through the native value setter plus an input event; assigning `.value` alone leaves stale application state and creates false failures across samples.
- Background extension video may receive no CDP screencast frames until Chrome composites the hidden page. `debugger.js::startScreencastRendering` requests one-pixel surface captures at the recording cadence without activation or viewport changes; stop/remove/detach must stop and drain that loop without reattaching. Validate actual decoded video frames, not merely the existence of a WebM file.
- `browser-cli status` is the first-line lifecycle diagnosis command.
- `browser-cli status --json` is the stable agent-facing runtime status surface.
- `status --json` classifies runtime health; `doctor --json` classifies environment health. Both expose separate `health` entries for service, extension, configuration, managed profile, and output directory. Filesystem probes describe the caller's permissions and must not override daemon-owned presentation.
- `doctor --json` includes a read-only live runtime check from daemon-owned presentation. Extension `runtime_health` must reflect a bounded browser API probe; a WebSocket handshake or cached workspace binding must never hide probe failure.
- The extension checks core Chrome APIs before browser actions and while idle. Unusable contexts trigger at most one automatic extension reload per five minutes, persisted across reloads; in-flight actions and recordings block reload, and failed actions are never replayed. Concurrent startup/reconnect events share one connection attempt, and obsolete socket callbacks cannot change the active connection.
- Extension workspace ownership survives service-worker and extension reloads in versioned `chrome.storage.local` records. Restore window/tab/page mappings before handshake or actions; verify live Chrome debugger target IDs as well as each tab's recorded window membership so recycled numeric IDs or user-added tabs never acquire ownership. Version 2 bindings retain moved tabs, group identity and bootstrap tabs, and migrate version 1 records. Explicit close, removal and tab-attachment events must persist cleanup in order.
- A confirmed Chrome tab removal remains a successful close if subsequent binding persistence fails; retain the cleanup error in extension `lastError` and let live target validation prune stale storage. Optional status collection must not prevent the popup's explicit extension reload or delay its acknowledgement past the restart.
- `browser-cli batch` executes ordered actions with compact result modes. An explicit `context` creates a disposable context in the daemon-managed Chrome, with fixed viewport, DPR, CSS zoom, locale, timezone, and fonts (with CSP bypass for injected styles); it closes on success, failure, or server-task cancellation. Client timeout or disconnect leaves the batch running until completion and cleanup, without replay. Batches wait for shared commands, including background async reads, and exclude browser actions until completion; runtime status, run polling, and cancellation remain observable. Ordinary parallel actions retain immediate busy-tab errors.
- Screenshot CDP sessions live until their page closes: detaching after capture clears Chrome emulation, including Playwright viewport/DPR. Inspect `browser/service.py::_capture_sessions` if capture unexpectedly changes page geometry.
- Extension resize or controlled capture fails at non-100% Chrome zoom -> CDP metrics use device-independent units while page geometry uses CSS pixels -> inspect `browser-cli-extension/src/debugger.js::viewportMetrics`; compensate using `chrome.tabs.getZoom`, preserve page DPR, and wait for geometry to settle without changing user zoom settings.
- Extension clip dimensions lose pixels at fractional Chrome zoom -> CDP rounds fractional DIP capture bounds -> inspect `debugger.js::cropCapture`; capture an enclosing integer region as PNG, then crop at the requested output density before PNG/JPEG encoding. The live extension smoke also checks crop pixel colors, not only image headers.
- Rectangle screenshot changes colors -> Chrome can omit the display ICC profile from the rectangle image -> inspect `debugger.js::preserveCaptureColorProfile`; restore metadata from an un-clipped capture before DOM image decoding in `src/offscreen_image.js`. Share the existing offscreen document transport with video via `src/offscreen_client.js` and retain color comparisons against the full screenshot in the live smoke.
- Linux screenshot leaves a scrollbar-width geometry change -> Chromium beyond-viewport capture can permanently suppress classic scrollbars; waiting or toggling the CDP scrollbar state does not reliably restore browser preferences -> inspect `browser/service.py::screenshot` and `browser/raster.py`; use painted viewport tiles for regions beyond the visible viewport, preserve ICC while composing with Pillow, and restore scroll in the outer finally block. Keep bottom-pixel assertions: merely disabling beyond-viewport on a large clip returns blank unpainted content despite correct image dimensions.
- Screenshots return actual image dimensions and capture geometry. Full-page/rectangle capture must not resize the page; explicit temporary viewports restore viewport and scroll in `finally`. All captures check viewport, client (scrollbar) size, DPR and scroll restoration. Full-page captures also require unchanged document extents. Viewport/clip captures allow extent changes outside the captured coverage; `capture.changed_fields` and `meta.geometry` report observed changes.
- Extension viewport screenshots must use `captureBeyondViewport: false` when the requested region is already visible; enabling it unnecessarily can reflow virtualized pages such as x.com by a few pixels and fail geometry validation. Keep before/after geometry and the cropped pixel checks.
- The extension's optional `screenshot-controls` capability gates controlled captures; stale extensions must fail before capture instead of ignoring parameters.
- The packaged Node.js client lives under `browser_cli.task_runtime/node`; `browser-cli paths --json` exposes `node_client` and `socket_path`. It uses the same daemon action protocol and agent scoping as Python, never a second runtime. Every Node request checks daemon `runtime_version` before browser work; mismatch returns `DAEMON_INCOMPATIBLE` with upgrade/reload guidance. The packaged `package.json` runtime version must match `daemon/transport.py`, enforced by the product guard.
- Node `runtime-status` requests carrying `chrome_environment` must reach the daemon. Only plain status reads (with no arguments besides `warmup: false`) may reuse the compatibility probe; dropping configuration can make a test launch desktop Chrome instead of its selected shell.
- `browser-cli reload` is the runtime reset command; page reload remains public as `browser-cli page-reload`.
- `reload --json` returns a daemon restart receipt with bounded stop/start/status stages. Extension availability is part of the returned status and can change as Chrome reconnects. Text progress goes to stderr. `status --json` includes `versions` for the CLI entrypoint, daemon version provenance, and live extension handshake/capabilities.
- `navigate URL` targets the caller's active owned tab and keeps its ID. A dispatched navigation invalidates that page's snapshot. `NAVIGATION_FAILED` carries the browser reason, requested and landed URLs, and whether the page remains in `meta.navigation`. A failed new-page navigation closes its owned tab. Ordinary HTTP error pages remain inspectable. The extension observes its owned top frame through `webNavigation` and keeps one-shot reads free of eager debugger attachment.
- `browser-cli workspace rebuild --json` is the precise non-interactive extension workspace binding repair command.
- `browser-cli recover --json` is the broader agent recovery command and may reload before rebuilding workspace binding.
- `browser-cli read --async --json` creates a daemon-memory read run; `run-status`, `run-logs`, and `run-cancel` operate on that run id until daemon restart.
- `runtime-status` includes a daemon-owned `presentation` snapshot; `browser-cli status` and the extension popup must render that shared state rather than inventing their own classifier.
- Extension listener endpoint is configured by `BROWSER_CLI_EXTENSION_HOST` and `BROWSER_CLI_EXTENSION_PORT` and is reported by status/run-info/doctor.
- `v1` targets stable Google Chrome first and should not silently swap browser families.
- `v2` uses one daemon-managed browser instance.
- `v2` command output is JSON-first.
- All CLI errors, including argument errors, return `ok/data/meta` JSON on stdout with `error_code` and `error_message`; successful content-first output and help retain their formats.
- Browser actions accept `--json` and client-side `--output`. `eval` and `eval-on` also accept `--file PATH` (`-` reads stdin). JSON exports atomically save the complete `data.result` for eval actions or `data` for other actions, returning only file metadata; transport limits still apply.
- Batch step failures exit 75 in the CLI while preserving protocol-level `ok` and step-level `data.success`. Python and Node high-level `batch()` raise `BATCH_FAILED` with partial results in the exception payload; raw `invoke`/`request` callers inspect step success themselves.
- One-off browser tasks do not require task metadata or publication. Start with `status --json`, keep one stable `X_AGENT_ID`, serialize dependent same-tab actions, and save full results before returning compact summaries.
- Successful `open`, `new-tab`, and `search` return `meta.tab_cleanup` with the new `page_ids` and a `close-tab` hint. An ordinary `batch` reports only its newly opened tabs that remain registered, even when a step fails or compact results omit the opening step. Close each task-created tab by ID with the same `X_AGENT_ID` after collecting the result. `read` and disposable batch contexts clean up their own tabs.
- Busy errors identify the same agent's blocking request and report `execution_state=not_started`. Timeout/disconnect failures remain uncertain and must never trigger automatic replay. A local export failure may report `execution_state=completed` because the browser action already ran.
- `request-status` reads the caller's active claims or explicitly tracked single-page requests during busy operations and batches. The CLI passes `--track ID`; Python `invoke` and Node `request` accept a tracking option. IDs are retained by agent in bounded daemon memory. An existing tracked ID never dispatches again while retained. Records describe browser progress and exclude arguments and results. Restart clears retained records. `daemon/request_registry.py` owns retention and phase transitions.
- Native `dialog` may respond while its owner page is busy, including during an ordinary batch. `dialog-setup --action manual` keeps a dialog pending in managed mode, and `dialog --current` requires an open dialog. This control cannot start, rebind, or rebuild a backend. Isolated batches cannot arm manual dialogs because their disposable tabs are private to the batch.
- Timeout diagnostics preserve error codes and report `meta.timeout.stage` and `timeout_seconds` when available. Extension reply limits cover explicitly requested browser waits with transport headroom. Artifact transfer has its own limit and server tracebacks stay in daemon logs.
- `network-start` returns a page- and connection-bound cursor. `network-wait --after` compares request start order and can combine `--request-json-eq` with existing filters. Old extensions must reject unsupported correlation before waiting. Finished records and pending response diagnostics are distinct. Browse actions may produce several network requests; their IDs are independent of daemon request IDs.
- `network-template export` uses a finished record ID from the caller's existing active tab and writes an atomic local JSON file. IDs are opaque and lookup uses existing bounded storage, including recently cleared capture records. Templates copy only selected query/body fields and substitute typed parameters. Export reads the record and does not send a browser request. Keep file access outside the daemon.
- `close` and `close-tab` are owner-scoped cancellation controls, observable during batches. They reserve the owned page for closing, confirm browser destruction before canceling its daemon wait, and reject late results. They still wait for global stop or workspace rebuild; cleanup never starts a browser, rebuilds workspace binding, or rebinds drivers. Failed or unconfirmed closure retains the original busy claim. A successful close reports interruption separately; earlier side effects remain unknown and are never replayed.
- Command runtime metadata is task-local in `daemon/browser_service.py`; concurrent cleanup must not overwrite another request's command or driver-transition diagnostics. Shared lifecycle counters still track all in-flight commands.
- `v2` uses `X_AGENT_ID` to isolate tab visibility and active-tab state.
- Hosts should propagate a stable, distinct `X_AGENT_ID` across the commands of each concurrent task. `tabs` and `status --json` expose `agent_scope` with the identity source, visible count, active page and reset evidence. Agent-facing `runtime-status` filters tab records and active ownership at the daemon. The extension popup uses the shared runtime health presentation.
- `v2` must not expose session concepts or global `--page` targeting flags.
- Semantic refs should follow bridgic-style reconstruction rather than DOM marker lookup.
- Optional snapshot views (`--compact`, `--scope`, repeated `--role`, `--max-lines`) reduce only the response; the daemon retains the complete snapshot and the same semantic refs. `view` reports filters, counts and truncation. Default snapshot output is unchanged. Inspect `refs/view.py` before changing observation size; do not introduce a driver-local ref system. Old daemons that omit requested view metadata are rejected by the clients without replay.
- Optional `--tree-only` omits separate ref summaries. `--max-bytes` measures compact UTF-8 JSON for the whole `data` object and trims complete lines after filtering. The response records the cause of truncation and keeps generator-owned refs. The CLI renders byte-limited observations compactly and clients verify the requested limit.
- Snapshot view filters run before truncation. Scope/role plus interactive mode captures the full structure first, then selects interactive descendants and ancestor context; a present noninteractive scope must not be reported stale. Plain `-i` and compact-only `-i` retain their representation. The generator records internal `SemanticSnapshot.line_refs` provenance; `refs/view.py` carries those identities through projection instead of reconstructing them from quoted page text, and never serializes provenance into the public payload. Python and Node clients verify acknowledged filters and truncation counts instead of accepting any `view` object.
- Ref actions verify the current page URL against the captured URL before dispatch; a changed URL returns `STALE_SNAPSHOT`, `meta.failure_kind=page_changed`, and `execution_state=not_started`. Registry rejection also reports `not_started` and the caller's last snapshot ID when known. Locator rejection on the current page signals the need to refresh. URL comparison does not prove document identity across same-URL reloads or eliminate navigation races.
- Composite execution state must include earlier effects: `fill-form` rechecks the page before Enter, and any later field/submit rejection after a successful fill remains `unknown`. If a browser action returned success and only command cleanup failed, report `completed`; cleanup of a failed action must preserve its primary error and recorded batch progress, with `meta.cleanup_failed` for a secondary cleanup failure. Cleanup failure must not replace cancellation, which retains the existing `unknown` response contract without promising complete step progress. Never repeat cleanup or replay the action to recover its result.
- Daemon-side semantic refs remain the only ref system; drivers must not fork product semantics.
- Dual-driver support must preserve one CLI/daemon JSON contract across both `playwright_driver` and `extension_driver`.
- Driver parity is enforced through an explicit driver contract. Do not reintroduce dynamic backend passthrough through `__getattr__` or similar implicit escape hatches.
- Driver rebinding may happen automatically only at safe idle points, and it must be reported as `state_reset` rather than treated as perfectly continuous state.
- Reusable browser logic belongs in `task.py` through `browser_cli.task_runtime`.
- `task.meta.json` stores structured knowledge, not transcripts.
- `automation.toml` packages and configures a task snapshot; it must not duplicate task logic.
- `browser-cli task` is the first-class local authoring UX.
- `browser-cli automation publish` creates immutable snapshots under the Browser CLI home and auto-imports them into the automation service.
- Published automation snapshot truth lives under `~/.browser-cli/automations/<automation-id>/versions/<version>/automation.toml`; current service state is a separate live view.
- If source `automation.toml` exists, `browser-cli automation publish` must preserve its supported fields in the published snapshot; generated defaults are allowed only when the source manifest is absent and must be reported explicitly.
- Do not introduce a public `browser-cli explore` surface or a second browser runtime. Exploration remains an agent activity layered on top of Browser CLI.
- The extension popup is a human-facing runtime observer and light recovery surface. Agent feedback still flows through command responses and `runtime-status`.

## Rapid Code Map

- CLI shape, command names, help text, and top-level parser wiring:
  `src/browser_cli/cli/main.py`
- Install and runtime diagnostics:
  `src/browser_cli/commands/doctor.py`
- Packaged skill installation and `--target` handling:
  `src/browser_cli/commands/install_skills.py`
- Runtime path discovery:
  `src/browser_cli/commands/paths.py`
- Daemon-backed command catalog, arguments, aliases, and request builders:
  `src/browser_cli/actions/cli_specs.py`
- Generic action command execution:
  `src/browser_cli/commands/action.py`
- One-shot read contract and URL normalization:
  `src/browser_cli/commands/read.py`
- One-shot read runtime contract, shared Python orchestration, and daemon bootstrap path:
  `src/browser_cli/task_runtime/client.py`, `src/browser_cli/task_runtime/read.py`
- `browser_cli.task_runtime` owns the public Python read contract and routes one-shot read through the daemon-managed browser lifecycle.
- Runtime diagnosis and user-facing lifecycle guidance:
  `src/browser_cli/commands/status.py`
- Agent-facing runtime recovery commands:
  `src/browser_cli/commands/recovery.py`
- Daemon async run polling commands:
  `src/browser_cli/commands/runs.py`
- Shared daemon runtime presentation classifier:
  `src/browser_cli/daemon/runtime_presentation.py`
- Runtime reset flow:
  `src/browser_cli/commands/reload.py`
- Task CLI entrypoints:
  `src/browser_cli/commands/task.py`
- Task templates and built-in example metadata:
  `src/browser_cli/task_runtime/templates.py`
- Automation publish and service CLI entrypoints:
  `src/browser_cli/commands/automation.py`
- Automation manifest loading, publishing, persistence, scheduler, API, service runtime, and Web UI:
  `src/browser_cli/automation/*`

- Daemon socket startup, shutdown, compatibility checks, and request transport:
  `src/browser_cli/daemon/client.py`, `src/browser_cli/daemon/transport.py`
- Daemon action dispatch and per-command handlers:
  `src/browser_cli/daemon/app.py`
- Shared daemon state:
  `src/browser_cli/daemon/state.py`
- Daemon-memory async command run registry:
  `src/browser_cli/daemon/run_registry.py`. Retain captured results before cleanup; cleanup failures still mark the run failed.
- Request and background-read coordination, including exclusive batches:
  `src/browser_cli/daemon/execution.py`, wired once by `src/browser_cli/daemon/state.py`
- Browser lifecycle, driver selection, safe-point rebinding, read-page flow, and ref-aware command routing:
  `src/browser_cli/daemon/browser_service.py`

- Driver contract:
  `src/browser_cli/drivers/base.py`
- Playwright adapter layer:
  `src/browser_cli/drivers/playwright_driver.py`
- Extension adapter layer:
  `src/browser_cli/drivers/extension_driver.py`
- Extension-driver action mixins:
  `src/browser_cli/drivers/_extension/*.py`

- Controlled screenshot validation and disposable context settings:
  `src/browser_cli/browser/capture.py`, `src/browser_cli/browser/context.py`, `src/browser_cli/browser/raster.py`
- Shared caller filesystem diagnostics:
  `src/browser_cli/daemon/health.py`
- Node.js client and protocol tests:
  `src/browser_cli/task_runtime/node/client.mjs`, `node/tests/*`
- Low-level Playwright browser primitives, page state, screenshots, PDF, eval, input, storage, tracing, and video:
  `src/browser_cli/browser/service.py`, `src/browser_cli/browser/session.py`
- Snapshot capture helpers:
  `src/browser_cli/browser/snapshot.py`
- Network capture models/buffering:
  `src/browser_cli/network.py`, `src/browser_cli/browser/network_capture.py`
- Stealth and browser launch behavior:
  `src/browser_cli/browser/stealth.py`

- Semantic ref generation:
  `src/browser_cli/refs/generator.py`
- Semantic ref reconstruction into Playwright locators:
  `src/browser_cli/refs/resolver.py`
- Latest snapshot storage per page:
  `src/browser_cli/refs/registry.py`
- Ref models shared across daemon and drivers:
  `src/browser_cli/refs/models.py`

- Agent-scoped tab ownership, active-tab tracking, and busy-state conflict logic:
  `src/browser_cli/tabs/registry.py`
- `X_AGENT_ID` resolution:
  `src/browser_cli/agent_scope/__init__.py`

- Managed Chrome discovery, profile directory resolution, and lock detection:
  `src/browser_cli/profiles/discovery.py`
- Runtime home, socket paths, automation paths, and extension socket config:
  `src/browser_cli/constants.py`

- Extension session lifecycle, handshake, heartbeat, and artifact chunk assembly:
  `src/browser_cli/extension/session.py`
- Extension protocol models and required capabilities:
  `src/browser_cli/extension/protocol.py`
- Browser extension entrypoints:
  `browser-cli-extension/src/background.js`, `browser-cli-extension/src/protocol.js`, `browser-cli-extension/src/page_runtime.js`
- Extension-owned tab groups, existing-window selection, and workspace teardown:
  `browser-cli-extension/src/background/workspace_tabs.js`, `browser-cli-extension/src/background/workspace.js`
- Extension popup runtime observer UI and pure view model:
  `browser-cli-extension/popup.html`, `browser-cli-extension/src/popup.js`, `browser-cli-extension/src/popup_view.js`

- Task runtime client used by `task.py`:
  `src/browser_cli/task_runtime/client.py`
- High-level Flow helpers used by tasks:
  `src/browser_cli/task_runtime/flow.py`
- Task entrypoint loading and validation:
  `src/browser_cli/task_runtime/entrypoint.py`
- Task metadata schemas and validation:
  `src/browser_cli/task_runtime/models.py`

- User-facing output rendering:
  `src/browser_cli/outputs/render.py`, `src/browser_cli/outputs/json.py`
- Caller-side atomic JSON artifact writing shared by CLI and Python tasks:
  `src/browser_cli/outputs/files.py`; Python tasks may import `write_json_artifact` from `browser_cli.task_runtime`. The packaged Node client exports `writeJsonArtifact`.
- Packaged Browser CLI skill assets shipped with the installed wheel:
  `src/browser_cli/packaged_skills/*`
- Error taxonomy and exit codes:
  `src/browser_cli/errors.py`, `src/browser_cli/error_codes.py`, `src/browser_cli/exit_codes.py`

- Guard scripts that enforce product contracts and package boundaries:
  `scripts/guards/*.py`
- Example tasks and packaged automations:
  `tasks/*`
- Browser-CLI-specific agent delivery guidance:
  `skills/browser-cli-delivery/SKILL.md`
- Tests for behavior and contracts:
  `tests/unit/*`, `tests/integration/*`
- Reproducible local multi-step workloads and response-size measurements:
  `scripts/benchmark_agent_workflows.py`, `tests/agent_workflow_fixture.py`, `tests/integration/test_agent_workflows.py`. Run as a module through uv. They share one preflighted test browser and measure actual daemon traffic; real Agent tool calls and model metrics are explicitly unmeasured.
- Repo-local git branch protection hooks:
  `.githooks/pre-commit`, `.githooks/pre-push`

## Common Navigation Paths

- If the user wants a new daemon-backed CLI command:
  update `src/browser_cli/actions/cli_specs.py`, then add the daemon handler in `src/browser_cli/daemon/app.py`, then implement the browser behavior in `src/browser_cli/daemon/browser_service.py` and the relevant driver(s).
- If the user wants to change `read` behavior:
  inspect `src/browser_cli/commands/read.py`, `src/browser_cli/task_runtime/client.py`, and `src/browser_cli/task_runtime/read.py` first, then `src/browser_cli/daemon/browser_service.py::read_page`.
- If the user reports daemon startup, stale socket, or reload issues:
  inspect `src/browser_cli/daemon/client.py`, `src/browser_cli/daemon/transport.py`, `src/browser_cli/commands/status.py`, and `src/browser_cli/commands/reload.py`.
  If startup fails while waiting for an extension session, inspect `src/browser_cli/daemon/browser_service.py::ensure_started`; extension handshake wait is a best-effort preference signal and must fall back to Playwright instead of aborting daemon startup.
- On macOS, check sandbox access to LaunchServices before launching Chrome.
  `Google Chrome quit unexpectedly` with `SIGABRT` in `_RegisterApplication` / `TransformProcessType`
  -> an agent sandbox denied desktop service access during startup, even if the popup appears after the task
  -> inspect `src/browser_cli/browser/launch_preflight.py`, `browser/service.py`, and `browser/session.py`
  -> reuse the existing daemon/extension via `browser-cli status --json`, or start Browser CLI outside the agent sandbox with elevated execution permission. Do not retry direct Playwright launches inside that sandbox; integration availability probes must run the same preflight before launching.
  Match the report's PID, executable, and parent process to the launching command first. Independent Playwright test runners can launch Chrome for Testing directly and bypass Browser CLI entirely; those launchers need their own preflight and approved execution outside the sandbox.
- If the user reports that agent automation cannot decide whether Browser CLI is healthy:
  inspect `src/browser_cli/commands/status.py`, `src/browser_cli/daemon/runtime_presentation.py`, and `src/browser_cli/commands/recovery.py`; `status --json` should remain a stable projection of daemon-owned presentation.
- If the user reports stale or absent extension workspace binding:
  inspect `src/browser_cli/commands/recovery.py`, `src/browser_cli/daemon/app.py::_handle_workspace_rebuild_binding`, and `src/browser_cli/daemon/browser_service.py::rebuild_workspace_binding`; safe repair is `browser-cli workspace rebuild --json` or `browser-cli recover --json`.
- Workspace binding disappears after extension reload -> in-memory ownership was lost -> inspect `browser-cli-extension/src/background/workspace_binding.js` and its wiring in `src/background.js` and `src/background/workspace.js`; restore persisted ownership before reconnecting, preserve page IDs, prune closed/moved tabs, and never overwrite the saved binding after a transient API failure. A genuinely missing window still uses the daemon's normal command-start rebuild and `state_reset` reporting.
- Extension is connected but workspace rebuild fails with `Cannot read properties of undefined (reading 'query')`
  -> the WebSocket handshake does not prove the live extension background context can use Chrome tab APIs
  -> compare the installed package and extension source, then reload the existing Browser CLI extension in `chrome://extensions` and run `browser-cli workspace rebuild --json`
  -> `browser-cli reload` restarts the daemon but does not reload the extension code. Preserve the extension's existing permissions and verify both `status --json` and an actual browser action after recovery.
  -> `browser-cli doctor --json` now reports live probe failures with an error code and recovery guidance. Inspect `browser-cli-extension/src/runtime_health.js`, `browser-cli-extension/src/background.js`, and daemon runtime status before resorting to a separate diagnostic script; the popup offers Reload Extension for an unusable context.
- Batch overlaps async read or rejects isolation as busy -> background run outlived its start request -> inspect `daemon/execution.py`, `daemon/state.py`, and `daemon/run_registry.py`; browser work must hold the shared coordinator through lifecycle cleanup, while polling/cancel requests bypass the gate. A run canceled before its coroutine starts must still reach `canceled` via its task completion callback.
- Canceled isolated batch emits unhandled Playwright futures -> cancellation interrupted a pending protocol call -> inspect `daemon/app.py::_handle_batch`; shield the child batch, close its owned context, and drain the child task before releasing exclusivity.
- Command cleanup fails or is canceled -> `end_command` may already have decremented the shared command count -> inspect `daemon/app.py::_execute`; mark cleanup as started before awaiting it so exception handlers never repeat it and expose a false idle state.
- If the user reports async read polling issues:
  inspect `src/browser_cli/daemon/run_registry.py`, `src/browser_cli/commands/runs.py`, and `src/browser_cli/commands/read.py`; first-version run ids are daemon-memory only and do not survive daemon restart.
- If the user wants a first-run environment check or path discovery for installed users:
  inspect `src/browser_cli/commands/doctor.py`, `src/browser_cli/commands/paths.py`, `src/browser_cli/constants.py`, and `src/browser_cli/profiles/discovery.py`.
- If the user reports container/headless or extension listener port problems:
  inspect `src/browser_cli/commands/doctor.py`, `src/browser_cli/daemon/server.py`, `src/browser_cli/extension/session.py`, and `src/browser_cli/constants.py`.
- If the user reports a driver mismatch or extension/Playwright inconsistency:
  start at `src/browser_cli/drivers/base.py`, then compare `playwright_driver.py`, `extension_driver.py`, and `daemon/browser_service.py`.
- If the user reports broken refs, stale snapshots, or element targeting failures:
  start at `src/browser_cli/refs/registry.py`, `src/browser_cli/refs/generator.py`, `src/browser_cli/refs/resolver.py`, and the snapshot-related methods in `src/browser_cli/daemon/browser_service.py`.
- In managed Chrome, a refused navigation can report its network error before Chrome commits its error document. `browser/service.py::_observe_navigation` waits briefly for that top-frame commit within the command's deadline before releasing the tab. Keep recovery on the same tab and never replay the navigation.
- If the user reports busy-tab or tab-visibility conflicts:
  start at `src/browser_cli/tabs/registry.py` and the tab-related handlers in `src/browser_cli/daemon/app.py`.
- A canceled caller leaves a long operation busy -> socket disconnect intentionally does not replay or cancel browser work -> inspect `tabs/registry.py::begin_close/check_claim`, `daemon/app.py::_handle_close_tab`, `daemon/server.py::_handle_client`, and `extension/session.py::send_request` -> use an explicit owned-page close, confirm destruction, then drain the waiting task and discard late responses/artifacts. Other agents' pages remain inaccessible.
- If the user wants task or automation behavior changed:
  inspect `src/browser_cli/task_runtime/*` and `src/browser_cli/automation/*`, then validate against example tasks under `tasks/`.
- If the user wants task examples or template output changed:
  inspect `src/browser_cli/task_runtime/templates.py`, `src/browser_cli/commands/task.py`, and `tests/unit/test_task_commands.py`.
- If the user reports recurring runs, automation history, local Web UI, or automation-service state issues:
  start at `src/browser_cli/automation/service/*`, `src/browser_cli/automation/persistence/*`, `src/browser_cli/automation/scheduler/*`, and `src/browser_cli/automation/api/*`.
- If the user reports confusion about what publish created or which version is active:
  inspect `src/browser_cli/commands/automation.py`, `src/browser_cli/automation/publisher.py`, `src/browser_cli/automation/api/server.py`, and the snapshot directories under `~/.browser-cli/automations/<automation-id>/versions/`.
- If the user reports publish/config drift between a version and current service state:
  inspect the snapshot manifest under `~/.browser-cli/automations/<automation-id>/versions/<version>/automation.toml` first, then compare it with `browser_cli.commands.automation` live inspect payload assembly and `browser_cli.automation.api.server` persisted automation serialization.
- If the user reports that `browser-cli read` stopped explaining fallback profile use:
  inspect `src/browser_cli/daemon/browser_service.py::read_page`, `src/browser_cli/task_runtime/read.py`, and `src/browser_cli/commands/read.py`; fallback metadata is only guaranteed on the read path.
- If the user mentions extension capability gaps, artifacts, or real Chrome behavior:
  inspect both `src/browser_cli/extension/*` and `browser-cli-extension/src/*`; many bugs live in protocol drift between Python and extension JS.
  Symptom -> root cause -> where to inspect:
  `Tab <id> is not debuggable: unknown` during extension-mode `read` or `open-tab`
  -> extension tried to attach Chrome debugger before the new tab reported a debuggable URL
  -> inspect `browser-cli-extension/src/background.js::openTab` and `browser-cli-extension/src/debugger.js::ensureAttached`
  `read` fails in extension mode with `Separator is found, but chunk is longer than limit` or `chunk exceed the limit`
  -> extension-side page extraction hit a large-result chunking limit on the current page
  -> inspect `src/browser_cli/daemon/browser_service.py::read_page`, `src/browser_cli/drivers/_extension/page_actions.py`, and `browser-cli-extension/src/background/page_actions.js`; safe fix is a one-shot read fallback to Playwright rather than changing CLI contracts
  `read` fails with `Extension disconnected` and daemon log shows `message too big` / `exceeds limit of 1048576`
  -> extension tried to send a single oversized `response` frame (common on large pages such as WeChat articles)
  -> inspect `browser-cli-extension/src/background/response_framing.js`, `src/browser_cli/extension/session.py` response-chunk reassembly, and `browser_service.read_page` fallback patterns; large responses must be framed as `response-chunk` messages, and stale extensions without framing should fall back to Playwright on read
- If the user reports popup/runtime observer drift:
  start at `src/browser_cli/daemon/runtime_presentation.py`, then `src/browser_cli/extension/session.py`, then `browser-cli-extension/src/background.js`, `browser-cli-extension/src/popup_view.js`, and `browser-cli-extension/src/popup.js`.
- If the user reports long-run stability drift across repeated reloads, reconnects, or artifact runs:
  start at `src/browser_cli/daemon/browser_service.py`, `src/browser_cli/daemon/runtime_presentation.py`, `src/browser_cli/commands/status.py`, and `src/browser_cli/extension/session.py`.
  Symptom -> root cause -> where to inspect:
  `status`, popup, and command `meta` disagree after repeated reconnect or reload
  -> runtime truth path drift
  -> inspect `browser_service.runtime_status`, `build_runtime_presentation`, `commands/status.py`, and popup-facing extension status endpoints.
  Repeated artifact failures poison later requests
  -> extension artifact buffers or disconnect cleanup are not bounded
  -> inspect `src/browser_cli/extension/session.py` and `tests/unit/test_extension_transport.py`.
- If a change touches architecture or public product contracts:
  inspect `scripts/guards/architecture.py`, `scripts/guards/product_contracts.py`, and `scripts/guards/docs_sync.py` before making the change final.
- If repo-local branch protection appears inactive in a clone:
  inspect `.githooks/pre-commit`, `.githooks/pre-push`, and `git config --local core.hooksPath`; the hooks are repo-owned but activation is clone-local.
- Repeated Chrome icons in the macOS Dock after tests -> desktop Chrome availability probes and integration launches register recent-app entries -> inspect `scripts/browser_test_support.py`, `tests/browser_runtime.py`, and `tests/integration/conftest.py`. Use the pinned Chrome Headless Shell for macOS tests and the existing Chrome extension smoke for real-Chrome coverage; do not rewrite Dock preferences or Chrome app metadata.

## Architectural Boundaries

- `browser_cli.actions` owns daemon-backed CLI action metadata.
- `browser_cli.agent_scope` owns `X_AGENT_ID` resolution and defaults.
- `browser_cli.automation` owns automation manifest loading, publishing, persistent automation-service state, scheduler logic, local API/Web UI, hooks, and automation execution.
- `browser_cli.browser` owns low-level Playwright browser primitives, launch behavior, snapshot input capture, storage, trace/video plumbing, and network capture helpers.
- `browser_cli.cli` parses top-level commands and owns help text and exit code behavior.
- `browser_cli.commands` owns user-facing command handlers for `read`, `task`, `automation`, `status`, `reload`, and the generic action runner.
- `browser_cli.daemon` owns the long-lived daemon, socket transport, request/response protocol, browser lifecycle, runtime status, and command dispatch.
- `browser_cli.drivers` owns the explicit backend contract plus `playwright_driver` and `extension_driver`. Drivers consume daemon-built locator specs, not raw refs.
- `browser_cli.extension` owns the extension transport, handshake, heartbeat, required-capability checks, and artifact assembly from WebSocket chunks.
- `browser_cli.outputs` owns final rendering for content-first and JSON-first surfaces and caller-side atomic JSON artifact writing.
- `browser_cli.packaged_skills` owns the Browser CLI skill assets that are shipped in installed distributions and consumed by `browser-cli install-skills`.
- `browser_cli.profiles` owns Chrome executable discovery, managed profile directories, profile naming, and lock detection.
- `browser_cli.refs` owns semantic ref models, snapshot generation, latest-snapshot registry state, and locator reconstruction.
- `browser_cli.tabs` owns agent-visible tab state, active-tab tracking, and busy-state conflict rules.
- `browser_cli.task_runtime` owns the public Python runtime used by `task.py`, including one-shot read orchestration and flow helpers.

Keep these boundaries intact. Do not push browser internals into CLI handlers,
do not move semantic-ref logic into drivers, and do not bypass the daemon for
public interactive commands.

## Implementation Conventions

- Top-level parser registration lives in `src/browser_cli/cli/main.py`. `read`, `doctor`, `paths`, `task`, `automation`, `status`, and lifecycle `reload` are hand-wired there; the rest come from `get_action_specs()`.
- `browser-cli install-skills` installs the packaged Browser CLI skills into `~/.agents/skills` by default and `--target` overrides the destination root.
- Repo-local contributor branch protection lives under `.githooks/`; activate it
  per clone with `git config core.hooksPath .githooks`.
- Public daemon-backed actions should be added through `ActionSpec`, not by manually bolting ad hoc parsers into `main.py`.
- The lifecycle command `browser-cli reload` and the page action `browser-cli page-reload` are intentionally different surfaces. Do not collapse them.
- `batch` request validation happens before executing steps. Steps keep the standard response envelope and index; batch `ok` describes request handling while `data.success` describes step success. Context isolation starts the shared managed Playwright backend without rebinding the active driver or resetting extension tabs; `state_reset` reports an actual shared-driver change. Batch forbids nested batches, global lifecycle changes, profile reconfiguration, and asynchronous run management.
- Public daemon commands return JSON payloads. Preserve `ok/data/meta` shape and machine-readable error codes.
- `runtime-status` is the agent/runtime truth surface; popup code may read and render it, but must not redefine runtime state semantics.
- Tab targeting is agent-scoped. Do not add public `--page`, `--page-id`, session IDs, or similar cross-agent escape hatches.
- Drivers must accept daemon-built `LocatorSpec`, not raw `ref` strings.
- Drivers must expose snapshot input, not final snapshot rendering. Final semantic snapshot generation stays daemon-owned.
- Playwright read-only waits and network body/header reads shield and consume their protocol replies on caller cancellation (`browser/session.py::await_observation`); otherwise page-close replies can become unhandled futures. Do not apply this observation helper to mutating actions or replay canceled work.
- Extension and Playwright backends must stay behaviorally aligned on the same public contract even if their internal mechanics differ.
- Popup daemon status reads and workspace rebuild requests flow through the extension listener HTTP surface in `src/browser_cli/extension/session.py`; keep popup UI logic out of that state interpretation path.
- The extension listener is implemented on the WebSocket listener stack, which only accepts body-less `GET` HTTP requests before upgrade. If popup control endpoints need to mutate runtime state, keep them narrow and route them through dedicated `GET` paths instead of adding a parallel HTTP server.
- Prefer `browser-cli status` before manual daemon cleanup. Prefer `browser-cli reload` over ad hoc process killing when runtime state is bad.
- `task.py` contains reusable automation logic. `automation.toml` packages and configures that logic; it should not become a second implementation surface.
- Runtime automation state belongs to the automation service persistence layer, not `automation.toml`. `automation.toml` remains an import/export and reviewable packaging artifact.
- Published automations are immutable snapshots. Versioning should append a new snapshot rather than mutating an older one.
- `browser-cli automation inspect --version <n>` must render snapshot config and live config separately; do not collapse them into one synthesized automation view.
- `runtime.timeout_seconds` is enforced only by the automation service and applies to the total wall-clock budget for one automation run; timeout failures must not auto-retry.
- When adapting third-party logic from `third_party/bridgic-browser`, keep provenance clear and the adapted code understandable. Do not add a runtime dependency on the external package just to shortcut implementation.

## Testing And Validation

- Unit tests live under `tests/unit/`; integration coverage lives under `tests/integration/`.
- Contract-sensitive areas include CLI parser shape, action catalog parity, daemon lifecycle, semantic refs, driver parity, automation validation, and `X_AGENT_ID` tab isolation.
- The repository target is Python 3.10+. Keep runtime code and tests on Python 3.10-compatible syntax and stdlib APIs; local 3.12-only constructs can pass ad hoc checks and still fail CI collection, lint, or guards.
- `scripts/guards/python_compatibility.py` owns the static Python 3.10 compatibility check; keep new syntax and stdlib-API regression rules there so local 3.12 development fails before CI does.
- Integration socket fixtures must create the socket parent before each bind. Cover both short homes (socket under `<home>/run`) and long homes (hashed socket under the existing temporary directory); testing only the latter can hide missing-directory setup bugs.
- Tests and task fixtures must resolve repo assets relative to the checked-out repository, not a developer-specific absolute workspace path; CI runners will fail on hard-coded local paths first.
- Pytest collection, including `pytest --collect-only`, must never launch a browser. Check real host launch permissions and test-browser dependencies once in the integration session fixture; unavailable prerequisites are setup errors, not passing or skipped browser tests.
- `scripts/browser_test_support.py` selects the test executable. macOS tests require the exact Chrome Headless Shell revision from that Python environment's Playwright registry and must not fall back to a desktop `.app`. Linux integration tests retain stable Chrome coverage. Product Chrome discovery is unchanged.
- `tests/browser_runtime.py` configures disposable daemon profiles through the existing `chrome_environment` protocol before CLI browser actions, including after reload. Keep the user's `HOME` intact and isolate tests with `BROWSER_CLI_HOME`.
- `scripts/lint.sh` owns repository lint execution.
- `scripts/test.sh` owns repository test execution.
- CI browser integration uses Ubuntu 24.04 while `uv.lock` pins Playwright 1.58; moving to `ubuntu-latest` can select an unsupported OS and fail before tests run. Keep the runner compatible with the locked browser dependencies.
- `scripts/guard.sh` owns architecture, product-contract, and doc-sync guards.
- `scripts/check.sh` runs lint, tests, and guard in the expected order.
- The guard implementations live under `scripts/guards/`.
- Repo-local test runs should refresh the editable package with `uv sync --dev --reinstall-package browser-control-and-automation-cli` before `pytest`; otherwise daemon compatibility checks can drift after local commits because `setuptools-scm` version metadata lags behind the current checkout.
- Installed-wheel smoke validation uses `uv run python scripts/smoke_installed_wheel.py dist/<wheel>.whl`. It checks launch permissions, installs into a temporary venv, and prepares the matching test browser. It exercises the packaged Node client and runs examples from the three installed `SKILL.md` files with Bash and jq. The daemon, profile, and publication service are isolated from the user's runtime. Playwright uses an isolated cache by default and honors an explicitly supplied `PLAYWRIGHT_BROWSERS_PATH`.
- Release builds should use `uv build --no-sources --clear` so stale `dist/` artifacts are not accidentally published alongside the current package.
- After each code change, run lint and guard as part of the full validation flow.
- After each code change, run lint, tests, and guard.
- After dependency metadata changes, run `uv sync --dev` before lint, tests, and guard.
- After each code change, run `scripts/lint.sh`, `scripts/test.sh`, and `scripts/guard.sh`, or run `scripts/check.sh`.
- When architecture, package boundaries, or frozen product decisions change, update `AGENTS.md` and the corresponding guard rules in the same change.
- When a new top-level `browser_cli` package, public CLI surface, or major runtime contract is introduced, update both this file and the guard expectations before considering the change complete.

## Updating This File

`AGENTS.md` is part of the implementation surface. Update it when a task
changes how an agent should navigate, reason about, or safely modify the repo.

Always update this file when:

- the public CLI surface changes
- a package boundary or ownership rule changes
- daemon/driver/ref/tab/automation contracts change
- a new recurring debugging path becomes obvious
- a previously documented rule becomes stale

Do not dump changelog noise here. Keep only durable, reusable knowledge that
should help the next agent move faster.

## Failure-Driven Knowledge Capture

Agents should learn from failures and write back only the parts that will
matter again.

- If a task uncovers a recurring failure mode, add the lesson next to the owning subsystem above instead of writing a generic journal entry.
- Record stable knowledge, not transient machine state. Good additions include invariants, protocol mismatches, common root causes, and the safest inspection path.
- Use the smallest durable form possible:
  `symptom -> root cause -> where to inspect -> safe fix`
- Prefer code-anchored statements over anecdotes. A future agent should be able to jump from the note to the owning file immediately.
- If the failure was caused by stale documentation, replace the stale rule instead of appending a contradictory note.
- If the lesson is only useful for the current branch, log, or local environment, do not add it here.
- When a bug fix changes behavior, add the reusable takeaway in the same change so the next task benefits immediately.
