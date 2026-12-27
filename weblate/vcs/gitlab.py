# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse

import httpx2
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Coalesce
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from weblate.trans.signals import user_pre_delete
from weblate.utils.requests import VCS_RESPONSE_SIZE, fetch_validated_url
from weblate.utils.site import get_site_url
from weblate.vcs.base import RepositoryError
from weblate.vcs.git import GitLabRepository, with_git_config
from weblate.vcs.integrations import (
    get_git_basic_auth_header,
    retarget_integration_component,
)
from weblate.vcs.models import Installation, InstallationProvider

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from typing import Any

    from weblate.auth.models import User
    from weblate.trans.models import Component, Project
    from weblate.vcs.git import GitCredentials

GITLAB_ERRORS = (
    httpx2.HTTPError,
    ValidationError,
    ValueError,
    KeyError,
    TypeError,
    OverflowError,
)
BACKEND = "gitlab-integration"


def network_policy() -> dict:
    return {
        "allow_private_targets": not settings.VCS_RESTRICT_PRIVATE,
        "private_allowlist": [
            *settings.VCS_ALLOW_HOSTS,
            *settings.VCS_PRIVATE_ALLOWLIST,
        ],
    }


def group_expiry() -> str:
    return (timezone.now().date() + timedelta(days=365)).isoformat()


class GitLabAppCredentials(models.Model):
    hostname = models.CharField(max_length=255, unique=True)
    client_id = models.CharField(max_length=255)
    client_secret = models.TextField()
    webhook_token = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    version = models.CharField(max_length=100, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.hostname

    def request(
        self,
        method: str,
        path: str,
        token: str = "",
        *,
        params: dict | None = None,
        data: dict | None = None,
        json: dict | None = None,
    ) -> httpx2.Response:
        return fetch_validated_url(
            method,
            f"https://{self.hostname}{path}",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            follow_redirects=False,
            max_response_size=VCS_RESPONSE_SIZE,
            timeout=settings.VCS_API_TIMEOUT,
            **network_policy(),
            params=params,
            data=data,
            json=json,
        )

    def delete_resource(self, path: str, token: str) -> None:
        try:
            self.request("DELETE", path, token)
        except httpx2.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise

    def oauth(self, endpoint: str, **data: str) -> dict:
        response = self.request(
            "POST",
            f"/oauth/{endpoint}",
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                **data,
            },
        )
        return response.json() if response.content else {}

    def pages(self, path: str, token: str, **params: str | int) -> Iterator[dict]:
        page = 1
        while True:
            response = self.request(
                "GET",
                f"/api/v4/{path}",
                token,
                params={**params, "page": page, "per_page": 100},
            )
            items = response.json()
            if not isinstance(items, list):
                raise TypeError
            yield from items
            if not response.headers.get("x-next-page") and len(items) < 100:
                return
            page += 1


class GitLabInstallationManager(models.Manager["GitLabInstallation"]):
    def get_queryset(self) -> models.QuerySet[GitLabInstallation]:
        return super().get_queryset().filter(provider=InstallationProvider.GITLAB)


