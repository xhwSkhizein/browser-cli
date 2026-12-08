from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

from browser_cli import __version__
from browser_cli.commands.reload import run_reload_command
from browser_cli.commands.status import (
    StatusReport,
    collect_status_report,
    run_status_command,
    status_report_to_json_data,
)
from browser_cli.daemon.transport import DAEMON_RUNTIME_VERSION
from browser_cli.errors import DaemonNotAvailableError, OperationFailedError


def _fake_paths(tmp_path: Path):
    class _Paths:
        home = tmp_path / ".browser-cli"
        run_dir = home / "run"
        socket_path = run_dir / "browser-cli.sock"
        run_info_path = run_dir / "daemon.json"
        daemon_log_path = run_dir / "daemon.log"
        artifacts_dir = home / "artifacts"
        extension_host = "127.0.0.1"
        extension_port = 19825
        extension_ws_path = "/ext"

        @property
        def extension_ws_url(self) -> str:
            return f"ws://{self.extension_host}:{self.extension_port}{self.extension_ws_path}"

    return _Paths()


@pytest.mark.parametrize(
    ("connected", "probe_status", "expected"),
    [(False, "fail", "warn"), (True, "fail", "fail"), (True, "pass", "pass")],
)
def test_extension_health_distinguishes_disconnect_from_failed_api_probe(
    tmp_path, connected, probe_status, expected
):
    report = StatusReport(
        overall_status="degraded",
        daemon_state="running",
        runtime={},
        daemon={"state": "running", "pid": 123, "socket_reachable": True},
        backend={
            "active_driver": "extension",
            "browser_started": True,
            "extension_connected": connected,
            "extension_capability_complete": True,
            "extension_runtime_health": {"status": probe_status},
        },
        browser={},
        guidance=[],
    )
    with patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)):
        data = status_report_to_json_data(report)
    assert data["health"]["extension"]["status"] == expected


def test_collect_status_report_when_stopped(tmp_path: Path) -> None:
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.read_run_info", return_value=None),
        patch("browser_cli.commands.status.probe_socket", return_value=False),
    ):
        report = collect_status_report()

    assert report.overall_status == "stopped"
    assert report.daemon_state == "stopped"
    assert any("browser-cli reload" in line for line in report.guidance)


def test_collect_status_report_when_stale_runtime(tmp_path: Path) -> None:
    run_info = {"pid": 123, "package_version": "0.0.0", "runtime_version": "old"}
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.read_run_info", return_value=run_info),
        patch("browser_cli.commands.status.probe_socket", return_value=False),
        patch("pathlib.Path.exists", return_value=True),
    ):
        report = collect_status_report()

    assert report.overall_status == "broken"
    assert report.daemon_state == "stale"


