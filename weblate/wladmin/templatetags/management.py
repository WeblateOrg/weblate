# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django import template
from django.conf import settings
from django.utils.translation import gettext as _

if TYPE_CHECKING:
    from weblate.auth.models import User

register = template.Library()


@dataclass(frozen=True)
class Link:
    view: str
    label: str
    icon: str = ""
    children: tuple[Link, ...] = ()


@register.inclusion_tag("manage/snippets/navigation.html")
def management_navigation(user: User, current: str) -> dict:
    configure = user.has_perm("management.configure")
    general = [Link("manage", _("Weblate status"), "dashboard.svg")]
    if configure:
        general.append(Link("manage-appearance", _("Appearance"), "settings.svg"))
    if "weblate.billing" in settings.INSTALLED_APPS and user.has_perm("billing.manage"):
        general.append(Link("manage-billing", _("Billing"), "file-sync-outline.svg"))

    access = [Link("manage-workspaces", _("Workspaces"), "domain.svg")]
    edit_users = user.has_perm("user.edit")
    view_users = edit_users or user.has_perm("user.view")
    if view_users:
        security = (
            (
                Link("manage-security", _("Security report")),
                Link("manage-security-reports", _("Validation reports")),
                Link("manage-security-upload", _("Validate leaked passwords")),
            )
            if edit_users
            else ()
        )
        access.append(Link("manage-users", _("Users"), "account.svg", security))
    if user.has_perm("group.view") or user.has_perm("group.edit"):
        access.append(Link("manage-teams", _("Teams"), "account-supervisor.svg"))
    if not settings.OFFER_HOSTING and view_users:
        access.append(Link("manage-api-tokens", _("API tokens"), "script.svg"))

    translation = []
    if user.has_perm("memory.manage"):
        translation.append(
            Link("manage-memory", _("Translation memory"), "glossary.svg")
        )
    if user.has_perm("machinery.edit"):
        translation.append(
            Link("manage-machinery", _("Translation services"), "language.svg")
        )
    if user.has_perm("management.addons"):
        translation.append(Link("manage-addons", _("Add-ons"), "variant.svg"))

    vcs = [Link("manage-repos", _("Repositories"), "source.svg")]
    if configure:
        vcs.append(Link("manage-ssh", _("SSH keys"), "lock.svg"))
    vcs.append(
        Link(
            "manage-github-accounts",
            _("Code-hosting connections"),
            "link.svg",
            (Link("manage-github-connections", _("Connected accounts")),),
        )
    )

    maintenance = [
        Link("manage-alerts", _("Diagnostics"), "alert.svg"),
        Link("manage-performance", _("Performance report"), "poll.svg"),
    ]
    if configure:
        maintenance.append(Link("manage-backups", _("Backups"), "cloud-upload.svg"))
    maintenance.append(Link("manage-tools", _("Tools"), "wrench.svg"))

    sections = (
        (_("General"), general),
        (_("Access"), access),
        (_("Translation"), translation),
        (_("Version control"), vcs),
        (_("Maintenance"), maintenance),
    )
    return {
        "sections": sections,
        "current": current,
        "expanded": {
            item.view
            for _, items in sections
            for item in items
            if item.view == current
            or any(child.view == current for child in item.children)
        },
    }