class GitLabInstallation(Installation):
    affected_components: list[Component]
    objects: ClassVar[GitLabInstallationManager] = GitLabInstallationManager()

    class Meta:
        proxy = True

    def save(self, *args: Any, **kwargs: Any) -> None:  # ruff: ignore[any-type]
        self.hostname = self.hostname.strip().lower()
        self.provider = InstallationProvider.GITLAB
        super().save(*args, **kwargs)

    @property
    def app(self) -> GitLabAppCredentials:
        return GitLabAppCredentials.objects.get(hostname=self.hostname)

    def components(
        self, *, extra_urls: Iterable[str] = ()
    ) -> models.QuerySet[Component]:
        from weblate.trans.models import Component  # ruff: ignore[import-outside-top-level]

        return Component.objects.filter(
            models.Q(
                repo__in=[
                    *(repo["http_url_to_repo"] for repo in self.repositories),
                    *extra_urls,
                ]
            )
            | models.Q(gitlab_binding__installation=self),
            project__workspace_id=self.workspace_id,
            vcs=BACKEND,
        )

    def alert(self) -> None:
        for component in self.components():
            component.add_alert("GitLabAuthorization")

    def get_access_token(self, *, rotate: bool = False) -> str:
        # Both endpoints invalidate the previous secret. Re-read after locking.
        with transaction.atomic():
            credential = GitLabInstallationCredential.objects.select_for_update().get(
                installation=self
            )
            if not self.enabled or credential.status != "active":
                raise ValueError
            if credential.kind == "oauth":
                if credential.refresh_at and timezone.now() < credential.refresh_at:
                    return credential.access_token
            else:
                remaining = credential.expires_at - timezone.now()
                if remaining > timedelta() and (
                    not rotate or remaining >= timedelta(days=30)
                ):
                    return credential.access_token
            try:
                credential.renew(self)
            except httpx2.HTTPStatusError as error:
                if not credential.renewal_rejected(error.response):
                    raise
                credential.status = "needs_reauthorization"
                credential.save(update_fields=["status"])
            else:
                credential.save()
                return credential.access_token
        self.alert()
        raise ValueError

    def refresh_repositories(self, *, rotate: bool = False) -> None:
        token = self.get_access_token(rotate=rotate)
        params = {"archived": "false"}
        if self.target_type == "Group":
            path = f"groups/{self.installation_id}"
            params.update(include_subgroups="true", with_shared="false")
        else:
            path = f"users/{self.installation_id}"
        app = self.app
        try:
            namespace = app.request("GET", f"/api/v4/{path}", token).json()
            if str(namespace["id"]) != self.installation_id:
                raise ValueError
            login = namespace[
                "full_path" if self.target_type == "Group" else "username"
            ]
            self.update_projects(
                app.pages(f"{path}/projects", token, **params), login=login
            )
        except httpx2.HTTPStatusError as error:
            if error.response.status_code in {401, 403, 404}:
                GitLabInstallationCredential.objects.filter(
                    installation=self, access_token=token
                ).update(status="needs_reauthorization")
                self.alert()
            raise

    def update_projects(
        self, items: Iterator[dict], *, login: str | None = None
    ) -> None:
        login = login or self.target_login
        projects = []
        for item in items:
            name = item["path_with_namespace"]
            url = item["http_url_to_repo"]
            if (
                not name.startswith(f"{login}/")
                or url != f"https://{self.hostname}/{name}.git"
                or any(part in {"", ".", ".."} for part in name.split("/"))
                or any(char in name for char in "%?#\\")
                or item.get("archived")
            ):
                continue
            projects.append(
                {
                    "id": int(item["id"]),
                    "path_with_namespace": name,
                    "http_url_to_repo": url,
                    "default_branch": item.get("default_branch") or "main",
                    "visibility": item["visibility"],
                }
            )
        current = {item["id"]: item["http_url_to_repo"] for item in projects}
        with transaction.atomic():
            locked = GitLabInstallation.objects.select_for_update().get(pk=self.pk)
            locked.bind_components(current)
            self.target_login = login
            self.repositories = projects
            self.repositories_updated = timezone.now()
            self.save(
                update_fields=["target_login", "repositories", "repositories_updated"]
            )
        # Repository locks must be taken outside the installation transaction.
        for binding in GitLabProjectBinding.objects.filter(
            installation=self,
            component__project__workspace_id=self.workspace_id,
            component__vcs=BACKEND,
        ).select_related("component"):
            component = binding.component
            url = current.get(binding.project_id)
            if url and (
                component.repo == url or retarget_integration_component(component, url)
            ):
                component.delete_alert("GitLabAuthorization")
            else:
                component.add_alert("GitLabAuthorization")

    def bind_components(self, current: dict[int, str]) -> None:
        """Pin the old ID before a refresh can replace or drop a clone URL."""
        # A project may have moved before this namespace was connected here.
        # Keep the original project ID even if its old URL now belongs to a
        # different project, or the project has already been renamed.
        GitLabProjectBinding.objects.filter(
            component__project__workspace_id=self.workspace_id,
            component__vcs=BACKEND,
            installation__hostname=self.hostname,
            installation__target_type=self.target_type,
            installation__installation_id=self.installation_id,
        ).exclude(installation=self).update(installation=self)
        identities = {url: pk for pk, url in current.items()}
        identities.update(
            {item["http_url_to_repo"]: item["id"] for item in self.repositories}
        )
        unbound = self.components(extra_urls=current.values()).filter(
            gitlab_binding__isnull=True
        )
        GitLabProjectBinding.objects.bulk_create(
            [
                GitLabProjectBinding(
                    component_id=pk, installation=self, project_id=identities[repo]
                )
                for pk, repo in unbound.values_list("pk", "repo")
            ],
            ignore_conflicts=True,
        )

    @property
    def hooked_projects(self) -> set[int]:
        return {hook.project_id for hook in self.gitlab_hooks.all()}

    def create_hook(self, project_id: int, token: str) -> None:
        if not self.enabled or not any(
            repo["id"] == project_id for repo in self.repositories
        ):
            raise ValueError
        if self.gitlab_hooks.filter(project_id=project_id).exists():
            return
        app = self.app
        key = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
        url = get_site_url(
            reverse(
                "integration-webhook",
                args=[app.webhook_token],
                query={"installation": self.pk},
            )
        )
        result = app.request(
            "POST",
            f"/api/v4/projects/{project_id}/hooks",
            token,
            json={
                "url": url,
                "push_events": True,
                "enable_ssl_verification": True,
                "signing_token": key,
            },
        ).json()
        hook_id = result["id"]
        # The project can disappear or another import can win during the POST.
        with transaction.atomic():
            locked = (
                GitLabInstallation.objects.select_for_update()
                .filter(pk=self.pk, enabled=True)
                .first()
            )
            available = locked is not None and any(
                repo["id"] == project_id for repo in locked.repositories
            )
            if available:
                hook, _ = self.gitlab_hooks.get_or_create(
                    project_id=project_id,
                    defaults={"hook_id": hook_id, "signing_token": key},
                )
                if hook.hook_id == hook_id:
                    return
        app.delete_resource(f"/api/v4/projects/{project_id}/hooks/{hook_id}", token)
        if not available:
            raise ValueError

    @transaction.atomic
    def disconnect(self, token: str) -> None:
        GitLabInstallation.objects.select_for_update().get(pk=self.pk)
        credential = GitLabInstallationCredential.objects.select_for_update().get(
            installation=self
        )
        if credential.kind == "oauth" and credential.status == "active":
            token = credential.access_token
        app = self.app
        for hook in self.gitlab_hooks.all():
            app.delete_resource(
                f"/api/v4/projects/{hook.project_id}/hooks/{hook.hook_id}", token
            )
        if credential.kind == "group_token":
            app.delete_resource(
                f"/api/v4/groups/{self.installation_id}/access_tokens/{credential.token_id}",
                token,
            )
        elif credential.access_token:
            app.oauth("revoke", token=credential.access_token)
        self.alert()
        self.delete()


