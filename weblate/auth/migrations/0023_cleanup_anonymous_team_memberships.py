# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.db import migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def cleanup_anonymous_team_memberships(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Keep only built-in site teams among anonymous Guests/Viewers memberships."""
    TeamMembership = apps.get_model("weblate_auth", "TeamMembership")
    TeamMembership.objects.using(schema_editor.connection.alias).filter(
        user__username=settings.ANONYMOUS_USER_NAME,
        group__name__in=("Guests", "Viewers"),
    ).exclude(
        group__internal=True,
        group__defining_project__isnull=True,
        group__defining_workspace__isnull=True,
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("weblate_auth", "0022_project_creators_selection")]

    operations = [
        migrations.RunPython(
            cleanup_anonymous_team_memberships, migrations.RunPython.noop
        )
    ]
