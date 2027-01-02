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

Save the two reports as `before.json` and `after.json`. From a checkout
with the comparison script, run the following command with the Git revisions
that produced those files. The script uses the supplied labels in its Markdown
table and reads only the two reports.

```bash
uv run --offline python scripts/compare_prompt.py before.json after.json --revisions 26dec460 c8c92300
```

The table shows the change in fixed tokens and the before and after counts
for the system, tool array and description fields. The last column measures
the difference from removing descriptions, including their JSON syntax.
Tool availability changes appear below the table, even if the number of
visible tools stays the same. Different tokenizers, host settings, providers,
verbosity levels, catalog sizes or fixture names stop the comparison.

The benchmark uses the Codex tool converter and the assembled instructions,
including connection guidance when applicable. It isolates settings, uses fake
keys and loads the eight bundled skills and seven profiles. It counts `end_turn` and the
turn-completion policy of the default `auto` continuation. The simulated Windows host
runs `cmd` without elevation and lacks `r2` and `sqlmap`.
The script never runs an application tool or contacts a provider.

The first baseline, from [#588](https://github.com/Kerkov-Security/kerkov/issues/588),
had seven skills, six profiles and no turn completion:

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
prose. `deferred` lists tools that are registered but not sent until
[`load_tools`](../reference/tools/load-tools.md) loads them. Keep the fixture
and tokenizer constant and record both Git revisions. See
[Prompt cost](prompt-cost.md) for later results and the decisions behind them.

The comparison excludes user input, history, populated ledger data, workflow
overlays, MCP and provider framing. Billing and cache hits require provider usage.

## ChatGPT plan compatibility experiment

For [#542](https://github.com/Kerkov-Security/kerkov/issues/542), a temporary
client tested OpenAI's [plan sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
and [Responses API](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
on 25 December 2026 UTC. The experiment used `gpt-6.1-sol` and synthetic
stationery counts, before Kerkov supported this sign-in. The browser sign-in is
still the default.

To repeat the check, use a separate client registration and an account whose
owner agrees to spend plan usage. Verify the callback state, ID token and
direct plan scope. Keep tokens in memory, use a temporary transcript directory
and revoke the refresh token when finished. Count a response as complete only
after `response.completed`.

| Check | Observation |
|---|---|
| Registration | The loopback callback supplied a client ID. A later sign-in reused it and the same host ID. |
| Model list | Visible entries included `context_window` and `available_access_programs`. The test model reported a 500,000-token window. |
| Single tool | A namespaced function call returned its namespace. The follow-up used the local result correctly. |
| Multiple calls | One response requested two stock counts via client-side functions backed by an in-memory MCP server. Reloading the calls and results from JSON preserved both counts. A later turn returned their sum. |
| Request options | Requests with `prompt_cache_key` completed. This does not establish a cache hit. A separate request with `access_programs.cyber` set to `standard` completed. Daybreak tiers were not tested. |
| Flat tools | A request declaring a flat function completed when the prompt asked for no tool use. That checks acceptance of the schema only. |
| Reasoning | Requesting `reasoning.encrypted_content` returned no encrypted item on the short tasks, including a call with medium effort. |

In an offline control, `EngagementStore` and the Codex input converter
preserved a synthetic reasoning block and a namespaced call through JSONL
save and reload.

On 31 December 2026, Kerkov's own providers replayed live encrypted reasoning from
`gpt-6.1-sol` between the browser and plan sign-ins, in both directions. Each
accepted the other's item and answered the follow-up correctly. A tool call made
on the plan also continued on the browser sign-in.

Follow the [preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
when choosing a tool format.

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
