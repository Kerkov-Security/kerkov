"""LocalBrowser: profile choice, approval, guidance and cleanup."""

import asyncio
import json
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from kerkov.core.browser import local_browser as module
from kerkov.core.browser.local_browser import (
    SERVER_PACKAGE,
    LocalBrowser,
    LocalBrowserError,
    choose_profile,
    find_npx,
)
from kerkov.core.browser.local_browser_profiles import (
    CHROME,
    EDGE,
    EXTENSION_ID,
    EXTENSION_URL,
    BrowserProfile,
    profiles_with_extension,
    user_data_directory,
)

_DEFAULT = BrowserProfile(CHROME, "Default", "Default")
_CTF = BrowserProfile(CHROME, "Profile 2", "CTF")
_EDGE = BrowserProfile(EDGE, "Default", "Default")
_OPEN_TAB = "### Result\n- 0: (current) [Library](https://ctf.example/)"
_NAMES = (
    "browser_click",
    "browser_evaluate",
    "browser_find",
    "browser_navigate",
    "browser_press_key",
    "browser_run_code_unsafe",
    "browser_snapshot",
    "browser_tabs",
    "browser_type",
    "browser_wait_for",
)


class _FakeClient:
    """Stands in for the SDK client of a connected Playwright MCP server."""

    server_capabilities = SimpleNamespace(tools=object())

    def __init__(self, answer: str = _OPEN_TAB, is_error: bool = False) -> None:
        self.answer, self.is_error = answer, is_error
        self.calls: List[tuple[str, Dict[str, Any]]] = []
        self.open = False
        self.blocked: Optional[asyncio.Event] = None
        self.lost = asyncio.Event()

    @asynccontextmanager
    async def session(self):
        self.open = True
        try:
            # As in the SDK, a lost transport cancels the block that holds it.
            async with asyncio.TaskGroup() as transport:
                watcher = transport.create_task(self._fail_when_lost())
                yield self
                watcher.cancel()
        finally:
            self.open = False

    async def _fail_when_lost(self) -> None:
        await self.lost.wait()
        raise ConnectionError("server exited")

    async def list_tools(self, **_: Any) -> Any:
        schema = {"type": "object", "properties": {"action": {"type": "string"}}}
        tools = [
            SimpleNamespace(name=name, description=name, input_schema=schema)
            for name in _NAMES
        ]
        return SimpleNamespace(tools=tools, next_cursor=None)

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.blocked is not None:
            await self.blocked.wait()
        content = [SimpleNamespace(type="text", text=self.answer)]
        return SimpleNamespace(
            content=content, structured_content=None, is_error=self.is_error
        )


def _browser(tmp_path: Path, client: _FakeClient) -> LocalBrowser:
    return LocalBrowser(
        directory=tmp_path / "local-browser",
        client_factory=client.session,
        find_profiles=lambda: [_DEFAULT],
        find_command=lambda _directory: "npx",
    )


def _install(root: Path, directory: str) -> None:
    (root / directory / "Extensions" / EXTENSION_ID).mkdir(parents=True)


def test_connect_waits_for_the_operator_and_offers_only_the_allowed_tools(
    tmp_path: Path,
) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        assert browser.tools() == [] and browser.prompts({"browser"}) == []
        status = await browser.connect()

        # Listing tabs is what makes the server open its approval page.
        assert client.calls == [("browser_tabs", {"action": "list"})]
        assert status.connected and status.browser == "Chrome, profile Default"
        assert status.tabs == ("0: (current) [Library](https://ctf.example/)",)
        names = [tool.name for tool in browser.tools()]
        assert names == sorted(names) and len(names) == 8
        assert not {"local_browser_evaluate", "local_browser_run_code_unsafe"} & set(
            names
        )

        assert await browser.disconnect()
        assert not client.open and browser.tools() == []
        assert browser.prompts({"browser"}) == [] and not browser.status().connected
        assert not await browser.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("### Error\nBrowser logs:\nUser closed the connect page", "declined"),
        ("### Error\nextension did not connect within 180s", "Nobody approved"),
        ("### Error\n\x1b[2mError: something else\x1b[22m", "Error: something else"),
    ],
)
def test_a_refused_connection_stops_the_server_and_can_be_retried(
    tmp_path: Path, answer: str, expected: str
) -> None:
    client = _FakeClient(answer, is_error=True)
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        with pytest.raises(LocalBrowserError, match=expected) as caught:
            await browser.connect()
        assert "\x1b" not in str(caught.value)
        assert not client.open and not browser.connected

        client.answer, client.is_error = _OPEN_TAB, False
        assert (await browser.connect()).connected
        await browser.disconnect()

    asyncio.run(scenario())


