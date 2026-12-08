"""Bounded progress records for explicitly tracked browser actions."""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass

from browser_cli.errors import InvalidInputError, OperationFailedError

_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def validate_tracking_id(value: str) -> None:
    if not isinstance(value, str) or not _REQUEST_ID.fullmatch(value):
        raise InvalidInputError(
            "Request ID must have 1–128 characters using letters, digits, _ . : or -."
        )


@dataclass(slots=True)
class RequestProgress:
    request_id: str
    action: str
    accepted_at: float
    phase: str = "accepted"
    page_id: str | None = None
    execution_state: str = "not_started"
    error_code: str | None = None
    failure_kind: str | None = None
    cleanup_failed: bool = False
    finished_at: float | None = None

    def dispatched(self, page_id: str) -> None:
        self.page_id = page_id
        self.phase = "dispatch_started"
        self.execution_state = "unknown"

    def snapshot(self) -> dict[str, object]:
        return {**asdict(self), "tracked": True}


class RequestRegistry:
    def __init__(self, *, limit: int = 1000, ttl_seconds: float = 1800) -> None:
        self._records: dict[tuple[str, str], RequestProgress] = {}
        self._expires: dict[tuple[str, str], float] = {}
        self._limit = limit
        self._ttl_seconds = ttl_seconds

    def _prune(self) -> None:
        now = time.monotonic()
        for key, expiry in list(self._expires.items()):
            if expiry <= now:
                del self._expires[key]
                del self._records[key]

    def register(self, agent_id: str, request_id: str, action: str) -> RequestProgress:
        validate_tracking_id(request_id)
        self._prune()
        key = agent_id, request_id
        if key in self._records:
            raise OperationFailedError(
                "This request ID is already recorded. Query browser-cli request-status before continuing.",
                error_code="REQUEST_ID_IN_USE",
            )
        if len(self._records) >= self._limit:
            raise OperationFailedError(
                "Tracked request storage is full.", error_code="REQUEST_TRACKING_FULL"
            )
        progress = RequestProgress(request_id, action, time.time())
        self._records[key] = progress
        return progress

    def get(self, agent_id: str, request_id: str) -> RequestProgress | None:
        self._prune()
        return self._records.get((agent_id, request_id))

    def finish(self, agent_id: str, progress: RequestProgress) -> None:
        progress.finished_at = time.time()
        self._expires[agent_id, progress.request_id] = time.monotonic() + self._ttl_seconds
