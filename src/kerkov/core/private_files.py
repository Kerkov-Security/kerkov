"""Permission helpers for Kerkov-managed private files."""

import errno
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional


class FileLease:
    """Hold a nonblocking, process-wide lock until close or process exit."""

    def __init__(self, path: Path) -> None:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        self.fd: int | None = os.open(path, flags, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def is_lease_busy(exc: OSError) -> bool:
    """Whether `FileLease` failed only because another process holds the lock."""
    # msvcrt.locking reports a busy byte range as EACCES.
    return isinstance(exc, BlockingIOError) or (
        os.name == "nt" and exc.errno == errno.EACCES
    )


def prepare_private_parent(parent: Path, *, managed_parent: Path) -> None:
    """Create a private parent without changing unrelated existing directories.

    A newly created leaf directory is always tightened to ``0700`` on POSIX.
    An existing directory is only tightened when it is the canonical Kerkov
    data directory and is owned by the effective user. This prevents an
    environment override from chmodding shared locations such as ``/tmp`` or a
    repository root.
    """

    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=False)
        parent_created = True
    except FileExistsError:
        parent_created = False

    if os.name == "nt":
        if not parent.is_dir() or parent.is_symlink():
            raise PermissionError("Private parent must be a real directory.")
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        directory_fd = os.open(parent, flags)
    except OSError as exc:
        if parent.is_symlink():
            message = "Private parent must not be a symlink."
        elif parent_created and isinstance(exc, PermissionError):
            message = (
                "New private parent permissions prevent secure validation; "
                "owner read and execute access are required."
            )
        else:
            message = "Private parent could not be securely opened as a directory."
        raise PermissionError(message) from exc

    try:
        parent_stat = os.fstat(directory_fd)
        if not stat.S_ISDIR(parent_stat.st_mode):
            raise PermissionError("Private parent must be a directory.")

        if parent_created:
            if parent_stat.st_uid != os.geteuid():
                raise PermissionError(
                    "New private parent is not owned by the effective user."
                )
            os.fchmod(directory_fd, 0o700)
            hardened_mode = stat.S_IMODE(os.fstat(directory_fd).st_mode)
            if hardened_mode != 0o700:
                raise PermissionError(
                    "New private parent could not be hardened to mode 0700."
                )
            return

        try:
            managed_stat = os.stat(managed_parent, follow_symlinks=False)
        except OSError:
            return

        is_managed_parent = (
            stat.S_ISDIR(managed_stat.st_mode)
            and parent_stat.st_dev == managed_stat.st_dev
            and parent_stat.st_ino == managed_stat.st_ino
        )
        if is_managed_parent and parent_stat.st_uid == os.geteuid():
            os.fchmod(directory_fd, 0o700)
    finally:
        os.close(directory_fd)


def prepare_private_data_dir(directory: Path, *, home: Optional[Path] = None) -> None:
    """Create a Kerkov data directory owner-only, so files inside ignore umask.

    Under ``~/.kerkov`` the home and every directory down to ``directory`` are
    created or tightened to ``0700`` on POSIX. A symlink placed there is left
    as it is. Elsewhere, as for a ``WORKSPACE_DIR`` override, only a newly
    created leaf is made private, following ``prepare_private_parent``.
    """
    home = home or Path.home() / ".kerkov"
    # Resolve traversal before classifying the path as Kerkov-owned; otherwise
    # the chain can include and chmod unrelated ancestors through `..`.
    if ".." in directory.parts:
        directory = directory.resolve()
    for base in dict.fromkeys((home, home.resolve())):
        try:
            parts = directory.relative_to(base).parts
        except ValueError:
            continue
        chain = [base] + [base.joinpath(*parts[: i + 1]) for i in range(len(parts))]
        for path in chain:
            if not path.is_symlink():
                prepare_private_parent(path, managed_parent=path)
        return
    prepare_private_parent(directory, managed_parent=home)


def write_private_json(
    path: Path, data: Mapping[str, Any], *, managed_parent: Path, prefix: str
) -> None:
    """Atomically replace a JSON file with owner-only permissions."""
    write_private_text(
        path,
        json.dumps(dict(data), indent=2, sort_keys=True) + "\n",
        managed_parent=managed_parent,
        prefix=prefix,
    )


def write_private_text(
    path: Path, text: str, *, managed_parent: Path, prefix: str
) -> None:
    """Publish a complete private text file in one replacement."""
    prepare_private_parent(path.parent, managed_parent=managed_parent)
    fd, name = tempfile.mkstemp(prefix=prefix, dir=str(path.parent))
    temporary = Path(name)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if fd >= 0:
            os.close(fd)
        temporary.unlink(missing_ok=True)
