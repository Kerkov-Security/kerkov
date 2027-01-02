"""HTTP views for the Kerkov web console."""

from __future__ import annotations

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from kerkov.core.compliance.baselines import builtin_baselines
from kerkov.core.compliance.community_fixes import community_fix_catalog
from kerkov.core.compliance.profile_sources import profile_catalog
from kerkov.core.compliance.recommendation import BENCHMARKS, profile_goal
from kerkov.core.compliance.scap_catalog import scap_catalog
from kerkov.core.session.approval_mode_manager import APPROVAL_MODE_DESCRIPTIONS
from kerkov.core.session.modes import BLUE_MODE, PURPLE_MODE, RED_MODE
from kerkov.core.vulnhub import PROGRESS as LAB_PROGRESS
from kerkov.core.workflows.registry import WORKFLOW_DEFINITIONS
from kerkov.models.reasoning_effort import REASONING_EFFORT_DESCRIPTIONS


def dashboard(request: HttpRequest) -> HttpResponse:
    """Render the first web console screen."""

    modes = [RED_MODE, PURPLE_MODE, BLUE_MODE]
    fixes = community_fix_catalog()
    response = render(
        request,
        "console/dashboard.html",
        {
            "modes": modes,
            "lab_progress": LAB_PROGRESS,
            "default_mode": PURPLE_MODE,
            "workflows": {item.name: item for item in WORKFLOW_DEFINITIONS},
            "compliance_baselines": builtin_baselines(),
            "compliance_benchmarks": BENCHMARKS,
            "compliance_projects": [
                {**item, "goal": profile_goal(item["id"])}
                for item in [*profile_catalog(), *scap_catalog()]
            ],
            "compliance_fixes": fixes,
            "compliance_fix_families": list(
                dict.fromkeys(fix["family"] for fix in fixes)
            ),
            "reasoning_efforts": [
                {"value": effort.value, "description": description}
                for effort, description in REASONING_EFFORT_DESCRIPTIONS.items()
            ],
            "approval_modes": [
                {"value": mode.value, "description": description}
                for mode, description in APPROVAL_MODE_DESCRIPTIONS.items()
            ],
        },
    )
    response["Cache-Control"] = "no-store"
    response.set_cookie(
        settings.KERKOV_WEB_ACCESS_COOKIE_NAME,
        settings.KERKOV_WEB_ACCESS_TOKEN,
        httponly=True,
        samesite="Strict",
        path="/ws/console/",
    )
    return response


def health(request: HttpRequest) -> JsonResponse:
    """Cheap health endpoint for smoke checks."""

    return JsonResponse({"status": "ok", "service": "kerkov-web"})
