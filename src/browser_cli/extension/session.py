"""Extension WebSocket session and hub."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import inspect
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

import websockets
from websockets.datastructures import Headers
from websockets.http11 import Request, Response
from websockets.protocol import State
from websockets.server import ServerConnection

from browser_cli.constants import get_app_paths
from browser_cli.errors import ActionTimeoutError, ExtensionPortInUseError, OperationFailedError

from .protocol import (
    MAX_RESPONSE_CHUNK_INDEX,
    ExtensionArtifactBegin,
    ExtensionArtifactChunk,
    ExtensionArtifactEnd,
    ExtensionHello,
    ExtensionRequest,
    ExtensionResponse,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _ArtifactBuffer:
    descriptor: ExtensionArtifactBegin
    chunks: list[str] = field(default_factory=list)

    def append(self, chunk: str) -> None:
        self.chunks.append(chunk)

    def to_payload(self) -> dict[str, Any]:
        content = base64.b64decode("".join(self.chunks).encode("ascii"))
        return {
            "artifact_id": self.descriptor.artifact_id,
            "artifact_kind": self.descriptor.artifact_kind,
            "mime_type": self.descriptor.mime_type,
            "encoding": self.descriptor.encoding,
            "filename": self.descriptor.filename,
            "page_id": self.descriptor.page_id,
            "metadata": dict(self.descriptor.metadata),
            "content": content,
        }


@dataclass(slots=True)
class _ResponseChunkBuffer:
    chunks: dict[int, str] = field(default_factory=dict)

    def append(self, index: int, chunk: str) -> None:
        self.chunks[index] = chunk

    def assemble(self) -> str:
        if not self.chunks:
            return ""
        indexes = sorted(self.chunks)
        min_index = indexes[0]
        max_index = indexes[-1]
        if min_index != 0 or len(indexes) != max_index + 1:
            raise OperationFailedError(
                "Extension response chunks are incomplete; "
                f"received {len(indexes)} chunks covering {min_index}..{max_index}",
                error_code="EXTENSION_RESPONSE_CHUNK_INCOMPLETE",
            )
        return "".join(self.chunks[index] for index in indexes)


def _parse_response_chunk_index(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        raise OperationFailedError(
            f"Extension response chunk index is invalid: {raw!r}",
            error_code="EXTENSION_RESPONSE_CHUNK_INVALID",
        )
    try:
        index = int(raw)
    except (TypeError, ValueError) as exc:
        raise OperationFailedError(
            f"Extension response chunk index is invalid: {raw!r}",
            error_code="EXTENSION_RESPONSE_CHUNK_INVALID",
        ) from exc
    if index < 0 or index > MAX_RESPONSE_CHUNK_INDEX:
        raise OperationFailedError(
            f"Extension response chunk index out of bounds: {index}",
            error_code="EXTENSION_RESPONSE_CHUNK_INVALID",
        )
    return index


@dataclass(slots=True)
class ExtensionSession:
    websocket: ServerConnection
    hello: ExtensionHello
    _pending: dict[str, asyncio.Future[ExtensionResponse]] = field(init=False, repr=False)
    _artifact_events: dict[str, asyncio.Event] = field(init=False, repr=False)
    _artifact_buffers: dict[tuple[str, str], _ArtifactBuffer] = field(init=False, repr=False)
    _completed_artifacts: dict[str, list[dict[str, Any]]] = field(init=False, repr=False)
    _response_buffers: dict[str, _ResponseChunkBuffer] = field(init=False, repr=False)
    _lock: asyncio.Lock = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._pending = {}
        self._artifact_events = {}
        self._artifact_buffers = {}
        self._completed_artifacts = {}
        self._response_buffers = {}
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        closed = getattr(self.websocket, "closed", None)
        if isinstance(closed, bool):
            return not closed
        state = getattr(self.websocket, "state", None)
        return state not in {State.CLOSING, State.CLOSED}

    async def send_request(
        self, action: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Wait for one response and bounded artifacts, cleaning request state on exit."""
        if not self.available:
            raise OperationFailedError("Browser CLI extension session is not connected.")
        request = ExtensionRequest(
            id=uuid.uuid4().hex,
            action=action,
            payload=payload or {},
        )
        future: asyncio.Future[ExtensionResponse] = asyncio.get_running_loop().create_future()
        event = asyncio.Event()
        event.set()
        reply_limit = 30.0
        if action == "wait":
            default = 30.0 if request.payload.get("text") else 1.0
            reply_limit = max(reply_limit, float(request.payload.get("seconds") or default) + 5.0)
        elif action in {
            "wait-network",
            "network-wait",
            "verify-text",
            "verify-visible",
            "navigate",
            "reload",
        }:
            reply_limit = max(
                reply_limit, float(request.payload.get("timeout_seconds") or 30.0) + 5.0
            )
        try:
            async with self._lock:
                self._pending[request.id] = future
                self._artifact_events[request.id] = event
                await self.websocket.send(json.dumps(request.to_message()))
            try:
                response = await asyncio.wait_for(future, timeout=reply_limit)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise ActionTimeoutError("extension_reply", reply_limit) from exc
            if not response.ok:
                error = OperationFailedError(
                    response.error_message or f"Extension request failed: {action}",
                    error_code=response.error_code or "EXTENSION_REQUEST_FAILED",
                )
                for key in (
                    "failure_kind",
                    "timeout",
                    "network_wait",
                    "execution_state",
                    "geometry",
                    "navigation",
                ):
                    if key in response.data:
                        error.payload[key] = response.data[key]
                raise error
            try:
                await asyncio.wait_for(event.wait(), timeout=30.0)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise ActionTimeoutError("extension_artifact_transfer", 30.0) from exc
            data = dict(response.data)
            artifacts = self._completed_artifacts.pop(request.id, [])
            if artifacts:
                data["_artifacts"] = artifacts
            return data
        finally:
            self._pending.pop(request.id, None)
            self._artifact_events.pop(request.id, None)
            self._response_buffers.pop(request.id, None)
            self._completed_artifacts.pop(request.id, None)
            for key in list(self._artifact_buffers):
                if key[0] == request.id:
                    self._artifact_buffers.pop(key, None)

    def resolve_response(self, response: ExtensionResponse) -> None:
        future = self._pending.get(response.id)
        if future is None or future.done():
            return
        future.set_result(response)

    def append_response_chunk(self, payload: dict[str, Any]) -> None:
        request_id = str(payload.get("id") or "")
        if not request_id:
            return
        future = self._pending.get(request_id)
        if future is None or future.done():
            self._response_buffers.pop(request_id, None)
            return
        try:
            index = _parse_response_chunk_index(payload.get("index"))
        except OperationFailedError as exc:
            self._response_buffers.pop(request_id, None)
            if not future.done():
                future.set_exception(exc)
            return
        buffer = self._response_buffers.setdefault(request_id, _ResponseChunkBuffer())
        buffer.append(index, str(payload.get("chunk") or ""))
        if not bool(payload.get("final")):
            return
        try:
            assembled = buffer.assemble()
            message = json.loads(assembled)
            if not isinstance(message, dict):
                raise OperationFailedError(
                    "Extension chunked response is not a JSON object.",
                    error_code="EXTENSION_RESPONSE_CHUNK_INVALID",
                )
            response = ExtensionResponse.from_message(message)
            if response.id != request_id:
                raise OperationFailedError(
                    "Extension chunked response id mismatch: "
                    f"expected {request_id}, got {response.id}",
                    error_code="EXTENSION_RESPONSE_CHUNK_INVALID",
                )
        except OperationFailedError as exc:
            self._response_buffers.pop(request_id, None)
            if not future.done():
                future.set_exception(exc)
            return
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            self._response_buffers.pop(request_id, None)
            if not future.done():
                future.set_exception(
                    OperationFailedError(
                        f"Extension chunked response is invalid: {exc}",
                        error_code="EXTENSION_RESPONSE_CHUNK_INVALID",
                    )
                )
            return
        self._response_buffers.pop(request_id, None)
        self.resolve_response(response)

    def fail_all(self, message: str) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(
                    OperationFailedError(message, error_code="EXTENSION_DISCONNECTED")
                )
        self._pending.clear()
        self._artifact_buffers.clear()
        self._completed_artifacts.clear()
        self._response_buffers.clear()
        for event in list(self._artifact_events.values()):
            event.set()
        self._artifact_events.clear()

    def begin_artifact(self, descriptor: ExtensionArtifactBegin) -> None:
        """Buffer artifacts only for live requests, ignoring late transmissions."""
        if descriptor.request_id not in self._pending:
            return
        key = (descriptor.request_id, descriptor.artifact_id)
        self._artifact_buffers[key] = _ArtifactBuffer(descriptor=descriptor)
        event = self._artifact_events.get(descriptor.request_id)
        if event is not None:
            event.clear()

    def append_artifact_chunk(self, chunk: ExtensionArtifactChunk) -> None:
        key = (chunk.request_id, chunk.artifact_id)
        buffer = self._artifact_buffers.get(key)
        if buffer is None:
            return
        buffer.append(chunk.chunk)

    def complete_artifact(self, artifact_end: ExtensionArtifactEnd) -> None:
        key = (artifact_end.request_id, artifact_end.artifact_id)
        buffer = self._artifact_buffers.pop(key, None)
        if buffer is None:
            return
        self._completed_artifacts.setdefault(artifact_end.request_id, []).append(
            buffer.to_payload()
        )
        if not any(
            request_id == artifact_end.request_id
            for request_id, _artifact_id in self._artifact_buffers
        ):
            event = self._artifact_events.get(artifact_end.request_id)
            if event is not None:
                event.set()


