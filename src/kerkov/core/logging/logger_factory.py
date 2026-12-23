import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import IO, Optional

from kerkov.core.private_files import prepare_private_data_dir, prepare_private_parent

LOG_RETENTION_COUNT = 20
_LOG_FILE_PREFIX = "kerkov_"
_LOG_TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
# Request lines carry full URLs, query strings included, which may hold keys.
_QUIET_LIBRARY_LOGGERS = ("httpx",)

_log_file_path: Optional[str] = None


def default_logging_dir() -> Path:
    """The log directory used when ``KERKOV_LOGGING_DIR`` is unset."""
    return Path.home() / ".kerkov" / "logs"


def logging_dir() -> Path:
    """Where Kerkov writes its logs: ``KERKOV_LOGGING_DIR`` or the Kerkov home."""
    configured = os.environ.get("KERKOV_LOGGING_DIR")
    return Path(configured).expanduser() if configured else default_logging_dir()


def prepare_logging_dir(*subdirectories: str) -> Path:
    """Create the log directory, or a subdirectory of it, owner-only on POSIX."""
    directory = logging_dir()
    prepare_private_data_dir(directory)
    for name in subdirectories:
        directory = directory / name
        prepare_private_parent(directory, managed_parent=directory)
    return directory


def prune_old_logs(directory: Path, keep: int) -> None:
    """Delete all but the newest ``keep`` Kerkov session logs in ``directory``."""
    logs = [
        path
        for path in directory.glob(f"{_LOG_FILE_PREFIX}*.log")
        if path.is_file() and not path.is_symlink()
    ]
    # The timestamped names sort chronologically.
    logs.sort(key=lambda path: path.name, reverse=True)
    for stale in logs[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


class _PrivateSessionLogHandler(logging.FileHandler):
    """Opens the session log on its first record, never at import time.

    Opening prepares the directory privately, prunes old session logs and
    creates the file owner-only. A failure disables the handler with one
    warning instead of a traceback per record.
    """

    def __init__(self, filename: str, *, kerkov_home: Path) -> None:
        super().__init__(filename, encoding="utf-8", delay=True)
        # Resolved up front: a process may clear HOME before the first record.
        self._kerkov_home = kerkov_home
        self._unavailable = False

    def _open(self) -> IO[str]:
        directory = Path(self.baseFilename).parent
        prepare_private_data_dir(directory, home=self._kerkov_home)
        prune_old_logs(directory, LOG_RETENTION_COUNT - 1)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.baseFilename, flags, 0o600)
        return os.fdopen(fd, "a", encoding=self.encoding, errors=self.errors)

    def emit(self, record: logging.LogRecord) -> None:
        global _log_file_path
        if self._unavailable:
            return
        if self.stream is None:
            try:
                self.stream = self._open()
            except (OSError, ValueError) as exc:
                self._unavailable = True
                _log_file_path = ""  # Nothing may point the operator at this file.
                print(
                    f"Kerkov logging disabled: cannot write {self.baseFilename}: "
                    f"{exc}",
                    file=sys.stderr,
                )
                return
        super().emit(record)


def _ensure_file_handler() -> None:
    """One-time setup: attach the shared session-log handler to the root logger."""
    global _log_file_path
    if _log_file_path is not None:
        return

    try:
        directory, kerkov_home = logging_dir(), Path.home() / ".kerkov"
    except RuntimeError:  # No home directory: Kerkov still runs, without a log.
        _log_file_path = ""
        return
    _log_file_path = str(directory / f"{_LOG_FILE_PREFIX}{_LOG_TIMESTAMP}.log")

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for name in _QUIET_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    file_handler = _PrivateSessionLogHandler(_log_file_path, kerkov_home=kerkov_home)
    file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    root.addHandler(file_handler)


def session_log_path() -> Optional[str]:
    """This run's session log file, or None when Kerkov runs without one."""
    return _log_file_path or None


def get_logger(
    class_name: str,
    log_level: int = logging.INFO,
    also_print_to_console: bool = False,
) -> logging.Logger:
    _ensure_file_handler()

    logger = logging.getLogger(class_name)
    logger.setLevel(log_level)

    if also_print_to_console and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in logger.handlers
    ):
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logger.addHandler(console_handler)

    return logger
