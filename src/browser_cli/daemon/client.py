"""Client helpers for daemon-backed commands."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from browser_cli import __version__
from browser_cli.actions import TRACKABLE_ACTIONS
from browser_cli.agent_scope import configured_agent_id, resolve_agent_id
from browser_cli.constants import get_app_paths
from browser_cli.daemon.request_registry import validate_tracking_id
from browser_cli.errors import (
    ActionTimeoutError,
    AmbiguousRefError,
    BrowserCliError,
    BrowserUnavailableError,
    BusyTabError,
    DaemonNotAvailableError,
    EmptyContentError,
    InvalidInputError,
    NoActiveTabError,
    NoSnapshotContextError,
    NoVisibleTabsError,
    OperationFailedError,
    ProfileUnavailableError,
    RefNotFoundError,
    StaleSnapshotError,
    TabNotFoundError,
    TemporaryReadError,
)
from browser_cli.refs.view import SnapshotViewOptions, snapshot_json_bytes

from .transport import (
    DAEMON_RUNTIME_VERSION,
    ensure_run_dir,
    probe_socket,
    read_run_info,
    remove_run_info,
    safe_remove_socket,
)

STARTUP_TIMEOUT_SECONDS = 15.0
STARTUP_PROBE_INTERVAL_SECONDS = 0.1
TERMINATE_GRACE_SECONDS = 3.0
_STREAM_LIMIT = 32 * 1024 * 1024


def send_command(
    action: str,
    args: dict[str, Any] | None = None,
    *,
    start_if_needed: bool = True,
    track: str | None = None,
    reply_timeout: float | None = None,
) -> dict[str, Any]:
    if track is not None:
        validate_tracking_id(track)
        if action not in TRACKABLE_ACTIONS:
            raise InvalidInputError(f"{action} does not support request tracking.")
    if action == "stop" and not probe_socket():
        return {
            "ok": True,
            "data": {"stopped": False, "already_stopped": True},
            "meta": {"action": "stop", "agent_id": resolve_agent_id()},
        }
    if start_if_needed:
        ensure_daemon_running()
    elif not probe_socket():
        raise DaemonNotAvailableError()
    if track is None:
        if reply_timeout is not None:
            return asyncio.run(_send_command_async(action, args or {}, reply_timeout=reply_timeout))
        return asyncio.run(_send_command_async(action, args or {}))
    try:
        return asyncio.run(_send_tracked_command(action, args or {}, track))
    except KeyboardInterrupt as exc:
        error = OperationFailedError(
            "Interrupted while waiting for the tracked request. Query request-status.",
            error_code="INTERRUPTED",
        )
        error.payload = {"execution_state": "unknown", "meta": {"request_id": track}}
        raise error from exc


async def _send_tracked_command(action: str, args: dict[str, Any], track: str) -> dict[str, Any]:
    try:
        status = await _send_command_async("runtime-status", {"warmup": False})
    except BrowserCliError as exc:
        exc.payload.update({"execution_state": "not_started", "meta": {"request_id": track}})
        raise
    if (
        status["data"].get("request_tracking") is not True
        or status["data"].get("runtime_version") != DAEMON_RUNTIME_VERSION
    ):
        error = OperationFailedError(
            "Daemon does not support request tracking. Upgrade Browser CLI and run browser-cli reload.",
            error_code="DAEMON_INCOMPATIBLE",
        )
        error.payload = {"execution_state": "not_started", "meta": {"request_id": track}}
        raise error
    try:
        return await _send_command_async(action, args, track=track)
    except BrowserCliError as exc:
        exc.payload.setdefault("execution_state", "unknown")
        exc.payload.setdefault("meta", {}).setdefault("request_id", track)
        raise


async def _send_command_async(
    action: str,
    args: dict[str, Any],
    *,
    track: str | None = None,
    reply_timeout: float | None = None,
) -> dict[str, Any]:
    """Send once, validate the complete response, and preserve uncertain failures."""
    app_paths = get_app_paths()
    try:
        reader, writer = await asyncio.open_unix_connection(
            str(app_paths.socket_path), limit=_STREAM_LIMIT
        )
    except OSError as exc:
        error = DaemonNotAvailableError(str(exc))
        error.payload = {"execution_state": "not_started"}
        raise error from exc
    request_payload = {
        "action": action,
        "args": args,
        "agent_id": configured_agent_id(),
        "request_id": track or uuid.uuid4().hex,
    }
    if track is not None:
        request_payload.update({"track": True, "runtime_version": DAEMON_RUNTIME_VERSION})
    try:
        writer.write((json.dumps(request_payload) + "\n").encode("utf-8"))
        await writer.drain()
        try:
            if reply_timeout is None:
                raw = await reader.readline()
            else:
                raw = await asyncio.wait_for(reader.readline(), timeout=reply_timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise ActionTimeoutError(
                "client_reply", reply_timeout, error_code="CLIENT_TIMEOUT"
            ) from exc
        except ValueError as exc:
            raise OperationFailedError(
                "Daemon response exceeded the response size limit. The action may have run.",
                error_code="RESPONSE_TOO_LARGE",
            ) from exc
    except OSError as exc:
        raise OperationFailedError(
            "Daemon connection interrupted after dispatch. The action may have run.",
            error_code="DAEMON_DISCONNECTED",
        ) from exc
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    if not raw:
        raise DaemonNotAvailableError("Browser daemon closed the connection without a response.")
    try:
        payload = json.loads(raw.decode("utf-8"))
        if (
            not raw.endswith(b"\n")
            or not isinstance(payload, dict)
            or not isinstance(payload.get("ok"), bool)
        ):
            raise ValueError("Incomplete or invalid response envelope.")
        if not isinstance(payload.get("data"), dict) or not isinstance(payload.get("meta"), dict):
            raise ValueError("Response requires data and meta objects.")
    except (ValueError, UnicodeError) as exc:
        raise OperationFailedError(
            "Invalid or incomplete daemon response. The action may have run.",
            error_code="INVALID_RESPONSE",
        ) from exc
    if payload.get("ok"):
        _check_snapshot_views(action, args, payload)
        return payload
    raise _error_from_payload(payload)


def _snapshot_view_applied(args: dict[str, Any], data: dict[str, Any]) -> bool:
    try:
        options = SnapshotViewOptions.from_dict(args)
    except ValueError:
        return False
    if options is None:
        return True
    view = data.get("view")
    if not isinstance(view, dict):
        return False
    if options.compact and view.get("compact") is not True:
        return False
    if options.tree_only and (view.get("tree_only") is not True or "refs_summary" in data):
        return False
    if options.scope is not None and view.get("scope") != options.scope:
        return False
    if options.roles and view.get("roles") != list(options.roles):
        return False
    if (
        args.get("interactive")
        and (options.scope or options.roles)
        and view.get("interactive") is not True
    ):
        return False
    if options.max_lines is not None or options.max_bytes is not None:
        matched, returned, truncated = (
            view.get("matched_lines"),
            view.get("returned_lines"),
            view.get("truncated"),
        )
        if (
            view.get("max_lines") != options.max_lines
            or (options.max_lines is not None and type(view["max_lines"]) is not int)
            or type(matched) is not int
            or type(returned) is not int
            or type(truncated) is not bool
            or matched < 0
            or not 0 <= returned <= min(matched, options.max_lines or matched)
            or truncated != (returned < matched)
        ):
            return False
        if options.max_bytes is None:
            return returned == min(matched, options.max_lines or matched)
        reasons = view.get("truncation_reasons")
        return (
            view.get("max_bytes") == options.max_bytes
            and type(view["max_bytes"]) is int
            and isinstance(reasons, list)
            and ("max_bytes" in reasons) == (returned < min(matched, options.max_lines or matched))
            and snapshot_json_bytes(data) <= options.max_bytes
        )
    return True


def _check_snapshot_views(action: str, args: dict[str, Any], payload: dict[str, Any]) -> None:
    """Reject an older daemon's unfiltered observations without replaying work."""
    if action == "batch":
        commands = args.get("commands", [])
        for result in payload["data"].get("results", []):
            index = result.get("index")
            if result.get("ok") and isinstance(index, int) and 0 <= index < len(commands):
                command = commands[index]
                try:
                    _check_snapshot_views(command["action"], command.get("args", {}), result)
                except OperationFailedError as exc:
                    exc.payload.update(
                        {
                            "execution_state": "unknown",
                            "meta": payload["meta"],
                            "batch_progress": {
                                key: payload["data"].get(key)
                                for key in (
                                    "success",
                                    "completed",
                                    "completed_count",
                                    "total_count",
                                    "failed_indices",
                                )
                            },
                        }
                    )
                    raise
        return
    if action == "snapshot" and not _snapshot_view_applied(args, payload["data"]):
        error = OperationFailedError(
            "Daemon did not apply the requested snapshot view. Upgrade Browser CLI and run browser-cli reload.",
            error_code="DAEMON_INCOMPATIBLE",
        )
        error.payload = {"execution_state": "completed", "meta": payload["meta"]}
        raise error


