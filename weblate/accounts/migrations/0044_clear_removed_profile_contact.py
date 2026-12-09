# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def clear_removed_profile_contact(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Clear optional addresses retained on already anonymized profiles."""
    Profile = apps.get_model("accounts", "Profile")
    profiles = (
        Profile.objects.using(schema_editor.connection.alias)
        .select_related("user")
        .filter(
            user__is_active=False,
            user__full_name="Deleted User",
            user__username__startswith="deleted-",
            user__email__startswith="noreply+",
            user__email__endswith="@weblate.org",
        )
        .exclude(contact="", commit_email="")
    )
    for profile in profiles.iterator(chunk_size=1000):
        deleted_name = f"deleted-{profile.user_id}"
        if (
            profile.user.username != deleted_name
            and not profile.user.username.startswith(f"{deleted_name}-")
        ):
            continue
        deleted_email = f"noreply+{profile.user_id}"
        if profile.user.email != f"{deleted_email}@weblate.org" and not (
            profile.user.email.startswith(f"{deleted_email}-")
            and profile.user.email.endswith("@weblate.org")
        ):
            continue
        Profile.objects.using(schema_editor.connection.alias).filter(
            pk=profile.pk
        ).update(contact="", commit_email="")


class Migration(migrations.Migration):
    dependencies = [("accounts", "0043_accountactivity_pending_removal_index")]

    operations = [
        migrations.RunPython(clear_removed_profile_contact, migrations.RunPython.noop)
    ]
