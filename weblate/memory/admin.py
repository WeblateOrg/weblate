# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib import admin

from weblate.wladmin.models import WeblateModelAdmin
from weblate.workspaces.models import Workspace

from .models import Memory, MemoryScope, MemoryScopeMigrationState

if TYPE_CHECKING:
    from django.db.models import Field
    from django.http import HttpRequest
    from django_stubs_ext import StrOrPromise


@admin.register(Memory)
class MemoryAdmin(admin.ModelAdmin):
    list_display = (
        "source_language",
        "target_language",
        "source",
        "origin",
        "legacy_from_file",
        "legacy_shared",
    )
    search_fields = (
        "source_language__code",
        "target_language__code",
        "source",
        "target",
        "origin",
    )
    list_filter = (
        ("legacy_project", admin.RelatedOnlyFieldListFilter),
        "legacy_shared",
        "legacy_from_file",
    )


class WorkspaceFilter(admin.RelatedOnlyFieldListFilter):
    def field_choices(
        self, field: Field, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, StrOrPromise]]:
        workspace_ids = (
            model_admin.get_queryset(request).order_by().values("workspace_id")
        )
        return [
            (str(workspace.pk), workspace.display_name)
            for workspace in Workspace.objects.filter(pk__in=workspace_ids)
            .with_display_names()
            .order_by_display_name()
        ]


@admin.register(MemoryScope)
class MemoryScopeAdmin(WeblateModelAdmin):
    workspace_display_field = "workspace"
    list_display = (
        "memory",
        "scope",
        "project",
        "workspace_label",
        "source_project",
        "user",
    )
    list_filter = (
        "scope",
        ("project", admin.RelatedOnlyFieldListFilter),
        ("workspace", WorkspaceFilter),
        ("source_project", admin.RelatedOnlyFieldListFilter),
    )


@admin.register(MemoryScopeMigrationState)
class MemoryScopeMigrationStateAdmin(admin.ModelAdmin):
    list_display = ("name", "last_memory_id", "completed", "updated")