class ExtensionHub:
    PROBE_PATH = "/ext"
    STATUS_PATH = "/ext/runtime-status"
    REBUILD_PATH = "/ext/workspace-rebuild"

    def __init__(
        self,
        *,
        status_provider: Callable[[], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
        workspace_rebuild_handler: (
            Callable[[], Awaitable[dict[str, Any]] | dict[str, Any]] | None
        ) = None,
    ) -> None:
        self._server: websockets.server.Serve | None = None
        self._session: ExtensionSession | None = None
        self._session_ready = asyncio.Event()
        self._started = False
        self._lock = asyncio.Lock()
        self._session_changed = asyncio.Event()
        self._status_provider = status_provider
        self._workspace_rebuild_handler = workspace_rebuild_handler

    @property
    def session(self) -> ExtensionSession | None:
        session = self._session
        if session is None or not session.available:
            return None
        return session

    async def ensure_started(self) -> None:
        async with self._lock:
            if self._started:
                return
            app_paths = get_app_paths()
            try:
                self._server = await websockets.serve(
                    self._handle_websocket,
                    host=app_paths.extension_host,
                    port=app_paths.extension_port,
                    ping_interval=None,
                    ping_timeout=None,
                    process_request=self._process_request,
                )
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    raise ExtensionPortInUseError(
                        "Extension listener port is in use: "
                        f"{app_paths.extension_host}:{app_paths.extension_port}"
                    ) from exc
                raise OperationFailedError(f"Extension listener failed to start: {exc}") from exc
            self._started = True
            logger.info(
                "Extension WebSocket listener started on ws://%s:%s%s",
                app_paths.extension_host,
                app_paths.extension_port,
                app_paths.extension_ws_path,
            )

    async def stop(self) -> None:
        async with self._lock:
            session = self._session
            self._session = None
            self._session_ready.clear()
            if session is not None:
                session.fail_all("Extension session closed.")
                with contextlib.suppress(Exception):
                    await session.websocket.close()
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
                self._server = None
            self._started = False
            self._session_changed.set()
            logger.info("Extension WebSocket listener stopped")

    async def wait_for_session(self, timeout_seconds: float) -> ExtensionSession | None:
        try:
            await asyncio.wait_for(self._session_ready.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return None
        return self.session

    async def wait_for_change(self) -> None:
        await self._session_changed.wait()
        self._session_changed.clear()

    def set_status_provider(
        self, provider: Callable[[], Awaitable[dict[str, Any]] | dict[str, Any]] | None
    ) -> None:
        self._status_provider = provider

    def set_workspace_rebuild_handler(
        self, handler: Callable[[], Awaitable[dict[str, Any]] | dict[str, Any]] | None
    ) -> None:
        self._workspace_rebuild_handler = handler

    async def get_runtime_status_payload(self) -> dict[str, Any]:
        if self._status_provider is None:
            return {"ok": False, "error": "status unavailable"}
        payload = self._status_provider()
        if inspect.isawaitable(payload):
            payload = await payload
        return dict(payload)

    async def rebuild_workspace_payload(self) -> dict[str, Any]:
        if self._workspace_rebuild_handler is None:
            return {"ok": False, "error": "workspace rebuild unavailable"}
        payload = self._workspace_rebuild_handler()
        if inspect.isawaitable(payload):
            payload = await payload
        return dict(payload)

    async def _handle_websocket(self, websocket: ServerConnection) -> None:
        hello_payload = json.loads(await websocket.recv())
        if hello_payload.get("type") != "hello":
            await websocket.close(code=4400, reason="Expected hello")
            return
        hello = ExtensionHello.from_message(dict(hello_payload))
        session = ExtensionSession(websocket=websocket, hello=hello)
        self._session = session
        self._session_ready.set()
        self._session_changed.set()
        logger.info(
            "Extension connected: version=%s browser=%s capabilities=%d workspace=%s",
            hello.extension_version,
            hello.browser_version,
            len(hello.capabilities),
            hello.workspace_window_state,
        )
        try:
            async for raw_message in websocket:
                payload = json.loads(raw_message)
                message_type = str(payload.get("type") or "")
                if message_type == "response":
                    session.resolve_response(ExtensionResponse.from_message(dict(payload)))
                elif message_type == "response-chunk":
                    session.append_response_chunk(dict(payload))
                elif message_type == "artifact-begin":
                    session.begin_artifact(ExtensionArtifactBegin.from_message(dict(payload)))
                elif message_type == "artifact-chunk":
                    session.append_artifact_chunk(
                        ExtensionArtifactChunk.from_message(dict(payload))
                    )
                elif message_type == "artifact-end":
                    session.complete_artifact(ExtensionArtifactEnd.from_message(dict(payload)))
                elif message_type == "heartbeat":
                    await websocket.send(json.dumps({"type": "heartbeat-ack"}))
        finally:
            if self._session is session:
                self._session = None
                self._session_ready.clear()
                session.fail_all("Extension disconnected.")
                self._session_changed.set()
                logger.warning(
                    "Extension disconnected: code=%s reason=%s",
                    getattr(websocket, "close_code", None),
                    getattr(websocket, "close_reason", None),
                )

    async def _process_request(
        self, connection_or_path: ServerConnection | str, request_or_headers: Request | Headers
    ) -> Response | None:
        # Support both websockets 12/13 (old API: process_request(path, headers))
        # and websockets 14+ (new API: process_request(connection, request))
        if hasattr(request_or_headers, "headers"):
            # websockets 14+ API: request_or_headers is a Request object
            request = request_or_headers
            path = request.path
            headers = request.headers
        else:
            # websockets 12/13 API: request_or_headers is a Headers object
            path = str(connection_or_path)
            headers = request_or_headers

        if self._is_websocket_upgrade(headers):
            return None
        if path == self.PROBE_PATH:
            return self._build_response(
                HTTPStatus.UPGRADE_REQUIRED,
                b"Browser CLI extension endpoint expects a WebSocket upgrade.\n",
                upgrade="websocket",
            )
        if path == self.STATUS_PATH:
            payload = await self.get_runtime_status_payload()
            body = json.dumps(payload).encode("utf-8")
            return self._build_json_response(HTTPStatus.OK, body)
        if path == self.REBUILD_PATH:
            # websockets only parses GET upgrade requests on this listener, so
            # popup control endpoints must remain body-less GET requests.
            payload = await self.rebuild_workspace_payload()
            body = json.dumps(payload).encode("utf-8")
            return self._build_json_response(HTTPStatus.OK, body)
        return self._build_response(HTTPStatus.NOT_FOUND, b"Not Found\n")

    @staticmethod
    def _is_websocket_upgrade(headers: Headers) -> bool:
        upgrade = headers.get("Upgrade", "")
        connection = headers.get("Connection", "")
        return upgrade.lower() == "websocket" and "upgrade" in connection.lower()

    @staticmethod
    def _build_response(
        status: HTTPStatus,
        body: bytes,
        *,
        upgrade: str | None = None,
    ) -> Response | tuple[int, Headers, bytes]:
        headers = Headers()
        headers["Content-Type"] = "text/plain; charset=utf-8"
        headers["Content-Length"] = str(len(body))
        if upgrade:
            headers["Upgrade"] = upgrade
        # websockets 12/13 expect tuple (status, headers, body)
        # websockets 14+ accepts Response object
        import websockets

        version_tuple = tuple(map(int, websockets.__version__.split(".")[:2]))
        if version_tuple >= (14, 0):
            return Response(int(status), status.phrase, headers, body)
        else:
            return (int(status), headers, body)

    @staticmethod
    def _build_json_response(
        status: HTTPStatus,
        body: bytes,
    ) -> Response | tuple[int, Headers, bytes]:
        headers = Headers()
        headers["Content-Type"] = "application/json; charset=utf-8"
        headers["Content-Length"] = str(len(body))
        version_tuple = tuple(map(int, websockets.__version__.split(".")[:2]))
        if version_tuple >= (14, 0):
            return Response(int(status), status.phrase, headers, body)
        else:
            return (int(status), headers, body)
