"""Driver-managing browser service used by the daemon."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from browser_cli import error_codes
from browser_cli.browser.context import ContextOptions
from browser_cli.daemon.runtime_presentation import build_runtime_presentation
from browser_cli.drivers.base import BrowserDriver
from browser_cli.drivers.extension_driver import ExtensionDriver
from browser_cli.drivers.playwright_driver import PlaywrightDriver
from browser_cli.errors import (
    BrowserCliError,
    EmptyContentError,
    InvalidInputError,
    NoSnapshotContextError,
    OperationFailedError,
    RefNotFoundError,
    StaleSnapshotError,
)
from browser_cli.extension import ExtensionHub
from browser_cli.profiles.discovery import ChromeEnvironment
from browser_cli.refs import SemanticRefResolver, SemanticSnapshotGenerator, SnapshotRegistry
from browser_cli.refs.view import SnapshotBudgetError, SnapshotViewOptions, project_snapshot
from browser_cli.tabs import TabRegistry
from browser_cli.tabs.registry import TabRecord

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _StabilityMetrics:
    commands_started: int = 0
    driver_switches: int = 0
    workspace_rebuilds: int = 0
    extension_disconnects: int = 0
    cleanup_failures: int = 0
    last_cleanup_error: str | None = None
    active_command: str | None = None

    def snapshot(self, *, command_depth: int) -> dict[str, Any]:
        return {
            "active_command": self.active_command,
            "command_depth": command_depth,
            "commands_started": self.commands_started,
            "driver_switches": self.driver_switches,
            "workspace_rebuilds": self.workspace_rebuilds,
            "extension_disconnects": self.extension_disconnects,
            "cleanup_failures": self.cleanup_failures,
            "last_cleanup_error": self.last_cleanup_error,
        }


class BrowserService:
    INITIAL_EXTENSION_WAIT_SECONDS = 3.0
    READ_NAVIGATION_TIMEOUT_SECONDS = 30.0
    READ_SETTLE_TIMEOUT_MS = 1_200
    READ_SCROLL_PAUSE_MS = 450
    READ_SCROLL_MAX_ROUNDS = 8
    READ_SCROLL_STABLE_ROUNDS = 2
    _READ_EXTENSION_FALLBACK_PATTERNS = (
        "Separator is found, but chunk is longer than limit",
        "Separator is not found, and chunk exceed the limit",
        "chunk is longer than limit",
        "chunk exceed the limit",
        "Extension disconnected",
        "message too big",
        "exceeds limit of",
    )

    def __init__(
        self,
        tabs: TabRegistry | None = None,
        chrome_environment: ChromeEnvironment | None = None,
        *,
        headless: bool | None = None,
    ) -> None:
        self._tabs = tabs or TabRegistry()
        self._playwright = PlaywrightDriver(
            chrome_environment=chrome_environment, headless=headless
        )
        self._extension_hub = ExtensionHub()
        if hasattr(self._extension_hub, "set_status_provider"):
            self._extension_hub.set_status_provider(self.runtime_status_for_popup)
        if hasattr(self._extension_hub, "set_workspace_rebuild_handler"):
            self._extension_hub.set_workspace_rebuild_handler(self.rebuild_workspace_binding)
        self._extension = ExtensionDriver(self._extension_hub)
        self._snapshot_registry = SnapshotRegistry()
        self._ref_resolver = SemanticRefResolver()
        self._snapshot_generator = SemanticSnapshotGenerator()
        self._driver_name: str | None = None
        self._driver: BrowserDriver | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._command_depth = 0
        self._pending_driver: str | None = None
        self._pending_reason: str | None = None
        self._runtime_meta: ContextVar[dict[str, Any] | None] = ContextVar(
            "browser_cli_runtime_meta", default=None
        )
        self._last_transition: dict[str, Any] | None = None
        self._stability = _StabilityMetrics()
        self._page_counter = 0
        self._rebind_lock = asyncio.Lock()
        self._isolated = False

    @property
    def chrome_environment(self) -> ChromeEnvironment | None:
        if self._driver_name == "playwright":
            return self._playwright.chrome_environment
        return None

    def configure_environment(self, chrome_environment: ChromeEnvironment) -> None:
        self._playwright.configure_environment(chrome_environment)

    async def ensure_extension_listener_started(self) -> None:
        await self._extension_hub.ensure_started()

    async def begin_command(self, action: str) -> None:
        """Begin one command with task-local diagnostics, without rebinding during cleanup."""
        self._runtime_meta.set({})
        cleanup = action in {"close", "close-tab", "dialog", "network-template-export"}
        if cleanup:
            if self._driver is None:
                raise OperationFailedError("No running browser backend can control the owned page.")
            preflight = None
        else:
            await self.ensure_started()
            preflight = await self._maybe_preflight_workspace_binding()
        self._stability.commands_started += 1
        self._stability.active_command = action
        if not cleanup and self._driver_name == "extension":
            session = self._extension_hub.session
            if session is None or not session.hello.is_usable():
                self._stability.extension_disconnects += 1
                logger.warning(
                    "Extension unavailable at command start; rebinding to playwright for action=%s",
                    action,
                )
                await self._activate_driver("playwright", reason="extension-disconnected-command")
        if not cleanup:
            await self._maybe_apply_pending_rebind()
        self._command_depth += 1
        meta = self._runtime_meta.get() or {}
        meta.update({"driver": self.active_driver_name, "command": action})
        self._runtime_meta.set(meta)
        if preflight is not None:
            meta["preflight"] = preflight
            if preflight.get("ok"):
                meta.update(
                    {
                        "driver_changed_from": "extension",
                        "driver_changed_to": "extension",
                        "driver_reason": "workspace-binding-rebuilt",
                        "state_reset": True,
                    }
                )

    async def end_command(self, *, allow_rebind: bool = True) -> dict[str, Any]:
        """Return this task's diagnostics and apply an allowed rebind only at idle."""
        meta = dict(self._runtime_meta.get() or {})
        self._command_depth = max(0, self._command_depth - 1)
        if self._command_depth == 0:
            self._stability.active_command = None
            if allow_rebind:
                await self._maybe_apply_pending_rebind()
        meta.update(self._runtime_meta.get() or {})
        self._runtime_meta.set(None)
        return meta

    async def _maybe_preflight_workspace_binding(self) -> dict[str, Any] | None:
        """Repair a lost binding only when no browser command or tab claim is active."""
        try:
            if self._driver_name != "extension" or self._command_depth != 0:
                return None
            session = self._extension_hub.session
            if session is None or not session.hello.is_usable():
                return None
            tabs = await self._tab_runtime_status()
            if int(tabs.get("busy_count") or 0) > 0:
                return None
            workspace_state = await self._extension.workspace_status()
            binding_state = str(workspace_state.get("binding_state") or "absent")
            if binding_state not in {"stale", "absent"}:
                return None
            await self.rebuild_workspace_binding()
            return {
                "attempted": True,
                "action": "rebuild-workspace-binding",
                "ok": True,
                "before_workspace_binding": binding_state,
                "next_action": None,
            }
        except BrowserCliError as exc:
            return {
                "attempted": True,
                "action": "rebuild-workspace-binding",
                "ok": False,
                "error_code": exc.error_code or error_codes.WORKSPACE_BINDING_LOST,
                "message": exc.message,
                "next_action": "browser-cli doctor --json"
                if exc.error_code == error_codes.EXTENSION_RUNTIME_UNHEALTHY
                else "browser-cli recover --json",
            }
        except Exception as exc:
            logger.warning("Workspace binding preflight failed unexpectedly", exc_info=True)
            return {
                "attempted": False,
                "action": "rebuild-workspace-binding",
                "ok": False,
                "error_code": error_codes.WORKSPACE_BINDING_LOST,
                "message": str(exc),
                "next_action": "browser-cli recover --json",
            }

    @property
    def active_driver_name(self) -> str:
        return self._driver_name or "playwright"

    async def ensure_started(self) -> None:
        if self._isolated:
            return
        await self._extension_hub.ensure_started()
        if self._watch_task is None:
            self._watch_task = asyncio.create_task(self._watch_extension_changes())
        if self._driver is not None:
            return
        session = None
        try:
            session = await self._extension_hub.wait_for_session(
                self.INITIAL_EXTENSION_WAIT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except (TimeoutError, asyncio.TimeoutError):
            logger.info(
                "Extension did not connect within %.1fs; falling back to playwright",
                self.INITIAL_EXTENSION_WAIT_SECONDS,
            )
        except Exception:
            logger.warning(
                "Extension startup wait failed; falling back to playwright",
                exc_info=True,
            )
        target = "extension" if session and session.hello.is_usable() else "playwright"
        logger.info("Selecting startup driver=%s", target)
        await self._activate_driver(target, reason="startup")

    async def stop(self) -> dict[str, Any]:
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._watch_task = None
        shutdown: dict[str, Any] = {}
        cleanup_error: str | None = None
        try:
            if self._driver_name == "extension":
                shutdown = await self._extension.stop()
            elif self._driver_name == "playwright":
                shutdown = await self._playwright.stop()
            else:
                shutdown = {}
        except Exception as exc:
            cleanup_error = str(exc)
            logger.warning(
                "Driver stop failed for %s: %s", self._driver_name or "none", cleanup_error
            )
            shutdown = {}
        await self._extension_hub.stop()
        with contextlib.suppress(Exception):
            await self._playwright.stop()
        self._driver = None
        self._driver_name = None
        self._stability.active_command = None
        self._snapshot_registry.clear()
        if cleanup_error:
            shutdown["cleanup_error"] = cleanup_error
        return shutdown

    async def runtime_status(self, *, warmup: bool = False) -> dict[str, Any]:
        """Collect shared runtime facts with a bounded live extension probe."""
        if warmup:
            await self.ensure_started()
        extension_health = await self._extension.health()
        playwright_health = await self._playwright.health()
        extension_details = dict(extension_health.details)
        playwright_details = dict(playwright_health.details)
        workspace_window_state = dict(extension_details.get("workspace_window_state") or {})
        runtime_health: dict[str, Any] = {"status": "unavailable"}
        if extension_details.get("protocol_compatible") is False:
            runtime_health = {
                "status": "fail",
                "error_code": "EXTENSION_PROTOCOL_INCOMPATIBLE",
                "message": "Chrome extension protocol differs from the daemon protocol.",
            }
            workspace_window_state = {"binding_state": "unknown"}
        elif self._driver_name == "extension" or bool(extension_details.get("connected")):
            try:
                workspace_window_state = await asyncio.wait_for(
                    self._extension.workspace_status(), timeout=2.0
                )
                runtime_health = {"status": "pass", "probe": "workspace-status"}
            except Exception as exc:
                runtime_health = {
                    "status": "fail",
                    "error_code": getattr(exc, "error_code", None)
                    or error_codes.EXTENSION_RUNTIME_UNHEALTHY,
                    "message": str(exc) or "Extension runtime probe timed out.",
                }
                # The handshake snapshot is not live evidence of a working binding.
                workspace_window_state = {"binding_state": "unknown"}
        profile_source: str | None = None
        profile_dir: str | None = None
        profile_directory: str | None = None
        if self._driver_name == "extension":
            profile_source = "extension"
        else:
            environment = self._playwright.chrome_environment
            if environment is not None:
                profile_source = environment.source
                profile_dir = str(environment.user_data_dir)
                profile_directory = environment.profile_directory
        return {
            "browser_started": self._driver is not None,
            "active_driver": self._driver_name,
            "profile_source": profile_source,
            "profile_dir": profile_dir,
            "profile_directory": profile_directory,
            "playwright": {
                "available": playwright_health.available,
                "details": playwright_details,
            },
            "extension": {
                "available": extension_health.available and runtime_health["status"] != "fail",
                "connected": bool(extension_details.get("connected")),
                "capability_complete": bool(extension_details.get("capability_complete")),
                "missing_capabilities": list(extension_details.get("missing_capabilities") or []),
                "details": extension_details,
                "runtime_health": runtime_health,
            },
            "workspace_window_state": workspace_window_state,
            "last_transition": (
                dict(self._last_transition) if self._last_transition is not None else None
            ),
            "pending_rebind": (
                {
                    "target": self._pending_driver,
                    "reason": self._pending_reason,
                }
                if self._pending_driver
                else (
                    {
                        "target": "playwright",
                        "reason": "extension-disconnected-waiting-command",
                    }
                    if self._driver_name == "extension"
                    and not bool(extension_details.get("connected"))
                    else None
                )
            ),
            "tabs": await self._tab_runtime_status(),
            "stability": self._stability.snapshot(command_depth=self._command_depth),
        }

    async def runtime_status_for_popup(self) -> dict[str, Any]:
        raw_status = await self.runtime_status(warmup=False)
        return {
            **raw_status,
            "presentation": build_runtime_presentation(raw_status),
        }

    async def rebuild_workspace_binding(self) -> dict[str, Any]:
        await self.ensure_started()
        if self._driver_name != "extension":
            raise OperationFailedError(
                "Workspace binding rebuild is only available in extension mode."
            )
        rebuilt = await self._extension.rebuild_workspace_binding()
        self._snapshot_registry.clear()
        await self._tabs.clear()
        self._stability.workspace_rebuilds += 1
        self._last_transition = {
            "driver_changed_from": "extension",
            "driver_changed_to": "extension",
            "driver_reason": "workspace-binding-rebuilt",
            "state_reset": True,
        }
        return {
            **rebuilt,
            "tab_state_reset": True,
        }

    async def _tab_runtime_status(self) -> dict[str, Any]:
        """Snapshot agent ownership and all outstanding page or cleanup claims."""
        records, active_by_agent = await self._tabs.snapshot_state()
        return {
            "count": len(records),
            "busy_count": sum(
                1 for record in records if record.busy is not None or record.closing is not None
            ),
            "active_by_agent": active_by_agent,
            "records": [self._serialize_tab_record(record) for record in records],
        }

    @staticmethod
    def _serialize_tab_record(record: TabRecord) -> dict[str, Any]:
        """Expose tab diagnostics without sharing the registry's mutable records."""
        return {
            "page_id": record.page_id,
            "owner_agent_id": record.owner_agent_id,
            "url": record.url,
            "title": record.title,
            "busy": record.busy is not None or record.closing is not None,
            "last_snapshot_id": record.last_snapshot_id,
        }

    async def new_tab(
        self,
        *,
        url: str | None = None,
        wait_until: str = "load",
        timeout_seconds: float | None = None,
        observe_network: bool = True,
    ) -> dict[str, Any]:
        page_id = self._next_page_id()
        return await self._active_driver().new_tab(
            page_id=page_id,
            url=url,
            wait_until=wait_until,
            timeout_seconds=timeout_seconds,
            observe_network=observe_network,
        )

    async def read_page(
        self,
        *,
        url: str,
        output_mode: str = "html",
        scroll_bottom: bool = False,
    ) -> dict[str, Any]:
        if output_mode not in {"html", "snapshot"}:
            raise InvalidInputError(f"Unsupported read output mode: {output_mode}")
        try:
            return await self._read_page_once(
                url=url,
                output_mode=output_mode,
                scroll_bottom=scroll_bottom,
            )
        except Exception as exc:
            if not self._should_retry_read_on_playwright(exc):
                raise
            logger.warning(
                "Extension read failed with chunking error; retrying with playwright: %s",
                exc,
            )
            await self._activate_driver("playwright", reason="extension-read-fallback")
            payload = await self._read_page_once(
                url=url,
                output_mode=output_mode,
                scroll_bottom=scroll_bottom,
            )
            payload["driver_fallback"] = {
                "from": "extension",
                "to": "playwright",
                "reason": "extension-read-fallback",
                "error": str(exc),
            }
            return payload

    async def read_page_from_args(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self.read_page(
            url=str(args.get("url") or ""),
            output_mode=str(args.get("output_mode") or "html"),
            scroll_bottom=bool(args.get("scroll_bottom")),
        )

    async def _read_page_once(
        self,
        *,
        url: str,
        output_mode: str,
        scroll_bottom: bool,
    ) -> dict[str, Any]:
        page = await self.new_tab(
            url=url,
            wait_until="load",
            timeout_seconds=self.READ_NAVIGATION_TIMEOUT_SECONDS,
            observe_network=False,
        )
        page_id = str(page["page_id"])
        try:
            await self.wait(page_id, seconds=self.READ_SETTLE_TIMEOUT_MS / 1000.0)
            if scroll_bottom:
                await self._scroll_page_to_bottom(page_id)
                await self.wait(page_id, seconds=self.READ_SETTLE_TIMEOUT_MS / 1000.0)
            if output_mode == "snapshot":
                body = str(
                    (await self.capture_snapshot(page_id, interactive=False, full_page=True))[
                        "tree"
                    ]
                )
            else:
                body = str((await self.capture_html(page_id))["html"])
            if not body.strip():
                raise EmptyContentError()
            payload = {
                "page_id": page_id,
                "body": body,
                "output_mode": output_mode,
                "url": str(page["url"]),
            }
            chrome_environment = self._playwright.chrome_environment
            if chrome_environment is not None:
                payload["used_fallback_profile"] = chrome_environment.source == "fallback"
                if chrome_environment.source == "fallback":
                    payload["fallback_profile_dir"] = str(chrome_environment.user_data_dir)
                    payload["fallback_reason"] = chrome_environment.fallback_reason
                if chrome_environment.profile_name:
                    payload["profile_name"] = chrome_environment.profile_name
                payload["profile_directory"] = chrome_environment.profile_directory
            return payload
        finally:
            with contextlib.suppress(Exception):
                await self.close_tab(page_id)

    def _should_retry_read_on_playwright(self, exc: Exception) -> bool:
        if self._driver_name != "extension":
            return False
        message = str(exc)
        return any(pattern in message for pattern in self._READ_EXTENSION_FALLBACK_PATTERNS)

    async def close_tab(self, page_id: str) -> dict[str, Any]:
        """Ask the active backend to close a page before discarding its snapshots."""
        result = await self._active_driver().close_tab(page_id)
        self._snapshot_registry.clear_page(page_id)
        return result

    async def get_page_summary(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().get_page_summary(page_id)

    async def get_page_info(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().get_page_info(page_id)

    async def capture_html(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().capture_html(page_id)

    async def capture_snapshot(
        self,
        page_id: str,
        *,
        interactive: bool = False,
        full_page: bool = True,
        view: SnapshotViewOptions | None = None,
    ) -> dict[str, Any]:
        # Resolve structured filters before -i removes landmarks or flattens the
        # tree. Plain -i and compact/truncation-only -i keep the legacy capture.
        capture_interactive = interactive and not (view is not None and (view.scope or view.roles))
        snapshot_input = await self._active_driver().capture_snapshot_input(
            page_id,
            interactive=capture_interactive,
            full_page=full_page,
        )
        semantic_snapshot = self._snapshot_generator.snapshot_from_raw_text(
            snapshot_input.raw_snapshot,
            page_id=page_id,
            captured_url=snapshot_input.captured_url,
            interactive=capture_interactive,
            full_page=full_page,
            captured_at=snapshot_input.captured_at,
        )
        metadata = {
            "page_id": page_id,
            "snapshot_id": semantic_snapshot.metadata.snapshot_id,
            "captured_url": semantic_snapshot.metadata.captured_url,
            "captured_at": semantic_snapshot.metadata.captured_at,
        }
        projected = None
        if view is not None:
            try:
                projected = project_snapshot(
                    semantic_snapshot, view, interactive=interactive, metadata=metadata
                )
            except SnapshotBudgetError as exc:
                error = InvalidInputError(str(exc), error_code="SNAPSHOT_BUDGET_TOO_SMALL")
                error.payload["execution_state"] = "completed"
                raise error from exc
            except KeyError as exc:
                if self._snapshot_registry.get_ref(page_id, str(exc.args[0])) is not None:
                    raise StaleSnapshotError(
                        "Snapshot scope disappeared. Capture a new snapshot."
                    ) from exc
                raise RefNotFoundError("Snapshot scope is not present on this page.") from exc
        self._snapshot_registry.store(semantic_snapshot)
        if projected is not None:
            return projected
        return {
            **metadata,
            "tree": semantic_snapshot.tree,
            "refs_summary": [
                {
                    "ref": ref,
                    **data.to_summary(),
                }
                for ref, data in semantic_snapshot.refs.items()
            ],
        }

    def snapshot_ref_ids(self, page_id: str) -> set[str]:
        state = self._snapshot_registry.get(page_id)
        return set(state.refs) if state is not None else set()

    async def navigate(
        self, page_id: str, url: str, *, wait_until: str = "load", timeout_seconds: float = 30.0
    ) -> dict[str, Any]:
        invalidate = True
        try:
            return await self._active_driver().navigate(
                page_id, url, wait_until=wait_until, timeout_seconds=timeout_seconds
            )
        except BrowserCliError as exc:
            invalidate = exc.payload.get("execution_state") != "not_started"
            raise
        finally:
            if invalidate:
                self._snapshot_registry.clear_page(page_id)
                await self._tabs.invalidate_snapshot(page_id)

    async def reload(
        self, page_id: str, *, wait_until: str = "load", timeout_seconds: float = 30.0
    ) -> dict[str, Any]:
        self._snapshot_registry.clear_page(page_id)
        return await self._active_driver().reload(
            page_id, wait_until=wait_until, timeout_seconds=timeout_seconds
        )

    async def go_back(self, page_id: str) -> dict[str, Any]:
        self._snapshot_registry.clear_page(page_id)
        return await self._active_driver().go_back(page_id)

    async def go_forward(self, page_id: str) -> dict[str, Any]:
        self._snapshot_registry.clear_page(page_id)
        return await self._active_driver().go_forward(page_id)

    async def resize(self, page_id: str, *, width: int, height: int) -> dict[str, Any]:
        return await self._active_driver().resize(page_id, width=width, height=height)

    async def click_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().click(page_id, await self._require_locator(page_id, ref))

    async def double_click_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().double_click(
            page_id, await self._require_locator(page_id, ref)
        )

    async def hover_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().hover(page_id, await self._require_locator(page_id, ref))

    async def focus_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().focus(page_id, await self._require_locator(page_id, ref))

    async def fill_ref(
        self, page_id: str, ref: str, text: str, *, submit: bool = False
    ) -> dict[str, Any]:
        return await self._active_driver().fill(
            page_id, await self._require_locator(page_id, ref), text, submit=submit
        )

    async def fill_form(
        self, page_id: str, fields: list[dict[str, Any]], *, submit: bool = False
    ) -> dict[str, Any]:
        filled = 0
        try:
            for field in fields:
                ref = str(field.get("ref") or "").strip()
                text = str(field.get("text") or "")
                if not ref:
                    raise InvalidInputError("Each fill-form field must include a ref.")
                await self.fill_ref(page_id, ref, text, submit=False)
                filled += 1
            if submit and filled:
                # Input handlers may have navigated after the final fill. Do not
                # press Enter on a page that this form's snapshot did not describe.
                await self._require_locator(page_id, ref)
                await self._active_driver().press_key(page_id, "Enter")
        except BrowserCliError as exc:
            if filled:
                # A later field or submit rejection describes that substep only;
                # it cannot make the earlier field effects unstarted or undone.
                exc.payload["execution_state"] = "unknown"
            raise
        return {"page_id": page_id, "filled_fields": len(fields), "submitted": submit}

    async def select_option(self, page_id: str, ref: str, text: str) -> dict[str, Any]:
        return await self._active_driver().select_option(
            page_id, await self._require_locator(page_id, ref), text
        )

    async def list_options(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().list_options(
            page_id, await self._require_locator(page_id, ref)
        )

    async def check_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().check(
            page_id, await self._require_locator(page_id, ref), checked=True
        )

    async def uncheck_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().check(
            page_id, await self._require_locator(page_id, ref), checked=False
        )

    async def scroll_to_ref(self, page_id: str, ref: str) -> dict[str, Any]:
        return await self._active_driver().scroll_to(
            page_id, await self._require_locator(page_id, ref)
        )

    async def drag_ref(self, page_id: str, start_ref: str, end_ref: str) -> dict[str, Any]:
        return await self._active_driver().drag(
            page_id,
            await self._require_locator(page_id, start_ref),
            await self._require_locator(page_id, end_ref),
        )

    async def upload_file(self, page_id: str, ref: str, file_path: str) -> dict[str, Any]:
        return await self._active_driver().upload(
            page_id, await self._require_locator(page_id, ref), file_path
        )

    async def evaluate(self, page_id: str, code: str) -> dict[str, Any]:
        return await self._active_driver().evaluate(page_id, code)

    async def evaluate_on_ref(self, page_id: str, ref: str, code: str) -> dict[str, Any]:
        return await self._active_driver().evaluate_on(
            page_id, await self._require_locator(page_id, ref), code
        )

    async def wait(
        self,
        page_id: str,
        *,
        seconds: float | None = None,
        text: str | None = None,
        gone: bool = False,
        exact: bool = False,
    ) -> dict[str, Any]:
        return await self._active_driver().wait(
            page_id, seconds=seconds, text=text, gone=gone, exact=exact
        )

    async def wait_for_network_idle(
        self, page_id: str, *, timeout_seconds: float = 30.0
    ) -> dict[str, Any]:
        return await self._active_driver().wait_for_network_idle(
            page_id, timeout_seconds=timeout_seconds
        )

    async def start_console_capture(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().start_console_capture(page_id)

    async def get_console_messages(
        self, page_id: str, *, message_type: str | None = None, clear: bool = True
    ) -> dict[str, Any]:
        return await self._active_driver().get_console_messages(
            page_id, message_type=message_type, clear=clear
        )

    async def stop_console_capture(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().stop_console_capture(page_id)

    async def start_network_capture(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().start_network_capture(page_id)

    async def wait_for_network_record(
        self,
        page_id: str,
        *,
        url_contains: str | None = None,
        url_regex: str | None = None,
        method: str | None = None,
        status: int | None = None,
        resource_type: str | None = None,
        mime_contains: str | None = None,
        include_static: bool = False,
        request_json_eq: list[list[str]] | None = None,
        after: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        return await self._active_driver().wait_for_network_record(
            page_id,
            url_contains=url_contains,
            url_regex=url_regex,
            method=method,
            status=status,
            resource_type=resource_type,
            mime_contains=mime_contains,
            include_static=include_static,
            **({"request_json_eq": request_json_eq} if request_json_eq else {}),
            **({"after": after} if after is not None else {}),
            timeout_seconds=timeout_seconds,
        )

    async def get_network_records(
        self,
        page_id: str,
        *,
        url_contains: str | None = None,
        url_regex: str | None = None,
        method: str | None = None,
        status: int | None = None,
        resource_type: str | None = None,
        mime_contains: str | None = None,
        include_static: bool = False,
        request_json_eq: list[list[str]] | None = None,
        clear: bool = True,
    ) -> dict[str, Any]:
        return await self._active_driver().get_network_records(
            page_id,
            url_contains=url_contains,
            url_regex=url_regex,
            method=method,
            status=status,
            resource_type=resource_type,
            mime_contains=mime_contains,
            include_static=include_static,
            **({"request_json_eq": request_json_eq} if request_json_eq else {}),
            clear=clear,
        )

    async def stop_network_capture(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().stop_network_capture(page_id)

    async def get_network_request(self, page_id: str, request_id: str) -> dict[str, Any]:
        return await self._active_driver().get_network_request(page_id, request_id)

    async def get_cookies(
        self,
        page_id: str,
        *,
        name: str | None = None,
        domain: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        return await self._active_driver().get_cookies(page_id, name=name, domain=domain, path=path)

    async def set_cookie(
        self,
        page_id: str,
        *,
        name: str,
        value: str,
        domain: str | None = None,
        path: str = "/",
        expires: float | None = None,
        http_only: bool = False,
        secure: bool = False,
        same_site: str | None = None,
    ) -> dict[str, Any]:
        return await self._active_driver().set_cookie(
            page_id,
            name=name,
            value=value,
            domain=domain,
            path=path,
            expires=expires,
            http_only=http_only,
            secure=secure,
            same_site=same_site,
        )

    async def clear_cookies(
        self,
        page_id: str,
        *,
        name: str | None = None,
        domain: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        return await self._active_driver().clear_cookies(
            page_id, name=name, domain=domain, path=path
        )

    async def save_storage_state(self, page_id: str, *, path: str | None = None) -> dict[str, Any]:
        return await self._active_driver().save_storage_state(page_id, path=path)

    async def load_storage_state(self, page_id: str, *, path: str) -> dict[str, Any]:
        return await self._active_driver().load_storage_state(page_id, path=path)

    async def verify_text(
        self, page_id: str, *, text: str, exact: bool = False, timeout_seconds: float = 5.0
    ) -> dict[str, Any]:
        return await self._active_driver().verify_text(
            page_id, text=text, exact=exact, timeout_seconds=timeout_seconds
        )

    async def verify_url(
        self, page_id: str, *, expected: str, exact: bool = False
    ) -> dict[str, Any]:
        return await self._active_driver().verify_url(page_id, expected=expected, exact=exact)

    async def verify_title(
        self, page_id: str, *, expected: str, exact: bool = False
    ) -> dict[str, Any]:
        return await self._active_driver().verify_title(page_id, expected=expected, exact=exact)

    async def verify_visible(
        self, page_id: str, *, role: str, name: str, timeout_seconds: float = 5.0
    ) -> dict[str, Any]:
        return await self._active_driver().verify_visible(
            page_id,
            role=role,
            name=name,
            timeout_seconds=timeout_seconds,
        )

    async def verify_state(self, page_id: str, *, ref: str, state: str) -> dict[str, Any]:
        return await self._active_driver().verify_state(
            page_id, locator=await self._require_locator(page_id, ref), state=state
        )

    async def verify_value(self, page_id: str, *, ref: str, expected: str) -> dict[str, Any]:
        return await self._active_driver().verify_value(
            page_id, locator=await self._require_locator(page_id, ref), expected=expected
        )

    async def type_text(self, page_id: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        return await self._active_driver().type_text(page_id, text, submit=submit)

    async def press_key(self, page_id: str, key: str) -> dict[str, Any]:
        return await self._active_driver().press_key(page_id, key)

    async def key_down(self, page_id: str, key: str) -> dict[str, Any]:
        return await self._active_driver().key_down(page_id, key)

    async def key_up(self, page_id: str, key: str) -> dict[str, Any]:
        return await self._active_driver().key_up(page_id, key)

    async def wheel(self, page_id: str, *, dx: int = 0, dy: int = 700) -> dict[str, Any]:
        return await self._active_driver().wheel(page_id, dx=dx, dy=dy)

    async def mouse_move(self, page_id: str, *, x: int, y: int) -> dict[str, Any]:
        return await self._active_driver().mouse_move(page_id, x=x, y=y)

    async def mouse_click(
        self,
        page_id: str,
        *,
        x: int,
        y: int,
        button: str = "left",
        count: int = 1,
    ) -> dict[str, Any]:
        return await self._active_driver().mouse_click(
            page_id, x=x, y=y, button=button, count=count
        )

    async def mouse_drag(
        self, page_id: str, *, x1: int, y1: int, x2: int, y2: int
    ) -> dict[str, Any]:
        return await self._active_driver().mouse_drag(page_id, x1=x1, y1=y1, x2=x2, y2=y2)

    async def mouse_down(self, page_id: str, *, button: str = "left") -> dict[str, Any]:
        return await self._active_driver().mouse_down(page_id, button=button)

    async def mouse_up(self, page_id: str, *, button: str = "left") -> dict[str, Any]:
        return await self._active_driver().mouse_up(page_id, button=button)

    async def screenshot(
        self,
        page_id: str,
        *,
        path: str,
        full_page: bool = False,
        clip: dict[str, float] | None = None,
        viewport_width: int | None = None,
        viewport_height: int | None = None,
        device_scale_factor: float | None = None,
    ) -> dict[str, Any]:
        return await self._active_driver().screenshot(
            page_id,
            path=path,
            full_page=full_page,
            clip=clip,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            device_scale_factor=device_scale_factor,
        )

    async def save_pdf(self, page_id: str, *, path: str) -> dict[str, Any]:
        return await self._active_driver().save_pdf(page_id, path=path)

    async def setup_dialog_handler(
        self,
        page_id: str,
        *,
        default_action: str = "accept",
        default_prompt_text: str | None = None,
    ) -> dict[str, Any]:
        return await self._active_driver().setup_dialog_handler(
            page_id,
            default_action=default_action,
            default_prompt_text=default_prompt_text,
        )

    async def handle_dialog(
        self,
        page_id: str,
        *,
        accept: bool,
        prompt_text: str | None = None,
        current: bool = False,
    ) -> dict[str, Any]:
        return await self._active_driver().handle_dialog(
            page_id, accept=accept, prompt_text=prompt_text, current=current
        )

    async def remove_dialog_handler(self, page_id: str) -> dict[str, Any]:
        return await self._active_driver().remove_dialog_handler(page_id)

    async def start_tracing(
        self,
        page_id: str,
        *,
        screenshots: bool = True,
        snapshots: bool = True,
        sources: bool = False,
    ) -> dict[str, Any]:
        return await self._active_driver().start_tracing(
            page_id,
            screenshots=screenshots,
            snapshots=snapshots,
            sources=sources,
        )

    async def add_trace_chunk(self, page_id: str, *, title: str | None = None) -> dict[str, Any]:
        return await self._active_driver().add_trace_chunk(page_id, title=title)

    async def stop_tracing(self, page_id: str, *, path: str | None = None) -> dict[str, Any]:
        return await self._active_driver().stop_tracing(page_id, path=path)

    async def start_video(
        self, page_id: str, *, width: int | None = None, height: int | None = None
    ) -> dict[str, Any]:
        return await self._active_driver().start_video(page_id, width=width, height=height)

    async def stop_video(self, page_id: str, *, path: str | None = None) -> dict[str, Any]:
        return await self._active_driver().stop_video(page_id, path=path)

    async def search(self, *, query: str, engine: str = "duckduckgo") -> dict[str, Any]:
        return await self.new_tab(
            url=PlaywrightDriver.build_search_url(query, engine), wait_until="load"
        )

    async def _require_locator(self, page_id: str, ref: str):
        state = self._snapshot_registry.get(page_id)
        if state is None:
            error = NoSnapshotContextError()
            error.payload = {
                "execution_state": "not_started",
                "reference": {"page_id": page_id, "snapshot_id": None},
            }
            raise error
        details = {
            "page_id": page_id,
            "snapshot_id": state.snapshot_id,
            "captured_at": state.captured_at,
        }
        locator = self._ref_resolver.build_locator_spec(ref, state.refs)
        if locator is None:
            normalized = self._ref_resolver.parse_ref(ref)
            error = (
                InvalidInputError(f"Invalid ref: {ref}")
                if normalized is None
                else RefNotFoundError()
            )
            error.payload = {"execution_state": "not_started", "reference": details}
            raise error
        current = await self._active_driver().get_page_summary(page_id)
        if current["url"] != state.captured_url:
            error = StaleSnapshotError(
                "Page URL changed since the snapshot. Capture a new snapshot before acting."
            )
            error.payload = {
                "execution_state": "not_started",
                "failure_kind": "page_changed",
                "reference": details,
            }
            raise error
        return locator

    async def _scroll_page_to_bottom(self, page_id: str) -> None:
        previous_height: int | None = None
        stable_rounds = 0
        for _ in range(self.READ_SCROLL_MAX_ROUNDS):
            before_payload = await self.evaluate(
                page_id,
                """() => ({
                    height: Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)
                })""",
            )
            current_height = int((before_payload.get("result") or {}).get("height") or 0)
            await self.evaluate(
                page_id,
                """() => {
                    const height = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
                    window.scrollTo(0, height);
                    return height;
                }""",
            )
            await self.wait(page_id, seconds=self.READ_SCROLL_PAUSE_MS / 1000.0)
            after_payload = await self.evaluate(
                page_id,
                """() => ({
                    height: Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)
                })""",
            )
            new_height = int((after_payload.get("result") or {}).get("height") or 0)
            if previous_height is None:
                previous_height = current_height
            if new_height <= previous_height:
                stable_rounds += 1
                if stable_rounds >= self.READ_SCROLL_STABLE_ROUNDS:
                    return
            else:
                stable_rounds = 0
                previous_height = new_height

    async def _activate_driver(self, driver_name: str, *, reason: str) -> None:
        async with self._rebind_lock:
            if self._driver_name == driver_name and self._driver is not None:
                return
            old_driver_name = self._driver_name
            logger.info(
                "Rebinding driver from=%s to=%s reason=%s",
                old_driver_name or "none",
                driver_name,
                reason,
            )
            records, active_by_agent = await self._tabs.snapshot_state()
            if old_driver_name == "extension":
                await self._stop_driver_for_transition("extension")
            elif old_driver_name == "playwright":
                await self._stop_driver_for_transition("playwright")
            self._driver = None
            self._driver_name = None
            if driver_name == "extension":
                await self._extension.ensure_started()
                self._driver = self._extension
            else:
                await self._playwright.ensure_started()
                self._driver = self._playwright
            self._driver_name = driver_name
            self._snapshot_registry.clear()
            await self._tabs.clear_snapshot_state()
            state_reset = False
            if records:
                state_reset = True
                reopened: list[tuple[TabRecord, dict[str, Any]]] = []
                for record in records:
                    reopened_page = await self._driver.new_tab(
                        page_id=record.page_id,
                        url=record.url,
                        wait_until="load",
                        timeout_seconds=self.READ_NAVIGATION_TIMEOUT_SECONDS,
                    )
                    reopened.append((record, reopened_page))
                for record, reopened_page in reopened:
                    await self._tabs.update_tab(
                        record.page_id,
                        url=str(reopened_page.get("url") or record.url),
                        title=str(reopened_page.get("title") or record.title),
                    )
                for agent_id, page_id in active_by_agent.items():
                    try:
                        await self._tabs.set_active_tab(agent_id, page_id)
                        await self._driver.switch_tab(page_id)
                    except Exception:
                        pass
            meta = {
                "driver": self._driver_name,
                "driver_reason": reason,
            }
            self._runtime_meta.set(meta)
            if old_driver_name and old_driver_name != driver_name:
                self._stability.driver_switches += 1
                self._last_transition = {
                    "driver_changed_from": old_driver_name,
                    "driver_changed_to": driver_name,
                    "driver_reason": reason,
                    "state_reset": state_reset,
                }
                meta.update(self._last_transition)
            logger.info(
                "Driver rebound active=%s restored_tabs=%d state_reset=%s",
                self._driver_name,
                len(records),
                state_reset,
            )

    async def _stop_driver_for_transition(self, driver_name: str | None) -> None:
        try:
            if driver_name == "extension":
                await self._extension.stop()
            elif driver_name == "playwright":
                await self._playwright.stop()
        except Exception as exc:
            self._stability.cleanup_failures += 1
            self._stability.last_cleanup_error = str(exc)
            logger.warning("Driver stop failed for %s during transition: %s", driver_name, exc)

    async def _watch_extension_changes(self) -> None:
        try:
            while True:
                await self._extension_hub.wait_for_change()
                session = self._extension_hub.session
                target: str | None = None
                reason: str | None = None
                if session is not None and session.hello.is_usable():
                    if self._driver_name != "extension":
                        target = "extension"
                        reason = "extension-connected"
                elif self._driver_name == "extension":
                    logger.warning(
                        "Extension disconnected while extension driver is active; holding driver until next command"
                    )
                if not target:
                    continue
                try:
                    if self._command_depth == 0:
                        await self._activate_driver(target, reason=reason or "rebind")
                    else:
                        self._pending_driver = target
                        self._pending_reason = reason
                except Exception:
                    self._pending_driver = None
                    self._pending_reason = None
        except asyncio.CancelledError:
            return

    async def _maybe_apply_pending_rebind(self) -> None:
        if self._isolated:
            return
        if self._command_depth != 0:
            return
        if not self._pending_driver:
            return
        target = self._pending_driver
        reason = self._pending_reason or "pending-rebind"
        self._pending_driver = None
        self._pending_reason = None
        await self._activate_driver(target, reason=reason)

    @asynccontextmanager
    async def isolated_context(
        self, options: ContextOptions, tabs: TabRegistry
    ) -> AsyncIterator[BrowserService]:
        if self._command_depth:
            raise OperationFailedError(
                "An isolated context can start only while the browser is idle."
            )
        await self.begin_command("batch")
        try:
            if self._command_depth != 1:
                raise OperationFailedError(
                    "The browser became busy while starting an isolated context."
                )
            # The disposable context borrows managed Chrome without rebinding
            # the shared workspace or replacing its extension tabs.
            await self._playwright.ensure_started()
            driver = await self._playwright.create_isolated_driver(options)
            service = BrowserService(tabs=tabs)
            service._isolated = True
            service._playwright = driver
            service._driver = driver
            service._driver_name = "playwright"
            try:
                yield service
            finally:
                await driver.stop()
        finally:
            await self.end_command()

    def _active_driver(self) -> BrowserDriver:
        if self._driver is None:
            raise OperationFailedError("Browser backend is not started.")
        return self._driver

    def _next_page_id(self) -> str:
        self._page_counter += 1
        return f"page_{self._page_counter:04d}"
