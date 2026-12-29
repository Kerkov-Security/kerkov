"""Parse and validate CVSS v3.1 and v4.0 vector strings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Mapping, Optional, cast

CvssVersion = Literal["3.1", "4.0"]

# Metric values in specification order, which is also the order v4.0 requires.
_V31_BASE: Mapping[str, tuple[str, ...]] = {
    "AV": ("N", "A", "L", "P"),
    "AC": ("L", "H"),
    "PR": ("N", "L", "H"),
    "UI": ("N", "R"),
    "S": ("U", "C"),
    "C": ("H", "L", "N"),
    "I": ("H", "L", "N"),
    "A": ("H", "L", "N"),
}
_V31_OPTIONAL: Mapping[str, tuple[str, ...]] = {
    "E": ("X", "H", "F", "P", "U"),
    "RL": ("X", "U", "W", "T", "O"),
    "RC": ("X", "C", "R", "U"),
    "CR": ("X", "H", "M", "L"),
    "IR": ("X", "H", "M", "L"),
    "AR": ("X", "H", "M", "L"),
    "MAV": ("X", "N", "A", "L", "P"),
    "MAC": ("X", "L", "H"),
    "MPR": ("X", "N", "L", "H"),
    "MUI": ("X", "N", "R"),
    "MS": ("X", "U", "C"),
    "MC": ("X", "H", "L", "N"),
    "MI": ("X", "H", "L", "N"),
    "MA": ("X", "H", "L", "N"),
}
_V40_BASE: Mapping[str, tuple[str, ...]] = {
    "AV": ("N", "A", "L", "P"),
    "AC": ("L", "H"),
    "AT": ("N", "P"),
    "PR": ("N", "L", "H"),
    "UI": ("N", "P", "A"),
    "VC": ("H", "L", "N"),
    "VI": ("H", "L", "N"),
    "VA": ("H", "L", "N"),
    "SC": ("H", "L", "N"),
    "SI": ("H", "L", "N"),
    "SA": ("H", "L", "N"),
}
_V40_OPTIONAL: Mapping[str, tuple[str, ...]] = {
    "E": ("X", "A", "P", "U"),
    "CR": ("X", "H", "M", "L"),
    "IR": ("X", "H", "M", "L"),
    "AR": ("X", "H", "M", "L"),
    "MAV": ("X", "N", "A", "L", "P"),
    "MAC": ("X", "L", "H"),
    "MAT": ("X", "N", "P"),
    "MPR": ("X", "N", "L", "H"),
    "MUI": ("X", "N", "P", "A"),
    "MVC": ("X", "H", "L", "N"),
    "MVI": ("X", "H", "L", "N"),
    "MVA": ("X", "H", "L", "N"),
    "MSC": ("X", "H", "L", "N"),
    "MSI": ("X", "S", "H", "L", "N"),
    "MSA": ("X", "S", "H", "L", "N"),
    "S": ("X", "N", "P"),
    "AU": ("X", "N", "Y"),
    "R": ("X", "A", "U", "I"),
    "V": ("X", "D", "C"),
    "RE": ("X", "L", "M", "H"),
    "U": ("X", "Clear", "Green", "Amber", "Red"),
}
_METRICS = {
    "3.1": (_V31_BASE, _V31_OPTIONAL),
    "4.0": (_V40_BASE, _V40_OPTIONAL),
}


class CvssVectorError(ValueError):
    """A vector string the specification does not allow."""


@dataclass(frozen=True)
class CvssVector:
    """A valid vector: its metrics as given, in specification order."""

    version: CvssVersion
    metrics: Mapping[str, str]

    def __str__(self) -> str:
        return _format(self.version, self.metrics)

    @property
    def defined_optional(self) -> tuple[str, ...]:
        """The metrics beyond the base group that have a value other than X."""
        base, _ = _METRICS[self.version]
        return tuple(
            name
            for name, value in self.metrics.items()
            if name not in base and value != "X"
        )


def parse_vector(text: str, version: Optional[CvssVersion] = None) -> CvssVector:
    """Parse a vector; `version` stands in for a missing `CVSS:` prefix."""
    first, _, rest = text.strip().partition("/")
    if first.startswith("CVSS:"):
        found = first.removeprefix("CVSS:")
        if found not in _METRICS:
            raise CvssVectorError(f"unsupported CVSS version '{found}': use 3.1 or 4.0")
        if version is not None and version != found:
            raise CvssVectorError(f"the vector is CVSS {found}, not {version}")
        version = cast(CvssVersion, found)
    elif version is None:
        raise CvssVectorError(
            "the vector must start with 'CVSS:3.1/' or 'CVSS:4.0/', or `version` "
            "must be set"
        )
    else:
        rest = text.strip()
    return CvssVector(version, _parse_metrics(rest, version))


def _parse_metrics(text: str, version: CvssVersion) -> dict[str, str]:
    base, optional = _METRICS[version]
    allowed = {**base, **optional}
    found: dict[str, str] = {}
    for part in text.split("/"):
        name, colon, value = part.partition(":")
        if not colon:
            raise CvssVectorError(f"'{part}' is not a METRIC:VALUE pair")
        if name not in allowed:
            raise CvssVectorError(f"'{name}' is not a CVSS v{version} metric")
        if value not in allowed[name]:
            raise CvssVectorError(
                f"'{value}' is not a value of {name}: use {', '.join(allowed[name])}"
            )
        if name in found:
            raise CvssVectorError(f"{name} is given more than once")
        found[name] = value
    missing = [name for name in base if name not in found]
    if missing:
        raise CvssVectorError(f"missing base metrics: {', '.join(missing)}")
    ordered = {name: found[name] for name in allowed if name in found}
    if version == "4.0" and list(ordered) != list(found):
        raise CvssVectorError(
            "CVSS v4.0 fixes the order of metrics: use "
            f"'{_format(version, ordered)}'"
        )
    return ordered


def _format(version: str, metrics: Mapping[str, str]) -> str:
    return f"CVSS:{version}/" + "/".join(f"{k}:{v}" for k, v in metrics.items())