def test_status_json_returns_stable_agent_schema(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("X_AGENT_ID", raising=False)
    run_info = {
        "pid": 4083,
        "package_version": __version__,
        "runtime_version": DAEMON_RUNTIME_VERSION,
    }
    runtime_status = {
        "browser_started": True,
        "active_driver": "extension",
        "profile_source": "extension",
        "profile_dir": None,
        "profile_directory": None,
        "runtime_version": DAEMON_RUNTIME_VERSION,
        "package_version": __version__,
        "extension": {
            "connected": True,
            "capability_complete": True,
            "missing_capabilities": [],
            "details": {
                "connected": True,
                "extension_version": "0.1.2",
                "protocol_version": "1",
                "expected_protocol_version": "1",
                "protocol_compatible": True,
                "capabilities": ["open"],
                "missing_optional_capabilities": ["navigation-diagnostics"],
            },
        },
        "pending_rebind": None,
        "workspace_window_state": {
            "window_id": 91,
            "tab_count": 1,
            "managed_tab_count": 1,
            "binding_state": "stale",
        },
        "tabs": {"count": 1, "busy_count": 0, "records": [], "active_by_agent": {}},
        "presentation": {
            "overall_state": "degraded",
            "summary_reason": "Workspace binding is stale while extension mode is active.",
            "available_actions": [
                "refresh-status",
                "reconnect-extension",
                "rebuild-workspace-binding",
            ],
            "workspace_state": {"binding_state": "stale", "busy_tab_count": 0},
        },
    }
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.read_run_info", return_value=run_info),
        patch("browser_cli.commands.status.probe_socket", return_value=True),
        patch(
            "browser_cli.commands.status.send_command",
            return_value={"ok": True, "data": runtime_status},
        ),
    ):
        payload = json.loads(run_status_command(Namespace(json=True)))

    health = payload["data"]["health"]
    assert set(health) == {"service", "extension", "config_dir", "managed_profile", "output_dir"}
    assert health["service"] == {"status": "pass", "state": "running"}
    assert health["extension"]["connected"] is True
    assert payload == {
        "ok": True,
        "data": {
            "status": "degraded",
            "status_scope": "runtime",
            "health": health,
            "daemon": {"state": "running", "pid": 4083, "socket_reachable": True},
            "backend": {
                "active_driver": "extension",
                "extension_connected": True,
                "extension_capability_complete": True,
                "extension_runtime_health": {},
                "extension_listener": {
                    "host": "127.0.0.1",
                    "port": 19825,
                    "ws_url": "ws://127.0.0.1:19825/ext",
                },
            },
            "browser": {"started": True, "workspace_binding": "stale"},
            "agent_scope": {
                "agent_id": "public",
                "source": "default",
                "visible_tab_count": None,
                "active_page_id": None,
                "empty_reason": "unknown",
                "workspace_tracking_reset": None,
                "next_action": None,
            },
            "versions": {
                "cli": {
                    "package_version": __version__,
                    "runtime_version": DAEMON_RUNTIME_VERSION,
                    "entrypoint": str(Path(sys.argv[0]).absolute()),
                    "interpreter": sys.executable,
                },
                "daemon": {
                    "package_version": __version__,
                    "runtime_version": DAEMON_RUNTIME_VERSION,
                    "source": "live",
                    "compatibility": "compatible",
                },
                "extension": {
                    "package_version": "0.1.2",
                    "protocol_version": "1",
                    "expected_protocol_version": "1",
                    "protocol_compatible": True,
                    "capabilities": ["open"],
                    "missing_required_capabilities": [],
                    "missing_optional_capabilities": ["navigation-diagnostics"],
                },
            },
            "recovery": {
                "recommended_action": "rebuild-workspace-binding",
                "available_actions": [
                    "refresh-status",
                    "reconnect-extension",
                    "rebuild-workspace-binding",
                ],
            },
        },
        "meta": {"action": "status"},
    }


def test_status_reports_recorded_old_daemon_without_restarting_it(tmp_path):
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.probe_socket", return_value=True),
        patch(
            "browser_cli.commands.status.read_run_info",
            return_value={"pid": 99, "runtime_version": "old", "package_version": "0.0.1"},
        ),
        patch("browser_cli.commands.status.send_command") as send,
    ):
        data = json.loads(run_status_command(Namespace(json=True)))["data"]
    assert data["daemon"]["state"] == "incompatible"
    assert data["versions"]["daemon"] == {
        "package_version": "0.0.1",
        "runtime_version": "old",
        "source": "run_info",
        "compatibility": "incompatible",
    }
    assert data["versions"]["extension"]["package_version"] is None
    send.assert_not_called()


def test_collect_status_report_when_managed_backend_is_degraded(tmp_path: Path) -> None:
    run_info = {
        "pid": 123,
        "package_version": __version__,
        "runtime_version": DAEMON_RUNTIME_VERSION,
    }
    runtime_status = {
        "browser_started": True,
        "active_driver": "playwright",
        "profile_source": "managed",
        "profile_dir": str(tmp_path / ".browser-cli/default-profile"),
        "profile_directory": "Default",
        "extension": {
            "connected": False,
            "capability_complete": False,
            "missing_capabilities": ["screenshot", "wait-network"],
        },
        "pending_rebind": None,
        "workspace_window_state": {},
        "tabs": {
            "count": 1,
            "busy_count": 0,
            "records": [{"page_id": "page_0001", "url": "https://example.com", "busy": False}],
            "active_by_agent": {"public": "page_0001"},
        },
        "presentation": {
            "overall_state": "degraded",
            "summary_reason": "Browser CLI is running on Playwright instead of extension mode.",
            "execution_path": {
                "active_driver": "playwright",
                "pending_rebind": None,
                "safe_point_wait": False,
                "last_transition": None,
            },
            "workspace_state": {
                "window_id": None,
                "tab_count": 0,
                "managed_tab_count": 0,
                "binding_state": "absent",
                "busy_tab_count": 0,
            },
            "recovery_guidance": [
                "Agent can continue on the managed profile backend.",
                "Reconnect the extension if real Chrome mode should be restored.",
            ],
            "available_actions": ["refresh-status", "reconnect-extension"],
        },
    }
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.read_run_info", return_value=run_info),
        patch("browser_cli.commands.status.probe_socket", return_value=True),
        patch(
            "browser_cli.commands.status.send_command",
            return_value={"ok": True, "data": runtime_status},
        ),
    ):
        report = collect_status_report()
        text = run_status_command(Namespace())

    assert report.overall_status == "degraded"
    assert report.backend["active_driver"] == "playwright"
    assert report.backend["extension_missing_capabilities"] == "screenshot, wait-network"
    assert "Status:" in text


