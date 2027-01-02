# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from contextlib import suppress
from datetime import timedelta
from heapq import nsmallest
from io import StringIO
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse
from django.utils.timezone import now
from django.utils.translation import gettext, gettext_lazy

from weblate.trans.alerts.base import (
    AlertCategory,
    AlertSeverity,
    BaseAlert,
    ErrorAlert,
)
from weblate.trans.alerts.registry import register
from weblate.utils.docs import get_doc_url
from weblate.utils.hash import calculate_json_fingerprint
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.vcs.base import (
    AZURE_DEVOPS_SSH_KEY_EXPIRED_MESSAGE,
    GITHUB_FORKING_DISABLED_MESSAGE,
    MERGE_CONFLICT_FILE_LIMIT,
    RepositoryDiagnosis,
    RepositoryDiagnosisCode,
    RepositoryError,
    RepositoryErrorCode,
    RepositoryStructuredError,
    format_stored_repository_error,
    get_repository_error_diagnoses,
)
from weblate.vcs.git import GitRepository, SubversionRepository
from weblate.vcs.params import (
    CreateMergeRequest,
    GitForcePush,
    MergeRequestAutomerge,
    MergeRequestLabels,
    wants_pull_request_customization,
)

if TYPE_CHECKING:
    from weblate.auth.models import User
    from weblate.trans.models.alert import Alert
    from weblate.trans.models.component import Component
    from weblate.vcs.base import RepositoryConflicts


REPOSITORY_FAILURE_ALERTS = frozenset(
    {
        "MergeFailure",
        "RepositoryOperationFailure",
        "PushFailure",
        "UpdateFailure",
        "AutomergeFailure",
        "PullRequestUpdateFailure",
    }
)
REPOSITORY_DIVERGENCE_ALERTS = ("RepositoryOutdated", "RepositoryChanges")
REPOSITORY_BACKLOG_FINGERPRINT = "backlog_fingerprint"
REPOSITORY_DIVERGENCE_DETAILS = frozenset(
    {"commit_count", "repository_owner_id", REPOSITORY_BACKLOG_FINGERPRINT}
)


REPOSITORY_URL_INVALID_ERRORS: frozenset[RepositoryErrorCode] = frozenset(
    {
        "repository_url_invalid",
        "repository_url_parse_invalid",
        "repository_url_parse_failed",
    }
)
REPOSITORY_URL_PRIVATE_ERRORS: frozenset[RepositoryErrorCode] = frozenset(
    {
        "repository_url_backend_unsupported",
        "repository_url_host_not_allowed",
        "repository_url_private_target",
    }
)
REPOSITORY_URL_RESOLUTION_ERRORS: frozenset[RepositoryErrorCode] = frozenset(
    {
        "repository_ssh_destination_unresolved",
        "repository_ssh_destination_unresolved_with_error",
        "repository_url_unresolved",
        "repository_url_unresolved_with_error",
    }
)


def normalize_repository_error_fingerprint(error: str) -> str:
    """Normalize legacy repository URL redaction in alert identities."""
    return error.replace("repository URL", "...")


class RepositoryAlert(BaseAlert):
    category = AlertCategory.VCS
    repository_permissions: tuple[str, ...] = ()

    @classmethod
    def can_user_act_for(
        cls, user: User, component: Component, details: dict[str, Any]
    ) -> bool:
        return super().can_user_act_for(user, component, details) or any(
            user.has_perm(permission, component)
            for permission in cls.repository_permissions
        )


class RepositoryDivergenceAlert(RepositoryAlert):
    link_wide = True

    def __init__(self, instance: Alert, **_details: int | str) -> None:
        super().__init__(instance)

    @classmethod
    def is_relevant(cls, component: Component) -> bool:
        return not component.effective_repo_component.is_repo_local

    @classmethod
    def check_component(cls, component: Component) -> bool | None:
        return None if cls.is_relevant(component) else False

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        return super().get_dismissal_context(
            component,
            {
                key: value
                for key, value in details.items()
                if key not in REPOSITORY_DIVERGENCE_DETAILS
            },
        )

    def get_context(self, user: User) -> dict[str, Any]:
        context = super().get_context(user)
        component = self.instance.component
        if (
            context.get("commit_count") is None
            or context.get("repository_owner_id")
            != (component.linked_component_id or component.pk)
            or not user.has_perm("meta:vcs.status", component)
        ):
            context["commit_count"] = None
        return context


