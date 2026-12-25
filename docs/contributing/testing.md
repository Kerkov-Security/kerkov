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

## Measuring fixed prompt size

Run the offline benchmark before and after changing prompt text or tool schemas.
From the checkout root, prepare the tokenizer and vocabulary once with network
access. Set `TIKTOKEN_CACHE_DIR` to the same directory for both commands if you
want a persistent cache.

```bash
uv run --with tiktoken==0.12.0 python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
```

Save the JSON for each revision. A missing vocabulary stops the benchmark.

```bash
uv run --offline --with tiktoken==0.12.0 python scripts/benchmark_prompt.py > prompt.json
```

The benchmark uses the Codex tool converter and the assembled instructions,
including connection guidance when applicable. It isolates settings, uses fake
keys and loads seven bundled skills and six profiles. The simulated Windows host
runs `cmd` without elevation and lacks `r2` and `sqlmap`. These choices reproduce
the totals in [#588](https://github.com/Kerkov-Security/kerkov/issues/588).
The script never runs an application tool or contacts a provider.

| Fixture at `2061dde4` | Tools | Tool tokens | System tokens | Fixed tokens |
|---|---:|---:|---:|---:|
| Purple, standard | 23 | 10,962 | 2,126 | 13,088 |
| Execution and writing off | 14 | 5,965 | 1,923 | 7,888 |
| KB off | 21 | 9,019 | 1,744 | 10,763 |
| Search absent | 22 | 10,739 | 2,126 | 12,865 |
| Blue | 23 | 10,962 | 2,243 | 13,205 |
| Red | 23 | 10,962 | 2,129 | 13,091 |
| Analysis agent with only `read`, `recall` and `report` | 3 | 756 | 215 | 971 |

Compare `fixed_tokens` first. It adds the assembled system text and compact
Unicode JSON tool array, each counted once. Individual sections and tools help
locate differences but can split token boundaries. The separate
`without_descriptions_tokens` count removes description fields from a copy of
the array, including their JSON syntax. If costs move unexpectedly, check
`unavailable` for changes to the tool set before attributing the change to
prose. All registered tools are visible up front, so `deferred` is always
empty. It is reserved for the discovery experiment in
[#590](https://github.com/Kerkov-Security/kerkov/issues/590). Keep the fixture
and tokenizer constant and record both Git revisions.

The comparison excludes user input, history, populated ledger data, workflow
overlays, MCP and provider framing. Billing and cache hits require provider usage.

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
