# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from django.db import migrations, models

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def migrate_source_issues(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    database = schema_editor.connection.alias
    Label = apps.get_model("trans", "Label")
    Unit = apps.get_model("trans", "Unit")
    Comment = apps.get_model("trans", "Comment")
    Check = apps.get_model("checks", "Check")
    User = apps.get_model("weblate_auth", "User")
    labels = Label.objects.using(database).filter(name="Source needs review")
    assignments = Unit.labels.through.objects.using(database).filter(label__in=labels)
    bot = None
    for ids in batched(
        assignments.values_list("unit_id", flat=True).distinct().iterator(), 1000
    ):
        if bot is None:
            bot, _ = User.objects.using(database).get_or_create(
                username="weblate:update",
                defaults={
                    "email": None,
                    "full_name": "Background update",
                    "password": "!",
                    "is_active": False,
                    "is_bot": True,
                },
            )
        Comment.objects.using(database).bulk_create(
            Comment(
                unit_id=pk,
                user_id=bot.pk,
                classification="source_issue",
                comment="Migrated from the ‘Source needs review’ label. Please review this string.",
            )
            for pk in ids
        )
        Check.objects.using(database).bulk_create(
            (Check(unit_id=pk, name="source_issue") for pk in ids),
            ignore_conflicts=True,
        )
        assignments.filter(unit_id__in=ids).delete()
    labels.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("trans", "0129_component_glossary_term_review"),
        ("checks", "0003_check_metadata"),
        ("weblate_auth", "0025_invitation_allow_local_password"),
    ]

    operations = [
        migrations.AddField(
            model_name="comment",
            name="classification",
            field=models.CharField(
                choices=[
                    ("general", "General comment"),
                    ("source_issue", "Source issue"),
                ],
                default="general",
                max_length=32,
            ),
        ),
        migrations.RunPython(migrate_source_issues, migrations.RunPython.noop),
    ]