@register
class GitLabAuthorization(RepositoryAlert):
    verbose = gettext_lazy("The GitLab connection needs attention.")
    doc_page = "admin/code-hosting"
    doc_anchor = "gitlab-integration"

    @classmethod
    def get_url(cls, component: Component) -> str:
        workspace_id = component.project.workspace_id
        return (
            reverse("workspace-integrations", args=[workspace_id])
            if workspace_id
            else ""
        )

    @classmethod
    def get_user_url(cls, user: User, component: Component) -> str:
        from weblate.vcs.permissions import installation_workspaces  # ruff: ignore[import-outside-top-level]

        workspace_id = component.project.workspace_id
        if (
            workspace_id is None
            or not installation_workspaces(user).filter(pk=workspace_id).exists()
        ):
            return ""
        return cls.get_url(component)

    def get_context(self, user: User) -> dict[str, Any]:
        context = super().get_context(user)
        context["connections_url"] = self.get_user_url(user, self.instance.component)
        return context


@register
class GitHubAppMigration(RepositoryAlert):
    verbose = gettext_lazy(
        "This component can be migrated to the Weblate GitHub App integration."
    )
    severity = AlertSeverity.INFO
    dismissible = True
    doc_page = "admin/code-hosting"
    doc_anchor = "code-hosting-github-app-migrate"

    @classmethod
    def get_url(cls, component: Component) -> str:
        if component.project.workspace_id is None:
            return ""
        return reverse(
            "github-app-migration",
            kwargs={"workspace_id": component.project.workspace_id},
        )

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        return {
            "details": details,
            "repo": component.repo,
            "vcs": component.vcs,
            "workspace": str(component.project.workspace_id or ""),
        }

    @classmethod
    def check_component(cls, component: Component) -> bool:
        # Imports stay local because alerts are loaded while Django initializes
        # the VCS registry and model modules.
        from weblate.vcs.github import (  # ruff: ignore[import-outside-top-level]
            GITHUB_APP_MIGRATABLE_VCS,
            get_github_repository_identity,
            github_app_is_configured,
        )

        if (
            component.vcs not in GITHUB_APP_MIGRATABLE_VCS
            or component.project.workspace_id is None
        ):
            return False
        identity = get_github_repository_identity(component.repo)
        return identity is not None and github_app_is_configured(identity[0])

    @classmethod
    def get_user_url(cls, user: User, component: Component) -> str:
        # Imports stay local because alerts are loaded while Django initializes
        # the VCS registry and model modules.
        from weblate.vcs.permissions import (  # ruff: ignore[import-outside-top-level]
            user_can_migrate_to_github_app,
        )

        # The migration view is workspace-scoped, so offering the link on the
        # weaker component.edit permission behind can_user_act() would send some
        # users to a page they cannot open.
        return (
            cls.get_url(component)
            if user_can_migrate_to_github_app(user, component.project.workspace_id)
            else ""
        )

    def get_context(self, user: User) -> dict[str, Any]:
        result = super().get_context(user)
        result["migration_url"] = self.get_user_url(user, self.instance.component)
        return result


