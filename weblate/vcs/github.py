# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Weblate GitHub app authentication and API utilities."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
import uuid
from collections import defaultdict
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import quote, urlencode, urlparse

import httpx2
import jwt
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy

from weblate.trans.hooks.repository import (
    normalize_full_name,
    parse_repo_url,
    repo_connection,
    repo_is_scp_like,
    repo_path,
)
from weblate.utils.errors import report_error
from weblate.utils.requests import VCS_RESPONSE_SIZE, async_fetch_validated_url
from weblate.vcs.base import RepositoryInternalError, RepositoryRedirectError
from weblate.vcs.git import GithubRepository, with_git_config
from weblate.vcs.models import Installation, InstallationProvider

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

    from django_stubs_ext import StrOrPromise

    from weblate.trans.models import Component
    from weblate.workspaces.models import Workspace

logger = logging.getLogger(__name__)

# Installation tokens are valid for 1 hour; cache for 50 minutes
TOKEN_CACHE_TTL = 50 * 60
# GitHub enforces a 10-minute maximum on App JWTs
JWT_MAX_LIFETIME = 9 * 60

# The installation is gone (404/410), suspended (403) or the App credentials are
# no longer accepted (401); there is nothing left to uninstall
GITHUB_UNINSTALL_UNREACHABLE_STATUSES = frozenset({401, 403, 404, 410})

# Permissions and manifest-selectable events Weblate needs when registering a
# GitHub App via the manifest flow. GitHub delivers App lifecycle events such as
# ``installation`` and ``installation_repositories`` to every App webhook
# automatically, so requesting them in ``default_events`` makes GitHub reject the
# manifest instead of enabling anything extra.
GITHUB_APP_MANIFEST_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "metadata": "read",
    "organization_administration": "read",
    "pull_requests": "write",
}
GITHUB_APP_MANIFEST_EVENTS: tuple[str, ...] = (
    "installation_target",
    "meta",
    "push",
    "repository",
)
# GitHub rejects App names longer than this; mirror the limit on our side so
# users see the constraint up front and the manifest is always accepted.
GITHUB_APP_NAME_MAX_LENGTH = 34
GITHUB_APP_MIGRATABLE_VCS: frozenset[str] = frozenset({"git", "github"})


def normalize_github_app_hostname(hostname: str) -> str:
    """Normalize GitHub hostnames to the web host used by installations."""
    normalized = hostname.strip().lower()
    if normalized == "api.github.com":
        return "github.com"
    return normalized


def get_github_repository_full_name(full_name: str | None) -> str | None:
    """
    Normalize an ``owner/repository`` pair usable in a GitHub repository URL.

    GitHub full names are always exactly two path segments and the segments are
    interpolated into clone URLs, so relative path segments are rejected here
    rather than at each call site.
    """
    normalized = normalize_full_name(full_name)
    if normalized is None or normalized.count("/") != 1:
        return None
    if any(part in {".", ".."} for part in normalized.split("/")):
        return None
    return normalized


def get_github_repository_identity(repository: str) -> tuple[str, str] | None:
    """Return the normalized host and full name for a GitHub repository URL."""
    parsed = parse_repo_url(repository)
    if parsed is None or (
        parsed.hostname is not None
        and parsed.scheme not in {"git", "http", "https", "ssh"}
    ):
        return None
    if parsed.hostname is None and not repo_is_scp_like(repository):
        return None
    hostname, _username, _port, _is_ssh_url = repo_connection(repository)
    full_name = get_github_repository_full_name(repo_path(repository))
    if hostname is None or full_name is None:
        return None
    return normalize_github_app_hostname(hostname), full_name


def get_github_repository_clone_url(hostname: str, repository: dict) -> str | None:
    """Return a validated canonical HTTPS clone URL from cached GitHub data."""
    hostname = normalize_github_app_hostname(hostname)
    full_name = get_github_repository_full_name(repository.get("full_name"))
    if full_name is None:
        return None

    clone_url = repository.get("clone_url")
    if isinstance(clone_url, str):
        parsed = urlparse(clone_url)
        identity = get_github_repository_identity(clone_url)
        try:
            port = parsed.port
        except ValueError:
            port = None
        valid_clone_url = (
            parsed.scheme == "https"
            and parsed.username is None
            and parsed.password is None
            and port is None
            and not parsed.params
            and not parsed.query
            and not parsed.fragment
        )
        matching_identity = (
            identity is not None
            and identity[0] == hostname
            and identity[1] == full_name
        )
        if valid_clone_url and matching_identity:
            return clone_url

    return f"https://{hostname}/{full_name}.git"


def normalize_github_callback_code(code: str) -> str:
    """Return a stripped GitHub callback code safe for GitHub API calls."""
    if not isinstance(code, str):
        msg = "GitHub callback code must be a string"
        raise TypeError(msg)
    code = code.strip()
    if not code or code in {".", ".."}:
        msg = "GitHub callback code must be a non-empty token"
        raise ValueError(msg)
    return code


def normalize_github_installation_id(installation_id: str | int) -> str:
    """Return a canonical GitHub installation ID string."""
    if isinstance(installation_id, bool):
        msg = "GitHub installation ID must be a positive integer"
        raise TypeError(msg)
    if isinstance(installation_id, int):
        if installation_id <= 0:
            msg = "GitHub installation ID must be a positive integer"
            raise ValueError(msg)
        return str(installation_id)
    if not isinstance(installation_id, str):
        msg = "GitHub installation ID must be a string or integer"
        raise TypeError(msg)

    try:
        value = int(installation_id.strip(), 10)
    except ValueError as error:
        msg = "GitHub installation ID must be a positive integer"
        raise ValueError(msg) from error

    if value <= 0:
        msg = "GitHub installation ID must be a positive integer"
        raise ValueError(msg)
    return str(value)


