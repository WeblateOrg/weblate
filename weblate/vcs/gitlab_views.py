# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.utils.translation import gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from weblate.accounts.utils import (
    has_recent_sensitive_verification,
    sensitive_verification_redirect,
)
from weblate.auth.decorators import management_permission_required
from weblate.trans.component_creation import get_creation_projects
from weblate.trans.views.create import INTEGRATION_IMPORT_VCS_KEY, SESSION_CREATE_KEY
from weblate.utils import messages
from weblate.utils.site import get_site_url
from weblate.vcs.forms import GitLabRegistrationForm
from weblate.vcs.gitlab import (
    BACKEND,
    GITLAB_ERRORS,
    GitLabAppCredentials,
    GitLabInstallation,
    GitLabInstallationCredential,
)
from weblate.vcs.models import InstallationProvider
from weblate.vcs.permissions import (
    installation_workspaces,
    user_can_use_integration_in_workspace,
)
from weblate.vcs.views import get_redirect_url, get_repository_import_project

if TYPE_CHECKING:
    from uuid import UUID

    from django.http import HttpResponse

    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.workspaces.models import Workspace


def callback_url() -> str:
    return get_site_url(reverse("gitlab-callback"))


@sensitive_post_parameters("client_secret")
@management_permission_required("management.configure")
def register(request: AuthenticatedHttpRequest) -> HttpResponse:
    initial = {}
    if request.method == "GET" and request.GET.get("host"):
        app = get_object_or_404(GitLabAppCredentials, hostname=request.GET["host"])
        initial = {"hostname": app.hostname, "client_id": app.client_id}
    form = GitLabRegistrationForm(
        request.POST if request.method == "POST" else None, initial=initial
    )
    if request.method == "POST" and form.is_valid():
        if not has_recent_sensitive_verification(request):
            return sensitive_verification_redirect(request, reverse("gitlab-register"))
        GitLabAppCredentials.objects.update_or_create(
            hostname=form.cleaned_data["hostname"], defaults=form.cleaned_data
        )
        messages.success(request, gettext("GitLab application saved."))
        return redirect("manage-github-accounts")
    return render(
        request, "vcs/gitlab_register.html", {"form": form, "callback": callback_url()}
    )