class RepositoryErrorAlert(ErrorAlert):
    category = AlertCategory.VCS
    repository_permissions: tuple[str, ...] = ()

    def __init__(
        self,
        instance,
        error: str | RepositoryStructuredError,
        diagnoses: list[RepositoryDiagnosis] | None = None,
        repository_owner_id: int | None = None,
    ) -> None:
        self.repository_owner_id = repository_owner_id
        self.stored_error = error
        canonical_error = format_stored_repository_error(error)
        super().__init__(instance, canonical_error)
        self.diagnoses = (
            get_repository_error_diagnoses(canonical_error)
            if diagnoses is None
            else diagnoses
        )

    def can_view_diagnostics(self, user: User | None) -> bool:
        if not self.link_wide:
            return True
        component = self.instance.component
        if self.repository_owner_id != (component.linked_component_id or component.pk):
            # Legacy alerts and alerts retained after relinking lack a trusted owner.
            return False
        return component.linked_component_id is None or (
            user is not None and bool(user.has_perm("meta:vcs.status", component))
        )

    def render(self, user: User) -> str:
        if not self.can_view_diagnostics(user):
            return ""
        return super().render(user)

    def get_context(self, user: User) -> dict[str, Any]:
        result = super().get_context(user)
        result["error"] = format_stored_repository_error(self.stored_error, gettext)
        analysis = result["analysis"]
        if analysis["ssh_host_key_mismatch"] or analysis["ssh_host_key_unverified"]:
            result["contact_form"] = settings.CONTACT_FORM
        if analysis["checkout_unavailable"]:
            owner = self.instance.component.effective_repo_component
            if user.can_access_component(owner):
                result["repository_maintenance_url"] = (
                    f"{owner.get_absolute_url()}#repository"
                )
                result["can_recover_checkout"] = analysis[
                    "checkout_missing"
                ] and user.has_perm("vcs.reset", owner)
        return result

    def has_diagnosis(self, code: RepositoryDiagnosisCode) -> bool:
        """Return whether the alert contains a diagnosis code."""
        return any(diagnosis.get("code") == code for diagnosis in self.diagnoses)

    def get_diagnosis_params(
        self, code: RepositoryDiagnosisCode
    ) -> dict[str, str] | None:
        """Return parameters for the first matching diagnosis."""
        for diagnosis in self.diagnoses:
            if diagnosis.get("code") == code:
                return diagnosis.get("params", {})
        return None

    @property
    def error_code(self) -> RepositoryErrorCode | None:
        if isinstance(self.stored_error, dict):
            return self.stored_error["code"]
        return None

    @property
    def is_repository_url_error(self) -> bool:
        return self.error_code is not None and self.error_code.startswith(
            ("repository_redirect", "repository_ssh_destination_", "repository_url_")
        )

    def get_instance_documentation_url(self, user: User | None = None) -> str:
        if self.is_repository_url_error and self.can_view_diagnostics(user):
            return get_doc_url("vcs", "vcs-repository-url-troubleshooting", user=user)
        return super().get_instance_documentation_url(user)

    def get_analysis(self) -> dict[str, Any]:
        error_code = self.error_code
        checkout_missing = (
            error_code == "repository_checkout_missing"
            or self.has_diagnosis("checkout_missing")
        )
        checkout_invalid = (
            error_code == "repository_checkout_invalid"
            or self.has_diagnosis("checkout_invalid")
        ) and not checkout_missing
        checkout_unavailable = checkout_missing or checkout_invalid
        if checkout_unavailable:
            component = getattr(self.instance, "component", None)
            owner = getattr(component, "effective_repo_component", component)
            try:
                repository_class = getattr(owner, "repository_class", None)
            except ImproperlyConfigured:
                repository_class = None
            supported = (
                isinstance(repository_class, type)
                and issubclass(repository_class, GitRepository)
                and not issubclass(repository_class, SubversionRepository)
            )
            checkout_missing = checkout_missing and supported
            checkout_invalid = checkout_invalid and supported
            checkout_unavailable = checkout_missing or checkout_invalid
        return {
            "checkout_unavailable": checkout_unavailable,
            "checkout_missing": checkout_missing,
            "checkout_invalid": checkout_invalid,
            "ssh_host_key_mismatch": self.has_diagnosis("ssh_host_key_mismatch"),
            "ssh_host_key_unverified": self.has_diagnosis("ssh_host_key_unverified"),
            "redirect": self.has_diagnosis("repository_redirect"),
            "azure_devops_ssh_key_expired": (
                self.has_diagnosis("azure_devops_ssh_key_expired")
                or AZURE_DEVOPS_SSH_KEY_EXPIRED_MESSAGE in self.error
            ),
            "git_lfs_missing_objects": self.has_diagnosis("git_lfs_missing_objects"),
            "repository_url_failure": self.is_repository_url_error,
            "repository_url_backend_unsupported": (
                error_code == "repository_url_backend_unsupported"
            ),
            "repository_url_invalid": error_code in REPOSITORY_URL_INVALID_ERRORS,
            "repository_url_private": error_code in REPOSITORY_URL_PRIVATE_ERRORS,
            "repository_url_redirect": (
                error_code is not None and error_code.startswith("repository_redirect")
            ),
            "repository_url_resolution": (
                error_code in REPOSITORY_URL_RESOLUTION_ERRORS
            ),
            "repository_url_scheme": (
                error_code == "repository_url_scheme_not_allowed"
            ),
        }

    @classmethod
    def get_dismissal_context(
        cls, _component: Component, details: dict[str, Any]
    ) -> dict[str, Any]:
        """Exclude diagnosis metadata from the repository failure identity."""
        identity_details = {
            key: value
            for key, value in details.items()
            if key not in {"diagnoses", "error", "repository_owner_id"}
        }
        if error := details.get("error"):
            identity_details["error"] = normalize_repository_error_fingerprint(
                format_stored_repository_error(error)
            )
        return {"details": identity_details}

    @classmethod
    def can_user_act_for(
        cls, user: User, component: Component, details: dict[str, Any]
    ) -> bool:
        return super().can_user_act_for(user, component, details) or any(
            user.has_perm(permission, component)
            for permission in cls.repository_permissions
        )


