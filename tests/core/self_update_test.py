"""Updates reinstall what the operator had, from the place they had it."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kerkov.core import self_update

_WHEEL = (
    "https://github.com/Kerkov-Security/kerkov/releases/download/v1.2.3/"
    "kerkov-1.2.3-py3-none-any.whl"
)


def _create_mock_distribution(installer: str, source: object = None) -> MagicMock:
    distribution = MagicMock()
    distribution.read_text.side_effect = {
        "INSTALLER": f"{installer}\n",
        "direct_url.json": json.dumps(source or {}),
    }.get
    return distribution


def _create_mock_index_distribution(installer: str) -> MagicMock:
    distribution = MagicMock()
    distribution.read_text.side_effect = {"INSTALLER": f"{installer}\n"}.get
    return distribution


@pytest.fixture
def uv_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A uv tool environment whose commands live in a custom directory."""
    environment = tmp_path / "tools" / "kerkov"
    environment.mkdir(parents=True)
    monkeypatch.setattr(self_update.sys, "prefix", str(environment))
    monkeypatch.setattr(
        self_update.metadata,
        "distribution",
        lambda _: _create_mock_distribution("uv"),
    )
    monkeypatch.setattr(
        self_update.shutil, "which", lambda *_, **__: str(tmp_path / "uv" / "uv")
    )
    _write_receipt(environment, '{ name = "kerkov", extras = ["web"] }')
    return environment


def _write_receipt(environment: Path, requirements: str) -> None:
    bin_dir = (environment.parent.parent / "custom bin").as_posix()
    (environment / "uv-receipt.toml").write_text(
        f"[tool]\nrequirements = [{requirements}]\nentrypoints = [\n"
        f'  {{ name = "kerkov", install-path = "{bin_dir}/kerkov" }},\n'
        f'  {{ name = "kerkov-web", install-path = "{bin_dir}/kerkov-web" }},\n]\n',
        encoding="utf-8",
    )


def test_uv_update_keeps_extras_and_install_directories(uv_tool: Path) -> None:
    plan = self_update.plan_update("1.2.3")
    assert plan is not None
    assert plan.argv[1:3] == ["tool", "install"]
    assert plan.argv[-1] == f"kerkov[web] @ {_WHEEL}"
    bin_dir = uv_tool.parent.parent / "custom bin"
    assert plan.environment == {
        "UV_TOOL_DIR": str(uv_tool.parent),
        "UV_TOOL_BIN_DIR": str(bin_dir),
    }
    assert plan.launchers == [bin_dir / "kerkov", bin_dir / "kerkov-web"]


@pytest.mark.parametrize("version", ["1.2.3", None])
def test_git_install_stays_on_its_source(uv_tool: Path, version: str | None) -> None:
    _write_receipt(uv_tool, '{ name = "kerkov" }, { name = "other" }')
    source = {"vcs_info": {"vcs": "git", "commit_id": "abc"}}
    with patch.object(
        self_update.metadata,
        "distribution",
        return_value=_create_mock_distribution("uv", source),
    ):
        plan = self_update.plan_update(version)
    assert plan is not None
    assert plan.argv[1:3] == ["tool", "upgrade"]
    assert plan.environment["UV_TOOL_BIN_DIR"] == str(
        uv_tool.parent.parent / "custom bin"
    )


def test_pypi_install_is_upgraded_from_pypi(uv_tool: Path) -> None:
    _write_receipt(uv_tool, '{ name = "kerkov", extras = ["web"] }, { name = "other" }')
    with patch.object(
        self_update.metadata,
        "distribution",
        return_value=_create_mock_index_distribution("uv"),
    ):
        plan = self_update.plan_update("1.2.3")
    assert plan is not None
    assert plan.argv[1:] == ["tool", "upgrade", "--no-config", "kerkov==1.2.3"]
    assert plan.environment["UV_TOOL_DIR"] == str(uv_tool.parent)


