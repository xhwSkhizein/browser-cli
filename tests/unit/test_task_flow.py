from pathlib import Path
from unittest.mock import Mock

from browser_cli.task_runtime.client import BrowserCliTaskClient
from browser_cli.task_runtime.flow import Flow
from browser_cli.task_runtime.models import FlowContext, SnapshotRef, SnapshotResult


def test_open_invalidates_cached_ref_from_previous_page(tmp_path: Path) -> None:
    client = Mock(spec=BrowserCliTaskClient)
    client.snapshot.side_effect = (
        SnapshotResult("a", "a-snapshot", "", (SnapshotRef("@a", "button", "Preview"),)),
        SnapshotResult("b", "b-snapshot", "", (SnapshotRef("@b", "button", "Preview"),)),
    )
    flow = Flow(
        client=client,
        context=FlowContext(tmp_path / "task.py", tmp_path, tmp_path / "artifacts"),
    )

    flow.open("https://example.test/a")
    assert flow.snapshot_find(role="button", name="Preview") == "@a"
    assert flow.snapshot_find(role="button", name="Preview") == "@a"
    assert client.snapshot.call_count == 1

    flow.open("https://example.test/b")
    assert flow.snapshot_find(role="button", name="Preview") == "@b"
    assert flow.last_snapshot().page_id == "b"
    assert client.snapshot.call_count == 2
