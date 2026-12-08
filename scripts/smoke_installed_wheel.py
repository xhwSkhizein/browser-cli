"""Exercise a built wheel from a clean installation outside the repository."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path

from browser_cli.browser.launch_preflight import ensure_browser_launch_allowed
from browser_test_support import resolve_browser_test_executable

NODE_SCENARIO = """
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {pathToFileURL} from 'node:url';
import {join} from 'node:path';
const [command, url, executablePath] = process.argv.slice(2);
const {data: paths} = JSON.parse(execFileSync(command, ['paths', '--json'], {encoding:'utf8'}));
const {BrowserCliClient, DAEMON_RUNTIME_VERSION} = await import(pathToFileURL(paths.node_client).href);
// Leave socketPath unset to exercise installed path discovery and cold startup.
const client = new BrowserCliClient({command, home:paths.home});
const configured = await client.request('runtime-status', {chrome_environment:{executable_path:executablePath,
  user_data_dir:join(paths.home, 'default-profile'), profile_directory:'Default', source:'managed'}});
assert.equal(configured.data.profile_dir, join(paths.home, 'default-profile'), 'Test-browser configuration must reach the daemon before any launch');
const result = await client.batch([
  {action:'open', args:{url}},
  {action:'screenshot', args:{path:'wheel-smoke.png'}},
], {context:{viewport_width:640, viewport_height:480, device_scale_factor:2}, resultMode:'last'});
assert.equal(result.data.success, true);
assert.equal(result.data.context.closed, true);
const shot = result.data.results[0].data;
assert.deepEqual(shot.screenshot_size, {width:1280, height:960});
assert.deepEqual(shot.capture.before, shot.capture.after);
let failed;
await assert.rejects(client.batch([
  {action:'resize', args:{width:0, height:10}},
  {action:'open', args:{url}},
], {context:{}, resultMode:'summary'}), error => {
  assert.equal(error.code, 'BATCH_FAILED');
  failed = error.payload;
  return true;
});
assert.equal(failed.ok, true);
assert.equal(failed.data.success, false);
assert.equal(failed.data.completed_count, 1);
assert.equal(failed.data.errors[0].error_code, 'INVALID_INPUT');
assert.equal(failed.data.context.closed, true);
const status = await client.status();
assert.equal(status.data.runtime_version, DAEMON_RUNTIME_VERSION);
assert.equal(status.data.profile_dir, join(paths.home, 'default-profile'));
console.log(JSON.stringify({ok:true, node_client:paths.node_client, socket_path:client.socketPath,
  screenshot_size:shot.screenshot_size, failure_code:failed.data.errors[0].error_code,
  runtime_version:status.data.runtime_version, profile_dir:status.data.profile_dir}));
"""


class FixtureServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FixtureHandler)
        self.preview_pages: list[str] = []
        self.request_started = threading.Event()
        self.release_request = threading.Event()


class FixtureHandler(BaseHTTPRequestHandler):
    server: FixtureServer

    def do_GET(self) -> None:
        if self.path == "/hold":
            self.server.request_started.set()
            if not self.server.release_request.wait(timeout=10):
                self.send_error(504)
                return
            self._respond("finished", "text/plain")
            return
        title = "Draft list" if self.path == "/drafts" else "Preview ready"
        self._respond(f"""<!doctype html><html><body><h1>{title}</h1>
            <a href="/draft">Open draft</a><button>Preview draft</button><p></p>
            <script>
              document.querySelector('button').onclick = async () => {{
                const response = await fetch('/query', {{method: 'POST',
                  headers: {{'Content-Type': 'application/json'}},
                  body: JSON.stringify({{operation: 'preview', page: location.pathname}})}});
                if (response.ok) document.querySelector('p').textContent = 'Draft previewed';
              }};
            </script></body></html>""")

    def do_POST(self) -> None:
        if self.path != "/query":
            self.send_error(404)
            return
        record = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.preview_pages.append(record["page"])
        self._respond('{"ok":true}', "application/json")

    def _respond(self, content: str, content_type: str = "text/html") -> None:
        body = content.encode()
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def _example(skills: Path, skill: str, name: str) -> str:
    doc = (skills / f"browser-cli-{skill}" / "SKILL.md").read_text(encoding="utf-8")
    match = re.search(rf"<!-- example: {re.escape(name)} -->\n```\w+\n(.*?)\n```", doc, re.S)
    if not match:
        raise RuntimeError(f"Missing installed {skill} example: {name}")
    return match[1]


def _check_disconnected_request(
    server: FixtureServer, root: Path, env: dict[str, str], shell: Callable[..., str], example: str
) -> None:
    request_id = "disconnected-observation"
    with subprocess.Popen(
        [
            "browser-cli",
            "eval",
            "async () => await (await fetch('/hold')).text()",
            "--track",
            request_id,
            "--json",
        ],
        cwd=root,
        env={**env, "X_AGENT_ID": "wheel-explore"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as client:
        try:
            assert server.request_started.wait(timeout=5), "Tracked action never reached the page"
        finally:
            try:
                client.kill()
                client.wait(timeout=5)
            finally:
                server.release_request.set()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        progress = json.loads(shell(example, request_id=request_id, X_AGENT_ID="wheel-explore"))
        if progress["finished_at"] is not None:
            assert progress["execution_state"] == "completed", progress
            return
        time.sleep(0.05)
    raise RuntimeError(f"Tracked request did not finish after disconnect: {request_id}")


def _check_skills(
    root: Path, env: dict[str, str], server: FixtureServer, execute: Callable[..., str]
) -> list[str]:
    skills = root / "skills"
    execute(["browser-cli", "install-skills", "--target", str(skills)])
    json_helper = _example(skills, "explore", "json-helper")

    def shell(script: str, **variables: str) -> str:
        return execute(["bash", "-ec", json_helper + "\n" + script], variables=variables)

    def cli(*args: str, **variables: str) -> dict:
        return json.loads(execute(["browser-cli", *args], variables=variables))

    url = f"http://127.0.0.1:{server.server_port}"
    explore_env = {"X_AGENT_ID": "wheel-explore"}
    cli("open", url + "/drafts", "--json", X_AGENT_ID="wheel-other")
    owned_tabs = _example(skills, "explore", "owned-tabs")
    shell(
        owned_tabs
        + """
