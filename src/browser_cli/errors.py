"""Project-level error types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import error_codes, exit_codes


@dataclass(slots=True)
class BrowserCliError(Exception):
    """Base typed error surfaced to the CLI."""

    message: str
    exit_code: int = exit_codes.INTERNAL_ERROR
    error_code: str = error_codes.INTERNAL_ERROR
    payload: dict[str, Any] = field(default_factory=dict, kw_only=True)

    def __str__(self) -> str:
        return self.message


class BrowserUnavailableError(BrowserCliError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str = error_codes.BROWSER_UNAVAILABLE,
    ) -> None:
        super().__init__(message, exit_codes.BROWSER_UNAVAILABLE, error_code)


class ProfileUnavailableError(BrowserCliError):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_codes.PROFILE_UNAVAILABLE, error_codes.PROFILE_UNAVAILABLE)


class TemporaryReadError(BrowserCliError):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.TEMPORARY_FAILURE)


class EmptyContentError(BrowserCliError):
    def __init__(self, message: str = "Read completed but produced no content.") -> None:
        super().__init__(message, exit_codes.EMPTY_CONTENT, error_codes.EMPTY_CONTENT)


class InvalidInputError(BrowserCliError):
    def __init__(self, message: str, *, error_code: str = error_codes.INVALID_INPUT) -> None:
        super().__init__(message, exit_codes.USAGE_ERROR, error_code)


class DaemonNotAvailableError(BrowserCliError):
    def __init__(self, message: str = "Browser daemon is not available.") -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.DAEMON_NOT_AVAILABLE)


class NoActiveTabError(BrowserCliError):
    def __init__(self, message: str = "No active tab is available for this agent.") -> None:
        """Reject an action before browser execution when its agent has no active tab."""
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.NO_ACTIVE_TAB)
        self.payload = {"execution_state": "not_started"}


class NoVisibleTabsError(BrowserCliError):
    def __init__(self, message: str = "No visible tabs are available for this agent.") -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.NO_VISIBLE_TABS)


class BusyTabError(BrowserCliError):
    def __init__(
        self, message: str | None = None, *, blocked_by: dict[str, Any] | None = None
    ) -> None:
        """Describe an unstarted action and the request holding its tab claim."""
        super().__init__(
            message
            or "The current active tab is already being operated on. Wait for the other command to finish before retrying.",
            exit_codes.TEMPORARY_FAILURE,
            error_codes.AGENT_ACTIVE_TAB_BUSY,
        )
        self.payload = {"execution_state": "not_started"}
        if blocked_by is not None:
            self.payload["blocked_by"] = blocked_by


class TabNotFoundError(BrowserCliError):
    def __init__(
        self, message: str = "The requested tab is not visible or does not exist."
    ) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.TAB_NOT_FOUND)


class RefNotFoundError(BrowserCliError):
    def __init__(
        self, message: str = "The requested ref is not known in the latest snapshot."
    ) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.REF_NOT_FOUND)


class NoSnapshotContextError(BrowserCliError):
    def __init__(
        self,
        message: str = "No snapshot context is available for the active tab. Capture a snapshot first.",
    ) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.NO_SNAPSHOT_CONTEXT)


class StaleSnapshotError(BrowserCliError):
    def __init__(
        self, message: str = "The requested ref is stale. Capture a new snapshot and retry."
    ) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.STALE_SNAPSHOT)


class AmbiguousRefError(BrowserCliError):
    def __init__(
        self,
        message: str = "The requested ref resolved to multiple elements. Capture a new snapshot and retry.",
    ) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_codes.AMBIGUOUS_REF)


class OperationFailedError(BrowserCliError):
    def __init__(self, message: str, *, error_code: str = error_codes.OPERATION_FAILED) -> None:
        super().__init__(message, exit_codes.TEMPORARY_FAILURE, error_code)


class ActionTimeoutError(OperationFailedError):
    def __init__(
        self, stage: str, seconds: float | None, *, error_code: str = error_codes.INTERNAL_ERROR
    ) -> None:
        limit = f" after {seconds:g} seconds" if seconds is not None else ""
        super().__init__(
            f"Timed out during {stage.replace('_', ' ')}{limit}.", error_code=error_code
        )
        self.payload = {
            "failure_kind": "timeout",
            "timeout": {"stage": stage, "timeout_seconds": seconds},
        }


class BatchFailedError(OperationFailedError):
    def __init__(self, payload: dict[str, Any]) -> None:
        """Expose a failed batch while retaining its errors and partial results."""
        super().__init__("One or more batch steps failed.", error_code=error_codes.BATCH_FAILED)
        self.payload = payload


class OperationCancelledError(OperationFailedError):
    def __init__(self) -> None:
        """Report uncertain effects when cleanup invalidates an operation's result."""
        super().__init__(
            "The operation's result cannot be confirmed because its page was closed or reserved for cleanup. Earlier effects may have completed.",
            error_code=error_codes.OPERATION_CANCELLED,
        )
        self.payload = {"execution_state": "unknown"}


