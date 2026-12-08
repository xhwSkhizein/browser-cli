"""Build an editable template from an explicitly selected request record."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from browser_cli.errors import InvalidInputError, OperationFailedError
from browser_cli.network import MAX_REQUEST_JSON_BYTES

_PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_SENSITIVE_NAME = re.compile(
    r"(?:token|key|secret|signature|sig|password|credential|sessionid|authorization|cookie)s?$"
)
_SENSITIVE_VALUE = re.compile(
    r"^(?:bearer\s|basic\s|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$)", re.I
)


def _sensitive_name(name: str) -> bool:
    return bool(
        _SENSITIVE_NAME.search(re.sub(r"[^a-z0-9]", "", name.casefold()))
    ) or name.casefold() in {"session", "sid"}


def _contains_sensitive(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_sensitive_name(key) or _contains_sensitive(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_sensitive(item) for item in value)
    return isinstance(value, str) and bool(_SENSITIVE_VALUE.match(value))


def _type(value: Any) -> str:
    if value is None:
        return "null"
    return {
        bool: "boolean",
        str: "string",
        int: "number",
        float: "number",
        list: "array",
        dict: "object",
    }[type(value)]


def _body_path(pointer: str) -> tuple[str, ...]:
    if (pointer and not pointer.startswith("/")) or re.search(r"~(?![01])", pointer):
        raise InvalidInputError("Body selections require valid JSON pointers.")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:])


@dataclass(frozen=True, slots=True)
class FieldSelection:
    key: str
    path: tuple[str, ...]
    parameter: str | None


def _selections(raw: Any, *, body: bool = False) -> list[FieldSelection]:
    if not isinstance(raw, dict) or len(raw) > 64:
        raise InvalidInputError(
            "Template selections require an object with at most 64 fields per section."
        )
    fields: list[FieldSelection] = []
    for key, rule in raw.items():
        if not isinstance(key, str) or len(key) > 512 or (not body and not key):
            raise InvalidInputError("Invalid field name in request template specification.")
        path = _body_path(key) if body else (key,)
        if body and any(
            path[: len(field.path)] == field.path or field.path[: len(path)] == path
            for field in fields
        ):
            raise InvalidInputError("Body selections cannot include overlapping JSON pointers.")
        parameter = None
        if rule != "keep":
            if not isinstance(rule, dict) or set(rule) != {"parameter"}:
                raise InvalidInputError(
                    'Use "keep" or an object with a parameter name for each field.'
                )
            parameter = rule["parameter"]
            if not isinstance(parameter, str) or _PARAMETER.fullmatch(parameter) is None:
                raise InvalidInputError("Invalid request template parameter name.")
        fields.append(FieldSelection(key, path, parameter))
    return fields


def _select(value: Any, path: tuple[str, ...]) -> Any:
    for part in path:
        if isinstance(value, dict):
            value = value[part]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", part):
            value = value[int(part)]
        else:
            raise KeyError(part)
    return value


def _project(
    source: Any, fields: list[FieldSelection], parameters: dict[str, str]
) -> dict[str, Any]:
    result = {}
    for field in fields:
        try:
            value = _select(source, field.path)
        except (KeyError, IndexError) as exc:
            raise InvalidInputError(
                "A selected field is missing from the captured request."
            ) from exc
        if field.parameter is not None:
            kind = _type(value)
            if parameters.setdefault(field.parameter, kind) != kind:
                raise InvalidInputError(
                    "A parameter cannot be shared by fields of different types."
                )
            result[field.key] = {"parameter": field.parameter}
        else:
            if any(_sensitive_name(part) for part in field.path) or _contains_sensitive(value):
                raise InvalidInputError(
                    "A selected field may contain credentials. Use a parameter or omit the field."
                )
            result[field.key] = {"value": value}
    return result


@dataclass(frozen=True, slots=True)
class TemplateSelection:
    query: list[FieldSelection]
    body: list[FieldSelection]

    @classmethod
    def from_dict(cls, raw: Any) -> TemplateSelection:
        if not isinstance(raw, dict) or raw.keys() - {"query", "body"}:
            raise InvalidInputError(
                "A request template specification accepts query and body sections."
            )
        return cls(_selections(raw.get("query", {})), _selections(raw.get("body", {}), body=True))

    def build(self, record: dict[str, Any]) -> dict[str, Any]:
        method = str(record.get("method") or "").upper()
        if method not in {"GET", "POST"}:
            raise OperationFailedError(
                "Templates support GET and JSON POST requests.",
                error_code="NETWORK_TEMPLATE_UNSUPPORTED",
            )
        try:
            url = urlsplit(str(record.get("url") or ""))
            if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
                raise ValueError
            if any(_sensitive_name(part.split("=")[0]) for part in unquote(url.path).split("/")):
                raise ValueError
            query = {
                name: values[0] if len(values) == 1 else values
                for name, values in parse_qs(
                    url.query, keep_blank_values=True, max_num_fields=1024
                ).items()
            }
        except ValueError as exc:
            raise OperationFailedError(
                "The recorded URL is unsupported or may contain credentials in its path.",
                error_code="NETWORK_TEMPLATE_UNSUPPORTED",
            ) from exc
        body = None
        if method == "POST":
            encoded = record.get("request_post_data")
            try:
                if (
                    not isinstance(encoded, str)
                    or len(encoded.encode("utf-8")) > MAX_REQUEST_JSON_BYTES
                ):
                    raise ValueError
                body = json.loads(encoded)
                json.dumps(body, allow_nan=False)
            except (ValueError, RecursionError) as exc:
                raise OperationFailedError(
                    "The captured POST request needs a supported JSON body.",
                    error_code="NETWORK_TEMPLATE_UNSUPPORTED",
                ) from exc
        elif self.body:
            raise InvalidInputError("A GET template cannot select body fields.")
        parameters: dict[str, str] = {}
        template: dict[str, Any] = {
            "version": 1,
            "method": method,
            "origin": f"{url.scheme}://{url.netloc}",
            "path": url.path or "/",
            "query": _project(query, self.query, parameters),
            "parameters": parameters,
        }
        if method == "POST":
            template["content_type"] = "application/json"
            template["body_fields"] = _project(body, self.body, parameters)
        return template
