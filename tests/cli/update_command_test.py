"""`kerkov update` starts an update only when there is something to install."""

from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from rich.console import Console

from kerkov.cli import main, update_command
from kerkov.core.self_update import UpdatePlan


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    start = MagicMock()
    monkeypatch.setattr(update_command, "start_update", start)
    monkeypatch.setattr(update_command, "is_installed_build", lambda: True)
    monkeypatch.setattr(update_command.metadata, "version", lambda _: "1.0.0")
    package = MagicMock()
    package.read_text.side_effect = {
        "INSTALLER": "uv",
        "direct_url.json": '{"url":"https://example.test/kerkov.whl","archive_info":{}}',
    }.get
    monkeypatch.setattr(update_command.metadata, "distribution", lambda _: package)
    return start


def _run(latest: object, plan: UpdatePlan | None) -> tuple[int, str]:
    output = StringIO()
    fetch = AsyncMock(
        **(
            {"side_effect": latest}
            if isinstance(latest, Exception)
            else {"return_value": latest}
        )
    )
    with (
        patch.object(update_command, "latest_release", fetch),
        patch.object(update_command, "plan_update", return_value=plan),
    ):
        code = update_command.run_update(Console(file=output, width=200))
    return code, output.getvalue()


def _plan() -> UpdatePlan:
    return UpdatePlan(argv=["uv"], launchers=[])


def test_newer_release_starts_the_update(start: MagicMock) -> None:
    plan = _plan()
    code, output = _run("1.1.0", plan)
    assert code == 0
    assert "from 1.0.0 to 1.1.0" in output
    start.assert_called_once_with(plan)


@pytest.mark.parametrize("latest", ["1.0.0", "0.9.0"])
def test_current_install_is_left_alone(start: MagicMock, latest: str) -> None:
    code, output = _run(latest, _plan())
    assert code == 0
    assert "up to date" in output
    start.assert_not_called()


@pytest.mark.parametrize("plan", [_plan(), None])
def test_git_install_skips_release_lookup(
    start: MagicMock, plan: UpdatePlan | None
) -> None:
    update_command.metadata.distribution("kerkov").read_text.side_effect = {
        "INSTALLER": "uv",
        "direct_url.json": '{"vcs_info":{"vcs":"git"}}',
    }.get
    code, output = _run(TimeoutError(), plan)
    assert "up to date" not in output
    if plan is None:
        assert code == 1
        assert "uv tool upgrade kerkov" in output
        start.assert_not_called()
    else:
        assert code == 0
        start.assert_called_once_with(plan)


@pytest.mark.parametrize(
    "failure, detail",
    [
        (httpx.ConnectError("offline"), "offline"),
        (TimeoutError(), "timed out"),
        (httpx.ReadTimeout(""), "timed out"),
        (httpx.ConnectError(""), "ConnectError"),
        ("", "Expected a stable"),
    ],
)
def test_failed_lookup_is_reported(
    start: MagicMock, failure: object, detail: str
) -> None:
    code, output = _run(failure, _plan())
    assert code == 1
    assert "Could not check for a new release" in output
    assert detail in output
    start.assert_not_called()


@pytest.mark.parametrize(
    "record", ["{", "", "[]", '{"vcs_info":null}', '{"vcs_info":{}}']
)
def test_unreadable_source_stops_before_release_lookup(
    start: MagicMock, record: str
) -> None:
    update_command.metadata.distribution("kerkov").read_text.side_effect = {
        "INSTALLER": "uv",
        "direct_url.json": record,
    }.get
    output = StringIO()
    with patch.object(
        update_command, "latest_release", new_callable=AsyncMock
    ) as fetch:
        code = update_command.run_update(Console(file=output, width=200))
    assert code == 1
    assert "installation metadata" in output.getvalue()
    fetch.assert_not_called()
    start.assert_not_called()


@pytest.mark.parametrize("fault", ["source", "version", "missing-version"])
def test_unreadable_package_metadata_stops_the_update(
    start: MagicMock, fault: str
) -> None:
    output = StringIO()
    with (
        patch.object(update_command, "latest_release", new_callable=AsyncMock) as fetch,
        patch.object(update_command.metadata, "version") as version,
    ):
        if fault == "source":
            update_command.metadata.distribution("kerkov").read_text.side_effect = (
                OSError()
            )
        elif fault == "version":
            version.side_effect = update_command.metadata.PackageNotFoundError()
        else:
            version.return_value = None
        code = update_command.run_update(Console(file=output, width=200))
    assert code == 1
    assert "installation metadata" in output.getvalue()
    fetch.assert_not_called()
    start.assert_not_called()


def test_unsupported_uv_install_gets_the_new_wheel(start: MagicMock) -> None:
    code, output = _run("1.1.0", None)
    assert code == 1
    assert "original uv tool install" in output
    assert "kerkov-1.1.0-py3-none-any.whl" in output
    assert "install.ps1" not in output and "install.sh" not in output
    start.assert_not_called()


def test_source_checkout_is_not_modified(start: MagicMock) -> None:
    with patch.object(update_command, "is_installed_build", return_value=False):
        code, output = _run("1.1.0", _plan())
    assert code == 1
    assert "git pull" in output
    start.assert_not_called()


def test_update_that_cannot_start_is_reported(start: MagicMock) -> None:
    start.side_effect = OSError("missing uv")
    code, output = _run("1.1.0", _plan())
    assert code == 1
    assert "missing uv" in output


def test_main_exits_with_the_update_result_without_starting_a_session() -> None:
    with (
        patch.object(main.sys, "argv", ["kerkov", "update"]),
        patch("kerkov.cli.update_command.run_update", return_value=1) as run,
        patch("kerkov.cli.kerkov_cli.KerkovCLI") as cli,
        pytest.raises(SystemExit) as caught,
    ):
        main.main()
    assert caught.value.code == 1
    run.assert_called_once()
    cli.assert_not_called()
