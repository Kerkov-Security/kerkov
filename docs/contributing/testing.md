# Testing

CI runs pytest to collect both `unittest.TestCase` classes and standalone
pytest functions. Follow [Development setup](development.md#get-the-environment)
to install the test dependencies and Chromium.

## Layout and naming

`tests/` mirrors the `src/kerkov/` package tree. For example, tests for
`src/kerkov/tui/keymap.py` live in `tests/tui/keymap_test.py`. Use the
discovery patterns in `[tool.pytest.ini_options]` in `pyproject.toml`.

| Thing | Rule | Example |
|---|---|---|
| Test file | `*_test.py` | `keymap_test.py` |
| Test class | `*Test` | `CommandRegistryTest` |
| Test function or method | `test_*` | `test_duplicate_ids_are_rejected` |

## Writing a test

Use a `unittest.TestCase` or a standalone pytest function. Define shared
mock factories at module level with names like `_create_mock_registry()`.
Here is a complete test for a duplicate command ID.

```python
import unittest

from kerkov.tui.keymap import CommandRegistry, builtin_commands


class CommandRegistryTest(unittest.TestCase):
    def test_duplicate_ids_are_rejected(self) -> None:
        command = builtin_commands()[0]
        registry = CommandRegistry([command])
        with self.assertRaises(ValueError):
            registry.register(command)
```

### Async tests outside `tests/web/`

Use `asyncio.run()` to drive a coroutine from a synchronous test. This
example uses Textual's in-memory terminal. It needs no provider or network.

```python
import asyncio

from kerkov.tui.app import KerkovTui


def test_prompt_accepts_text() -> None:
    async def scenario() -> None:
        app = KerkovTui(show_launch_notice=False)
        async with app.run_test() as pilot:
            await pilot.press("h", "i")
            assert app.active_prompt.text == "hi"

    asyncio.run(scenario())
```

For timing-sensitive UI tests, patch the clock in the widget's module so
Textual's own timers still run. Use an `asyncio.Event` to signal when a
mocked startup step begins. Wait for the expected UI state with a timeout
so the test can finish as soon as the state changes. See `SplashTest` in
`tests/tui/home_test.py`.

### `tests/web/` is different

Use `@pytest.mark.asyncio` for native async web tests. Pytest manages the
event loop. An autouse fixture in `tests/web/conftest.py` directs the
engagement store to a temporary directory. The browser fixtures serve the
local dashboard and replace its WebSocket with a test double.

## Running tests

```bash
uv run python -m pytest tests/tui/keymap_test.py                # one file
uv run python -m pytest tests/web/                             # web tests
uv run python -m pytest tests -n auto                          # full suite
uv run python -m pytest tests -n 3                             # limit parallelism
uv run python -m pytest tests -n auto --cov=kerkov --cov-report=html
```

`-n auto` asks `pytest-xdist` to choose the worker count. Limit workers on a
busy machine. Tests should pass independently of ordering or process reuse.
Coverage is optional. Pytest runs with `--strict-markers` and `-v`. Registered
markers include `slow`, `integration` and `security`.

CI sets `KERKOV_REQUIRE_BROWSER=1` so that a missing Chromium installation
fails browser tests that would otherwise skip. To use that setting locally
in a POSIX shell, prefix the test command with `KERKOV_REQUIRE_BROWSER=1`.
In PowerShell, set it for the current shell before running pytest.

```powershell
$env:KERKOV_REQUIRE_BROWSER = "1"
uv run python -m pytest tests -n auto
```

## The coverage lint for `approval_scope`

`tests/tools/approval_scope_coverage_test.py` asserts that **every** tool
overrides [`approval_scope`](writing-a-tool.md#approval_scope) — the abstract
method has no default, so a new tool that forgets it fails this test rather than
inheriting someone else's idea of how broadly one approval may be saved. If you
add a tool, that test is one of the two docs-and-tests gates you must satisfy
(the other is the [`TOOL_PAGES` map in the docs lint](docs.md)).

## Related

- [Development setup](development.md) — the environment the tests run in.
- [Writing a tool](writing-a-tool.md) — what `approval_scope` is and why its test
  exists.
