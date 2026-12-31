# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("vcs", "0007_gitworktreeupdate"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="GitLabAppCredentials",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("hostname", models.CharField(max_length=255, unique=True)),
                ("client_id", models.CharField(max_length=255)),
                ("client_secret", models.TextField()),
                (
                    "webhook_token",
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                ("version", models.CharField(blank=True, max_length=100)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("updated", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="GitLabInstallation",
            fields=[],
            options={
                "proxy": True,
                "indexes": [],
                "constraints": [],
            },
            bases=("vcs.installation",),
        ),
        migrations.AlterField(
            model_name="installation",
            name="provider",
            field=models.CharField(
                choices=[("github", "GitHub"), ("gitlab", "GitLab")],
                default="github",
                max_length=20,
                verbose_name="Provider",
            ),
        ),
        migrations.AlterField(
            model_name="pendinginstallation",
            name="provider",
            field=models.CharField(
                choices=[("github", "GitHub"), ("gitlab", "GitLab")],
                max_length=20,
                verbose_name="Provider",
            ),
        ),
        migrations.CreateModel(
            name="GitLabInstallationCredential",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("group_token", "Group access token"),
                            ("oauth", "Personal OAuth access"),
                        ],
                        max_length=16,
                    ),
                ),
                ("access_token", models.TextField()),
                ("refresh_token", models.TextField(blank=True)),
                ("expires_at", models.DateTimeField(null=True)),
                ("refresh_at", models.DateTimeField(null=True)),
                ("token_id", models.PositiveBigIntegerField(null=True)),
                ("bot_user_id", models.PositiveBigIntegerField(null=True)),
                ("bot_username", models.CharField(blank=True, max_length=255)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("needs_reauthorization", "Reauthorization required"),
                            ("revoked", "Revoked"),
                        ],
                        default="active",
                        max_length=32,
                    ),
                ),
                (
                    "authorized_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "installation",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="gitlab_credential",
                        to="vcs.installation",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="GitLabProjectHook",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("project_id", models.PositiveBigIntegerField()),
                ("hook_id", models.PositiveBigIntegerField()),
                ("signing_token", models.TextField()),
                (
                    "installation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="gitlab_hooks",
                        to="vcs.installation",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("installation", "project_id"),
                        name="gitlab_installation_project_hook",
                    )
                ],
            },
        ),
    ]