def get_github_app_configurations() -> dict[str, GitHubAppCredentials]:
    """
    Return configured Weblate GitHub app credentials keyed by normalized hostname.

    GitHub Apps are registered through the manifest flow and stored in the
    database (:class:`GitHubAppCredentials`); there is no settings-based
    configuration.
    """
    return {row.hostname: row for row in GitHubAppCredentials.objects.all()}


async def aget_github_app_configurations() -> dict[str, GitHubAppCredentials]:
    """Asynchronously return configured GitHub apps keyed by hostname."""
    return {row.hostname: row async for row in GitHubAppCredentials.objects.all()}


def get_github_app_settings(hostname: str | None = None) -> GitHubAppCredentials | None:
    """Return the configured Weblate GitHub app credentials for one host, if any."""
    configs = get_github_app_configurations()
    if hostname is not None:
        return configs.get(normalize_github_app_hostname(hostname))
    if len(configs) == 1:
        return next(iter(configs.values()))
    return None


async def aget_github_app_settings(
    hostname: str | None = None,
) -> GitHubAppCredentials | None:
    """Asynchronously return GitHub app credentials for a host."""
    configs = await aget_github_app_configurations()
    if hostname is not None:
        return configs.get(normalize_github_app_hostname(hostname))
    if len(configs) == 1:
        return next(iter(configs.values()))
    return None


def github_app_is_configured(hostname: str | None = None) -> bool:
    """
    Return whether the Weblate GitHub app is configured for installs on the host.

    Alert checks ask this once per component, so this deliberately avoids
    loading the credentials (private keys included) just to test for presence.
    """
    queryset = GitHubAppCredentials.objects.all()
    if hostname is not None:
        queryset = queryset.filter(hostname=normalize_github_app_hostname(hostname))
    return queryset.exists()


def get_github_app_install_url(state: str, hostname: str | None = None) -> str:
    """Build the Weblate GitHub app installation URL for the configured host."""
    config = get_github_app_settings(hostname)
    if config is None:
        msg = "Weblate GitHub app is not configured"
        raise ValueError(msg)

    # The documented ``installations/new`` URL can send returning users straight
    # to an existing installation settings page. ``select_target`` keeps the
    # account or organization picker in the connect flow.
    app_path = "apps" if config.hostname == "github.com" else "github-apps"
    return (
        f"https://{config.hostname}/{app_path}/{config.app_slug}"
        f"/installations/select_target?{urlencode({'state': state})}"
    )


def get_github_repository_import_url(
    repo: dict,
    *,
    installation_id: int,
    project_id: str | int | None = None,
    category_id: str | int | None = None,
    for_creation: bool = False,
) -> str:
    """Return the GitHub App repository import URL."""
    params = {}
    if project_id:
        params["project"] = str(project_id)
    if category_id:
        params["category"] = str(category_id)
    url = reverse(
        "github-app-creation-repository-import"
        if for_creation
        else "github-app-repository-import",
        kwargs={"pk": int(installation_id), "repo_full_name": repo["full_name"]},
    )
    if params:
        return f"{url}?{urlencode(params)}"
    return url


def build_github_app_manifest(
    *,
    name: str,
    base_url: str,
    redirect_url: str,
    setup_url: str,
    webhook_url: str,
    public: bool = True,
) -> dict[str, object]:
    """
    Return a GitHub App manifest pre-filled with Weblate's requirements.

    ``public=True`` lets the App be installed on any account the maintainer
    administrates (without it, GitHub's install URL skips the account picker
    and forces a single-target install on the owner). This is *not* the same
    as "Marketplace listed"; the App still has to be submitted separately to
    show up in the Marketplace.

    ``request_oauth_on_install=True`` sends users through user authorization during
     installation so the post-install redirect carries an OAuth ``code`` Weblate can
     exchange to confirm the user controls the installation they are connecting.
    """
    return {
        "name": name,
        "url": base_url,
        "hook_attributes": {"url": webhook_url, "active": True},
        "redirect_url": redirect_url,
        "callback_urls": [setup_url],
        "setup_url": setup_url,
        "setup_on_update": True,
        "request_oauth_on_install": True,
        "public": public,
        "default_permissions": dict(GITHUB_APP_MANIFEST_PERMISSIONS),
        "default_events": list(GITHUB_APP_MANIFEST_EVENTS),
    }


def get_github_app_manifest_new_url(hostname: str, org: str | None = None) -> str:
    """Return the GitHub URL where the manifest form should be POSTed."""
    hostname = normalize_github_app_hostname(hostname)
    if org:
        return f"https://{hostname}/organizations/{org}/settings/apps/new"
    return f"https://{hostname}/settings/apps/new"


async def _github_app_request(method: str, url: str, **kwargs) -> httpx2.Response:
    """Apply the VCS network policy to GitHub App API and OAuth requests."""
    return await async_fetch_validated_url(
        method,
        url,
        allow_private_targets=not settings.VCS_RESTRICT_PRIVATE,
        private_allowlist=[
            *settings.VCS_ALLOW_HOSTS,
            *settings.VCS_PRIVATE_ALLOWLIST,
        ],
        **kwargs,
    )


async def exchange_github_app_manifest_code(
    code: str, hostname: str = "github.com"
) -> dict[str, object]:
    """Exchange a temporary manifest code for the created app's credentials."""
    code = quote(normalize_github_callback_code(code), safe="")
    api_base = get_github_api_base(normalize_github_app_hostname(hostname))
    response = await _github_app_request(
        "post",
        f"{api_base}/app-manifests/{code}/conversions",
        headers={"Accept": "application/vnd.github.v3+json"},
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    response.raise_for_status()
    return response.json()


def validate_private_key(value: str) -> str:
    """Return the PEM string, stripped, rejecting anything that isn't a PEM block."""
    value = value.strip()
    if (
        not value.startswith("-----BEGIN")
        or "PRIVATE KEY" not in value.split("\n", 1)[0]
    ):
        msg = "Private key must be an inline PEM block"
        raise ValueError(msg)
    return value


def generate_jwt(app_id: str | int, private_key_pem: str) -> str:
    """Generate a short-lived JWT for Weblate GitHub app authentication (RS256)."""
    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + JWT_MAX_LIFETIME,
        "iss": str(app_id),
    }
    return jwt.encode(payload, private_key_pem, algorithm="RS256")


