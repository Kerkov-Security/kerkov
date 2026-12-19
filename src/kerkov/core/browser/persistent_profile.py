"""Private persistent browser profiles with exclusive process ownership."""

from __future__ import annotations

from pathlib import Path

from kerkov.core.private_files import FileLease, prepare_private_parent


def prepare_profile(root: Path, name: str) -> Path:
    prepare_private_parent(root, managed_parent=root)
    profile = root / name
    prepare_private_parent(profile, managed_parent=profile)
    return profile


class ProfileLease(FileLease):
    """Hold a nonblocking OS lock until a browser profile has closed."""

    def __init__(self, profile: Path) -> None:
        super().__init__(profile / ".kerkov.lock")
