# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_auth", "0025_invitation_allow_local_password"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="kind",
            field=models.IntegerField(
                choices=[
                    (0, "Regular user"),
                    (1, "Anonymous user"),
                    (2, "Internal bot"),
                    (3, "Project bot"),
                    (4, "Site bot"),
                ],
                default=0,
                help_text=(
                    "Whether this is a regular account, the anonymous user, "
                    "or a Weblate-managed bot."
                ),
                verbose_name="Account kind",
            ),
        ),
    ]
