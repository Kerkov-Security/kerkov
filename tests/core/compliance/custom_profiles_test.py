"""Checks for the no-code profile store and deterministic recommendations."""

import pytest
import yaml

from kerkov.core.compliance.custom_profiles import (
    Check,
    CustomProfile,
    CustomProfileRef,
    CustomProfileStore,
)
from kerkov.core.compliance.profile_bundle import inspect_profile_bundle


def test_saved_revisions_compile_to_an_assessment(tmp_path):
    store = CustomProfileStore(tmp_path)
    draft = CustomProfile(
        name="Web host 🔒",
        checks=[
            Check(kind="file_exists", target="/etc/ssh"),
            Check(kind="file_mode", target="/tmp", expected="1777"),
            Check(kind="package_absent", target="telnet"),
        ],
    )
    entry = store.save(draft, None)
    ref = CustomProfileRef(id=entry["id"], revision=entry["revision"])
    assert store.list() == [entry]
    output = tmp_path / "profile"
    output.mkdir()
    store.get(ref).render(ref.id, output)
    metadata, dependencies = inspect_profile_bundle(output)
    assert metadata["title"] == draft.name
    assert dependencies == []
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    assert (
        yaml.load((output / "inspec.yml").read_text(encoding="utf-8"), Loader=loader)[
            "title"
        ]
        == draft.name
    )
    checks = (output / "controls/checks.rb").read_text(encoding="utf-8")
    assert "its('mode') { should cmp '01777' }" in checks
    assert "describe file('/etc/ssh') do\n    it { should exist }" in checks
    assert "describe package('telnet')" in checks
    revised = store.save(draft.model_copy(update={"name": "Updated checks"}), ref)
    assert revised["id"] == ref.id
    assert revised["revision"] != ref.revision
    with pytest.raises(ValueError, match="profile changed"):
        store.get(ref)
    with pytest.raises(ValueError, match="profile changed"):
        store.save(draft, ref)


@pytest.mark.parametrize("target", ["/tmp/#{code}", "/tmp/a'\\nend", "relative-file"])
def test_rejects_targets_outside_supported_check_syntax(target):
    with pytest.raises(ValueError, match="absolute Linux file path"):
        Check(kind="file_exists", target=target)


@pytest.mark.parametrize(
    "char", ["\x00", "\x7f", "\x81", "\u2028", "\ufdd0", "\ufffe", "\U0010ffff"]
)
def test_rejects_nonprintable_profile_names(char):
    with pytest.raises(ValueError, match="printable profile name"):
        CustomProfile(
            name=f"Profile {char} name",
            checks=[Check(kind="file_exists", target="/tmp")],
        )