def get_github_basic_auth_header(username: str, token: str) -> str:
    """Return an HTTP Basic auth header value for GitHub HTTPS operations."""
    auth = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
    return f"Authorization: Basic {auth}"


def get_github_git_auth_environment(username: str, token: str) -> dict[str, str]:
    """
    Return environment variables that inject GitHub HTTPS auth for one git command.

    ``http.extraHeader`` is sent on every request, which is enough for the
    initial smart-protocol probe to succeed. Combining it with
    ``http.proactiveAuth=auto`` is counter-productive: proactive auth makes
    Git skip the unauthenticated probe and instead look for credentials it
    knows about (URL, credential helper) — it does not consume
    ``extraHeader`` — so Git falls back to prompting and the clone fails
    with "terminal prompts disabled".

    Use Git's environment-backed config instead of ``git -c`` so installation
    tokens are not exposed in process arguments or VCS breadcrumbs.
    """
    return with_git_config(
        None, ("http.extraHeader", get_github_basic_auth_header(username, token))
    )


def get_github_api_base(hostname: str) -> str:
    """Return the API base for github.com or a GHE host."""
    if hostname == "github.com":
        return "https://api.github.com"
    return f"https://{hostname}/api/v3"


async def get_installation_token(
    app_id: str | int,
    private_key: str,
    installation_id: str | int,
    hostname: str,
) -> str:
    """Return a cached installation access token for the given installation."""
    installation_id = normalize_github_installation_id(installation_id)
    cache_key = f"github-app-token:{hostname}:{installation_id}"
    cached_token = await cache.aget(cache_key)
    if cached_token is not None:
        return cached_token

    private_key_pem = validate_private_key(private_key)
    token = generate_jwt(app_id, private_key_pem)

    api_base = get_github_api_base(hostname)
    response = await _github_app_request(
        "post",
        f"{api_base}/app/installations/{installation_id}/access_tokens",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
        },
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    response.raise_for_status()
    data = response.json()

    access_token = data["token"]
    await cache.aset(cache_key, access_token, TOKEN_CACHE_TTL)
    logger.info(
        "Obtained Weblate GitHub app installation token for %s/%s",
        hostname,
        installation_id,
    )
    return access_token


async def get_app_installation(
    app_id: str | int,
    private_key: str,
    installation_id: str | int,
    hostname: str,
) -> dict:
    """Fetch metadata for one installation using app authentication."""
    installation_id = normalize_github_installation_id(installation_id)
    private_key_pem = validate_private_key(private_key)
    token = generate_jwt(app_id, private_key_pem)
    api_base = get_github_api_base(hostname)
    response = await _github_app_request(
        "get",
        f"{api_base}/app/installations/{installation_id}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
        },
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    response.raise_for_status()
    return response.json()


async def delete_app_installation(
    app_id: str | int,
    private_key: str,
    installation_id: str | int,
    hostname: str,
) -> bool:
    """
    Uninstall the GitHub App.

    Returns whether GitHub confirmed the removal; an unreachable installation
    returns ``False``, transient failures raise.
    """
    installation_id = normalize_github_installation_id(installation_id)
    private_key_pem = validate_private_key(private_key)
    token = generate_jwt(app_id, private_key_pem)
    api_base = get_github_api_base(hostname)
    response = await _github_app_request(
        "delete",
        f"{api_base}/app/installations/{installation_id}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
        },
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    unreachable = response.status_code in GITHUB_UNINSTALL_UNREACHABLE_STATUSES
    if not unreachable:
        response.raise_for_status()
    else:
        logger.info(
            "GitHub App installation %s/%s is not reachable (HTTP %d), "
            "treating it as uninstalled",
            hostname,
            installation_id,
            response.status_code,
        )
    await cache.adelete(f"github-app-token:{hostname}:{installation_id}")
    return not unreachable


async def get_app_repositories(
    app_id: str | int,
    private_key: str,
    installation_id: str | int,
    hostname: str,
) -> list[dict]:
    """List repositories accessible to the installation, paginated."""
    access_token = await get_installation_token(
        app_id, private_key, installation_id, hostname
    )
    api_base = get_github_api_base(hostname)

    repositories: list[dict] = []
    url: str | None = f"{api_base}/installation/repositories?per_page=100"
    headers = {
        "Authorization": f"token {access_token}",
        "Accept": "application/vnd.github.v3+json",
    }
    while url:
        response = await _github_app_request(
            "get",
            url,
            headers=headers,
            timeout=30,
            raise_for_status=False,
            max_response_size=VCS_RESPONSE_SIZE,
        )
        response.raise_for_status()
        data = response.json()

        repositories.extend(
            {
                "name": repo["name"],
                "full_name": repo["full_name"],
                "clone_url": repo["clone_url"],
                "ssh_url": repo["ssh_url"],
                "html_url": repo["html_url"],
                "default_branch": repo.get("default_branch", "main"),
                "private": repo.get("private", False),
                "description": repo.get("description", ""),
            }
            for repo in data.get("repositories", [])
            if not repo.get("archived", False)
        )

        url = None
        for part in response.headers.get("Link", "").split(","):
            if 'rel="next"' in part:
                url = part.split(";")[0].strip().strip("<>")
                break

    return repositories