def test_collect_status_report_uses_daemon_presentation_snapshot(tmp_path: Path) -> None:
    run_info = {
        "pid": 123,
        "package_version": __version__,
        "runtime_version": DAEMON_RUNTIME_VERSION,
    }
    runtime_status = {
        "browser_started": True,
        "active_driver": "playwright",
        "profile_source": "managed",
        "profile_dir": str(tmp_path / ".browser-cli/default-profile"),
        "profile_directory": "Default",
        "extension": {
            "connected": False,
            "capability_complete": False,
            "missing_capabilities": [],
        },
        "pending_rebind": {
            "target": "playwright",
            "reason": "extension-disconnected-waiting-command",
        },
        "workspace_window_state": {
            "window_id": None,
            "tab_count": 0,
            "managed_tab_count": 0,
            "binding_state": "absent",
        },
        "tabs": {"count": 0, "busy_count": 0, "records": [], "active_by_agent": {}},
        "presentation": {
            "overall_state": "recovering",
            "summary_reason": "Extension disconnected; Browser CLI will switch to Playwright at the next safe point.",
            "execution_path": {
                "active_driver": "playwright",
                "pending_rebind": {
                    "target": "playwright",
                    "reason": "extension-disconnected-waiting-command",
                },
                "safe_point_wait": True,
                "last_transition": None,
            },
            "workspace_state": {
                "window_id": None,
                "tab_count": 0,
                "managed_tab_count": 0,
                "binding_state": "absent",
                "busy_tab_count": 0,
            },
            "recovery_guidance": [
                "Agent can continue while Browser CLI waits for the safe-point fallback.",
            ],
            "available_actions": ["refresh-status", "reconnect-extension"],
        },
    }
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.read_run_info", return_value=run_info),
        patch("browser_cli.commands.status.probe_socket", return_value=True),
        patch(
            "browser_cli.commands.status.send_command",
            return_value={"ok": True, "data": runtime_status},
        ),
    ):
        report = collect_status_report()
        text = run_status_command(Namespace())

    assert report.overall_status == "recovering"
    assert report.presentation["summary_reason"].startswith("Extension disconnected")
    assert "Summary:" in text
    assert "Available actions: refresh-status, reconnect-extension" in text


