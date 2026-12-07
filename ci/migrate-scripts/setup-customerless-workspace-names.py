# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed private and public projects with customerless billing history."""

from __future__ import annotations

from weblate.auth.models import User
from weblate.billing.models import Billing, Plan
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Change, Project
from weblate.workspaces.models import Workspace

plan = Plan.objects.create(
    name="Billing name upgrade plan",
    slug="billing-name-upgrade-plan",
    price=0,
    yearly_price=0,
)
actor = User.objects.create_user("billing-name-upgrade")
customerless = Billing.objects.create(plan=plan, customer_name="")
private = Project.objects.create(
    name="Private merger upgrade",
    slug="private-merger-upgrade",
    access_control=Project.ACCESS_PRIVATE,
    workspace=customerless.workspace,
)
Project.objects.create(
    name="Public app upgrade",
    slug="public-app-upgrade",
    access_control=Project.ACCESS_PUBLIC,
    workspace=customerless.workspace,
)
Workspace.objects.filter(pk=customerless.workspace_id).update(name=private.name)
workspace_id = str(customerless.workspace_id)
Change.objects.create(
    project=private,
    user=actor,
    action=ActionEvents.MOVE_PROJECT,
    details={
        "workspace": workspace_id,
        "workspace_name": private.name,
        "old_workspace": workspace_id,
        "old_workspace_name": "Former private name",
        "unrelated": "keep this",
    },
)
customer = Billing.objects.create(plan=plan, customer_name="Named customer")
Change.objects.create(
    user=actor,
    action=ActionEvents.MOVE_PROJECT,
    details={
        "workspace": str(customer.workspace_id),
        "workspace_name": "Former private project name",
        "old_workspace": str(customer.workspace_id),
        "old_workspace_name": "Earlier private project name",
    },
)
manual = Billing.objects.create(plan=plan, customer_name="")
Workspace.objects.filter(pk=manual.workspace_id).update(
    name="Manual workspace upgrade", name_managed=False
)
Change.objects.create(
    user=actor,
    action=ActionEvents.MOVE_PROJECT,
    details={
        "workspace": str(manual.workspace_id),
        "workspace_name": "Manual workspace upgrade",
    },
)
plain = Workspace.objects.create(name="Plain workspace upgrade")
Change.objects.create(
    user=actor,
    action=ActionEvents.MOVE_PROJECT,
    details={
        "workspace": str(plain.pk),
        "workspace_name": plain.name,
        "unrelated": "plain workspace",
    },
)
