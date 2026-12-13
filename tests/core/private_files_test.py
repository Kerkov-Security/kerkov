"""Tests for private file-parent permission handling."""

import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from kerkov.core.private_files import prepare_private_data_dir, prepare_private_parent


def test_new_private_parent_is_created_without_path_chmod(tmp_path: Path) -> None:
    parent = tmp_path / "custom" / "private"

    with patch("kerkov.core.private_files.os.chmod") as path_chmod:
        prepare_private_parent(parent, managed_parent=tmp_path / ".kerkov")

    assert parent.is_dir()
    path_chmod.assert_not_called()
    if os.name != "nt":
        assert stat.S_IMODE(parent.stat().st_mode) & 0o077 == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX no-follow directory open")
def test_new_parent_symlink_race_is_rejected(
    tmp_path: Path,
    monkeypatch,
) -> None:
    parent = tmp_path / "private"
    target = tmp_path / "attacker-controlled"
    target.mkdir()
    target_mode = stat.S_IMODE(target.stat().st_mode)
    original_mkdir = Path.mkdir

    def raced_mkdir(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if path == parent:
            path.symlink_to(target, target_is_directory=True)
            raise FileExistsError(str(path))
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", raced_mkdir)

    with pytest.raises(PermissionError, match="must not be a symlink"):
        prepare_private_parent(parent, managed_parent=tmp_path / ".kerkov")

    assert stat.S_IMODE(target.stat().st_mode) == target_mode


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_new_parent_restores_owner_write_permission_after_umask(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "private"
    previous_umask = os.umask(0o200)
    try:
        prepare_private_parent(parent, managed_parent=tmp_path / ".kerkov")
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(parent.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_new_parent_with_unopenable_mode_reports_permissions(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "private"
    previous_umask = os.umask(0o700)
    try:
        with pytest.raises(PermissionError, match="permissions prevent"):
            prepare_private_parent(parent, managed_parent=tmp_path / ".kerkov")
    finally:
        os.umask(previous_umask)
        if parent.exists():
            os.chmod(parent, 0o700)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_data_dir_creates_the_chain_under_the_kerkov_home(tmp_path: Path) -> None:
    home = tmp_path / ".kerkov"

    prepare_private_data_dir(home / "engagements" / "usage", home=home)

    assert (home / "engagements" / "usage").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_data_dir_traversal_does_not_harden_unrelated_directories(
    tmp_path: Path,
) -> None:
    home = tmp_path / ".kerkov"
    home.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(tmp_path, 0o755)
    os.chmod(shared, 0o755)

    prepare_private_data_dir(home / ".." / "shared", home=home)

    assert _mode(tmp_path) == 0o755
    assert _mode(shared) == 0o755


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_data_dir_tightens_the_kerkov_home_and_each_level(tmp_path: Path) -> None:
    home = tmp_path / ".kerkov"
    home.mkdir(mode=0o755)
    os.chmod(home, 0o755)
    previous_umask = os.umask(0o022)
    try:
        prepare_private_data_dir(home / "engagements" / "usage", home=home)
    finally:
        os.umask(previous_umask)

    for path in (home, home / "engagements", home / "engagements" / "usage"):
        assert _mode(path) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks and permissions")
def test_data_dir_leaves_a_symlinked_directory_alone(tmp_path: Path) -> None:
    home = tmp_path / ".kerkov"
    home.mkdir()
    target = tmp_path / "big-disk"
    target.mkdir()
    os.chmod(target, 0o755)
    (home / "workspaces").symlink_to(target, target_is_directory=True)

    prepare_private_data_dir(home / "workspaces" / "e1", home=home)

    assert _mode(target) == 0o755
    assert _mode(target / "e1") == 0o700


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_data_dir_override_only_hardens_a_new_leaf(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o755)

    prepare_private_data_dir(shared, home=tmp_path / ".kerkov")
    prepare_private_data_dir(shared / "e1", home=tmp_path / ".kerkov")

    assert _mode(shared) == 0o755
    assert _mode(shared / "e1") == 0o700


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_engagement_data_is_owner_only_regardless_of_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kerkov.core.engagement.engagement_store import EngagementStore
    from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
    from kerkov.core.run_workspace import (
        RunWorkspaceManager,
        get_current_workspace,
        reset_current_workspace,
        set_current_workspace,
    )

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".kerkov"
    previous_umask = os.umask(0o022)
    workspace_token = set_current_workspace(get_current_workspace())
    try:
        store = EngagementStore(store_dir=home / "engagements")
        engagement_id = store.start_engagement(
            mode="purple", model="m", verbosity="normal", approval_mode="normal"
        )
        store.record_model_call(
            provider="p", model="m", usage=None, elapsed_seconds=0.1, status="ok"
        )
        knowledge_base = EngagementKnowledgeBase(engagement_id, home / "engagements")
        knowledge_base._connect()
        knowledge_base.close()
        workspace = RunWorkspaceManager(home / "workspaces").activate(engagement_id)
    finally:
        reset_current_workspace(workspace_token)
        os.umask(previous_umask)

    for directory in (
        home,
        home / "engagements",
        home / "engagements" / "usage",
        home / "workspaces",
        workspace,
    ):
        assert _mode(directory) == 0o700, directory
