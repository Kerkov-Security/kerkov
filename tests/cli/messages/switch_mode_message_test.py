import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from kerkov.cli.messages.switch_mode_message import SwitchModeMessage
from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.modes import ModeType


def _create_mock_cli():
    return SimpleNamespace(
        mode_manager=ModeManager(),
        console=MagicMock(),
        switch_mode=AsyncMock(return_value=ModeManager().get_mode(ModeType.RED)),
        clear_history=MagicMock(),
    )


class SwitchModeMessageTest(unittest.TestCase):

    def test_mode_switch_keeps_the_conversation(self):
        cli = _create_mock_cli()

        asyncio.run(SwitchModeMessage("red").execute(cli))

        cli.switch_mode.assert_called_once_with(ModeType.RED)
        cli.clear_history.assert_not_called()

    def test_a_refused_switch_is_not_announced(self):
        cli = _create_mock_cli()
        cli.switch_mode.return_value = None

        asyncio.run(SwitchModeMessage("red").execute(cli))

        printed = " ".join(str(c.args) for c in cli.console.print.call_args_list)
        self.assertNotIn("Mode switched", printed)

    def test_invalid_mode_does_not_switch(self):
        cli = _create_mock_cli()

        asyncio.run(SwitchModeMessage("bogus").execute(cli))

        cli.switch_mode.assert_not_called()


if __name__ == "__main__":
    unittest.main()
