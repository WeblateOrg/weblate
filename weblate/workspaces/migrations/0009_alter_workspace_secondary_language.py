# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("lang", "0009_plural_unique_cldr_zero"),
        ("workspaces", "0008_workspace_name_blank"),
    ]

    operations = [
        migrations.AlterField(
            model_name="workspace",
            name="secondary_language",
            field=models.ForeignKey(
                blank=True,
                default=None,
                help_text="Additional language to show together with the source language while translating.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="workspace_secondary_languages",
                to="lang.language",
                verbose_name="Secondary language",
            ),
        ),
    ]
