"""Reviewed skill installs from GitHub, without network access."""

import asyncio
import io
import json
import tarfile
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

import httpx
import pytest

from kerkov.context.skills.install_record import (
    RECORD_NAME,
    hash_files,
    local_edits,
    read_record,
)
from kerkov.context.skills.listing import describe_skill
from kerkov.context.skills.skill_installer import (
    MAX_SKILL_FILES,
    SkillInstaller,
    SkillInstallError,
    SkillSource,
)
from kerkov.context.skills.skill_manager import SkillManager
from kerkov.core.github_repositories import GitHubRepositories

FIRST = "a" * 40
SECOND = "b" * 40
SOURCE = SkillSource.parse("Example/Skills")


def _skill_md(name: str, body: str = "Body.") -> bytes:
    return f"---\nname: {name}\ndescription: About {name}\n---\n\n{body}\n".encode()


def _create_archive(
    files: dict[str, bytes],
    *,
    executable: tuple[str, ...] = (),
    links: tuple[str, ...] = (),
) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(f"example-skills-abc/{name}")
            entry.size = len(content)
            entry.mode = 0o755 if name in executable else 0o644
            archive.addfile(entry, io.BytesIO(content))
        for name in links:
            entry = tarfile.TarInfo(f"example-skills-abc/{name}")
            entry.type = tarfile.SYMTYPE
            entry.linkname = "/etc/passwd"
            archive.addfile(entry)
    return output.getvalue()


class _FakeGitHub:
    """One public repository whose branch the test can move."""

    def __init__(self, archive: bytes) -> None:
        self.refs = {"heads/main": FIRST}
        self.archives = {FIRST: archive}
        self.requests: list[str] = []
        self.on_download: Optional[Callable[[], None]] = None

    def push(self, archive: bytes) -> None:
        self.refs["heads/main"] = SECOND
        self.archives[SECOND] = archive

    def _respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        if "/commits/" in path:
            commit = self.refs.get(path.split("/commits/refs/")[-1])
            return (
                httpx.Response(200, json={"sha": commit})
                if commit
                else httpx.Response(404)
            )
        if "/compare/" in path:
            known = path.split("...")[-1] in self.archives
            return httpx.Response(200, json={"status": "behind" if known else "ahead"})
        if "/tarball/" in path:
            if self.on_download:
                self.on_download()
            return httpx.Response(200, content=self.archives[path.split("/")[-1]])
        return httpx.Response(200, json={"default_branch": "main"})

    def client(self) -> GitHubRepositories:
        transport = httpx.MockTransport(self._respond)
        return GitHubRepositories(lambda: httpx.AsyncClient(transport=transport))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "installed"


@pytest.fixture
def catalog(tmp_path: Path) -> SkillManager:
    (tmp_path / "skills").mkdir()
    return SkillManager(skills_dir=str(tmp_path / "skills"))


@pytest.fixture
def github() -> _FakeGitHub:
    return _FakeGitHub(
        _create_archive(
            {
                "README.md": b"Not part of a skill",
                "skills/pdf/SKILL.md": _skill_md("pdf"),
                "skills/pdf/scripts/fill.py": b"print('fill')\n",
                "skills/pdf/tool": b"#!/bin/sh\necho hi\n",
                "skills/pdf/reference.md": b"Notes\n",
                "skills/other/SKILL.md": _skill_md("other"),
            },
            executable=("skills/pdf/tool",),
        )
    )


def _install(
    installer: SkillInstaller,
    catalog: SkillManager,
    *,
    source: SkillSource = SOURCE,
    name: Optional[str] = "pdf",
    ref: Optional[str] = None,
):
    async def run():
        async with installer.install(source, name, ref, catalog) as change:
            await installer.apply(change)
            return change

    return asyncio.run(run())


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path.name != ".lock"
    }


def _leftovers(root: Path) -> list[Path]:
    return [
        path
        for name in (".staging", ".previous")
        if (root / name).is_dir()
        for path in (root / name).iterdir()
    ]


@pytest.mark.parametrize(
    ("text", "ref", "path"),
    [
        ("Example/Skills", None, ""),
        ("https://github.com/example/skills.git", None, ""),
        ("https://github.com/example/skills/tree/v1", "v1", ""),
        (
            "https://github.com/example/skills/tree/main/skills/pdf",
            "main",
            "skills/pdf",
        ),
    ],
)
def test_sources_name_a_repository_ref_and_directory(
    text: str, ref: Optional[str], path: str
) -> None:
    source = SkillSource.parse(text)
    assert source.repository.url == "https://github.com/example/skills"
    assert (source.ref, source.path) == (ref, path)