@pytest.mark.parametrize(
    ("specifier", "updates"),
    [
        ("==1.0.0", False),
        ("<1.2", False),
        ("~=1.0.0", False),
        (">=1.0.0, <1.2", False),
        (">=1.0.0", True),
    ],
)
def test_version_limited_pypi_install_is_not_reported_as_updated(
    uv_tool: Path, specifier: str, updates: bool
) -> None:
    _write_receipt(uv_tool, f'{{ name = "kerkov", specifier = "{specifier}" }}')
    with patch.object(
        self_update.metadata,
        "distribution",
        return_value=_create_mock_index_distribution("uv"),
    ):
        assert (self_update.plan_update("1.2.3") is not None) is updates


@pytest.mark.parametrize("field", ["constraints", "overrides"])
@pytest.mark.parametrize(("package", "updates"), [("kerkov", False), ("other", True)])
def test_limits_from_constraint_and_override_files_are_respected(
    uv_tool: Path, field: str, package: str, updates: bool
) -> None:
    _write_receipt(uv_tool, '{ name = "kerkov" }')
    with (uv_tool / "uv-receipt.toml").open("a", encoding="utf-8") as receipt:
        receipt.write(f'{field} = [{{ name = "{package}", specifier = "==1.0.0" }}]\n')
    with patch.object(
        self_update.metadata,
        "distribution",
        return_value=_create_mock_index_distribution("uv"),
    ):
        assert (self_update.plan_update("1.2.3") is not None) is updates


def _write_wheel(index: Path, version: str) -> None:
    info = f"kerkov-{version}.dist-info"
    files = {
        "kerkov/__init__.py": "",
        f"{info}/METADATA": (
            f"Metadata-Version: 2.1\nName: kerkov\nVersion: {version}\n"
            "Provides-Extra: web\n"
        ),
        f"{info}/WHEEL": (
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{info}/entry_points.txt": "[console_scripts]\nkerkov = kerkov:main\n",
    }
    files[f"{info}/RECORD"] = "".join(
        f"{path},,\n" for path in [*files, f"{info}/RECORD"]
    )
    with zipfile.ZipFile(index / f"kerkov-{version}-py3-none-any.whl", "w") as wheel:
        for path, content in files.items():
            wheel.writestr(path, content)


@pytest.mark.skipif(shutil.which("uv") is None, reason="requires uv")
@pytest.mark.parametrize(
    ("target", "installed"), [("1.1.0", "1.1.0"), ("1.3.0", "1.0.0")]
)
def test_uv_installs_the_announced_release_or_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, installed: str
) -> None:
    index = tmp_path / "index"
    index.mkdir()
    tool = tmp_path / "tools" / "kerkov"
    environment = {
        **os.environ,
        "UV_CACHE_DIR": str(tmp_path / "cache"),
        "UV_OFFLINE": "1",
        "UV_TOOL_DIR": str(tool.parent),
        "UV_TOOL_BIN_DIR": str(tmp_path / "bin"),
    }
    install = ["uv", "tool", "install", "--no-config", "--no-index"]
    _write_wheel(index, "1.0.0")
    subprocess.run(
        [*install, f"--find-links={index}", "--python", sys.executable, "kerkov[web]"],
        env=environment,
        check=True,
        capture_output=True,
    )
    _write_wheel(index, "1.1.0")
    _write_wheel(index, "1.2.0")

    monkeypatch.setattr(self_update.sys, "prefix", str(tool))
    monkeypatch.setattr(
        self_update.metadata,
        "distribution",
        lambda _: _create_mock_index_distribution("uv"),
    )
    plan = self_update.plan_update(target)
    assert plan is not None
    result = subprocess.run(
        plan.argv, env={**environment, **plan.environment}, capture_output=True
    )

    assert (result.returncode == 0) is (installed == target), result.stderr
    assert [path.name for path in tool.rglob("kerkov-*.dist-info")] == [
        f"kerkov-{installed}.dist-info"
    ]
    receipt = tomllib.loads((tool / "uv-receipt.toml").read_text(encoding="utf-8"))
    assert receipt["tool"]["requirements"] == [{"name": "kerkov", "extras": ["web"]}]


@pytest.mark.parametrize("installer", ["pip", "uv"])
def test_pipx_install_is_left_to_pipx(uv_tool: Path, installer: str) -> None:
    (uv_tool / "pipx_metadata.json").write_text("{}", encoding="utf-8")
    with patch.object(
        self_update.metadata,
        "distribution",
        return_value=_create_mock_index_distribution(installer),
    ):
        assert self_update.update_source() == "pipx"
        assert self_update.plan_update("1.2.3") is None


