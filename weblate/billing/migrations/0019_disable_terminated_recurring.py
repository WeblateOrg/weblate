# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import DEFAULT_DB_ALIAS, migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def disable_terminated_recurring(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None
) -> None:
    database = schema_editor.connection.alias if schema_editor else DEFAULT_DB_ALIAS
    Billing = apps.get_model("billing", "Billing")
    BillingLog = apps.get_model("billing", "BillingLog")
    User = apps.get_model("weblate_auth", "User")
    bot = None
    billings = (
        Billing.objects.using(database)
        .select_for_update()
        .filter(state=3, payment__has_key="recurring")
    )
    for billing in billings.iterator():
        if bot is None:
            bot, _ = User.objects.using(database).get_or_create(
                username="weblate:alerts",
                defaults={
                    "email": None,
                    "full_name": "Automatic alerts",
                    "password": "!",
                    "is_active": False,
                    "is_bot": True,
                },
            )
        del billing.payment["recurring"]
        Billing.objects.using(database).filter(pk=billing.pk).update(
            payment=billing.payment,
            inactive_recurring_notification=None,
            inactive_recurring_latest_commit=None,
            inactive_recurring_oldest_pending_change=None,
            inactive_recurring_repository_changes=None,
            inactive_recurring_push_failure=None,
            inactive_recurring_disable=None,
        )
        BillingLog.objects.using(database).create(
            billing_id=billing.pk,
            event=7,
            user_id=bot.pk,
            summary="Disabled recurring payment on termination",
        )


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0018_clear_customerless_workspace_names"),
        ("weblate_auth", "0017_safe_email_identity"),
    ]
    operations = [
        migrations.RunPython(disable_terminated_recurring, migrations.RunPython.noop)
    ]