def test_no_supported_tools_closes_the_server_before_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(__name__ + "._NAMES", ("browser_evaluate",))
            with pytest.raises(LocalBrowserError, match="no supported browser tools"):
                await browser.connect()
        assert not client.open and not client.calls
        assert browser.status() == module.LocalBrowserStatus(
            connected=False, detail="off"
        )
        assert not await browser.disconnect()
        assert (await browser.connect()).connected
        await browser.disconnect()

    asyncio.run(scenario())


def test_cancelling_the_wait_for_approval_stops_the_server(tmp_path: Path) -> None:
    client = _FakeClient()

    async def scenario() -> None:
        client.blocked = asyncio.Event()
        browser = _browser(tmp_path, client)
        connecting = asyncio.create_task(browser.connect())
        while not client.calls:
            await asyncio.sleep(0)
        assert browser.tools() == []
        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connecting
        assert not client.open and not browser.connected

    asyncio.run(scenario())


def test_overlapping_connects_start_one_server(tmp_path: Path) -> None:
    clients: List[_FakeClient] = []

    def factory() -> Any:
        clients.append(_FakeClient())
        return clients[-1].session()

    browser = _browser(tmp_path, _FakeClient())
    browser._client_factory = factory

    async def scenario() -> None:
        first, second = await asyncio.gather(
            browser.connect(), browser.connect(), return_exceptions=True
        )
        assert not isinstance(first, BaseException) and first.connected
        assert isinstance(second, LocalBrowserError)
        assert "already connecting" in str(second)

        assert await browser.disconnect()
        assert [client.open for client in clients] == [False]

    asyncio.run(scenario())


def test_disconnect_ends_a_wait_for_approval(tmp_path: Path) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        client.blocked = asyncio.Event()
        connecting = asyncio.create_task(browser.connect())
        async with asyncio.timeout(5):
            while not client.calls:
                await asyncio.sleep(0)
            # Two at once, as when a socket closes during `/browser off`.
            stopped = await asyncio.gather(browser.disconnect(), browser.disconnect())
            assert stopped == [True, True]
            with pytest.raises(LocalBrowserError, match="stopped while connecting"):
                await connecting
        assert not client.open and not browser.connected

        client.blocked = None
        assert (await browser.connect()).connected
        await browser.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_caller", [False, True])
def test_stopping_during_profile_discovery_starts_no_server(
    tmp_path: Path, cancel_caller: bool
) -> None:
    client = _FakeClient()
    searching, release = threading.Event(), threading.Event()

    def find_profiles() -> List[BrowserProfile]:
        searching.set()
        release.wait(5)
        return [_DEFAULT]

    browser = _browser(tmp_path, client)
    browser._find_profiles = find_profiles

    async def scenario() -> None:
        connecting = asyncio.create_task(browser.connect())
        try:
            assert await asyncio.to_thread(searching.wait, 5)
            if cancel_caller:
                connecting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await connecting
            else:
                assert await browser.disconnect()
                with pytest.raises(LocalBrowserError, match="stopped"):
                    await connecting
        finally:
            release.set()
        assert client.calls == [] and not client.open
        assert not await browser.disconnect()

    asyncio.run(scenario())


def test_a_second_connect_is_refused_and_keeps_the_first(tmp_path: Path) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        await browser.connect()
        with pytest.raises(LocalBrowserError, match="already connected"):
            await browser.connect()
        assert client.open and browser.connected
        await browser.disconnect()

    asyncio.run(scenario())


def test_status_tabs_follow_the_model_listing_them(tmp_path: Path) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        await browser.connect()
        client.answer = "### Result\n- 0: [A](https://a/)\n- 1: [B](https://b/)"
        tabs = next(t for t in browser.tools() if t.name == "local_browser_tabs")
        assert (await tabs.execute({"action": "list"})).success
        assert browser.status().tabs == ("0: [A](https://a/)", "1: [B](https://b/)")

        await browser.disconnect()
        stale = await tabs.execute({"action": "list"})
        assert not stale.success and "/browser local" in (stale.error or "")

    asyncio.run(scenario())


def test_status_tabs_leave_out_other_lines(tmp_path: Path) -> None:
    client = _FakeClient(
        f"{_OPEN_TAB}\n### Events\n"
        "- New console entries: .playwright-mcp\\console-x.log#L1-L11"
    )
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        status = await browser.connect()
        assert status.tabs == ("0: (current) [Library](https://ctf.example/)",)
        await browser.disconnect()

    asyncio.run(scenario())


_CONSOLE_LOG = "console-2026-12-27T02-25-18-393Z.log"


