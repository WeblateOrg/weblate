# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps

SELECTION_MANUAL = 0
SELECTION_ALL = 1


def narrow_project_creators(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Stop the built-in Project creators team from granting project access."""
    Group = apps.get_model("weblate_auth", "Group")
    Group.objects.using(schema_editor.connection.alias).filter(
        name="Project creators",
        internal=True,
        defining_project=None,
        defining_workspace=None,
        project_selection=SELECTION_ALL,
    ).update(project_selection=SELECTION_MANUAL)


class Migration(migrations.Migration):
    dependencies = [("weblate_auth", "0021_invitation_backup_authorship")]

    operations = [
        migrations.RunPython(narrow_project_creators, migrations.RunPython.noop)
    ]