class NoPendingDialogError(OperationFailedError):
    def __init__(self) -> None:
        super().__init__(
            "No native dialog is open on the active page.", error_code="NO_PENDING_DIALOG"
        )
        self.payload = {"execution_state": "not_started"}


class WorkspaceBindingLostError(OperationFailedError):
    def __init__(self, message: str = "Workspace binding was lost.") -> None:
        super().__init__(message, error_code=error_codes.WORKSPACE_BINDING_LOST)


class ExtensionUnavailableError(OperationFailedError):
    def __init__(self, message: str = "Browser CLI extension is not connected.") -> None:
        super().__init__(message, error_code=error_codes.EXTENSION_UNAVAILABLE)


class ExtensionCapabilityIncompleteError(OperationFailedError):
    def __init__(
        self,
        message: str = "Browser CLI extension is connected but missing required capabilities.",
    ) -> None:
        super().__init__(message, error_code=error_codes.EXTENSION_CAPABILITY_INCOMPLETE)


class ExtensionPortInUseError(OperationFailedError):
    def __init__(self, message: str = "Browser CLI extension listener port is in use.") -> None:
        super().__init__(message, error_code=error_codes.EXTENSION_PORT_IN_USE)


class ChromeExecutableNotFoundError(BrowserUnavailableError):
    def __init__(self, message: str = "Stable Google Chrome was not found.") -> None:
        super().__init__(message, error_code=error_codes.CHROME_EXECUTABLE_NOT_FOUND)


class HeadlessRuntimeUnavailableError(BrowserUnavailableError):
    def __init__(self, message: str = "Headless browser runtime is unavailable.") -> None:
        super().__init__(message, error_code=error_codes.HEADLESS_RUNTIME_UNAVAILABLE)


class AutomationServiceNotAvailableError(BrowserCliError):
    def __init__(self, message: str = "Automation service is not available.") -> None:
        super().__init__(
            message,
            exit_codes.TEMPORARY_FAILURE,
            error_codes.AUTOMATION_SERVICE_NOT_AVAILABLE,
        )


class AutomationServiceError(BrowserCliError):
    def __init__(self, payload: dict[str, object]) -> None:
        error_code = str(payload.get("error_code") or error_codes.INTERNAL_ERROR)
        exit_code = (
            exit_codes.USAGE_ERROR
            if error_code in {error_codes.INVALID_INPUT, error_codes.AUTOMATION_INVALID}
            else exit_codes.TEMPORARY_FAILURE
        )
        super().__init__(
            str(payload.get("error_message") or "Automation service request failed."),
            exit_code,
            error_code,
        )
        self.payload = payload


class AutomationInvalidError(BrowserCliError):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_codes.USAGE_ERROR, error_codes.AUTOMATION_INVALID)


class AutomationRunTimeoutError(OperationFailedError):
    def __init__(self, message: str = "Automation run timed out.") -> None:
        super().__init__(message, error_code=error_codes.AUTOMATION_RUN_TIMEOUT)
