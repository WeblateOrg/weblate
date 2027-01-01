# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared path policy for robots.txt and verified crawler exemptions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.template.loader import get_template
from django.urls import reverse
from django.views.decorators.cache import cache_control

from weblate.sitemaps import SITEMAPS
from weblate.utils.site import get_site_url

if TYPE_CHECKING:
    from django.http import HttpRequest

# A trailing $ marks an exact URL. Other rules match a URL prefix.
CRAWL_RULES = (
    "/engage/",
    "/projects/",
    "/languages/",
    "/widget/",
    "/exports/",
    "/static/",
    "/js/i18n/$",
    "/css/custom.css$",
    "/css/custom.css?",
    "/$",
    "/sitemap.xml$",
    *(
        f"/sitemap-{section}.xml{suffix}"
        for section in SITEMAPS
        for suffix in ("$", "?p=")
    ),
)
CRAWL_EXACT = frozenset(rule[:-1] for rule in CRAWL_RULES if rule.endswith("$"))
CRAWL_PREFIXES = tuple(rule for rule in CRAWL_RULES if not rule.endswith("$"))


def deployment_prefix() -> str:
    value = settings.URL_PREFIX.strip("/")
    return "/" + value if value else ""


def crawl_allowed(target: str) -> bool:
    """Match a deployment-relative path and its query string."""
    return target in CRAWL_EXACT or target.startswith(CRAWL_PREFIXES)


@cache_control(max_age=86400)
@login_not_required
def robots(_request: HttpRequest) -> HttpResponse:
    # Avoid application context processors and their database/session access.
    content = get_template("robots.txt").render(
        {
            "crawl_rules": [deployment_prefix() + rule for rule in CRAWL_RULES],
            "sitemap_url": get_site_url(reverse("sitemap-index")),
        }
    )
    return HttpResponse(content, content_type="text/plain")
