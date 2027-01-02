"""Community fix imports verify provenance and keep review local."""

import asyncio
import hashlib
import io
import json
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from jinja2.nativetypes import NativeEnvironment

from kerkov.core.compliance.community_fixes import (
    CommunityFixStore,
    community_fix_catalog,
    verify_community_fix,
)


def _create_mock_role_archive(*paths: str) -> bytes:
    artifact = io.BytesIO()
    with tarfile.open(fileobj=artifact, mode="w:gz") as bundle:
        for path in paths:
            data = b"[]\n"
            info = tarfile.TarInfo(f"release/{path}")
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return artifact.getvalue()


def _create_mock_devsec_archive() -> bytes:
    return _create_mock_role_archive(
        "roles/os_hardening/tasks/main.yml",
        "roles/ssh_hardening/tasks/main.yml",
        "roles/nginx_hardening/tasks/main.yml",
    )


def _import_role(store: CommunityFixStore, fix_id: str) -> str:
    source = next(item for item in community_fix_catalog() if item["id"] == fix_id)
    archive = (
        _create_mock_devsec_archive()
        if source["publisher"] == "DevSec"
        else _create_mock_role_archive("tasks/main.yaml", "defaults/main.yml")
    )
    with patch(
        "kerkov.core.compliance.community_fixes.GitHubProfiles.download",
        new=AsyncMock(return_value=archive),
    ):
        asyncio.run(store.import_fix(fix_id))
    return source["profile_url"]


@pytest.fixture
def store() -> Iterator[CommunityFixStore]:
    # The vendored role paths can exceed MAX_PATH under pytest's worker directories.
    with tempfile.TemporaryDirectory() as directory:
        yield CommunityFixStore(Path(directory))


@pytest.mark.parametrize(
    "fix_id,family,playbook",
    [
        ("cis-server-l1-rhel9", "CIS", "rhel9-playbook-cis_server_l1.yml"),
        ("cis-server-l1-rhel10", "CIS", "rhel10-playbook-cis_server_l1.yml"),
        ("stig-rhel9", "DISA STIG", "rhel9-playbook-stig.yml"),
        ("stig-rhel10", "DISA STIG", "rhel10-playbook-stig.yml"),
        (
            "cis-level1-server-ubuntu2404",
            "CIS",
            "ubuntu2404-playbook-cis_level1_server.yml",
        ),
        ("stig-ubuntu2404", "DISA STIG", "ubuntu2404-playbook-stig.yml"),
        ("pci-dss-rhel10", "PCI DSS", "rhel10-playbook-pci-dss.yml"),
    ],
)
def test_catalog_review_uses_matching_profile_playbook(store, fix_id, family, playbook):
    source = next(item for item in community_fix_catalog() if item["id"] == fix_id)
    assert source["profile_id"] == f"{fix_id}-ssg-latest"
    assert source["version"] == "latest" and source["revision"] == ""
    assert source["family"] == family
    assert source["publisher"] == "ComplianceAsCode"
    with patch(
        "kerkov.core.compliance.community_fixes.prepare_scap_playbook"
    ) as prepare:
        asyncio.run(store.import_fix(fix_id))
    _, preset = prepare.await_args.args
    assert preset.playbook == playbook
    assert preset.id == source["profile_id"]
    with pytest.raises(ValueError, match="matching"):
        store.resolve_role(fix_id, "")


def test_import_one_devsec_role_exposes_all_pinned_roles_and_checks_bundle(store):
    archive = _create_mock_devsec_archive()
    source = next(
        item for item in community_fix_catalog() if item["id"] == "os_hardening"
    )
    with patch(
        "kerkov.core.compliance.community_fixes.GitHubProfiles.download",
        new=AsyncMock(return_value=archive),
    ) as download:
        assert store.list() == []
        assert set(asyncio.run(store.import_fix("os_hardening"))) == {
            "os_hardening",
            "ssh_hardening",
            "nginx_hardening",
        }
        download.assert_awaited_once_with(
            {"url": source["url"], "commit": source["revision"]}
        )
        assert "nginx_hardening" in asyncio.run(store.import_fix("nginx_hardening"))
        assert download.await_count == 1
        reviewed = store.review("ssh_hardening")
        tasks = json.loads(reviewed["preview"])[0]["tasks"]
        assert tasks == [
            {"ansible.builtin.include_role": {"name": "devsec.hardening.ssh_hardening"}}
        ]
        assert reviewed["scope"] == "Whole role"
        role_tasks = Path(reviewed["role_tasks"])
        role_tasks.write_bytes(b"changed")
        with pytest.raises(ValueError, match="bundle changed"):
            store.review("ssh_hardening")
        asyncio.run(store.import_fix("ssh_hardening"))
        assert download.await_count == 2
        assert store.review("ssh_hardening")["role_tasks"] != str(role_tasks)


