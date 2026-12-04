# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify customerless names and move history were scrubbed on upgrade."""

from __future__ import annotations

from weblate.billing.models import Billing
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Change

actor = "billing-name-upgrade"
private = Change.objects.get(
    action=ActionEvents.MOVE_PROJECT,
    user__username=actor,
    details__unrelated="keep this",
)
workspace_id = private.details["workspace"]
managed = Billing.objects.get(workspace_id=workspace_id)
assert not managed.workspace.name
assert str(managed.workspace) == workspace_id
assert private.details["workspace_name"] == workspace_id
assert private.details["old_workspace_name"] == workspace_id
assert private.details["unrelated"] == "keep this"
customer = Billing.objects.get(customer_name="Named customer")
assert customer.workspace.name == "Named customer"
customer_history = Change.objects.get(
    action=ActionEvents.MOVE_PROJECT,
    user__username=actor,
    details__workspace=str(customer.workspace_id),
)
assert customer_history.details["workspace_name"] == str(customer.workspace_id)
assert customer_history.details["old_workspace_name"] == str(customer.workspace_id)
manual = Billing.objects.get(workspace__name="Manual workspace upgrade")
assert not manual.workspace.name_managed
assert Change.objects.get(
    action=ActionEvents.MOVE_PROJECT,
    user__username=actor,
    details__workspace=str(manual.workspace_id),
).details["workspace_name"] == str(manual.workspace_id)
plain = Change.objects.get(
    action=ActionEvents.MOVE_PROJECT,
    user__username=actor,
    details__unrelated="plain workspace",
)
assert plain.details["workspace_name"] == "Plain workspace upgrade"
