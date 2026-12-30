"""Release notices do no work on unattended runs and never install software."""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from kerkov.core import update_check
from kerkov.core.config_manager import ConfigManager, load_config


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(update_check.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(update_check.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(update_check, "is_installed_build", lambda: True)
    monkeypatch.setattr(update_check, "web_dependencies_available", lambda: False)
    monkeypatch.setattr(update_check.metadata, "version", lambda _: "0.9.0")
    package = MagicMock()
    package.read_text.side_effect = {
        "INSTALLER": "uv\n",
        "direct_url.json": '{"url":"https://example.test/kerkov.whl","archive_info":{}}',
    }.get
    monkeypatch.setattr(update_check.metadata, "distribution", lambda _: package)
    request = MagicMock(return_value=httpx.Response(200, json={"tag_name": "v0.10.0"}))
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(request), **kwargs),
    )
    return request


def _notices(enabled: bool = True) -> list[str]:
    messages: list[str] = []

    async def run() -> None:
        task = update_check.start_update_check(enabled, messages.append)
        if task is not None:
            await task

    asyncio.run(run())
    return messages


def test_undecodable_release_cache_is_replaced_once(
    installed: MagicMock, tmp_path: Path
) -> None:
    cache = tmp_path / ".kerkov" / "cache" / "update-check.json"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b'{"latest":"\xff"}')
    assert _notices(enabled=False) == []
    installed.assert_not_called()
    assert cache.read_bytes() == b'{"latest":"\xff"}'
    notices = _notices()
    assert len(notices) == 1 and "0.10.0" in notices[0]
    assert _notices() == notices
    installed.assert_called_once()


def test_notices_reuse_the_cached_release_until_expiry(installed: MagicMock) -> None:
    with patch.object(update_check, "time") as clock:
        clock.time.return_value = 1000
        notices = _notices()
        assert len(notices) == 1 and "0.10.0" in notices[0]
        request = installed.call_args.args[0]
        assert request.method == "GET"
        assert (
            str(request.url)
            == "https://api.github.com/repos/Kerkov-Security/kerkov/releases/latest"
        )
        assert "authorization" not in request.headers
        assert not request.content
        clock.time.return_value += 86399
        assert _notices() == notices
        installed.assert_called_once()
        clock.time.return_value += 1
        installed.return_value = httpx.Response(200, json={"tag_name": "v0.8.0"})
        assert _notices() == []
        assert installed.call_count == 2


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"tag_name": "v0.9.0"}),
        httpx.Response(200, json={"tag_name": "v1.0.0-rc1"}),
        httpx.Response(200, json={"tag_name": "v1.0.0", "prerelease": True}),
        httpx.Response(200, json={"tag_name": "v1.0.0", "draft": True}),
        httpx.Response(200, json={"tag_name": "v1.0.0\nrun something else"}),
        httpx.Response(200, json=[]),
        httpx.Response(200, text="invalid"),
        httpx.Response(403),
        httpx.Response(429),
        httpx.ConnectError("offline"),
    ],
)
def test_silent_outcomes_are_also_rate_limited(installed: MagicMock, response) -> None:
    if isinstance(response, Exception):
        installed.side_effect = response
    else:
        installed.return_value = response
    assert _notices() == []
    assert _notices() == []
    installed.assert_called_once()


def test_source_checkout_opt_out_and_pipes_never_contact_github(
    installed: MagicMock, tmp_path: Path
) -> None:
    assert _notices(enabled=False) == []
    with patch.object(update_check, "is_installed_build", return_value=False):
        assert _notices() == []
    for stream in (update_check.sys.stdin, update_check.sys.stdout):
        with patch.object(stream, "isatty", return_value=False):
            assert _notices() == []
        with patch.object(stream, "isatty", side_effect=ValueError("closed")):
            assert _notices() == []
    with patch.object(update_check.sys, "stdin", None):
        assert _notices() == []
    with patch.object(update_check.sys, "stdout", None):
        assert _notices() == []
    installed.assert_not_called()
    assert not (tmp_path / ".kerkov").exists()


def test_bad_future_timestamp_cannot_disable_checks(installed: MagicMock) -> None:
    with patch.object(update_check, "time") as clock:
        clock.time.return_value = 9999999999
        assert _notices()
        clock.time.return_value = 1000
        assert _notices()
        assert installed.call_count == 2


def test_concurrent_checks_share_a_claim_but_cancellation_allows_retry(
    installed: MagicMock,
) -> None:
    async def run() -> None:
        started = asyncio.Event()
        messages: list[str] = []

        async def offline() -> str:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        with patch.object(update_check, "latest_release", side_effect=offline) as fetch:
            task = update_check.start_update_check(True, messages.append)
            assert task is not None
            await asyncio.wait_for(started.wait(), timeout=2)
            other = update_check.start_update_check(True, messages.append)
            assert other is not None
            await asyncio.wait_for(other, timeout=2)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            fetch.assert_awaited_once()
        assert not messages

    asyncio.run(run())
    assert _notices()
    installed.assert_called_once()


