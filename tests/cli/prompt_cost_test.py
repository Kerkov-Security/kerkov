"""The offline prompt measurement matches a real session and stays reproducible."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession
from tests.web.web_runtime_test import _config, _FakeProvider

ROOT = Path(__file__).resolve().parents[2]
# Raise this only after reading the per-tool table: every request pays for it.
PURPLE_BYTES_LIMIT = 25_000


def _measure(*arguments: str) -> dict:
    output = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "prompt_cost"),
            *arguments,
            "--tokenizer",
            "bytes",
            "--save",
            "-",
        ],
        capture_output=True,
        check=True,
        encoding="utf-8",
    ).stdout
    return json.loads(output)


@pytest.fixture(scope="module")
def fixed() -> dict:
    return _measure("fixed", "--fixture", "purple", "--fixture", "all_loaded")


def test_a_second_run_measures_the_same_bytes(fixed) -> None:
    assert _measure("fixed", "--fixture", "purple")["results"]["purple"] == (
        fixed["results"]["purple"]
    )


def test_the_fixed_prompt_stays_within_its_budget(fixed) -> None:
    assert fixed["results"]["purple"]["total"] < PURPLE_BYTES_LIMIT


def test_the_fixture_offers_what_a_console_session_offers(fixed, tmp_path) -> None:
    config = _config(tmp_path, execution_enabled=True).model_copy(
        update={
            "write_tool_enabled": True,
            "search_provider": "searxng",
            "search_base_url": "http://search.invalid",
        }
    )
    session = WebKerkovSession(WebEventBus(), config=config, provider=_FakeProvider([]))
    try:
        registered = {tool.name for tool in session.tools}
    finally:
        session.close()

    assert set(fixed["results"]["all_loaded"]["tools"]) == registered


def test_the_runtime_never_imports_the_measurement() -> None:
    sources = (ROOT / "src").rglob("*.py")
    assert not [p for p in sources if "prompt_cost" in p.read_text("utf-8")]