class GitLabProjectBinding(models.Model):
    """Keep the upstream identity through moves and temporary loss of access."""

    component = models.OneToOneField(
        "trans.Component", related_name="gitlab_binding", on_delete=models.CASCADE
    )
    installation = models.ForeignKey(Installation, on_delete=models.CASCADE)
    project_id = models.PositiveBigIntegerField()

    def __str__(self) -> str:
        return str(self.project_id)

    @classmethod
    def move_to_workspace(cls, project: Project) -> None:
        """Transfer pins before disconnecting the old workspace can delete them."""
        if project.workspace_id is None:
            return
        destination = GitLabInstallation.objects.filter(
            workspace_id=project.workspace_id,
            hostname=models.OuterRef("hostname"),
            target_type=models.OuterRef("target_type"),
            installation_id=models.OuterRef("installation_id"),
        )
        # Match the source namespace, retaining the pin on the original
        # installation until the destination connects that namespace.
        source = GitLabInstallation.objects.filter(
            pk=models.OuterRef("installation_id")
        ).annotate(destination_id=models.Subquery(destination.values("pk")))
        cls.objects.filter(component__project=project, component__vcs=BACKEND).update(
            installation_id=Coalesce(
                models.Subquery(source.values("destination_id")), "installation_id"
            )
        )