def _output_files(tmp_path: Path) -> List[str]:
    output = tmp_path / "local-browser" / ".playwright-mcp"
    return sorted(entry.name for entry in output.iterdir())


def _write_output(tmp_path: Path) -> None:
    output = tmp_path / "local-browser" / ".playwright-mcp"
    output.mkdir(parents=True, exist_ok=True)
    for name in (_CONSOLE_LOG, "challenge.zip", "console-output.log"):
        (output / name).write_text("x", encoding="utf-8")


@pytest.mark.parametrize("close_fails", [False, True])
def test_disconnecting_deletes_console_logs_and_keeps_downloads(
    tmp_path: Path, close_fails: bool
) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        await browser.connect()
        _write_output(tmp_path)
        connection = browser._connection
        assert connection is not None
        close = connection.close

        async def closing() -> None:
            await close()
            # A running server would write its log again.
            assert _CONSOLE_LOG in _output_files(tmp_path)
            if close_fails:
                raise OSError("stuck")

        connection.close = closing  # type: ignore[method-assign]
        if close_fails:
            with pytest.raises(OSError, match="stuck"):
                await browser.disconnect()
        else:
            assert await browser.disconnect()

    asyncio.run(scenario())
    assert _output_files(tmp_path) == ["challenge.zip", "console-output.log"]


def test_connecting_deletes_console_logs_a_crash_left_behind(tmp_path: Path) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)
    _write_output(tmp_path)

    async def scenario() -> None:
        await browser.connect()
        assert _output_files(tmp_path) == ["challenge.zip", "console-output.log"]
        await browser.disconnect()

    asyncio.run(scenario())


def test_a_console_log_that_cannot_be_deleted_does_not_block_disconnecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    def refuse(_path: Path, missing_ok: bool = False) -> None:
        raise PermissionError("in use")

    async def scenario() -> None:
        await browser.connect()
        _write_output(tmp_path)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", refuse)
            assert await browser.disconnect()
        assert not client.open and not browser.connected

    asyncio.run(scenario())


def test_approval_is_announced_only_once_the_server_is_up(tmp_path: Path) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)
    announced: List[tuple[bool, int]] = []

    async def scenario() -> None:
        await browser.connect(
            on_approval_needed=lambda: announced.append(
                (client.open, len(client.calls))
            )
        )
        await browser.disconnect()

    asyncio.run(scenario())
    assert announced == [(True, 0)]


def test_a_server_that_does_not_start_never_asks_for_approval(tmp_path: Path) -> None:
    browser = _browser(tmp_path, _FakeClient())
    announced: List[str] = []

    @asynccontextmanager
    async def failing():
        raise OSError("npm is unreachable")
        yield

    browser._client_factory = failing

    async def scenario() -> None:
        with pytest.raises(LocalBrowserError, match="did not start"):
            await browser.connect(on_approval_needed=lambda: announced.append("asked"))

    asyncio.run(scenario())
    assert announced == []


def test_a_lost_server_is_reported_as_disconnected(tmp_path: Path) -> None:
    client = _FakeClient()
    browser = _browser(tmp_path, client)

    async def scenario() -> None:
        assert (await browser.connect()).connected and browser.connected
        client.lost.set()
        async with asyncio.timeout(5):
            while client.open:
                await asyncio.sleep(0)

        status = browser.status()
        assert not status.connected and not browser.connected
        assert status.detail == "failed: ConnectionError: server exited"
        assert status.browser == "Chrome, profile Default"
        assert browser.prompts({"browser"}) == []
        assert browser.tools() == [] and status.tools == ()

        client.lost.clear()
        assert (await browser.connect()).connected and browser.tools()
        assert await browser.disconnect()

    asyncio.run(scenario())


def test_guidance_names_only_tools_that_are_on_offer(tmp_path: Path) -> None:
    browser = _browser(tmp_path, _FakeClient())

    async def scenario() -> None:
        await browser.connect()
        (with_tools,) = browser.prompts({"browser", "exec", "read"})
        (without,) = browser.prompts({"read"})
        await browser.disconnect()

        assert "`browser`, `exec`" in with_tools and "`http`" not in with_tools
        assert "`browser`" not in without
        for rule in ("untrusted", "rules allow AI", "submit a flag", "open a hint"):
            assert rule in with_tools
        assert "ask the operator once" in with_tools
        assert "Their answer settles it" in with_tools
        assert "practice and not a live competition" in with_tools

    asyncio.run(scenario())


