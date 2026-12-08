"""Agent visibility-domain helpers."""

from __future__ import annotations

import os

from browser_cli.constants import DEFAULT_PUBLIC_AGENT_ID

AGENT_ID_ENV = "X_AGENT_ID"


def configured_agent_id() -> str | None:
    return os.environ.get(AGENT_ID_ENV, "").strip() or None


def resolve_agent_id() -> str:
    return configured_agent_id() or DEFAULT_PUBLIC_AGENT_ID
