# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("workspaces", "0007_workspace_propagation_scope"),
    ]

    operations = [
        migrations.AlterField(
            model_name="workspace",
            name="name",
            field=models.CharField(
                blank=True,
                help_text="Display name",
                max_length=100,
                verbose_name="Workspace name",
            ),
        ),
        migrations.AlterField(
            model_name="workspace",
            name="name_managed",
            field=models.BooleanField(
                default=True,
                editable=False,
                help_text="Whether Weblate can update the name automatically.",
                verbose_name="Managed name",
            ),
        ),
    ]
