"""HTTP views for the Kerkov web console."""

from __future__ import annotations

import os
import platform

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from kerkov.core.compliance.baselines import builtin_baselines
from kerkov.core.compliance.community_fixes import community_fix_catalog
from kerkov.core.compliance.profile_sources import profile_catalog
from kerkov.core.compliance.scap_catalog import scap_catalog
from kerkov.core.session.approval_mode_manager import APPROVAL_MODE_DESCRIPTIONS
from kerkov.core.session.modes import BLUE_MODE, PURPLE_MODE, RED_MODE
from kerkov.core.vulnhub import PROGRESS as LAB_PROGRESS


def _server_platform() -> str:
    """Describe where the server invokes lab controls without exposing host details."""
    system = platform.system()
    if system == "Linux" and (
        os.environ.get("WSL_DISTRO_NAME")
        or os.environ.get("WSL_INTEROP")
        or "microsoft" in platform.release().lower()
    ):
        return "WSL"
    return {"Windows": "Windows", "Linux": "Linux", "Darwin": "macOS"}.get(
        system, "Other"
    )


def dashboard(request: HttpRequest) -> HttpResponse:
    """Render the first web console screen."""

    modes = [RED_MODE, PURPLE_MODE, BLUE_MODE]
    response = render(
        request,
        "console/dashboard.html",
        {
            "modes": modes,
            "lab_progress": LAB_PROGRESS,
            "server_platform": _server_platform(),
            "default_mode": PURPLE_MODE,
            "compliance_baselines": builtin_baselines(),
            "compliance_projects": [*profile_catalog(), *scap_catalog()],
            "compliance_fixes": community_fix_catalog(),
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
