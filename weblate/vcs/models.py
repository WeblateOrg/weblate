# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, ClassVar

from appconf import AppConf
from django.db import models
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy

from weblate.utils.classloader import ClassLoader

from .base import Repository
from .defaults import (
    DEFAULT_AZURE_DEVOPS_CREDENTIALS,
    DEFAULT_BITBUCKETCLOUD_CREDENTIALS,
    DEFAULT_BITBUCKETSERVER_CREDENTIALS,
    DEFAULT_GITEA_CREDENTIALS,
    DEFAULT_GITHUB_CREDENTIALS,
    DEFAULT_GITLAB_CREDENTIALS,
    DEFAULT_PAGURE_CREDENTIALS,
    DEFAULT_SSH_EXTRA_ARGS,
    DEFAULT_VCS_ALLOW_HOSTS,
    DEFAULT_VCS_ALLOW_SCHEMES,
    DEFAULT_VCS_API_DELAY,
    DEFAULT_VCS_API_TIMEOUT,
    DEFAULT_VCS_BACKENDS,
    DEFAULT_VCS_CLONE_DEPTH,
    DEFAULT_VCS_PRIVATE_ALLOWLIST,
    DEFAULT_VCS_RESTRICT_PRIVATE,
)
from .worktree import Phase

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


class GitWorktreeUpdate(models.Model):
    """Recovery state for a branch update, keyed by its repository lock."""

    lock_name = models.CharField(max_length=100, primary_key=True)
    operation_id = models.UUIDField()
    path_fingerprint = models.CharField(max_length=64)
    branch = models.TextField()
    original_revision = models.CharField(max_length=64)
    result_revision = models.CharField(max_length=64, blank=True)
    legacy_checkout = models.BooleanField(default=False)
    phase = models.CharField(
        max_length=10, choices=[(phase.value, phase.name.title()) for phase in Phase]
    )

    def __str__(self) -> str:
        return str(self.operation_id)


class InstallationProvider(models.TextChoices):
    """Code-hosting providers that can own an :class:`Installation`."""

    GITHUB = "github", gettext_lazy("GitHub")
    GITLAB = "gitlab", gettext_lazy("GitLab")


class Installation(models.Model):
    """
    Generic code-hosting integration connecting a workspace to a remote account.

    The fields here are provider-agnostic: a provider-issued installation id, the
    account it targets, the host it lives on, and a cached repository list.
    Provider-specific authentication and API behaviour lives in proxy subclasses
    such as :class:`weblate.vcs.github.GitHubInstallation`; the ``provider``
    discriminator records which one owns each row so those proxies can scope
    their queries.
    """

    provider = models.CharField(
        max_length=20,
        choices=InstallationProvider,
        default=InstallationProvider.GITHUB,
        verbose_name=gettext_lazy("Provider"),
    )
    installation_id = models.CharField(
        max_length=50,
        verbose_name=gettext_lazy("Installation ID"),
    )
    target_type = models.CharField(
        max_length=20,
        verbose_name=gettext_lazy("Target type"),
        help_text=gettext_lazy("Organization or User"),
    )
    target_login = models.CharField(
        max_length=255,
        verbose_name=gettext_lazy("Target login"),
        help_text=gettext_lazy("Hosting organization or user login"),
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="installations",
        verbose_name=gettext_lazy("Workspace"),
    )
    hostname = models.CharField(
        max_length=255,
        default="github.com",
        verbose_name=gettext_lazy("Hostname"),
    )
    enabled = models.BooleanField(default=True)
    created = models.DateTimeField(auto_now_add=True)
    repositories = models.JSONField(
        default=list,
        blank=True,
        verbose_name=gettext_lazy("Available repositories"),
    )
    repositories_updated = models.DateTimeField(null=True, blank=True)

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = gettext_lazy("code-hosting installation")
        verbose_name_plural = gettext_lazy("code-hosting installations")
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("provider", "hostname", "installation_id", "workspace"),
                condition=~models.Q(provider=InstallationProvider.GITLAB),
                name="vcs_unique_installation",
            ),
            models.UniqueConstraint(
                fields=("hostname", "target_type", "installation_id", "workspace"),
                condition=models.Q(provider=InstallationProvider.GITLAB),
                name="vcs_unique_gitlab_namespace",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.target_login} ({self.hostname}/{self.installation_id})"


