"""Lifecycle reload command."""

from __future__ import annotations

import sys
import time
from argparse import Namespace

from browser_cli.daemon.client import (
    cleanup_runtime,
    ensure_daemon_running,
    send_command,
    wait_for_daemon_stop,
)
from browser_cli.errors import BrowserCliError, OperationFailedError
from browser_cli.outputs.json import render_json_payload

from .status import collect_status_report, render_status_report, status_report_to_json_data


def run_reload_command(args: Namespace) -> str:
    machine = bool(getattr(args, "json", False))
    stages = []

    def announce(message: str) -> float:
        if not machine:
            print(message, file=sys.stderr, flush=True)
        return time.monotonic()

    def record(stage: str, started: float, outcome: str, **details: object) -> None:
        stages.append(
            {
                "stage": stage,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "outcome": outcome,
                **details,
            }
        )

    graceful_stop = False
    forced_cleanup = False
    started = announce("Stopping the Browser CLI daemon…")
    stop_error = None
    try:
        stop_response = send_command("stop", start_if_needed=False, reply_timeout=3.0)
        graceful_stop = not bool((stop_response.get("data") or {}).get("already_stopped"))
    except BrowserCliError as exc:
        stop_error = exc.error_code
    if not wait_for_daemon_stop():
        forced_cleanup = True

    if cleanup_runtime(fast_kill=True):
        forced_cleanup = True
    record(
        "stop",
        started,
        "forced_cleanup" if forced_cleanup else "stopped" if graceful_stop else "already_stopped",
        request_error_code=stop_error,
    )

    started = announce("Starting a new daemon…")
    try:
        ensure_daemon_running()
    except BrowserCliError as exc:
        record("start", started, "failed", error_code=exc.error_code)
        error = OperationFailedError(
            "Reload cleared Browser CLI runtime state, but restart failed. "
            f"Reason: {exc}. Run `browser-cli status --json` and inspect the daemon log for details.",
            error_code="RELOAD_START_FAILED",
        )
        error.payload["data"] = {"daemon_restarted": False, "stages": stages}
        raise error from exc
    record("start", started, "socket_ready")
    started = announce("Checking daemon and extension status…")
    after = collect_status_report(warmup=False)
    daemon_ready = after.daemon_state == "running"
    record("status", started, "checked" if not after.live_error else "probe_failed")
    if not daemon_ready:
        error = OperationFailedError(
            "The daemon did not become ready. Run browser-cli status --json.",
            error_code="RELOAD_START_FAILED",
        )
        error.payload["data"] = {"daemon_restarted": False, "stages": stages}
        raise error
    if machine:
        data = {
            "daemon_restarted": True,
            "graceful_stop": graceful_stop,
            "forced_cleanup": forced_cleanup,
            "stages": stages,
            "status": status_report_to_json_data(after),
        }
        return render_json_payload({"ok": True, "data": data, "meta": {"action": "reload"}})

    lines = [
        "Reload: complete",
        f"- graceful stop: {'yes' if graceful_stop else 'no'}",
        f"- forced cleanup: {'yes' if forced_cleanup else 'no'}",
        f"- result: {after.overall_status}",
        "",
        render_status_report(after).rstrip(),
    ]
    return "\n".join(lines) + "\n"
