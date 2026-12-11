# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

import django.db.models.deletion
from django.db import migrations, models

import weblate.trans.fields


class Migration(migrations.Migration):
    dependencies = [
        ("trans", "0128_variant_regex_matches_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="branch_discovery_component",
            field=models.ForeignKey(
                blank=True,
                help_text="Component whose settings are copied when a GitHub branch is discovered. Leave empty to disable branch discovery.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="trans.component",
                verbose_name="Branch discovery source",
            ),
        ),
        migrations.AddField(
            model_name="project",
            name="branch_discovery_exclude",
            field=weblate.trans.fields.RegexField(
                blank=True,
                default="",
                help_text="Regular expression matching GitHub branches that should not be discovered.",
                max_length=200,
                verbose_name="Excluded branches",
            ),
        ),
    ]
