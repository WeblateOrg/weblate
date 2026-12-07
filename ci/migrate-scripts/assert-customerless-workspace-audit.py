# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify team audit history was scrubbed on upgrade."""

from __future__ import annotations

from weblate.accounts.models import TeamAuditLog

audit = TeamAuditLog.objects.get(team_name="Private team upgrade")
workspace_id = str(audit.workspace_id)
assert audit.scope_label == workspace_id
assert audit.details["current"]["workspace_name"] == workspace_id