def test_rhel9_stig_requires_review_of_the_check_mode_update(store):
    url = _import_role(store, "rhel9-stig")
    destination = store.projects_root / "reviewed"
    role = store.resolve_role("rhel9-stig", url, destination=destination)
    assert role["version"] == "2.9.1"
    assert role["revision"] == "d01963d8216a156078a9dbcec7220b60d9eb955a"
    assert "USBGuard" in role["note"]
    verify_community_fix(destination, role)
    previous = {
        **role,
        "version": "2.9.0",
        "revision": "232e71b6bcf249c8c1151ba81ea7cce54ff43eec",
    }
    with pytest.raises(ValueError, match="metadata changed"):
        verify_community_fix(destination, previous)
    wrapper = destination / "remediation.yml"
    wrapper.write_bytes(b"[]")
    with pytest.raises(ValueError, match="bundle changed"):
        verify_community_fix(destination, role)
    role["wrapper_sha256"] = hashlib.sha256(wrapper.read_bytes()).hexdigest()
    verify_community_fix(destination, role)
    wrapper.write_bytes(b"changed")
    with pytest.raises(ValueError, match="wrapper changed"):
        verify_community_fix(destination, role)


def test_only_rhel9_stig_activates_the_existing_ssh_service_at_runtime(store):
    for fix_id in ("rhel8-stig", "ubuntu24-stig", "os_hardening", "rhel9-stig"):
        _import_role(store, fix_id)
        reviewed = store.review(fix_id)
        play = json.loads(reviewed["preview"])[0]
        assert ("RHEL-09-213105" in reviewed["note"]) is (fix_id == "rhel9-stig")
        if fix_id != "rhel9-stig":
            assert "module_defaults" not in play
            continue
        assert "firewall zone" in reviewed["note"]
        assert (
            "PrivateUsers=yes" in reviewed["note"] and "irqbalance" in reviewed["note"]
        )
        defaults = play["module_defaults"]
        assert set(defaults) == {"ansible.posix.firewalld"}
        options = defaults["ansible.posix.firewalld"]
        assert set(options) == {"immediate"}
        immediate = NativeEnvironment().from_string(options["immediate"])
        assert immediate.render(item="ssh") is True
        assert immediate.render() is False
        for item in ("ens3", "https", "2222/tcp"):
            assert immediate.render(item=item) is False


def test_reimport_refreshes_a_stale_generated_playbook_for_the_same_commit(store):
    fix_id = "rhel9-stig"
    with patch(
        "kerkov.core.compliance.community_fixes._role_playbook", return_value="[]\n"
    ):
        url = _import_role(store, fix_id)
        previous = store.review(fix_id)
    with pytest.raises(ValueError, match="playbook changed"):
        store.review(fix_id)
    _import_role(store, fix_id)
    current = store.resolve_role(fix_id, url)
    assert current["revision"] == previous["revision"]
    assert current["bundle_sha256"] != previous["bundle_sha256"]
    with pytest.raises(ValueError, match="changed since preview"):
        store.resolve_role(fix_id, url, expected_sha256=previous["bundle_sha256"])


def test_curated_id_required_before_network_or_file_changes(tmp_path):
    store = CommunityFixStore(tmp_path)
    with patch(
        "kerkov.core.compliance.community_fixes.GitHubProfiles.download",
        new=AsyncMock(),
    ) as download:
        with pytest.raises(ValueError, match="community library"):
            asyncio.run(store.import_fix("https://github.com/unreviewed/project"))
        download.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "fix_id, role, main",
    [
        (
            "ssh_hardening",
            "devsec.hardening.ssh_hardening",
            "collections/ansible_collections/devsec/hardening/roles/ssh_hardening/tasks/main.yml",
        ),
        ("rhel9-stig", "lockdown_stig", "roles/lockdown_stig/tasks/main.yaml"),
    ],
)
def test_role_snapshot_keeps_reviewed_playbook_and_lookup_layout(
    store, fix_id, role, main
):
    url = _import_role(store, fix_id)
    review = store.review(fix_id)
    destination = store.projects_root / "community"
    fix = store.resolve_role(
        fix_id, url, destination=destination, expected_sha256=review["bundle_sha256"]
    )
    assert fix["playbook"] == str(destination / f"{fix_id}.yml")
    assert fix["role_tasks"] == str(destination / main)
    assert fix["role"] == role
    for key in ("url", "version", "revision", "bundle_sha256", "playbook_sha256"):
        assert fix[key] == review[key]
    assert json.loads(Path(fix["playbook"]).read_text())[0]["tasks"] == [
        {"ansible.builtin.include_role": {"name": role}}
    ]
    Path(review["role_tasks"]).unlink()
    verify_community_fix(destination, fix)
    with pytest.raises(ValueError, match="bundle changed"):
        store.resolve_role(fix_id, url)