class PendingInstallation(models.Model):
    """
    Signed provider webhook payload waiting for workspace authorization.

    Rows here are intentionally not workspace-scoped. A provider webhook can
    arrive before the redirect that proves which Weblate workspace may use the
    installation. Provider-specific setup code replays the payload only after
    that authority is validated.
    """

    provider = models.CharField(
        max_length=20,
        choices=InstallationProvider,
        verbose_name=gettext_lazy("Provider"),
    )
    hostname = models.CharField(
        max_length=255,
        verbose_name=gettext_lazy("Hostname"),
    )
    installation_id = models.CharField(
        max_length=50,
        verbose_name=gettext_lazy("Installation ID"),
    )
    payload = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=gettext_lazy("Webhook payload"),
    )
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = gettext_lazy("pending code-hosting installation")
        verbose_name_plural = gettext_lazy("pending code-hosting installations")
        unique_together = (("provider", "hostname", "installation_id"),)

    def __str__(self) -> str:
        return f"{self.provider}:{self.hostname}/{self.installation_id}"


# Import provider-specific proxies so Django registers them with the VCS app
# during app loading, regardless of backend-registry import order.  Placed after
# Installation so github.py can import it back without a circular-import failure.
import_module("weblate.vcs.github")
import_module("weblate.vcs.gitlab")


class VCSConf(AppConf):
    VCS_BACKENDS = DEFAULT_VCS_BACKENDS
    VCS_CLONE_DEPTH = DEFAULT_VCS_CLONE_DEPTH
    VCS_API_DELAY = DEFAULT_VCS_API_DELAY
    VCS_API_TIMEOUT = DEFAULT_VCS_API_TIMEOUT
    VCS_ALLOW_SCHEMES: ClassVar[set[str]] = set(DEFAULT_VCS_ALLOW_SCHEMES)
    VCS_ALLOW_HOSTS: ClassVar[set[str]] = set(DEFAULT_VCS_ALLOW_HOSTS)
    VCS_PRIVATE_ALLOWLIST: ClassVar[list[str]] = list(DEFAULT_VCS_PRIVATE_ALLOWLIST)
    VCS_RESTRICT_PRIVATE = DEFAULT_VCS_RESTRICT_PRIVATE

    # GitHub username for sending pull requests
    GITHUB_CREDENTIALS: ClassVar[dict] = dict(DEFAULT_GITHUB_CREDENTIALS)

    # Azure DevOps username for sending pull requests
    AZURE_DEVOPS_CREDENTIALS: ClassVar[dict] = dict(DEFAULT_AZURE_DEVOPS_CREDENTIALS)

    # GitLab username for sending merge requests
    GITLAB_CREDENTIALS: ClassVar[dict] = dict(DEFAULT_GITLAB_CREDENTIALS)

    # Pagure username for sending merge requests
    PAGURE_CREDENTIALS: ClassVar[dict] = dict(DEFAULT_PAGURE_CREDENTIALS)

    # Gitea username for sending pull requests
    GITEA_CREDENTIALS: ClassVar[dict] = dict(DEFAULT_GITEA_CREDENTIALS)

    # Bitbucket username for sending pull requests
    BITBUCKETSERVER_CREDENTIALS: ClassVar[dict] = dict(
        DEFAULT_BITBUCKETSERVER_CREDENTIALS
    )

    # Bitbucket username for sending pull requests
    BITBUCKETCLOUD_CREDENTIALS: ClassVar[dict] = dict(
        DEFAULT_BITBUCKETCLOUD_CREDENTIALS
    )

    SSH_EXTRA_ARGS = DEFAULT_SSH_EXTRA_ARGS

    class Meta:
        prefix = ""


