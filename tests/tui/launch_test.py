"""Process cleanup when the TUI exits outside its normal quit action."""

from io import StringIO
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from kerkov.tui.launch import TuiLaunchOptions, run_tui


@pytest.fixture(autouse=True)
def frozen_gc() -> Iterator[MagicMock]:
    """Keep `gc.freeze()` out of the test process."""
    with patch("kerkov.tui.launch.gc") as gc:
        yield gc


def test_startup_objects_are_frozen_before_the_app_runs(frozen_gc: MagicMock) -> None:
    supervisor = MagicMock(shutdown=AsyncMock(return_value=[]))
    order = MagicMock()
    order.attach_mock(frozen_gc, "gc")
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
        build_host.return_value.exit_notices.return_value = []
        build_host.return_value.get_resume_command_message.return_value = ""
        app.return_value.run.return_value = 0
        order.attach_mock(app.return_value.run, "run")
        run_tui(TuiLaunchOptions(), console=MagicMock())
    names = [name for name, _, _ in order.mock_calls]
    assert names == ["gc.collect", "gc.freeze", "run"]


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
    build_host.return_value.close_knowledge_base.assert_called_once_with()
