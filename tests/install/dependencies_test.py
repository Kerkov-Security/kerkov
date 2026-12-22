"""Check platform-specific dependencies without installing on each host."""

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("win32", {"pywinpty"}), ("linux", {"ptyprocess"}), ("darwin", {"ptyprocess"})],
)
def test_only_the_platform_pty_backend_is_required(
    platform: str, expected: set[str]
) -> None:
    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    with project.open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]

    backends = {
        req.name
        for req in map(Requirement, dependencies)
        if req.name in {"ptyprocess", "pywinpty"}
        and (req.marker is None or req.marker.evaluate({"sys_platform": platform}))
    }
    assert backends == expected
