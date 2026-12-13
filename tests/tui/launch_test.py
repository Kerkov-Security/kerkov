"""Terminal output and process cleanup when the TUI exits."""

from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from kerkov.tui.app import KerkovTui
from kerkov.tui.launch import TuiLaunchOptions, run_tui
from kerkov.tui.runtime.host import TuiHost
from tests.tui.host_test import _isolated


def test_fatal_provider_error_survives_the_loading_screen(tmp_path: Path) -> None:
    async def fail_provider(host: TuiHost) -> None:
        host.console.print("[red]Provider setup failed[/red]")
        raise SystemExit(1)

    output = StringIO()
    run = KerkovTui.run
    with (
        _isolated(tmp_path),
        patch.object(TuiHost, "_initialize_provider", fail_provider),
        patch.object(KerkovTui, "run", lambda app, **kw: run(app, headless=True, **kw)),
        patch("kerkov.tui.launch.load_user_setting", return_value=None),
    ):
        assert run_tui(TuiLaunchOptions(), console=Console(file=output)) == 1

    assert "Provider setup failed" in output.getvalue()
    assert "resume command" not in output.getvalue()


@pytest.mark.parametrize("crashes", [False, True])
def test_exit_waits_for_process_shutdown(crashes: bool) -> None:
    supervisor = MagicMock(shutdown=AsyncMock(return_value=[]))
    with (
        patch("kerkov.tui.launch.build_host"),
        patch("kerkov.tui.launch.get_config"),
        patch("kerkov.tui.launch.load_user_setting", return_value=None),
        patch("kerkov.tui.app.KerkovTui") as app,
        patch(
            "kerkov.core.process.supervisor.get_process_supervisor",
            return_value=supervisor,
        ),
    ):
        app.return_value.run.return_value = 0
        if crashes:
            app.return_value.run.side_effect = RuntimeError("app failed")
            with pytest.raises(RuntimeError, match="app failed"):
                run_tui(TuiLaunchOptions(), console=MagicMock())
        else:
            assert run_tui(TuiLaunchOptions(), console=MagicMock()) == 0

    supervisor.shutdown.assert_awaited_once_with()