class GitLabInstallationCredential(models.Model):
    installation = models.OneToOneField(
        Installation, related_name="gitlab_credential", on_delete=models.CASCADE
    )
    kind = models.CharField(
        max_length=16,
        choices=[
            ("group_token", gettext_lazy("Group access token")),
            ("oauth", gettext_lazy("Personal OAuth access")),
        ],
    )
    access_token = models.TextField()
    refresh_token = models.TextField(blank=True)
    expires_at = models.DateTimeField()
    refresh_at = models.DateTimeField(null=True)
    token_id = models.PositiveBigIntegerField(null=True)
    bot_user_id = models.PositiveBigIntegerField(null=True)
    bot_username = models.CharField(max_length=255, blank=True)
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )
    status = models.CharField(
        max_length=32,
        default="active",
        choices=[
            ("active", gettext_lazy("Active")),
            ("needs_reauthorization", gettext_lazy("Reauthorization required")),
            ("revoked", gettext_lazy("Revoked")),
        ],
    )

    def __str__(self) -> str:
        return str(self.installation_id)

    @property
    def access_label(self) -> str:
        kind = self.get_kind_display()
        return f"{kind} ({self.bot_username})" if self.bot_username else kind

    def request_group_token(
        self, app: GitLabAppCredentials, installation: GitLabInstallation
    ) -> None:
        try:
            result = app.request(
                "POST",
                f"/api/v4/groups/{installation.installation_id}/access_tokens",
                self.access_token,
                json={
                    "name": f"Weblate {installation.workspace_id}",
                    "access_level": 30,
                    "scopes": ["api", "write_repository"],
                    "expires_at": group_expiry(),
                },
            )
        except httpx2.HTTPStatusError as error:
            if error.response.status_code not in {403, 404}:
                raise
        else:
            self.set_group(result.json())
            self.bot_username = ""

    def renewal_rejected(self, response: httpx2.Response) -> bool:
        if self.kind == "group_token":
            return response.status_code in {401, 403, 404}
        if response.status_code not in {400, 401, 403}:
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        code = payload.get("error") if isinstance(payload, dict) else None
        return isinstance(code, str) and code in {
            "invalid_grant",
            "access_denied",
            "invalid_token",
        }

    def renew(self, installation: GitLabInstallation) -> None:
        if self.kind == "oauth":
            self.set_oauth(
                installation.app.oauth(
                    "token",
                    grant_type="refresh_token",
                    refresh_token=self.refresh_token,
                )
            )
        else:
            data = installation.app.request(
                "POST",
                f"/api/v4/groups/{installation.installation_id}/access_tokens/self/rotate",
                self.access_token,
                json={"expires_at": group_expiry()},
            ).json()
            self.set_group(data)

    def set_group(self, data: dict) -> None:
        self.kind = "group_token"
        self.token_id = int(data["id"])
        self.access_token = data["token"]
        self.bot_user_id = data["user_id"]
        self.refresh_token = ""
        self.refresh_at = None
        self.expires_at = datetime.fromisoformat(data["expires_at"]).replace(tzinfo=UTC)

    def set_oauth(self, data: dict) -> None:
        self.kind = "oauth"
        self.access_token = data["access_token"]
        self.refresh_token = data["refresh_token"]
        lifetime = timedelta(seconds=int(data["expires_in"]))
        issued = (
            datetime.fromtimestamp(data["created_at"], UTC)
            if "created_at" in data
            else timezone.now()
        )
        self.expires_at = issued + lifetime
        self.refresh_at = self.expires_at - min(lifetime / 10, timedelta(minutes=10))


class GitLabProjectHook(models.Model):
    installation = models.ForeignKey(
        Installation, related_name="gitlab_hooks", on_delete=models.CASCADE
    )
    project_id = models.PositiveBigIntegerField()
    hook_id = models.PositiveBigIntegerField()
    signing_token = models.TextField()

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["installation", "project_id"],
                name="gitlab_installation_project_hook",
            )
        ]

    def __str__(self) -> str:
        return str(self.hook_id)

    def verify(self, headers: Mapping[str, str], body: bytes) -> bool:
        timestamp = headers.get("webhook-timestamp", "")
        event = headers.get("webhook-id", "")
        if (
            not event
            or not timestamp.isascii()
            or not timestamp.isdecimal()
            or len(timestamp) > 12
            or abs(timezone.now().timestamp() - int(timestamp)) > 300
        ):
            return False
        key = base64.b64decode(self.signing_token.removeprefix("whsec_"))
        digest = hmac.digest(
            key, f"{event}.{timestamp}.".encode() + body, hashlib.sha256
        )
        expected = b"v1," + base64.b64encode(digest)
        return any(
            hmac.compare_digest(expected, signature)
            for signature in headers.get("webhook-signature", "").encode().split()
        )


