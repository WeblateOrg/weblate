# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("trans", "0128_variant_regex_matches_key"),
        ("vcs", "0008_gitlab_integration"),
        ("workspaces", "0008_workspace_name_blank"),
    ]

    operations = [
        migrations.CreateModel(
            name="GitLabProjectBinding",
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
                ("hostname", models.CharField(max_length=255)),
                ("target_type", models.CharField(max_length=20)),
                ("namespace_id", models.CharField(max_length=50)),
                ("project_id", models.PositiveBigIntegerField()),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["hostname", "target_type", "namespace_id"],
                        name="vcs_gitlab_binding_namespace",
                    )
                ]
            },
        ),
        migrations.AlterUniqueTogether(
            name="installation",
            unique_together=set(),
        ),
        migrations.AddConstraint(
            model_name="installation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("provider", "gitlab"), _negated=True),
                fields=("provider", "hostname", "installation_id", "workspace"),
                name="vcs_unique_installation",
            ),
        ),
        migrations.AddConstraint(
            model_name="installation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("provider", "gitlab")),
                fields=("hostname", "target_type", "installation_id", "workspace"),
                name="vcs_unique_gitlab_namespace",
            ),
        ),
        migrations.AddField(
            model_name="gitlabprojectbinding",
            name="component",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="gitlab_binding",
                to="trans.component",
            ),
        ),
    ]