async def get_app_repository(
    app_id: str | int,
    private_key: str,
    installation_id: str | int,
    hostname: str,
    full_name: str,
) -> dict | None:
    """
    Fetch a repository accessible to the installation.

    GitHub redirects the old name of a renamed or transferred repository, so
    the returned data describe the repository under its current name.
    """
    access_token = await get_installation_token(
        app_id, private_key, installation_id, hostname
    )
    api_base = get_github_api_base(hostname)
    response = await _github_app_request(
        "get",
        f"{api_base}/repos/{quote(full_name, safe='/')}",
        headers={
            "Authorization": f"token {access_token}",
            "Accept": "application/vnd.github.v3+json",
        },
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def verify_webhook_signature(
    payload_body: bytes, signature_header: str, secret: str
) -> bool:
    """Verify a GitHub X-Hub-Signature-256 header using HMAC-SHA256."""
    if not signature_header.isascii() or not signature_header.startswith("sha256="):
        return False
    expected_signature = (
        "sha256="
        + hmac.new(
            secret.encode("utf-8"),
            payload_body,
            hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(expected_signature, signature_header)


class GitHubAppNotConfiguredError(RuntimeError):
    """Raised when Weblate GitHub app credentials are not configured for a host."""


class GitHubAppCredentials(models.Model):
    """
    Per-host Weblate GitHub App credentials stored in the database.

    Rows in this table are created by the manifest registration flow in
    :mod:`weblate.vcs.views`; this is the only way GitHub Apps are configured.
    """

    hostname = models.CharField(
        max_length=255,
        unique=True,
        verbose_name=gettext_lazy("GitHub hostname"),
    )
    app_id = models.CharField(max_length=50, verbose_name=gettext_lazy("App ID"))
    app_slug = models.CharField(max_length=255, verbose_name=gettext_lazy("App slug"))
    private_key = models.TextField(verbose_name=gettext_lazy("Private key (PEM)"))
    client_id = models.CharField(
        max_length=255, verbose_name=gettext_lazy("OAuth client ID")
    )
    client_secret = models.CharField(
        max_length=255, verbose_name=gettext_lazy("OAuth client secret")
    )
    webhook_secret = models.CharField(
        max_length=255, verbose_name=gettext_lazy("Webhook secret")
    )
    # Opaque identifier embedded in the App's webhook URL
    # (``/hooks/integrations/<webhook_token>/``). It lets an incoming delivery be
    # tied to exactly one integration so its secret can be verified without
    # guessing the host from the payload.
    webhook_token = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        verbose_name=gettext_lazy("Webhook token"),
    )
    html_url = models.URLField(blank=True, verbose_name=gettext_lazy("App URL"))
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = gettext_lazy("Weblate GitHub App credentials")
        verbose_name_plural = gettext_lazy("Weblate GitHub App credentials")

    def __str__(self) -> str:
        return f"{self.app_slug} ({self.hostname})"

    def save(self, *args, **kwargs) -> None:
        self.hostname = normalize_github_app_hostname(self.hostname)
        super().save(*args, **kwargs)


class GitHubAppOAuthError(Exception):
    """Raised when the user-authorization step of the install flow fails."""


class GitHubAppInvalidCodeError(GitHubAppOAuthError):
    """GitHub rejected a code and requires fresh user authorization."""


def get_github_oauth_base(hostname: str) -> str:
    """Return the base URL hosting the OAuth ``login/oauth`` endpoints."""
    hostname = normalize_github_app_hostname(hostname)
    return "https://github.com" if hostname == "github.com" else f"https://{hostname}"


async def exchange_github_user_code(config: GitHubAppCredentials, code: str) -> str:
    """Exchange an install-time OAuth ``code`` for a user-to-server access token."""
    response = await _github_app_request(
        "post",
        f"{get_github_oauth_base(config.hostname)}/login/oauth/access_token",
        data={
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "code": code,
        },
        headers={"Accept": "application/json"},
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    response.raise_for_status()
    payload = response.json()
    token = payload.get("access_token")
    if not token:
        msg = f"GitHub did not return a user access token: {payload.get('error')}"
        if payload.get("error") == "bad_verification_code":
            raise GitHubAppInvalidCodeError(msg)
        raise GitHubAppOAuthError(msg)
    return token


async def get_authenticated_github_user(
    config: GitHubAppCredentials, user_token: str
) -> dict:
    """Return metadata for the authenticated GitHub user."""
    api_base = get_github_api_base(normalize_github_app_hostname(config.hostname))
    response = await _github_app_request(
        "get",
        f"{api_base}/user",
        headers=_get_github_user_headers(user_token),
        timeout=30,
        raise_for_status=False,
        max_response_size=VCS_RESPONSE_SIZE,
    )
    response.raise_for_status()
    return response.json()


def _get_github_user_headers(user_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {user_token}",
        "Accept": "application/vnd.github.v3+json",
    }


async def _get_user_accessible_installation(
    config: GitHubAppCredentials, user_token: str, installation_id: str | int
) -> dict | None:
    """Return the user-visible installation metadata for ``installation_id``."""
    installation_id = str(installation_id)
    api_base = get_github_api_base(normalize_github_app_hostname(config.hostname))
    url: str | None = f"{api_base}/user/installations?per_page=100"
    headers = _get_github_user_headers(user_token)
    while url:
        response = await _github_app_request(
            "get",
            url,
            headers=headers,
            timeout=30,
            raise_for_status=False,
            max_response_size=VCS_RESPONSE_SIZE,
        )
        response.raise_for_status()
        for installation in response.json().get("installations", []):
            # GitHub returns null entries for installations it cannot describe,
            # such as those of a deleted GitHub App.
            if not isinstance(installation, dict):
                continue
            if str(installation.get("id")) == installation_id:
                return installation
        url = response.links.get("next", {}).get("url")
    return None


async def user_can_administer_org_installation(
    config: GitHubAppCredentials,
    user_token: str,
    org: str,
    installation_id: str | int,
) -> bool:
    """Return whether the authenticated user can administer an org installation."""
    installation_id = str(installation_id)
    api_base = get_github_api_base(normalize_github_app_hostname(config.hostname))
    url: str | None = (
        f"{api_base}/orgs/{quote(org, safe='')}/installations?per_page=100"
    )
    headers = _get_github_user_headers(user_token)
    while url:
        response = await _github_app_request(
            "get",
            url,
            headers=headers,
            timeout=30,
            raise_for_status=False,
            max_response_size=VCS_RESPONSE_SIZE,
        )
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as error:
            if error.response is not None and error.response.status_code in {403, 404}:
                return False
            raise
        for installation in response.json().get("installations", []):
            # GitHub returns null entries for installations it cannot describe,
            # such as those of a deleted GitHub App.
            if not isinstance(installation, dict):
                continue
            if str(installation.get("id")) == installation_id:
                return True
        url = response.links.get("next", {}).get("url")
    return False


async def get_user_admin_installation(
    config: GitHubAppCredentials, user_token: str, installation_id: str | int
) -> dict | None:
    """
    Return installation metadata only when the user owns or administers it.

    ``GET /user/installations`` is repository-access based, so organization
    installations need an additional owner/admin check before Weblate can bind
    the installation and mint installation tokens for all repositories.
    """
    installation = await _get_user_accessible_installation(
        config, user_token, installation_id
    )
    if installation is None:
        return None

    account = installation["account"]
    target_login: str = account["login"]
    target_type: str = account["type"].lower()

    if target_type == "user":
        user = await get_authenticated_github_user(config, user_token)
        if user.get("login") == target_login:
            return installation
        return None

    if target_type == "organization" and await user_can_administer_org_installation(
        config, user_token, target_login, installation_id
    ):
        return installation

    return None


class GitHubInstallationManager(models.Manager["GitHubInstallation"]):
    def get_queryset(self) -> models.QuerySet[GitHubInstallation]:
        # Scope the proxy to GitHub-owned rows so the shared installations table
        # does not leak rows belonging to other providers.
        return super().get_queryset().filter(provider=InstallationProvider.GITHUB)

    def filter_for_installation(
        self, hostname: str, installation_id: str | int
    ) -> models.QuerySet[GitHubInstallation]:
        """Return installations by host and installation ID."""
        hostname = normalize_github_app_hostname(hostname)
        try:
            lookup = normalize_github_installation_id(installation_id)
        except (TypeError, ValueError):
            # Invalid ID, match verbatim so that it simply finds nothing
            lookup = str(installation_id)
        return self.filter(
            hostname=hostname,
            installation_id=lookup,
        )

    def prefetch_components(self, installations: Iterable[GitHubInstallation]) -> None:
        """Populate :attr:`GitHubInstallation.components` with a single query."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Component

        pending: defaultdict[UUID, list[GitHubInstallation]] = defaultdict(list)
        for installation in installations:
            if "components" in installation.__dict__:
                continue
            installation.__dict__["components"] = []
            pending[installation.workspace_id].append(installation)
        if not pending:
            return
        for component in Component.objects.filter(
            vcs=GithubAppRepository.identifier,
            project__workspace_id__in=list(pending),
        ).select_related("project"):
            for installation in pending[component.project.workspace_id]:
                if installation.matches_component(component):
                    installation.components.append(component)

    def get_for_installation(
        self,
        hostname: str,
        installation_id: str | int,
        *,
        workspace: Workspace | None = None,
    ) -> GitHubInstallation | None:
        """Return one installation by host and installation ID."""
        queryset = self.filter_for_installation(hostname, installation_id)
        if workspace is not None:
            queryset = queryset.filter(workspace=workspace)
        return queryset.order_by("workspace_id", "-created").first()

    async def aget_for_installation(
        self,
        hostname: str,
        installation_id: str | int,
        *,
        workspace: Workspace | None = None,
    ) -> GitHubInstallation | None:
        """Asynchronously return one installation by host and installation ID."""
        queryset = self.filter_for_installation(hostname, installation_id)
        if workspace is not None:
            queryset = queryset.filter(workspace=workspace)
        return await queryset.order_by("workspace_id", "-created").afirst()

    def get_for_repo(
        self,
        hostname: str,
        full_name: str,
        *,
        workspace: Workspace | None = None,
    ) -> GitHubInstallation | None:
        """Return an enabled installation on ``hostname`` that owns ``full_name``."""
        hostname = normalize_github_app_hostname(hostname)
        queryset = self.filter(hostname=hostname, enabled=True)
        if workspace is not None:
            queryset = queryset.filter(workspace=workspace)
        for installation in queryset.order_by("-created"):
            if installation.has_repository(full_name):
                return installation
        return None

    def upsert_from_data(
        self,
        hostname: str,
        installation_id: str | int,
        data: dict,
        *,
        workspace: Workspace,
        enabled: bool = True,
    ) -> GitHubInstallation:
        """Create or update an installation using trusted GitHub metadata."""
        hostname = normalize_github_app_hostname(hostname)
        installation_id = normalize_github_installation_id(installation_id)
        account = data.get("account") or {}
        defaults: dict[str, object] = {"enabled": enabled}
        if login := account.get("login"):
            defaults["target_login"] = login
        if target_type := account.get("type"):
            defaults["target_type"] = target_type

        installation = self.filter(
            hostname=hostname,
            installation_id=installation_id,
            workspace=workspace,
        ).first()
        if installation is None:
            installation = self.model(
                hostname=hostname,
                installation_id=installation_id,
                workspace=workspace,
            )
        for name, value in defaults.items():
            setattr(installation, name, value)
        installation.save()
        return installation

    async def aupsert_from_data(
        self,
        hostname: str,
        installation_id: str | int,
        data: dict,
        *,
        workspace: Workspace,
        enabled: bool = True,
    ) -> GitHubInstallation:
        """Asynchronously create or update trusted installation metadata."""
        hostname = normalize_github_app_hostname(hostname)
        installation_id = normalize_github_installation_id(installation_id)
        account = data.get("account") or {}
        defaults: dict[str, object] = {"enabled": enabled}
        if login := account.get("login"):
            defaults["target_login"] = login
        if target_type := account.get("type"):
            defaults["target_type"] = target_type

        installation = await self.filter(
            hostname=hostname,
            installation_id=installation_id,
            workspace=workspace,
        ).afirst()
        if installation is None:
            installation = self.model(
                hostname=hostname,
                installation_id=installation_id,
                workspace=workspace,
            )
        for name, value in defaults.items():
            setattr(installation, name, value)
        await installation.asave()
        return installation

    async def aupsert_pending_from_data(
        self,
        hostname: str,
        installation_id: str | int,
        data: dict,
        *,
        workspace: Workspace,
        enabled: bool = True,
    ) -> tuple[GitHubInstallation, bool]:
        """Asynchronously persist a row before App API sync succeeds."""
        hostname = normalize_github_app_hostname(hostname)
        installation_id = normalize_github_installation_id(installation_id)
        account = data.get("account") or {}
        installation = await self.filter(
            hostname=hostname,
            installation_id=installation_id,
            workspace=workspace,
        ).afirst()
        created = installation is None
        if installation is None:
            installation = self.model(
                hostname=hostname,
                installation_id=installation_id,
                workspace=workspace,
            )
        installation.enabled = enabled
        if login := account.get("login"):
            installation.target_login = login
        if target_type := account.get("type"):
            installation.target_type = target_type
        await installation.asave()
        return installation, created

    async def sync_from_api(
        self,
        hostname: str,
        installation_id: str | int,
        *,
        workspace: Workspace,
        enabled: bool = True,
    ) -> GitHubInstallation:
        """Fetch installation metadata from GitHub and persist it."""
        hostname = normalize_github_app_hostname(hostname)
        config = await aget_github_app_settings(hostname)
        if config is None:
            msg = f"Weblate GitHub app is not configured for {hostname}"
            raise GitHubAppNotConfiguredError(msg)

        data = await get_app_installation(
            config.app_id,
            config.private_key,
            installation_id,
            hostname,
        )
        return await self.aupsert_from_data(
            hostname,
            installation_id,
            data,
            workspace=workspace,
            enabled=enabled,
        )

    async def connect_workspace(
        self, hostname: str, installation_id: str | int, workspace: Workspace
    ) -> tuple[GitHubInstallation, bool]:
        """Connect an existing GitHub installation to a Weblate workspace."""
        hostname = normalize_github_app_hostname(hostname)

        installation = await self.aget_for_installation(
            hostname, installation_id, workspace=workspace
        )
        if installation is not None:
            return (
                await self.sync_from_api(
                    hostname, installation_id, workspace=workspace, enabled=True
                ),
                False,
            )

        return (
            await self.sync_from_api(hostname, installation_id, workspace=workspace),
            True,
        )


class GitHubInstallation(Installation):
    """
    Workspace-scoped connected GitHub account for the Weblate GitHub app.

    Per-workspace rows store the GitHub-issued ``installation_id``, the account
    it was installed on, and a cached repository list. App-level credentials
    (App ID, private key, webhook secret) live in
    :class:`GitHubAppCredentials` and are looked up by hostname so a single
    registered App can serve every connected GitHub account on that host.
    """

    objects = GitHubInstallationManager()

    class Meta:
        required_db_vendor = "postgresql"
        proxy = True
        verbose_name = gettext_lazy("connected GitHub account")
        verbose_name_plural = gettext_lazy("connected GitHub accounts")

    def save(self, *args, **kwargs) -> None:
        self.provider = InstallationProvider.GITHUB
        self.hostname = normalize_github_app_hostname(self.hostname)
        # Keep the stored ID canonical so that lookups cannot miss it
        self.installation_id = normalize_github_installation_id(self.installation_id)
        super().save(*args, **kwargs)

    @property
    def api_base(self) -> str:
        return get_github_api_base(self.hostname)

    def _require_app_settings(self) -> GitHubAppCredentials:
        config = get_github_app_settings(self.hostname)
        if config is None:
            msg = f"Weblate GitHub app is not configured for {self.hostname}"
            raise GitHubAppNotConfiguredError(msg)
        return config

    @property
    def app_id(self) -> str:
        config = get_github_app_settings(self.hostname)
        return config.app_id if config is not None else ""

    def get_access_token(self) -> str:
        config = self._require_app_settings()
        return async_to_sync(get_installation_token)(
            config.app_id,
            config.private_key,
            self.installation_id,
            self.hostname,
        )

    async def refresh_repositories(self) -> list[dict]:
        config = await aget_github_app_settings(self.hostname)
        if config is None:
            msg = f"Weblate GitHub app is not configured for {self.hostname}"
            raise GitHubAppNotConfiguredError(msg)
        repos = await get_app_repositories(
            config.app_id,
            config.private_key,
            self.installation_id,
            self.hostname,
        )
        self.repositories = repos
        self.repositories_updated = timezone.now()
        await self.asave(update_fields=["repositories", "repositories_updated"])
        logger.info(
            "Refreshed %d repositories for connected GitHub account %s/%s",
            len(repos),
            self.hostname,
            self.installation_id,
        )
        await self.repair_moved_components(config)
        return repos

    async def repair_moved_components(self, config: GitHubAppCredentials) -> int:
        """
        Retarget components whose repository was renamed or transferred.

        Components keep pointing at the old URL when a rename webhook was missed,
        and the integration does not allow editing the repository. GitHub keeps
        redirecting the old name, which resolves it to the current one. Only
        repositories accessible to this account are accepted as the target.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Component

        repaired = 0
        async for component in Component.objects.filter(
            vcs=GithubAppRepository.identifier,
            project__workspace_id=self.workspace_id,
        ):
            identity = get_github_repository_identity(component.repo)
            if identity is None:
                continue
            hostname, full_name = identity
            if hostname != self.hostname or self.has_repository(full_name):
                continue
            try:
                repository = await get_app_repository(
                    config.app_id,
                    config.private_key,
                    self.installation_id,
                    self.hostname,
                    full_name,
                )
            except (ValidationError, httpx2.HTTPError) as error:
                await sync_to_async(report_error)(
                    "Failed to look up moved GitHub repository", exception=error
                )
                continue
            if repository is None:
                continue
            current_full_name = get_github_repository_full_name(
                repository.get("full_name")
            )
            if (
                current_full_name is None
                or current_full_name == full_name
                or not self.has_repository(current_full_name)
            ):
                continue
            clone_url = get_github_repository_clone_url(self.hostname, repository)
            if clone_url is None:
                continue
            if await sync_to_async(retarget_github_app_component)(component, clone_url):
                repaired += 1
        return repaired

    def has_repository(self, full_name: str) -> bool:
        return any(repo.get("full_name") == full_name for repo in self.repositories)

    def matches_component(self, component: Component) -> bool:
        """Check whether the component authenticates through this account."""
        parsed = urlparse(component.repo)
        if (parsed.hostname or "").lower() != self.hostname:
            return False
        return self.has_repository(parsed.path.strip("/").removesuffix(".git"))

    @cached_property
    def components(self) -> list[Component]:
        """
        Return components authenticating through this connected account.

        Use :meth:`GitHubInstallationManager.prefetch_components` when several
        installations are rendered at once to avoid a query for each of them.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Component

        return [
            component
            for component in Component.objects.filter(
                vcs=GithubAppRepository.identifier,
                project__workspace_id=self.workspace_id,
            ).select_related("project")
            if self.matches_component(component)
        ]

    def get_webhook_secret(self) -> str:
        config = get_github_app_settings(self.hostname)
        if config is None:
            return ""
        return config.webhook_secret


def retarget_github_app_component(component: Component, clone_url: str) -> bool:
    """Point a component to the current URL of its moved repository."""
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.tasks import perform_update

    old_url = component.repo
    if not component.persist_repository_redirect(
        "repo", RepositoryRedirectError(old_url, clone_url, 301)
    ):
        logger.warning(
            "Could not retarget component %s from %s to %s",
            component.full_slug,
            old_url,
            clone_url,
        )
        return False
    logger.info(
        "Retargeted component %s from %s to %s",
        component.full_slug,
        old_url,
        clone_url,
    )
    # Fetch from the new location, a successful update also clears the
    # alerts left by the failures against the old one
    perform_update.delay("Component", component.pk, auto=True)
    return True


class InstallationRemoval(StrEnum):
    """Outcome of removing a connected GitHub account."""

    # Another workspace still uses it, the App stays installed
    SHARED = "shared"
    UNINSTALLED = "uninstalled"
    # Nothing left to uninstall on GitHub
    UNREACHABLE = "unreachable"
    # No credentials for the host, so the App cannot be reached
    UNCONFIGURED = "unconfigured"
    # GitHub could not be reached, retrying might work
    FAILED = "failed"


def remove_github_installation(
    installation: GitHubInstallation, *, best_effort: bool = False
) -> InstallationRemoval:
    """
    Remove a connected GitHub account, uninstalling the App when it was the last.

    The connection is kept when GitHub failed in a way worth retrying, unless
    ``best_effort`` is set because it is going away anyway.
    """
    with transaction.atomic():
        # Lock all connections before deciding whether this is the last one,
        # otherwise two concurrent removals both see the other one
        siblings = set(
            GitHubInstallation.objects.filter_for_installation(
                installation.hostname, installation.installation_id
            )
            .select_for_update()
            .values_list("pk", flat=True)
        )
        siblings.discard(installation.pk)
        if siblings:
            installation.delete()
            return InstallationRemoval.SHARED

        config = get_github_app_settings(installation.hostname)
        if config is None:
            # The App cannot be reached, nor its credentials re-registered
            installation.delete()
            return InstallationRemoval.UNCONFIGURED

        try:
            uninstalled = async_to_sync(delete_app_installation)(
                config.app_id,
                config.private_key,
                installation.installation_id,
                installation.hostname,
            )
        except (ValueError, TypeError, jwt.PyJWTError) as error:
            # The stored credentials cannot produce a valid request at all
            report_error(
                "Failed to uninstall connected GitHub account", exception=error
            )
            installation.delete()
            return InstallationRemoval.UNREACHABLE
        except Exception as error:
            report_error(
                "Failed to uninstall connected GitHub account", exception=error
            )
            if not best_effort:
                return InstallationRemoval.FAILED
            installation.delete()
            return InstallationRemoval.FAILED

        installation.delete()
        return (
            InstallationRemoval.UNINSTALLED
            if uninstalled
            else InstallationRemoval.UNREACHABLE
        )


class GithubAppRepository(GithubRepository):
    """
    GitHub backend that authenticates exclusively via the Weblate GitHub app.

    Components imported through the GitHub App flow use this backend so the
    settings UI can prevent editing the repository URL — changing it would
    silently switch the App-issued token to a different repository (or break
    auth entirely, leaking PAT-style credentials embedded in the new URL).
    """

    name: ClassVar[StrOrPromise] = gettext_lazy("GitHub (via Weblate GitHub app)")
    identifier: ClassVar[str] = "github-app"
    manual_component_creation: ClassVar[bool] = False
    component_clear_fields: ClassVar[tuple[str, ...]] = ("push", "push_branch")
    component_lock_fields: ClassVar[tuple[str, ...]] = (
        "vcs",
        "repo",
        *component_clear_fields,
    )
    component_requires_branch: ClassVar[bool] = True
    # The installation token is injected into every remote operation on the
    # source repository, so pushing to it needs no separate push URL.
    provides_push_credentials: ClassVar[bool] = True
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a GitHub pull request "
        "via the Weblate GitHub app."
    )

    @classmethod
    def is_configured(cls) -> bool:
        # Always register this backend. App availability is configured in the
        # database (per host/installation) and resolved per repository at clone
        # time, so it must not be gated by the process-wide cached VCS registry
        # (which would otherwise hide it until a worker restart). Whether to
        # offer it in the UI is decided dynamically via github_app_is_configured.
        return True

    @classmethod
    def get_credentials_configuration(cls):
        # The App backend authenticates per-installation rather than through
        # a static settings dict; satisfy the base API with an empty mapping.
        return {}

    @staticmethod
    def _get_app_repository_identity(repo: str) -> tuple[str, str] | None:
        try:
            parsed = urlparse(repo)
            port = parsed.port
        except ValueError:
            return None
        full_name = get_github_repository_full_name(
            parsed.path.strip("/").removesuffix(".git")
        )
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 443}
            or any((parsed.params, parsed.query, parsed.fragment))
            or full_name is None
        ):
            return None
        return parsed.hostname, full_name

    @classmethod
    def validate_component(cls, component: Component) -> None:
        if component.project_id is None or component.project.workspace_id is None:
            raise ValidationError(
                {
                    "project": gettext(
                        "GitHub App components require a project with a workspace."
                    )
                }
            )
        identity = cls._get_app_repository_identity(component.repo)
        if identity is None:
            raise ValidationError(
                {
                    "repo": gettext(
                        "GitHub App components require a GitHub HTTPS repository URL."
                    )
                }
            )

        if (
            GitHubInstallation.objects.get_for_repo(
                *identity, workspace=component.project.workspace
            )
            is None
        ):
            raise ValidationError(
                {
                    "repo": gettext(
                        "Repository is not available from a connected GitHub account for this workspace."
                    )
                }
            )

    def should_use_fork(self, branch: str | None = None) -> bool:
        # Apps push branches directly to the source repo; forking is both
        # unnecessary (the App already has write access) and unsupported
        # (Apps cannot fork without an explicit organization target).
        return False

    def _get_component_workspace(self) -> Workspace:
        if (
            self.component is None
            or self.component.project_id is None
            or self.component.project.workspace_id is None
        ):
            raise RepositoryInternalError(0, "github_app_workspace_required")
        return self.component.project.workspace

    def push(self, branch: str, *, force: bool | None = None) -> str | None:
        # Translations must not push onto the pull branch — there's no fork
        # to absorb them. Substitute a dedicated weblate-* branch on the
        # source repo when no explicit push branch is configured (or when
        # it equals the pull branch). With merge requests turned off there is
        # nothing to open the pull request from, so commits land on the
        # translated branch directly.
        if self.creates_merge_request() and (not branch or branch == self.branch):
            branch = self.get_fork_branch_name()
        self.ensure_push_destination()
        return super().push(branch, force=force)

    def ensure_push_destination(self) -> None:
        """Remove obsolete checkout overrides and verify Git's effective target."""
        component = self.component
        if component is None:
            raise RepositoryInternalError(0, "github_app_workspace_required")
        if component.push or component.push_branch:
            raise RepositoryInternalError(0, "github_app_push_destination_mismatch")

        with self.lock:
            self.config_update(('remote "origin"', "pushurl", None))
            destinations = self.execute(
                ["remote", "get-url", "--push", "--all", "origin"],
                remote_op="none",
                merge_err=False,
            ).splitlines()
            if destinations != [component.repo]:
                raise RepositoryInternalError(0, "github_app_push_destination_mismatch")

    @classmethod
    def _resolve_github_app_credentials_for_repo(
        cls, repo: str, *, workspace: Workspace
    ) -> dict[str, str] | None:
        """Resolve an installation access token for a GitHub HTTPS repo URL."""
        identity = cls._get_app_repository_identity(repo)
        if identity is None:
            return None

        installation = GitHubInstallation.objects.get_for_repo(
            *identity, workspace=workspace
        )
        if installation is None:
            return None

        try:
            token = installation.get_access_token()
        except GitHubAppNotConfiguredError:
            return None
        except ValueError as error:
            raise RepositoryInternalError(
                0, "github_app_installation_invalid"
            ) from error
        except (ValidationError, httpx2.HTTPError) as error:
            raise RepositoryInternalError(
                0,
                "github_app_token_failed",
                params={"error": str(error)},
            ) from error

        return {
            "username": "x-access-token",
            "token": token,
            "github_app": "1",
        }

    def _get_auth_environment(self, repo: str) -> dict[str, str]:
        workspace = self._get_component_workspace()
        app_creds = GithubAppRepository._resolve_github_app_credentials_for_repo(
            repo, workspace=workspace
        )
        if app_creds is None:
            raise RepositoryInternalError(0, "github_app_installation_missing")

        return get_github_git_auth_environment(
            app_creds["username"], app_creds["token"]
        )

    def get_auth_environment(self) -> dict[str, str]:
        if self.component is None:
            raise RepositoryInternalError(0, "github_app_workspace_required")
        return self._get_auth_environment(self.component.repo)

    @classmethod
    def get_remote_branch(cls, _repo: str) -> str:
        raise RepositoryInternalError(0, "github_app_branch_required")

    def _resolve_github_app_token(self, hostname: str) -> dict[str, str] | None:
        """Resolve an installation access token for the parsed repository."""
        if self.component is None:
            raise RepositoryInternalError(0, "github_app_workspace_required")
        if (
            normalize_github_app_hostname(hostname)
            != urlparse(self.component.repo).hostname
        ):
            return None
        workspace = self._get_component_workspace()
        return GithubAppRepository._resolve_github_app_credentials_for_repo(
            self.component.repo, workspace=workspace
        )

    def get_credentials_by_hostname(self, hostname: str) -> dict[str, str]:
        app_creds = self._resolve_github_app_token(hostname)
        if app_creds is None:
            raise RepositoryInternalError(
                0,
                "github_app_installation_missing_for_host",
                params={"hostname": hostname},
            )
        return app_creds