class VcsClassLoader(ClassLoader):
    def __init__(self) -> None:
        super().__init__(
            "VCS_BACKENDS",
            construct=False,
            base_class=Repository,
            dependent_settings=(
                "AZURE_DEVOPS_CREDENTIALS",
                "BITBUCKETCLOUD_CREDENTIALS",
                "BITBUCKETSERVER_CREDENTIALS",
                "GITEA_CREDENTIALS",
                "GITHUB_CREDENTIALS",
                "GITLAB_CREDENTIALS",
                "PAGURE_CREDENTIALS",
            ),
        )

    def get_unfiltered_choices(self) -> list[tuple[str, StrOrPromise]]:
        result = self.get_unfiltered_data()
        return [(x, result[x].name) for x in sorted(result)]

    def get_unfiltered_data(self) -> dict[str, type[Repository]]:
        return super().load_data()

    def load_data(self) -> dict[str, type[Repository]]:
        result = self.get_unfiltered_data()

        for key, vcs in list(result.items()):
            missing_commands = vcs.get_missing_commands()
            if missing_commands:
                self.errors[str(vcs.name)] = (
                    f"Command not found: {', '.join(missing_commands)}"
                )
                result.pop(key)
            elif not vcs.is_configured():
                result.pop(key)

        return result

    @cached_property
    def git_based(self) -> set[str]:
        # ruff: ignore[import-outside-top-level]
        from weblate.vcs.git import GitRepository

        return {
            vcs.get_identifier()
            for vcs in self.values()
            if issubclass(vcs, GitRepository)
        }

    @cached_property
    def unfiltered_git_based(self) -> set[str]:
        """Classify existing Git backends even when currently unavailable."""
        # ruff: ignore[import-outside-top-level]
        from weblate.vcs.git import GitRepository

        return {
            identifier
            for identifier, backend in self.unfiltered_data.items()
            if issubclass(backend, GitRepository)
        }

    def allowed_component_vcs_choices(self, current_vcs: str | None = None) -> set[str]:
        """Return backends offered by generic component creation or settings."""
        if current_vcs is None:
            return {
                identifier
                for identifier, backend in self.items()
                if backend.manual_component_creation
            }
        if current_vcs not in self.unfiltered_git_based:
            return {current_vcs}
        return {current_vcs} | {
            identifier
            for identifier in self.git_based
            if self[identifier].manual_component_creation
        }

    @cached_property
    def merge_request_based(self) -> set[str]:
        # ruff: ignore[import-outside-top-level]
        from weblate.vcs.git import GitMergeRequestBase

        return {
            vcs.get_identifier()
            for vcs in self.values()
            if issubclass(vcs, GitMergeRequestBase)
        }

    @cached_property
    def unfiltered_data(self) -> dict[str, type[Repository]]:
        """
        Load all backends listed in the setting, including unconfigured ones.

        :attr:`data` hides backends whose credentials are not set up, which
        makes it unsuitable for scoping and validating VCS parameters: those
        have to give the same answer regardless of credentials.
        """
        return super().load_data()

    def get_unfiltered(self, key: str) -> type[Repository] | None:
        return self.unfiltered_data.get(key)

    @cached_property
    def unfiltered_merge_request_based(self) -> set[str]:
        """List merge request backends regardless of their configuration."""
        # ruff: ignore[import-outside-top-level]
        from weblate.vcs.git import GitMergeRequestBase

        return {
            identifier
            for identifier, vcs in self.unfiltered_data.items()
            if issubclass(vcs, GitMergeRequestBase)
        }


# Initialize VCS list
VCS_REGISTRY = VcsClassLoader()
