"""Compute a CVSS score from its vector, offline."""

from typing import Any, Dict, Literal, Optional, Type

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.cvss.scoring import base_score, full_score, nomenclature
from kerkov.core.cvss.vector import CvssVector, CvssVectorError, parse_vector
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult


class CvssCalculateParams(ToolParams):
    vector: str = Field(
        min_length=1,
        max_length=400,
        description=(
            "For example 'CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H' or "
            "'CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N'."
        ),
    )
    version: Optional[Literal["3.1", "4.0"]] = Field(
        default=None,
        description="Only for a vector without its CVSS: prefix.",
    )


class CvssCalculateTool(BaseTool):
    """Turn a vector into its score; choosing the vector stays with the caller."""

    def __init__(self) -> None:
        super().__init__(
            name="cvss_calculate",
            description=(
                "Compute the CVSS v3.1 or v4.0 base score and severity of a vector, "
                "offline and exactly. Use it for every score you derive from a vector; "
                "never estimate one or search for it."
            ),
        )

    def get_params_class(self) -> Type[ToolParams]:
        return CvssCalculateParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: it only does arithmetic on its arguments."""
        return ApprovalScope.whole_tool()

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        assert isinstance(toolParams, CvssCalculateParams)
        try:
            parse_vector(toolParams.vector, toolParams.version)
        except CvssVectorError as exc:
            return str(exc)
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        assert isinstance(toolParams, CvssCalculateParams)
        vector = parse_vector(toolParams.vector, toolParams.version)
        report = _report_v31 if vector.version == "3.1" else _report_v40
        return report(vector)


def _report_v31(vector: CvssVector) -> ToolResult:
    base = base_score(vector)
    lines = [
        f"CVSS v3.1 base score: {base.value} {base.severity}",
        f"Vector: {vector}",
    ]
    if vector.defined_optional:
        lines.append(
            f"Not scored: {', '.join(vector.defined_optional)}. Temporal and "
            "environmental metrics do not change the base score."
        )
    return ToolResult(
        success=True,
        output="\n".join(lines),
        metadata={
            "version": vector.version,
            "base_score": base.value,
            "base_severity": base.severity,
        },
    )


def _report_v40(vector: CvssVector) -> ToolResult:
    base, full, name = base_score(vector), full_score(vector), nomenclature(vector)
    lines = [f"CVSS v4.0 base score (CVSS-B): {base.value} {base.severity}"]
    if name != "CVSS-B":
        lines.append(
            f"With the vector's other metrics ({name}): {full.value} {full.severity}"
        )
    lines.append(f"Vector: {vector}")
    return ToolResult(
        success=True,
        output="\n".join(lines),
        metadata={
            "version": vector.version,
            "base_score": base.value,
            "base_severity": base.severity,
            "nomenclature": name,
            "score": full.value,
            "severity": full.severity,
        },
    )
