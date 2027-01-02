# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify termination cleanup and cancellation attribution after upgrade."""

from __future__ import annotations

import os

from weblate.auth.data import INTERNAL_BOT
from weblate.auth.models import User
from weblate.billing.models import Billing, BillingEvent

billings = Billing.objects.filter(plan__slug="recurring-upgrade")
terminated = billings.get(state=Billing.STATE_TERMINATED)
active = billings.get(state=Billing.STATE_ACTIVE)
history = {"all": ["first", "renewal"], "other": "keep"}
assert terminated.payment == history
assert active.payment == {**history, "recurring": "first"}
for field in Billing.INACTIVE_RECURRING_FIELDS:
    assert getattr(terminated, field) is None
    assert getattr(active, field) is not None

assert not active.billinglog_set.filter(event=BillingEvent.DISABLED_RECURRING).exists()
log = terminated.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
bot = User.objects.get(username="weblate:alerts")
assert log.user_id == bot.pk
assert bot.is_bot
assert not bot.is_active
assert not bot.has_usable_password()
assert bot.kind == INTERNAL_BOT
assert bot.is_internal
if os.environ["BILLING_TEST_EXISTING_BOT"] == "1":
    assert terminated.billinglog_set.get(event=BillingEvent.CREATED).user_id == bot.pk
