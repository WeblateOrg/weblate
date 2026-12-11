# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("addons", "0024_redact_addon_process_paths"),
    ]

    operations = [
        migrations.AlterField(
            model_name="addonactivitylog",
            name="event",
            field=models.IntegerField(
                choices=[
                    (1, "Repository post-push"),
                    (2, "Repository post-update"),
                    (3, "Repository pre-commit"),
                    (4, "Repository post-commit"),
                    (5, "Repository post-add"),
                    (6, "Unit pre-create"),
                    (8, "Unit post-save"),
                    (9, "Repository pre-update"),
                    (10, "Repository pre-push"),
                    (11, "Daily"),
                    (12, "Component update"),
                    (13, "Event change"),
                    (14, "Unit post-sync"),
                    (15, "Add-on installation"),
                    (16, "Repository post-remove"),
                    (17, "Manual trigger"),
                    (18, "Remote branch creation"),
                ]
            ),
        ),
        migrations.AlterField(
            model_name="event",
            name="event",
            field=models.IntegerField(
                choices=[
                    (1, "Repository post-push"),
                    (2, "Repository post-update"),
                    (3, "Repository pre-commit"),
                    (4, "Repository post-commit"),
                    (5, "Repository post-add"),
                    (6, "Unit pre-create"),
                    (8, "Unit post-save"),
                    (9, "Repository pre-update"),
                    (10, "Repository pre-push"),
                    (11, "Daily"),
                    (12, "Component update"),
                    (13, "Event change"),
                    (14, "Unit post-sync"),
                    (15, "Add-on installation"),
                    (16, "Repository post-remove"),
                    (17, "Manual trigger"),
                    (18, "Remote branch creation"),
                ]
            ),
        ),
    ]
