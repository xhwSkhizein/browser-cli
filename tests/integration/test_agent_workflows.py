"""Real-browser workflow and opt-in observation contracts, sharing one launch."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import socket
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from PIL import Image
from scripts.benchmark_agent_workflows import TASKS, Replay, local_runtime

from browser_cli.constants import get_app_paths
from browser_cli.daemon.models import DaemonRequest
from browser_cli.daemon.server import BrowserDaemonServer
from browser_cli.errors import NoActiveTabError
from browser_cli.refs.view import snapshot_json_bytes

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def browser_workflows():
    loop = asyncio.new_event_loop()
    unhandled = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    manager = local_runtime()
    app, url, _executable = loop.run_until_complete(manager.__aenter__())
    try:
        yield SimpleNamespace(loop=loop, app=app, url=url)
    finally:
        loop.run_until_complete(manager.__aexit__(None, None, None))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()
    assert unhandled == [], unhandled


@pytest.fixture
def runtime(browser_workflows):
    # The shared repository fixture unlinks sockets after each test. Rebind only
    # the transport here; keep the same browser and isolated test profile.
    server = None
    path = get_app_paths().socket_path
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        server = browser_workflows.loop.run_until_complete(
            asyncio.start_unix_server(
                BrowserDaemonServer(browser_workflows.app)._handle_client,
                path=str(path),
            )
        )
    try:
        yield browser_workflows
    finally:
        if server is not None:
            server.close()
            browser_workflows.loop.run_until_complete(server.wait_closed())


@pytest.mark.parametrize("task", TASKS)
@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize("view", ["default", "compact", "focused"])
def test_workflow_acceptance_is_identical_for_all_views(runtime, task, composed, view):
    replay = Replay(
        runtime.app,
        runtime.url,
        compact=view != "default",
        composed=composed,
        focus_main=view == "focused",
    )
    result = runtime.loop.run_until_complete(replay.run(task))
    assert result["passed"], result
    assert result["retries"] == 0
    assert result["model_rounds"] is None and result["agent_tool_calls"] is None
    if task == "timeout":
        failed = next(response for response in replay.responses if response["data"].get("errors"))
        error = failed["data"]["errors"][0]
        assert error["error_code"] == "INTERNAL_ERROR"  # compatibility
        assert error["meta"]["failure_kind"] == "timeout"
        assert error["execution_state"] == "unknown"


def test_scoped_snapshot_preserves_actionable_refs_and_reports_truncation(runtime):
    async def scenario():
        replay = Replay(runtime.app, runtime.url)
        await replay.data("open", url=runtime.url + "/form")
        full = await replay.snapshot()
        scope = replay.ref(full, "main", "Task")
        focused = await replay.data("snapshot", compact=True, scope=scope, roles=["button"])
        assert "Reference topic" not in focused["tree"]
        assert "Preview draft" in focused["tree"]
        preview = replay.ref(focused, "button", "Preview draft")
        assert preview == replay.ref(full, "button", "Preview draft")
        await replay.data("click", ref=preview)
        limited = await replay.data("snapshot", compact=True, scope=scope, max_lines=1)
        assert limited["view"]["truncated"] is True
        # Filtering is observation control, not a second ref namespace.
        await replay.data("click", ref=preview)
        unknown = await replay.request("snapshot", scope="deadbeef", compact=True)
        assert unknown["error_code"] == "REF_NOT_FOUND" and unknown["data"] == {}
        await replay.data("close")

    runtime.loop.run_until_complete(scenario())


def test_navigation_rejects_old_ref_even_when_new_page_has_the_same_label(runtime):
    async def scenario():
        replay = Replay(runtime.app, runtime.url)
        await replay.data("open", url=runtime.url + "/resilience")
        snapshot = await replay.snapshot()
        original = replay.ref(snapshot, "button", "Original action")
        await replay.data(
            "eval", code="() => document.querySelector('#navigate').href = '/resilience?second'"
        )
        await replay.data("click", ref=replay.ref(snapshot, "link", "Account page"))
        await replay.data(
            "eval",
            code="() => { document.querySelector('#original').onclick = () => document.querySelector('#marker').textContent = 'wrong'; }",
        )
        response = await replay.request("click", ref=original)
        assert response["error_code"] == "STALE_SNAPSHOT"
        assert response["meta"]["failure_kind"] == "page_changed"
        assert response["execution_state"] == "not_started"
        marker = await replay.data(
            "eval", code="() => document.querySelector('#marker').textContent"
        )
        assert marker["result"] == "unchanged"
        await replay.data("close")

    runtime.loop.run_until_complete(scenario())


def test_interactive_scope_filters_before_truncation_and_keeps_refs_usable(runtime):
    async def scenario():
        replay = Replay(runtime.app, runtime.url)
        await replay.data("open", url=runtime.url + "/form")
        full = await replay.snapshot()
        scope = replay.ref(full, "main", "Task")
        scoped = await replay.data(
            "snapshot", compact=True, interactive=True, scope=scope, roles=["main"]
        )
        assert scoped["view"]["interactive"] is True
        assert scoped["view"]["truncated"] is False
        assert "Local draft" not in scoped["tree"] and "Reference topic" not in scoped["tree"]
        assert "Name" in scoped["tree"] and "Preview draft" in scoped["tree"]
        ref = replay.ref(scoped, "button", "Preview draft")
        assert ref == replay.ref(full, "button", "Preview draft")
        limited = await replay.data(
            "snapshot", compact=True, interactive=True, scope=scope, max_lines=1
        )
        assert limited["view"]["truncated"] is True
        assert limited["view"]["returned_lines"] == limited["view"]["returned_refs"] == 1
        assert len(limited["refs_summary"]) == 1
        assert "snapshot truncated" in limited["tree"]
        await replay.data("click", ref=ref)
        # A matching region without controls is empty, not a stale scope.
        heading = replay.ref(full, "heading", "Local draft")
        empty = await replay.data("snapshot", interactive=True, scope=heading)
        assert empty["tree"] == "(empty)" and empty["refs_summary"] == []
        assert empty["view"]["matched_lines"] == 0 and empty["view"]["truncated"] is False
        await replay.data("close")

    runtime.loop.run_until_complete(scenario())


def test_fill_form_partial_effect_is_unknown_and_blocks_later_batch_steps(runtime):
    async def scenario():
        replay = Replay(runtime.app, runtime.url)
        await replay.data("open", url=runtime.url + "/form")
        full = await replay.snapshot()
        await replay.data(
            "eval",
            code="""() => {
          window.fixtureEffects = {fills: 0, enters: 0, later: false};
          document.querySelector('input').addEventListener('input', () => {
            window.fixtureEffects.fills++;
            history.replaceState({}, '', '/form?next');
          }, {once: true});
          document.addEventListener('keydown', event => {
            if (event.key === 'Enter') window.fixtureEffects.enters++;
          });
        }""",
        )
        failed = await replay.data(
            "batch",
            result_mode="last",
            commands=[
                {
                    "action": "fill-form",
                    "args": {
                        "fields": [{"ref": replay.ref(full, "textbox", "Name"), "text": "Local"}],
                        "submit": True,
                    },
                },
                {"action": "eval", "args": {"code": "() => window.fixtureEffects.later = true"}},
            ],
        )
        assert failed["success"] is False and failed["completed_count"] == 1
        error = failed["errors"][0]
        assert error["error_code"] == "STALE_SNAPSHOT"
        assert (
            error["execution_state"] == "unknown"
            and error["meta"]["failure_kind"] == "page_changed"
        )
        effects = await replay.data(
            "eval",
            code="() => ({...window.fixtureEffects, value: document.querySelector('input').value})",
        )
        assert effects["result"] == {"fills": 1, "enters": 0, "later": False, "value": "Local"}
        await replay.data("close")

    runtime.loop.run_until_complete(scenario())


def test_completed_browser_effect_survives_cleanup_failure_without_replay(runtime):
    async def scenario():
        replay = Replay(runtime.app, runtime.url)
        await replay.data("open", url=runtime.url + "/form")
        service = runtime.app.state.browser_service
        original = service.end_command

        async def fail_after_cleanup():
            await original()
            raise NoActiveTabError("Fixture cleanup failure after browser success")

        with patch.object(service, "end_command", fail_after_cleanup):
            failed = await replay.data(
                "batch",
                commands=[
                    {"action": "eval", "args": {"code": "() => window.fixtureEffects = 1"}},
                    {"action": "eval", "args": {"code": "() => window.fixtureEffects++"}},
                ],
            )
        assert failed["success"] is False and failed["completed_count"] == 1
        assert failed["errors"][0]["execution_state"] == "completed"
        result = await replay.data("eval", code="() => window.fixtureEffects")
        assert result["result"] == 1
        await replay.data("close")

    runtime.loop.run_until_complete(scenario())


async def agent_command(runtime, command, *, agent="recovery-owner", **args):
    return (await runtime.app.execute(DaemonRequest(command, args, agent, uuid4().hex))).to_dict()


async def agent_data(runtime, command, *, agent="recovery-owner", **args):
    response = await agent_command(runtime, command, agent=agent, **args)
    assert response["ok"], response
    return response["data"]


def test_manual_dialog_can_resume_the_owners_running_batch(runtime):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        await agent_data(runtime, "dialog-setup", action="manual")
        batch = asyncio.create_task(
            agent_data(
                runtime,
                "batch",
                commands=[{"action": "eval", "args": {"code": "() => confirm('Local fixture')"}}],
            )
        )
        try:
            other = await asyncio.wait_for(
                agent_command(runtime, "dialog", agent="other", current=True), 2
            )
            assert other["error_code"] == "NO_ACTIVE_TAB"

            async def answer_pending():
                while True:
                    answer = await agent_command(runtime, "dialog", current=True, dismiss=True)
                    if answer["ok"]:
                        assert answer["data"]["handled"] is True
                        break
                    assert answer["error_code"] == "NO_PENDING_DIALOG", answer
                    await asyncio.sleep(0.025)

            await asyncio.wait_for(answer_pending(), 5)
            result = await asyncio.wait_for(batch, 2)
            assert result["results"][0]["data"]["result"] is False
            empty = await agent_command(runtime, "dialog", current=True)
            assert empty["error_code"] == "NO_PENDING_DIALOG"
        finally:
            if not batch.done():
                await agent_data(runtime, "close")
                await asyncio.gather(batch, return_exceptions=True)
            else:
                await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_editor_ref_replaces_contents_and_submits_the_application_value(runtime):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        try:
            snapshot = await agent_data(runtime, "snapshot", interactive=True)
            editors = [ref for ref in snapshot["refs_summary"] if ref["name"] == "Editor"]
            assert len(editors) == 2
            editor_ref = editors[0]["ref"]
            text = '新内容\n{"term": "hello"}'
            await agent_data(runtime, "fill", ref=editor_ref, text=text)
            await agent_data(runtime, "network-start")
            await agent_data(runtime, "click", ref=Replay.ref(snapshot, "button", "Save document"))
            record = (
                await agent_data(runtime, "network-wait", url_contains="/effects", method="POST")
            )["record"]
            assert json.loads(record["request_post_data"])["nested"] == [text]
            current = await agent_data(
                runtime,
                "eval",
                code="() => [...document.querySelectorAll('[contenteditable]')].map(el => el.innerText)",
            )
            assert current["result"] == [text, "untouched"]
            await agent_data(runtime, "fill", ref=editor_ref, text="")
            value = await agent_data(runtime, "eval", code="() => window.editorValue")
            assert not value["result"].strip()
            readonly = await agent_command(
                runtime, "fill", ref=Replay.ref(snapshot, "textbox", "Readonly"), text="changed"
            )
            assert readonly["execution_state"] == "not_started"
            assert readonly["meta"]["failure_kind"] == "not_editable"
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


@pytest.mark.skipif(
    shutil.which("node") is None, reason="The extension CDP integration test requires Node.js."
)
def test_extension_editor_path_dispatches_real_chrome_input(runtime):
    async def scenario():
        url = runtime.url + "/recovery"
        page_id = (await agent_data(runtime, "open", url=url))["page"]["page_id"]
        await agent_data(runtime, "network-start")
        driver = runtime.app.state.browser_service._playwright
        page = driver._service._require_page(page_id)
        cdp = await page.context.new_cdp_session(page)
        script = Path(__file__).with_name("extension_cdp_fill.mjs")
        process = await asyncio.create_subprocess_exec(
            "node",
            str(script),
            url,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            while line := await process.stdout.readline():
                message = json.loads(line)
                response = {"id": message["id"]}
                try:
                    response["result"] = await cdp.send(message["method"], message.get("params"))
                except Exception as exc:
                    response["error"] = str(exc)
                process.stdin.write((json.dumps(response) + "\n").encode())
                await process.stdin.drain()
            stderr = await process.stderr.read()
            assert await process.wait() == 0, stderr.decode()
            saved = await agent_data(
                runtime, "network-wait", method="POST", url_contains="/effects"
            )
            assert json.loads(saved["record"]["request_post_data"])["nested"] == [
                '你好\n{"term": "native"}'
            ]
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await cdp.detach()
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 20))


def test_dynamic_page_keeps_viewport_image_pixels(runtime, tmp_path):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        try:
            await agent_data(
                runtime,
                "eval",
                code="""() => {
                const below = document.querySelector('#below');
                let height = 3000;
                window.growth = setInterval(() => below.style.height = `${++height}px`, 4);
            }""",
            )
            captures = []
            for index in range(3):
                path = tmp_path / f"viewport-{index}.png"
                captured = await agent_data(runtime, "screenshot", path=str(path))
                with Image.open(io.BytesIO(path.read_bytes())) as image:
                    assert image.convert("RGB").getpixel((5, 5)) == (255, 0, 0)
                    assert image.size == tuple(
                        captured["screenshot_size"][key] for key in ("width", "height")
                    )
                captures.append(captured["capture"])
            assert any("page_height" in capture["changed_fields"] for capture in captures)
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_scoped_status_and_unknown_ref_keep_other_pages_private(runtime):
    async def scenario():
        page = (await agent_data(runtime, "open", url=runtime.url + "/recovery?owner-only"))["page"]
        try:
            fresh = await agent_data(runtime, "runtime-status", agent="not-owner")
            assert fresh["tabs"]["records"] == []
            assert fresh["agent_scope"]["empty_reason"] == "no_owned_tabs"
            assert "owner-only" not in json.dumps(fresh)
            assert (await agent_data(runtime, "tabs", agent="not-owner"))["agent_scope"][
                "visible_tab_count"
            ] == 0
            owner = await agent_data(runtime, "runtime-status")
            assert owner["agent_scope"]["active_page_id"] == page["page_id"]
            snapshot = await agent_data(runtime, "snapshot")
            rejected = await agent_command(runtime, "click", ref="deadbeef")
            assert rejected["error_code"] == "REF_NOT_FOUND"
            assert rejected["execution_state"] == "not_started"
            assert rejected["meta"]["reference"]["snapshot_id"] == snapshot["snapshot_id"]
            timeout = await agent_command(runtime, "wait", seconds=0.05, text="Never appears")
            assert timeout["meta"]["timeout"] == {"stage": "browser_wait", "timeout_seconds": 0.05}
            assert "Traceback" not in timeout["error_message"]
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_network_cursor_excludes_older_matching_requests(runtime):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        try:
            await agent_data(
                runtime,
                "eval",
                code="async () => { window.old = (await sendFixture('search', true, 0.12)).text(); }",
            )
            cursor = (await agent_data(runtime, "network-start"))["cursor"]
            await agent_data(
                runtime,
                "eval",
                code="""async () => {
                window.page = (await sendFixture('paging', true, 0.01)).text();
                window.next = (await sendFixture('search', true, 0.22)).text();
            }""",
            )
            received = await agent_data(
                runtime,
                "network-wait",
                after=cursor,
                method="POST",
                request_json_eq=[["/operation", '"search"'], ["/nested/0", "true"]],
            )
            record = received["record"]
            assert json.loads(record["request_post_data"])["delay"] == 0.22
            invalid = await agent_command(
                runtime, "network-wait", after="old:0", timeout_seconds=0.05
            )
            assert invalid["error_code"] == "INVALID_NETWORK_CURSOR"
            short = await agent_command(
                runtime,
                "network-wait",
                after=cursor,
                request_json_eq=[["/nested/0", "1"]],
                timeout_seconds=0.05,
            )
            assert short["meta"]["timeout"]["stage"] == "network_record"
            assert short["meta"]["network_wait"]["matching_request_pending"] is False
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_tracked_request_survives_client_disconnect_without_replaying_write(runtime):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        request_id = "local-write-" + uuid4().hex
        args = {
            "code": f"async () => await (await sendFixture('{request_id}', 'write', 0.45)).text()"
        }
        wire = {
            "action": "eval",
            "args": args,
            "agent_id": "recovery-owner",
            "request_id": request_id,
            "track": True,
        }

        def count():
            with urllib.request.urlopen(
                f"{runtime.url}/effects?operation={request_id}", timeout=2
            ) as response:
                return int(response.read())

        try:
            _reader, writer = await asyncio.open_unix_connection(get_app_paths().socket_path)
            writer.write((json.dumps(wire) + "\n").encode())
            await writer.drain()
            try:
                while await asyncio.to_thread(count) == 0:
                    await asyncio.sleep(0.01)
                busy = await agent_command(runtime, "snapshot")
                assert busy["blocked_by"]["request_id"] == request_id
            finally:
                writer.close()
                await writer.wait_closed()
            forbidden = await agent_command(
                runtime, "request-status", agent="other", request_id=request_id
            )
            assert forbidden["error_code"] == "REQUEST_NOT_FOUND"
            duplicate = await runtime.app.execute(DaemonRequest.from_dict(wire))
            assert duplicate.error_code == "REQUEST_ID_IN_USE"
            while True:
                progress = await agent_data(runtime, "request-status", request_id=request_id)
                if progress["finished_at"] is not None:
                    break
                await asyncio.sleep(0.01)
            assert progress["execution_state"] == "completed"
            assert "code" not in progress and "result" not in progress
            assert await asyncio.to_thread(count) == 1
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_navigation_preserves_the_owned_tab_and_diagnoses_a_refused_connection(runtime):
    async def scenario():
        original = (await agent_data(runtime, "open", url=runtime.url + "/form"))["page"]
        try:
            snapshot = await agent_data(runtime, "snapshot", interactive=True)
            ref = Replay.ref(snapshot, "button", "Preview draft")
            redirected = (await agent_data(runtime, "navigate", url=runtime.url + "/redirect"))[
                "page"
            ]
            assert redirected["page_id"] == original["page_id"] and redirected["url"].endswith(
                "/recovery"
            )
            old_ref = await agent_command(runtime, "click", ref=ref)
            assert old_ref["error_code"] == "NO_SNAPSHOT_CONTEXT"
            assert old_ref["execution_state"] == "not_started"

            http_error = (await agent_data(runtime, "navigate", url=runtime.url + "/missing"))[
                "page"
            ]
            assert http_error["url"].endswith("/missing")
            assert "Not found" in (await agent_data(runtime, "html"))["html"]

            with socket.socket() as port:
                port.bind(("127.0.0.1", 0))
                refused_url = f"http://127.0.0.1:{port.getsockname()[1]}/"
            refused = await agent_command(runtime, "open", url=refused_url)
            assert refused["error_code"] == "NAVIGATION_FAILED"
            details = refused["meta"]["navigation"]
            assert details["requested_url"] == refused_url
            assert details["reason"] in {
                "net::ERR_CONNECTION_REFUSED",
                "net::ERR_CONNECTION_TIMED_OUT",
            }
            assert details["page_retained"] is False
            existing = await agent_command(runtime, "navigate", url=refused_url, timeout=2)
            assert existing["error_code"] == "NAVIGATION_FAILED"
            assert existing["meta"]["navigation"]["page_retained"] is True
            recovered = (await agent_data(runtime, "navigate", url=runtime.url + "/form"))["page"]
            assert recovered["page_id"] == original["page_id"]
            tabs = (await agent_data(runtime, "tabs"))["tabs"]
            assert [tab["page_id"] for tab in tabs] == [original["page_id"]]
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_snapshot_byte_budget_keeps_real_semantic_refs(runtime):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        try:
            await agent_data(
                runtime,
                "eval",
                code="""() => {
                document.body.replaceChildren(document.querySelector('form'));
                for (let i = 0; i < 24; i++) {
                    const button = document.createElement('button');
                    button.textContent = '更多按钮'.repeat(6) + i;
                    document.body.append(button);
                }
            }""",
            )
            full = await agent_data(runtime, "snapshot", interactive=True)
            target = Replay.ref(full, "button", "Save document")
            limited = await agent_data(
                runtime,
                "snapshot",
                interactive=True,
                roles=["button"],
                tree_only=True,
                max_bytes=768,
            )
            assert snapshot_json_bytes(full) > 768 >= snapshot_json_bytes(limited)
            assert limited["view"]["truncation_reasons"] == ["max_bytes"]
            assert "refs_summary" not in limited
            assert f"[ref={target}]" in limited["tree"]
            await agent_data(runtime, "network-start")
            await agent_data(runtime, "click", ref=target)
            saved = await agent_data(
                runtime, "network-wait", url_contains="/effects", method="POST"
            )
            assert json.loads(saved["record"]["request_post_data"])["operation"] == "save"
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 15))


def test_cli_request_template_exports_without_sending_and_can_be_reused(runtime, tmp_path):
    async def scenario():
        await agent_data(runtime, "open", url=runtime.url + "/recovery")
        spec = {
            "query": {"mode": "keep"},
            "body": {"/operation": "keep", "/nested/0/limit": {"parameter": "limit"}},
        }
        spec_file = tmp_path / "fields.json"
        output_file = tmp_path / "template.json"
        spec_file.write_text(json.dumps(spec), encoding="utf-8")
        try:
            await agent_data(runtime, "network-start")
            await agent_data(
                runtime,
                "eval",
                code="""async () => await (await fetch('/effects?mode=compact&signature=private-query', {
                method:'POST', headers:{'Content-Type':'application/json', Authorization:'Bearer private-header'},
                body: JSON.stringify({operation:'template-read', nested:[{limit:2, session_token:'private-token'}], delay:0})
            })).text()""",
            )
            completed = await agent_data(
                runtime, "network-wait", method="POST", url_contains="/effects"
            )
            request_id = completed["record"]["request_id"]
            cleared = await agent_data(runtime, "network", method="POST", url_contains="/effects")
            assert [record["request_id"] for record in cleared["records"]] == [request_id]

            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "browser_cli.cli.main",
                "network-template",
                "export",
                request_id,
                "--spec",
                str(spec_file),
                "--output",
                str(output_file),
                "--json",
                env={**os.environ, "X_AGENT_ID": "recovery-owner"},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(child.communicate(), 5)
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            assert child.returncode == 0, (stdout, stderr)
            assert json.loads(stdout)["data"]["artifact"]["source"] == "data.template"
            written = output_file.read_text(encoding="utf-8")
            assert "private-" not in written
            template = json.loads(written)
            assert template["parameters"] == {"limit": "number"}
            assert template["query"] == {"mode": {"value": "compact"}}
            count = await agent_data(
                runtime,
                "eval",
                code="async () => await (await fetch('/effects?operation=template-read')).text()",
            )
            assert count["result"] == "1"

            await agent_data(runtime, "open", url=runtime.url + "/recovery", agent="template-other")
            try:
                foreign = await agent_command(
                    runtime,
                    "network-template-export",
                    agent="template-other",
                    request_id=request_id,
                    spec=spec,
                )
                assert foreign["error_code"] == "NETWORK_REQUEST_NOT_FOUND"
            finally:
                await agent_data(runtime, "close", agent="template-other")

            for limit in (3, 12):
                body = {
                    "operation": template["body_fields"]["/operation"]["value"],
                    "nested": [{"limit": limit}],
                    "delay": 0,
                }
                url = (
                    template["origin"]
                    + template["path"]
                    + "?mode="
                    + template["query"]["mode"]["value"]
                )
                echoed = await agent_data(
                    runtime,
                    "eval",
                    code=f"""async () => await (await fetch({json.dumps(url)}, {{
                    method: 'POST', headers: {{'Content-Type': {json.dumps(template["content_type"])}}},
                    body: JSON.stringify({json.dumps(body)})
                }})).json()""",
                )
                assert echoed["result"]["nested"][0]["limit"] == limit
        finally:
            await agent_data(runtime, "close")

    runtime.loop.run_until_complete(asyncio.wait_for(scenario(), 20))
