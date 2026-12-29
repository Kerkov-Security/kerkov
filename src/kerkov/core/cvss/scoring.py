"""CVSS v3.1 base scores and v4.0 scores, computed from a parsed vector.

v3.1 follows section 7.1 and the `Roundup` of Appendix A in its specification; v4.0
follows section 8.2 of its own.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Mapping, Optional

from kerkov.core.cvss.macrovectors import MACROVECTOR_SCORES
from kerkov.core.cvss.vector import CvssVector

_SEVERITY_FLOORS = ((9.0, "Critical"), (7.0, "High"), (4.0, "Medium"), (0.1, "Low"))


@dataclass(frozen=True)
class CvssScore:
    value: float

    @property
    def severity(self) -> str:
        """The qualitative rating, which v3.1 and v4.0 define alike."""
        return next(
            (name for floor, name in _SEVERITY_FLOORS if self.value >= floor), "None"
        )


def base_score(vector: CvssVector) -> CvssScore:
    """Score the base metrics alone."""
    if vector.version == "3.1":
        return CvssScore(_v31_base(vector.metrics))
    optional = vector.defined_optional
    return CvssScore(
        _v40_score({k: v for k, v in vector.metrics.items() if k not in optional})
    )


def full_score(vector: CvssVector) -> CvssScore:
    """Score a v4.0 vector with its threat and environmental metrics applied."""
    if vector.version != "4.0":
        raise ValueError("only v4.0 combines every metric group in one score")
    return CvssScore(_v40_score(vector.metrics))


def nomenclature(vector: CvssVector) -> str:
    """The v4.0 name for the metric groups a score used, such as `CVSS-BT`."""
    used = set(vector.defined_optional)
    threat = "T" if "E" in used else ""
    environmental = "E" if used - {"E"} - _V40_SUPPLEMENTAL else ""
    return f"CVSS-B{threat}{environmental}"


_V31_WEIGHTS: Mapping[str, Mapping[str, float]] = {
    "AV": {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2},
    "AC": {"L": 0.77, "H": 0.44},
    "UI": {"N": 0.85, "R": 0.62},
    "C": {"H": 0.56, "L": 0.22, "N": 0.0},
    "I": {"H": 0.56, "L": 0.22, "N": 0.0},
    "A": {"H": 0.56, "L": 0.22, "N": 0.0},
}
_V31_PRIVILEGES = {
    "U": {"N": 0.85, "L": 0.62, "H": 0.27},
    "C": {"N": 0.85, "L": 0.68, "H": 0.5},
}


def _v31_base(metrics: Mapping[str, str]) -> float:
    weight = {name: table[metrics[name]] for name, table in _V31_WEIGHTS.items()}
    changed = metrics["S"] == "C"
    lost = 1 - (1 - weight["C"]) * (1 - weight["I"]) * (1 - weight["A"])
    if changed:
        impact = 7.52 * (lost - 0.029) - 3.25 * (lost - 0.02) ** 15
    else:
        impact = 6.42 * lost
    if impact <= 0:
        return 0.0
    exploitability = (
        8.22
        * weight["AV"]
        * weight["AC"]
        * _V31_PRIVILEGES[metrics["S"]][metrics["PR"]]
        * weight["UI"]
    )
    total = (1.08 if changed else 1.0) * (impact + exploitability)
    return _v31_roundup(min(total, 10))


def _v31_roundup(value: float) -> float:
    """Round up to one decimal, ignoring floating-point noise below 0.00001."""
    scaled = round(value * 100_000)
    if scaled % 10_000 == 0:
        return scaled / 100_000
    return (scaled // 10_000 + 1) / 10


_V40_SUPPLEMENTAL = frozenset({"S", "AU", "R", "V", "RE", "U"})
# What an undefined metric counts as: the worst case.
_V40_DEFAULTS = {"E": "A", "CR": "H", "IR": "H", "AR": "H"}
# Each metric's values from most to least severe.
_V40_ORDER = {
    "AV": "NALP",
    "PR": "NLH",
    "UI": "NPA",
    "AC": "LH",
    "AT": "NP",
    "VC": "HLN",
    "VI": "HLN",
    "VA": "HLN",
    "SC": "SHLN",
    "SI": "SHLN",
    "SA": "SHLN",
    "CR": "HML",
    "IR": "HML",
    "AR": "HML",
}


@dataclass(frozen=True)
class _Level:
    """One level of an equivalence set: its highest severity vectors and depth."""

    depth: int
    highest: tuple[str, ...]


# EQ3 and EQ6 depend on each other, so their levels are scored as a pair.
_EQ1 = {
    0: _Level(1, ("AV:N/PR:N/UI:N",)),
    1: _Level(4, ("AV:A/PR:N/UI:N", "AV:N/PR:L/UI:N", "AV:N/PR:N/UI:P")),
    2: _Level(5, ("AV:P/PR:N/UI:N", "AV:A/PR:L/UI:P")),
}
_EQ2 = {
    0: _Level(1, ("AC:L/AT:N",)),
    1: _Level(2, ("AC:H/AT:N", "AC:L/AT:P")),
}
_EQ3_EQ6 = {
    (0, 0): _Level(7, ("VC:H/VI:H/VA:H/CR:H/IR:H/AR:H",)),
    (0, 1): _Level(
        6, ("VC:H/VI:H/VA:L/CR:M/IR:M/AR:H", "VC:H/VI:H/VA:H/CR:M/IR:M/AR:M")
    ),
    (1, 0): _Level(
        8, ("VC:L/VI:H/VA:H/CR:H/IR:H/AR:H", "VC:H/VI:L/VA:H/CR:H/IR:H/AR:H")
    ),
    (1, 1): _Level(
        8,
        (
            "VC:L/VI:H/VA:L/CR:H/IR:M/AR:H",
            "VC:L/VI:H/VA:H/CR:H/IR:M/AR:M",
            "VC:H/VI:L/VA:H/CR:M/IR:H/AR:M",
            "VC:H/VI:L/VA:L/CR:M/IR:H/AR:H",
            "VC:L/VI:L/VA:H/CR:H/IR:H/AR:M",
        ),
    ),
    (2, 1): _Level(10, ("VC:L/VI:L/VA:L/CR:H/IR:H/AR:H",)),
}
_EQ4 = {
    0: _Level(6, ("SC:H/SI:S/SA:S",)),
    1: _Level(5, ("SC:H/SI:H/SA:H",)),
    2: _Level(4, ("SC:L/SI:L/SA:L",)),
}


def _v40_score(metrics: Mapping[str, str]) -> float:
    values = _v40_effective(metrics)
    if all(values[name] == "N" for name in ("VC", "VI", "VA", "SC", "SI", "SA")):
        return 0.0
    eq1, eq2, eq3, eq4, eq5, eq6 = levels = _v40_levels(values)
    score = _tenths(*levels)
    assert score is not None

    next_eq3_eq6 = [_tenths(eq1, eq2, eq3 + 1, eq4, eq5, eq6)]
    if eq6 == 0:
        next_eq3_eq6.append(_tenths(eq1, eq2, eq3, eq4, eq5, 1))
    # EQ5 has one vector per level, so it adds a drop of zero to the mean.
    drops = [
        _drop(score, _tenths(eq1 + 1, eq2, eq3, eq4, eq5, eq6), _EQ1[eq1], values),
        _drop(score, _tenths(eq1, eq2 + 1, eq3, eq4, eq5, eq6), _EQ2[eq2], values),
        _drop(
            score,
            max((s for s in next_eq3_eq6 if s is not None), default=None),
            _EQ3_EQ6[eq3, eq6],
            values,
        ),
        _drop(score, _tenths(eq1, eq2, eq3, eq4 + 1, eq5, eq6), _EQ4[eq4], values),
        None if _tenths(eq1, eq2, eq3, eq4, eq5 + 1, eq6) is None else Fraction(0),
    ]
    known = [drop for drop in drops if drop is not None]
    mean = sum(known, Fraction(0)) / len(known) if known else Fraction(0)
    # Exact halves round up; binary floats would round some of them down.
    return math.floor(score - mean + Fraction(1, 2)) / 10


def _v40_effective(metrics: Mapping[str, str]) -> dict[str, str]:
    """Every scored metric after modified values and defaults are applied."""

    def defined(name: str) -> Optional[str]:
        value = metrics.get(name, "X")
        return None if value == "X" else value

    return {
        name: defined(f"M{name}") or defined(name) or _V40_DEFAULTS[name]
        for name in (*_V40_ORDER, "E")
    }


def _v40_levels(v: Mapping[str, str]) -> tuple[int, int, int, int, int, int]:
    """The MacroVector: the level of EQ1 to EQ6."""
    reachable = [v["AV"] == "N", v["PR"] == "N", v["UI"] == "N"]
    if all(reachable):
        eq1 = 0
    else:
        eq1 = 1 if any(reachable) and v["AV"] != "P" else 2
    eq2 = 0 if v["AC"] == "L" and v["AT"] == "N" else 1
    if v["VC"] == v["VI"] == "H":
        eq3 = 0
    else:
        eq3 = 1 if "H" in (v["VC"], v["VI"], v["VA"]) else 2
    if "S" in (v["SI"], v["SA"]):
        eq4 = 0
    else:
        eq4 = 1 if "H" in (v["SC"], v["SI"], v["SA"]) else 2
    eq5 = "APU".index(v["E"])
    needed = (("CR", "VC"), ("IR", "VI"), ("AR", "VA"))
    eq6 = 0 if any(v[need] == v[impact] == "H" for need, impact in needed) else 1
    return eq1, eq2, eq3, eq4, eq5, eq6


def _tenths(*levels: int) -> Optional[int]:
    """A MacroVector's score in tenths, or None when it does not exist."""
    score = MACROVECTOR_SCORES.get("".join(map(str, levels)))
    return None if score is None else round(score * 10)


def _drop(
    score: int, next_lower: Optional[int], level: _Level, values: Mapping[str, str]
) -> Optional[Fraction]:
    """How far the vector sits towards the next lower MacroVector, in tenths."""
    if next_lower is None:
        return None
    return Fraction((score - next_lower) * _distance(level, values), level.depth)


def _distance(level: _Level, values: Mapping[str, str]) -> int:
    """Severity steps below the first highest severity vector that covers `values`."""
    for highest in level.highest:
        steps = [
            _V40_ORDER[name].index(values[name]) - _V40_ORDER[name].index(value)
            for name, value in (part.split(":") for part in highest.split("/"))
        ]
        if min(steps) >= 0:
            return sum(steps)
    raise AssertionError("no highest severity vector covers this MacroVector")
