# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("weblate_auth", "0024_repair_import_author_usernames")]

    operations = [
        migrations.AddField(
            model_name="invitation",
            name="allow_local_password",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Let a new superuser set a password for the administration sign-in page "
                    "using the invitation link."
                ),
                verbose_name="Allow local password setup",
            ),
        ),
        migrations.AddConstraint(
            model_name="invitation",
            constraint=models.CheckConstraint(
                condition=models.Q(allow_local_password=False)
                | models.Q(is_superuser=True),
                name="weblate_auth_invitation_password_superuser",
            ),
        ),
    ]
