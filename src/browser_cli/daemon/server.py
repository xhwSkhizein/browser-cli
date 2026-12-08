"""Daemon server entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time

from browser_cli import __version__
from browser_cli.browser.models import default_headless
from browser_cli.constants import get_app_paths

from .app import BrowserDaemonApp
from .models import DaemonRequest, DaemonResponse
from .transport import (
    DAEMON_RUNTIME_VERSION,
    ensure_run_dir,
    remove_run_info,
    safe_remove_socket,
    write_run_info,
)

logger = logging.getLogger(__name__)
_STREAM_LIMIT = 32 * 1024 * 1024


class BrowserDaemonServer:
    def __init__(self, app: BrowserDaemonApp | None = None) -> None:
        self._app = app or BrowserDaemonApp()
        self._server: asyncio.AbstractServer | None = None

    async def serve(self) -> None:
        app_paths = get_app_paths()
        logger.info("Starting Browser CLI daemon")
        loop = asyncio.get_running_loop()
        installed_signal_handlers: list[signal.Signals] = []
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                loop.add_signal_handler(sig, self._app.state.shutdown_event.set)
                installed_signal_handlers.append(sig)
            except (NotImplementedError, RuntimeError):
                pass
        ensure_run_dir()
        if app_paths.socket_path.exists():
            safe_remove_socket(app_paths.socket_path)
        try:
            await self._app.state.browser_service.ensure_extension_listener_started()
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                path=str(app_paths.socket_path),
                limit=_STREAM_LIMIT,
            )
            with contextlib.suppress(OSError):
                os.chmod(app_paths.socket_path, 0o600)
            write_run_info(
                {
                    "transport": "unix",
                    "socket": str(app_paths.socket_path),
                    "pid": os.getpid(),
                    "pgid": os.getpgrp(),
                    "home": str(app_paths.home),
                    "started_at": time.time(),
                    "package_version": __version__,
                    "runtime_version": DAEMON_RUNTIME_VERSION,
                    "extension_host": app_paths.extension_host,
                    "extension_port": app_paths.extension_port,
                    "extension_ws_url": app_paths.extension_ws_url,
                    "headless": default_headless(),
                }
            )
            logger.info("Browser CLI daemon listening on %s", app_paths.socket_path)
            await self._app.state.shutdown_event.wait()
        finally:
            logger.info("Stopping Browser CLI daemon")
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
                self._server = None
            await self._app.state.browser_service.stop()
            remove_run_info()
            with contextlib.suppress(FileNotFoundError):
                safe_remove_socket(app_paths.socket_path)
            for sig in installed_signal_handlers:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Answer one request and close its connection even when interrupted."""
        request = None
        try:
            try:
                raw = await reader.readline()
                if not raw:
                    return
                payload = json.loads(raw.decode("utf-8"))
                request = DaemonRequest.from_dict(payload)
                response = await self._app.execute(request)
            except asyncio.CancelledError:
                response = DaemonResponse.failure(
                    error_code="OPERATION_CANCELLED",
                    error_message="The daemon request was interrupted. Earlier browser effects may have completed.",
                    execution_state="unknown",
                    meta={
                        "action": request.action,
                        "agent_id": request.agent_id,
                        "request_id": request.request_id,
                    }
                    if request
                    else {},
                )
            except Exception as exc:  # pragma: no cover
                response = DaemonResponse.failure(
                    error_code="DAEMON_PROTOCOL_ERROR",
                    error_message=str(exc),
                    execution_state="not_started" if request is None else "unknown",
                )
            try:
                data = response.to_dict()
                if request and request.action == "snapshot" and request.args.get("max_bytes"):
                    wire = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                else:
                    wire = json.dumps(data)
                writer.write((wire + "\n").encode("utf-8"))
                await writer.drain()
            except (ConnectionError, OSError):
                # Disconnect is not remote cancellation. An owned-page close can
                # interrupt this task only after the browser confirms destruction.
                logger.debug("Client disconnected before the daemon response was delivered")
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
