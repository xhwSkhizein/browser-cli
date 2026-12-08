from __future__ import annotations

import pytest

from browser_cli.daemon import request_registry
from browser_cli.errors import OperationFailedError


def test_tracking_capacity_retains_active_claims_and_expires_only_finished_ids(monkeypatch):
    now = 100.0
    monkeypatch.setattr(request_registry.time, "monotonic", lambda: now)
    registry = request_registry.RequestRegistry(limit=2, ttl_seconds=10)
    active = registry.register("first", "send", "eval")
    active.dispatched("page-a")
    finished = registry.register("second", "send", "click")
    registry.finish("second", finished)

    assert registry.get("third", "send") is None
    assert active.snapshot()["phase"] == "dispatch_started"
    with pytest.raises(OperationFailedError) as error:
        registry.register("first", "send", "eval")
    assert error.value.error_code == "REQUEST_ID_IN_USE"
    with pytest.raises(OperationFailedError) as error:
        registry.register("third", "send", "eval")
    assert error.value.error_code == "REQUEST_TRACKING_FULL"

    now += 11
    assert registry.get("second", "send") is None
    assert registry.get("first", "send") is active
    assert registry.register("second", "send", "click") is not finished
