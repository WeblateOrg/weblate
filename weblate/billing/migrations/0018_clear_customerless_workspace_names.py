# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import DEFAULT_DB_ALIAS, migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


BATCH_SIZE = 500
MOVE_PROJECT = 100


def scrub_team_details(value: object, workspace_id: str) -> object:
    if not isinstance(value, dict):
        return value
    return {
        key: (
            dict.fromkeys(item, workspace_id)
            if isinstance(item, dict)
            else workspace_id
        )
        if key == "workspace_name"
        else scrub_team_details(item, workspace_id)
        for key, item in value.items()
    }


def clear_customerless_workspace_names(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None
) -> None:
    TeamAuditLog = apps.get_model("accounts", "TeamAuditLog")
    Billing = apps.get_model("billing", "Billing")
    Change = apps.get_model("trans", "Change")
    Workspace = apps.get_model("workspaces", "Workspace")
    database = (
        schema_editor.connection.alias
        if schema_editor is not None
        else DEFAULT_DB_ALIAS
    )
    billing_workspace_ids = {
        str(workspace_id)
        for workspace_id in Billing.objects.using(database)
        .values_list("workspace_id", flat=True)
        .iterator()
    }
    customerless_workspace_ids = {
        str(workspace_id)
        for workspace_id in Billing.objects.using(database)
        .filter(customer_name="", workspace__name_managed=True)
        .values_list("workspace_id", flat=True)
        .iterator()
    }
    if not billing_workspace_ids:
        return

    changes = Change.objects.using(database)
    pending = []
    for change in (
        changes.filter(action=MOVE_PROJECT)
        .only("pk", "details")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        if not isinstance(change.details, dict):
            continue
        details = change.details.copy()
        for field in ("workspace", "old_workspace"):
            workspace_id = details.get(field)
            if isinstance(workspace_id, str) and workspace_id in billing_workspace_ids:
                details[f"{field}_name"] = workspace_id
        if details == change.details:
            continue
        change.details = details
        pending.append(change)
        if len(pending) == BATCH_SIZE:
            changes.bulk_update(pending, ("details",), batch_size=BATCH_SIZE)
            pending.clear()
    if pending:
        changes.bulk_update(pending, ("details",), batch_size=BATCH_SIZE)

    team_logs = TeamAuditLog.objects.using(database)
    pending = []
    for entry in (
        team_logs.filter(workspace_id__in=billing_workspace_ids)
        .only("pk", "workspace_id", "scope_label", "details")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        workspace_id = str(entry.workspace_id)
        entry.scope_label = workspace_id
        entry.details = scrub_team_details(entry.details, workspace_id)
        pending.append(entry)
        if len(pending) == BATCH_SIZE:
            team_logs.bulk_update(
                pending, ("scope_label", "details"), batch_size=BATCH_SIZE
            )
            pending.clear()
    if pending:
        team_logs.bulk_update(
            pending, ("scope_label", "details"), batch_size=BATCH_SIZE
        )

    workspaces = Workspace.objects.using(database).filter(name_managed=True)
    workspace_batch = []
    for workspace_id in customerless_workspace_ids:
        workspace_batch.append(workspace_id)
        if len(workspace_batch) == BATCH_SIZE:
            workspaces.filter(pk__in=workspace_batch).update(name="")
            workspace_batch.clear()
    if workspace_batch:
        workspaces.filter(pk__in=workspace_batch).update(name="")


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0043_accountactivity_pending_removal_index"),
        ("billing", "0017_libre_cleanup"),
        ("trans", "0127_sanitize_cdn_addon_alert_urls"),
        ("workspaces", "0007_workspace_propagation_scope"),
    ]

    operations = [
        migrations.RunPython(
            clear_customerless_workspace_names, migrations.RunPython.noop
        ),
    ]
