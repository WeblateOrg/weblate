# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from weblate.billing import policy
from weblate.billing.models import Billing
from weblate.utils.management.base import BaseCommand


class Command(BaseCommand):
    """Command for billing check."""

    help = "extend pending approval billings"

    def handle(self, *args: object, **options: object) -> None:
        pending = Billing.objects.filter(
            state=Billing.STATE_TRIAL, plan__price=0, libre_request_pending=True
        )
        expiry = timezone.now() + timedelta(weeks=9)
        if not policy.configured():
            pending.update(expiry=expiry, removal=None)
            return
        for pk in pending.values_list("pk", flat=True).iterator():
            with transaction.atomic():
                billing = pending.select_for_update(of=("self",)).filter(pk=pk).first()
                if billing and policy.allows_local(billing):
                    pending.filter(pk=pk).update(expiry=expiry, removal=None)
