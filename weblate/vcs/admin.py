# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.contrib import admin

from weblate.vcs.github import GitHubAppCredentials, GitHubInstallation
from weblate.wladmin.mixins import SensitiveModelAdmin
from weblate.wladmin.models import WeblateModelAdmin


@admin.register(GitHubInstallation)
class GitHubInstallationAdmin(SensitiveModelAdmin, WeblateModelAdmin):
    workspace_display_field = "workspace"
    list_display = (
        "target_login",
        "workspace_label",
        "hostname",
        "installation_id",
        "enabled",
        "created",
    )
    list_filter = ("enabled", "hostname", "target_type")
    search_fields = (
        "target_login",
        "installation_id",
        "workspace__name",
    )
    autocomplete_fields = ("workspace",)
    readonly_fields = ("created", "repositories_updated")


@admin.register(GitHubAppCredentials)
class GitHubAppCredentialsAdmin(SensitiveModelAdmin, WeblateModelAdmin):
    verify_changeform_reads = True
    list_display = ("app_slug", "hostname", "app_id", "created", "updated")
    search_fields = ("app_slug", "hostname", "app_id")
    readonly_fields = ("created", "updated")