@pytest.mark.parametrize(
    "text",
    [
        "skills",
        "../skills",
        "http://github.com/example/skills",
        "https://user:secret@github.com/example/skills",
        "https://github.com.evil.test/example/skills",
        "https://github.com/example/skills/tree/main/../../etc",
        "https://github.com/example/skills/tree/-main",
        "file:///tmp/skills",
    ],
)
def test_other_sources_are_refused(text: str) -> None:
    with pytest.raises(SkillInstallError):
        SkillSource.parse(text)


def test_review_shows_source_revision_and_scripts_before_installing(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    async def review() -> None:
        installer = SkillInstaller(root, github.client())
        async with installer.install(SOURCE, "pdf", None, catalog) as change:
            assert change.record.url == "https://github.com/example/skills"
            assert change.record.commit == FIRST
            assert change.record.path == "skills/pdf"
            assert change.scripts == ["scripts/fill.py", "tool"]
            assert set(change.sizes) == {
                "SKILL.md",
                "reference.md",
                "scripts/fill.py",
                "tool",
            }
            assert not (root / "pdf").exists()

    with (
        patch("asyncio.create_subprocess_exec") as spawned,
        patch("subprocess.Popen") as opened,
    ):
        asyncio.run(review())
    spawned.assert_not_called()
    opened.assert_not_called()
    assert not (root / "pdf").exists()
    assert _leftovers(root) == []


def test_an_installed_skill_loads_with_its_revision(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    _install(SkillInstaller(root, github.client()), catalog)
    record = read_record(root / "pdf")
    assert record is not None and record.commit == FIRST and record.ref is None
    assert local_edits(root / "pdf", record) == []

    with patch(
        "kerkov.context.skills.skill_manager.installed_skills_dir", lambda: root
    ):
        manager = SkillManager(
            skills_dir=str(catalog.roots()[0].path), include_installed=True
        )
    entry = manager.get_skill("pdf")
    assert entry is not None and entry.source == "installed"
    assert "example/skills@aaaaaaaaaaaa)" in describe_skill(manager, entry)

    (root / "pdf" / "reference.md").write_text("Edited", encoding="utf-8")
    assert "edited locally" in describe_skill(manager, entry)


def test_a_repository_with_several_skills_asks_for_a_name(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    with pytest.raises(SkillInstallError, match="(?s)several skills.*other.*pdf"):
        _install(installer, catalog, name=None)
    with pytest.raises(SkillInstallError, match="(?s)No skill named 'nope'.*pdf"):
        _install(installer, catalog, name="nope")

    url = "https://github.com/example/skills/tree/main/skills/pdf"
    change = _install(installer, catalog, source=SkillSource.parse(url), name=None)
    assert (change.record.name, change.record.ref) == ("pdf", "main")


def test_a_repository_can_be_one_skill(root: Path, catalog: SkillManager) -> None:
    github = _FakeGitHub(_create_archive({"SKILL.md": _skill_md("solo")}))
    change = _install(SkillInstaller(root, github.client()), catalog, name=None)
    assert change.record.path == ""
    assert (root / "solo" / "SKILL.md").is_file()


@pytest.mark.parametrize(
    ("files", "links", "message"),
    [
        ({"s/a:b.txt": b""}, (), "unusable file name"),
        ({"s/..\\x": b""}, (), "unusable file name"),
        ({f"s/{RECORD_NAME}": b"{}"}, (), "unusable file name"),
        ({"s/A.md": b"", "s/a.md": b""}, (), "differ only in case"),
        ({}, ("s/link",), "symbolic links"),
        ({f"s/{i}": b"" for i in range(MAX_SKILL_FILES)}, (), "more than"),
        ({"s/SKILL.md": _skill_md("remove")}, (), "cannot be installed"),
        ({"s/SKILL.md": _skill_md("../up")}, (), "not usable"),
        ({"s/SKILL.md": b"---\nname: sample\n---\n\nx\n"}, (), "description"),
    ],
)
def test_unsafe_skills_are_refused(
    root: Path,
    catalog: SkillManager,
    files: dict[str, bytes],
    links: tuple[str, ...],
    message: str,
) -> None:
    archive = _create_archive({"s/SKILL.md": _skill_md("sample"), **files}, links=links)
    installer = SkillInstaller(root, _FakeGitHub(archive).client())
    with pytest.raises(SkillInstallError, match=message):
        _install(installer, catalog, name=None)
    assert _snapshot(root) == {} if root.exists() else True


def test_a_link_elsewhere_in_the_repository_does_not_matter(
    root: Path, catalog: SkillManager
) -> None:
    archive = _create_archive({"s/SKILL.md": _skill_md("sample")}, links=("docs",))
    _install(SkillInstaller(root, _FakeGitHub(archive).client()), catalog, name=None)
    assert (root / "sample").is_dir()


def test_an_unreadable_archive_is_reported(root: Path, catalog: SkillManager) -> None:
    for archive in (b"not a tarball", _create_archive({"a": b"b"})[:-20]):
        installer = SkillInstaller(root, _FakeGitHub(archive).client())
        with pytest.raises(SkillInstallError, match="could not be read"):
            _install(installer, catalog)


def test_names_already_in_use_are_refused(
    tmp_path: Path, root: Path, github: _FakeGitHub
) -> None:
    shipped = tmp_path / "shipped" / "pdf"
    shipped.mkdir(parents=True)
    (shipped / "SKILL.md").write_bytes(_skill_md("pdf"))
    installer = SkillInstaller(root, github.client())
    with pytest.raises(SkillInstallError, match="would hide this one"):
        _install(installer, SkillManager(skills_dir=str(tmp_path / "shipped")))


def test_installing_twice_points_to_update(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    with pytest.raises(SkillInstallError, match="/skill update pdf"):
        _install(installer, catalog)


def _update(installer: SkillInstaller, ref: Optional[str] = None, apply: bool = True):
    async def run():
        async with installer.update("pdf", ref) as change:
            if change is not None and apply:
                await installer.apply(change)
            return change

    return asyncio.run(run())


def test_update_shows_the_difference_and_replaces_the_skill(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    assert _update(installer) is None

    github.push(
        _create_archive(
            {
                "skills/pdf/SKILL.md": _skill_md("pdf", "New \x1b[31mbody."),
                "skills/pdf/image.png": b"\x89PNG\x00\xff",
            }
        )
    )
    (root / "pdf" / "reference.md").write_text("Mine", encoding="utf-8")
    reviewed = _update(installer, apply=False)
    assert (root / "pdf" / "tool").exists()
    assert reviewed.edits == ["reference.md"]
    assert "-Body." in reviewed.diff and "+New [31mbody." in reviewed.diff
    assert "removed: tool" in reviewed.diff and "added: image.png" in reviewed.diff
    assert reviewed.compare_url.endswith(f"/compare/{FIRST}...{SECOND}")

    _update(installer)
    assert {p.name for p in (root / "pdf").iterdir()} == {
        "SKILL.md",
        "image.png",
        RECORD_NAME,
    }
    record = read_record(root / "pdf")
    assert record is not None and record.commit == SECOND
    assert _leftovers(root) == []


def test_a_pinned_commit_moves_only_when_asked(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog, ref=FIRST)
    github.push(github.archives[FIRST])
    with pytest.raises(SkillInstallError, match="pinned"):
        _update(installer)
    assert _update(installer, "main").record.ref == "main"


def test_a_new_ref_at_the_same_commit_is_recorded(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog, ref=FIRST)

    change = _update(installer, "main")
    assert change is not None and change.diff == []
    assert installer.record("pdf").ref == "main"
    assert _update(installer, "main") is None

    github.push(_create_archive({"skills/pdf/SKILL.md": _skill_md("pdf", "New.")}))
    assert _update(installer).record.commit == SECOND


def test_edits_made_during_the_review_are_not_lost(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    github.push(_create_archive({"skills/pdf/SKILL.md": _skill_md("pdf", "New.")}))
    notes = root / "pdf" / "reference.md"
    notes.write_text("Reviewed edit", encoding="utf-8")

    async def edit_again() -> None:
        async with installer.update("pdf") as change:
            assert change is not None and change.edits == ["reference.md"]
            notes.write_text("Later edit", encoding="utf-8")
            await installer.apply(change)

    with pytest.raises(SkillInstallError, match="changed during review"):
        asyncio.run(edit_again())
    assert notes.read_text(encoding="utf-8") == "Later edit"

    files = hash_files(root / "pdf")
    notes.write_text("Last edit", encoding="utf-8")
    with pytest.raises(SkillInstallError, match="changed during review"):
        asyncio.run(installer.remove("pdf", installer.record("pdf"), files))
    assert notes.read_text(encoding="utf-8") == "Last edit"


def test_a_commit_outside_the_default_branch_is_refused(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    with pytest.raises(SkillInstallError, match="not on the default branch"):
        _install(SkillInstaller(root, github.client()), catalog, ref="c" * 40)


def test_a_tag_resolves_after_a_missing_branch(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    github.refs["tags/v1"] = FIRST
    change = _install(SkillInstaller(root, github.client()), catalog, ref="v1")
    assert (change.record.ref, change.record.commit) == ("v1", FIRST)
    with pytest.raises(SkillInstallError, match="not found"):
        _install(SkillInstaller(root, github.client()), catalog, ref="v2")


@pytest.mark.parametrize("failing", ["set aside", "publish"])
def test_a_failed_update_keeps_the_previous_version(
    root: Path, catalog: SkillManager, github: _FakeGitHub, failing: str
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    before = _snapshot(root)
    github.push(_create_archive({"skills/pdf/SKILL.md": _skill_md("pdf", "New.")}))
    original = Path.rename

    def rename(path: Path, target: Path) -> Path:
        staged = ".staging" in path.parts
        if staged if failing == "publish" else not staged:
            if path.parent.name != ".previous":
                raise PermissionError(13, "In use")
        return original(path, target)

    with patch.object(Path, "rename", rename):
        with pytest.raises(SkillInstallError, match="In use"):
            _update(installer)
    assert _snapshot(root) == before
    assert _leftovers(root) == []


def test_an_interrupted_update_is_restored_by_the_next_change(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    before = _snapshot(root)
    (root / ".previous").mkdir()
    (root / "pdf").rename(root / ".previous" / "pdf")

    _install(installer, catalog, name="other")
    assert {k: v for k, v in _snapshot(root).items() if k.startswith("pdf")} == before


def test_settling_restores_an_interrupted_update_once(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    assert not asyncio.run(installer.settle())
    assert not root.exists()
    _install(installer, catalog)
    (root / ".previous").mkdir()
    (root / "pdf").rename(root / ".previous" / "pdf")

    assert asyncio.run(installer.settle())
    assert installer.record("pdf").commit == FIRST
    assert not asyncio.run(installer.settle())


def test_cancelling_a_download_changes_nothing(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    before = _snapshot(root)
    github.push(_create_archive({"skills/pdf/SKILL.md": _skill_md("pdf", "New.")}))

    async def cancel_during_download() -> None:
        task = asyncio.current_task()
        assert task is not None
        github.on_download = task.cancel  # type: ignore[assignment]
        async with installer.update("pdf") as change:
            assert change is not None
            await installer.apply(change)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancel_during_download())
    assert _snapshot(root) == before
    assert _leftovers(root) == []


def test_files_changed_during_the_review_are_not_installed(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    async def tamper() -> None:
        installer = SkillInstaller(root, github.client())
        async with installer.install(SOURCE, "pdf", None, catalog) as change:
            (change.stage / "tool").write_text("other", encoding="utf-8")
            await installer.apply(change)

    with pytest.raises(SkillInstallError, match="changed during review"):
        asyncio.run(tamper())
    assert not (root / "pdf").exists()


def test_remove_deletes_only_what_kerkov_installed(
    root: Path, catalog: SkillManager, github: _FakeGitHub
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    copied = root / "copied"
    copied.mkdir()
    (copied / "SKILL.md").write_bytes(_skill_md("copied"))
    renamed = root / "renamed"
    renamed.mkdir()
    (renamed / RECORD_NAME).write_bytes((root / "pdf" / RECORD_NAME).read_bytes())
    outside = root.parent / "outside"
    outside.mkdir()

    for name in ("copied", "renamed", "absent", "../outside", "..", ".", ".staging"):
        with pytest.raises(SkillInstallError, match="did not install"):
            installer.record(name)
        with pytest.raises(SkillInstallError, match="did not install"):
            asyncio.run(installer.remove(name, installer.record("pdf"), {}))

    files = hash_files(root / "pdf")
    asyncio.run(installer.remove("pdf", installer.record("pdf"), files))
    assert not (root / "pdf").exists()
    assert copied.is_dir() and renamed.is_dir() and outside.is_dir()


@pytest.mark.parametrize(
    "change",
    [{"url": "https://evil.test/a/b"}, {"commit": "main"}, {"version": 2}],
)
def test_an_invalid_record_does_not_count_as_installed(
    root: Path, catalog: SkillManager, github: _FakeGitHub, change: dict
) -> None:
    installer = SkillInstaller(root, github.client())
    _install(installer, catalog)
    path = root / "pdf" / RECORD_NAME
    data = {**json.loads(path.read_text(encoding="utf-8")), **change}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SkillInstallError, match="did not install"):
        installer.record("pdf")
