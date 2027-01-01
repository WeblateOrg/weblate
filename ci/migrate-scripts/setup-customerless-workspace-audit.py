# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed team audit history after its introduction in 2026.11.2."""

from __future__ import annotations

from weblate.accounts.models import TeamAuditLog
from weblate.auth.models import User
from weblate.trans.models import Project

private = Project.objects.get(slug="private-merger-upgrade")
actor = User.objects.get(username="billing-name-upgrade")
TeamAuditLog.objects.create(
    team_name="Private team upgrade",
    scope="workspace",
    scope_label=private.name,
    workspace=private.workspace,
    actor=actor,
    event="created",
    details={
        "current": {
            "workspace_id": str(private.workspace_id),
            "workspace_name": private.name,
        }
    },
)
