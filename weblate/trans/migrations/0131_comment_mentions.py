# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from itertools import batched
from typing import TYPE_CHECKING

from django.db import migrations, models

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps

# Freeze the Markdown tokenizer and limits at the time of this upgrade.
MENTION_RE = re.compile(
    r"(?<![\w@])(@(?![\w.@+-]{151})(?:[\w@+-][\w.@+-]{0,148}\w|\w))\b"
)


def backfill_mentions(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    users = apps.get_model("weblate_auth", "User").objects.using(alias)
    comments = apps.get_model("trans", "Comment").objects.using(alias)
    changes = apps.get_model("trans", "Change").objects.using(alias)
    for records, field in (
        (comments.filter(comment__contains="@"), "comment"),
        (
            changes.filter(action__in=[3, 64, 65], details__comment__icontains="@"),
            "details",
        ),
    ):
        for batch in batched(records.only("pk", field).order_by("pk").iterator(), 500):
            groups = []
            for record in batch:
                text = (
                    record.comment if field == "comment" else record.details["comment"]
                )
                names: dict[str, str] = {}
                if isinstance(text, str):
                    for match in MENTION_RE.finditer(text):
                        name = match[1][1:]
                        names.setdefault(name.lower(), name)
                        if len(names) == 100:
                            break
                groups.append(names)
            candidates = dict.fromkeys(
                name for group in groups for name in group.values()
            )
            ids: dict[str, int] = {}
            for chunk in batched(candidates, 100):
                query = models.Q()
                for name in chunk:
                    query |= models.Q(username__iexact=name)
                ids.update(
                    (name.lower(), pk)
                    for name, pk in users.filter(query).values_list("username", "pk")
                )
            updates = []
            for record, group in zip(batch, groups, strict=True):
                record.mentions = {key: ids[key] for key in group if key in ids}
                if record.mentions:
                    updates.append(record)
            if updates:
                records.model.objects.using(alias).bulk_update(updates, ["mentions"])


class Migration(migrations.Migration):
    dependencies = [
        ("trans", "0130_source_issues"),
        ("weblate_auth", "0025_invitation_allow_local_password"),
    ]

    operations = [
        migrations.AddField(
            model_name="comment",
            name="mentions",
            field=models.JSONField(default=dict, editable=False),
        ),
        migrations.AddField(
            model_name="change",
            name="mentions",
            field=models.JSONField(null=True, editable=False),
        ),
        migrations.RunPython(backfill_mentions, migrations.RunPython.noop),
    ]
