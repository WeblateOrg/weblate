# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed recurring payments on the source release before billing cleanup."""

from __future__ import annotations

import os

from django.utils import timezone

from weblate.auth.bots import InternalBot
from weblate.auth.models import User
from weblate.billing.models import Billing, BillingEvent, Plan

plan = Plan.objects.create(
    name="Recurring upgrade", slug="recurring-upgrade", price=19, yearly_price=199
)
now = timezone.now()
for state in (Billing.STATE_ACTIVE, Billing.STATE_TERMINATED):
    Billing.objects.create(
        plan=plan,
        state=state,
        payment={"all": ["first", "renewal"], "recurring": "first", "other": "keep"},
        **dict.fromkeys(Billing.INACTIVE_RECURRING_FIELDS, now),
    )

if os.environ["BILLING_TEST_EXISTING_BOT"] == "1":
    # Keep a reference to the original identity across the upgrade.
    terminated = Billing.objects.get(plan=plan, state=Billing.STATE_TERMINATED)
    terminated.billinglog_set.create(
        event=BillingEvent.CREATED, user=InternalBot.ALERTS.get_user()
    )
else:
    # Preserve references from other fixtures if the source already made this bot.
    User.objects.filter(username="weblate:alerts").update(username="old-alerts-bot")
    assert not User.objects.filter(username="weblate:alerts").exists()