jq -e --arg id "$X_AGENT_ID" '.data.agent_scope.agent_id == $id and
  .data.agent_scope.empty_reason == "no_owned_tabs"' <<< "$status"
jq -e '.data.tabs == []' <<< "$tabs"
status=0
bcli_json snapshot --json 2>snapshot-error.json || status=$?
test "$status" -ne 0
jq -e '.error_code == "NO_ACTIVE_TAB"' snapshot-error.json
""",
        agent_id="wheel-explore",
    )
    cli("open", url + "/draft", "--json", **explore_env)
    tabs = cli("tabs", "--json", **explore_env)["data"]["tabs"]
    assert len(tabs) == 1 and tabs[0]["url"] == url + "/draft", tabs
    short_snapshot = _example(skills, "explore", "short-snapshot")
    observed = shell(
        short_snapshot
        + '\njq -e \'.data.view.tree_only and (.data | has("refs_summary") | not)\' <<< "$snapshot"',
        **explore_env,
    )
    action_ref = re.search(r'button "Preview draft".*?\[ref=([^]]+)\]', observed)
    assert action_ref, observed

    # Simulate a CLI whose help predates the byte and tree options.
    legacy_help = """
browser-cli() {
  if [[ $* == 'snapshot --help' ]]; then
    printf '%s\\n' 'snapshot --compact --role --max-lines'
  else
    command browser-cli "$@"
  fi
}
"""
    shell(
        legacy_help
        + short_snapshot
        + "\njq -e '.data.refs_summary | length > 0' <<< \"$snapshot\"",
        **explore_env,
    )

    response = shell(
        _example(skills, "explore", "wait-for-request"),
        action_ref=action_ref[1],
        request_id="tracked-preview",
        **explore_env,
    )
    assert json.loads(response)["status"] == 200, response
    _check_disconnected_request(
        server, root, env, shell, _example(skills, "explore", "request-status")
    )

    scaffold = root / "scaffold"
    shell(_example(skills, "delivery", "template-bundle"), scaffold_dir=str(scaffold))
    assert {path.name for path in scaffold.iterdir()} == {
        "task.py",
        "task.meta.json",
        "automation.toml",
    }
    task_dir = root / "task"
    task_dir.mkdir()
    shutil.copyfile(scaffold / "task.meta.json", task_dir / "task.meta.json")
    entrypoint = task_dir / "task.py"
    task_example = _example(skills, "converge", "task-entrypoint")
    entrypoint.write_text(task_example, encoding="utf-8")
    validate_and_run = _example(skills, "converge", "validate-and-run")
    task_env = {"task_dir": str(task_dir), "url": url + "/drafts", "X_AGENT_ID": "wheel-task"}
    run = json.loads(shell(validate_and_run, **task_env))
    assert run["data"]["status"] == "previewed", run
    assert server.preview_pages == ["/draft", "/draft"], server.preview_pages

    entrypoint.write_text(
        """from pathlib import Path
Path(__file__).with_name('imported').touch()

