"""How a failed turn is reported: the error on screen, the traceback in the log."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.providers.base_provider import ContextOverflowError, ProviderAPIError

_LOG_PATH = "/home/operator/.kerkov/logs/kerkov_20261219_120000.log"


def _create_mock_cli(log_level: str = "INFO") -> KerkovCLI:
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.output_sink = MagicMock()
    cli.config = SimpleNamespace(log_level=log_level)
    return cli


def _raised(error: Exception) -> Exception:
    """`error` with the traceback it would carry out of a turn."""
    try:
        raise error
    except Exception as caught:
        return caught


def _info_lines(cli: KerkovCLI) -> list[str]:
    return [call.args[0] for call in cli.output_sink.info.call_args_list]


@pytest.fixture(autouse=True)
def _session_log():
    with patch("kerkov.cli.kerkov_cli.session_log_path", return_value=_LOG_PATH):
        yield


@pytest.mark.parametrize(
    "error",
    [
        ProviderAPIError(
            "Endpoint API error 402: Insufficient credit", status_code=402
        ),
        ContextOverflowError("The conversation does not fit"),
    ],
)
def test_a_provider_failure_shows_only_its_message(error: Exception) -> None:
    cli = _create_mock_cli()

    cli._report_turn_error(_raised(error))

    cli.output_sink.error.assert_called_once_with(f"Error: {error}")
    assert _info_lines(cli) == []


def test_a_provider_status_hint_follows_the_message() -> None:
    cli = _create_mock_cli()

    cli._report_turn_error(
        _raised(ProviderAPIError("API error 401: bad key", status_code=401))
    )

    (shown,) = cli.output_sink.error.call_args.args
    assert shown.startswith("Error: API error 401: bad key ")
    assert "API key" in shown


def test_an_unexpected_failure_points_to_the_logged_traceback(caplog) -> None:
    cli = _create_mock_cli()

    with caplog.at_level(logging.ERROR, logger="KerkovCLI"):
        cli._report_turn_error(_raised(RuntimeError("engine broke")))

    cli.output_sink.error.assert_called_once_with("Error: engine broke")
    (pointer,) = _info_lines(cli)
    assert _LOG_PATH in pointer
    assert "Traceback" not in pointer
    (record,) = caplog.records
    assert record.exc_info is not None


def test_debug_logging_shows_the_traceback_on_screen() -> None:
    cli = _create_mock_cli(log_level="DEBUG")

    cli._report_turn_error(_raised(RuntimeError("engine broke")))

    (trace,) = _info_lines(cli)
    assert trace.startswith("Traceback")
    assert "RuntimeError: engine broke" in trace


def test_without_a_session_log_there_is_no_pointer() -> None:
    cli = _create_mock_cli()

    with patch("kerkov.cli.kerkov_cli.session_log_path", return_value=None):
        cli._report_turn_error(_raised(RuntimeError("engine broke")))

    assert _info_lines(cli) == []
