"""The published references follow the CLI parser and configuration model."""

import argparse
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, Field

from scripts import docs_lint


def test_instantiate_supplies_required_arguments_and_preserves_defaults() -> None:
    class Example:
        def __init__(
            self, required: object, /, default: str = "kept", *, option: object
        ) -> None:
            self.required = required
            self.default = default
            self.option = option

    instance = docs_lint._instantiate(Example)

    assert isinstance(instance.required, MagicMock)
    assert isinstance(instance.option, MagicMock)
    assert instance.default == "kept"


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
| Flag | Argument | Effect |
|---|---|---|
| `--interface` | `cli` | See `tui` below. |

| Argument | Values | Effect |
|---|---|---|
| `component` | `first` | Example with `second` |
| `--timeout-old` | seconds | Replaced by `--timeout` |

```
| Flag | Argument | Effect |
|---|---|---|
| `--timeout` | seconds | |
```
"""
    monkeypatch.setattr(docs_lint, "_page_text", lambda _: page)

    result = docs_lint.check_cli_options([docs_lint.CLI_PAGE])

    assert result.failures == [
        "reference/cli.md: --interface omits tui",
        "reference/cli.md: component omits second",
        "reference/cli.md: no row for --timeout",
        "reference/cli.md: unknown argument --timeout-old",
    ]


def test_cli_options_reject_obsolete_names_choices_and_duplicate_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-m", "--mode", choices=["red", "purple", "blue"])
    parser.add_argument("--resume")
    parser.add_argument("--hidden", help=argparse.SUPPRESS)
    setup = parser.add_subparsers().add_parser("setup", add_help=False)
    setup.add_argument("component", choices=["first", "second"])
    setup.add_argument("--timeout", type=int)
    monkeypatch.setattr("kerkov.cli.main.build_parser", lambda: parser)
    page = """
| Flag | Argument | Effect |
|---|---|---|
| `-m`, `--mode` | `red`, `purple`, `blue`, `audit` | See `--example`. |
| `--resume`, `--retired` | `<id>` | |
| `--resume` | `<id>` | |
| `--hidden` | — | |

| Argument | Values | Effect |
|---|---|---|
| `component` | `first`, `second`, `removed` | |
| `--timeout` | seconds (default `180`) | |
"""
    monkeypatch.setattr(docs_lint, "_page_text", lambda _: page)

    result = docs_lint.check_cli_options([docs_lint.CLI_PAGE])

    assert set(result.failures) == {
        "reference/cli.md: -m lists unknown choice audit",
        "reference/cli.md: --mode lists unknown choice audit",
        "reference/cli.md: unknown argument --retired",
        "reference/cli.md: unknown argument --hidden",
        "reference/cli.md: duplicate rows for --resume",
        "reference/cli.md: component lists unknown choice removed",
    }


def test_slash_commands_match_published_reference() -> None:
    result = docs_lint.check_slash_commands(docs_lint.published_pages())
    assert result.status == "PASS", result.failures


def test_slash_commands_check_names_and_aliases_on_their_own_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kerkov.cli import input_parser

    names = {"/q", "/provider", "/model", "/help"}
    commands = [command for command in input_parser.COMMANDS if command.name in names]
    monkeypatch.setattr(input_parser, "COMMANDS", commands)
    page = """
Use `/help` or `exit`.

| Command | Aliases | Syntax | What it does |
|---|---|---|---|
| `/q` | `quit` | `/q` | Also accepts `exit`. |
| `/provider` | `/models` | `/provider` | See `/providers`. |
| `/model` | `/providers` | `/model` | |
| `/help-old` | — | `/help` | |

```
| Command | Aliases |
|---|---|
| `/q` | `exit` |
| `/help` | — |
```
"""
    monkeypatch.setattr(docs_lint, "_page_text", lambda _: page)

    result = docs_lint.check_slash_commands([docs_lint.SLASH_COMMANDS_PAGE])

    assert set(result.failures) == {
        "reference/slash-commands.md: no row for /help",
        "reference/slash-commands.md: unknown command /help-old",
        "reference/slash-commands.md: /q omits alias exit",
        "reference/slash-commands.md: /provider omits alias /providers",
        "reference/slash-commands.md: /provider lists unknown alias /models",
        "reference/slash-commands.md: /model omits alias /models",
        "reference/slash-commands.md: /model lists unknown alias /providers",
    }


def test_config_defaults_match_published_reference() -> None:
    result = docs_lint.check_config_settings(docs_lint.published_pages())
    assert result.status == "PASS", result.failures


def test_config_defaults_require_a_unique_row_and_the_declared_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExampleConfig(BaseModel):
        max_items: int = Field(10, alias="LIMIT")
        enabled: bool = False
        label: str = ""
        name: str | None = None
        level: str = "INFO"
        size: int = 2
        region: str

    monkeypatch.setattr("kerkov.core.config_manager.ConfigManager", ExampleConfig)
    page = """
See `LIMIT` and `ENABLED`.

| Variable | Default | Effect |
|---|---|---|
| `LIMIT_OLD` | `10` | See `LIMIT`. |
| `LABEL` | _(unset)_ | |
| `NAME` | _(empty)_ | |
| `LEVEL` | `INFO` | |
| `LEVEL` | `DEBUG` | |
| `SIZE` | `20` | Previously `2`. |
| `REGION` | _(unset)_ | |

```
| Variable | Default | Effect |
|---|---|---|
| `LIMIT` | `10` | |
```

| Setting | Default | Effect |
|---|---|---|
| `ENABLED` | `true` | Set `false` to disable. |
"""
    monkeypatch.setattr(docs_lint, "_page_text", lambda _: page)

    result = docs_lint.check_config_settings([docs_lint.CONFIGURATION_PAGE])

    assert result.failures == [
        "reference/configuration.md: no row for LIMIT",
        "reference/configuration.md: ENABLED default should be `false`",
        "reference/configuration.md: LABEL default should be _(empty)_",
        "reference/configuration.md: NAME default should be _(unset)_",
        "reference/configuration.md: duplicate rows for LEVEL",
        "reference/configuration.md: SIZE default should be `2`",
        "reference/configuration.md: REGION default should be _(required)_",
    ]


def test_config_defaults_do_not_run_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve_path() -> str:
        raise AssertionError("The docs check must not resolve local paths")

    class ExampleConfig(BaseModel):
        local_path: str = Field(default_factory=resolve_path)

    monkeypatch.setattr("kerkov.core.config_manager.ConfigManager", ExampleConfig)
    page = """
| Variable | Default | Effect |
|---|---|---|
| `LOCAL_PATH` | _(computed)_ | Depends on the installation. |
"""
    monkeypatch.setattr(docs_lint, "_page_text", lambda _: page)

    result = docs_lint.check_config_settings([docs_lint.CONFIGURATION_PAGE])

    assert result.status == "PASS", result.failures
