# Development setup

!!! note "Contributor-facing"
    This section is for people changing Kerkov's code. To *use* Kerkov, start
    with [Get started](../get-started/install.md).

Kerkov supports Python **3.11.5 through 3.14**. For development, use Python
**3.13**, the version in `.python-version` that CI uses. [uv](https://docs.astral.sh/uv/)
manages the interpreter, environment and lock file.

## Get the environment

```bash
git clone https://github.com/Kerkov-Security/kerkov.git
cd kerkov
uv sync --locked --extra dev --extra test --extra web --extra automation
uv run python -m playwright install chromium
```

This installs the same extras as the unit test workflow. The full suite
includes the Django console and its browser tests. The automation extra
includes Ansible on supported systems. On a fresh Ubuntu runner, CI uses
`uv run python -m playwright install --with-deps chromium` to install the
system libraries too.

To build the documentation in the same environment, append `--extra docs`
to the sync command. See [Working on the docs](docs.md). For a dependency
change, edit `pyproject.toml`, run `uv lock` and repeat the locked sync.

Start the app or run the tests with `uv run`.

```bash
uv run kerkov
KERKOV_REQUIRE_BROWSER=1 uv run python -m pytest tests -n auto
```

The second command uses POSIX shell syntax. [Testing](testing.md) covers
PowerShell, smaller runs and limiting the worker count.

## The checks CI runs

The `Unit Tests` workflow runs these checks on pull requests and pushes to
`main`.

| Check | Command | What it enforces |
|---|---|---|
| Blank lines | `uv run python -m flake8 --select=E301,E302,E303,E305,E306 src tests` | The PEP 8 blank-line rules, nothing else |
| Tests | `uv run python -m pytest tests -n auto` | The full suite with `KERKOV_REQUIRE_BROWSER=1`, distributed by `pytest-xdist` |

Changes to `docs/`, `src/`, `mkdocs.yml`, `scripts/docs_lint.py` or the docs
workflow also run the checks in [Working on the docs](docs.md).

The `PR Title` workflow checks the [pull request title](#pull-request-titles).

## Pull request titles

Title every pull request `type(scope): Summary`. The title says what kind of
change it is; commit messages and branch names do not need the prefix.

```text
fix(web): Keep effort levels on one line in the picker
```

Choose the type by what changes for the user.

| Type | Use it when |
|---|---|
| `feat` | Users can do something they could not do before |
| `fix` | Something behaved incorrectly and now behaves as intended |
| `improve` | Something already worked and is now faster, clearer or cheaper |
| `refactor` | The code changes and its behavior does not |
| `docs` | Only documentation changes |
| `test` | Only tests change, including repairs to a failing test |
| `chore` | Maintenance such as dependencies, CI, builds and releases |

If a pull request fits several types, use the one that describes its main
purpose. A feature that includes tests and docs is still `feat`.

The scope is optional. Leave it out when a change spans several areas or none
of these fits: `cli`, `tui`, `web`, `agents`, `providers`, `tools`, `skills`,
`mcp`, `compliance`, `lab`, `kb`, `engagements`, `install`, `ci`, `deps`.

Add `!` before the colon for a change that breaks existing commands, settings
or saved data, for example `feat(cli)!: Replace the recon mode with red`.

Editing the title reruns the check. Dependabot pull requests are exempt. To add
a type or scope, change this page and `.github/workflows/pr-title.yml` together.

## Review and merging

Outside contributors work from a fork and open a pull request against `main`.
Every pull request needs an approving review from a maintainer listed in
`.github/CODEOWNERS`, and only maintainers can merge. Pushing new commits
dismisses earlier approvals. Maintainers can bypass the review requirement.

Claude may also review a pull request. Its approval is advice to the maintainers
and does not replace theirs.

## Local checks

`pyproject.toml` configures these local checks. Limit formatting to the files
you edited. The examples below use the terminal keymap.

| Check | Command | What it enforces |
|---|---|---|
| Format | `uv run black src/kerkov/tui/keymap.py` | Black, line length **88**, Python 3.11 target |
| Imports | `uv run isort src/kerkov/tui/keymap.py` | isort, **black profile**, line length 88 |
| Types | `uv run mypy src/` | The individual settings under `[tool.mypy]` |
| Security lint | `uv run bandit -c pyproject.toml -r src/` | Common insecure patterns |

Pass `-c pyproject.toml` to Bandit to use the project's exclusions, including
`tests/` and the `B101` check for assertions. Compare mypy and Bandit output
against the same commands on `main` to identify new findings.

### Type checking

Mypy targets Python 3.11. The configured flags require typed function
definitions and warn about unreachable code, redundant casts and unused
ignores. Annotate parameters and return values. For a value that can be
`None`, follow the surrounding code's choice of `Optional[T]` or `T | None`.

## Code style beyond the formatters

Black owns whitespace and line wrapping, but two conventions are on you:

- **Blank lines (PEP 8).** Two blank lines between top-level definitions, one
  between methods inside a class. Black enforces this; `flake8 --select=E301,E302,E303,E305,E306 src tests`
  is the narrow check CI uses for it.
- **Comments are sparse.** The code is expected to explain itself. Add a `#`
  comment only where something is genuinely non-obvious — a workaround, a
  non-local constraint, a subtle ordering requirement, a "why this and not the
  obvious thing". Never restate what the next line already says. If a comment
  feels necessary to make code followable, prefer a clearer name or a smaller
  function.
- **Docstrings are one line.** A single summary line is the default for modules,
  classes, and functions. Expand past that only when a caller genuinely cannot
  use the thing correctly without it — a non-obvious contract or a surprising
  failure mode — and then add the minimum, not a full Args/Returns treatment that
  duplicates the type hints.

## Conventions that shape the code

- **Async code.** Provider `complete()` and tool `run()` methods are async.
  Keep blocking SDK, network and process calls off the shared event loop.
- **Abstract base classes.** Providers extend
  [`BaseLLMProvider`](writing-a-provider.md); tools extend
  [`BaseTool`](writing-a-tool.md).
- **Pydantic 2** for data models, tool parameters (`{ToolName}Params`), and
  configuration.

!!! note "`anthrophic_provider.py` is a known typo"
    The Anthropic provider lives at `src/kerkov/providers/anthrophic_provider.py`.
    The misspelling is deliberate for now — do not rename the file without
    coordinating, because imports and tooling reference it by that path.

## Cutting a release

Pushing a `vX.Y.Z` tag runs `.github/workflows/release.yml`. It tests and builds
the package, uploads it to [PyPI](https://pypi.org/project/kerkov/), then creates
the GitHub release from the same files. PyPI goes first so an update notice
never points to a version that PyPI does not have.

1. Set `version` in `pyproject.toml`, run `uv lock` and merge the change.
2. Tag that commit on `main` with the same version and push the tag.

PyPI never accepts the same version twice. To replace a bad release, yank it on
PyPI and publish a new version. If the PyPI job fails before uploading, fix the
cause and rerun the failed jobs.

The upload uses [Trusted Publishing](https://docs.pypi.org/trusted-publishers/),
so the repository stores no PyPI token. The publisher on PyPI must name the
`Kerkov-Security/kerkov` repository, the `release.yml` workflow and the `pypi`
environment.

## Related

- [Testing](testing.md) — how the test suite is laid out and run.
- [Writing a tool](writing-a-tool.md) and [Writing a provider](writing-a-provider.md)
  — the two extension points.
- [Working on the docs](docs.md) — the site build and its accuracy lint.
