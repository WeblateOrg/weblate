# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("trans", "0128_variant_regex_matches_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="component",
            name="glossary_term_review",
            field=models.BooleanField(
                default=False,
                help_text="Require review of new source terms proposed by glossary contributors.",
                verbose_name="Review new source terms",
            ),
        ),
    ]
