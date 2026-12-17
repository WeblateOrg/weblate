# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("lang", "0009_plural_unique_cldr_zero"),
        ("trans", "0131_comment_mentions"),
    ]

    operations = [
        migrations.AlterField(
            model_name="category",
            name="secondary_language",
            field=models.ForeignKey(
                blank=True,
                default=None,
                help_text="Additional language to show together with the source language while translating.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="category_secondary_languages",
                to="lang.language",
                verbose_name="Secondary language",
            ),
        ),
        migrations.AlterField(
            model_name="component",
            name="secondary_language",
            field=models.ForeignKey(
                blank=True,
                default=None,
                help_text="Additional language to show together with the source language while translating. This setting is inherited from the project if left empty.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="component_secondary_languages",
                to="lang.language",
                verbose_name="Secondary language",
            ),
        ),
        migrations.AlterField(
            model_name="project",
            name="secondary_language",
            field=models.ForeignKey(
                blank=True,
                default=None,
                help_text="Additional language to show together with the source language while translating.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="project_secondary_languages",
                to="lang.language",
                verbose_name="Secondary language",
            ),
        ),
    ]
