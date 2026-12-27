"""Process cleanup when the TUI exits outside its normal quit action."""

from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from kerkov.tui.launch import TuiLaunchOptions, run_tui


@pytest.mark.parametrize("crashes", [False, True])
def test_exit_waits_for_process_shutdown(crashes: bool) -> None:
    supervisor = MagicMock(shutdown=AsyncMock(return_value=[]))
    with (
        patch("kerkov.tui.launch.build_host") as build_host,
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
            hint = (
                "Resume this session with: uv run kerkov --resume 'Notes [archive]/abc'"
            )
            build_host.return_value.get_resume_command_message.return_value = hint
            output = StringIO()
            console = Console(file=output, width=45)
            assert run_tui(TuiLaunchOptions(), console=console) == 0
            assert output.getvalue() == hint + "\n"

    supervisor.shutdown.assert_awaited_once_with()