@register
class ConflictingRepositorySetup(BaseAlert):
    # Translators: Name of an alert
    verbose = gettext_lazy("Conflicting repository setup.")
    category = AlertCategory.VCS

    def __init__(self, instance, component_ids: list[int]) -> None:
        super().__init__(instance)
        self.component_ids = component_ids

    @staticmethod
    def check_component(component: Component) -> bool | dict | None:
        conflicts = list(
            component.get_conflicting_setup_components().values_list("id", flat=True)
        )
        if conflicts:
            return {"component_ids": conflicts}
        return False

    def get_analysis(self) -> dict[str, Any]:
        return {"repo_link": self.instance.component.get_repo_link_url()}

    def get_context(self, user: User) -> dict[str, Any]:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Component

        result = super().get_context(user)
        result["analysis"]["conflicts"] = list(
            Component.objects.filter(pk__in=self.component_ids)
            .filter_access(user)
            .select_related("project")
            .order_by("project__slug", "slug")
        )
        return result


@register
class MergeFailure(RepositoryErrorAlert):
    # Translators: Name of an alert
    verbose = gettext_lazy("Could not merge the repository.")
    category = AlertCategory.VCS
    link_wide = True
    doc_page = "faq"
    doc_anchor = "merge"
    repository_permissions = ("vcs.update", "vcs.reset")

    def __init__(
        self,
        instance: Alert,
        error: str | RepositoryStructuredError,
        diagnoses: list[RepositoryDiagnosis] | None = None,
        conflicts: RepositoryConflicts | None = None,
        repository_owner_id: int | None = None,
    ) -> None:
        super().__init__(instance, error, diagnoses, repository_owner_id)
        self.conflicts = conflicts

    def get_legacy_conflicts(self) -> RepositoryConflicts:
        """Read the unmerged paths section of previously stored Git status."""
        lines = StringIO(self.error)
        for line in lines:
            if line.strip() == "Unmerged paths:":
                break

        paths = set()
        for line in lines:
            line = line.strip()
            if not line or line.startswith("(use "):
                continue
            status, _, path = line.partition(":")
            if (
                status
                not in {
                    "both deleted",
                    "added by us",
                    "deleted by them",
                    "added by them",
                    "deleted by us",
                    "both added",
                    "both modified",
                }
                or not path.strip()
            ):
                break
            paths.add(path.strip())

        return {
            "paths": nsmallest(MERGE_CONFLICT_FILE_LIMIT, paths),
            "total": len(paths),
        }

    def get_context(self, user: User) -> dict[str, Any]:
        context = super().get_context(user)
        if not any(
            context["analysis"][key]
            for key in ("repository_url_failure", "redirect", "checkout_unavailable")
        ):
            conflicts = self.conflicts
            if conflicts is None:
                conflicts = self.get_legacy_conflicts()
            context["conflicting_files"] = conflicts["paths"]
            context["remaining_conflicts"] = conflicts["total"] - len(
                conflicts["paths"]
            )
        return context

    @classmethod
    def get_dismissal_context(
        cls, component: Component, details: dict[str, Any]
    ) -> dict[str, Any]:
        return super().get_dismissal_context(
            component,
            {key: value for key, value in details.items() if key != "conflicts"},
        )


@register
class RepositoryOperationFailure(RepositoryErrorAlert):
    # Translators: Name of an alert
    verbose = gettext_lazy("Could not recover the repository.")
    category = AlertCategory.VCS
    link_wide = True
    doc_page = "admin/projects"
    doc_anchor = "component-repo"
    repository_permissions = ("vcs.reset",)


