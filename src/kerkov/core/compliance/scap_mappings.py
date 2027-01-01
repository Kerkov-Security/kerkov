"""Build pinned, explicitly partial profiles from shared SCAP rule metadata."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Any, Literal

from lxml import etree  # type: ignore[import-untyped]

from kerkov.core.compliance.openscap import (
    XCCDF_NAMESPACES,
    ScapProfileUnavailable,
    datastream_benchmark,
)

_X = f"{{{XCCDF_NAMESPACES[0]}}}"
_BASE = "cis_level2_server"
_PCI = "https://docs-prv.pcisecuritystandards.org/PCI%20DSS/Standard/PCI-DSS-v4_0.pdf"
_SRG = "https://www.cyber.mil/stigs/downloads/?_dl_facet_stigs=operating-systems%2Cgeneral-purpose-os"


@dataclass(frozen=True)
class ControlMapping:
    target: str
    target_sha256: str
    reference: str
    reference_sha256: str
    profile: Literal["stig", "pci-dss"]
    count: int
    playbook_sha256: str
    rules_sha256: str

    def verify_rule_ids(self, rules: set[str]) -> None:
        """Require the exact rule set even when a scanner silently skips selectors."""
        digest = hashlib.sha256("\n".join(sorted(rules)).encode()).hexdigest()
        if not rules or len(rules) != self.count or digest != self.rules_sha256:
            raise ValueError(
                f"Mapped SCAP coverage differs from the {self.count} reviewed rules "
                f"({len(rules)} selected). Check the scanner and datastream before applying fixes."
            )

    @property
    def sources(self) -> dict[str, str]:
        return {
            f"ssg-{self.target}-ds.xml": self.target_sha256,
            f"ssg-{self.reference}-ds.xml": self.reference_sha256,
        }

    @property
    def profile_id(self) -> str:
        return f"xccdf_org.kerkov_profile_{self.profile.replace('-', '_')}_mapped"

    @property
    def description(self) -> str:
        source = {
            "ubuntu2204": "Ubuntu 22.04 STIG",
            "ubuntu2404": "Ubuntu 24.04 STIG",
            "rhel10": "RHEL 10 PCI DSS v4.0.1",
        }[self.reference]
        return (
            f"Partial coverage. {self.count} local rules share IDs, references and "
            f"check values with the {source} profile. Only target OS fixes are used."
        )


@dataclass
class _Selection:
    rules: dict[str, Any]
    refinements: dict[str, str]
    values: dict[str, str]


def _selection(benchmark: Any, profile: str) -> _Selection:
    prefix = "xccdf_org.ssgproject.content_profile_"
    item = benchmark.find(f"{_X}Profile[@id='{prefix}{profile}']")
    if item is None or item.get("extends"):
        raise ScapProfileUnavailable(
            "The mapped SCAP profile requires a resolved source profile"
        )
    selected = {
        e.get("idref"): e.get("selected") in {"true", "1"}
        for e in item.findall(_X + "select")
    }
    rules = {}
    for rule in benchmark.iter(_X + "Rule"):
        key = rule.get("id")
        if rule.get("selected") not in {"false", "0"}:
            raise ValueError("Mapped SCAP rules must be opt-in")
        if selected.get(key) and all(
            selected.get(group.get("id"), group.get("selected") not in {"false", "0"})
            for group in rule.iterancestors(_X + "Group")
        ):
            rules[key] = rule
    refinements = {
        e.get("idref"): e.get("selector") for e in item.findall(_X + "refine-value")
    }
    values = {}
    for value in benchmark.iter(_X + "Value"):
        key = value.get("id")
        for choice in value.findall(_X + "value"):
            if (
                choice.get("selector") == refinements.get(key)
                and choice.text is not None
            ):
                values[key] = choice.text
    return _Selection(rules, refinements, values)


def _references(rule: Any, profile: str) -> set[str]:
    href, pattern = (
        (_SRG, r"SRG-OS-[0-9]+-GPOS-[0-9]+")
        if profile == "stig"
        else (_PCI, r"[0-9]+(?:\.[0-9]+)+")
    )
    return {
        ref.text
        for ref in rule.findall(_X + "reference")
        if ref.get("href") == href and re.fullmatch(pattern, ref.text or "")
    }


def _exports(rule: Any) -> set[str]:
    return {e.get("value-id") for e in rule.iter(_X + "check-export")}


def _shared_rules(target: _Selection, reference: _Selection, profile: str) -> set[str]:
    matched = set()
    for key in target.rules.keys() & reference.rules.keys():
        local, other = target.rules[key], reference.rules[key]
        if not _references(local, profile) & _references(other, profile):
            continue
        values = _exports(local)
        if values == _exports(other) and all(
            name in target.values and target.values[name] == reference.values.get(name)
            for name in values
        ):
            matched.add(key)
    # Do not activate a prerequisite simply because a mapped rule needs it.
    while True:
        incomplete = {
            key
            for key in matched
            if any(
                matched.isdisjoint(req.get("idref", "").split())
                for req in target.rules[key].findall(_X + "requires")
            )
        }
        if not incomplete:
            return matched
        matched -= incomplete


def bind_mapping(
    template: ControlMapping, target: bytes, reference: bytes, playbook_sha256: str
) -> tuple[ControlMapping, bytes]:
    """Recompute the intersection from two products in one verified release."""
    local = _selection(datastream_benchmark(target), _BASE)
    other = _selection(datastream_benchmark(reference), template.profile)
    matched = _shared_rules(local, other, template.profile)
    if not matched:
        raise ScapProfileUnavailable("No shared controls in this SCAP release")
    mapping = replace(
        template,
        target_sha256=hashlib.sha256(target).hexdigest(),
        reference_sha256=hashlib.sha256(reference).hexdigest(),
        count=len(matched),
        rules_sha256=hashlib.sha256("\n".join(sorted(matched)).encode()).hexdigest(),
        playbook_sha256=playbook_sha256,
    )
    return mapping, _insert_profile(mapping, local, matched, target)


def mapped_datastream(
    mapping: ControlMapping, target: bytes, reference: bytes
) -> bytes:
    """Verify a previously reviewed mapping before rebuilding its datastream."""
    if (
        hashlib.sha256(target).hexdigest() != mapping.target_sha256
        or hashlib.sha256(reference).hexdigest() != mapping.reference_sha256
    ):
        raise ValueError("SCAP mapping sources do not match the reviewed SHA-256")
    local = _selection(datastream_benchmark(target), _BASE)
    other = _selection(datastream_benchmark(reference), mapping.profile)
    matched = _shared_rules(local, other, mapping.profile)
    mapping.verify_rule_ids(matched)
    return _insert_profile(mapping, local, matched, target)


def _insert_profile(
    mapping: ControlMapping, local: _Selection, matched: set[str], target: bytes
) -> bytes:
    profile = etree.Element(
        _X + "Profile", id=mapping.profile_id, nsmap={"xccdf-1.2": XCCDF_NAMESPACES[0]}
    )
    name = "STIG" if mapping.profile == "stig" else "PCI DSS"
    etree.SubElement(profile, _X + "title").text = f"{name} mapped (partial)"
    etree.SubElement(profile, _X + "description").text = mapping.description
    for key in sorted(matched):
        etree.SubElement(profile, _X + "select", idref=key, selected="true")
    for key, selector in sorted(local.refinements.items()):
        etree.SubElement(profile, _X + "refine-value", idref=key, selector=selector)
    # The release is resolved. Preserve every original byte, including OVAL and CPE.
    end = b"</xccdf-1.2:Profile>"
    head, sep, tail = target.partition(end)
    if not sep:
        raise ValueError("No profile insertion point in the target SCAP content")
    # OpenSCAP 1.3.7 skips alternating empty select elements without whitespace.
    fragment: bytes = etree.tostring(profile, encoding="UTF-8", pretty_print=True)
    return head + sep + b"\n" + fragment + tail
