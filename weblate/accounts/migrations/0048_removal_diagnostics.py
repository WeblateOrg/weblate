# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.fields.json
import django.db.models.functions.text
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0047_alter_auditlog_activity"),
    ]

    operations = [
        migrations.AddField(
            model_name="accountactivity",
            name="reminder_queued_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="accountactivity",
            name="warning_queued_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddIndex(
            model_name="auditlog",
            index=models.Index(
                django.db.models.functions.text.Upper(
                    django.db.models.fields.json.KeyTextTransform("email", "params")
                ),
                condition=models.Q(("activity", "removed")),
                name="accounts_removed_email_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="auditlog",
            index=models.Index(
                django.db.models.functions.text.Upper(
                    django.db.models.fields.json.KeyTextTransform(
                        "former_username", "params"
                    )
                ),
                condition=models.Q(("activity", "removed")),
                name="accounts_removed_username_idx",
            ),
        ),
    ]
