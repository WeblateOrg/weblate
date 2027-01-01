# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.contrib import admin
from django.utils.translation import gettext_lazy

from weblate.vcs.gitlab import GitLabInstallation
from weblate.wladmin.mixins import SensitiveModelAdmin
from weblate.wladmin.models import WeblateModelAdmin

from .models import Workspace

if TYPE_CHECKING:
    from .models import WorkspaceQuerySet


@admin.register(Workspace)
class WorkspaceAdmin(SensitiveModelAdmin, WeblateModelAdmin):
    list_display = ("workspace_name",)
    search_fields = ("_display_name", "pk")

    def get_queryset(self, request):
        queryset = cast("WorkspaceQuerySet", super().get_queryset(request))
        return queryset.with_display_names().order_by_display_name()

    @admin.display(description=gettext_lazy("Workspace name"), ordering="_display_name")
    def workspace_name(self, workspace: Workspace) -> str:
        return workspace.display_name

    def get_deleted_objects(self, objs, request):
        (
            deleted_objects,
            model_count,
            perms_needed,
            protected,
        ) = super().get_deleted_objects(objs, request)
        # Workspace teams can not be deleted directly, but are owned by the
        # workspace and should be removed together with it.
        perms_needed.discard("Group")
        # Group tokens can require an interactive GitLab Owner authorization.
        protected.extend(
            str(installation)
            for installation in GitLabInstallation.objects.filter(workspace__in=objs)
        )
        return deleted_objects, model_count, perms_needed, protected