def test_the_server_is_pinned_and_never_gets_the_approval_bypass_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLAYWRIGHT_MCP_EXTENSION_TOKEN", "bypass")
    monkeypatch.setenv("DISPLAY", ":1")

    server = module._server("npx", _CTF, tmp_path)

    assert SERVER_PACKAGE in server.args and "latest" not in SERVER_PACKAGE
    assert server.args[server.args.index("--profile-dir-name") + 1] == "Profile 2"
    assert "--no-webmcp" in server.args
    # The folder whose console logs are deleted, relative to `cwd`.
    assert server.args[server.args.index("--output-dir") + 1] == ".playwright-mcp"
    assert "--close-tabs-on-disconnect" not in server.args
    assert server.env["DISPLAY"] == ":1"
    assert not any("TOKEN" in name for name in server.env)
    # `npx` obeys an `.npmrc` in its working directory, so never a target's repo.
    assert server.cwd == tmp_path


@pytest.mark.parametrize(
    ("profiles", "arguments", "expected"),
    [
        ([_DEFAULT], (), _DEFAULT),
        ([_DEFAULT, _EDGE], (EDGE,), _EDGE),
        ([_DEFAULT, _CTF], (CHROME, "ctf"), _CTF),
        ([_DEFAULT, _CTF], (None, "profile 2"), _CTF),
    ],
)
def test_choose_profile(profiles, arguments, expected) -> None:
    assert choose_profile(profiles, *arguments) == expected


@pytest.mark.parametrize(
    ("profiles", "arguments", "message"),
    [
        ([], (), EXTENSION_URL),
        ([_DEFAULT, _CTF], (), "more than one profile: .*CTF"),
        ([_DEFAULT], (EDGE,), "not in that browser profile. Found: Chrome"),
    ],
)
def test_choose_profile_explains_what_to_do(profiles, arguments, message) -> None:
    with pytest.raises(LocalBrowserError, match=message):
        choose_profile(profiles, *arguments)


def test_profiles_are_found_by_folder_or_preferences(tmp_path: Path) -> None:
    chrome, edge = tmp_path / "chrome", tmp_path / "edge"
    _install(chrome, "Profile 10")
    _install(chrome, "Profile 2")
    _install(chrome, "Snapshots")
    (chrome / "Default").mkdir()
    settings = {"extensions": {"settings": {EXTENSION_ID: {"location": 4}}}}
    (chrome / "Default" / "Preferences").write_text(json.dumps(settings))
    names = {"profile": {"info_cache": {"Profile 2": {"name": "CTF"}}}}
    (chrome / "Local State").write_text(json.dumps(names))
    (edge / "Default").mkdir(parents=True)
    (edge / "Default" / "Preferences").write_text("not json")

    found = profiles_with_extension(
        {CHROME: chrome, EDGE: edge, "missing": tmp_path / "absent"}
    )

    assert [(p.directory, p.name) for p in found] == [
        ("Default", "Default"),
        ("Profile 2", "CTF"),
        ("Profile 10", "Profile 10"),
    ]


@pytest.mark.parametrize(
    ("platform", "environment", "channel", "expected"),
    [
        ("win32", {"LOCALAPPDATA": "L"}, CHROME, "L/Google/Chrome/User Data"),
        ("win32", {"LOCALAPPDATA": "L"}, EDGE, "L/Microsoft/Edge/User Data"),
        ("darwin", {}, EDGE, "H/Library/Application Support/Microsoft Edge"),
        ("linux", {}, CHROME, "H/.config/google-chrome"),
        ("linux", {"XDG_CONFIG_HOME": "X"}, EDGE, "X/microsoft-edge"),
    ],
)
def test_user_data_directory(platform, environment, channel, expected) -> None:
    found = user_data_directory(
        channel, platform=platform, environment=environment, home=Path("H")
    )
    assert found == Path(expected)


def _fake_commands(directory: Path, version: str = "v22.1.0") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("node", "npx"):
        if os.name == "nt":
            (directory / f"{name}.cmd").write_text(f"@echo {version}\n")
        else:
            script = directory / name
            script.write_text(f"#!/bin/sh\necho {version}\n")
            script.chmod(0o755)


def test_find_npx_ignores_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    _fake_commands(target)
    monkeypatch.chdir(target)
    monkeypatch.setenv("PATH", os.pathsep.join(["", "."]))

    with pytest.raises(LocalBrowserError, match="Node.js was not found"):
        find_npx(tmp_path)


def test_find_npx_checks_the_node_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = os.environ["PATH"] if sys.platform != "win32" else ""
    _fake_commands(tmp_path / "old", "v18.19.0")
    _fake_commands(tmp_path / "new")

    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "old"), system]))
    with pytest.raises(LocalBrowserError, match="v18.19.0 is too old"):
        find_npx(tmp_path)

    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "new"), system]))
    assert Path(find_npx(tmp_path)).parent == tmp_path / "new"