def test_cancellation_during_cache_lookup_releases_the_claim(
    installed: MagicMock,
) -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        lookup = update_check._cached_release

        def cancel_during_lookup(cache: Path, now: float) -> str | None:
            loop.call_soon_threadsafe(task.cancel)
            return lookup(cache, now)

        with patch.object(update_check, "_cached_release", cancel_during_lookup):
            task = update_check.start_update_check(True, lambda _: None)
            assert task is not None
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    installed.assert_not_called()
    assert _notices()


def test_cancelled_check_cannot_erase_a_newer_result(tmp_path: Path) -> None:
    cache = tmp_path / "update-check.json"
    update_check._save(cache, 1001, "0.10.0")
    update_check._release_claim(cache, 1000)
    assert update_check._cached_release(cache, 1002) == "0.10.0"


def test_environment_can_disable_update_checks(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KERKOV_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("UPDATE_CHECK", "false")
    assert ConfigManager().update_check is True
    assert load_config().update_check is False


@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("web", [True, False])
def test_upgrade_command_matches_the_installer_and_keeps_web(
    platform: str, web: bool, installed: MagicMock
) -> None:
    update_check.metadata.distribution("kerkov").read_text.side_effect = {}.get
    with (
        patch.object(update_check.sys, "platform", platform),
        patch.object(update_check, "web_dependencies_available", return_value=web),
    ):
        command = update_check.manual_upgrade_instructions("1.0.0")
    assert ("install.ps1" if platform == "win32" else "install.sh") in command
    assert ("--web" in command) is web


def test_notice_names_both_versions_and_the_update_command(
    installed: MagicMock,
) -> None:
    with patch.object(update_check, "plan_update", return_value=MagicMock()):
        assert _notices() == [
            "Kerkov 0.10.0 is available (you have 0.9.0). Exit and run: kerkov update"
        ]


def test_notice_keeps_the_manual_command_when_kerkov_cannot_update(
    installed: MagicMock,
) -> None:
    with patch.object(update_check, "plan_update", return_value=None):
        (notice,) = _notices()
    assert "kerkov update" not in notice
    assert "original uv tool install" in notice
    assert "same options and directories" in notice
    assert "kerkov-0.10.0-py3-none-any.whl" in notice


def test_unreadable_source_never_suggests_switching_to_a_wheel(
    installed: MagicMock,
) -> None:
    update_check.metadata.distribution("kerkov").read_text.side_effect = {
        "INSTALLER": "uv",
        "direct_url.json": "{",
    }.get
    [message] = _notices()
    assert "installation metadata" in message
    assert ".whl" not in message
    assert "run: kerkov update" not in message


def test_manual_wheel_upgrade_targets_the_new_version(installed: MagicMock) -> None:
    update_check.metadata.distribution("kerkov").read_text.side_effect = {
        "INSTALLER": "pip",
        "direct_url.json": '{"url":"https://example.test/kerkov.whl","archive_info":{}}',
    }.get
    with patch.object(update_check, "web_dependencies_available", return_value=True):
        command = update_check.manual_upgrade_instructions("1.0.0")
    assert 'pip install --upgrade "kerkov[web] @ ' in command
    assert command.endswith('/v1.0.0/kerkov-1.0.0-py3-none-any.whl"')


@pytest.mark.parametrize(
    ("installer", "expected"),
    [("uv", "removing any version limit"), ("pip", '--upgrade "kerkov"')],
)
def test_pypi_install_is_never_told_to_use_a_wheel(
    installed: MagicMock, installer: str, expected: str
) -> None:
    update_check.metadata.distribution("kerkov").read_text.side_effect = {
        "INSTALLER": installer
    }.get
    command = update_check.manual_upgrade_instructions("1.0.0")
    assert expected in command
    assert ".whl" not in command


def test_pipx_install_is_told_to_use_pipx(installed: MagicMock) -> None:
    with patch.object(update_check, "update_source", return_value="pipx"):
        command = update_check.manual_upgrade_instructions("1.0.0")
    assert command == "Run pipx upgrade kerkov."


def test_uv_git_install_stays_on_its_existing_source(installed: MagicMock) -> None:
    update_check.metadata.distribution("kerkov").read_text.side_effect = {
        "INSTALLER": "uv",
        "direct_url.json": '{"vcs_info":{"vcs":"git","commit_id":"abc123"}}',
    }.get
    assert "uv tool upgrade kerkov" in update_check.manual_upgrade_instructions("1.0.0")
