# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from django.db import migrations
from django.db.models import F

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def repair_import_author_usernames(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Repair generated upload authors whose old username cannot be routed."""
    User = apps.get_model("weblate_auth", "User")
    users = User.objects.using(schema_editor.connection.alias).filter(
        username__contains="/", username=F("email")
    )
    for user in users.iterator(chunk_size=1000):
        User.objects.using(schema_editor.connection.alias).filter(pk=user.pk).update(
            username=f"import-author-{uuid.uuid4().hex}"
        )


class Migration(migrations.Migration):
    dependencies = [("weblate_auth", "0023_cleanup_anonymous_team_memberships")]

    operations = [
        migrations.RunPython(repair_import_author_usernames, migrations.RunPython.noop)
    ]
