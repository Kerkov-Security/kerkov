"""The published CLI reference follows the argument parser."""

import argparse

import pytest

from scripts import docs_lint


def test_cli_options_match_published_reference() -> None:
    result = docs_lint.check_cli_options(docs_lint.published_pages())
    assert result.status == "PASS", result.failures


def test_cli_options_require_table_entries_for_choices_and_subcommands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--interface", choices=["cli", "tui"])
    parser.add_argument("--internal", help=argparse.SUPPRESS)
    setup = parser.add_subparsers().add_parser("setup", add_help=False)
    setup.add_argument("component", choices=["first", "second"])
    setup.add_argument("--timeout")
    monkeypatch.setattr("kerkov.cli.main.build_parser", lambda: parser)
    page = """
    | `--interface` | `cli` | See `tui` below. |
    | `component` | `first` | Example with `second` |
    | `--timeout-old` | seconds | Replaced by `--timeout` |
    """
    monkeypatch.setattr(docs_lint, "_page_text", lambda _: page)

    result = docs_lint.check_cli_options([docs_lint.CLI_PAGE])

    assert result.failures == [
        "reference/cli.md: --interface omits tui",
        "reference/cli.md: component omits second",
        "reference/cli.md: no row for --timeout",
    ]
