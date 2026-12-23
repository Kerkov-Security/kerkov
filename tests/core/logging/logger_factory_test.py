import logging
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import kerkov.core.logging.logger_factory as factory


@pytest.fixture
def fresh_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Let one test perform the one-time file setup, then undo it."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    monkeypatch.setattr(factory, "_log_file_path", None)
    monkeypatch.setenv("KERKOV_LOGGING_DIR", str(tmp_path / "logs"))
    yield tmp_path / "logs"
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers, root.level = handlers, level


def _console_handlers(logger: logging.Logger) -> list[logging.Handler]:
    return [
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]


def test_first_logger_attaches_one_file_handler_to_root(fresh_factory: Path) -> None:
    root = logging.getLogger()
    before = len(root.handlers)

    factory.get_logger("logger_factory_test.a").info("first line")
    factory.get_logger("logger_factory_test.b")

    added = root.handlers[before:]
    assert len(added) == 1 and isinstance(added[0], logging.FileHandler)
    added[0].flush()
    log_files = list(fresh_factory.glob("kerkov_*.log"))
    assert len(log_files) == 1
    assert "first line" in log_files[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("requested", [False, True])
def test_console_output_is_opt_in_and_never_duplicated(requested: bool) -> None:
    name = f"logger_factory_test.console.{requested}"
    try:
        with patch.object(factory, "_ensure_file_handler"):
            for _ in range(2):
                logger = factory.get_logger(name, also_print_to_console=requested)

        assert len(_console_handlers(logger)) == (1 if requested else 0)
    finally:
        logging.getLogger(name).handlers.clear()


def _session_log_handler() -> logging.FileHandler:
    return next(
        h
        for h in logging.getLogger().handlers
        if isinstance(h, factory._PrivateSessionLogHandler)
    )


def test_import_creates_nothing_in_cwd_and_logs_under_kerkov_home(
    tmp_path: Path,
) -> None:
    cwd, home = tmp_path / "cwd", tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "KERKOV_LOGGING_DIR"}
    env.update(HOME=str(home), USERPROFILE=str(home))
    probe = (
        "import logging, sys\n"
        "from pathlib import Path\n"
        "import kerkov.core.conversation_engine\n"
        "print(sorted(p.name for p in Path.cwd().iterdir()))\n"
        "print((Path.home() / '.kerkov' / 'logs').exists())\n"
        "logging.getLogger('probe').info('hello')\n"
        "logging.shutdown()\n"
        "print(len(list((Path.home() / '.kerkov' / 'logs').glob('kerkov_*.log'))))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split() == ["[]", "False", "1"]


def test_default_directory_is_the_kerkov_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KERKOV_LOGGING_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert factory.logging_dir() == tmp_path / ".kerkov" / "logs"


def test_override_expands_the_user_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KERKOV_LOGGING_DIR", "~/kerkov-logs")

    assert factory.logging_dir() == Path("~/kerkov-logs").expanduser()


def test_opening_the_log_keeps_only_the_newest_sessions(fresh_factory: Path) -> None:
    fresh_factory.mkdir()
    for day in range(1, 26):
        (fresh_factory / f"kerkov_200001{day:02d}_000000.log").write_text("old")
    unrelated = fresh_factory / "audit.log"
    unrelated.write_text("keep")

    factory.get_logger("logger_factory_test.retention").info("new session")
    _session_log_handler().flush()

    logs = sorted(p.name for p in fresh_factory.glob("kerkov_*.log"))
    assert len(logs) == factory.LOG_RETENTION_COUNT
    assert Path(factory._log_file_path).name in logs
    assert "kerkov_20000106_000000.log" not in logs
    assert "kerkov_20000107_000000.log" in logs
    assert unrelated.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_log_directory_and_file_are_owner_only(fresh_factory: Path) -> None:
    previous = os.umask(0o022)
    try:
        factory.get_logger("logger_factory_test.private").info("line")
    finally:
        os.umask(previous)

    assert stat.S_IMODE(fresh_factory.stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(factory._log_file_path).stat().st_mode) == 0o600


def test_unwritable_directory_disables_logging_with_one_warning(
    fresh_factory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh_factory.write_text("not a directory")
    logger = factory.get_logger("logger_factory_test.unwritable")

    logger.info("first")
    logger.info("second")

    assert capsys.readouterr().err.count("Kerkov logging disabled") == 1
    assert factory.session_log_path() is None
