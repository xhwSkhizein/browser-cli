from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import playwright.async_api as playwright_async_api
import pytest

from browser_cli.browser.service import BrowserService
from browser_cli.errors import OperationFailedError
from browser_cli.profiles.discovery import ChromeEnvironment


def test_canceling_read_only_wait_consumes_late_page_close_without_replay():
    async def scenario():
        started, closed, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []
        unhandled = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

        class Page:
            async def wait_for_timeout(self, _milliseconds):
                calls.append("wait")
                started.set()
                try:
                    await closed.wait()
                    raise RuntimeError("Page closed")
                finally:
                    settled.set()

        service = BrowserService()
        service._pages["page"] = Page()
        task = asyncio.create_task(service.wait("page", seconds=1))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not settled.is_set()  # the protocol read was not canceled
        closed.set()
        await asyncio.wait_for(settled.wait(), 1)
        # Let the retained task and its exception consumer finish.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert calls == ["wait"]
        assert unhandled == []

    asyncio.run(scenario())


def test_navigation_reports_refusal_after_the_chrome_error_page_commits():
    async def scenario():
        refused = asyncio.Event()
        requested_url = "http://127.0.0.1:12345/"
        error_page = "chrome-error://chromewebdata/"

        class Page(_FakePage):
            @property
            def main_frame(self):
                return self

            async def goto(self, url, *, wait_until, timeout):
                self.goto_calls.append(url)
                refused.set()
                raise RuntimeError(f"Page.goto: net::ERR_CONNECTION_REFUSED at {url}")

        page = Page("https://example.com/")
        service = BrowserService()
        service._pages["page"] = page
        navigation = asyncio.create_task(service.navigate("page", requested_url))
        await refused.wait()
        assert not navigation.done()
        page.url = error_page
        for listener in page.event_handlers["framenavigated"]:
            listener(page)

        with pytest.raises(OperationFailedError) as captured:
            await asyncio.wait_for(navigation, 1)
        assert captured.value.error_code == "NAVIGATION_FAILED"
        assert captured.value.payload["navigation"] == {
            "stage": "navigation",
            "requested_url": requested_url,
            "landed_url": error_page,
            "reason": "net::ERR_CONNECTION_REFUSED",
            "page_retained": True,
        }
        assert page.goto_calls == [requested_url]
        assert not page.event_handlers["framenavigated"]

    asyncio.run(scenario())


@pytest.fixture(autouse=True)
def _allow_mock_browser_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("browser_cli.browser.service.ensure_browser_launch_allowed", lambda: None)


class _FakePage:
    def __init__(
        self,
        url: str = "about:blank",
        *,
        title: str = "blank",
        close_yields: bool = False,
    ) -> None:
        self.url = url
        self._title = title
        self._close_yields = close_yields
        self.closed = False
        self.goto_calls: list[str] = []
        self.event_handlers: dict[str, list[Any]] = {}

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        if self._close_yields:
            await asyncio.sleep(0)
        self.closed = True

    async def title(self) -> str:
        return self._title

    async def goto(self, url: str, *, wait_until: str, timeout: float) -> None:
        _ = wait_until
        _ = timeout
        self.url = url
        self._title = f"title:{url}"
        self.goto_calls.append(url)

    async def wait_for_timeout(self, timeout_ms: int) -> None:
        _ = timeout_ms

    async def evaluate(self, script: str) -> Any:
        if "outerHTML" in script:
            return f"<html>{self.url}</html>"
        if "scrollHeight" in script:
            return 100
        return None

    def on(self, event_name: str, handler: Any) -> None:
        self.event_handlers.setdefault(event_name, []).append(handler)

    def remove_listener(self, event_name: str, handler: Any) -> None:
        handlers = self.event_handlers.get(event_name, [])
        if handler in handlers:
            handlers.remove(handler)