def test_collect_status_report_renders_stability_section(tmp_path: Path) -> None:
    run_info = {
        "pid": 123,
        "package_version": __version__,
        "runtime_version": DAEMON_RUNTIME_VERSION,
    }
    runtime_status = {
        "browser_started": True,
        "active_driver": "extension",
        "profile_source": "extension",
        "profile_dir": None,
        "profile_directory": None,
        "extension": {
            "connected": True,
            "capability_complete": True,
            "missing_capabilities": [],
        },
        "pending_rebind": None,
        "workspace_window_state": {
            "window_id": 91,
            "tab_count": 1,
            "managed_tab_count": 1,
            "binding_state": "tracked",
        },
        "tabs": {"count": 1, "busy_count": 0, "records": [], "active_by_agent": {}},
        "last_transition": None,
        "stability": {
            "active_command": None,
            "command_depth": 0,
            "commands_started": 7,
            "driver_switches": 2,
            "workspace_rebuilds": 1,
            "extension_disconnects": 1,
            "cleanup_failures": 2,
            "last_cleanup_error": "No tab with id: 685338567.",
        },
        "presentation": {
            "overall_state": "degraded",
            "summary_reason": "Browser CLI recorded recent cleanup failures during runtime transitions.",
            "execution_path": {
                "active_driver": "extension",
                "pending_rebind": None,
                "safe_point_wait": False,
                "last_transition": None,
            },
            "workspace_state": {
                "window_id": 91,
                "tab_count": 1,
                "managed_tab_count": 1,
                "binding_state": "tracked",
                "busy_tab_count": 0,
            },
            "stability": {
                "active_command": None,
                "command_depth": 0,
                "commands_started": 7,
                "driver_switches": 2,
                "workspace_rebuilds": 1,
                "extension_disconnects": 1,
                "cleanup_failures": 2,
                "last_cleanup_error": "No tab with id: 685338567.",
            },
            "recovery_guidance": [
                "Run `browser-cli reload` if cleanup failures continue to appear.",
            ],
            "available_actions": ["refresh-status"],
        },
    }
    with (
        patch("browser_cli.commands.status.get_app_paths", return_value=_fake_paths(tmp_path)),
        patch("browser_cli.commands.status.read_run_info", return_value=run_info),
        patch("browser_cli.commands.status.probe_socket", return_value=True),
        patch(
            "browser_cli.commands.status.send_command",
            return_value={"ok": True, "data": runtime_status},
        ),
    ):
        text = run_status_command(Namespace())

    assert "Stability" in text
    assert "commands started: 7" in text
    assert "cleanup failures: 2" in text
    assert "last cleanup error: No tab with id: 685338567." in text


def test_reload_command_reports_forced_cleanup() -> None:
    status_report = StatusReport(
        overall_status="degraded",
        daemon_state="running",
        runtime={},
        daemon={},
        backend={},
        browser={},
        guidance=[],
        presentation={},
    )
    with (
        patch(
            "browser_cli.commands.reload.send_command",
            return_value={"ok": True, "data": {"already_stopped": False}},
        ),
        patch("browser_cli.commands.reload.wait_for_daemon_stop", return_value=False),
        patch("browser_cli.commands.reload.cleanup_runtime", return_value=True),
        patch("browser_cli.commands.reload.ensure_daemon_running"),
        patch("browser_cli.commands.reload.collect_status_report", return_value=status_report),
        patch(
            "browser_cli.commands.reload.render_status_report", return_value="Status: degraded\n"
        ),
    ):
        text = run_reload_command(Namespace())

    assert "Reload: complete" in text
    assert "forced cleanup: yes" in text
    assert "result: degraded" in text


def test_reload_command_checks_status_without_browser_warmup() -> None:
    status_report = StatusReport(
        overall_status="healthy",
        daemon_state="running",
        runtime={},
        daemon={},
        backend={},
        browser={},
        guidance=[],
        presentation={},
    )
    with (
        patch(
            "browser_cli.commands.reload.send_command",
            return_value={"ok": True, "data": {"already_stopped": True}},
        ),
        patch("browser_cli.commands.reload.wait_for_daemon_stop", return_value=True),
        patch("browser_cli.commands.reload.cleanup_runtime", return_value=False),
        patch("browser_cli.commands.reload.ensure_daemon_running"),
        patch(
            "browser_cli.commands.reload.collect_status_report", return_value=status_report
        ) as collect_status,
        patch("browser_cli.commands.reload.render_status_report", return_value="Status: healthy\n"),
    ):
        run_reload_command(Namespace())

    collect_status.assert_called_once_with(warmup=False)


def test_reload_command_wraps_restart_failure() -> None:
    with (
        patch(
            "browser_cli.commands.reload.send_command",
            return_value={"ok": True, "data": {"already_stopped": True}},
        ),
        patch("browser_cli.commands.reload.wait_for_daemon_stop", return_value=True),
        patch("browser_cli.commands.reload.cleanup_runtime", return_value=False),
        patch(
            "browser_cli.commands.reload.ensure_daemon_running",
            side_effect=DaemonNotAvailableError("boom"),
        ),
        pytest.raises(OperationFailedError) as exc_info,
    ):
        run_reload_command(Namespace())

    assert "restart failed" in str(exc_info.value)
