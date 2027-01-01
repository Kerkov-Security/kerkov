"""Present OpenSCAP exclusions separately without changing saved evidence."""

from typing import Any


def display_counts(report: dict[str, Any]) -> dict[str, int]:
    counts = report.get("counts")
    if not isinstance(counts, dict):
        return {}
    xccdf = report.get("xccdf_counts")
    if not isinstance(xccdf, dict):
        return counts
    outside = xccdf.get("notselected", 0)
    inapplicable = xccdf.get("notapplicable", 0)
    # XCCDF can count multiple instances of one control. Split only when
    # the two exclusions account for exactly the skipped controls.
    if any(
        type(value) is not int or value < 0 for value in (outside, inapplicable)
    ) or outside + inapplicable != counts.get("skipped"):
        return counts
    result = counts.copy()
    del result["skipped"]
    if inapplicable:
        result["not applicable"] = inapplicable
    if outside:
        result["outside this profile"] = outside
    return result