@management_permission_required("management.configure")
@require_POST
def remove_app(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    if not has_recent_sensitive_verification(request):
        return sensitive_verification_redirect(
            request, reverse("manage-github-accounts")
        )
    with transaction.atomic():
        app = get_object_or_404(GitLabAppCredentials.objects.select_for_update(), pk=pk)
        if GitLabInstallation.objects.filter(hostname=app.hostname).exists():
            messages.error(request, gettext("Remove connected accounts first."))
        else:
            app.delete()
            messages.success(
                request, gettext("GitLab application credentials removed.")
            )
    return redirect("manage-github-accounts")


def workspace_for(
    request: AuthenticatedHttpRequest, workspace_id: UUID | str
) -> Workspace:
    return get_object_or_404(installation_workspaces(request.user), pk=workspace_id)


def back(
    request: AuthenticatedHttpRequest, workspace: Workspace, next_url: str = ""
) -> HttpResponse:
    return redirect(
        get_redirect_url(
            request,
            reverse("workspace-integrations", args=[workspace.pk]),
            next_url=next_url,
        )
    )


def authorize(
    request: AuthenticatedHttpRequest,
    workspace: Workspace,
    app: GitLabAppCredentials,
    action: str = "connect",
    pk: int | None = None,
    project_id: int | None = None,
    destination: dict | None = None,
) -> HttpResponse:
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    request.session["gitlab_state"] = [
        nonce,
        verifier,
        destination,
        request.POST.get("next", ""),
    ]
    state = signing.dumps(
        [nonce, request.user.pk, str(workspace.pk), app.pk, action, pk, project_id],
        salt="gitlab",
    )
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    query = urlencode(
        {
            "client_id": app.client_id,
            "redirect_uri": callback_url(),
            "response_type": "code",
            "scope": "api write_repository",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return redirect(f"https://{app.hostname}/oauth/authorize?{query}")


@login_required
@require_POST
def connect(
    request: AuthenticatedHttpRequest, workspace_id: UUID, app_id: int
) -> HttpResponse:
    return authorize(
        request,
        workspace_for(request, workspace_id),
        get_object_or_404(GitLabAppCredentials, pk=app_id),
    )


def owner_groups(app: GitLabAppCredentials, token: str) -> dict[str, str]:
    return {
        str(group["id"]): group["full_path"]
        for group in app.pages("groups", token, min_access_level=50)
    }


@login_required
@never_cache
@require_GET
def callback(request: AuthenticatedHttpRequest) -> HttpResponse:
    try:
        nonce, user_id, workspace_id, app_id, action, pk, project_id = signing.loads(
            request.GET.get("state", ""), salt="gitlab", max_age=600
        )
    except signing.BadSignature as error:
        raise PermissionDenied from error
    saved = request.session.get("gitlab_state")
    if (
        not saved
        or nonce != saved[0]
        or user_id != request.user.pk
        or not cache.add(f"gitlab-used:{nonce}", True, 600)
    ):
        raise PermissionDenied
    next_url = saved[3]
    del request.session["gitlab_state"]
    workspace = workspace_for(request, workspace_id)
    app = get_object_or_404(GitLabAppCredentials, pk=app_id)
    if not request.GET.get("code"):
        messages.error(request, gettext("GitLab authorization was cancelled."))
        return back(request, workspace, next_url)
    try:
        return complete_authorization(
            request,
            workspace,
            app,
            saved[1],
            action,
            pk,
            project_id,
            nonce,
            destination=saved[2],
            next_url=next_url,
        )
    except GITLAB_ERRORS:
        messages.error(
            request,
            gettext(
                "GitLab authorization failed. Check the application settings and try again."
            ),
        )
        return back(request, workspace, next_url)


def complete_authorization(
    request: AuthenticatedHttpRequest,
    workspace: Workspace,
    app: GitLabAppCredentials,
    verifier: str,
    action: str,
    pk: int | None,
    project_id: int | None,
    nonce: str,
    *,
    destination: dict | None,
    next_url: str,
) -> HttpResponse:
    grant = app.oauth(
        "token",
        grant_type="authorization_code",
        code=request.GET["code"],
        redirect_uri=callback_url(),
        code_verifier=verifier,
    )
    token = grant["access_token"]
    version = app.request("GET", "/api/v4/version", token).json()["version"]
    if tuple(map(int, version.split(".")[:2])) < (19, 1):
        messages.error(
            request, gettext("This integration requires GitLab 19.1 or later.")
        )
        return back(request, workspace, next_url)
    app.version = version
    app.save(update_fields=["version"])
    if action != "connect":
        installation = get_object_or_404(
            GitLabInstallation, workspace=workspace, hostname=app.hostname, pk=pk
        )
        if action == "disconnect":
            if not has_recent_sensitive_verification(request):
                raise PermissionDenied
            installation.disconnect(token)
            messages.success(request, gettext("GitLab account removed."))
            return back(request, workspace, next_url)
        if project_id is None:
            raise PermissionDenied
        return start_import(request, installation, project_id, destination, token)
    user = app.request("GET", "/api/v4/user", token).json()
    groups = owner_groups(app, token)
    # Keep temporary secrets out of the browser, including cookie-backed sessions.
    cache.set(
        f"gitlab-grant:{nonce}",
        (
            app.pk,
            request.user.pk,
            str(workspace.pk),
            grant,
            user["id"],
            user["username"],
            groups,
            next_url,
        ),
        300,
    )
    request.session["gitlab_grant"] = nonce
    return render(
        request,
        "vcs/gitlab_namespace.html",
        {
            "groups": groups,
            "hostname": app.hostname,
            "username": user["username"],
            "nonce": nonce,
            "workspace": workspace,
        },
    )


@login_required
@require_POST
def select_namespace(request: AuthenticatedHttpRequest) -> HttpResponse:
    nonce = request.session.pop("gitlab_grant", None)
    if not nonce or nonce != request.POST.get("nonce"):
        raise PermissionDenied
    key = f"gitlab-grant:{nonce}"
    pending = cache.get(key)
    if not pending or not cache.delete(key):
        raise PermissionDenied
    app_id, user_id, workspace_id, grant, gitlab_id, username, groups, next_url = (
        pending
    )
    if user_id != request.user.pk:
        raise PermissionDenied
    workspace = workspace_for(request, workspace_id)
    app = get_object_or_404(GitLabAppCredentials, pk=app_id)
    target = request.POST.get("namespace")
    personal = target == "personal"
    if not target or (not personal and target not in groups):
        raise PermissionDenied
    try:
        save_connection(
            request, app, workspace, grant, gitlab_id, username, target, groups
        )
    except GITLAB_ERRORS:
        messages.error(
            request,
            gettext(
                "Could not complete the GitLab connection. Check access and refresh the repository list."
            ),
        )
    return back(request, workspace, next_url)


def save_connection(
    request: AuthenticatedHttpRequest,
    app: GitLabAppCredentials,
    workspace: Workspace,
    grant: dict,
    gitlab_id: int,
    username: str,
    target: str,
    groups: dict[str, str],
) -> None:
    personal = target == "personal"
    remote_id = str(gitlab_id) if personal else target
    login = username if personal else groups[target]
    target_type = "User" if personal else "Group"
    lookup: dict = {
        "workspace": workspace,
        "hostname": app.hostname,
        "installation_id": remote_id,
        "target_type": target_type,
        "provider": InstallationProvider.GITLAB,
    }
    token = grant["access_token"]
    if not personal and owner_groups(app, token).get(target) != login:
        raise PermissionDenied
    # Serialize connect and upgrade before creating a remote bot.
    with transaction.atomic():
        app = get_object_or_404(
            GitLabAppCredentials.objects.select_for_update(), pk=app.pk
        )
        installation, created = (
            GitLabInstallation.objects.select_for_update().get_or_create(
                **lookup, defaults={"target_login": login}
            )
        )
        credential = GitLabInstallationCredential(
            installation=installation,
            authorized_by=request.user,
            bot_user_id=gitlab_id,
            bot_username=username,
        )
        if not created:
            previous = GitLabInstallationCredential.objects.select_for_update().get(
                installation=installation
            )
            if previous.kind == "group_token" and previous.status == "active":
                messages.error(
                    request, gettext("This GitLab connection already exists.")
                )
                return
            credential.pk = previous.pk
            installation.target_login = login
            installation.enabled = True
            installation.save(update_fields=["target_login", "enabled"])
        credential.set_oauth(grant)
        if not personal:
            credential.request_group_token(app, installation)
        credential.save()
    messages.success(request, gettext("GitLab account connected."))
    if credential.kind == "group_token":
        try:
            username = app.request(
                "GET", "/api/v4/user", credential.access_token
            ).json()["username"]
        except GITLAB_ERRORS:
            messages.warning(
                request, gettext("Could not retrieve the GitLab bot username.")
            )
        else:
            GitLabInstallationCredential.objects.filter(
                pk=credential.pk, access_token=credential.access_token
            ).update(bot_username=username)
    try:
        installation.refresh_repositories()
    except GITLAB_ERRORS:
        messages.warning(
            request,
            gettext(
                "Could not load GitLab repositories. Check access and refresh the repository list."
            ),
        )


def start_import(
    request: AuthenticatedHttpRequest,
    installation: GitLabInstallation,
    project_id: int,
    destination: dict | None,
    token: str | None = None,
) -> HttpResponse:
    repo = next(
        (item for item in installation.repositories if item["id"] == project_id), None
    )
    if (
        not repo
        or not installation.enabled
        or installation.gitlab_credential.status != "active"
    ):
        raise PermissionDenied
    if token:
        try:
            installation.create_hook(project_id, token)
        except GITLAB_ERRORS:
            messages.warning(
                request,
                gettext(
                    "GitLab could not create the webhook. Periodic updates remain available."
                ),
            )
    name = repo["path_with_namespace"].rsplit("/", 1)[1]
    params = {
        "repo": repo["http_url_to_repo"],
        "branch": repo["default_branch"],
        "vcs": BACKEND,
        "name": name,
        "slug": slugify(name),
        INTEGRATION_IMPORT_VCS_KEY: BACKEND,
    }
    params.update(destination or {})
    request.session[SESSION_CREATE_KEY] = params
    return redirect(reverse("create-component-vcs", query={SESSION_CREATE_KEY: 1}))


@login_required
@require_POST
def manage(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    installation = get_object_or_404(
        GitLabInstallation.objects.select_related("workspace", "gitlab_credential"),
        pk=pk,
    )
    workspace = installation.workspace
    next_url = request.POST.get("next", "")
    action = request.POST.get("action")
    if action == "import" and user_can_use_integration_in_workspace(
        request.user, workspace
    ):
        destination: dict = {}
        projects = get_creation_projects(request.user).filter(workspace=workspace)
        project, category = get_repository_import_project(request, projects)
        if project is not None:
            destination["project"] = project.pk
        if category:
            destination["category"] = category
        project_id = request.POST.get("project", "")
        if not any(str(item["id"]) == project_id for item in installation.repositories):
            raise PermissionDenied
        if (
            installation.gitlab_hooks.filter(project_id=project_id).exists()
            or not installation_workspaces(request.user)
            .filter(pk=workspace.pk)
            .exists()
        ):
            return start_import(request, installation, int(project_id), destination)
        if installation.gitlab_credential.kind == "group_token":
            return authorize(
                request,
                workspace,
                installation.app,
                "import",
                pk,
                int(project_id),
                destination,
            )
        try:
            return start_import(
                request,
                installation,
                int(project_id),
                destination,
                installation.get_access_token(),
            )
        except GITLAB_ERRORS:
            messages.error(request, gettext("Reconnect GitLab to renew access."))
            return back(request, workspace, next_url)
    workspace_for(request, workspace.pk)
    if action == "disconnect":
        if not has_recent_sensitive_verification(request):
            return sensitive_verification_redirect(
                request, reverse("workspace-integrations", args=[workspace.pk])
            )
        if (
            installation.gitlab_credential.kind == "group_token"
            or installation.gitlab_credential.status != "active"
        ):
            return authorize(request, workspace, installation.app, "disconnect", pk)
    if action not in {"refresh", "disconnect"}:
        raise PermissionDenied
    try:
        if action == "refresh":
            installation.refresh_repositories()
        else:
            installation.disconnect(installation.get_access_token())
    except GITLAB_ERRORS:
        messages.error(
            request,
            gettext(
                "GitLab could not complete the operation. Check your permissions and try again."
            ),
        )
    else:
        messages.success(
            request,
            gettext("Repository list refreshed.")
            if action == "refresh"
            else gettext("GitLab account removed."),
        )
    return back(request, workspace, next_url)