class _FakeContext:
    def __init__(
        self, startup_pages: list[_FakePage], *, close_yields_on_new_pages: bool = False
    ) -> None:
        self._pages = list(startup_pages)
        self._close_yields_on_new_pages = close_yields_on_new_pages
        self.new_page_calls = 0
        self.closed = False

    @property
    def pages(self) -> list[_FakePage]:
        return [page for page in self._pages if not page.is_closed()]

    async def add_init_script(self, script: str) -> None:
        _ = script

    async def new_page(self) -> _FakePage:
        self.new_page_calls += 1
        if not self.pages:
            raise RuntimeError("Target.createTarget: Failed to open a new tab")
        page = _FakePage(close_yields=self._close_yields_on_new_pages)
        self._pages.append(page)
        return page

    async def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, context: _FakeContext) -> None:
        self._context = context

    async def launch_persistent_context(self, **kwargs):
        _ = kwargs
        return self._context


class _FakePlaywrightManager:
    def __init__(self, context: _FakeContext) -> None:
        self.chromium = _FakeChromium(context)

    async def stop(self) -> None:
        return None


class _FakeAsyncPlaywright:
    def __init__(self, context: _FakeContext) -> None:
        self._manager = _FakePlaywrightManager(context)

    async def start(self) -> _FakePlaywrightManager:
        return self._manager


def _chrome_environment(tmp_path: Path) -> ChromeEnvironment:
    profile_root = tmp_path / "profile"
    profile_root.mkdir()
    (profile_root / "Default").mkdir()
    return ChromeEnvironment(
        executable_path=Path("/usr/bin/google-chrome"),
        user_data_dir=profile_root,
        profile_directory="Default",
        source="managed",
    )


def test_startup_keeps_blank_page_for_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage()
        context = _FakeContext([startup_page])
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        await service.ensure_started()

        assert startup_page.closed is False
        assert service._reusable_startup_pages == [startup_page]  # noqa: SLF001
        await service.stop()

    asyncio.run(_scenario())


def test_new_tab_reuses_startup_blank_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage()
        context = _FakeContext([startup_page])
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        page = await service.new_tab(url="https://example.com/start")

        assert page["url"] == "https://example.com/start"
        assert context.new_page_calls == 0
        assert startup_page.goto_calls == ["https://example.com/start"]
        await service.stop()

    asyncio.run(_scenario())


def test_read_page_reuses_startup_blank_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage()
        context = _FakeContext([startup_page])
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        payload = await service.read_page(url="https://example.com/read")

        assert payload["url"] == "https://example.com/read"
        assert startup_page.goto_calls == ["https://example.com/read"]
        assert context.new_page_calls == 1
        assert len(service._reusable_startup_pages) == 1  # noqa: SLF001
        assert service._reusable_startup_pages[0].url == "about:blank"  # noqa: SLF001
        await service.stop()

    asyncio.run(_scenario())


def test_repeated_read_page_calls_keep_context_usable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage()
        context = _FakeContext([startup_page])
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        first = await service.read_page(url="https://example.com/one")
        second = await service.read_page(url="https://example.com/two")

        assert first["url"] == "https://example.com/one"
        assert second["url"] == "https://example.com/two"
        assert context.new_page_calls == 2
        await service.stop()

    asyncio.run(_scenario())


def test_concurrent_close_tab_keeps_context_usable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage(close_yields=True)
        context = _FakeContext([startup_page], close_yields_on_new_pages=True)
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        first = await service.new_tab(url="https://example.com/one")
        second = await service.new_tab(url="https://example.com/two")

        await asyncio.gather(
            service.close_tab(first["page_id"]),
            service.close_tab(second["page_id"]),
        )

        reopened = await service.new_tab(url="https://example.com/after-close")

        assert reopened["url"] == "https://example.com/after-close"
        await service.stop()

    asyncio.run(_scenario())


def test_non_blank_startup_page_falls_back_to_new_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage(url="chrome://newtab/")
        context = _FakeContext([startup_page])
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        page = await service.new_tab(url="https://example.com/fallback")

        assert page["url"] == "https://example.com/fallback"
        assert context.new_page_calls == 1
        await service.stop()

    asyncio.run(_scenario())


def test_stop_clears_reusable_startup_page_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _scenario() -> None:
        startup_page = _FakePage()
        context = _FakeContext([startup_page])
        monkeypatch.setattr(
            playwright_async_api, "async_playwright", lambda: _FakeAsyncPlaywright(context)
        )
        service = BrowserService(chrome_environment=_chrome_environment(tmp_path))

        await service.ensure_started()
        await service.stop()

        assert service._reusable_startup_pages == []  # noqa: SLF001

    asyncio.run(_scenario())