def test_role_resolution_rejects_nonmatching_or_unavailable_source(store):
    url = _import_role(store, "os_hardening")
    with pytest.raises(ValueError, match="matching"):
        store.resolve_role("ssh_hardening", url)
    with pytest.raises(ValueError, match="whole-role"):
        store.resolve_role("pci-dss-rhel9", "")
    with pytest.raises(ValueError, match="Import"):
        store.resolve_role(
            "rhel9-stig",
            "https://github.com/mitre/redhat-enterprise-linux-9-stig-baseline",
        )
    with pytest.raises(ValueError, match="changed since preview"):
        store.resolve_role("os_hardening", url, expected_sha256="0" * 64)
    receipt = next(store.root.glob("*/ready.json"))
    data = json.loads(receipt.read_text())
    receipt.write_text(json.dumps({**data, "commit": "0" * 40}))
    with pytest.raises(ValueError, match="receipt"):
        store.resolve_role("os_hardening", url)


def test_modified_cached_role_is_not_published_for_execution(store):
    url = _import_role(store, "rhel9-stig")
    role = store.resolve_role("rhel9-stig", url)
    source = Path(role["bundle_root"])
    (source / "roles/lockdown_stig/defaults/main.yml").write_text("changed")
    destination = store.projects_root / "community"
    with pytest.raises(ValueError, match="bundle changed"):
        store.resolve_role("rhel9-stig", url, destination=destination)
    assert not destination.exists()


def test_only_separately_verified_collection_namespaces_are_outside_role_digest(store):
    url = _import_role(store, "os_hardening")
    destination = store.projects_root / "community"
    fix = store.resolve_role("os_hardening", url, destination=destination)
    collections = destination / "collections/ansible_collections"
    for name in ("ansible/posix", "community/general"):
        (collections / name).mkdir(parents=True)
        (collections / name / "MANIFEST.json").write_text("{}")
    verify_community_fix(destination, fix)
    (collections / "devsec/hardening/extra.yml").write_text("[]")
    with pytest.raises(ValueError, match="bundle changed"):
        verify_community_fix(destination, fix)


@pytest.mark.parametrize("change", ["remove", "edit", "add", "replace", "symlink"])
def test_staged_role_tree_is_verified_before_execution(store, change):
    url = _import_role(store, "rhel9-stig")
    destination = store.projects_root / "community"
    fix = store.resolve_role("rhel9-stig", url, destination=destination)
    tasks = Path(fix["role_tasks"])
    if change == "remove":
        tasks.unlink()
    elif change == "edit":
        (destination / "roles/lockdown_stig/defaults/main.yml").write_text("changed")
    elif change == "add":
        (destination / "artifacts").mkdir()
        (destination / "artifacts/extra.yml").write_text("[]")
    elif change == "replace":
        Path(fix["playbook"]).write_text("[]")
    else:
        tasks.unlink()
        try:
            tasks.symlink_to(Path(store.review("rhel9-stig")["role_tasks"]))
        except OSError:
            pytest.skip("Creating symlinks is unavailable")
    with pytest.raises(ValueError, match="bundle changed|symlinks"):
        verify_community_fix(destination, fix)


def test_role_verification_reconstructs_release_and_bundle_paths(store):
    url = _import_role(store, "rhel9-stig")
    destination = store.projects_root / "community"
    fix = store.resolve_role("rhel9-stig", url, destination=destination)
    for field in (
        "revision",
        "version",
        "url",
        "role",
        "playbook",
        "role_tasks",
        "playbook_sha256",
    ):
        with pytest.raises(ValueError, match="metadata changed"):
            verify_community_fix(destination, {**fix, field: "changed"})
    with pytest.raises(ValueError, match="new run-local"):
        store.resolve_role("rhel9-stig", url, destination=destination)
    verify_community_fix(destination, fix)
