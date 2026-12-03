# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


BATCH_SIZE = 1000


def sanitize_cdn_addon_alert_urls(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Remove remote source URLs saved before CDN alerts used line labels."""
    Alert = apps.get_model("trans", "Alert")
    database_alias = schema_editor.connection.alias
    queryset = (
        Alert.objects.using(database_alias)
        .filter(name="CDNAddonError")
        .only("id", "details")
    )
    pending = []
    for alert in queryset.iterator(chunk_size=BATCH_SIZE):
        if not isinstance(alert.details, dict):
            continue
        occurrences = alert.details.get("occurrences")
        if not isinstance(occurrences, list):
            continue
        sanitized = []
        for occurrence in occurrences:
            if not isinstance(occurrence, dict):
                sanitized.append(occurrence)
                continue
            filename = occurrence.get("filename")
            if not isinstance(filename, str) or not filename.lower().startswith(
                ("http://", "https://")
            ):
                sanitized.append(occurrence)
                continue
            safe = {**occurrence, "filename": "Remote source"}
            if "error" in safe and safe["error"] != "Translation text too long":
                safe["error"] = "Could not read remote source"
            sanitized.append(safe)
        if sanitized == occurrences:
            continue
        alert.details = {**alert.details, "occurrences": sanitized}
        pending.append(alert)
        if len(pending) == BATCH_SIZE:
            Alert.objects.using(database_alias).bulk_update(
                pending, ("details",), batch_size=BATCH_SIZE
            )
            pending.clear()
    if pending:
        Alert.objects.using(database_alias).bulk_update(
            pending, ("details",), batch_size=BATCH_SIZE
        )


class Migration(migrations.Migration):
    dependencies = [("trans", "0126_clear_restored_github_app_push")]

    operations = [
        migrations.RunPython(sanitize_cdn_addon_alert_urls, migrations.RunPython.noop),
    ]
