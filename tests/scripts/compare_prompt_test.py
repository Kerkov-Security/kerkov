"""Check comparisons with saved counts, without a tokenizer or provider."""

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from scripts.benchmark_prompt import benchmark
from scripts.compare_prompt import compare, main


def _create_mock_report() -> dict[str, Any]:
    return {
        "provider": "codex",
        "tokenizer": "fixture",
        "host": "test",
        "missing_bins": ["example"],
        "verbosity": "standard",
        "skills": 1,
        "profiles": 2,
        "fixtures": {
            "example": {
                "fixed_tokens": 1100,
                "system_tokens": 200,
                "tools_tokens": 900,
                "without_descriptions_tokens": 350,
                "tools": {"read": 400, "write": 498},
                "unavailable": ["search"],
                "deferred": [],
            }
        },
    }


def test_counts_full_arrays_and_flags_changes_even_with_equal_tool_counts() -> None:
    before = _create_mock_report()
    after = deepcopy(before)
    after["fixtures"]["example"].update(
        fixed_tokens=1000,
        system_tokens=250,
        tools_tokens=750,
        without_descriptions_tokens=300,
        tools={"read": 400, "search": 348},
        unavailable=[],
        deferred=["write"],
    )
    table = compare(before, after, "abc123", "def456")
    assert "`abc123` to `def456`" in table
    assert "| 1,100 | 1,000 | -100 | 200 -> 250 | 900 -> 750 | 550 -> 450 |" in table
    assert "`write` changed from visible to deferred" in table
    assert "`search` changed from unavailable to visible" in table
    assert "`read`" not in table
    assert "| +100 |" in compare(after, before, "def456", "abc123")


@pytest.mark.parametrize(
    "field",
    [
        "tokenizer",
        "provider",
        "verbosity",
        "host",
        "missing_bins",
        "skills",
        "profiles",
    ],
)
def test_rejects_mismatched_settings(field: str) -> None:
    before, after = _create_mock_report(), _create_mock_report()
    after[field] = "different"
    with pytest.raises(ValueError, match=field):
        compare(before, after, "a", "b")


def test_rejects_missing_fixtures_conflicting_states_and_inconsistent_totals() -> None:
    before, after = _create_mock_report(), _create_mock_report()
    row = after["fixtures"].pop("example")
    with pytest.raises(ValueError, match="fixtures"):
        compare(before, after, "a", "b")
    after["fixtures"]["example"] = row
    row["deferred"] = ["read"]
    with pytest.raises(ValueError, match="Conflicting"):
        compare(before, after, "a", "b")
    row["deferred"] = []
    row["fixed_tokens"] -= 10
    with pytest.raises(ValueError, match="Fixed tokens"):
        compare(before, after, "a", "b")


def test_cli_reads_all_fixtures_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report = benchmark(len)
    report["tokenizer"] = "character fixture"
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    before.write_text(json.dumps(report), encoding="utf-8")
    report["fixtures"] = dict(reversed(report["fixtures"].items()))
    after.write_text(json.dumps(report), encoding="utf-8-sig")
    monkeypatch.setattr(
        sys,
        "argv",
        ["compare_prompt", str(before), str(after), "--revisions", "a", "b"],
    )
    main()
    table = capsys.readouterr().out
    assert table.isascii()
    for name, row in report["fixtures"].items():
        fixed = row["fixed_tokens"]
        assert f"| `{name}` | {fixed:,} | {fixed:,} | 0 |" in table
    assert "Tool availability changed" not in table

    after.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert not capsys.readouterr().out
