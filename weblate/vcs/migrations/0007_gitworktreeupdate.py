# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("vcs", "0006_pendinginstallation"),
    ]

    operations = [
        migrations.CreateModel(
            name="GitWorktreeUpdate",
            fields=[
                (
                    "lock_name",
                    models.CharField(max_length=100, primary_key=True, serialize=False),
                ),
                ("operation_id", models.UUIDField()),
                ("path_fingerprint", models.CharField(max_length=64)),
                ("branch", models.TextField()),
                ("original_revision", models.CharField(max_length=64)),
                ("result_revision", models.CharField(blank=True, max_length=64)),
                ("legacy_checkout", models.BooleanField(default=False)),
                (
                    "phase",
                    models.CharField(
                        choices=[
                            ("preparing", "Preparing"),
                            ("publishing", "Publishing"),
                            ("verified", "Verified"),
                            ("cleanup", "Cleanup"),
                        ],
                        max_length=10,
                    ),
                ),
            ],
        ),
    ]
