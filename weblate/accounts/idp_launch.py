# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.http import MAX_URL_REDIRECT_LENGTH, urlencode
from social_django.constants import IDP_LAUNCH_FIELD, LaunchBridge
from social_django.utils import is_launch_bridge_enabled

if TYPE_CHECKING:
    from collections.abc import Mapping

    from weblate.auth.models import AuthenticatedHttpRequest

IDP_LAUNCH_SESSION = "idp_launch_form"


def idp_launch_digest(action: str, csrf_token: str, fields: Mapping[str, str]) -> str:
    """Identify a rendered launch form without retaining its token or target."""
    data = urlencode(
        {
            "action": action,
            "csrf": str(csrf_token),
            "iss": fields.get("iss", ""),
            "next": fields.get("next", ""),
        }
    )
    return sha256(data.encode()).hexdigest()


def stale_idp_launch_url(request: AuthenticatedHttpRequest) -> str | None:
    """Restart a known launch as a GET after login rotated the CSRF secret."""
    match = request.resolver_match
    if (
        not match
        or match.view_name != "social:begin"
        or not request.user.is_authenticated
        or request.POST.get(IDP_LAUNCH_FIELD) != "1"
        or not is_launch_bridge_enabled(LaunchBridge.IDP)
    ):
        return None

    expected = request.session.get(IDP_LAUNCH_SESSION)
    if not expected or not constant_time_compare(
        expected,
        idp_launch_digest(
            request.path, request.POST.get("csrfmiddlewaretoken", ""), request.POST
        ),
    ):
        return None

    del request.session[IDP_LAUNCH_SESSION]
    query = {"iss": request.POST["iss"]}
    if target := request.POST.get("next"):
        query["target_link_uri"] = target
    launch_url = reverse("social:idp_launch", kwargs=match.kwargs, query=query)
    if len(launch_url) > MAX_URL_REDIRECT_LENGTH:
        return None
    return launch_url