class BaseGitFailure(RepositoryErrorAlert):
    category = AlertCategory.VCS
    link_wide = True

    def get_analysis(self) -> dict[str, Any]:
        analysis = super().get_analysis()
        github_pull_request_params = self.get_diagnosis_params(
            "github_pull_request_creation_restricted"
        )
        terminal_disabled = self.has_diagnosis("missing_credentials")
        repo_suggestion = None
        force_push_suggestion = False
        component = self.instance.component
        github_forking_disabled = component.vcs == "github" and (
            self.has_diagnosis("github_forking_disabled")
            or GITHUB_FORKING_DISABLED_MESSAGE in self.error
        )

        if terminal_disabled:
            if component.push:
                if component.push.startswith("https://github.com/"):
                    repo_suggestion = f"git@github.com:{component.push[19:]}"
            elif component.repo.startswith("https://github.com/"):
                repo_suggestion = f"git@github.com:{component.repo[19:]}"

        behind = self.has_diagnosis("branch_behind")
        if behind:
            force_push_suggestion = (
                component.vcs == "git"
                and component.merge_style == "rebase"
                and bool(component.push_branch)
                and not GitForcePush.get_value(component.vcs_params)
            )

        return {
            **analysis,
            "terminal": terminal_disabled,
            "behind": behind,
            "repo_suggestion": repo_suggestion,
            "force_push_suggestion": force_push_suggestion,
            "not_found": self.has_diagnosis("repository_not_found"),
            "permission": self.has_diagnosis("repository_permission"),
            "gerrit": self.has_diagnosis("gerrit_permission"),
            "temporary": self.has_diagnosis("temporary_failure"),
            "github_pull_request_creation_restricted": (
                github_pull_request_params is not None
            ),
            "github_pull_request_creation_restricted_username": (
                github_pull_request_params.get("username")
                if github_pull_request_params
                else None
            ),
            "github_api_credentials_rejected": self.has_diagnosis(
                "github_api_credentials_rejected"
            ),
            "github_pull_request_account_mismatch": self.get_diagnosis_params(
                "github_pull_request_account_mismatch"
            ),
            "github_pull_request_access_unexplained": self.get_diagnosis_params(
                "github_pull_request_access_unexplained"
            ),
            "github_forking_disabled": github_forking_disabled,
        }


@register
class PushFailure(BaseGitFailure):
    # Translators: Name of an alert
    verbose = gettext_lazy("Could not push the repository.")
    repository_permissions = ("vcs.push", "vcs.reset")

    def get_context(self, user: User) -> dict[str, Any]:
        result = super().get_context(user)
        component = self.instance.component
        analysis = result["analysis"]
        if analysis["github_forking_disabled"] and GitHubAppMigration.check_component(
            component
        ):
            analysis["github_app_migration_available"] = True
            result["github_app_migration_url"] = GitHubAppMigration.get_user_url(
                user, component
            )
        return result

    @staticmethod
    def check_component(component: Component) -> bool | dict | None:
        if not component.can_push():
            return False
        return None


@register
class UpdateFailure(BaseGitFailure):
    # Translators: Name of an alert
    verbose = gettext_lazy("Could not update the repository.")
    link_wide = True
    doc_page = "admin/projects"
    doc_anchor = "component-repo"
    repository_permissions = ("vcs.update", "vcs.reset")


@register
class AutomergeFailure(RepositoryErrorAlert):
    """
    Automatic merging of a pull request failed.

    Raised after the changes and the pull request have already landed, so this
    never fails the push itself; it only tells the user that the opt-in
    convenience did not apply.
    """

    # Translators: Name of an alert
    verbose = gettext_lazy("Could not merge the pull request automatically.")
    category = AlertCategory.VCS
    link_wide = True
    doc_page = "vcs"
    doc_anchor = "vcs_params"
    repository_permissions = ("vcs.push",)

    @staticmethod
    def check_component(component: Component) -> bool | dict | None:
        if not MergeRequestAutomerge.get_value(component.vcs_params):
            return False
        return None


