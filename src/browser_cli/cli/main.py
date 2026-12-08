"""CLI entrypoint."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence

from browser_cli import __version__, exit_codes
from browser_cli.actions import TRACKABLE_ACTIONS, get_action_specs
from browser_cli.agent_scope import resolve_agent_id
from browser_cli.cli.error_hints import next_hint_for_error
from browser_cli.commands.action import run_action_command
from browser_cli.commands.automation import run_automation_command
from browser_cli.commands.doctor import run_doctor_command
from browser_cli.commands.install_skills import run_install_skills_command
from browser_cli.commands.paths import run_paths_command
from browser_cli.commands.read import run_read_command
from browser_cli.commands.recovery import run_recover_command, run_workspace_command
from browser_cli.commands.reload import run_reload_command
from browser_cli.commands.runs import (
    run_run_cancel_command,
    run_run_logs_command,
    run_run_status_command,
)
from browser_cli.commands.status import run_status_command
from browser_cli.commands.task import run_task_command
from browser_cli.errors import BrowserCliError, InvalidInputError
from browser_cli.outputs.json import CommandResult, render_json_error


class CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        """Raise an unstarted input error for the shared JSON error renderer."""
        match = re.search(r"invalid choice: '([^']+)'", message)
        replacements = {"switch": "switch-tab", "goto": "navigate", "run-info": "run-status"}
        if match and match[1] in replacements and self.prog == "browser-cli":
            message = (
                f"Unknown command '{match[1]}'. Use browser-cli {replacements[match[1]]} --help."
            )
        elif message.startswith("unrecognized arguments:") and re.search(
            r"\s--page(?:-id)?(?:\s|=|$)", message
        ):
            message = (
                "Select an owned tab with browser-cli switch-tab PAGE_ID, then rerun the action."
            )
        error = InvalidInputError(message)
        error.payload = {"execution_state": "not_started"}
        raise error


def build_parser() -> argparse.ArgumentParser:
    """Register local commands and the daemon action catalog on one parser."""
    parser = CliArgumentParser(
        prog="browser-cli",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Common workflows:\n"
            "  Tabs: open URL creates a tab. tabs lists yours. switch-tab PAGE_ID selects one.\n"
            "  Navigation: navigate URL visits a URL in the selected tab. page-reload reloads it.\n"
            "  Observe: snapshot -i --role button --tree-only --max-bytes 8192\n"
            "  Recover: status --json checks health. run-status RUN_ID polls an async read.\n"
            "  JSON: open returns data.page. snapshot returns data.tree. batch has data.success."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    read_parser = subparsers.add_parser(
        "read",
        help="One-shot page capture as HTML or snapshot text.",
        description="One-shot content-first capture. For interactive exploration, prefer open/snapshot/eval.",
    )
    read_parser.add_argument("url", help="Target page URL.")
    read_parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Return snapshot tree output instead of rendered HTML.",
    )
    read_parser.add_argument(
        "--scroll-bottom",
        action="store_true",
        help="Scroll to the bottom before capture to trigger lazy-loaded content.",
    )
    read_parser.add_argument(
        "--json",
        action="store_true",
        help="Return machine-readable read result.",
    )
    read_parser.add_argument(
        "--async",
        dest="async_run",
        action="store_true",
        help="Start an async daemon read run and return a run id.",
    )
    read_parser.set_defaults(handler=run_read_command)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Diagnose whether Browser CLI is ready on this machine.",
        description="Diagnose install, browser, runtime, and service readiness with next-step guidance.",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        help="Return machine-readable diagnostic results.",
    )
    doctor_parser.set_defaults(handler=run_doctor_command)

    paths_parser = subparsers.add_parser(
        "paths",
        help="Show Browser CLI runtime paths.",
        description="Show the canonical Browser CLI runtime paths for home, tasks, automations, logs, and artifacts.",
    )
    paths_parser.add_argument(
        "--json",
        action="store_true",
        help="Return machine-readable path data.",
    )
    paths_parser.set_defaults(handler=run_paths_command)

    task_parser = subparsers.add_parser(
        "task",
        help="Run or validate a local task directory.",
        description="`task` is local editable source. Run task.py + task.meta.json from a local task directory.",
    )
    task_subparsers = task_parser.add_subparsers(dest="task_subcommand", metavar="TASK_COMMAND")

    task_run_parser = task_subparsers.add_parser(
        "run",
        help="Run a task directory.",
        description="Load task.py from a local task directory and execute its run() entrypoint.",
    )
    task_run_parser.add_argument("path", help="Path to the task directory.")
    task_run_parser.add_argument(
        "--set",
        dest="set_values",
        action="append",
        default=[],
        help="Override one input as KEY=VALUE. Repeat as needed.",
    )
    task_run_parser.add_argument(
        "--inputs-json",
        help="JSON object with input overrides.",
    )
    task_run_parser.set_defaults(handler=run_task_command)

    task_validate_parser = task_subparsers.add_parser(
        "validate",
        help="Validate a task directory.",
        description="Validate task.py and task.meta.json in a local task directory.",
    )
    task_validate_parser.add_argument("path", help="Path to the task directory.")
    task_validate_parser.set_defaults(handler=run_task_command)

    task_examples_parser = task_subparsers.add_parser(
        "examples",
        help="List built-in task examples.",
        description="Show canonical task examples available from the installed package.",
    )
    task_examples_parser.set_defaults(handler=run_task_command)

    task_template_parser = task_subparsers.add_parser(
        "template",
        help="Print or write a minimal task template.",
        description="Expose canonical task.py, task.meta.json, and automation.toml templates.",
    )
    task_template_parser.add_argument(
        "--print",
        dest="print_template",
        action="store_true",
        help="Print the template files to stdout.",
    )
    task_template_parser.add_argument(
        "--output",
        help="Write the template files into the given directory.",
    )
    task_template_parser.set_defaults(handler=run_task_command)

    automation_parser = subparsers.add_parser(
        "automation",
        help="Publish and operate versioned automations.",
        description="`automation` is a published immutable snapshot. Publish a task snapshot and manage automation service state.",
    )
    automation_subparsers = automation_parser.add_subparsers(
        dest="automation_subcommand", metavar="AUTOMATION_COMMAND"
    )

    automation_publish_parser = automation_subparsers.add_parser(
        "publish",
        help="Publish one task directory into the automation service.",
        description="Create a published automation from a task directory.",
    )
    automation_publish_parser.add_argument("path", help="Path to the task directory.")
    automation_publish_parser.set_defaults(handler=run_automation_command)

    automation_list_parser = automation_subparsers.add_parser(
        "list",
        help="List published automations.",
        description="Show persisted automation ids, versions, and latest run summaries.",
    )
    automation_list_parser.set_defaults(handler=run_automation_command)

    automation_versions_parser = automation_subparsers.add_parser(
        "versions",
        help="List published snapshot versions for one automation.",
        description="Inspect the local snapshot history for a published automation.",
    )
    automation_versions_parser.add_argument("automation_id", help="Persisted automation id.")
    automation_versions_parser.set_defaults(handler=run_automation_command)

    automation_inspect_parser = automation_subparsers.add_parser(
        "inspect",
        help="Inspect one published automation.",
        description="Combine service metadata, latest run status, and local snapshot version details.",
    )
    automation_inspect_parser.add_argument("automation_id", help="Persisted automation id.")
    automation_inspect_parser.add_argument("--version", type=int, help="Specific snapshot version.")
    automation_inspect_parser.set_defaults(handler=run_automation_command)

    automation_ui_parser = automation_subparsers.add_parser(
        "ui",
        help="Start the local automation service if needed and print the UI URL.",
        description="Ensure the automation service is running and print the local Web UI URL.",
    )
    automation_ui_parser.set_defaults(handler=run_automation_command)

    automation_status_parser = automation_subparsers.add_parser(
        "status",
        help="Show local automation-service status.",
        description="Inspect automation-service health without forcing a browser action.",
    )
    automation_status_parser.set_defaults(handler=run_automation_command)

    automation_stop_parser = automation_subparsers.add_parser(
        "stop",
        help="Stop the local automation service.",
        description="Request automation-service shutdown and clean stale runtime metadata.",
    )
    automation_stop_parser.set_defaults(handler=run_automation_command)

    automation_import_parser = automation_subparsers.add_parser(
        "import",
        help="Import an automation manifest into the persistent automation service.",
        description="Load automation.toml and publish it into the local automation-service database.",
    )
    automation_import_parser.add_argument("path", help="Path to automation.toml.")
    automation_import_parser.add_argument(
        "--enable",
        action="store_true",
        help="Enable the imported automation immediately.",
    )
    automation_import_parser.set_defaults(handler=run_automation_command)

    automation_export_parser = automation_subparsers.add_parser(
        "export",
        help="Export one persisted automation to automation.toml.",
        description="Write a persisted automation definition back out as automation.toml.",
    )
    automation_export_parser.add_argument("automation_id", help="Persisted automation id.")
    automation_export_parser.add_argument(
        "--output",
        required=True,
        help="Path to write automation.toml.",
    )
    automation_export_parser.set_defaults(handler=run_automation_command)

    status_parser = subparsers.add_parser(
        "status",
        help="Show daemon, backend, and workspace runtime status.",
        description="Inspect Browser CLI runtime state and print operational guidance.",
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        help="Return stable machine-readable runtime status.",
    )
    status_parser.set_defaults(handler=run_status_command)

    reload_parser = subparsers.add_parser(
        "reload",
        help="Reset Browser CLI runtime and restart the daemon/browser backend.",
        description="Clear Browser CLI runtime state, restart the daemon, and print the refreshed status.",
    )
    reload_parser.add_argument(
        "--json", action="store_true", help="Return a machine-readable lifecycle receipt."
    )
    reload_parser.set_defaults(handler=run_reload_command)

    workspace_parser = subparsers.add_parser(
        "workspace",
        help="Inspect or repair Browser CLI workspace state.",
        description="Operate on Browser CLI-owned extension workspace binding.",
    )
    workspace_subparsers = workspace_parser.add_subparsers(
        dest="workspace_subcommand", metavar="WORKSPACE_COMMAND"
    )
    workspace_rebuild_parser = workspace_subparsers.add_parser(
        "rebuild",
        help="Rebuild extension workspace binding.",
        description="Rebuild Browser CLI-owned workspace binding through the daemon.",
    )
    workspace_rebuild_parser.add_argument(
        "--json",
        action="store_true",
        help="Return machine-readable recovery result.",
    )
    workspace_rebuild_parser.set_defaults(handler=run_workspace_command)

    recover_parser = subparsers.add_parser(
        "recover",
        help="Recover Browser CLI runtime state.",
        description="Run agent-friendly daemon and workspace recovery.",
    )
    recover_parser.add_argument(
        "--json",
        action="store_true",
        help="Return machine-readable recovery result.",
    )
    recover_parser.set_defaults(handler=run_recover_command)

    run_status_parser = subparsers.add_parser(
        "run-status",
        help="Show daemon async run status.",
        description="Poll a daemon-side async command run.",
    )
    run_status_parser.add_argument("run_id")
    run_status_parser.add_argument("--json", action="store_true", help="Return JSON status.")
    run_status_parser.set_defaults(handler=run_run_status_command)

    run_logs_parser = subparsers.add_parser(
        "run-logs",
        help="Show daemon async run event logs.",
        description="Show bounded event logs for a daemon-side async command run.",
    )
    run_logs_parser.add_argument("run_id")
    run_logs_parser.add_argument("--tail", type=int, default=200)
    run_logs_parser.add_argument("--json", action="store_true", help="Return JSON logs.")
    run_logs_parser.set_defaults(handler=run_run_logs_command)

    run_cancel_parser = subparsers.add_parser(
        "run-cancel",
        help="Cancel a daemon async run.",
        description="Request cancellation for a daemon-side async command run.",
    )
    run_cancel_parser.add_argument("run_id")
    run_cancel_parser.add_argument("--json", action="store_true", help="Return JSON result.")
    run_cancel_parser.set_defaults(handler=run_run_cancel_command)

    skills_parser = subparsers.add_parser(
        "install-skills",
        help="Install packaged skills for Browser CLI to a skills directory.",
        description="Copy packaged skills for Browser CLI from the installed package to the target skills directory.",
    )
    skills_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be installed without making changes.",
    )
    skills_parser.add_argument(
        "--target",
        help="Optional target directory. Defaults to ~/.agents/skills.",
    )
    skills_parser.set_defaults(handler=run_install_skills_command)

    for spec in get_action_specs():
        parser_name = spec.cli_name or spec.name
        action_parser = subparsers.add_parser(
            parser_name,
            help=spec.help,
            description=spec.description,
        )
        spec.add_arguments(action_parser)
        if spec.name in TRACKABLE_ACTIONS:
            action_parser.add_argument(
                "--track", metavar="ID", help="Use a caller-chosen ID for request-status."
            )
        action_parser.add_argument(
            "--json",
            action="store_true",
            default=True,
            help="Return JSON (the default for browser actions).",
        )
        action_parser.add_argument(
            "--output",
            help="Atomically save the complete JSON value; return only file metadata.",
        )
        action_parser.set_defaults(
            handler=run_action_command,
            action_name=spec.name,
            action_request_builder=spec.build_request,
            action_start_if_needed=spec.start_if_needed,
        )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute a command and render typed failures as structured JSON."""
    parser = build_parser()
    arguments = list(argv) if argv is not None else sys.argv[1:]
    action = arguments[0] if arguments and not arguments[0].startswith("-") else None
    try:
        args = parser.parse_args(arguments)
        action = getattr(args, "action_name", None) or getattr(args, "command", None)
        if not hasattr(args, "handler"):
            error = InvalidInputError("A command is required. Use browser-cli --help.")
            error.payload = {"execution_state": "not_started"}
            raise error
        result = args.handler(args)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else exit_codes.USAGE_ERROR
        return code
    except BrowserCliError as exc:
        hint = next_hint_for_error(exc)
        sys.stdout.write(
            render_json_error(exc, action=action, agent_id=resolve_agent_id(), next_action=hint)
        )
        return exc.exit_code
    except KeyboardInterrupt:
        error = BrowserCliError(
            "Interrupted. The action may have run.", exit_codes.TEMPORARY_FAILURE, "INTERRUPTED"
        )
        sys.stdout.write(render_json_error(error, action=action, agent_id=resolve_agent_id()))
        return exit_codes.TEMPORARY_FAILURE
    except Exception as exc:  # pragma: no cover - last-resort guard
        error = BrowserCliError(f"Unexpected failure: {exc}")
        sys.stdout.write(render_json_error(error, action=action, agent_id=resolve_agent_id()))
        return exit_codes.INTERNAL_ERROR

    if isinstance(result, CommandResult):
        sys.stdout.write(result.stdout)
        return result.exit_code
    if result:
        sys.stdout.write(result)
    return exit_codes.SUCCESS


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
