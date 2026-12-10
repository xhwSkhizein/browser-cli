"""Daemon application and action handlers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any, Literal

from browser_cli import __version__, error_codes
from browser_cli.actions import TRACKABLE_ACTIONS
from browser_cli.browser.capture import CaptureOptions
from browser_cli.browser.context import ContextOptions
from browser_cli.constants import DEFAULT_PUBLIC_AGENT_ID
from browser_cli.errors import (
    ActionTimeoutError,
    BrowserCliError,
    ExtensionCapabilityIncompleteError,
    ExtensionUnavailableError,
    InvalidInputError,
    NoActiveTabError,
    OperationCancelledError,
    OperationFailedError,
)
from browser_cli.network import parse_request_json_conditions
from browser_cli.network_template import TemplateSelection
from browser_cli.profiles.discovery import ChromeEnvironment
from browser_cli.refs.view import SnapshotViewOptions
from browser_cli.tabs import TabRegistry

from .models import DaemonRequest, DaemonResponse
from .request_registry import validate_tracking_id
from .runtime_presentation import build_runtime_presentation
from .state import DaemonState
from .transport import DAEMON_RUNTIME_VERSION

logger = logging.getLogger(__name__)

Handler = Callable[[DaemonRequest], Awaitable[dict[str, Any]]]
TAB_OPEN_ACTIONS = ("open", "new-tab", "search")


class BrowserDaemonApp:
    def __init__(self, state: DaemonState | None = None) -> None:
        self._state = state or DaemonState()
        self._handlers: dict[str, Handler] = {
            "batch": self._handle_batch,
            "runtime-status": self._handle_runtime_status,
            "request-status": self._handle_request_status,
            "run-start-read": self._handle_run_start_read,
            "run-status": self._handle_run_status,
            "run-logs": self._handle_run_logs,
            "run-cancel": self._handle_run_cancel,
            "open": self._handle_open,
            "navigate": self._handle_navigate,
            "network-template-export": self._handle_network_template_export,
            "search": self._handle_search,
            "tabs": self._handle_tabs,
            "switch-tab": self._handle_switch_tab,
            "new-tab": self._handle_new_tab,
            "close-tab": self._handle_close_tab,
            "close": self._handle_close,
            "stop": self._handle_stop,
            "workspace-rebuild-binding": self._handle_workspace_rebuild_binding,
            "info": self._handle_info,
            "read-page": self._handle_read_page,
            "html": self._handle_html,
            "snapshot": self._handle_snapshot,
            "reload": self._handle_reload,
            "back": self._handle_back,
            "forward": self._handle_forward,
            "click": self._handle_click,
            "double-click": self._handle_double_click,
            "hover": self._handle_hover,
            "focus": self._handle_focus,
            "fill": self._handle_fill,
            "fill-form": self._handle_fill_form,
            "select": self._handle_select,
            "options": self._handle_options,
            "check": self._handle_check,
            "uncheck": self._handle_uncheck,
            "scroll-to": self._handle_scroll_to,
            "drag": self._handle_drag,
            "upload": self._handle_upload,
            "type": self._handle_type,
            "press": self._handle_press,
            "key-down": self._handle_key_down,
            "key-up": self._handle_key_up,
            "scroll": self._handle_scroll,
            "mouse-click": self._handle_mouse_click,
            "mouse-move": self._handle_mouse_move,
            "mouse-drag": self._handle_mouse_drag,
            "mouse-down": self._handle_mouse_down,
            "mouse-up": self._handle_mouse_up,
            "eval": self._handle_eval,
            "eval-on": self._handle_eval_on,
            "wait": self._handle_wait,
            "wait-network": self._handle_wait_network,
            "screenshot": self._handle_screenshot,
            "pdf": self._handle_pdf,
            "console-start": self._handle_console_start,
            "console": self._handle_console,
            "console-stop": self._handle_console_stop,
            "network-wait": self._handle_network_wait,
            "network-start": self._handle_network_start,
            "network": self._handle_network,
            "network-stop": self._handle_network_stop,
            "dialog-setup": self._handle_dialog_setup,
            "dialog": self._handle_dialog,
            "dialog-remove": self._handle_dialog_remove,
            "cookies": self._handle_cookies,
            "cookie-set": self._handle_cookie_set,
            "cookies-clear": self._handle_cookies_clear,
            "storage-save": self._handle_storage_save,
            "storage-load": self._handle_storage_load,
            "verify-text": self._handle_verify_text,
            "verify-visible": self._handle_verify_visible,
            "verify-url": self._handle_verify_url,
            "verify-title": self._handle_verify_title,
            "verify-state": self._handle_verify_state,
            "verify-value": self._handle_verify_value,
            "trace-start": self._handle_trace_start,
            "trace-chunk": self._handle_trace_chunk,
            "trace-stop": self._handle_trace_stop,
            "video-start": self._handle_video_start,
            "video-stop": self._handle_video_stop,
            "resize": self._handle_resize,
        }

    @property
    def state(self) -> DaemonState:
        return self._state

    async def execute(self, request: DaemonRequest) -> DaemonResponse:
        """Coordinate browser work while keeping status and owned cleanup observable."""
        if not request.track:
            return await self._execute_coordinated(request)
        request.agent_id_source = "explicit" if request.agent_id else "default"
        request.agent_id = request.agent_id or DEFAULT_PUBLIC_AGENT_ID
        try:
            if request.action not in TRACKABLE_ACTIONS:
                raise InvalidInputError(f"{request.action} does not support request tracking.")
            progress = self._state.requests.register(
                request.agent_id, request.request_id, request.action
            )
        except BrowserCliError as exc:
            exc.payload["execution_state"] = "not_started"
            return self._error_response(exc, request=request)
        try:
            response = await self._execute_coordinated(request)
            progress.execution_state = (
                "completed" if response.ok else response.execution_state or "unknown"
            )
            progress.phase = "completed" if progress.execution_state == "completed" else "failed"
            progress.error_code = response.error_code
            progress.failure_kind = response.meta.get("failure_kind")
            progress.cleanup_failed = bool(response.meta.get("cleanup_failed")) or (
                not response.ok and progress.execution_state == "completed"
            )
            return response
        except asyncio.CancelledError:
            progress.phase = "interrupted"
            progress.error_code = error_codes.OPERATION_CANCELLED
            raise
        finally:
            self._state.requests.finish(request.agent_id, progress)

    async def _execute_coordinated(self, request: DaemonRequest) -> DaemonResponse:
        # Status remains observable during long batches. Browser actions retain
        # TabRegistry's immediate busy-tab errors instead of queuing per agent.
        observable = request.action in {
            "run-status",
            "run-logs",
            "run-cancel",
            "run-start-read",
            "request-status",
        }
        observable |= request.action == "runtime-status" and not request.args.get("warmup")
        if observable and (
            request.action == "request-status" or "chrome_environment" not in request.args
        ):
            return await self._execute(request)
        mode: Literal["shared", "batch", "exclusive", "cleanup"]
        if request.action == "batch":
            mode = "batch"
        elif request.action in {"stop", "workspace-rebuild-binding"}:
            mode = "exclusive"
        elif request.action in {"close", "close-tab", "dialog"}:
            mode = "cleanup"
        else:
            mode = "shared"
        async with self._state.execution.scope(mode=mode):
            commands = request.args.get("commands")
            if (
                mode == "batch"
                and request.args.get("context") is None
                and isinstance(commands, list)
                and any(
                    isinstance(command, dict) and command.get("action") in TAB_OPEN_ACTIONS
                    for command in commands
                )
            ):
                return await self._execute_batch_with_tab_cleanup(request)
            response = await self._execute(request)
            if response.ok and response.data and request.action in TAB_OPEN_ACTIONS:
                self._add_tab_cleanup_hint(response, [response.data["page"]["page_id"]])
            return response

    async def _execute_batch_with_tab_cleanup(self, request: DaemonRequest) -> DaemonResponse:
        # The batch gate excludes other opens. Compare ownership before and after
        # the batch so compact results and later step failures keep the right IDs.
        agent_id = request.agent_id or DEFAULT_PUBLIC_AGENT_ID
        existing = {tab.page_id for tab in await self._state.tabs.list_tabs(agent_id)}
        response = await self._execute(request)
        if response.ok:
            remaining = [
                tab.page_id
                for tab in await self._state.tabs.list_tabs(agent_id)
                if tab.page_id not in existing and tab.closing is None
            ]
            self._add_tab_cleanup_hint(response, remaining)
        return response

    @staticmethod
    def _add_tab_cleanup_hint(response: DaemonResponse, page_ids: list[str]) -> None:
        if page_ids:
            response.meta["tab_cleanup"] = {
                "page_ids": page_ids,
                "hint": "When finished, run browser-cli close-tab PAGE_ID --json for each listed "
                "tab using the same X_AGENT_ID.",
            }

    async def _execute(self, request: DaemonRequest) -> DaemonResponse:
        """Dispatch one request and attach its provenance to success or failure."""
        request.agent_id_source = request.agent_id_source or (
            "explicit" if request.agent_id else "default"
        )
        agent_id = request.agent_id or DEFAULT_PUBLIC_AGENT_ID
        request.agent_id = agent_id
        handler = self._handlers.get(request.action)
        if handler is None:
            return self._error_response(
                InvalidInputError(f"Unknown command: {request.action}"),
                request=request,
            )
        runtime_meta: dict[str, Any] = {}
        command_started = False
        action_completed = False
        end_command = self._state.browser_service.end_command
        existing_backend_only = request.action in {
            "close",
            "close-tab",
            "dialog",
            "network-template-export",
        }
        if existing_backend_only:
            end_command = partial(end_command, allow_rebind=False)

        async def cleanup_after_failure() -> dict[str, Any]:
            try:
                return await end_command()
            except Exception as cleanup_error:
                # Preserve the original operation outcome and batch progress.
                # Never log request arguments or replace cancellation with a
                # secondary cleanup exception.
                logger.warning(
                    "Command cleanup failed: action=%s error_type=%s",
                    request.action,
                    type(cleanup_error).__name__,
                )
                return {"cleanup_failed": True}

        try:
            if (
                request.runtime_version is not None
                and request.runtime_version != DAEMON_RUNTIME_VERSION
            ):
                raise OperationFailedError(
                    "Client and daemon runtime versions differ. Upgrade Browser CLI and run browser-cli reload.",
                    error_code=error_codes.DAEMON_INCOMPATIBLE,
                )
            if request.action == "batch" and "chrome_environment" in request.args:
                raise InvalidInputError("batch cannot reconfigure the browser profile.")
            if request.action == "request-status" and "chrome_environment" in request.args:
                raise InvalidInputError("request-status is read-only.")
            if existing_backend_only and "chrome_environment" in request.args:
                raise InvalidInputError("This command only acts on the existing browser profile.")
            self._maybe_configure_browser_environment(request.args)
            if request.action not in {
                "runtime-status",
                "stop",
                "workspace-rebuild-binding",
                "run-start-read",
                "run-status",
                "run-logs",
                "run-cancel",
                "request-status",
                "batch",
            }:
                await self._state.browser_service.begin_command(request.action)
                command_started = True
            data = await handler(request)
            action_completed = command_started
            if request.track:
                progress = self._state.requests.get(request.agent_id, request.request_id)
                if progress is not None:
                    progress.phase = "browser_returned"
                    progress.execution_state = "completed"
            meta = {
                "action": request.action,
                "agent_id": agent_id,
                "request_id": request.request_id,
                "runtime_version": DAEMON_RUNTIME_VERSION,
            }
            if command_started:
                # Cleanup may fail or be canceled after decrementing the shared
                # command count. The exception handlers must not run it twice.
                command_started = False
                runtime_meta = await end_command()
                meta.update(runtime_meta)
                if runtime_meta.get("driver_reason") == "extension-connected":
                    meta["runtime_note"] = "Browser CLI restored extension mode at a safe point."
                elif runtime_meta.get("driver_reason") == "workspace-binding-rebuilt":
                    meta["runtime_note"] = "Browser CLI rebuilt its owned workspace binding."
                    if request.action == "tabs":
                        data["agent_scope"]["workspace_tracking_reset"] = True
            else:
                meta["driver"] = self._state.browser_service.active_driver_name
            if request.action == "batch" and "context" in data:
                meta["state_reset"] = data["state_reset"]
            chrome_environment = self._state.browser_service.chrome_environment
            if chrome_environment is not None:
                meta["profile_source"] = chrome_environment.source
            return DaemonResponse.success(data, meta=meta)
        except asyncio.CancelledError:
            if command_started:
                command_started = False
                await cleanup_after_failure()
            raise
        except BrowserCliError as exc:
            if command_started:
                command_started = False
                runtime_meta = await cleanup_after_failure()
            if action_completed:
                # Cleanup failure cannot erase a successful browser action or
                # suggest that replaying a mutating step is safe.
                exc.payload["execution_state"] = "completed"
            return self._error_response(exc, request=request, runtime_meta=runtime_meta)
        except Exception as exc:  # pragma: no cover - last-resort daemon guard
            if command_started:
                command_started = False
                runtime_meta = await cleanup_after_failure()
            # Preserve existing public error codes while giving agents a typed
            # signal for backend deadlines. No action is retried or replayed.
            logger.exception("Unexpected daemon failure in action=%s", request.action)
            if type(exc).__name__ == "TimeoutError":
                duration = None
                with contextlib.suppress(InvalidInputError):
                    if request.action == "wait":
                        duration = self._wait_duration(
                            request.args, "seconds", 30.0 if request.args.get("text") else 1.0
                        )
                    elif request.action == "wait-network":
                        duration = self._wait_duration(request.args, "timeout", 30.0)
                error = ActionTimeoutError(
                    "browser_wait" if duration is not None else "browser_action", duration
                )
            else:
                error = OperationFailedError(
                    "Unexpected daemon failure. See the daemon log for details.",
                    error_code=error_codes.INTERNAL_ERROR,
                )
            if action_completed:
                error.payload["execution_state"] = "completed"
            return self._error_response(
                error,
                request=request,
                runtime_meta=runtime_meta,
            )

    def _error_response(
        self,
        exc: BrowserCliError,
        *,
        request: DaemonRequest,
        runtime_meta: dict[str, Any] | None = None,
    ) -> DaemonResponse:
        """Keep request identity and execution diagnostics in the failure envelope."""
        meta = {
            "action": request.action,
            "agent_id": request.agent_id,
            "request_id": request.request_id,
            "driver": self._state.browser_service.active_driver_name,
            "runtime_version": DAEMON_RUNTIME_VERSION,
        }
        if runtime_meta:
            meta.update(runtime_meta)
        failure_kind = exc.payload.get("failure_kind") or {
            error_codes.NO_SNAPSHOT_CONTEXT: "snapshot_missing",
            error_codes.REF_NOT_FOUND: "ref_unknown",
            error_codes.STALE_SNAPSHOT: "locator_stale",
            error_codes.AMBIGUOUS_REF: "locator_ambiguous",
            error_codes.TAB_NOT_FOUND: "page_inaccessible",
            error_codes.OPERATION_CANCELLED: "canceled",
            error_codes.EXTENSION_DISCONNECTED: "disconnected",
        }.get(exc.error_code)
        if failure_kind is not None:
            meta["failure_kind"] = failure_kind
        for key in ("geometry", "reference", "timeout", "network_wait", "navigation"):
            if key in exc.payload:
                meta[key] = exc.payload[key]
        return DaemonResponse.failure(
            error_code=exc.error_code,
            error_message=exc.message,
            meta=meta,
            execution_state=exc.payload.get("execution_state", "unknown"),
            blocked_by=exc.payload.get("blocked_by"),
        )

    async def _handle_stop(self, request: DaemonRequest) -> dict[str, Any]:
        shutdown = await self._state.browser_service.stop()
        self._state.shutdown_event.set()
        return {"stopped": True, **shutdown}

    async def _handle_runtime_status(self, request: DaemonRequest) -> dict[str, Any]:
        warmup = bool(request.args.get("warmup"))
        raw_status = await self._state.browser_service.runtime_status(warmup=warmup)
        owner = request.agent_id
        tabs = raw_status.get("tabs") or {}
        records = [
            record for record in tabs.get("records", []) if record.get("owner_agent_id") == owner
        ]
        active = (tabs.get("active_by_agent") or {}).get(owner)
        if not any(record["page_id"] == active for record in records):
            active = None
        reset = (raw_status.get("last_transition") or {}).get(
            "driver_reason"
        ) == "workspace-binding-rebuilt"
        return {
            **raw_status,
            "tabs": {
                "count": len(records),
                "busy_count": sum(bool(record.get("busy")) for record in records),
                "active_by_agent": {owner: active} if active else {},
                "records": records,
            },
            "agent_scope": self._agent_tab_scope(
                request,
                len(records) if "tabs" in raw_status else None,
                active,
                workspace_reset=reset,
            ),
            "runtime_version": DAEMON_RUNTIME_VERSION,
            "request_tracking": True,
            "package_version": __version__,
            "presentation": build_runtime_presentation(raw_status),
        }

    async def _handle_request_status(self, request: DaemonRequest) -> dict[str, Any]:
        request_id = self._require_str(request.args, "request_id")
        validate_tracking_id(request_id)
        progress = self._state.requests.get(request.agent_id, request_id)
        if progress is not None:
            return progress.snapshot()
        claim = await self._state.tabs.find_active_request(request.agent_id, request_id)
        if claim is not None:
            return {
                **claim,
                "tracked": False,
                "phase": "dispatch_started",
                "execution_state": "unknown",
            }
        raise OperationFailedError(
            "No active or retained request matches this ID.", error_code="REQUEST_NOT_FOUND"
        )

    async def _handle_batch(self, request: DaemonRequest) -> dict[str, Any]:
        commands = request.args.get("commands")
        if not isinstance(commands, list) or not 1 <= len(commands) <= 500:
            raise InvalidInputError("batch requires an array of 1 to 500 commands.")
        for index, item in enumerate(commands):
            if not isinstance(item, dict) or not isinstance(item.get("action"), str):
                raise InvalidInputError(f"batch command {index} requires an action string.")
            action = item["action"]
            if action not in self._handlers or action in {
                "batch",
                "stop",
                "workspace-rebuild-binding",
                "run-start-read",
                "run-status",
                "run-logs",
                "run-cancel",
                "request-status",
            }:
                raise InvalidInputError(f"Action is not allowed in batch: {action}")
            if not isinstance(item.get("args", {}), dict):
                raise InvalidInputError(f"batch command {index}.args must be an object.")
            if "chrome_environment" in item.get("args", {}):
                raise InvalidInputError("batch commands cannot reconfigure the browser profile.")
        stop_on_error = request.args.get("stop_on_error", True)
        if not isinstance(stop_on_error, bool):
            raise InvalidInputError("stop_on_error must be a boolean.")
        result_mode = request.args.get("result_mode", "all")
        if not isinstance(result_mode, str) or result_mode not in {"all", "last", "summary"}:
            raise InvalidInputError("result_mode must be all, last or summary.")
        context_payload = request.args.get("context")
        if context_payload is not None:
            if any(
                item["action"] == "dialog-setup" and item.get("args", {}).get("action") == "manual"
                for item in commands
            ):
                raise InvalidInputError("Manual dialogs require a tab outside an isolated batch.")
            options = ContextOptions.from_dict(context_payload)
            tabs = TabRegistry()
            before_driver = self._state.browser_service.active_driver_name
            async with self._state.browser_service.isolated_context(options, tabs) as service:
                child = BrowserDaemonApp(DaemonState(tabs=tabs, browser_service=service))
                canceled = asyncio.Event()
                running = asyncio.create_task(
                    child._run_batch_commands(
                        request, commands, stop_on_error, result_mode, canceled=canceled
                    )
                )
                try:
                    data = await asyncio.shield(running)
                except asyncio.CancelledError:
                    # Closing the owned context aborts pending browser calls.
                    # Let them consume their responses before releasing the gate;
                    # canceling Playwright futures directly can leave orphan errors.
                    canceled.set()
                    await service.stop()
                    await asyncio.gather(running, return_exceptions=True)
                    raise
            data["context"] = {**options.metadata(), "closed": True}
            data["state_reset"] = (
                before_driver is not None
                and before_driver != self._state.browser_service.active_driver_name
            )
            return data
        return await self._run_batch_commands(request, commands, stop_on_error, result_mode)

    async def _run_batch_commands(
        self,
        request: DaemonRequest,
        commands: list[dict[str, Any]],
        stop_on_error: bool,
        result_mode: str,
        *,
        canceled: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        results = []
        errors = []
        failed_indices = []
        completed_count = 0
        for index, item in enumerate(commands):
            if canceled is not None and canceled.is_set():
                break
            child = DaemonRequest(
                action=item["action"],
                args=item.get("args", {}),
                agent_id=request.agent_id,
                agent_id_source=request.agent_id_source,
                request_id=f"{request.request_id}:{index}",
            )
            response = await self._execute(child)
            payload = response.to_dict()
            payload["index"] = index
            completed_count += 1
            if result_mode == "last":
                results[:] = [payload]
            elif result_mode == "all" or not response.ok:
                results.append(payload)
            if not response.ok:
                failed_indices.append(index)
                errors.append(payload)
                if stop_on_error:
                    break
        return {
            "results": results,
            "success": not failed_indices,
            "completed": completed_count == len(commands),
            "completed_count": completed_count,
            "total_count": len(commands),
            "errors": errors,
            "failed_indices": failed_indices,
            "stop_on_error": stop_on_error,
        }

    async def _handle_workspace_rebuild_binding(self, request: DaemonRequest) -> dict[str, Any]:
        status = await self._state.browser_service.runtime_status(warmup=True)
        extension = dict(status.get("extension") or {})
        if not bool(extension.get("connected")):
            raise ExtensionUnavailableError("Browser CLI extension is not connected.")
        if not bool(extension.get("capability_complete")):
            missing = ", ".join(str(item) for item in extension.get("missing_capabilities") or [])
            suffix = f" Missing capabilities: {missing}." if missing else ""
            raise ExtensionCapabilityIncompleteError(
                "Browser CLI extension is missing required capabilities." + suffix
            )
        return await self._state.browser_service.rebuild_workspace_binding()

    async def _handle_run_start_read(self, request: DaemonRequest) -> dict[str, Any]:
        url = self._require_str(request.args, "url")
        return self._state.run_registry.start_read(
            {
                "url": url,
                "output_mode": str(request.args.get("output_mode") or "html"),
                "scroll_bottom": bool(request.args.get("scroll_bottom")),
            }
        )

    async def _handle_run_status(self, request: DaemonRequest) -> dict[str, Any]:
        return self._state.run_registry.status(self._require_str(request.args, "run_id"))

    async def _handle_run_logs(self, request: DaemonRequest) -> dict[str, Any]:
        return self._state.run_registry.logs(
            self._require_str(request.args, "run_id"),
            tail=int(request.args.get("tail") or 200),
        )

    async def _handle_run_cancel(self, request: DaemonRequest) -> dict[str, Any]:
        return self._state.run_registry.cancel(self._require_str(request.args, "run_id"))

    async def _handle_open(self, request: DaemonRequest) -> dict[str, Any]:
        url = self._require_str(request.args, "url")
        page = await self._state.browser_service.new_tab(url=url)
        await self._state.tabs.add_tab(
            page_id=str(page["page_id"]),
            owner_agent_id=request.agent_id,
            url=str(page["url"]),
            title=str(page["title"]),
        )
        return {"page": page}

    async def _handle_navigate(self, request: DaemonRequest) -> dict[str, Any]:
        url = self._require_str(request.args, "url")
        timeout = self._wait_duration(request.args, "timeout", 30.0)
        page = await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.navigate(
                page_id, url, timeout_seconds=timeout
            ),
        )
        return {"page": page}

    async def _handle_search(self, request: DaemonRequest) -> dict[str, Any]:
        query = self._require_str(request.args, "query")
        engine = str(request.args.get("engine") or "duckduckgo")
        page = await self._state.browser_service.search(query=query, engine=engine)
        await self._state.tabs.add_tab(
            page_id=str(page["page_id"]),
            owner_agent_id=request.agent_id,
            url=str(page["url"]),
            title=str(page["title"]),
        )
        return {"page": page}

    async def _handle_new_tab(self, request: DaemonRequest) -> dict[str, Any]:
        url = str(request.args.get("url") or "").strip() or None
        page = await self._state.browser_service.new_tab(url=url)
        await self._state.tabs.add_tab(
            page_id=str(page["page_id"]),
            owner_agent_id=request.agent_id,
            url=str(page["url"]),
            title=str(page["title"]),
        )
        return {"page": page}

    async def _handle_tabs(self, request: DaemonRequest) -> dict[str, Any]:
        """List only this agent's pages, including ordinary and closing claims."""
        tabs = await self._state.tabs.list_tabs(request.agent_id)
        current_active: str | None = None
        try:
            current_active = (await self._state.tabs.get_active_tab(request.agent_id)).page_id
        except NoActiveTabError:
            current_active = None
        results: list[dict[str, Any]] = []
        for record in tabs:
            try:
                latest = await self._state.browser_service.get_page_summary(record.page_id)
                await self._state.tabs.update_tab(
                    record.page_id,
                    url=str(latest["url"]),
                    title=str(latest["title"]),
                )
                record.url = str(latest["url"])
                record.title = str(latest["title"])
            except BrowserCliError:
                pass
            results.append(
                {
                    "page_id": record.page_id,
                    "url": record.url,
                    "title": record.title,
                    "active": record.page_id == current_active,
                    "busy": record.busy is not None or record.closing is not None,
                }
            )
        return {
            "tabs": results,
            "agent_scope": self._agent_tab_scope(request, len(results), current_active),
        }

    @staticmethod
    def _agent_tab_scope(
        request: DaemonRequest,
        count: int | None,
        active: str | None,
        *,
        workspace_reset: bool = False,
    ) -> dict[str, Any]:
        return {
            "agent_id": request.agent_id,
            "source": request.agent_id_source or "explicit",
            "visible_tab_count": count,
            "active_page_id": active,
            "empty_reason": "unknown" if count is None else "no_owned_tabs" if count == 0 else None,
            "workspace_tracking_reset": workspace_reset,
            "next_action": "browser-cli open <url>" if count == 0 else None,
        }

    async def _handle_switch_tab(self, request: DaemonRequest) -> dict[str, Any]:
        """Switch an owned page while retaining its claim through summary capture."""
        page_id = self._require_str(request.args, "page_id")
        claimed = await self._state.tabs.claim_page(
            agent_id=request.agent_id,
            page_id=page_id,
            request_id=request.request_id,
            command=request.action,
        )
        try:
            await self._state.tabs.set_active_tab(request.agent_id, page_id)
            result = {"page": await self._state.browser_service.get_page_summary(page_id)}
            await self._state.tabs.check_claim(page_id=page_id, request_id=request.request_id)
            return result
        finally:
            await self._state.tabs.release_tab(
                page_id=claimed.page_id, request_id=request.request_id
            )

    async def _handle_close_tab(self, request: DaemonRequest) -> dict[str, Any]:
        """Confirm owned-page destruction before canceling its waiting operation."""
        page_id = str(request.args.get("page_id") or "").strip()
        if not page_id:
            page_id = await self._state.tabs.current_active_page_id(request.agent_id)
        claimed, running = await self._state.tabs.begin_close(
            agent_id=request.agent_id,
            page_id=page_id,
            request_id=request.request_id,
        )
        try:
            result = await self._state.browser_service.close_tab(page_id)
            if result.get("closed") is not True:
                raise OperationFailedError(
                    "The browser did not confirm that the owned page was closed."
                )
            await self._state.tabs.remove_tab(request.agent_id, page_id)
            if claimed.busy is not None:
                drained = running is not None and running.done()
                if (
                    running is not None
                    and running is not asyncio.current_task()
                    and not running.done()
                ):
                    # Destroy the browser context first. Canceling a Python wait alone
                    # cannot stop JavaScript or roll back earlier side effects.
                    running.cancel()
                    done, _ = await asyncio.wait({running}, timeout=0.1)
                    drained = bool(done)
                result["interruption"] = {
                    "request_id": claimed.busy.request_id,
                    "page_closed": True,
                    "command_drained": drained,
                    "execution_state": "unknown",
                }
            return result
        finally:
            await self._state.tabs.end_close(page_id=claimed.page_id, request_id=request.request_id)

    async def _handle_close(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._handle_close_tab(request)

    async def _handle_info(self, request: DaemonRequest) -> dict[str, Any]:
        page = await self._run_active_page_action(
            request, self._state.browser_service.get_page_info
        )
        return {"page": page}

    async def _handle_read_page(self, request: DaemonRequest) -> dict[str, Any]:
        url = self._require_str(request.args, "url")
        output_mode = str(request.args.get("output_mode") or "html").strip() or "html"
        scroll_bottom = bool(request.args.get("scroll_bottom"))
        payload = await self._state.browser_service.read_page(
            url=url,
            output_mode=output_mode,
            scroll_bottom=scroll_bottom,
        )
        return payload

    async def _handle_html(self, request: DaemonRequest) -> dict[str, Any]:
        payload = await self._run_active_page_action(
            request, self._state.browser_service.capture_html
        )
        return payload

    async def _handle_snapshot(self, request: DaemonRequest) -> dict[str, Any]:
        interactive = bool(request.args.get("interactive"))
        full_page = bool(request.args.get("full_page", True))
        try:
            view = SnapshotViewOptions.from_dict(request.args)
        except ValueError as exc:
            error = InvalidInputError(str(exc))
            error.payload = {"execution_state": "not_started"}
            raise error from exc

        async def _snapshot(page_id: str) -> dict[str, Any]:
            options = {"view": view} if view is not None else {}
            payload = await self._state.browser_service.capture_snapshot(
                page_id,
                interactive=interactive,
                full_page=full_page,
                **options,
            )
            refs_summary = payload.get("refs_summary", [])
            ref_ids = {str(item.get("ref")) for item in refs_summary if item.get("ref")}
            if view is not None and view.tree_only:
                ref_ids = self._state.browser_service.snapshot_ref_ids(page_id)
            await self._state.tabs.update_tab(
                page_id,
                last_snapshot_refs=ref_ids,
                last_snapshot_id=str(payload.get("snapshot_id") or ""),
                last_snapshot_ref_count=len(ref_ids),
                last_snapshot_url=str(payload.get("captured_url") or ""),
                last_snapshot_at=float(payload.get("captured_at") or 0.0),
            )
            return payload

        return await self._run_active_page_action(request, _snapshot)

    async def _handle_reload(self, request: DaemonRequest) -> dict[str, Any]:
        payload = await self._run_active_page_action(request, self._state.browser_service.reload)
        return {"page": payload}

    async def _handle_back(self, request: DaemonRequest) -> dict[str, Any]:
        payload = await self._run_active_page_action(request, self._state.browser_service.go_back)
        return {"page": payload}

    async def _handle_forward(self, request: DaemonRequest) -> dict[str, Any]:
        payload = await self._run_active_page_action(
            request, self._state.browser_service.go_forward
        )
        return {"page": payload}

    async def _handle_resize(self, request: DaemonRequest) -> dict[str, Any]:
        width = self._require_int(request.args, "width")
        height = self._require_int(request.args, "height")
        if width <= 0 or height <= 0:
            raise InvalidInputError("width and height must be positive integers.")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.resize(page_id, width=width, height=height),
        )

    async def _handle_click(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.click_ref(page_id, ref)
        )

    async def _handle_double_click(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.double_click_ref(page_id, ref)
        )

    async def _handle_hover(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.hover_ref(page_id, ref)
        )

    async def _handle_focus(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.focus_ref(page_id, ref)
        )

    async def _handle_fill(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        text = request.args.get("text")
        if not isinstance(text, str):
            error = InvalidInputError(
                "text must be a string. Use an empty string to clear the field."
            )
            error.payload["execution_state"] = "not_started"
            raise error
        submit = bool(request.args.get("submit"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.fill_ref(page_id, ref, text, submit=submit),
        )

    async def _handle_fill_form(self, request: DaemonRequest) -> dict[str, Any]:
        fields = request.args.get("fields") or []
        if not isinstance(fields, list):
            raise InvalidInputError("fill-form expects a JSON array in --fields.")
        submit = bool(request.args.get("submit"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.fill_form(page_id, fields, submit=submit),
        )

    async def _handle_select(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        text = self._require_str(request.args, "text")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.select_option(page_id, ref, text)
        )

    async def _handle_options(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.list_options(page_id, ref)
        )

    async def _handle_check(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.check_ref(page_id, ref)
        )

    async def _handle_uncheck(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.uncheck_ref(page_id, ref)
        )

    async def _handle_scroll_to(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.scroll_to_ref(page_id, ref)
        )

    async def _handle_drag(self, request: DaemonRequest) -> dict[str, Any]:
        start_ref = self._require_str(request.args, "start_ref")
        end_ref = self._require_str(request.args, "end_ref")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.drag_ref(page_id, start_ref, end_ref),
        )

    async def _handle_upload(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        path = self._require_str(request.args, "path")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.upload_file(page_id, ref, path)
        )

    async def _handle_type(self, request: DaemonRequest) -> dict[str, Any]:
        text = self._require_str(request.args, "text")
        submit = bool(request.args.get("submit"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.type_text(page_id, text, submit=submit),
        )

    async def _handle_press(self, request: DaemonRequest) -> dict[str, Any]:
        key = self._require_str(request.args, "key")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.press_key(page_id, key)
        )

    async def _handle_key_down(self, request: DaemonRequest) -> dict[str, Any]:
        key = self._require_str(request.args, "key")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.key_down(page_id, key)
        )

    async def _handle_key_up(self, request: DaemonRequest) -> dict[str, Any]:
        key = self._require_str(request.args, "key")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.key_up(page_id, key)
        )

    async def _handle_scroll(self, request: DaemonRequest) -> dict[str, Any]:
        dx = self._optional_int(request.args, "dx") or 0
        dy = self._optional_int(request.args, "dy") or 700
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.wheel(page_id, dx=dx, dy=dy)
        )

    async def _handle_mouse_click(self, request: DaemonRequest) -> dict[str, Any]:
        x = self._require_int(request.args, "x")
        y = self._require_int(request.args, "y")
        count = self._optional_int(request.args, "count") or 1
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.mouse_click(
                page_id,
                x=x,
                y=y,
                button=str(request.args.get("button") or "left"),
                count=count,
            ),
        )

    async def _handle_mouse_move(self, request: DaemonRequest) -> dict[str, Any]:
        x = self._require_int(request.args, "x")
        y = self._require_int(request.args, "y")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.mouse_move(
                page_id,
                x=x,
                y=y,
            ),
        )

    async def _handle_mouse_drag(self, request: DaemonRequest) -> dict[str, Any]:
        x1 = self._require_int(request.args, "x1")
        y1 = self._require_int(request.args, "y1")
        x2 = self._require_int(request.args, "x2")
        y2 = self._require_int(request.args, "y2")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.mouse_drag(
                page_id,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
            ),
        )

    async def _handle_mouse_down(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.mouse_down(
                page_id,
                button=str(request.args.get("button") or "left"),
            ),
        )

    async def _handle_mouse_up(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.mouse_up(
                page_id,
                button=str(request.args.get("button") or "left"),
            ),
        )

    async def _handle_eval(self, request: DaemonRequest) -> dict[str, Any]:
        code = self._require_str(request.args, "code")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.evaluate(page_id, code)
        )

    async def _handle_eval_on(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        code = self._require_str(request.args, "code")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.evaluate_on_ref(page_id, ref, code)
        )

    async def _handle_wait(self, request: DaemonRequest) -> dict[str, Any]:
        text = request.args.get("text")
        seconds = self._wait_duration(request.args, "seconds", 30.0 if text else 1.0)
        gone = bool(request.args.get("gone"))
        exact = bool(request.args.get("exact"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.wait(
                page_id,
                seconds=seconds,
                text=str(text) if text else None,
                gone=gone,
                exact=exact,
            ),
        )

    async def _handle_wait_network(self, request: DaemonRequest) -> dict[str, Any]:
        timeout_seconds = self._wait_duration(request.args, "timeout", 30.0)
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.wait_for_network_idle(
                page_id, timeout_seconds=timeout_seconds
            ),
        )

    async def _handle_screenshot(self, request: DaemonRequest) -> dict[str, Any]:
        path = self._require_str(request.args, "path")
        full_page = bool(request.args.get("full_page"))
        options = CaptureOptions.from_dict(request.args)
        clip = options.clip
        viewport_width = options.viewport["width"] if options.viewport else None
        viewport_height = options.viewport["height"] if options.viewport else None
        device_scale_factor = options.device_scale_factor
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.screenshot(
                page_id,
                path=path,
                full_page=full_page,
                clip=clip,
                viewport_width=viewport_width,
                viewport_height=viewport_height,
                device_scale_factor=device_scale_factor,
            ),
        )

    async def _handle_pdf(self, request: DaemonRequest) -> dict[str, Any]:
        path = self._require_str(request.args, "path")
        return await self._run_active_page_action(
            request, lambda page_id: self._state.browser_service.save_pdf(page_id, path=path)
        )

    async def _handle_console_start(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request, self._state.browser_service.start_console_capture
        )

    async def _handle_console(self, request: DaemonRequest) -> dict[str, Any]:
        message_type = str(request.args.get("message_type") or "").strip() or None
        clear = not bool(request.args.get("no_clear"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.get_console_messages(
                page_id, message_type=message_type, clear=clear
            ),
        )

    async def _handle_console_stop(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request, self._state.browser_service.stop_console_capture
        )

    async def _handle_network_start(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request, self._state.browser_service.start_network_capture
        )

    async def _handle_network_template_export(self, request: DaemonRequest) -> dict[str, Any]:
        request_id = self._require_str(request.args, "request_id")
        try:
            validate_tracking_id(request_id)
            spec = TemplateSelection.from_dict(request.args.get("spec"))
        except InvalidInputError as exc:
            exc.payload["execution_state"] = "not_started"
            raise

        async def read_record(page_id: str) -> dict[str, Any]:
            record = await self._state.browser_service.get_network_request(page_id, request_id)
            return {"template": spec.build(record)}

        return await self._run_active_page_action(request, read_record)

    async def _handle_network_wait(self, request: DaemonRequest) -> dict[str, Any]:
        filters = self._network_filters_from_request(request.args)
        if "after" in request.args:
            cursor = request.args["after"]
            if not isinstance(cursor, str) or not cursor or len(cursor) > 128:
                error = InvalidInputError(
                    "Use the cursor returned by network-start.", error_code="INVALID_NETWORK_CURSOR"
                )
                error.payload["execution_state"] = "not_started"
                raise error
            filters["after"] = cursor
        timeout_seconds = self._wait_duration(request.args, "timeout_seconds", 30.0)
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.wait_for_network_record(
                page_id,
                **filters,
                timeout_seconds=timeout_seconds,
            ),
        )

    async def _handle_network(self, request: DaemonRequest) -> dict[str, Any]:
        filters = self._network_filters_from_request(request.args)
        clear = not bool(request.args.get("no_clear"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.get_network_records(
                page_id, clear=clear, **filters
            ),
        )

    async def _handle_network_stop(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request, self._state.browser_service.stop_network_capture
        )

    async def _handle_dialog_setup(self, request: DaemonRequest) -> dict[str, Any]:
        action = str(request.args.get("action") or "accept")
        if action not in {"accept", "dismiss", "manual"}:
            raise InvalidInputError("action must be accept, dismiss or manual.")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.setup_dialog_handler(
                page_id,
                default_action=action,
                default_prompt_text=self._optional_str(request.args, "text"),
            ),
        )

    async def _handle_dialog(self, request: DaemonRequest) -> dict[str, Any]:
        accept = not bool(request.args.get("dismiss"))
        prompt_text = self._optional_str(request.args, "text")
        tab = await self._state.tabs.get_active_tab(request.agent_id)
        if tab.closing is not None:
            raise OperationCancelledError()
        if tab.busy is not None or request.args.get("current"):
            return await self._state.browser_service.handle_dialog(
                tab.page_id, accept=accept, prompt_text=prompt_text, current=True
            )
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.handle_dialog(
                page_id, accept=accept, prompt_text=prompt_text
            ),
        )

    async def _handle_dialog_remove(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request, self._state.browser_service.remove_dialog_handler
        )

    async def _handle_cookies(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.get_cookies(
                page_id,
                name=self._optional_str(request.args, "name"),
                domain=self._optional_str(request.args, "domain"),
                path=self._optional_str(request.args, "path"),
            ),
        )

    async def _handle_cookie_set(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.set_cookie(
                page_id,
                name=self._require_str(request.args, "name"),
                value=self._require_str(request.args, "value"),
                domain=self._optional_str(request.args, "domain"),
                path=str(request.args.get("path") or "/"),
                expires=self._optional_float(request.args, "expires"),
                http_only=bool(request.args.get("http_only")),
                secure=bool(request.args.get("secure")),
                same_site=self._optional_str(request.args, "same_site"),
            ),
        )

    async def _handle_cookies_clear(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.clear_cookies(
                page_id,
                name=self._optional_str(request.args, "name"),
                domain=self._optional_str(request.args, "domain"),
                path=self._optional_str(request.args, "path"),
            ),
        )

    async def _handle_storage_save(self, request: DaemonRequest) -> dict[str, Any]:
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.save_storage_state(
                page_id,
                path=self._optional_str(request.args, "path"),
            ),
        )

    async def _handle_storage_load(self, request: DaemonRequest) -> dict[str, Any]:
        path = self._require_str(request.args, "path")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.load_storage_state(page_id, path=path),
        )

    async def _handle_verify_text(self, request: DaemonRequest) -> dict[str, Any]:
        text = self._require_str(request.args, "text")
        exact = bool(request.args.get("exact"))
        timeout = self._wait_duration(request.args, "timeout", 5.0)
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.verify_text(
                page_id, text=text, exact=exact, timeout_seconds=timeout
            ),
        )

    async def _handle_verify_visible(self, request: DaemonRequest) -> dict[str, Any]:
        role = self._require_str(request.args, "role")
        name = self._require_str(request.args, "name")
        timeout = self._wait_duration(request.args, "timeout", 5.0)
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.verify_visible(
                page_id, role=role, name=name, timeout_seconds=timeout
            ),
        )

    async def _handle_verify_url(self, request: DaemonRequest) -> dict[str, Any]:
        expected = self._require_str(request.args, "expected")
        exact = bool(request.args.get("exact"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.verify_url(
                page_id, expected=expected, exact=exact
            ),
        )

    async def _handle_verify_title(self, request: DaemonRequest) -> dict[str, Any]:
        expected = self._require_str(request.args, "expected")
        exact = bool(request.args.get("exact"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.verify_title(
                page_id, expected=expected, exact=exact
            ),
        )

    async def _handle_verify_state(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        state = self._require_str(request.args, "state")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.verify_state(page_id, ref=ref, state=state),
        )

    async def _handle_verify_value(self, request: DaemonRequest) -> dict[str, Any]:
        ref = self._require_str(request.args, "ref")
        expected = self._require_str(request.args, "expected")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.verify_value(
                page_id, ref=ref, expected=expected
            ),
        )

    async def _handle_trace_start(self, request: DaemonRequest) -> dict[str, Any]:
        screenshots = not bool(request.args.get("no_screenshots"))
        snapshots = not bool(request.args.get("no_snapshots"))
        sources = bool(request.args.get("sources"))
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.start_tracing(
                page_id,
                screenshots=screenshots,
                snapshots=snapshots,
                sources=sources,
            ),
        )

    async def _handle_trace_chunk(self, request: DaemonRequest) -> dict[str, Any]:
        title = self._optional_str(request.args, "title")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.add_trace_chunk(page_id, title=title),
        )

    async def _handle_trace_stop(self, request: DaemonRequest) -> dict[str, Any]:
        path = self._optional_str(request.args, "path")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.stop_tracing(page_id, path=path),
        )

    async def _handle_video_start(self, request: DaemonRequest) -> dict[str, Any]:
        width = self._optional_int(request.args, "width")
        height = self._optional_int(request.args, "height")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.start_video(
                page_id,
                width=width,
                height=height,
            ),
        )

    async def _handle_video_stop(self, request: DaemonRequest) -> dict[str, Any]:
        path = self._optional_str(request.args, "path")
        return await self._run_active_page_action(
            request,
            lambda page_id: self._state.browser_service.stop_video(page_id, path=path),
        )

    async def _run_active_page_action(
        self,
        request: DaemonRequest,
        operation: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Run under an owner claim and reject results superseded by page cleanup."""
        async with self._state.tabs.claim_active_tab(
            agent_id=request.agent_id,
            request_id=request.request_id,
            command=request.action,
        ) as tab:
            if request.track:
                progress = self._state.requests.get(request.agent_id, request.request_id)
                if progress is not None:
                    progress.dispatched(tab.page_id)
            payload = await operation(tab.page_id)
            await self._state.tabs.check_claim(page_id=tab.page_id, request_id=request.request_id)
            try:
                latest = await self._state.browser_service.get_page_summary(tab.page_id)
                await self._state.tabs.update_tab(
                    tab.page_id,
                    url=str(latest["url"]),
                    title=str(latest["title"]),
                )
            except BrowserCliError:
                pass
            await self._state.tabs.check_claim(page_id=tab.page_id, request_id=request.request_id)
            return payload

    @staticmethod
    def _require_str(args: dict[str, Any], key: str) -> str:
        value = str(args.get(key) or "").strip()
        if not value:
            raise InvalidInputError(f"{key} is required.")
        return value

    @staticmethod
    def _optional_str(args: dict[str, Any], key: str) -> str | None:
        value = str(args.get(key) or "").strip()
        return value or None

    @classmethod
    def _require_int(cls, args: dict[str, Any], key: str) -> int:
        raw = args.get(key)
        if raw is None or str(raw).strip() == "":
            raise InvalidInputError(f"{key} is required.")
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError(f"{key} must be an integer.") from exc

    @classmethod
    def _optional_int(cls, args: dict[str, Any], key: str) -> int | None:
        raw = args.get(key)
        if raw is None or str(raw).strip() == "":
            return None
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError(f"{key} must be an integer.") from exc

    @classmethod
    def _require_float(cls, args: dict[str, Any], key: str) -> float:
        raw = args.get(key)
        if raw is None or str(raw).strip() == "":
            raise InvalidInputError(f"{key} is required.")
        try:
            return float(raw)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError(f"{key} must be a number.") from exc

    @classmethod
    def _optional_float(cls, args: dict[str, Any], key: str) -> float | None:
        raw = args.get(key)
        if raw is None or str(raw).strip() == "":
            return None
        try:
            return float(raw)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError(f"{key} must be a number.") from exc

    @classmethod
    def _wait_duration(cls, args: dict[str, Any], key: str, default: float) -> float:
        try:
            seconds = cls._optional_float(args, key)
            if seconds is None:
                return default
            if (
                math.isfinite(seconds)
                and 0 < seconds <= 2_147_483
                and not isinstance(args.get(key), bool)
            ):
                return seconds
            raise InvalidInputError(
                f"{key} must be a positive duration in seconds (up to 2147483)."
            )
        except InvalidInputError as exc:
            exc.payload["execution_state"] = "not_started"
            raise

    @classmethod
    def _network_filters_from_request(cls, args: dict[str, Any]) -> dict[str, Any]:
        request_json_eq = args.get("request_json_eq")
        try:
            parse_request_json_conditions(request_json_eq)
        except InvalidInputError as exc:
            exc.payload["execution_state"] = "not_started"
            raise
        return {
            **({"request_json_eq": request_json_eq} if request_json_eq else {}),
            "url_contains": cls._optional_str(args, "url_contains"),
            "url_regex": cls._optional_str(args, "url_regex"),
            "method": cls._optional_str(args, "method"),
            "status": cls._optional_int(args, "status"),
            "resource_type": cls._optional_str(args, "resource_type"),
            "mime_contains": cls._optional_str(args, "mime_contains"),
            "include_static": bool(args.get("include_static")),
        }

    def _maybe_configure_browser_environment(self, args: dict[str, Any]) -> None:
        chrome_environment_payload = args.get("chrome_environment")
        if not isinstance(chrome_environment_payload, dict):
            return
        executable_path = self._optional_str(chrome_environment_payload, "executable_path")
        self._state.browser_service.configure_environment(
            ChromeEnvironment(
                executable_path=Path(executable_path) if executable_path else None,
                user_data_dir=Path(self._require_str(chrome_environment_payload, "user_data_dir")),
                profile_directory=str(
                    chrome_environment_payload.get("profile_directory") or "Default"
                ),
                profile_name=self._optional_str(chrome_environment_payload, "profile_name"),
                source=str(chrome_environment_payload.get("source") or "chrome"),
                fallback_reason=self._optional_str(chrome_environment_payload, "fallback_reason"),
            )
        )
