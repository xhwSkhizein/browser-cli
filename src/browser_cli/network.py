"""Shared network record models, filtering, and buffering."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from browser_cli.errors import InvalidInputError

STATIC_RESOURCE_TYPES = frozenset({"image", "stylesheet", "script", "font", "media"})
DEFAULT_NETWORK_RECENT_LIMIT = 200
DEFAULT_NETWORK_CAPTURE_LIMIT = 200
MAX_REQUEST_JSON_BYTES = 128 * 1024


def _json_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or (number.is_integer() and abs(number) > 2**53 - 1):
        raise ValueError("Unsupported JSON number.")
    return number


def _read_json(text: str) -> Any:
    if len(text) > MAX_REQUEST_JSON_BYTES or len(text.encode("utf-8")) > MAX_REQUEST_JSON_BYTES:
        raise ValueError("JSON exceeds the request body size limit.")
    return json.loads(
        text, parse_float=_json_number, parse_int=_json_number, parse_constant=_json_number
    )


def parse_request_json_conditions(raw: Any) -> tuple[tuple[tuple[str, ...], Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > 16:
        raise InvalidInputError("request_json_eq requires up to 16 JSON pointer and value pairs.")
    conditions = []
    for pair in raw:
        if (
            not isinstance(pair, list | tuple)
            or len(pair) != 2
            or not all(isinstance(arg, str) for arg in pair)
        ):
            raise InvalidInputError(
                "Each request body condition requires a JSON pointer and a JSON value."
            )
        pointer, encoded = pair
        if (
            len(pointer) > 512
            or (pointer and not pointer.startswith("/"))
            or re.search(r"~(?![01])", pointer)
        ):
            raise InvalidInputError("Invalid JSON pointer in request body condition.")
        try:
            value = _read_json(encoded)
        except (ValueError, RecursionError) as exc:
            raise InvalidInputError(
                "Invalid or oversized JSON value in request body condition."
            ) from exc
        path = tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:])
        conditions.append((path, value))
    return tuple(conditions)


def _json_equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _json_equal(actual[key], expected[key]) for key in actual
        )
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            _json_equal(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return actual == expected


def _matches_json_body(body: Any, conditions: tuple[tuple[tuple[str, ...], Any], ...]) -> bool:
    if not isinstance(body, str):
        return False
    try:
        document = _read_json(body)
        for path, expected in conditions:
            value = document
            for part in path:
                if isinstance(value, dict):
                    value = value[part]
                elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", part):
                    value = value[int(part)]
                else:
                    return False
            if not _json_equal(value, expected):
                return False
    except (ValueError, KeyError, IndexError, RecursionError):
        return False
    return True


@dataclass(slots=True, frozen=True)
class NetworkRecordFilter:
    url_contains: str | None = None
    url_regex: str | None = None
    method: str | None = None
    status: int | None = None
    resource_type: str | None = None
    mime_contains: str | None = None
    include_static: bool = False
    request_json_eq: list[list[str]] | None = None
    after_sequence: int | None = None
    _compiled_url_regex: re.Pattern[str] | None = field(init=False, default=None, repr=False)
    _json_conditions: tuple[tuple[tuple[str, ...], Any], ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        compiled = re.compile(self.url_regex) if self.url_regex else None
        object.__setattr__(self, "_compiled_url_regex", compiled)
        object.__setattr__(
            self, "_json_conditions", parse_request_json_conditions(self.request_json_eq)
        )

    def matches(self, record: dict[str, Any], *, before_response: bool = False) -> bool:
        if (
            self.after_sequence is not None
            and record.get("start_sequence", 0) <= self.after_sequence
        ):
            return False
        resource_type = str(record.get("resource_type") or "")
        if not self.include_static and is_static_resource_type(resource_type):
            return False
        url = str(record.get("url") or "")
        if self.url_contains and self.url_contains not in url:
            return False
        if self._compiled_url_regex and self._compiled_url_regex.search(url) is None:
            return False
        if self.method and str(record.get("method") or "").upper() != self.method.upper():
            return False
        if self.resource_type and resource_type != self.resource_type:
            return False
        if not before_response:
            if self.status is not None and int(record.get("status") or 0) != self.status:
                return False
            if (
                self.mime_contains
                and self.mime_contains.lower() not in str(record.get("mime_type") or "").lower()
            ):
                return False
        return not self._json_conditions or _matches_json_body(
            record.get("request_post_data"), self._json_conditions
        )


def is_static_resource_type(resource_type: str | None) -> bool:
    return str(resource_type or "").lower() in STATIC_RESOURCE_TYPES


@dataclass(slots=True)
class _NetworkWaiter:
    record_filter: NetworkRecordFilter
    future: asyncio.Future[dict[str, Any]]


class NetworkRecordStore:
    """Keep a bounded recent buffer plus an explicit capture-session buffer."""

    def __init__(
        self,
        *,
        recent_limit: int = DEFAULT_NETWORK_RECENT_LIMIT,
        capture_limit: int = DEFAULT_NETWORK_CAPTURE_LIMIT,
    ) -> None:
        self._recent_records: deque[dict[str, Any]] = deque(maxlen=recent_limit)
        self._captured_records: deque[dict[str, Any]] = deque(maxlen=capture_limit)
        self._waiters: list[_NetworkWaiter] = []
        self._capturing = False
        self.dropped_through = 0

    @property
    def capturing(self) -> bool:
        return self._capturing

    def start_capture(self) -> None:
        self._captured_records.clear()
        self._capturing = True

    def stop_capture(self) -> None:
        self._capturing = False

    def find_request(self, request_id: str) -> dict[str, Any] | None:
        for records in (self._recent_records, self._captured_records):
            for record in reversed(records):
                if record.get("request_id") == request_id:
                    return {key: record.get(key) for key in ("method", "url", "request_post_data")}
        return None

    def clear(self) -> None:
        self._recent_records.clear()
        self._captured_records.clear()
        for waiter in self._waiters:
            if waiter.future.done():
                continue
            waiter.future.cancel()
        self._waiters.clear()

    def add_record(self, record: dict[str, Any]) -> None:
        if self._recent_records and len(self._recent_records) == self._recent_records.maxlen:
            self.dropped_through = max(
                self.dropped_through, self._recent_records[0].get("start_sequence", 0)
            )
        self._recent_records.append(record)
        if self._capturing:
            self._captured_records.append(record)
        remaining_waiters: list[_NetworkWaiter] = []
        for waiter in self._waiters:
            if waiter.future.done():
                continue
            if waiter.record_filter.matches(record):
                waiter.future.set_result(record)
                continue
            remaining_waiters.append(waiter)
        self._waiters = remaining_waiters

    def get_captured_records(
        self,
        *,
        record_filter: NetworkRecordFilter,
        clear: bool = True,
    ) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        if not clear:
            for record in self._captured_records:
                if record_filter.matches(record):
                    matched.append(record)
            return matched
        retained: deque[dict[str, Any]] = deque(maxlen=self._captured_records.maxlen)
        for record in self._captured_records:
            if record_filter.matches(record):
                matched.append(record)
                continue
            retained.append(record)
        self._captured_records = retained
        return matched

    async def wait_for_record(
        self,
        *,
        record_filter: NetworkRecordFilter,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        for record in reversed(self._recent_records):
            if record_filter.matches(record):
                return record
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        waiter = _NetworkWaiter(record_filter=record_filter, future=future)
        self._waiters.append(waiter)
        try:
            return await asyncio.wait_for(future, timeout=timeout_seconds)
        finally:
            self._waiters = [item for item in self._waiters if item.future is not future]