def ensure_daemon_running() -> None:
    run_info = read_run_info()
    if probe_socket() and _run_info_is_compatible(run_info):
        return
    if probe_socket():
        _cleanup_stale_runtime()
        if probe_socket():
            return
    _cleanup_stale_runtime()
    if probe_socket():
        return
    _spawn_daemon()


def wait_for_daemon_stop(*, timeout_seconds: float = TERMINATE_GRACE_SECONDS) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not probe_socket():
            return True
        time.sleep(0.1)
    return not probe_socket()


def cleanup_runtime(*, fast_kill: bool = False) -> bool:
    app_paths = get_app_paths()
    had_runtime_state = bool(read_run_info() is not None or app_paths.socket_path.exists())
    _cleanup_stale_runtime(fast_kill=fast_kill)
    return had_runtime_state


def run_info_is_compatible(run_info: dict[str, Any] | None) -> bool:
    return _run_info_is_compatible(run_info)


def _spawn_daemon() -> None:
    ensure_run_dir()
    app_paths = get_app_paths()
    existing_pythonpath = os.environ.get("PYTHONPATH", "")
    source_root = Path(__file__).resolve().parents[2]
    pythonpath_parts = [str(source_root)]
    if existing_pythonpath:
        pythonpath_parts.append(existing_pythonpath)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    log_handle = app_paths.daemon_log_path.open("ab")
    process = None
    try:
        process = subprocess.Popen(
            _build_daemon_command(app_paths.home),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    finally:
        log_handle.close()
    if _wait_for_socket(timeout_seconds=STARTUP_TIMEOUT_SECONDS):
        return
    if process is not None:
        _terminate_process_tree(process.pid)
    run_info = read_run_info()
    details = f"run_info={run_info}" if run_info else f"log={app_paths.daemon_log_path}"
    raise DaemonNotAvailableError(f"Timed out waiting for browser daemon startup ({details}).")


def _build_daemon_command(home: Path) -> list[str]:
    return [sys.executable, "-m", "browser_cli.daemon", "--home", str(home)]


def _wait_for_socket(*, timeout_seconds: float) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if probe_socket():
            return True
        time.sleep(STARTUP_PROBE_INTERVAL_SECONDS)
    return False


def _cleanup_stale_runtime(*, fast_kill: bool = False) -> None:
    run_info = read_run_info()
    socket_reachable = probe_socket()
    if run_info is not None:
        pid = _coerce_pid(run_info.get("pid"))
        if pid is not None and _pid_exists(pid):
            if fast_kill and not socket_reachable:
                _signal_process_tree(pid, signal.SIGKILL)
                _wait_for_pid_exit(pid, timeout_seconds=1.0)
            else:
                _terminate_process_tree(pid)
    remove_run_info()
    with contextlib.suppress(FileNotFoundError):
        safe_remove_socket()


def _run_info_is_compatible(run_info: dict[str, Any] | None) -> bool:
    if not isinstance(run_info, dict):
        return False
    return (
        str(run_info.get("package_version") or "") == __version__
        and str(run_info.get("runtime_version") or "") == DAEMON_RUNTIME_VERSION
    )


def _coerce_pid(value: Any) -> int | None:
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    else:
        return True


def _terminate_process_tree(pid: int) -> None:
    _signal_process_tree(pid, signal.SIGTERM)
    if _wait_for_pid_exit(pid, timeout_seconds=TERMINATE_GRACE_SECONDS):
        return
    _signal_process_tree(pid, signal.SIGKILL)
    _wait_for_pid_exit(pid, timeout_seconds=1.0)


def _signal_process_tree(pid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return
    except OSError:
        try:
            os.kill(pid, sig)
        except OSError:
            return


def _wait_for_pid_exit(pid: int, *, timeout_seconds: float) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if not _pid_exists(pid):
            return True
        time.sleep(0.1)
    return not _pid_exists(pid)


def _error_from_payload(payload: dict[str, Any]) -> BrowserCliError:
    """Convert a remote failure without losing its metadata or partial results."""
    exc = _typed_error_from_payload(payload)
    exc.payload = {**exc.payload, **payload}
    return exc


def _typed_error_from_payload(payload: dict[str, Any]) -> BrowserCliError:
    """Choose a local exception type from the daemon's stable error code."""
    error_code = str(payload.get("error_code") or "OPERATION_FAILED")
    message = str(payload.get("error_message") or "Daemon command failed.")
    if error_code == "INVALID_INPUT":
        return InvalidInputError(message)
    if error_code == "NO_ACTIVE_TAB":
        return NoActiveTabError(message)
    if error_code == "NO_VISIBLE_TABS":
        return NoVisibleTabsError(message)
    if error_code == "AGENT_ACTIVE_TAB_BUSY":
        return BusyTabError(message)
    if error_code == "TAB_NOT_FOUND":
        return TabNotFoundError(message)
    if error_code == "REF_NOT_FOUND":
        return RefNotFoundError(message)
    if error_code == "NO_SNAPSHOT_CONTEXT":
        return NoSnapshotContextError(message)
    if error_code == "AMBIGUOUS_REF":
        return AmbiguousRefError(message)
    if error_code == "STALE_SNAPSHOT":
        return StaleSnapshotError(message)
    if error_code == "DAEMON_NOT_AVAILABLE":
        return DaemonNotAvailableError(message)
    if error_code == "BROWSER_UNAVAILABLE":
        return BrowserUnavailableError(message)
    if error_code == "PROFILE_UNAVAILABLE":
        return ProfileUnavailableError(message)
    if error_code == "EMPTY_CONTENT":
        return EmptyContentError(message)
    if error_code == "TEMPORARY_FAILURE":
        return TemporaryReadError(message)
    return OperationFailedError(message, error_code=error_code)