@register
class PullRequestUpdateFailure(RepositoryErrorAlert):
    """Pull request labels or assignees could not be applied."""

    # Translators: Name of an alert
    verbose = gettext_lazy("Could not customize the pull request.")
    category = AlertCategory.VCS
    link_wide = True
    doc_page = "vcs"
    doc_anchor = "vcs_params"
    repository_permissions = ("vcs.push",)

    @staticmethod
    def check_component(component: Component) -> bool | dict | None:
        params = component.vcs_params
        if (
            not MergeRequestLabels.supports_vcs(component.vcs)
            or not CreateMergeRequest.get_value(params)
            or not wants_pull_request_customization(params)
        ):
            return False
        return None


@register
class RepositoryOutdated(RepositoryDivergenceAlert):
    # Translators: Name of an alert
    verbose = gettext_lazy("Repository outdated.")
    category = AlertCategory.VCS
    doc_page = "admin/continuous"
    doc_anchor = "update-vcs"
    repository_permissions = ("vcs.update", "vcs.reset")


@register
class RepositoryChanges(RepositoryDivergenceAlert):
    # Translators: Name of an alert
    verbose = gettext_lazy("Repository has changes.")
    category = AlertCategory.VCS
    dismissible = True
    doc_page = "admin/continuous"
    doc_anchor = "push-changes"
    repository_permissions = ("vcs.push", "vcs.reset")
    grace_period = timedelta(days=3)
    cache_timeout = int(timedelta(days=7).total_seconds())

    @staticmethod
    def cache_key(component: Component) -> str:
        return f"repository-push-backlog:{component.pk}"

    @staticmethod
    def push_configuration(component: Component) -> dict[str, Any]:
        return {
            "vcs": component.vcs,
            "repo": component.repo,
            "push": component.push,
            "branch": component.branch,
            "push_branch": component.push_branch,
            "vcs_params": (
                CreateMergeRequest.supports_vcs(component.vcs)
                and CreateMergeRequest.get_value(component.vcs_params)
            ),
            "project_slug": component.project.slug,
            "component_slug": component.slug,
        }

    @classmethod
    def clear(cls, component: Component) -> None:
        cache.delete(cls.cache_key(component))
        component.delete_alert(cls.__name__)

    @classmethod
    def clear_if_pushed(cls, component: Component) -> None:
        if (
            cls.__name__ not in component.all_alerts
            and cache.get(cls.cache_key(component)) is None
        ):
            return
        # A failed status check is not evidence that the backlog drained.
        lock = component.repository.lock
        with (
            suppress(RepositoryError, WeblateLockTimeoutError),
            lock.without_recovery(),
            lock,
        ):
            if not component.repository.needs_push(component.push_branch):
                cls.clear(component)

    @classmethod
    def update_backlog(cls, component: Component) -> None:
        if not component.repository.needs_push(component.push_branch):
            cls.clear(component)
            return

        fingerprint = calculate_json_fingerprint(cls.push_configuration(component))
        cache_key = cls.cache_key(component)
        observation = cache.get(cache_key)
        alert = component.all_alerts.get(cls.__name__)
        current_time = now()
        if observation is not None and observation[0] == fingerprint:
            started = observation[1]
        elif (
            alert is not None
            and alert.details.get(REPOSITORY_BACKLOG_FINGERPRINT) == fingerprint
        ):
            # The alert itself proves that this backlog already passed the grace period.
            started = alert.timestamp - cls.grace_period
        else:
            started = current_time

        if current_time - started >= cls.grace_period:
            component.add_alert(
                cls.__name__,
                commit_count=len(component.repository.get_tracked_outgoing_revisions()),
                repository_owner_id=component.pk,
                backlog_fingerprint=fingerprint,
            )
        elif alert is not None:
            component.delete_alert(cls.__name__)
        cache.set(cache_key, (fingerprint, started), cls.cache_timeout)

    @classmethod
    def get_dismissal_context(cls, component: Component, details: dict) -> dict:
        context = super().get_dismissal_context(component, details)
        if REPOSITORY_BACKLOG_FINGERPRINT not in details:
            # Keep migrated dismissals valid until the daily backlog check replaces them.
            return {
                **context,
                "branch": component.branch,
                "local_revision": component.local_revision,
                "repo": component.repo,
            }
        return {
            **context,
            "repository_owner_id": details.get("repository_owner_id"),
            REPOSITORY_BACKLOG_FINGERPRINT: details[REPOSITORY_BACKLOG_FINGERPRINT],
        }