def run(flow, inputs):
    Path(__file__).with_name('ran').touch()
    return {"ok": False}
""",
        encoding="utf-8",
    )
    assert cli("task", "validate", str(task_dir))["data"]["valid"] is True
    assert (task_dir / "imported").exists() and not (task_dir / "ran").exists()
    failed = cli("task", "run", str(task_dir))
    assert failed["ok"] is True and failed["data"]["ok"] is False, failed
    shell(f"if ( {validate_and_run}\n); then exit 1; fi", **task_env)
    entrypoint.write_text(task_example, encoding="utf-8")

    publish = _example(skills, "delivery", "publish-and-inspect")
    shell(
        publish
        + '\njq -e \'.data.published.manifest_source == "generated_defaults" and .data.service.enabled and .data.service.next_run_at == null\' <<< "$receipt"',
        **task_env,
    )
    shutil.copyfile(scaffold / "automation.toml", task_dir / "automation.toml")
    shell(
        publish
        + '\njq -e \'.data.published.manifest_source == "task_dir" and .data.published.version == 2\' <<< "$receipt"',
        **task_env,
    )
    live = cli("automation", "list")["data"]["automations"]
    assert len(live) == 1 and live[0]["enabled"] and live[0]["schedule_kind"] == "manual", live
    return ["explore", "converge", "delivery"]


def run(wheel: Path) -> dict[str, object]:
    """Exercise a wheel in a disposable environment after launch permission checks."""
    ensure_browser_launch_allowed()
    node, uv = shutil.which("node"), shutil.which("uv")
    if node is None or uv is None or shutil.which("jq") is None or shutil.which("bash") is None:
        raise RuntimeError(
            "uv, Node.js 18+, Bash and jq are required for the installed-wheel smoke test."
        )
    if not wheel.is_file() or wheel.suffix != ".whl":
        raise ValueError(f"Wheel does not exist: {wheel}")
    with tempfile.TemporaryDirectory(prefix="bcli-wheel-") as temporary:
        root = Path(temporary).resolve()
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)
        env["BROWSER_CLI_HOME"] = str(root / "home")
        env["BROWSER_CLI_HEADLESS"] = "1"
        env["BROWSER_CLI_EXTENSION_HOST"] = "127.0.0.1"
        env["BROWSER_CLI_AUTOMATION_HOST"] = "127.0.0.1"
        env["BROWSER_CLI_AUTOMATION_PORT"] = "0"
        env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(root / "playwright"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            env["BROWSER_CLI_EXTENSION_PORT"] = str(probe.getsockname()[1])

        def execute(command: list[str], *, variables: dict[str, str] | None = None) -> str:
            result = subprocess.run(
                command,
                cwd=root,
                env={**env, **(variables or {})},
                text=True,
                capture_output=True,
                timeout=120,
            )
            if result.returncode:
                raise RuntimeError(
                    f"Command failed: {command[0]}\n{result.stdout}\n{result.stderr}"
                )
            return result.stdout

        venv = root / "venv"
        execute([uv, "venv", "--python", sys.executable, str(venv)])
        python = venv / "bin" / "python"
        # Exercise the built wheel with the Playwright version pinned for this CI run.
        execute(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(python),
                str(wheel),
                f"playwright=={version('playwright')}",
            ]
        )
        # Select the matching test browser in the wheel environment.
        if sys.platform == "darwin":
            execute([str(python), "-m", "playwright", "install", "--only-shell", "chromium"])
        else:
            execute([str(python), "-m", "playwright", "install", "ffmpeg"])
        test_browser = resolve_browser_test_executable(python=python, env=env)
        command = venv / "bin" / "browser-cli"
        env["PATH"] = str(command.parent) + os.pathsep + env["PATH"]
        paths = json.loads(execute([str(command), "paths", "--json"]))["data"]
        if not Path(paths["node_client"]).is_relative_to(venv):
            raise RuntimeError("Node client was resolved outside the clean installation.")
        scenario = root / "smoke.mjs"
        scenario.write_text(NODE_SCENARIO, encoding="utf-8")
        server = FixtureServer()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = json.loads(
                execute(
                    [
                        node,
                        str(scenario),
                        str(command),
                        f"http://127.0.0.1:{server.server_port}/",
                        str(test_browser),
                    ]
                )
            )
            return {
                "wheel": wheel.name,
                "clean_install": True,
                "test_browser": str(test_browser),
                "skill_examples": _check_skills(root, env, server, execute),
                **result,
            }
        finally:
            try:
                for args in (["automation", "stop"], ["stop"]):
                    subprocess.run(
                        [str(command), *args], cwd=root, env=env, capture_output=True, timeout=20
                    )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.wheel.resolve()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