def test_install_that_would_lose_packages_is_left_to_the_operator(
    uv_tool: Path,
) -> None:
    _write_receipt(uv_tool, '{ name = "kerkov" }, { name = "impacket" }')
    assert self_update.plan_update("1.2.3") is None


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        "not toml [",
        "[tool]\n",
        "[tool]\nrequirements = 1\n",
        '[tool]\nrequirements = [{ name = "kerkov" }]\nentrypoints = [1]\n',
    ],
)
def test_unreadable_receipt_is_not_guessed_at(uv_tool: Path, receipt) -> None:
    path = uv_tool / "uv-receipt.toml"
    path.unlink()
    if receipt is not None:
        path.write_text(receipt, encoding="utf-8")
    assert self_update.plan_update("1.2.3") is None


@pytest.mark.parametrize(
    "requirement",
    [
        '"kerkov"',
        '{ name = "kerkov", extras = "web" }',
        '{ name = "kerkov", extras = [1] }',
        '{ name = "kerkov", extras = [""] }',
    ],
)
def test_invalid_requirements_cannot_change_the_installed_extras(
    uv_tool: Path, requirement: str
) -> None:
    _write_receipt(uv_tool, requirement)
    assert self_update.plan_update("1.2.3") is None


def test_uv_in_the_working_directory_is_never_run(
    uv_tool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "uv").mkdir()
    monkeypatch.chdir(tmp_path / "uv")
    assert self_update.plan_update("1.2.3") is None


@pytest.mark.parametrize("web", [True, False])
def test_pip_update_uses_the_running_interpreter(web: bool) -> None:
    with (
        patch.object(
            self_update.metadata,
            "distribution",
            return_value=_create_mock_distribution("pip"),
        ),
        patch.object(self_update, "web_dependencies_available", return_value=web),
    ):
        plan = self_update.plan_update("1.2.3")
    assert plan is not None
    assert plan.argv[:4] == [self_update.sys.executable, "-P", "-m", "pip"]
    assert plan.argv[-1] == f"{'kerkov[web]' if web else 'kerkov'} @ {_WHEEL}"


@pytest.mark.parametrize("web", [True, False])
def test_pip_install_from_pypi_stays_on_pypi(web: bool) -> None:
    with (
        patch.object(
            self_update.metadata,
            "distribution",
            return_value=_create_mock_index_distribution("pip"),
        ),
        patch.object(self_update, "web_dependencies_available", return_value=web),
    ):
        plan = self_update.plan_update("1.2.3")
    assert plan is not None
    assert plan.argv[-1] == f"{'kerkov[web]' if web else 'kerkov'}==1.2.3"


def _plan() -> self_update.UpdatePlan:
    return self_update.UpdatePlan(
        argv=["/opt/it's uv/uv", "tool", "install"],
        launchers=[Path("bin") / "kerkov.exe"],
        environment={"UV_TOOL_DIR": "tools"},
    )


def test_posix_update_replaces_the_process_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    with (
        patch.object(self_update.sys, "platform", "linux"),
        patch.object(self_update.os, "execve") as execve,
    ):
        self_update.start_update(_plan())
    path, argv, environment = execve.call_args.args
    assert path == argv[0] == "/opt/it's uv/uv"
    assert environment["UV_TOOL_DIR"] == "tools"
    assert "ANTHROPIC_API_KEY" not in environment


def test_windows_update_waits_for_this_process_and_quotes_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    with (
        patch.object(self_update.sys, "platform", "win32"),
        patch.object(self_update.os, "getpid", return_value=4321),
        patch.object(self_update.subprocess, "Popen") as popen,
    ):
        self_update.start_update(_plan())
    script = popen.call_args.args[0][-1]
    assert "$_.Id -eq 4321" in script
    assert "kerkov.exe'" in script
    assert "& '/opt/it''s uv/uv' 'tool' 'install'" in script
    assert "ANTHROPIC_API_KEY" not in popen.call_args.kwargs["env"]