class GitLabIntegrationRepository(GitLabRepository):
    identifier: ClassVar[str] = BACKEND
    name = gettext_lazy("GitLab (via Weblate integration)")
    manual_component_creation = False
    component_clear_fields = ("push", "push_branch")
    component_lock_fields = ("vcs", "repo", *component_clear_fields)
    component_requires_branch = True
    provides_push_credentials = True

    @classmethod
    def is_configured(cls) -> bool:
        # The backend registry is process-wide. Hosts can be added at runtime.
        return True

    @classmethod
    def get_credentials_configuration(cls) -> dict:
        return {}

    @staticmethod
    def resolve(component: Component | None) -> GitLabInstallation:
        if component and component.project_id and component.project.workspace_id:
            parsed = urlparse(component.repo)
            if (
                parsed.scheme == "https"
                and parsed.hostname == parsed.netloc
                and not component.push
                and not component.push_branch
            ):
                # The project ID survives workspace moves. Only credentials
                # and the repository cache must come from the current workspace.
                binding = GitLabProjectBinding.objects.filter(
                    component_id=component.pk,
                    installation__hostname=parsed.hostname,
                )
                installation = (
                    GitLabInstallation.objects.filter(
                        workspace_id=component.project.workspace_id,
                        hostname=parsed.hostname,
                        enabled=True,
                        gitlab_credential__status="active",
                        repositories__contains=[{"http_url_to_repo": component.repo}],
                    )
                    .annotate(
                        bound_project_id=models.Subquery(binding.values("project_id"))
                    )
                    .order_by("-target_login", "pk")
                    .first()
                )
                if installation and (
                    installation.bound_project_id is None
                    or any(
                        item["id"] == installation.bound_project_id
                        and item["http_url_to_repo"] == component.repo
                        for item in installation.repositories
                    )
                ):
                    return installation
        raise RepositoryError(
            0, "GitLab connection unavailable for this workspace and repository"
        )

    @classmethod
    def validate_component(cls, component: Component) -> None:
        try:
            cls.resolve(component)
        except (RepositoryError, ValueError) as error:
            raise ValidationError(
                {
                    "repo": gettext(
                        "Connect this GitLab repository to the project workspace first."
                    )
                }
            ) from error

    def should_use_fork(self, branch: str | None = None) -> bool:
        return False

    def push_target(self, branch: str | None) -> str:
        if self.creates_merge_request() and (not branch or branch == self.branch):
            return self.get_fork_branch_name()
        return branch or ""

    def get_push_revisions(self, branch: str | None = None) -> list[str]:
        return super().get_push_revisions(self.push_target(branch))

    def push(self, branch: str, *, force: bool | None = None) -> str | None:
        self.resolve(self.component)
        branch = self.push_target(branch)
        with self.lock:
            self.config_update(('remote "origin"', "pushurl", None))
            targets = self.execute(
                ["remote", "get-url", "--push", "--all", "origin"],
                remote_op="none",
                merge_err=False,
            )
            if not self.component or targets.splitlines() != [self.component.repo]:
                raise RepositoryError(0, "Unexpected GitLab push destination")
            result = super().push(branch, force=force)
            if branch and branch != self.branch:
                # Single-branch clones do not track pushes to other branches.
                self.execute(
                    [
                        "update-ref",
                        f"refs/remotes/origin/{branch}",
                        f"refs/heads/{self.branch}",
                    ],
                    remote_op="none",
                )
            return result

    def get_credentials_by_hostname(self, hostname: str) -> dict[str, str]:
        installation = self.resolve(self.component)
        if hostname != installation.hostname:
            raise RepositoryError(0, "Unexpected GitLab hostname")
        try:
            token = installation.get_access_token()
        except GITLAB_ERRORS as error:
            raise RepositoryError(0, "GitLab authentication failed") from error
        return {"username": "oauth2", "token": token}

    def _get_auth_environment(self, repo: str) -> dict[str, str]:
        if not self.component or self.component.repo != repo:
            raise RepositoryError(0, "Unexpected GitLab repository")
        credentials = self.get_credentials_by_hostname(urlparse(repo).netloc)
        header = get_git_basic_auth_header("oauth2", credentials["token"])
        return with_git_config(None, (f"http.{repo}.extraHeader", header))

    @classmethod
    def get_remote_branch(cls, _repo: str) -> str:
        raise RepositoryError(0, "GitLab imports require a branch")

    def get_target_project_id(self, credentials: GitCredentials) -> int:
        component = self.component
        if component is None:
            raise RepositoryError(0, "GitLab component required")
        installation = self.resolve(component)
        return next(
            item["id"]
            for item in installation.repositories
            if item["http_url_to_repo"] == component.repo
        )


@receiver(user_pre_delete)
def clear_gitlab_authorizations(instance: User, **kwargs: object) -> None:
    """Personal grants belong to the user. Group bots belong to the workspace."""
    grants = GitLabInstallationCredential.objects.filter(authorized_by=instance)
    grants.filter(kind="oauth").update(
        access_token="",
        refresh_token="",
        status="needs_reauthorization",
        bot_username="",
        bot_user_id=None,
    )
    grants.update(authorized_by=None)
