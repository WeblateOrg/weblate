# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Git-based version-control-system abstraction for Weblate needs."""

from __future__ import annotations

import base64
import logging
import os
import os.path
import random
import re
import shlex
import stat
import sys
import tempfile
import urllib.parse
from configparser import NoOptionError, NoSectionError, RawConfigParser
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from ipaddress import ip_address
from json import dumps
from pathlib import Path
from shutil import copytree
from time import sleep, time
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    ClassVar,
    NoReturn,
    NotRequired,
    Self,
    TypedDict,
    cast,
)
from urllib.parse import urlparse, urlunparse
from zipfile import ZipFile

import httpx2
from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy
from git.config import GitConfigParser
from idna import IDNAError
from idna import encode as idna_encode

from weblate.utils.change_origin import get_acting_user
from weblate.utils.data import data_dir, data_path
from weblate.utils.errors import report_error, report_message
from weblate.utils.files import (
    get_archive_vcs_metadata_members,
    is_excluded,
    is_managed_vcs_metadata_path,
    is_unsafe_path,
    normalize_archive_path,
    remove_tree,
)
from weblate.utils.lock import LockScope, WeblateLock, WeblateLockTimeoutError
from weblate.utils.render import render_repository_template
from weblate.utils.requests import (
    JSON_RESPONSE_ERRORS,
    VCS_RESPONSE_SIZE,
    RedirectValidators,
    async_open_url,
    fetch_validated_url,
)
from weblate.utils.tracing import start_span
from weblate.utils.validators import validate_filename
from weblate.utils.xml import parse_xml
from weblate.utils.zip import (
    ZipExtractionBudget,
    ZipSafetyError,
    ZipSafetyLimits,
    extract_zip_member,
    iter_safe_zip_members,
    validate_zip_member_count,
    validate_zip_members,
)
from weblate.vcs.base import (
    LocalRepositoryInitializationConflictError,
    Repository,
    RepositoryCommandError,
    RepositoryDiagnosis,
    RepositoryDiagnosisCode,
    RepositoryError,
    RepositoryInternalError,
    RepositoryRecoveryEvent,
    RepositoryRedirectError,
    RepositorySymlinkError,
    RepositoryValidationError,
    is_possible_checkout_error,
    is_ssh_host_key_mismatch_error,
    is_ssh_host_key_verification_error,
    is_valid_revision_hash,
    try_add_ssh_host_key,
)
from weblate.vcs.gpg import get_gpg_sign_key
from weblate.vcs.params import (
    CreateMergeRequest,
    GitForcePush,
    MergeRequestAssignActingUser,
    MergeRequestAssignee,
    MergeRequestAutomerge,
    MergeRequestLabels,
    MergeRequestMergeMethod,
    parse_pull_request_labels,
    wants_pull_request_customization,
)
from weblate.vcs.ssh import SSH_WRAPPER, resolve_ssh_destination
from weblate.vcs.worktree import BRANCH_UPDATE_DIR, GitUpdateWorktree

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from datetime import datetime
    from zipfile import ZipInfo

    from django_stubs_ext import StrOrPromise

    from weblate.trans.models import Component
    from weblate.utils.validators import ResolvedRepositoryURL
    from weblate.vcs.base import (
        RawCommitInfo,
        RepositoryErrorCode,
        RepositoryLock,
        RepositoryStructuredError,
    )

# Social authentication backends for github.com and GitHub Enterprise Server
GITHUB_SOCIAL_PROVIDERS = ("github", "github-org", "github-team", "github-app")
# Each GitHub Enterprise backend reads the API URL from its own setting
GITHUB_ENTERPRISE_SOCIAL_PROVIDERS = {
    "github-enterprise": "SOCIAL_AUTH_GITHUB_ENTERPRISE_API_URL",
    "github-enterprise-org": "SOCIAL_AUTH_GITHUB_ENTERPRISE_ORG_API_URL",
    "github-enterprise-team": "SOCIAL_AUTH_GITHUB_ENTERPRISE_TEAM_API_URL",
}

# This is matched against complete command output, which includes text sent by
# the remote. Keep a single unbounded repetition to avoid quadratic backtracking;
# the lock location is validated by GitRepository.resolve_lock_path().
LOCK_ERROR = re.compile(r"Unable to create '([^']*\.lock)': File exists")
# Assume lock is stale after one hour
LOCK_STALE_SECONDS = 3600
TEMPORARY_BRANCHES = frozenset({"weblate-merge-tmp", "weblate-squash-tmp"})
SSH_PROXY_PATH = Path(__file__).with_name("ssh_proxy.py").resolve()
RECOVERABLE_ABORT_LOCKS = frozenset(
    {
        "AUTO_MERGE.lock",
        "CHERRY_PICK_HEAD.lock",
        "HEAD.lock",
        "MERGE_HEAD.lock",
        "ORIG_HEAD.lock",
        "REBASE_HEAD.lock",
        "REVERT_HEAD.lock",
    }
)
GIT_REDIRECT_LIMIT = 5
GIT_UPLOAD_PACK_MEDIA_TYPE = "application/x-git-upload-pack-advertisement"
FORCE_PUSH_LABEL = gettext_lazy(
    "This will force push changes to the upstream repository."
)
# Auto-merge is not part of the GitHub REST API.
AUTOMERGE_MUTATION = """
mutation($pullRequestId: ID!, $mergeMethod: PullRequestMergeMethod!) {
  enablePullRequestAutoMerge(
    input: {pullRequestId: $pullRequestId, mergeMethod: $mergeMethod}
  ) {
    clientMutationId
  }
}
"""
# Returned when the pull request has no pending requirements, so there is
# nothing for auto-merge to wait for.
AUTOMERGE_CLEAN_STATUS_ERROR = "Pull request is in clean status"


@dataclass
class GitProbeRedirectValidators(RedirectValidators):
    """Bind direct Git probes to the addresses approved by VCS validation."""

    target: ResolvedRepositoryURL

    def validate_request_url(
        self, request_url: str, *, used_proxy: bool
    ) -> tuple[str, ...]:
        if used_proxy or not self.target.requires_pinning:
            return ()
        if not self.target.addresses:
            raise RepositoryInternalError(0, "repository_redirect_missing_address")
        return self.target.addresses


def _normalize_redirect_hostname(hostname: str) -> str:
    """Normalize hostnames for redirect-origin comparisons."""
    normalized = hostname.rstrip(".")
    try:
        return str(ip_address(normalized))
    except ValueError:
        try:
            return idna_encode(normalized, uts46=True).decode("ascii").lower()
        except (IDNAError, UnicodeError) as error:
            raise RepositoryInternalError(
                0, "repository_redirect_invalid_hostname"
            ) from error


def _strip_url_credentials(url: str) -> str:
    """Remove credentials without importing the component utility module."""
    parsed = urlparse(url)
    if parsed.username is None:
        return url
    return urlunparse(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]))


def _copy_url_credentials(source: str, target: str) -> str:
    """Retain existing credentials across an accepted same-host redirect."""
    source_parsed = urlparse(source)
    if source_parsed.username is None:
        return target
    target_parsed = urlparse(target)
    userinfo = source_parsed.netloc.rsplit("@", 1)[0]
    return urlunparse(
        target_parsed._replace(netloc=f"{userinfo}@{target_parsed.netloc}")
    )


def _build_git_probe_url(repository_url: str) -> str:
    """Build the smart-HTTP upload-pack discovery endpoint."""
    parsed = urlparse(repository_url)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query.append(("service", "git-upload-pack"))
    return urlunparse(
        parsed._replace(
            path=f"{parsed.path.rstrip('/')}/info/refs",
            query=urllib.parse.urlencode(query),
            fragment="",
        )
    )


def _repository_url_from_probe_redirect(
    source_url: str,
    probe_url: str,
    location: str,
) -> str:
    """Derive a repository base URL from a redirected smart-HTTP endpoint."""
    try:
        location_parsed = urlparse(location)
    except ValueError as error:
        raise RepositoryInternalError(0, "repository_redirect_invalid") from error
    if location_parsed.username is not None:
        raise RepositoryInternalError(0, "repository_redirect_credentials")

    redirected_probe = urllib.parse.urljoin(probe_url, location)
    try:
        parsed = urlparse(redirected_probe)
        port = parsed.port
    except ValueError as error:
        raise RepositoryInternalError(0, "repository_redirect_invalid") from error
    if not parsed.hostname or not parsed.path.endswith("/info/refs"):
        raise RepositoryInternalError(0, "repository_redirect_not_smart_http")

    source_parsed = urlparse(source_url)
    if _normalize_redirect_hostname(parsed.hostname) != _normalize_redirect_hostname(
        source_parsed.hostname or ""
    ):
        raise RepositoryInternalError(0, "repository_redirect_cross_host")
    if source_parsed.scheme == "https" and parsed.scheme != "https":
        raise RepositoryInternalError(0, "repository_redirect_insecure")
    if parsed.scheme not in {"http", "https"}:
        raise RepositoryInternalError(0, "repository_redirect_unsupported_scheme")

    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_without_service = [
        (key, value)
        for key, value in query
        if not (key == "service" and value == "git-upload-pack")
    ]
    source_query = urllib.parse.parse_qsl(
        source_parsed.query,
        keep_blank_values=True,
    )
    if query_without_service != source_query:
        raise RepositoryInternalError(0, "repository_redirect_query_changed")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = host if port is None else f"{host}:{port}"
    result = urlunparse(
        parsed._replace(
            netloc=netloc,
            path=parsed.path.removesuffix("/info/refs").rstrip("/"),
            query=source_parsed.query,
            fragment="",
        )
    )
    return _copy_url_credentials(source_url, result)


def _redirect_probe_environment(
    environment: dict[str, str] | None, source: str, target: str
) -> dict[str, str] | None:
    """Retarget URL-scoped headers only for a validated same-origin probe."""
    if not environment:
        return environment
    original = urlparse(source)
    redirected = urlparse(target)
    if (original.scheme, original.hostname, original.port) != (
        redirected.scheme,
        redirected.hostname,
        redirected.port,
    ):
        return environment
    return {
        key: f"http.{target}.extraHeader"
        if key.startswith("GIT_CONFIG_KEY_") and value == f"http.{source}.extraHeader"
        else value
        for key, value in environment.items()
    }


def _get_git_probe_headers(
    repository_url: str,
    environment: dict[str, str] | None,
) -> dict[str, str]:
    """Build smart-HTTP headers, including explicitly configured Git auth."""
    headers = {
        "Accept": GIT_UPLOAD_PACK_MEDIA_TYPE,
        "Git-Protocol": "version=2",
    }
    parsed = urlparse(repository_url)
    if parsed.username is not None:
        username = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        value = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {value}"

    environment = environment or {}
    try:
        config_count = int(environment.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        config_count = 0
    for index in range(config_count):
        if environment.get(f"GIT_CONFIG_KEY_{index}") not in {
            "http.extraHeader",
            f"http.{repository_url}.extraHeader",
        }:
            continue
        value = environment.get(f"GIT_CONFIG_VALUE_{index}", "")
        name, separator, header_value = value.partition(":")
        if separator and name.lower() == "authorization":
            headers["Authorization"] = header_value.strip()
    return headers


def git_protocol_config() -> Iterator[tuple[str, str]]:
    """Yield Git's transport policy from the active Weblate settings."""
    for protocol in ("file", "git", "http", "https", "ssh"):
        yield (
            f"protocol.{protocol}.allow",
            "always" if protocol in settings.VCS_ALLOW_SCHEMES else "never",
        )


def with_git_config(
    environment: dict[str, str] | None,
    *entries: tuple[str, str],
) -> dict[str, str]:
    """Append command-specific Git configuration to a copy of the environment."""
    result = dict(environment or {})
    try:
        index = int(result.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        index = 0
    for position, (key, value) in enumerate(entries, start=index):
        result[f"GIT_CONFIG_KEY_{position}"] = key
        result[f"GIT_CONFIG_VALUE_{position}"] = value
    result["GIT_CONFIG_COUNT"] = str(index + len(entries))
    return result


def _request_git_probe(
    repository_url: str,
    target: ResolvedRepositoryURL,
    environment: dict[str, str] | None,
) -> tuple[int, str | None, str]:
    """Make one no-redirect smart-HTTP request using shared outbound routing."""
    try:
        return _perform_git_probe(repository_url, target, environment)
    except httpx2.HTTPError as error:
        raise RepositoryInternalError(
            0,
            "repository_redirect_probe_failed",
            params={"error": str(error)},
        ) from error


def _perform_git_probe(
    repository_url: str,
    target: ResolvedRepositoryURL,
    environment: dict[str, str] | None,
) -> tuple[int, str | None, str]:
    """Perform one Git smart-HTTP probe using the shared HTTP client."""
    return async_to_sync(_async_perform_git_probe)(repository_url, target, environment)


async def _async_perform_git_probe(
    repository_url: str,
    target: ResolvedRepositoryURL,
    environment: dict[str, str] | None,
) -> tuple[int, str | None, str]:
    async with async_open_url(
        "GET",
        _build_git_probe_url(repository_url),
        validators=GitProbeRedirectValidators(target),
        headers=_get_git_probe_headers(repository_url, environment),
        timeout=20,
        follow_redirects=False,
        raise_for_status=False,
    ) as response:
        return (
            response.status_code,
            response.headers.get("Location"),
            response.headers.get("Content-Type", ""),
        )


class GitCredentials(TypedDict):
    url: str
    owner: str
    slug: str
    hostname: str
    username: str
    token: str
    scheme: str
    push_scheme: str
    workspace: NotRequired[str]
    organization: NotRequired[str]
    workItemIds: NotRequired[list[str]]
    # Set on GitHub-App-resolved credentials. Signals that the token has
    # write access to the source repo directly, so the fork workflow should
    # be skipped (Apps can't fork anyway).
    github_app: NotRequired[bool]


class GitAPIRequestError(RepositoryInternalError):
    """Error raised for failed hosting API responses without parsed errors."""

    def __init__(
        self, response: httpx2.Response, response_data: dict, error: str = ""
    ) -> None:
        self.response = response
        self.response_data = response_data
        self.error = error
        detail = error or f"{response.status_code} {response.reason_phrase}".strip()
        code: RepositoryErrorCode = (
            "api_error_retry" if 500 <= response.status_code <= 599 else "api_error"
        )
        super().__init__(0, code, params={"detail": detail})


class GitRepository(Repository):
    isolates_branch_updates: ClassVar[bool] = True
    """Repository implementation for Git."""

    _deferred_reset_lock: ClassVar[ContextVar[str | None]] = ContextVar(
        "deferred_git_worktree_reset_lock", default=None
    )

    metadata_dir_name: ClassVar[str] = ".git"
    _repo_temp_cleanup_excludes: ClassVar[frozenset[str]] = frozenset(
        {BRANCH_UPDATE_DIR}
    )
    supports_remote_compatibility_validation: ClassVar[bool] = True
    remote_compatibility_deepen: ClassVar[int] = 50
    pinned_remote_schemes: ClassVar[frozenset[str]] = frozenset({"https", "ssh"})

    BACKUP_METADATA_FILES: ClassVar[frozenset[str]] = frozenset(
        {"head", "packed-refs", "shallow"}
    )
    BACKUP_OBJECT_INFO_FILES: ClassVar[frozenset[str]] = frozenset(
        {"commit-graph", "packs"}
    )
    BACKUP_LOOSE_OBJECT_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"[0-9a-f]{2}/(?:[0-9a-f]{38}|[0-9a-f]{62})\Z"
    )
    BACKUP_PACK_OBJECT_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"pack-(?:[0-9a-f]{40}|[0-9a-f]{64})"
        r"\.(?:bitmap|idx|keep|mtimes|pack|promisor|rev)\Z"
    )
    BACKUP_MULTI_PACK_BITMAP_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"multi-pack-index-(?:[0-9a-f]{40}|[0-9a-f]{64})\.bitmap\Z"
    )
    BACKUP_COMMIT_GRAPH_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"graph-(?:[0-9a-f]{40}|[0-9a-f]{64})\.graph\Z"
    )

    RESERVED_BRANCH_NAMES: ClassVar[frozenset[str]] = frozenset(
        {
            "HEAD",
            "FETCH_HEAD",
            "ORIG_HEAD",
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REBASE_HEAD",
            "REVERT_HEAD",
            "BISECT_HEAD",
            "AUTO_MERGE",
        }
    )

    _cmd: ClassVar[str] = "git"
    _cmd_last_revision: ClassVar[list[str]] = [
        "log",
        "-n",
        "1",
        "--format=format:%H",
        "HEAD",
        "--",
    ]
    _cmd_last_remote_revision: ClassVar[list[str]] = [
        "log",
        "-n",
        "1",
        "--format=format:%H",
        "@{upstream}",
        "--",
    ]
    _cmd_list_changed_files: ClassVar[list[str]] = [
        "diff",
        "--name-status",
        "--end-of-options",
    ]
    _cmd_push: ClassVar[list[str]] = ["push"]
    _cmd_status: ClassVar[list[str]] = ["--no-optional-locks", "status"]

    name: ClassVar[StrOrPromise] = "Git"
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes to the upstream Git repository."
    )
    req_version: ClassVar[str | None] = "2.46"
    # TODO: switch to main with Git 3.0
    default_branch: ClassVar[str] = "master"
    supports_scp_urls: ClassVar[bool] = True
    ref_to_remote: ClassVar[str] = "..{0}"
    ref_from_remote: ClassVar[str] = "{0}.."

    @classmethod
    def uses_force_push(cls, component: Component | None) -> bool:
        """
        Check whether the force push parameter applies to this backend.

        The parameter is scoped to plain Git, so a stale value left on a
        component using another Git-based backend must not take effect.
        """
        return (
            component is not None
            and GitForcePush.supports_vcs(cls.get_identifier())
            and bool(GitForcePush.get_value(component.vcs_params))
        )

    @classmethod
    def get_push_label(cls, component: Component | None = None) -> StrOrPromise:
        if cls.uses_force_push(component):
            return FORCE_PUSH_LABEL
        return super().get_push_label(component)

    def is_valid(self):
        """Check whether this is a valid repository."""
        return os.path.exists(
            os.path.join(self.path, ".git", "config")
        ) or os.path.exists(os.path.join(self.path, "config"))

    def checkout_is_missing(self) -> bool:
        """Only an absent checkout or absent Git directory can be reconstructed."""
        root = Path(self.path)
        if root.is_symlink():
            return False
        if not root.exists():
            return True
        if not root.is_dir():
            return False
        git_dir = root / ".git"
        return not git_dir.exists() and not git_dir.is_symlink()

    def diagnose_checkout_error(self) -> RepositoryDiagnosisCode | None:
        """Corroborate a suspected checkout failure without contacting the remote."""
        if self.checkout_is_missing():
            return "checkout_missing"
        try:
            self._popen(
                [
                    "--no-optional-locks",
                    "-c",
                    "core.fsmonitor=false",
                    "status",
                    "--porcelain",
                    "--untracked-files=no",
                ],
                cwd=self.path,
                environment={
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_COUNT": "0",
                },
            )
        except RepositoryCommandError as error:
            if is_possible_checkout_error(error.get_message()):
                return "checkout_invalid"
        except RepositoryInternalError as error:
            if (
                error.code == "repository_checkout_missing"
                and self.checkout_is_missing()
            ):
                return "checkout_missing"
            if error.code == "repository_checkout_invalid":
                return "checkout_invalid"
        except OSError:
            pass
        return None

    @staticmethod
    def recovery_checkout_path(root: Path, relative: str) -> Path:
        """Validate reconstructed filenames, including symlinks in cloned trees."""
        result = root / relative
        try:
            resolved_root = root.resolve()
            resolved = result.resolve()
        except RuntimeError as error:
            raise RepositoryError(
                1, gettext("Invalid file path during repository recovery.")
            ) from error
        if (
            is_unsafe_path(relative)
            or not resolved.is_relative_to(resolved_root)
            or is_managed_vcs_metadata_path(relative)
            or is_managed_vcs_metadata_path(str(resolved.relative_to(resolved_root)))
        ):
            raise RepositoryError(
                1, gettext("Invalid file path during repository recovery.")
            )
        return result

    @classmethod
    def preserve_recovery_working_files(cls, original: Path, staged: Path) -> None:
        """Keep local working files while replacing only repository metadata."""
        for entry in staged.iterdir():
            if entry.name == ".git":
                continue
            original_entry = original / entry.name
            if original_entry.exists() or original_entry.is_symlink():
                if entry.is_dir():
                    remove_tree(entry)
                else:
                    entry.unlink()

        def ignore(directory: str, names: list[str]) -> set[str]:
            excluded = set()
            for name in names:
                relative = str((Path(directory) / name).relative_to(original))
                if is_managed_vcs_metadata_path(relative):
                    excluded.add(name)
                    continue
                cls.recovery_checkout_path(original, relative)
                # Absolute links within the original checkout still point into
                # the installed checkout at this same path. Before replacement,
                # resolving them under the staging path would appear to escape.
                if not (original / relative).is_symlink():
                    cls.recovery_checkout_path(staged, relative)
            return excluded

        copytree(original, staged, symlinks=True, dirs_exist_ok=True, ignore=ignore)

    def stage_recovery_checkout(self, staged_path: Path, original: Path) -> None:
        """Clone and configure a replacement checkout before it is installed."""
        component = self.component
        if component is None:
            msg = "Component not set!"
            raise TypeError(msg)
        staged = type(self)(
            str(staged_path), branch=component.branch, component=component
        )
        staged.lock.replace_lock(self.lock)
        staged.clone_from(component.repo)
        if not component.is_repo_local:
            staged.configure_remote(
                component.repo,
                component.push,
                component.branch,
                fast=not component.id,
            )
        if component.is_repo_local and original.is_dir():
            self.preserve_recovery_working_files(original, staged_path)
            staged.commit("Recovered local repository files")
        if not staged.is_valid():
            raise RepositoryError(1, gettext("Reconstructed repository is not usable."))

    @classmethod
    def is_safe_backup_metadata_path(cls, parts: tuple[str, ...]) -> bool:
        """Return whether Git metadata can be restored from a backup."""
        if not parts:
            return False
        if len(parts) == 1:
            return parts[0] in cls.BACKUP_METADATA_FILES
        if parts[0] == "refs":
            return True
        if parts[0] != "objects":
            return False
        if len(parts) < 3:
            return False
        if parts[1] == "pack" and len(parts) == 3:
            return parts[2] == "multi-pack-index" or bool(
                cls.BACKUP_PACK_OBJECT_RE.fullmatch(parts[2])
                or cls.BACKUP_MULTI_PACK_BITMAP_RE.fullmatch(parts[2])
            )
        if parts[1] != "info":
            return len(parts) == 3 and bool(
                cls.BACKUP_LOOSE_OBJECT_RE.fullmatch("/".join(parts[1:]))
            )
        if len(parts) == 3 and parts[2] in cls.BACKUP_OBJECT_INFO_FILES:
            return True
        if parts[2] != "commit-graphs" or len(parts) != 4:
            return False
        return parts[3] == "commit-graph-chain" or bool(
            cls.BACKUP_COMMIT_GRAPH_RE.fullmatch(parts[3])
        )

    def finalize_backup_restore(self) -> None:
        """Rebuild the index and restore filesystem metadata tracked by Git."""
        root = Path(self.path)
        environment = {
            "GIT_DIR": str(root / ".git"),
            "GIT_WORK_TREE": self.path,
        }
        self.execute(
            ["read-tree", "--reset", "HEAD"],
            remote_op="none",
            environment=environment,
        )
        entries = self.execute(
            ["ls-files", "--stage", "-z"],
            remote_op="none",
            environment=environment,
            raw=True,
        )
        for entry in entries.split(b"\0"):
            metadata, _, filename = entry.partition(b"\t")
            mode = metadata.split(b" ", 1)[0]
            if mode not in {b"100755", b"160000"}:
                continue
            path = self.recovery_checkout_path(root, os.fsdecode(filename))
            if mode == b"160000":
                # Represent the gitlink without initializing the submodule.
                with suppress(FileExistsError, NotADirectoryError):
                    path.mkdir(parents=True, exist_ok=True)
                continue
            with suppress(FileNotFoundError, NotADirectoryError):
                file_mode = path.lstat().st_mode
                if stat.S_ISREG(file_mode):
                    permissions = stat.S_IMODE(file_mode)
                    path.chmod(permissions | ((permissions & 0o444) >> 2))

    @classmethod
    def create_blank_repository(cls, path: str) -> None:
        """Initialize the repository."""
        cls._popen(
            ["init", "--template=", "--initial-branch", cls.default_branch, path]
        )

    @classmethod
    def _getenv(
        cls,
        environment: dict[str, str] | None = None,
        *,
        cwd: str | None = None,
    ) -> dict[str, str]:
        """Apply the current Weblate settings to managed Git commands."""
        git_environment = with_git_config(
            environment,
            *git_protocol_config(),
            ("user.name", settings.DEFAULT_COMMITER_NAME),
            ("user.email", settings.DEFAULT_COMMITER_EMAIL),
            ("committer.name", settings.DEFAULT_COMMITER_NAME),
            ("committer.email", settings.DEFAULT_COMMITER_EMAIL),
            # Weblate schedules repository maintenance under its own lock.
            ("maintenance.auto", "0"),
            ("gc.auto", "0"),
            ("push.default", "current"),
        )
        git_environment.update(
            {
                "GIT_LFS_SKIP_PUSH": "1",
                "GIT_LFS_SKIP_SMUDGE": "1",
            }
        )
        return super()._getenv(git_environment, cwd=cwd)

    @classmethod
    def get_ssh_destination_resolver(
        cls,
    ) -> Callable[[str, str | None, int | None], tuple[str, int]]:
        """Resolve effective OpenSSH host and port before pinning."""
        return resolve_ssh_destination

    @classmethod
    def prepare_remote_command(
        cls,
        args: list[str],
        environment: dict[str, str] | None,
        target: ResolvedRepositoryURL | None,
    ) -> tuple[list[str], dict[str, str] | None]:
        """Pin Git's connection to addresses approved during validation."""
        if target is None:
            return args, environment

        if target.scheme in {"http", "https"}:
            config = [
                ("http.proxy", target.proxy_url or ""),
                ("http.followRedirects", "false"),
            ]
            if target.proxy_url is None and target.requires_pinning:
                try:
                    ip_address(target.hostname)
                except ValueError:
                    resolve_hostname = idna_encode(target.hostname, uts46=True).decode(
                        "ascii"
                    )
                    addresses = ",".join(
                        f"[{address}]" if ":" in address else address
                        for address in target.addresses
                    )
                    config.extend(
                        (
                            ("http.curloptResolve", f"*:{target.port}:{addresses}"),
                            (
                                "http.curloptResolve",
                                f"{resolve_hostname}:{target.port}:{addresses}",
                            ),
                        )
                    )
            return args, with_git_config(environment, *config)

        if target.scheme == "ssh" and target.requires_pinning:
            pinned_environment = dict(environment or {})
            host_key_alias = (
                f"[{target.hostname}]:{target.port}"
                if target.port != 22
                else target.hostname
            )
            proxy_command = shlex.join(
                [
                    sys.executable,
                    "-I",
                    SSH_PROXY_PATH.as_posix(),
                    str(target.port),
                    *target.addresses,
                ]
            )
            pinned_environment["GIT_SSH_COMMAND"] = shlex.join(
                [
                    SSH_WRAPPER.filename.as_posix(),
                    "-o",
                    f"ProxyCommand={proxy_command}",
                    "-o",
                    f"HostKeyAlias={host_key_alias}",
                ]
            )
            return args, pinned_environment

        return super().prepare_remote_command(args, environment, target)

    @classmethod
    def probe_remote_redirect(
        cls,
        repository_url: str,
        target: ResolvedRepositoryURL,
        environment: dict[str, str] | None,
    ) -> tuple[int, str | None, str]:
        """Probe one repository URL using the same proxy policy as Git."""
        return _request_git_probe(
            repository_url,
            target,
            environment,
        )

    @classmethod
    def handle_remote_command_error(
        cls,
        error: RepositoryCommandError,
        remote_url: str,
        target: ResolvedRepositoryURL,
        environment: dict[str, str] | None,
    ) -> None:
        """Turn permanent HTTP redirects into canonical URL suggestions."""
        if target.scheme not in {"http", "https"}:
            return
        error_message = error.get_message().lower()
        if not any(
            f"returned error: {status_code}" in error_message
            for status_code in (301, 308)
        ):
            return

        original_url = remote_url
        current_url = remote_url
        current_target = target
        seen = {_strip_url_credentials(current_url)}

        try:
            status_code, location, content_type = cls.probe_remote_redirect(
                current_url,
                current_target,
                environment,
            )
        except RepositoryError:
            # Preserve the original Git failure when the independent probe cannot
            # establish that a redirect caused it.
            return
        if status_code not in {301, 308}:
            return
        initial_status = status_code

        for _redirect_count in range(GIT_REDIRECT_LIMIT + 1):
            if status_code in {301, 308}:
                if location is None:
                    raise RepositoryInternalError(
                        0, "repository_redirect_missing_target"
                    ) from error
                next_url = _repository_url_from_probe_redirect(
                    current_url,
                    _build_git_probe_url(current_url),
                    location,
                )
                identity = _strip_url_credentials(next_url)
                if identity in seen:
                    raise RepositoryInternalError(
                        0, "repository_redirect_loop"
                    ) from error
                seen.add(identity)
                validated_target = cls.validate_remote_url(next_url)
                if validated_target is None:
                    raise RepositoryInternalError(
                        0, "repository_redirect_target_invalid"
                    ) from error
                current_target = validated_target
                current_url = next_url
                status_code, location, content_type = cls.probe_remote_redirect(
                    current_url,
                    current_target,
                    _redirect_probe_environment(environment, original_url, current_url),
                )
                continue

            if (
                current_url != original_url
                and status_code == 200
                and content_type.split(";", 1)[0].strip().lower()
                == GIT_UPLOAD_PACK_MEDIA_TYPE
            ):
                raise RepositoryRedirectError(
                    original_url,
                    current_url,
                    initial_status,
                ) from error

            raise RepositoryInternalError(
                0, "repository_redirect_target_unverified"
            ) from error

        raise RepositoryInternalError(0, "repository_redirect_too_many") from error

    @staticmethod
    def resolve_lock_path(lock: Path, git_dir: Path) -> tuple[Path, Path] | None:
        """Resolve a lock path and bind it to the expected Git directory."""
        if ".." in lock.parts:
            return None
        try:
            resolved_git_dir = git_dir.resolve(strict=True)
        except OSError:
            return None
        if not resolved_git_dir.is_dir() or lock.is_symlink():
            return None
        try:
            lock_stat = lock.lstat()
            if not stat.S_ISREG(lock_stat.st_mode):
                return None
            resolved_lock = lock.resolve(strict=True)
            relative_lock = resolved_lock.relative_to(resolved_git_dir)
        except (OSError, ValueError):
            return None
        if not relative_lock.parts or resolved_lock.suffix != ".lock":
            return None
        return resolved_lock, relative_lock

    @classmethod
    def cleanup_stale_lock(cls, lock: Path, git_dir: Path) -> bool:
        validated_lock = cls.resolve_lock_path(lock, git_dir)
        if validated_lock is None:
            return False
        resolved_lock, _ = validated_lock
        try:
            if time() - resolved_lock.stat().st_mtime > LOCK_STALE_SECONDS:
                resolved_lock.unlink(missing_ok=True)
                return True
        except OSError:
            pass
        return False

    @classmethod
    def should_retry_popen(cls, errormessage: str, *, cwd: str | None = None) -> bool:
        if cwd is None:
            return False
        git_dir = Path(cwd) / ".git"
        locks = []
        for path in LOCK_ERROR.findall(errormessage):
            if ".git/" not in path:
                continue
            lock = Path(path)
            if not lock.is_absolute():
                lock = Path(cwd) / lock
            if cls.resolve_lock_path(lock, git_dir) is not None:
                locks.append(lock)
                if len(locks) > 1:
                    return False
        if len(locks) == 1:
            return cls.cleanup_stale_lock(locks[0], git_dir)
        return False

    @classmethod
    def validate_branch_name(cls, branch: str) -> str:
        if (
            not branch
            or "\0" in branch
            or branch.startswith(("-", "refs/"))
            or branch in cls.RESERVED_BRANCH_NAMES
        ):
            raise RepositoryError(0, f"{branch!r} is not a valid branch name")

        try:
            cls._popen(
                ["check-ref-format", f"refs/heads/{branch}"],
                merge_err=False,
            )
        except RepositoryError as error:
            if error.retcode == 129:
                raise RepositoryError(
                    0, f"{branch!r} is not a valid branch name"
                ) from error
            message = error.args[0].removeprefix("fatal: ").strip()
            raise RepositoryError(
                0, message or f"{branch!r} is not a valid branch name"
            ) from error
        return branch

    @classmethod
    def get_remote_branch(cls, repo: str):
        if not repo:
            return super().get_remote_branch(repo)
        target = cls.validate_remote_url(repo)
        is_ssh = target is not None and target.scheme == "ssh"
        if is_ssh:
            SSH_WRAPPER.create()
        args, environment = cls.prepare_remote_command(
            ["ls-remote", "--symref", "--", repo, "HEAD"], None, target
        )
        for retry in (True, False):
            try:
                result = cls._popen(args, environment=environment)
            except RepositoryError as error:
                if isinstance(error, RepositoryCommandError):
                    if retry and try_add_ssh_host_key(target, error):
                        continue
                    if is_ssh and (
                        is_ssh_host_key_mismatch_error(error.get_message())
                        or is_ssh_host_key_verification_error(error.get_message())
                    ):
                        raise
                    if target is not None:
                        cls.handle_remote_command_error(
                            error, repo, target, environment
                        )
                report_error("Listing remote branch")
                return super().get_remote_branch(repo)
            break
        for line in result.splitlines():
            if not line.startswith("ref: "):
                continue
            # Parses 'ref: refs/heads/main\tHEAD'
            return line.split("\t")[0].split("refs/heads/")[1]

        report_message("Could not figure out remote branch")
        raise RepositoryError(0, "Could not figure out remote branch")

    @staticmethod
    def git_config_update(
        filename: Path, *updates: tuple[str, str, str | None]
    ) -> None:
        # First, open file read-only to check current settings
        modify = False
        with GitConfigParser(file_or_files=filename, read_only=True) as config:
            for section, key, value in updates:
                with suppress(NoSectionError, NoOptionError):
                    old = config.get(section, key)
                    if value is None:
                        modify = True
                        break
                    if old == value:
                        continue
                if value is not None:
                    modify = True
        if not modify:
            return
        # In case changes are needed, open it for writing as that creates a lock
        # file
        with GitConfigParser(file_or_files=filename, read_only=False) as config:
            for section, key, value in updates:
                try:
                    old = config.get(section, key)
                except NoSectionError:
                    if value is not None:
                        config.add_section(section)
                except NoOptionError:
                    pass
                else:
                    if value is None:
                        config.remove_option(section, key)
                        continue
                    if old == value:
                        continue
                if value is not None:
                    config.set(section, key, value)

    def _checked_config_path(self) -> Path:
        filename = Path(self.path) / ".git" / "config"
        try:
            metadata_mode = filename.parent.stat().st_mode
        except (FileNotFoundError, NotADirectoryError) as error:
            missing = self.checkout_is_missing()
            raise RepositoryInternalError(
                1,
                "repository_checkout_missing"
                if missing
                else "repository_checkout_invalid",
                diagnoses=[
                    {"code": "checkout_missing" if missing else "checkout_invalid"}
                ],
            ) from error
        except OSError as error:
            raise RepositoryError(1, str(error)) from error
        if not stat.S_ISDIR(metadata_mode):
            raise RepositoryInternalError(
                1,
                "repository_checkout_invalid",
                diagnoses=[{"code": "checkout_invalid"}],
            )
        return filename

    def check_config(self) -> None:
        """Validate the checkout and recreate a missing Git configuration."""
        with self.lock:
            filename = self._checked_config_path()
            try:
                mode = filename.lstat().st_mode
            except FileNotFoundError:
                # Recreate the checkout config without persisting runtime policy.
                self.config_update(("core", "bare", "false"))
                return
            except OSError as error:
                raise RepositoryError(1, str(error)) from error
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise RepositoryInternalError(
                    1,
                    "repository_checkout_invalid",
                    diagnoses=[{"code": "checkout_invalid"}],
                )

    def config_update(self, *updates: tuple[str, str, str | None]) -> None:
        with self.lock:
            filename = self._checked_config_path()
            try:
                self.git_config_update(filename, *updates)
            except OSError as error:
                # GitPython wraps FileNotFoundError in OSError and loses errno.
                if isinstance(error.__cause__, FileNotFoundError):
                    missing = self.checkout_is_missing()
                    raise RepositoryInternalError(
                        1,
                        "repository_checkout_missing"
                        if missing
                        else "repository_checkout_invalid",
                        diagnoses=[
                            {
                                "code": "checkout_missing"
                                if missing
                                else "checkout_invalid"
                            }
                        ],
                    ) from error
                raise RepositoryError(1, str(error)) from error

    def get_interrupted_operation(self) -> str | None:
        if self.has_git_file("rebase-apply") or self.has_git_file("rebase-merge"):
            return "rebase"
        if self.has_git_file("MERGE_HEAD"):
            return "merge"
        if self.has_git_file("CHERRY_PICK_HEAD"):
            return "cherry-pick"
        if self.has_git_file("REVERT_HEAD"):
            return "revert"
        return None

    def ensure_no_interrupted_operation(self) -> None:
        operation = self.get_interrupted_operation()
        if operation is not None:
            raise RepositoryInternalError(
                1,
                "repository_interrupted_operation",
                params={"operation": operation},
            )

    def abort_interrupted_operation(self, operation: str) -> None:
        match operation:
            case "merge":
                self.merge(abort=True)
            case "rebase":
                self.rebase(abort=True)
            case "cherry-pick":
                self.execute_abort(["cherry-pick", "--abort"])
                if self.needs_commit():
                    self.execute(["reset", "--hard"], remote_op="none")
            case "revert":
                self.execute_abort(["revert", "--abort"])
                if self.needs_commit():
                    self.execute(["reset", "--hard"], remote_op="none")
            case _:
                raise RepositoryInternalError(
                    1,
                    "repository_unsupported_interrupted_operation",
                    params={"operation": operation},
                )
        self.clean_revision_cache()

    def read_needs_recovery(self) -> bool:
        return (
            GitUpdateWorktree(self).pending()
            or super().read_needs_recovery()
            or (
                self.is_valid()
                and (
                    self.get_interrupted_operation() is not None
                    or self.get_current_branch() in TEMPORARY_BRANCHES
                )
            )
        )

    def check_storage_move(self) -> None:
        worktree = GitUpdateWorktree(self)
        if worktree.pending() or (
            (worktree.directory.exists() or worktree.directory.is_symlink())
            and worktree.legacy_present()
        ):
            raise worktree.recovery_error()

    def recover_lock_session(self) -> list[RepositoryRecoveryEvent]:
        # A pending cleanup can coexist with a usable live checkout. Branch
        # updates and storage moves check for pending state before proceeding.
        recovery_events = GitUpdateWorktree(self).recover()
        recovery_events.extend(super().recover_lock_session())
        if not self.is_valid():
            return recovery_events
        current_branch = self.get_current_branch()
        while operation := self.get_interrupted_operation():
            self.abort_interrupted_operation(operation)
            if self.get_interrupted_operation() is not None:
                raise RepositoryInternalError(
                    1,
                    "repository_recovery_failed",
                    params={"operation": operation},
                )
            recovery_events.append(
                RepositoryRecoveryEvent(
                    operation=operation,
                    details={"branch": current_branch},
                )
            )
        if current_branch not in TEMPORARY_BRANCHES:
            return recovery_events
        self.execute(["reset", "--hard"], remote_op="none")
        self.checkout_with_temp_cleanup(self.branch)
        with suppress(RepositoryCommandError):
            self.execute(["branch", "-D", current_branch], remote_op="none")
        self.clean_revision_cache()
        recovery_events.append(
            RepositoryRecoveryEvent(
                operation="temporary-branch",
                details={
                    "branch": current_branch,
                    "target_branch": self.branch,
                },
            )
        )
        return recovery_events

    def _read_checkout(self, args: list[str]) -> str:
        # A failed reader must leave stale lock cleanup to the exclusive path.
        output = self._popen(
            args, cwd=self.path, local=self.local, merge_err=False, retry=False
        )
        self.last_output = output
        return output

    def get_current_branch(self) -> str:
        if self.lock.is_read_locked and not self.lock.is_locked:
            return self._read_checkout(["branch", "--show-current"]).strip()
        return self.execute(
            ["branch", "--show-current"],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).strip()

    def checkout_with_temp_cleanup(self, branch: str) -> None:
        current_branch = self.get_current_branch()
        command = ["checkout"]
        if current_branch in TEMPORARY_BRANCHES and current_branch != branch:
            command.append("--force")
        command.append(branch)
        self.execute(command, remote_op="none")
        if current_branch in TEMPORARY_BRANCHES and current_branch != branch:
            with suppress(RepositoryCommandError):
                self.execute(["branch", "-D", current_branch], remote_op="none")
            self.clean_revision_cache()

    @staticmethod
    def get_depth() -> Iterator[str]:
        if settings.VCS_CLONE_DEPTH:
            yield "--depth"
            yield str(settings.VCS_CLONE_DEPTH)

    def _get_auth_environment(self, repo: str) -> dict[str, str]:
        if repo.startswith("https://") and urlparse(repo).password:
            # Use URL credentials on the first HTTP request.
            return with_git_config(None, ("http.proactiveAuth", "auto"))
        return {}

    def get_auth_environment(self) -> dict[str, str]:
        if self.component:
            return self._get_auth_environment(self.component.repo)
        return {}

    def revision_exists(self, revision: str) -> bool:
        try:
            self.execute(
                [
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    "--end-of-options",
                    f"{revision}^{{commit}}",
                ],
                remote_op="none",
                needs_lock=False,
                merge_err=False,
            )
        except RepositoryError:
            return False
        return True

    def has_common_history(self, revision: str, other_revision: str) -> bool:
        if not self.revision_exists(other_revision):
            return False
        try:
            return bool(
                self.execute(
                    ["merge-base", "--end-of-options", revision, other_revision],
                    remote_op="none",
                    needs_lock=False,
                    merge_err=False,
                ).strip()
            )
        except RepositoryError:
            return False

    def is_shallow(self) -> bool:
        return self.has_git_file("shallow")

    def deepen_remote_compatibility_history(self, branch: str) -> None:
        """Fetch bounded history for the currently configured remote branch."""
        remote_url = self.get_config("remote.origin.url")
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        self.execute(
            [
                "fetch",
                f"--deepen={self.remote_compatibility_deepen}",
                "--no-tags",
                "--",
                remote_url,
                refspec,
            ],
            remote_op="none",
            environment=self._get_auth_environment(remote_url),
            merge_err=False,
            remote_url=remote_url,
        )
        self.clean_revision_cache()

    def get_compatibility_revisions(self, branch: str) -> Iterator[str]:
        yield "HEAD"
        yield self.get_remote_branch_name(branch)
        if self.component is None:
            return
        for revision in (self.component.local_revision, self.component.remote_revision):
            if is_valid_revision_hash(revision):
                yield revision

    def validate_remote_compatibility(self, pull_url: str, branch: str) -> None:
        """Validate that a remote branch shares history with this checkout."""
        branch = self.validate_branch_name(branch)
        validation_ref = f"refs/weblate/validation/{branch}"
        refspec = f"+refs/heads/{branch}:{validation_ref}"

        with self.lock:
            try:
                self.execute(
                    [
                        "fetch",
                        "--no-tags",
                        "--",
                        pull_url,
                        refspec,
                    ],
                    remote_op="none",
                    environment=self._get_auth_environment(pull_url),
                    merge_err=False,
                    remote_url=pull_url,
                )
                if any(
                    self.has_common_history(validation_ref, revision)
                    for revision in self.get_compatibility_revisions(branch)
                ):
                    return
                if self.is_shallow():
                    with suppress(RepositoryError):
                        self.deepen_remote_compatibility_history(branch)
                    if any(
                        self.has_common_history(validation_ref, revision)
                        for revision in self.get_compatibility_revisions(branch)
                    ):
                        return
                    if self.is_shallow():
                        raise RepositoryValidationError(
                            0,
                            "repository_remote_branch_shallow",
                        )
            finally:
                with suppress(RepositoryError):
                    self.execute(
                        ["update-ref", "-d", validation_ref],
                        remote_op="none",
                        merge_err=False,
                    )

        raise RepositoryValidationError(
            0,
            "repository_remote_branch_unrelated",
        )

    def _clone(self, source: str, target: str, branch: str) -> None:
        """Clone repository without a protected target binding."""
        self._clone_resolved(source, target, branch, None)

    def _clone_resolved(
        self,
        source: str,
        target: str,
        branch: str,
        remote_target: ResolvedRepositoryURL | None,
    ) -> None:
        """Clone repository."""
        branch = self.validate_branch_name(branch)
        args, environment = self.prepare_remote_command(
            [
                "clone",
                *self.get_depth(),
                "--no-tags",
                "--branch",
                branch,
                "--",
                source,
                target,
            ],
            self._get_auth_environment(source),
            remote_target,
        )
        try:
            self._popen(args, environment=environment)
        except RepositoryCommandError as error:
            if remote_target is not None:
                self.handle_remote_command_error(
                    error,
                    source,
                    remote_target,
                    environment,
                )
            raise

    def get_config(self, path):
        """Read entry from configuration."""
        return self.execute(
            ["config", path],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).strip()

    def clear_interrupted_operation(self) -> None:
        """Clear interrupted Git operation metadata before a hard reset."""
        for directory in ("rebase-apply", "rebase-merge", "sequencer"):
            remove_tree(self.get_git_file_path(directory), ignore_errors=True)
        for filename in (
            "AUTO_MERGE",
            "CHERRY_PICK_HEAD",
            "MERGE_HEAD",
            "MERGE_MODE",
            "MERGE_MSG",
            "REBASE_HEAD",
            "REVERT_HEAD",
        ):
            with suppress(OSError):
                self.get_git_file_path(filename).unlink()

    @contextmanager
    def defer_worktree_reset(self) -> Generator[None]:
        token = self._deferred_reset_lock.set(self.lock.name)
        try:
            yield
        finally:
            self._deferred_reset_lock.reset(token)

    def supersede_worktree_publication_on_commit(self) -> None:
        GitUpdateWorktree(self).supersede_publication_on_commit()

    def reset(self) -> None:
        """Reset working copy to match remote branch."""
        self.clear_interrupted_operation()
        current_branch = self.get_current_branch()
        local_branch = self.get_local_branch_name()
        if current_branch != local_branch:
            self.execute(["checkout", "--force", local_branch], remote_op="none")
            if current_branch in TEMPORARY_BRANCHES:
                with suppress(RepositoryCommandError):
                    self.execute(["branch", "-D", current_branch], remote_op="none")
        self.execute(
            ["reset", "--hard", self.get_remote_branch_name()],
            remote_op="none",
        )
        self.clear_interrupted_operation()
        self.clean_revision_cache()
        if self._deferred_reset_lock.get() != self.lock.name:
            self.finish_worktree_reset()

    def finish_worktree_reset(self) -> None:
        GitUpdateWorktree(self).recover(reset=True)

    def reset_to_revision(self, revision: str) -> None:
        """Reset working copy to a local revision."""
        if not is_valid_revision_hash(revision):
            raise RepositoryError(0, "Invalid revision object ID")
        self.execute(["reset", "--hard", revision], remote_op="none")
        self.clean_revision_cache()

    def get_git_file_path(self, name: str) -> Path:
        return Path(self.path) / ".git" / name

    def is_recoverable_abort_lock(self, lock: Path) -> bool:
        git_dir = self.get_git_file_path("")
        validated_lock = self.resolve_lock_path(lock, git_dir)
        if validated_lock is None:
            return False
        _, relative_lock = validated_lock
        if len(relative_lock.parts) == 1:
            return relative_lock.name in RECOVERABLE_ABORT_LOCKS
        return (
            len(relative_lock.parts) >= 3
            and relative_lock.parts[:2] == ("refs", "heads")
            and relative_lock.suffix == ".lock"
        )

    def cleanup_interrupted_abort_lock(self, message: str) -> bool:
        if not self.lock.is_locked or not message:
            return False
        git_dir = self.get_git_file_path("")
        lock_paths = [
            Path(lock)
            for lock in LOCK_ERROR.findall(message)
            if ".git/" in lock
            and self.resolve_lock_path(Path(lock), git_dir) is not None
        ]
        if len(lock_paths) != 1:
            return False
        lock = lock_paths[0]
        if not self.is_recoverable_abort_lock(lock):
            return False
        if not self.cleanup_stale_lock(lock, git_dir):
            return False
        self.add_breadcrumb(
            "cleanup interrupted git abort lock",
            lock=lock.as_posix(),
        )
        return True

    def execute_abort(self, args: list[str]) -> None:
        try:
            output = self.execute(args, remote_op="none")
        except RepositoryCommandError as error:
            if not self.cleanup_interrupted_abort_lock(error.args[0]):
                raise
            if self.get_interrupted_operation() == args[0]:
                self.execute(args, remote_op="none")
        else:
            if (
                self.cleanup_interrupted_abort_lock(output)
                and self.get_interrupted_operation() == args[0]
            ):
                self.execute(args, remote_op="none")

    def rebase(self, abort=False) -> None:
        """Rebase working copy on top of remote branch."""
        if abort:
            if self.has_git_file("rebase-apply") or self.has_git_file("rebase-merge"):
                self.execute_abort(["rebase", "--abort"])
                if self.needs_commit():
                    self.execute(["reset", "--hard"], remote_op="none")
        else:
            GitUpdateWorktree(self).run(
                operation="rebase",
                arguments=[
                    "--no-update-refs",
                    "--no-autostash",
                    *self.get_gpg_sign_args(),
                ],
                upstream_first=False,
            )
        self.clean_revision_cache()

    def has_git_file(self, name):
        return self.get_git_file_path(name).exists()

    def has_rev(self, rev) -> bool:
        try:
            self.execute(
                ["rev-parse", "--verify", "--end-of-options", rev],
                remote_op="none",
                needs_lock=False,
            )
        except RepositoryError:
            return False
        return True

    def merge(
        self, abort: bool = False, message: str | None = None, no_ff: bool = False
    ) -> None:
        """Merge remote branch or reverts the merge."""
        current_branch = self.validate_branch_name(self.branch)
        tmp = "weblate-merge-tmp"
        if abort:
            interrupted = self.has_rev("MERGE_HEAD")
            if interrupted:
                self.execute_abort(["merge", "--abort"])
            if interrupted or self.get_current_branch() == tmp:
                if self.needs_commit():
                    self.execute(["reset", "--hard"], remote_op="none")
                self.execute(["checkout", current_branch], remote_op="none")
            self.delete_branch(tmp)
        else:
            remote = self.get_remote_branch_name()
            # Put upstream first so merge commits show Weblate's changes.
            arguments = [
                "--no-autostash",
                "--message",
                message or f"Merge branch {remote!r} into Weblate",
            ]
            if no_ff:
                arguments.append("--no-ff")
            GitUpdateWorktree(self).run(
                operation="merge",
                arguments=[*arguments, *self.get_gpg_sign_args()],
                upstream_first=True,
            )
        self.clean_revision_cache()

    def delete_branch(self, name) -> None:
        if self.has_branch(name):
            self.execute(["branch", "-D", name], remote_op="none")

    def needs_commit(self, filenames: list[str] | None = None) -> bool:
        """Check whether repository needs commit."""
        if filenames == []:
            return False
        cmd = ["--no-optional-locks", "status", "--porcelain"]
        if filenames is not None:
            cmd.extend(["--untracked-files=all", "--ignored=traditional", "--"])
            cmd.extend(filenames)
        if not self.lock.is_locked:
            with self.lock.read():
                if self.component is None or self.config_is_current():
                    # Retry under exclusive ownership for normal error handling.
                    with suppress(RepositoryError):
                        return bool(self._read_checkout(cmd))
        with self.lock:
            status = self.execute(cmd, remote_op="none", merge_err=False)
        return bool(status)

    def show(self, revision: str) -> str:
        """
        Get the content of the revision.

        Used in tests.
        """
        return self.execute(
            ["show", "--end-of-options", revision],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )

    @staticmethod
    def get_gpg_sign_args():
        sign_key = get_gpg_sign_key()
        if sign_key:
            return [f"--gpg-sign={sign_key}"]
        return []

    def _get_revision_info(self, revision: str) -> RawCommitInfo:
        """Return dictionary with detailed revision info."""
        text = self.execute(
            [
                "log",
                "-1",
                "--format=fuller",
                "--date=rfc",
                "--abbrev-commit",
                "--end-of-options",
                revision,
            ],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )

        result = {"revision": revision}

        message = []

        header = True

        for line in text.splitlines():
            if header:
                if not line:
                    header = False
                elif line.startswith("commit"):
                    result["shortrevision"] = line.split()[1]
                else:
                    name, value = line.strip().split(":", 1)
                    value = value.strip()
                    name = name.lower()
                    result[name] = value
                    if "<" in value:
                        parsed = value.split("<", 1)
                        result[f"{name}_name"] = parsed[0].strip()
                        result[f"{name}_email"] = parsed[1].rstrip(">")
            else:
                message.append(line.strip())

        result["message"] = "\n".join(message)
        result["summary"] = message[0] if message else ""

        return cast("RawCommitInfo", result)

    def log_revisions(self, refspec):
        """Return revision log for given refspec."""
        return self.execute(
            ["log", "--format=format:%H", "--end-of-options", refspec, "--"],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).splitlines()

    @classmethod
    def _get_version(cls) -> str:
        """Return VCS program version."""
        return cls._popen(["--version"], merge_err=False).split()[2]

    def commit(
        self,
        message: str,
        author: str | None = None,
        timestamp: datetime | None = None,
        files: list[str] | None = None,
        *,
        author_identity: tuple[str, str] | None = None,
    ) -> bool:
        """Create new revision."""
        if files == []:
            return False
        # Add files one by one, this has to deal with
        # removed, untracked and non existing files
        if files is not None:
            for name in files:
                try:
                    # Resolving symlinks is needed for symlinks in directory structure
                    self.execute(
                        ["add", "--force", "--", self.resolve_symlinks(name)],
                        remote_op="none",
                    )
                except RepositoryError:
                    continue
        else:
            self.execute(["add", self.path], remote_op="none")

        # Bail out if there is nothing to commit.
        # This can easily happen with squashing and reverting changes.
        if not self.needs_commit(files):
            return False

        # Build the commit command
        cmd = ["commit", "--file", "-"]
        if author and author_identity is None:
            cmd.extend(["--author", author])
        if timestamp is not None:
            cmd.extend(["--date", timestamp.isoformat()])
        cmd.extend(self.get_gpg_sign_args())

        # Execute it
        environment = (
            {
                "GIT_AUTHOR_NAME": author_identity[0],
                "GIT_AUTHOR_EMAIL": author_identity[1],
            }
            if author_identity is not None
            else None
        )
        self.execute(cmd, remote_op="none", stdin=message, environment=environment)
        # Clean cache
        self.clean_revision_cache()

        return True

    def remove(
        self,
        files: list[str],
        message: str,
        author: str | None = None,
        extra_commit_files: list[str] | None = None,
    ) -> None:
        """Remove files and creates new revision."""
        self.execute(["rm", "--force", "--", *files], remote_op="none")
        self.commit(message, author, files=files + (extra_commit_files or []))

    def get_remote_configure(
        self, pull_url: str, push_url: str, branch: str, fast: bool = True
    ) -> tuple[tuple[str, str, str | None], ...]:
        return ()

    def configure_remote(
        self, pull_url: str, push_url: str, branch: str, fast: bool = True
    ) -> None:
        """Configure remote repository."""
        branch = self.validate_branch_name(branch)
        escaped_branch = dumps(branch, ensure_ascii=False)
        self.config_update(
            # Pull url
            ('remote "origin"', "url", pull_url),
            # Push URL, None remove it
            ('remote "origin"', "pushurl", push_url or None),
            # Fetch only current branch, others are fetched later in post_configure
            (
                'remote "origin"',
                "fetch",
                (
                    f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
                    if fast
                    else "+refs/heads/*:refs/remotes/origin/*"
                ),
            ),
            # Disable fetching tags
            ('remote "origin"', "tagOpt", "--no-tags"),
            # Set branch to track
            (f"branch {escaped_branch}", "remote", "origin"),
            (
                f"branch {escaped_branch}",
                "merge",
                f"refs/heads/{branch}",
            ),
            *self.get_remote_configure(pull_url, push_url, branch, fast),
        )
        self.branch = branch

    def list_branches(self, *args: str) -> list[str]:
        cmd = ["branch", "--list", *args]
        # (we get additional * there indicating current branch)
        return [
            x.lstrip("*").strip()
            for x in self.execute(
                cmd,
                remote_op="none",
                needs_lock=False,
                merge_err=False,
            ).splitlines()
        ]

    def has_branch(self, branch) -> bool:
        branches = self.list_branches()
        return branch in branches

    def configure_branch(self, branch: str) -> None:
        """Configure repository branch."""
        branch = self.validate_branch_name(branch)
        # Add branch
        if not self.has_branch(branch):
            self.execute(
                ["checkout", "-b", branch, f"origin/{branch}"],
                remote_op="none",
            )
        else:
            # Ensure it tracks correct upstream
            self.config_update((f'branch "{branch}"', "remote", "origin"))

        # Checkout
        self.checkout_with_temp_cleanup(branch)
        self.branch = branch

    def describe(self) -> str:
        """Verbosely describes current revision."""
        return self.execute(
            ["describe", "--always"],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).strip()

    @classmethod
    def global_setup(cls) -> None:
        """Perform global settings."""
        home = data_path("home")
        merge_driver = cls.get_merge_driver("po")
        if merge_driver is not None:
            filename = home / ".gitconfig"
            attempts = 0
            while attempts < 5:
                try:
                    cls.git_config_update(
                        filename,
                        (
                            'merge "weblate-merge-gettext-po"',
                            "name",
                            "Weblate merge driver for gettext PO files",
                        ),
                        (
                            'merge "weblate-merge-gettext-po"',
                            "driver",
                            f"{merge_driver} %O %A %B %P",
                        ),
                    )
                    break
                except OSError:
                    attempts += 1
                    sleep(attempts * 0.1)

        # Use it for *.po by default
        configfile = home / ".config" / "git" / "attributes"
        if not configfile.exists():
            configfile.parent.mkdir(parents=True, exist_ok=True)
            configfile.write_text("*.po merge=weblate-merge-gettext-po\n")

    def get_file(self, path, revision) -> str:
        """Return content of file at given revision."""
        return self.execute(
            ["show", "--end-of-options", f"{revision}:{path}"],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )

    def remove_stale_branches(self) -> None:
        """Remove stale branches and tags from the repository."""
        # Resolving the authentication environment can fail for GitHub App
        # repositories when an installation token cannot be minted. That is
        # non-fatal for this optional prune, so skip it instead of aborting
        # maintenance. The remote URL is still validated inside execute(), so
        # unreachable or private remotes keep being rejected as before.
        try:
            auth_environment = self.get_auth_environment()
        except RepositoryError:
            auth_environment = None
        if auth_environment is not None:
            # Prune remote branches, this can fail if repository is unreachable
            with suppress(RepositoryCommandError):
                self.execute(
                    ["remote", "prune", "origin"],
                    remote_op="pull",
                    environment=auth_environment,
                )
        # Remove possible stale branches
        local_branch = self.get_local_branch_name()
        for branch in self.list_branches():
            if branch != local_branch:
                self.execute(
                    ["branch", "--delete", "--force", "--", branch], remote_op="none"
                )
        # Remove any tags
        for tag in self.execute(
            ["tag", "--list"],
            remote_op="none",
            merge_err=False,
        ).splitlines():
            self.execute(["tag", "--delete", "--", tag], remote_op="none")

    def cleanup_files(self) -> None:
        """Remove not tracked files from the repository."""
        self.execute(["clean", "-f", "-d"], remote_op="none")

    def _remote_heads(self, *refs: str, timeout: float) -> list[str]:
        output = self.execute(
            ["ls-remote", "--heads", "origin", *refs],
            remote_op="pull",
            needs_lock=False,
            environment=self.get_auth_environment(),
            merge_err=False,
            timeout=timeout,
            # Local checkout status does not help diagnose remote branch discovery.
            log_status=False,
        )
        return [line.split("\t", 1)[1] for line in output.splitlines()]

    def list_remote_branches(self, *, timeout: float = 3600) -> list[str]:
        return [
            ref.removeprefix("refs/heads/")
            for ref in self._remote_heads(timeout=timeout)
        ]

    def has_remote_branch(self, branch: str, *, timeout: float) -> bool:
        """Check exactly one ref. Transport failures propagate to the caller."""
        try:
            branch = self.validate_branch_name(branch)
        except RepositoryError:
            return False
        ref = f"refs/heads/{branch}"
        return ref in self._remote_heads(ref, timeout=timeout)

    def get_local_branch_name(self) -> str:
        return self.branch

    def update_remote(self) -> None:
        """Update remote repository."""
        branch = self.validate_branch_name(self.branch)
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        # Update existing branch only, not changing depth
        self.execute(
            ["fetch", "--no-tags", "origin", refspec],
            remote_op="pull",
            environment=self.get_auth_environment(),
        )
        self.clean_revision_cache()

    def get_push_command(self, *, force: bool | None = None) -> list[str]:
        """
        Build the push command.

        Pass ``force`` to decide explicitly, otherwise the component's
        :class:`~weblate.vcs.params.GitForcePush` parameter is consulted.
        """
        if force is None:
            force = self.uses_force_push(self.component)
        if force:
            return [*self._cmd_push, "--force"]
        return list(self._cmd_push)

    # pylint: disable-next=useless-return
    def push(self, branch: str, *, force: bool | None = None) -> str | None:
        """Push given branch to remote repository."""
        current_branch = self.validate_branch_name(self.branch)
        refspec = (
            f"{current_branch}:{self.validate_branch_name(branch)}"
            if branch
            else current_branch
        )
        self.execute(
            [
                *self.get_push_command(force=force),
                "origin",
                refspec,
            ],
            remote_op="push",
            environment=self.get_auth_environment(),
        )
        # pylint: disable-next=useless-return
        return None

    def unshallow(self) -> None:
        self.execute(
            ["fetch", "--unshallow"],
            remote_op="pull",
            environment=self.get_auth_environment(),
        )

    def parse_changed_files(self, lines: list[str]) -> Iterator[str]:
        """Parse output with changed files."""
        # Strip action prefix we do not use
        for line in lines:
            yield from line.split("\t")[1:]

    def status(self) -> str:
        result = [super().status()]
        cleanups = self.execute(
            ["clean", "-f", "-d", "-n"],
            remote_op="none",
            needs_lock=False,
        )
        if cleanups:
            result.extend(("", gettext("Possible cleanups:"), "", cleanups))

        return "\n".join(result)

    def compact(self) -> None:
        self.execute(["gc"], remote_op="none")

    def maintenance(self) -> None:
        # Expire old reflog entries (using Git defaults)
        self.execute(["reflog", "expire"], remote_op="none")
        # Super will invoke remove_stale_branches() and compact()
        super().maintenance()


class GitWithGerritRepository(GitRepository):
    name: ClassVar[StrOrPromise] = "Gerrit"
    required_commands: ClassVar[tuple[str, ...]] = ("git", "git-review")
    req_version: ClassVar[str] = "1.27.0"
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes to Gerrit for a review."
    )
    pushes_to_different_location: ClassVar[bool] = True

    @classmethod
    def _get_version(cls) -> str:
        """Return VCS program version."""
        return cls._popen(["review", "--version"], merge_err=True).split()[-1]

    @classmethod
    def is_supported(cls) -> bool:
        """Check both Git and git-review versions."""
        return GitRepository.is_supported() and super().is_supported()

    @classmethod
    def validate_review_target(cls, branch: str) -> str:
        """Validate Gerrit review target, including optional push options."""
        review_target = super().validate_branch_name(branch)
        super().validate_branch_name(review_target.split("%", 1)[0])
        return review_target

    @classmethod
    def validate_branch_name(cls, branch: str) -> str:
        """Validate Gerrit branch name without optional push options."""
        review_target = cls.validate_review_target(branch)
        return super().validate_branch_name(review_target.split("%", 1)[0])

    @classmethod
    def get_gerrit_branch_name(cls, branch: str) -> str:
        """Return actual branch name from Gerrit review target."""
        return cls.validate_branch_name(branch)

    def get_username_from_url(self, url) -> str:
        if url is not None:
            if url.startswith("git@"):
                return url.split(":")[-1].split("/")[0]
            if url.startswith(("ssh://", "https://")):
                parsed = urlparse(url)
                if parsed.username:
                    return parsed.username
                return parsed.path.split("/")[1]
            return ""
        return ""

    def get_gerrit_fetch_refspec(self, branch: str) -> str:
        branch = self.get_gerrit_branch_name(branch)
        return f"+refs/heads/{branch}:refs/remotes/gerrit/{branch}"

    def get_remote_branch_name(self, branch: str | None = None) -> str:
        branch_name = self.get_gerrit_branch_name(branch or self.branch)
        return f"origin/{branch_name}"

    def get_local_branch_name(self) -> str:
        return self.get_gerrit_branch_name(self.branch)

    def checkout_with_temp_cleanup(self, branch: str) -> None:
        super().checkout_with_temp_cleanup(self.get_gerrit_branch_name(branch))

    def configure_branch(self, branch: str) -> None:
        review_target = self.validate_review_target(branch)
        super().configure_branch(branch)
        self.branch = review_target

    def configure_gerrit_target_branch(self, branch: str) -> None:
        self.config_update(
            ('remote "gerrit"', "fetch", self.get_gerrit_fetch_refspec(branch)),
            ('remote "gerrit"', "tagOpt", "--no-tags"),
            ('remote "gerrit"', "pushurl", None),
            ("gitreview", "usepushurl", "0"),
            # Remote credentials are already in the validated URL. Clear a
            # username that older versions may have stored with its password.
            ("gitreview", "username", None),
        )

    def validate_gitreview(self) -> None:
        """Reject checkout configuration that could read outside the repository."""
        try:
            self.resolve_symlinks(".gitreview")
        except RepositorySymlinkError as error:
            raise RepositoryError(0, "Invalid .gitreview file") from error

    def push(self, branch: str, *, force: bool | None = None) -> None:
        target_branch = self.validate_review_target(branch or self.branch)
        if self.needs_push(branch):
            self.validate_gitreview()
            self.configure_gerrit_target_branch(target_branch)
            try:
                self.execute(
                    ["review", "--remote", "gerrit", "--yes", target_branch],
                    remote_op="push",
                )
            except RepositoryError as error:
                if "(no new changes)" in str(error):
                    return
                raise

    def get_remote_configure(
        self, pull_url: str, push_url: str, branch: str, fast: bool = True
    ) -> tuple[tuple[str, str, str | None], ...]:
        if push_url:
            gerrit_user = self.get_username_from_url(push_url)
            return (
                ('remote "gerrit"', "url", push_url),
                ('remote "gerrit"', "fetch", self.get_gerrit_fetch_refspec(branch)),
                ('remote "gerrit"', "tagOpt", "--no-tags"),
                ('remote "gerrit"', "pushurl", None),
                ("gitreview", "username", gerrit_user),
                ("gitreview", "usepushurl", "0"),
            )
        return (
            ('remote "gerrit"', "url", None),
            ('remote "gerrit"', "fetch", None),
            ('remote "gerrit"', "tagOpt", None),
            ('remote "gerrit"', "pushurl", None),
            ("gitreview", "usepushurl", "0"),
        )


class SubversionRepository(GitRepository):
    isolates_branch_updates: ClassVar[bool] = False
    name: ClassVar[StrOrPromise] = "Subversion"
    # The git-svn helper is installed in Git's exec path rather than PATH. Finding
    # it would require executing Git, while this check deliberately stays cheap.
    required_commands: ClassVar[tuple[str, ...]] = ("git", "svn")
    default_branch: ClassVar[str] = "master"
    supports_remote_compatibility_validation: ClassVar[bool] = False
    pinned_remote_schemes: ClassVar[frozenset[str]] = frozenset()
    supports_scp_urls: ClassVar[bool] = False
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will commit changes to the Subversion repository."
    )

    needs_push_url: ClassVar[bool] = False

    def __init__(
        self,
        path: str,
        *,
        branch: str | None = None,
        component: Component | None = None,
        local: bool = False,
    ) -> None:
        super().__init__(path, branch=branch, component=component, local=local)
        self._fetch_revision: str | None = None

    @classmethod
    def is_safe_backup_metadata_path(cls, parts: tuple[str, ...]) -> bool:
        """Return whether git-svn metadata can be restored from a backup."""
        return super().is_safe_backup_metadata_path(parts) or (
            len(parts) > 2 and parts[0] == "svn" and parts[-1].startswith(".rev_map.")
        )

    @classmethod
    def global_setup(cls) -> None:
        """Perform global settings."""
        dirname = os.path.join(data_dir("home"), ".subversion")
        filename = os.path.join(dirname, "config")
        if not os.path.exists(dirname):
            os.makedirs(dirname)
        config = RawConfigParser()
        config.read(filename)
        section = "auth"
        option = "password-stores"
        value = ""
        if not config.has_section(section):
            config.add_section(section)
        if config.has_option(section, option) and config.get(section, option) == value:
            return
        config.set(section, option, value)
        with open(filename, "w", encoding="utf-8") as handle:
            config.write(handle)

    @classmethod
    def _get_version(cls) -> str:
        """Return VCS program version."""
        return cls._popen(["svn", "--version"], merge_err=False).split()[2]

    @classmethod
    def is_stdlayout(cls, url) -> bool:
        output = cls._popen(["svn", "ls", url], fullcmd=True).splitlines()
        return "trunk/" in output

    @classmethod
    def get_last_repo_revision(cls, url):
        output = cls._popen(
            ["svn", "log", url, "--limit=1", "--xml"],
            fullcmd=True,
            raw=True,
            merge_err=False,
        )
        tree = parse_xml(output)
        entry = tree.find("logentry")
        if entry is not None:
            return entry.get("revision")
        return None

    @classmethod
    def get_remote_args(cls, source, target):
        result = ["--prefix=origin/", "--", source, target]
        if cls.is_stdlayout(source):
            result.insert(0, "--stdlayout")
            revision = cls.get_last_repo_revision(f"{source}/trunk/")
        else:
            revision = cls.get_last_repo_revision(source)
        if revision:
            revision = f"--revision={revision}:HEAD"

        return result, revision

    def configure_remote(
        self, pull_url: str, push_url: str, branch: str, fast: bool = True
    ) -> None:
        """
        Initialize the git-svn repository.

        This does not support switching remote as it's quite complex:
        https://git.wiki.kernel.org/index.php/GitSvnSwitch

        The git svn init errors in case the URL is not matching.
        """
        self.validate_remote_url(pull_url)
        try:
            existing = self.get_config("svn-remote.svn.url")
        except RepositoryError:
            existing = None
        if existing:
            # The URL is root of the repository, while we get full path
            if not pull_url.startswith(existing):
                raise RepositoryError(-1, "Can not switch subversion URL")
            return
        args, self._fetch_revision = self.get_remote_args(pull_url, self.path)
        self.execute(["svn", "init", *args], remote_op="none")

    def update_remote(self) -> None:
        """Update remote repository."""
        if self._fetch_revision:
            self.execute(["svn", "fetch", self._fetch_revision], remote_op="pull")
            self._fetch_revision = None
        else:
            self.execute(["svn", "fetch", "--parent"], remote_op="pull")
        self.clean_revision_cache()

    def _clone(
        self,
        source: str,
        target: str,
        branch: str,
    ) -> None:
        """Clone svn repository with git-svn."""
        args, revision = self.get_remote_args(source, target)
        if revision:
            args.insert(0, revision)
        self._popen(["svn", "clone", *args])

    def _clone_resolved(
        self,
        source: str,
        target: str,
        branch: str,
        remote_target: ResolvedRepositoryURL | None,
    ) -> None:
        self._clone(source, target, branch)

    def merge(
        self, abort: bool = False, message: str | None = None, no_ff: bool = False
    ) -> None:
        """
        Rebases.

        Git-svn does not support merge.
        """
        self.rebase(abort)
        self.clean_revision_cache()

    def rebase(self, abort=False) -> None:
        """
        Rebase remote branch or reverts the rebase.

        Git-svn does not support merge.
        """
        if abort:
            self.execute_abort(["rebase", "--abort"])
        else:
            self.execute(["svn", "rebase"], remote_op="pull")
        self.clean_revision_cache()

    @cached_property
    def last_remote_revision(self) -> str:
        """Return last remote revision."""
        return self.execute(
            ["log", "-n", "1", "--format=format:%H", self.get_remote_branch_name()],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )

    def get_remote_branch_name(self, branch: str | None = None) -> str:
        """
        Return the remote branch name.

        trunk if local branch is master, local branch otherwise.
        """
        branch_name = (
            self.validate_branch_name(self.branch)
            if not branch
            else self.validate_branch_name(branch)
        )
        if branch_name == self.default_branch:
            fetch = self.get_config("svn-remote.svn.fetch")
            if "origin/trunk" in fetch:
                return "origin/trunk"
            if "origin/git-svn" in fetch:
                return "origin/git-svn"
        return f"origin/{branch_name}"

    def list_remote_branches(self, *, timeout: float = 3600) -> list[str]:
        return []

    def push(self, branch: str, *, force: bool | None = None) -> None:
        """Push given branch to remote repository."""
        self.execute(
            ["svn", "dcommit", self.validate_branch_name(self.branch)],
            remote_op="pull",
        )


class GitForcePushRepository(GitRepository):
    """
    Deprecated Git backend which always force pushes.

    Superseded by the :class:`~weblate.vcs.params.GitForcePush` parameter of the
    plain Git backend; kept for installations which still list it in
    :setting:`VCS_BACKENDS`.
    """

    name: ClassVar[StrOrPromise] = gettext_lazy("Git with force push")
    identifier: ClassVar[str] = "git-force-push"
    push_label: ClassVar[StrOrPromise] = FORCE_PUSH_LABEL

    def get_push_command(self, *, force: bool | None = None) -> list[str]:
        return [*self._cmd_push, "--force"]


class GitMergeRequestBase(GitRepository):
    needs_push_url: ClassVar[bool] = False
    pushes_to_different_location: ClassVar[bool] = True
    api_service_name: ClassVar[str] = "Git hosting"
    identifier: ClassVar[str]
    API_TEMPLATE: ClassVar[str]
    REQUIRED_CONFIG: ClassVar[set[str]] = {"username", "token"}
    OPTIONAL_CONFIG: ClassVar[set[str]] = {"scheme"}
    fork_configuration_version: ClassVar[int | None] = None
    supports_nested_slug: ClassVar[bool] = False
    supports_nested_owner: ClassVar[bool] = False
    allows_empty_owner: ClassVar[bool] = False
    direct_push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes to the upstream repository."
    )

    def creates_merge_request(self) -> bool:
        """Check whether pushing should open a merge request."""
        return bool(self.get_vcs_param(CreateMergeRequest))

    @classmethod
    def get_push_label(cls, component: Component | None = None) -> StrOrPromise:
        if component is not None and not CreateMergeRequest.get_value(
            component.vcs_params
        ):
            return cls.direct_push_label
        return super().get_push_label(component)

    def get_fork_branch_name(self) -> str:
        """Get the fork branch name used for pushing."""
        if self.component is not None:
            return self.get_component_fork_branch_name(self.component)
        return f"weblate-{self.branch}"

    @staticmethod
    def get_component_fork_branch_name(component: Component) -> str:
        return f"weblate-{component.project.slug}-{component.slug}"

    def get_tracked_outgoing_revisions(self) -> list[str]:
        """List revisions missing from the tracked upstream branch."""
        return super().get_outgoing_revisions()

    def get_outgoing_revisions(self, branch: str | None = None) -> list[str]:
        """
        List outgoing commits.

        For merge request workflows, we need to check against both the origin
        remote (to see if commits are already merged) and the fork remote (to see
        if commits are already pushed but not merged). This prevents creating
        duplicate merge requests when commits have already been merged, while also
        avoiding unnecessary pushes when commits are already in the fork.
        """
        # Check if fork is used for this branch (default and matching branches use fork)
        if not self.should_use_fork(branch):
            # Fork not used: check specified branch directly on origin
            return super().get_outgoing_revisions(branch)

        # Fork workflow: check if commits have been merged to origin's pull branch
        # Omit branch parameter to check the repository's default pull branch
        origin_outgoing = super().get_outgoing_revisions()
        if not origin_outgoing:
            # All commits are in origin, nothing to push
            return []

        # Check if commits are in the fork (already pushed)
        # The fork branch name is determined by get_fork_branch_name()
        credentials = self.get_credentials()
        fork_remote = credentials["username"]
        fork_branch_name = self.get_fork_branch_name()
        fork_branch = f"{fork_remote}/{fork_branch_name}"

        try:
            fork_outgoing = set(
                self.log_revisions(self.ref_from_remote.format(fork_branch))
            )
        except RepositoryError:
            # Fork branch doesn't exist yet or is not accessible,
            # indicating commits haven't been pushed to fork
            return origin_outgoing

        # Commits still need to be pushed only when they are missing from both
        # the target branch and the fork branch.
        return [revision for revision in origin_outgoing if revision in fork_outgoing]

    def merge(
        self, abort: bool = False, message: str | None = None, no_ff: bool = False
    ) -> None:
        """Merge remote branch or reverts the merge."""
        current_branch = self.validate_branch_name(self.branch)
        # This reverts merge behavior of pure git backend
        # as we're expecting there will be an additional merge
        # commit created from the merge request.
        if abort:
            self.execute_abort(["merge", "--abort"])
            # Needed for compatibility with original merge code
            self.execute(["checkout", current_branch], remote_op="none")
        else:
            remote = self.get_remote_branch_name()
            default_message = (
                f"Merge remote-tracking branch '{remote}' into {current_branch}"
            )
            arguments = ["--no-autostash", "--message", default_message]
            if no_ff:
                arguments.append("--no-ff")
            GitUpdateWorktree(self).run(
                operation="merge",
                arguments=[*arguments, *self.get_gpg_sign_args()],
                upstream_first=False,
            )
        self.clean_revision_cache()

    def parse_repo_url(
        self, repo: str | None = None
    ) -> tuple[str | None, str | None, str | None, str, str, str]:
        if repo is None:
            component = self.component
            if component is None:
                raise RepositoryError(0, "Repository operation requires component.")
            repo = component.push or component.repo
        parsed = urlparse(repo)
        host = parsed.hostname
        scheme: str | None = parsed.scheme
        username: str | None = parsed.username
        password: str | None = parsed.password
        if not host:
            if ":" in repo:
                # Assume SSH URL
                host, path = repo.split(":", 1)
                host = host.split("@")[-1]
                scheme = None
            else:
                host = repo
                path = ""
                scheme = None
        else:
            path = parsed.path
        parts = path.split(":")[-1].rstrip("/").split("/")
        last_part = parts[-1]
        last_part = last_part.removesuffix(".git")
        slug_parts = [last_part]
        owner = ""
        for part in parts[:-1]:
            if not part:
                continue
            if not owner:
                owner = part
                continue
            slug_parts.insert(-1, part)
        slug = "/".join(slug_parts)
        return (scheme, username, password, host, owner, slug)

    def format_url(
        self, scheme: str, hostname: str, owner: str, slug: str, **extra: str
    ) -> str:
        self.validate_repo_path(owner, slug)
        # Clone URLs can already contain escapes; normalize once after validation.
        owner = urllib.parse.unquote(owner)
        slug = urllib.parse.unquote(slug)
        return self.API_TEMPLATE.format(
            host=hostname,
            owner=urllib.parse.quote(owner, safe="/"),
            slug=urllib.parse.quote(slug, safe="/"),
            owner_url=urllib.parse.quote_plus(owner),
            slug_url=urllib.parse.quote_plus(slug),
            scheme=scheme,
            **extra,
        )

    @classmethod
    def validate_repo_path(cls, owner: str, slug: str) -> None:
        """Keep repository names inside their expected hosting API path."""
        for value, nested, allow_empty in (
            (owner, cls.supports_nested_owner, cls.allows_empty_owner),
            (slug, cls.supports_nested_slug, False),
        ):
            if not value and allow_empty:
                continue
            if not value or (not nested and "/" in value):
                raise RepositoryError(0, "Invalid repository path")
            for segment in value.split("/"):
                decoded = urllib.parse.unquote(segment)
                if (
                    not segment
                    or decoded in {".", ".."}
                    or any(char in decoded for char in "/\\?#;%:")
                    or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
                ):
                    raise RepositoryError(0, "Invalid repository path")

    @classmethod
    def validate_configuration(cls) -> list[str]:
        if not cls.is_configured():
            return []
        result = []
        credentials_name = cls.get_credentials_name()
        for key, config in cls.get_credentials_configuration().items():
            if not isinstance(key, str) or key.lower().startswith(
                ("http://", "https://")
            ):
                replacement = (
                    key.lower().removeprefix("https://").removeprefix("http://")
                )
                result.append(
                    f'{credentials_name} should include only hostname, use "{replacement}" instead of "{key}"'
                )
            result.extend(
                f"{credentials_name}[{key}]: Missing required configuration: {current}"
                for current in cls.REQUIRED_CONFIG
                if current not in config
            )
            extra = set(config) - cls.OPTIONAL_CONFIG - cls.REQUIRED_CONFIG
            if extra:
                result.append(
                    f"{credentials_name}[{key}]: Unsupported configuration: {','.join(extra)}"
                )
        return result

    @classmethod
    def get_credentials_name(cls) -> str:
        return f"{cls.identifier.upper()}_CREDENTIALS"

    @classmethod
    def get_credentials_configuration(cls):
        return getattr(settings, cls.get_credentials_name())

    @classmethod
    def validate_fork_remote_name(cls, name: str | None) -> str:
        """Validate a forge username before using it as a Git remote name."""
        if not isinstance(name, str) or not name or name.startswith("-"):
            raise RepositoryError(0, f"{name!r} is not a valid fork remote name")
        try:
            cls._popen(
                ["check-ref-format", f"refs/remotes/{name}/weblate"],
                merge_err=False,
            )
        except RepositoryError as error:
            raise RepositoryError(
                0, f"{name!r} is not a valid fork remote name"
            ) from error
        return name

    def get_credentials(self) -> GitCredentials:
        scheme, username, password, host, owner, slug = self.parse_repo_url()
        self.validate_repo_path(owner, slug)
        hostname = self.format_api_host(host).lower()
        credentials = self.get_credentials_by_hostname(hostname)

        # Scheme override
        if "scheme" in credentials:
            scheme = credentials["scheme"]

        # Fallback to https
        if not scheme or scheme == "ssh":
            scheme = "https"

        # Credentials from URL
        push_scheme = scheme
        using_configured_credentials = not username or not password
        if using_configured_credentials:
            push_scheme = "ssh"
            username = credentials["username"]
            password = credentials["token"]
        username = self.validate_fork_remote_name(username)

        result: GitCredentials = {
            "url": self.format_url(scheme, hostname, owner, slug),
            "owner": owner,
            "slug": slug,
            "hostname": hostname,
            "username": username,
            "token": password,
            "scheme": scheme,
            "push_scheme": push_scheme,
        }
        if using_configured_credentials and credentials.get("github_app"):
            result["github_app"] = True
        return result

    def get_credentials_by_hostname(self, hostname: str) -> dict[str, str]:
        configuration = self.get_credentials_configuration()
        try:
            credentials = configuration[hostname]
        except KeyError as exc:
            raise RepositoryError(
                0, f"{self.name} API access for {hostname} is not configured"
            ) from exc
        return credentials

    @classmethod
    def is_configured(cls) -> bool:
        return bool(cls.get_credentials_configuration())

    def push_to_fork(
        self, credentials: GitCredentials, local_branch: str, fork_branch: str
    ) -> None:
        """Push given local branch to branch in forked repository."""
        remote_url = self.get_fork_push_url(credentials)
        self.execute(
            [
                "push",
                "--force",
                credentials["username"],
                f"{local_branch}:{fork_branch}",
            ],
            remote_op="push",
            remote_url=remote_url,
        )

    def get_fork_push_url(self, credentials: GitCredentials | None = None) -> str:
        """Return the configured push URL for the Weblate-managed fork."""
        if credentials is None:
            credentials = self.get_credentials()
        return self.get_config(f"remote.{credentials['username']}.pushurl")

    def configure_fork_remote(
        self, ssh_url: str, http_url: str, credentials: GitCredentials
    ) -> None:
        """Configure fork remote repository."""
        remote_name = credentials["username"]
        if credentials["push_scheme"] == "ssh":
            push_url = ssh_url
        else:
            push_url = self.authenticate_url(http_url, credentials)
        # The HTTP(S) push URL carries the forge token; the log must not.
        safe_push_url = _strip_url_credentials(push_url)
        self.log(
            f"Configuring fork remote '{remote_name}': {safe_push_url}",
            level=logging.INFO,
        )
        self.config_update(
            # Push url
            (f'remote "{remote_name}"', "pushurl", push_url),
            (
                f'remote "{remote_name}"',
                "weblate-url",
                self.get_fork_remote_marker(credentials),
            ),
        )

    def get_fork_remote_marker(self, credentials: GitCredentials) -> str:
        """Return marker identifying a Weblate-managed fork remote."""
        marker = f"{self.identifier}:{credentials['url']}:{credentials['push_scheme']}"
        if self.fork_configuration_version is not None:
            return f"{marker}:v{self.fork_configuration_version}"
        return marker

    def has_current_fork_remote(self, credentials: GitCredentials) -> bool:
        """Check whether the configured fork remote matches current settings."""
        remote_name = credentials["username"]
        remotes = self.execute(["remote"], remote_op="none").splitlines()
        if remote_name not in remotes:
            return False
        try:
            marker = self.get_config(f"remote.{remote_name}.weblate-url")
        except RepositoryError:
            return False
        return marker == self.get_fork_remote_marker(credentials)

    def should_use_fork(self, branch: str | None = None) -> bool:
        # Without a merge request there is nothing a fork could be merged from,
        # so changes always go straight to origin.
        if not self.creates_merge_request():
            return False
        return not branch or branch == self.branch

    def get_remote_branch_name(self, branch: str | None = None) -> str:
        current_branch = self.validate_branch_name(self.branch)
        branch_name = (
            current_branch if not branch else self.validate_branch_name(branch)
        )
        remote = "origin"
        if branch and self.should_use_fork(branch_name):
            credentials = self.get_credentials()
            remote = credentials["username"]
        return f"{remote}/{branch_name}"

    def fork(self, credentials: GitCredentials) -> None:
        """Create fork of original repository if one doesn't exist yet."""
        try:
            if not self.has_current_fork_remote(credentials):
                self.create_fork(credentials)
        except GitAPIRequestError as error:
            self.failed_fork_request(error, credentials)

    def push(self, branch: str, *, force: bool | None = None) -> str | None:
        """
        Fork repository and push changes.

        Pushes changes to *-weblate branch on fork and creates pull request against
        original repository. With merge requests turned off, changes are pushed
        straight to the upstream branch instead.

        Returns the web URL of the created pull/merge request when the backend
        exposes it.
        """
        current_branch = self.validate_branch_name(self.branch)
        self.validate_pull_url()
        if self.component is not None and self.component.push:
            self.validate_push_url()
        credentials = self.get_credentials() if self.creates_merge_request() else None
        if not self.should_use_fork(branch):
            fork_remote = "origin"
            fork_branch = branch
            # Weblate owns the dedicated push branch and rebases it, so it has to
            # be forced. Pushing onto the translated branch itself must never
            # overwrite upstream history.
            super().push(
                branch,
                force=force
                if force is not None
                else (bool(branch) and branch != self.branch),
            )
        else:
            if credentials is None:
                raise RepositoryError(0, "Missing merge request credentials")
            fork_remote = credentials["username"]
            self.fork(credentials)
            fork_branch = self.get_fork_branch_name()
            self.push_to_fork(credentials, current_branch, fork_branch)
        if self.creates_merge_request():
            return self.create_pull_request(
                credentials or self.get_credentials(),
                current_branch,
                fork_remote,
                fork_branch,
            )
        return None

    def authenticate_url(self, url: str, credentials: GitCredentials) -> str:
        """Inject credentials into URL."""
        parsed_url = urlparse(url)
        return urlunparse(
            (
                parsed_url[0],
                f"{urllib.parse.quote(credentials['username'], safe='')}:{urllib.parse.quote(credentials['token'], safe='')}@{parsed_url[1]}",
                *parsed_url[2:],
            )
        )

    def create_fork(self, credentials: GitCredentials) -> None:
        raise NotImplementedError

    def failed_fork_request(
        self, error: GitAPIRequestError, credentials: GitCredentials
    ) -> NoReturn:
        report_message("Could not fork repository")
        raise self.get_fork_failed_error(
            error.error, credentials, error.response
        ) from error

    def get_fork_failed_error(
        self,
        error: str,
        credentials: GitCredentials,
        response: httpx2.Response,
    ) -> RepositoryInternalError:
        hostname = credentials["hostname"]
        username = credentials["username"]
        try:
            data = response.json()
        except JSON_RESPONSE_ERRORS:
            data = response.text
        self.log(
            f"Creating fork via {response.url} failed ({response.status_code}): {data!r}",
            level=logging.WARNING,
        )
        if response.status_code == 404:
            return RepositoryInternalError(
                0,
                "repository_fork_not_found",
                params={"hostname": hostname, "username": username},
            )
        if not error.strip() and not response.is_success:
            error = self.get_response_status_message(response)
        retry = 500 <= response.status_code <= 599
        if error.strip():
            code: RepositoryErrorCode = (
                "repository_fork_failed_with_error_retry"
                if retry
                else "repository_fork_failed_with_error"
            )
            params = {"hostname": hostname, "error": error}
        else:
            code = "repository_fork_failed_retry" if retry else "repository_fork_failed"
            params = {"hostname": hostname}
        return RepositoryInternalError(0, code, params=params)

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        """
        Create a pull/merge request for the pushed changes.

        Returns the web URL of the created request when the backend exposes it in
        the API response, otherwise ``None``.
        """
        raise NotImplementedError

    def list_pull_requests_for_url(
        self,
        credentials: GitCredentials,
        url: str,
        params: dict[str, str],
        result_key: str | None = None,
    ) -> list[dict]:
        """Look up existing requests without failing an already successful push."""
        try:
            data, _response, error = self.request(
                "get", credentials, url, params=params
            )
        except RepositoryError:
            return []
        if error:
            return []
        if result_key is not None:
            data = data.get(result_key, []) if isinstance(data, dict) else []
        return (
            [item for item in data if isinstance(item, dict)]
            if isinstance(data, list)
            else []
        )

    def get_merge_message(self):
        component = self.component
        if component is None:
            raise RepositoryError(0, "Repository operation requires component.")
        lines = render_repository_template(
            component.effective_pull_message.strip(),
            setting="pull request message",
            component=component,
        ).splitlines()
        return lines[0], "\n".join(lines[1:]).strip()

    def format_api_host(self, host):
        return host

    def get_headers(self, credentials: GitCredentials) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Authorization": f"token {credentials['token']}",
        }

    def get_auth(
        self, credentials: GitCredentials
    ) -> tuple[str, str] | httpx2.Auth | None:
        return None

    def get_error_message(self, response_data: dict) -> str:
        """
        Log and parse all errors.

        Sometimes GitHub returns the error
        messages in an errors list instead of the message. Sometimes, there
        is no errors list. Hence the different logics.
        """
        if not isinstance(response_data, dict):
            return ""
        errors = []
        for extra in ("message", "error", "error_description", "errors"):
            messages = response_data.get(extra)
            if messages is None:
                continue
            if isinstance(messages, str):
                errors.append(messages)
            elif isinstance(messages, list):
                for error in messages:
                    if isinstance(error, str):
                        line = error
                    else:
                        line = error.get("message", str(error))
                    errors.append(line)
            elif isinstance(messages, dict):
                errors.extend(f"{key}: {error}" for key, error in messages.items())
            else:
                self.log(
                    f"failed to parse HTTP response message: {messages!r}",
                    level=logging.WARNING,
                )

        if errors:
            for error in errors:
                self.log(error, level=logging.DEBUG)

        return ", ".join(errors)

    def get_response_status_message(self, response: httpx2.Response) -> str:
        return f"{response.status_code} {response.reason_phrase}".strip()

    def get_response_error_message(
        self, response: httpx2.Response, response_data: dict
    ) -> str:
        error = self.get_error_message(response_data)
        if error or response.is_success:
            return error
        return ""

    def should_retry_request(
        self, response: httpx2.Response, response_data: dict
    ) -> bool:
        retry_after = response.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            # Cap sleeping to 60 seconds
            self.set_next_request_time(
                min(int(retry_after), 6 * max(settings.VCS_API_DELAY, 10))
            )
            return True
        return False

    @cached_property
    def request_time_cache_key(self) -> str:
        vcs_id = self.get_identifier()
        return f"vcs:request-time:{vcs_id}"

    def set_next_request_time(self, delay: int) -> None:
        cache.set(self.request_time_cache_key, time() + delay)

    def send_api_request(
        self,
        method: str,
        credentials: GitCredentials,
        url: str,
        lock: WeblateLock,
        cache_id: str,
        vcs_id: str,
        *,
        data: dict | None,
        params: dict | None,
        json: dict | None,
    ) -> tuple[bool, dict, httpx2.Response, bool]:
        do_retry = False
        invalid_error_response = False
        with lock:
            next_api_time = cache.get(cache_id)
            now = time()
            if next_api_time is not None and now < next_api_time:
                with start_span(op="vcs.api_sleep", name=vcs_id):
                    sleep(next_api_time - now)
            try:
                response = fetch_validated_url(
                    method,
                    url,
                    headers=self.get_headers(credentials),
                    data=data,
                    params=params,
                    json=json,
                    auth=self.get_auth(credentials),
                    timeout=settings.VCS_API_TIMEOUT,
                    max_response_size=VCS_RESPONSE_SIZE,
                    allow_private_targets=not settings.VCS_RESTRICT_PRIVATE,
                    private_allowlist=[
                        *settings.VCS_ALLOW_HOSTS,
                        *settings.VCS_PRIVATE_ALLOWLIST,
                    ],
                    raise_for_status=False,
                )
            except ValidationError as error:
                raise RepositoryError(0, str(error)) from error
            except (OSError, httpx2.HTTPError) as error:
                report_error("Git API request")
                raise RepositoryError(0, str(error)) from error

            # GitHub recommends a delay between 2 requests of at least 1s,
            # but in reality this hits secondary rate limits.
            self.set_next_request_time(settings.VCS_API_DELAY)

            self.add_response_breadcrumb(response)
            try:
                response_data = {} if response.status_code == 204 else response.json()
            except JSON_RESPONSE_ERRORS as error:
                if not response.is_success:
                    response_data = {}
                    invalid_error_response = True
                    self.log(
                        "failed to parse HTTP error response as JSON: "
                        f"{response.text[:500]!r}",
                        level=logging.WARNING,
                    )
                else:
                    report_error("GIT API request json decoding")
                    self.raise_for_response(response)
                    raise RepositoryError(0, str(error)) from error

            if self.should_retry_request(response, response_data):
                do_retry = True
        return do_retry, response_data, response, invalid_error_response

    def request(
        self,
        method: str,
        credentials: GitCredentials,
        url: str,
        *,
        data: dict | None = None,
        params: dict | None = None,
        json: dict | None = None,
        retry: int = 0,
    ) -> tuple[dict, httpx2.Response, str]:
        do_retry = False
        vcs_id = self.get_identifier()
        self.log(f"HTTP {method} {url}")
        cache_id = self.request_time_cache_key
        lock = WeblateLock(
            scope=LockScope.VCS_API_THROTTLE,
            key=vcs_id,
            timeout=3 * max(settings.VCS_API_DELAY, 10),
        )
        try:
            do_retry, response_data, response, invalid_error_response = (
                self.send_api_request(
                    method,
                    credentials,
                    url,
                    lock,
                    cache_id,
                    vcs_id,
                    data=data,
                    params=params,
                    json=json,
                )
            )
        except WeblateLockTimeoutError:
            do_retry = True

        if do_retry:
            retry += 1
            if retry > 10:
                raise RepositoryError(0, "Too many retries")
            return self.request(
                method,
                credentials,
                url,
                data=data,
                params=params,
                json=json,
                retry=retry,
            )

        if invalid_error_response:
            raise GitAPIRequestError(response, response_data)

        return (
            response_data,
            response,
            self.get_response_error_message(response, response_data),
        )

    def get_api_request_failure_error(
        self,
        response: httpx2.Response,
        error: str,
        *,
        retcode: int = 0,
        diagnoses: list[RepositoryDiagnosis] | None = None,
        code_prefix: str = "api_request_failed",
    ) -> RepositoryInternalError:
        status = response.status_code
        status_text = f"{status} {response.reason_phrase}".strip()
        error = error.strip()
        retry = 500 <= status <= 599
        if error:
            suffix = "_with_error_retry" if retry else "_with_error"
            params = {
                "service": self.api_service_name,
                "status": status_text,
                "error": error,
            }
        else:
            suffix = "_retry" if retry else ""
            params = {
                "service": self.api_service_name,
                "status": status_text,
            }
        code = cast("RepositoryErrorCode", f"{code_prefix}{suffix}")
        return RepositoryInternalError(
            retcode,
            code,
            params=params,
            diagnoses=diagnoses or (),
        )

    def failed_pull_request(
        self,
        error: str,
        pr_url: str,
        response: httpx2.Response,
        data: dict,
        *,
        diagnoses: list[RepositoryDiagnosis] | None = None,
    ) -> NoReturn:
        status_code = response.status_code
        response_detail: object = data
        if not response_detail:
            response_detail = response.text[:500]
        self.log(
            f"Creating pull request via {pr_url} failed ({status_code}): "
            f"{response_detail!r}",
            level=logging.WARNING,
        )
        report_message("Could not create pull request")
        raise self.get_api_request_failure_error(
            response,
            error,
            retcode=-1,
            diagnoses=diagnoses,
        )

    @classmethod
    def raise_for_response(cls, response: httpx2.Response) -> None:
        """
        Validate response status code.

        Raises :class:`httpx2.HTTPStatusError`, if one occurred.

        Some providers (Azure DevOps for instance) respond with codes in the 2XX range
        even though the response was an error. This method exists to let the
        inheritors override it if they have special cases.
        """
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as error:
            report_error("Git API request")
            raise RepositoryError(0, str(error)) from error

    def get_random_suffix(self) -> str:
        # ruff: ignore[suspicious-non-cryptographic-random-usage]
        return str(random.randint(1000, 9999))


class AzureDevOpsRepository(GitMergeRequestBase):
    name: ClassVar[StrOrPromise] = gettext_lazy("Azure DevOps pull request")
    api_service_name: ClassVar[str] = "Azure DevOps"
    identifier: ClassVar[str] = "azure_devops"
    supports_nested_owner: ClassVar[bool] = True
    API_TEMPLATE: ClassVar[str] = (
        "{scheme}://{host}/{owner}/_apis/git/repositories/{slug}"
    )
    ORG_API_TEMPLATE: ClassVar[str] = (
        "{scheme}://{host}/{org}/_apis/Contribution/HierarchyQuery?api-version=5.0-preview.1"
    )
    REQUIRED_CONFIG: ClassVar[set[str]] = {"username", "token", "organization"}
    OPTIONAL_CONFIG: ClassVar[set[str]] = {"scheme", "workItemIds"}
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a Azure DevOps pull request."
    )

    @classmethod
    def raise_for_response(cls, response: httpx2.Response) -> None:
        super().raise_for_response(response)

        # Azure DevOps returns 203 when the token is invalid
        if response.status_code == 203:
            raise RepositoryError(0, "Invalid token")

    def fork(self, credentials: GitCredentials) -> None:
        if not self.has_current_fork_remote(credentials):
            try:
                self.create_fork(credentials)
            except GitAPIRequestError as error:
                self.failed_fork_request(error, credentials)
            return

        # If the fork was deleted, we just create another fork
        try:
            self.__get_forked_id(credentials, credentials["username"])
        except GitAPIRequestError as error:
            self.failed_fork_request(error, credentials)
        except RepositoryError:
            try:
                self.create_fork(credentials)
            except GitAPIRequestError as error:
                self.failed_fork_request(error, credentials)

    def parse_repo_url(
        self, repo: str | None = None
    ) -> tuple[str | None, str | None, str | None, str, str, str]:
        if repo is None:
            component = self.component
            if component is None:
                raise RepositoryError(0, "Repository operation requires component.")
            repo = component.repo

        scheme_regex = r"^[a-z]+:\/\/.*"  # matches for example ssh://* and https://*

        if not re.match(scheme_regex, repo):
            repo = f"ssh://{repo}"  # assume all links without schema are ssh links

        (scheme, username, password, host, owner, slug) = super().parse_repo_url(repo)

        # ssh links are in a subdomain, the API link doesn't have that so remove it
        host = host.removeprefix("ssh.")

        # https urls have /_git/ between owner and slug
        if "/_git/" in slug:
            parts = slug.split("/_git/")
            owner = f"{owner}/{parts[0]}"  # we want owner to be org/project
            slug = parts[1]

        else:
            slug = slug.removeprefix("_git/")
            if "/" in slug:
                parts = slug.split("/")

                owner = f"{owner}/{parts[0]}"  # we want owner to be org/project
                slug = parts[1]

        return (scheme, username, password, host, owner, slug)

    def get_headers(self, credentials: GitCredentials) -> dict[str, str]:
        headers = super().get_headers(credentials)
        headers["Accept"] = "application/json; api-version=7.0"
        return headers

    def get_auth(
        self, credentials: GitCredentials
    ) -> tuple[str, str] | httpx2.Auth | None:
        return ("", credentials["token"])

    def create_fork(self, credentials: GitCredentials) -> None:
        # url without repository name
        fork_url = "/".join(list(credentials["url"].split("/")[0:-1]))

        # Get parent repo info
        response_data, response, error = self.request(
            "get", credentials, credentials["url"]
        )

        if "project" not in response_data:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)

        found_fork = self.__find_fork(credentials)

        if found_fork is not None:
            self.configure_fork_remote(
                found_fork["sshUrl"], found_fork["remoteUrl"], credentials
            )
            return

        request = {
            "name": credentials["slug"],
            "project": {"id": response_data["project"]["id"]},
            "parentRepository": {
                "id": response_data["id"],
                "project": {"id": response_data["project"]["id"]},
            },
        }

        # Create fork
        response_data, response, error = self.request(
            "post", credentials, fork_url, json=request
        )

        if "TF400948" in (error or ""):
            # A Git repository with the name already exists.
            fork_name = f"{credentials['slug']}-{self.get_random_suffix()}"

            request["name"] = fork_name
            response_data, response, error = self.request(
                "post", credentials, fork_url, json=request
            )

        if "sshUrl" not in response_data or "remoteUrl" not in response_data:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)

        self.configure_fork_remote(
            response_data["sshUrl"], response_data["remoteUrl"], credentials
        )

    def get_credentials(self) -> GitCredentials:
        super_credentials = super().get_credentials()
        hostname = super_credentials["hostname"]
        credentials = self.get_credentials_by_hostname(hostname)

        super_credentials["organization"] = credentials["organization"]
        super_credentials["workItemIds"] = cast(
            "list[str]", credentials.get("workItemIds", [])
        )

        return super_credentials

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        pr_url = f"{credentials['url']}/pullrequests"
        title, description = self.get_merge_message()

        work_item_ids = self.get_credentials()["workItemIds"]
        work_item_refs = [{"id": str(ref)} for ref in work_item_ids]

        request = {
            "sourceRefName": f"refs/heads/{fork_branch}",
            "targetRefName": f"refs/heads/{origin_branch}",
            "title": title,
            "description": description,
            "workItemRefs": work_item_refs,
        }

        if fork_remote != "origin":
            forked_id = self.__get_forked_id(credentials, fork_remote)
            request["forkSource"] = {"repository": {"id": forked_id}}

        try:
            response_data, response, error_message = self.request(
                "post", credentials, pr_url, json=request
            )
        except GitAPIRequestError as error:
            self.failed_pull_request(
                error.error, pr_url, error.response, error.response_data
            )

        # Check for an error. If the error has a message saying A pull request already
        # exists, then we ignore that, else raise an error.
        if "url" not in response_data:
            error_text = error_message or ""
            # Gracefully handle pull request already exists
            if "TF401179" in error_text:
                params = {
                    "searchCriteria.status": "active",
                    "searchCriteria.sourceRefName": f"refs/heads/{fork_branch}",
                    "searchCriteria.targetRefName": f"refs/heads/{origin_branch}",
                }
                if fork_remote != "origin":
                    params["searchCriteria.sourceRepositoryId"] = forked_id
                requests = self.list_pull_requests_for_url(
                    credentials, pr_url, params, "value"
                )
                return self.get_pull_request_web_url(requests[0]) if requests else None

            self.failed_pull_request(error_message, pr_url, response, response_data)

        return self.get_pull_request_web_url(response_data)

    @staticmethod
    def get_pull_request_web_url(data: dict) -> str | None:
        web_url = data.get("repository", {}).get("webUrl")
        request_id = data.get("pullRequestId")
        if web_url and request_id:
            return f"{web_url}/pullrequest/{request_id}"
        return data.get("_links", {}).get("web", {}).get("href")

    def __get_forked_id(self, credentials: GitCredentials, remote: str) -> str:
        """
        Return ID of the forked Azure DevOps repository.

        To send a PR to Azure DevOps via API with a fork, one needs to send
        request a request with the ID of the forked repository (unlike others,
        where the name is enough).
        """
        cmd = ["remote", "get-url", "--push", remote]
        fork_remotes = self.execute(
            cmd,
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).splitlines()
        (_scheme, _username, _password, hostname, owner, slug) = self.parse_repo_url(
            fork_remotes[0]
        )
        url = self.format_url("https", hostname, owner, slug)

        # Get repo info
        response_data, response, error = self.request("get", credentials, url)

        if "id" not in response_data:
            raise RepositoryError(
                0, error or self.get_response_status_message(response)
            )

        return response_data["id"]

    def __find_fork(self, credentials) -> dict | None:
        for fork in self.__get_forks(credentials):
            if "project" in fork and fork["project"]["name"] == credentials["username"]:
                return fork

        return None

    def __get_forks(self, credentials: GitCredentials) -> list:
        forks_url = f"{credentials['url']}/forks/{self.__get_org_id()}"
        response_data, response, error = self.request("get", credentials, forks_url)

        if response.status_code != 200:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)

        return response_data["value"]

    def __get_org_id(self) -> str:
        credentials = self.get_credentials()
        org = credentials["owner"].split("/")[0]  # format is "org/proj"

        url = self.ORG_API_TEMPLATE.format(
            scheme=credentials["scheme"],
            host=credentials["hostname"],
            org=org,
        )

        org_property = "ms.vss-features.my-organizations-data-provider"
        request = {
            "contributionIds": [org_property],
            "dataProviderContext": {"properties": {}},
        }

        response_data, response, error_message = self.request(
            "post", credentials, url, json=request
        )

        try:
            data_providers = response_data["dataProviders"]
            return data_providers[org_property]["organizations"][0]["id"]
        except (KeyError, IndexError) as error:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(
                error_message, credentials, response
            ) from error


class GithubRepository(GitMergeRequestBase):
    name: ClassVar[StrOrPromise] = gettext_lazy("GitHub pull request")
    api_service_name: ClassVar[str] = "GitHub"
    identifier: ClassVar[str] = "github"
    API_TEMPLATE: ClassVar[str] = "{scheme}://{host}/{suffix}repos/{owner}/{slug}"
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a GitHub pull request."
    )

    def format_api_host(self, host):
        if host == "github.com":
            return "api.github.com"
        return host

    def format_url(
        self, scheme: str, hostname: str, owner: str, slug: str, **extra: str
    ) -> str:
        suffix = ""
        # In case the hostname of the repository does not point to "github.com" assume
        # that it is on a GitHub Enterprise server, which has uses a different base URL
        # for the API:
        if hostname != "api.github.com":
            suffix = "api/v3/"
        return super().format_url(scheme, hostname, owner, slug, suffix=suffix, **extra)

    def get_headers(self, credentials: GitCredentials) -> dict[str, str]:
        headers = super().get_headers(credentials)
        headers["Accept"] = "application/vnd.github.v3+json"
        return headers

    @classmethod
    def add_response_breadcrumb(cls, response: httpx2.Response) -> None:
        """Keep account lookup responses out of diagnostic breadcrumbs."""
        if response.request.url.path.rstrip("/") in {"/user", "/api/v3/user"}:
            cls.add_breadcrumb("http.response", status_code=response.status_code)
            return
        super().add_response_breadcrumb(response)

    def should_retry_request(
        self, response: httpx2.Response, response_data: dict
    ) -> bool:
        if super().should_retry_request(response, response_data):
            return True
        # https://docs.github.com/rest/overview/resources-in-the-rest-api#secondary-rate-limits
        if (
            "message" in response_data
            and "You have exceeded a secondary rate limit" in response_data["message"]
        ):
            self.set_next_request_time(6 * max(settings.VCS_API_DELAY, 10))
            return True
        return False

    def configure_fork_features(
        self, credentials: GitCredentials, forked_url: str
    ) -> None:
        """
        Disable features in fork.

        GitHub keeps Actions enabled by default on forks, which is typically
        not needed for Weblate forks. This function disables Actions to
        prevent unnecessary CI runs.
        """
        actions_url = f"{forked_url}/actions/permissions"
        _response_data, response, error = self.request(
            "put", credentials, actions_url, json={"enabled": False}
        )
        if response.status_code not in {200, 204}:
            report_message("Could not disable Actions in fork")
            raise RepositoryError(
                0,
                "Could not disable Actions in fork: "
                f"{error or self.get_response_status_message(response)}",
            )

    def create_fork(self, credentials: GitCredentials) -> None:
        fork_url = f"{credentials['url']}/forks"

        # GitHub API returns the entire data of the fork, in case the fork
        # already exists. Hence, this is perfectly handled, if the fork already
        # exists in the remote side.
        response_data, response, error = self.request("post", credentials, fork_url)
        if "ssh_url" not in response_data:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)
        self.configure_fork_features(credentials, response_data["url"])
        self.configure_fork_remote(
            response_data["ssh_url"], response_data["clone_url"], credentials
        )

    def get_pull_request_failure_diagnoses(
        self,
        credentials: GitCredentials,
        response: httpx2.Response,
        fork_remote: str = "",
    ) -> list[RepositoryDiagnosis]:
        """Provide an actionable diagnosis for GitHub pull request failures."""
        if response.status_code != 404:
            return []

        try:
            repository_data, repository_response, _repository_error = self.request(
                "get", credentials, credentials["url"]
            )
        except RepositoryError:
            repository_data = {}
            repository_response = None

        if (
            repository_response is not None
            and repository_response.is_success
            and isinstance(repository_data, dict)
            and repository_data.get("pull_request_creation_policy")
            == "collaborators_only"
        ):
            diagnosis: RepositoryDiagnosis = {
                "code": "github_pull_request_creation_restricted"
            }
            if not credentials.get("github_app"):
                diagnosis["params"] = {"username": credentials["username"]}
            return [diagnosis]

        fallback: RepositoryDiagnosis = {
            "code": "github_pull_request_access_unexplained",
            "params": {"github_app": "yes" if credentials.get("github_app") else "no"},
        }
        if credentials.get("github_app"):
            return [fallback]
        user_url = f"{credentials['url'].rsplit('/repos/', 1)[0]}/user"
        try:
            user_data, user_response, _user_error = self.request(
                "get", credentials, user_url
            )
        except RepositoryError:
            return [fallback]
        if user_response.status_code == 401:
            return [{"code": "github_api_credentials_rejected"}]
        login = user_data.get("login") if isinstance(user_data, dict) else None
        if (
            user_response.is_success
            and isinstance(login, str)
            and login
            and fork_remote
            and fork_remote != "origin"
            and login.casefold() != fork_remote.casefold()
        ):
            return [
                {
                    "code": "github_pull_request_account_mismatch",
                    "params": {"username": fork_remote, "authenticated_user": login},
                },
                fallback,
            ]
        return [fallback]

    def failed_github_pull_request(
        self,
        credentials: GitCredentials,
        fork_remote: str,
        head: str,
        base: str,
        error: str,
        pr_url: str,
        response: httpx2.Response,
        data: dict,
    ) -> NoReturn:
        """Record selected support details from the original failed POST."""
        diagnoses = self.get_pull_request_failure_diagnoses(
            credentials, response, fork_remote
        )
        details = {
            "status_code": response.status_code,
            "head": head,
            "base": base,
            "diagnoses": [diagnosis["code"] for diagnosis in diagnoses],
            "headers": {
                header: response.headers[header]
                for header in (
                    "X-GitHub-Request-Id",
                    "X-OAuth-Scopes",
                    "X-Accepted-OAuth-Scopes",
                    "X-Accepted-GitHub-Permissions",
                )
                if header in response.headers
            },
        }
        self.add_breadcrumb("github.pull_request_failed", **details)
        self.log(f"GitHub pull request failure details: {details!r}", logging.WARNING)
        self.failed_pull_request(error, pr_url, response, data, diagnoses=diagnoses)

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        """
        Create pull request.

        Use to merge branch in forked repository into branch of remote repository.
        Returns the web URL of the created pull request.
        """
        if fork_remote == "origin":
            head = fork_branch
        else:
            head = f"{fork_remote}:{fork_branch}"
        pr_url = f"{credentials['url']}/pulls"
        title, description = self.get_merge_message()
        request = {
            "head": head,
            "base": origin_branch,
            "title": title,
            "body": description,
        }
        try:
            response_data, response, error_message = self.request(
                "post", credentials, pr_url, json=request
            )
        except GitAPIRequestError as error:
            self.failed_github_pull_request(
                credentials,
                fork_remote,
                head,
                origin_branch,
                error.error,
                pr_url,
                error.response,
                error.response_data,
            )

        # Check for an error. If the error has a message saying A pull request already
        # exists, then we ignore that, else raise an error. Currently, since the API
        # doesn't return any other separate indication for a pull request existing
        # compared to other errors, checking message seems to be the only option
        if "url" not in response_data:
            error_text = error_message or ""
            # Gracefully handle pull request already exists or nothing to merge cases
            if "A pull request already exists" in error_text:
                # Apply the current configuration to the open pull request
                if self.wants_pull_request_configuration():
                    existing = self.find_open_pull_request(
                        credentials, head, origin_branch
                    )
                    if existing is None:
                        return None
                    self.configure_pull_request(credentials, existing, existing=True)
                    return existing.get("html_url")
                return self.get_existing_pull_request_url(
                    credentials, head, origin_branch
                )
            if "No commits between " in error_text:
                return None

            if "Validation Failed" in error_text:
                for response_error in response_data["errors"]:
                    if response_error.get("field") == "head" and retry_fork:
                        # This most likely indicates that Weblate repository has moved
                        # and we should create a fresh fork.
                        self.create_fork(credentials)
                        return self.create_pull_request(
                            credentials,
                            origin_branch,
                            fork_remote,
                            fork_branch,
                            retry_fork=False,
                        )

            self.failed_github_pull_request(
                credentials,
                fork_remote,
                head,
                origin_branch,
                error_message,
                pr_url,
                response,
                response_data,
            )

        self.configure_pull_request(credentials, response_data, existing=False)

        return response_data.get("html_url")

    def wants_pull_request_configuration(self) -> bool:
        """Check whether created pull requests need additional configuration."""
        return self.wants_pull_request_customization() or self.wants_automerge()

    def wants_pull_request_customization(self) -> bool:
        """Check whether created pull requests need labels or assignees."""
        return wants_pull_request_customization(
            None if self.component is None else self.component.vcs_params
        )

    def configure_pull_request(
        self, credentials: GitCredentials, pull_request: dict, *, existing: bool
    ) -> None:
        """Apply configured labels, assignees and automatic merging."""
        if self.wants_pull_request_customization():
            self.customize_pull_request(credentials, pull_request, existing=existing)
        if self.wants_automerge():
            self.enable_automerge(credentials, pull_request)

    def get_acting_user_github_login(self, credentials: GitCredentials) -> str | None:
        """Return the acting user's linked GitHub login for this host."""
        user = get_acting_user()
        if user is None or user.is_anonymous:
            return None
        providers: tuple[str, ...]
        if credentials["hostname"] == "api.github.com":
            providers = GITHUB_SOCIAL_PROVIDERS
        else:
            providers = tuple(
                provider
                for provider, setting in GITHUB_ENTERPRISE_SOCIAL_PROVIDERS.items()
                if urlparse(getattr(settings, setting, "")).hostname
                == credentials["hostname"]
            )
            if not providers:
                return None
        social = user.social_auth.filter(provider__in=providers).order_by("id").first()
        return None if social is None else social.extra_data.get("login")

    def customize_pull_request(
        self, credentials: GitCredentials, pull_request: dict, *, existing: bool
    ) -> None:
        """Add configured labels and assignees missing on the pull request."""
        present_labels = {label["name"].casefold() for label in pull_request["labels"]}
        labels = [
            label
            for label in parse_pull_request_labels(
                cast("str", self.get_vcs_param(MergeRequestLabels))
            )
            if label.casefold() not in present_labels
        ]

        # GitHub logins are case-insensitive, compare them lowercased
        configured = cast("str", self.get_vcs_param(MergeRequestAssignee)).casefold()
        # Assign the acting user only to new pull requests, not on every push
        acting_user = ""
        if not existing and self.get_vcs_param(MergeRequestAssignActingUser):
            acting_user = (
                self.get_acting_user_github_login(credentials) or ""
            ).casefold()
        present_assignees = {
            assignee["login"].casefold() for assignee in pull_request["assignees"]
        }
        assignees = [
            assignee
            for assignee in dict.fromkeys((configured, acting_user))
            if assignee and assignee not in present_assignees
        ]

        # Only the first failure is shown in the alert
        failure = None
        if labels:
            _response_data, failure = self.update_pull_request(
                credentials, pull_request, "labels", labels
            )
        if assignees:
            response_data, error = self.update_pull_request(
                credentials, pull_request, "assignees", assignees
            )
            if error is None:
                # GitHub silently skips users without repository access
                assigned = {
                    assignee["login"].casefold()
                    for assignee in response_data["assignees"]
                }
                missing = [
                    assignee for assignee in assignees if assignee not in assigned
                ]
                if missing:
                    self.log(
                        f"GitHub did not assign {', '.join(missing)}", logging.WARNING
                    )
                    error = RepositoryInternalError(
                        0,
                        "pull_request_assignees_ignored",
                        params={"assignees": ", ".join(missing)},
                    ).get_stored_error()
            failure = failure or error

        if self.component is None:
            return
        if failure is None:
            self.component.handle_pull_request_update_success()
        else:
            self.component.handle_pull_request_update_failure(failure)

    def update_pull_request(
        self, credentials: GitCredentials, pull_request: dict, key: str, values: list
    ) -> tuple[dict, str | RepositoryStructuredError | None]:
        """Add labels or assignees to a pull request."""
        url = f"{credentials['url']}/issues/{pull_request['number']}/{key}"
        try:
            response_data, response, error_message = self.request(
                "post", credentials, url, json={key: values}
            )
        except GitAPIRequestError as error:
            return {}, self.get_pull_request_update_failure(
                error.error, url, error.response, error.response_data
            )
        except RepositoryError as error:
            return {}, self.get_pull_request_update_exception(error, url)
        if not response.is_success:
            return {}, self.get_pull_request_update_failure(
                error_message, url, response, response_data
            )
        return response_data, None

    def get_pull_request_update_failure(
        self,
        error: str,
        url: str,
        response: httpx2.Response,
        data: object,
    ) -> RepositoryStructuredError:
        """Log and report a failed pull request customization API request."""
        self.log(
            f"Customizing pull request via {url} failed ({response.status_code}): "
            f"{data or response.text[:500]!r}",
            level=logging.WARNING,
        )
        report_message("Could not customize pull request")
        return self.get_api_request_failure_error(
            response, error, code_prefix="pull_request_update_failed"
        ).get_stored_error()

    def get_pull_request_update_exception(
        self, error: RepositoryError, url: str
    ) -> str | RepositoryStructuredError:
        """Log and report a pull request customization transport error."""
        self.log(
            f"Customizing pull request via {url} failed: {error.get_message()}",
            level=logging.WARNING,
        )
        report_message("Could not customize pull request")
        if isinstance(error, RepositoryInternalError):
            return error.get_stored_error()
        return error.get_message()

    def failed_pull_request_configuration(
        self,
        error: str,
        url: str,
        response: httpx2.Response,
        data: object,
    ) -> None:
        """Report a failed API request looking up the pull request."""
        if self.wants_pull_request_customization() and self.component is not None:
            self.component.handle_pull_request_update_failure(
                self.get_pull_request_update_failure(error, url, response, data)
            )
        if self.wants_automerge():
            self.failed_automerge(error, url, response, data)

    def failed_pull_request_configuration_exception(
        self, error: RepositoryError, url: str
    ) -> None:
        """Report a transport error looking up the pull request."""
        if self.wants_pull_request_customization() and self.component is not None:
            self.component.handle_pull_request_update_failure(
                self.get_pull_request_update_exception(error, url)
            )
        if self.wants_automerge():
            self.failed_automerge_exception(error, url)

    def wants_automerge(self) -> bool:
        """Check whether created pull requests should be merged automatically."""
        return bool(self.get_vcs_param(MergeRequestAutomerge))

    def get_merge_method(self) -> str:
        return cast("str", self.get_vcs_param(MergeRequestMergeMethod))

    def get_graphql_url(self, credentials: GitCredentials) -> str:
        """Build the GraphQL endpoint matching the REST API in use."""
        hostname = credentials["hostname"]
        scheme = credentials["scheme"]
        if hostname == "api.github.com":
            return f"{scheme}://{hostname}/graphql"
        # GitHub Enterprise Server serves GraphQL from /api/graphql, unlike the
        # /api/v3/ prefix used for REST.
        return f"{scheme}://{hostname}/api/graphql"

    def find_open_pull_request(
        self, credentials: GitCredentials, head: str, origin_branch: str
    ) -> dict | None:
        """Look up the open pull request Weblate previously created."""
        pulls_url = f"{credentials['url']}/pulls"
        # GitHub expects the head filter to be owner qualified.
        head_filter = head if ":" in head else f"{credentials['owner']}:{head}"
        try:
            response_data, response, error_message = self.request(
                "get",
                credentials,
                pulls_url,
                params={
                    "head": head_filter,
                    "base": origin_branch,
                    "state": "open",
                },
            )
        except GitAPIRequestError as error:
            self.failed_pull_request_configuration(
                error.error, pulls_url, error.response, error.response_data
            )
            return None
        except RepositoryError as error:
            self.failed_pull_request_configuration_exception(error, pulls_url)
            return None
        if not response.is_success:
            self.failed_pull_request_configuration(
                error_message, pulls_url, response, response_data
            )
            return None
        if not isinstance(response_data, list):
            return None
        return next(
            (
                pull
                for pull in response_data
                if pull.get("base", {}).get("ref") == origin_branch
            ),
            None,
        )

    def enable_automerge(self, credentials: GitCredentials, pull_request: dict) -> None:
        """
        Turn on GitHub auto-merge for a pull request.

        Auto-merge is only exposed via GraphQL. GitHub rejects it for pull
        requests which have nothing to wait for, in which case the pull request
        is merged right away instead.
        """
        node_id = pull_request.get("node_id")
        if not node_id:
            self.log("pull request has no node ID, skipping automerge", logging.WARNING)
            return
        graphql_url = self.get_graphql_url(credentials)
        query = {
            "query": AUTOMERGE_MUTATION,
            "variables": {
                "pullRequestId": node_id,
                "mergeMethod": self.get_merge_method().upper(),
            },
        }
        try:
            response_data, response, error_message = self.request(
                "post", credentials, graphql_url, json=query
            )
        except GitAPIRequestError as error:
            self.failed_automerge(
                error.error, graphql_url, error.response, error.response_data
            )
            return
        except RepositoryError as error:
            self.failed_automerge_exception(error, graphql_url)
            return

        if not error_message and not response_data.get("errors"):
            self.succeeded_automerge()
            return

        if AUTOMERGE_CLEAN_STATUS_ERROR in error_message:
            # Nothing to wait for, so there is no auto-merge to schedule.
            self.merge_pull_request(credentials, pull_request)
            return

        self.failed_automerge(error_message, graphql_url, response, response_data)

    def merge_pull_request(
        self, credentials: GitCredentials, pull_request: dict
    ) -> None:
        """Merge a pull request right away."""
        number = pull_request.get("number")
        if not number:
            self.log("pull request has no number, skipping merge", logging.WARNING)
            return
        merge_url = f"{credentials['url']}/pulls/{number}/merge"
        try:
            _response_data, response, error_message = self.request(
                "put",
                credentials,
                merge_url,
                json={"merge_method": self.get_merge_method()},
            )
        except GitAPIRequestError as error:
            self.failed_automerge(
                error.error, merge_url, error.response, error.response_data
            )
            return
        except RepositoryError as error:
            self.failed_automerge_exception(error, merge_url)
            return
        if not response.is_success:
            self.failed_automerge(error_message, merge_url, response, {})
            return
        self.succeeded_automerge()

    def succeeded_automerge(self) -> None:
        if self.component is not None:
            self.component.handle_automerge_success()

    def failed_automerge(
        self,
        error: str,
        url: str,
        response: httpx2.Response,
        data: object,
    ) -> None:
        """
        Report a failed automatic merge without failing the push.

        The commits and the pull request have already landed by the time this
        runs, so raising here would both mark a successful push as failed and
        repeat on every later push (which would only ever see "a pull request
        already exists"). Automatic merging is an opt-in convenience, so it is
        surfaced as an alert instead.
        """
        self.log(
            f"Enabling automerge via {url} failed ({response.status_code}): "
            f"{data or response.text[:500]!r}",
            level=logging.WARNING,
        )
        report_message("Could not merge pull request automatically")
        if self.component is not None:
            self.component.handle_automerge_failure(
                self.get_api_request_failure_error(
                    response, error, code_prefix="automerge_failed"
                ).get_stored_error()
            )

    def failed_automerge_exception(self, error: RepositoryError, url: str) -> None:
        """Report a transport or retry failure without failing the push."""
        self.log(
            f"Enabling automerge via {url} failed: {error.get_message()}",
            level=logging.WARNING,
        )
        report_message("Could not merge pull request automatically")
        if self.component is None:
            return
        stored_error = (
            error.get_stored_error()
            if isinstance(error, RepositoryInternalError)
            else error.get_message()
        )
        self.component.handle_automerge_failure(stored_error)

    def get_existing_pull_request_url(
        self, credentials: GitCredentials, head: str, origin_branch: str
    ) -> str | None:
        """
        Return the web URL of an already-open pull request for the pushed branch.

        GitHub rejects creating a duplicate pull request without returning the
        existing one, so query the open pull requests filtered by head branch.
        """
        head_filter = head if ":" in head else f"{credentials['owner']}:{head}"
        try:
            response_data, _response, _error = self.request(
                "get",
                credentials,
                f"{credentials['url']}/pulls",
                params={
                    "head": head_filter,
                    "base": origin_branch,
                    "state": "open",
                },
            )
        except RepositoryError:
            return None
        if isinstance(response_data, list) and response_data:
            html_url = response_data[0].get("html_url")
            return html_url if isinstance(html_url, str) else None
        return None


class GiteaRepository(GitMergeRequestBase):
    name: ClassVar[StrOrPromise] = gettext_lazy("Gitea pull request")
    api_service_name: ClassVar[str] = "Gitea"
    identifier: ClassVar[str] = "gitea"
    API_TEMPLATE: ClassVar[str] = "{scheme}://{host}/api/v1/repos/{owner}/{slug}"
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a Gitea pull request."
    )

    @staticmethod
    def is_matching_repository(repository: dict, owner: str, slug: str) -> bool:
        expected_full_name = f"{owner}/{slug}".casefold()
        full_name = repository.get("full_name")
        if isinstance(full_name, str) and full_name.casefold() == expected_full_name:
            return True
        name = repository.get("name")
        if not isinstance(name, str) or name.casefold() != slug.casefold():
            return False
        repo_owner = repository.get("owner")
        if not isinstance(repo_owner, dict):
            return False
        owner_name = owner.casefold()
        return owner_name in {
            value.casefold()
            for value in (
                repo_owner.get("login"),
                repo_owner.get("username"),
                repo_owner.get("name"),
            )
            if isinstance(value, str)
        }

    def validate_existing_fork(
        self, repository: dict, credentials: GitCredentials
    ) -> None:
        parent = repository.get("parent")
        if (
            repository.get("fork") is True
            and isinstance(parent, dict)
            and self.is_matching_repository(
                parent, credentials["owner"], credentials["slug"]
            )
        ):
            return
        raise RepositoryError(
            0,
            "Existing repository "
            f"{credentials['username']}/{credentials['slug']} is not a fork of "
            f"{credentials['owner']}/{credentials['slug']}.",
        )

    def create_fork(self, credentials: GitCredentials) -> None:
        fork_url = f"{credentials['url']}/forks"

        # Empty json body is required here, otherwise we'll get an
        # "Empty Content-Type" error from gitea.
        response_data, response, error = self.request(
            "post", credentials, fork_url, json={}
        )
        if (
            "message" in response_data
            and "repository is already forked by user" in (error or "")
        ) or response.status_code == 409:
            # we have to get the repository again if it is already forked
            fork_api_url = self.format_url(
                credentials["scheme"],
                credentials["hostname"],
                credentials["username"],
                credentials["slug"],
            )
            response_data, response, error = self.request(
                "get", credentials, fork_api_url
            )
            self.validate_existing_fork(response_data, credentials)
        if "ssh_url" not in response_data:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)
        self.configure_fork_remote(
            response_data["ssh_url"], response_data["clone_url"], credentials
        )

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        """
        Create pull request.

        Use to merge branch in forked repository into branch of remote repository.
        """
        if fork_remote == "origin":
            head = fork_branch
        else:
            head = f"{fork_remote}:{fork_branch}"
        pr_url = f"{credentials['url']}/pulls"
        title, description = self.get_merge_message()
        request = {
            "head": head,
            "base": origin_branch,
            "title": title,
            "body": description,
        }
        try:
            response_data, response, error_message = self.request(
                "post", credentials, pr_url, json=request
            )
        except GitAPIRequestError as error:
            self.failed_pull_request(
                error.error, pr_url, error.response, error.response_data
            )

        # Check for an error. If the error has a message saying pull request already
        # exists, then we ignore that, else raise an error. Currently, since the API
        # doesn't return any other separate indication for a pull request existing
        # compared to other errors, checking message seems to be the only option
        if "url" not in response_data:
            error_text = error_message or ""
            # Gracefully handle pull request already exists
            if "pull request already exists for these targets" in error_text:
                for existing in self.list_pull_requests_for_url(
                    credentials, pr_url, {"state": "open"}
                ):
                    source = existing.get("head", {})
                    owner = (
                        credentials["owner"] if fork_remote == "origin" else fork_remote
                    )
                    if (
                        source.get("ref") == fork_branch
                        and source.get("repo", {}).get("full_name")
                        == f"{owner}/{credentials['slug']}"
                        and existing.get("base", {}).get("ref") == origin_branch
                    ):
                        return existing.get("html_url")
                return None

            self.failed_pull_request(error_message, pr_url, response, response_data)

        return response_data.get("html_url")


class LocalRepository(GitRepository):
    isolates_branch_updates: ClassVar[bool] = False
    """Local filesystem driver with no upstream repo."""

    name = gettext_lazy("No remote repository")
    identifier = "local"
    default_branch = "main"
    supports_push = False
    ZIP_IMPORT_LIMITS: ClassVar[ZipSafetyLimits] = ZipSafetyLimits(
        max_total_uncompressed_size=250 * 1024 * 1024,
    )

    def configure_remote(
        self, pull_url: str, push_url: str, branch: str, fast: bool = True
    ) -> None:
        return

    def get_remote_branch_name(self, branch: str | None = None) -> str:
        branch_name = branch or self.branch
        return self.validate_branch_name(branch_name)

    def update_remote(self) -> None:
        return

    def push(self, branch: str, *, force: bool | None = None) -> None:
        return

    def reset(self) -> None:
        return

    def rebase(self, abort=False) -> None:
        return

    def merge(
        self, abort: bool = False, message: str | None = None, no_ff: bool = False
    ) -> None:
        return

    def list_remote_branches(self, *, timeout: float = 3600) -> list[str]:
        return []

    def remove_stale_branches(self) -> None:
        return

    @classmethod
    # ruff: ignore[unused-class-method-parameter]
    def get_remote_branch(cls, repo: str):
        return cls.default_branch

    @classmethod
    def create_blank_repository(cls, path: str) -> None:
        """Initialize the repository."""
        super().create_blank_repository(path)
        with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("Translations repository created by Weblate\n")
            handle.write("==========================================\n")
            handle.write("\n")
            handle.write("See https://weblate.org/ for more info.\n")
        cls._popen(["add", "README.md"], cwd=path)
        cls._popen(["commit", "--message", "Repository created by Weblate"], cwd=path)

    def _clone(self, source: str, target: str, branch: str) -> None:
        if not os.path.exists(target):
            os.makedirs(target)
        self.create_blank_repository(target)

    def clone_from(self, source: str) -> None:
        """Create the local repository without validating an upstream URL."""
        self._clone("local:", self.path, self.branch)

    @classmethod
    def has_initialized_checkout(cls, path: str) -> bool:
        """Check for a committed checkout without changing its Git state."""
        try:
            cls._popen(
                ["--git-dir=.git", "rev-parse", "--verify", "HEAD^{commit}"],
                cwd=path,
                retry=False,
                timeout=5,
            )
        except RepositoryError:
            return False
        return True

    @cached_property
    def last_remote_revision(self) -> str:
        return self.last_revision

    @classmethod
    @contextmanager
    def build_local_repo(
        cls,
        target: str,
        commit_message: str,
        *,
        lock: RepositoryLock | None = None,
        create_only: bool = False,
    ) -> Generator[Self, None, None]:
        repo = cls(target)
        if lock is not None:
            repo.lock.replace_lock(lock)
        with repo.lock:
            if not create_only and os.path.exists(target):
                remove_tree(target)
            # A stale lookup on shared storage can miss an existing checkout.
            # Claim the directory before enabling cleanup of this build.
            try:
                os.makedirs(target)
            except FileExistsError as error:
                if create_only:
                    raise LocalRepositoryInitializationConflictError from error
                raise
            try:
                repo.create_blank_repository(target)
                # Populate files
                yield repo
                # Add to repository
                repo.execute(["add", target], remote_op="none")
                if repo.needs_commit():
                    repo.commit(commit_message)
            except BaseException:
                remove_tree(target, ignore_errors=True)
                raise

    @classmethod
    def from_zip(cls, target: str, zipfile: BinaryIO) -> Self:
        # Extract zip file content, ignoring some files
        with ZipFile(zipfile) as zipobj:
            try:
                validate_zip_member_count(zipobj, limits=cls.ZIP_IMPORT_LIMITS)
                vcs_metadata_members = get_archive_vcs_metadata_members(
                    info.filename for info in zipobj.infolist()
                )

                def skip_member(info: ZipInfo) -> bool:
                    normalized = normalize_archive_path(info.filename)
                    return (
                        is_excluded(info.filename) or normalized in vcs_metadata_members
                    )

                validate_zip_members(
                    zipobj,
                    limits=cls.ZIP_IMPORT_LIMITS,
                    skip_member=skip_member,
                )
            except ZipSafetyError as error:
                raise RepositoryError(1, str(error)) from error

            with cls.build_local_repo(target, "ZIP file uploaded into Weblate") as repo:
                budget = ZipExtractionBudget(
                    max_bytes=cls.ZIP_IMPORT_LIMITS.max_total_uncompressed_size
                )
                for info, destination in iter_safe_zip_members(
                    zipobj, target, skip_member=skip_member
                ):
                    try:
                        extract_zip_member(zipobj, info, destination, budget=budget)
                    except ZipSafetyError as error:
                        raise RepositoryError(1, str(error)) from error
                return repo

    @classmethod
    def from_files(
        cls,
        target: str,
        files: dict[str, bytes],
        *,
        lock: RepositoryLock | None = None,
        create_only: bool = False,
    ) -> Self:
        # Check all names before build_local_repo can replace an existing tree.
        for name in files:
            validate_filename(name)
        with cls.build_local_repo(
            target,
            "Started translation using Weblate",
            lock=lock,
            create_only=create_only,
        ) as repo:
            # Create files
            for name, content in files.items():
                fullname = os.path.join(target, name)
                dirname = os.path.dirname(fullname)
                repo.resolve_symlinks(dirname)
                if not os.path.exists(dirname):
                    os.makedirs(dirname)
                repo.resolve_symlinks(fullname)
                temp_name = ""
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=dirname, delete=False
                    ) as handle:
                        temp_name = handle.name
                        handle.write(content)
                    repo.resolve_symlinks(fullname)
                    os.replace(temp_name, fullname)
                    temp_name = ""
                finally:
                    if temp_name:
                        Path(temp_name).unlink(missing_ok=True)
            return repo


class GitLabRepository(GitMergeRequestBase):
    name: ClassVar[StrOrPromise] = gettext_lazy("GitLab merge request")
    api_service_name: ClassVar[str] = "GitLab"
    identifier: ClassVar[str] = "gitlab"
    supports_nested_slug: ClassVar[bool] = True
    fork_configuration_version: ClassVar[int | None] = 1
    API_TEMPLATE: ClassVar[str] = (
        "{scheme}://{host}/api/v4/projects/{owner_url}%2F{slug_url}"
    )
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a GitLab merge request."
    )

    def get_fork_path(self, repo: str) -> str:
        _scheme, _username, _password, _host, owner, slug = self.parse_repo_url(repo)
        return urllib.parse.quote(f"{owner}/{slug}", safe="")

    def get_forked_url(self, credentials: GitCredentials) -> str:
        """
        Return GitLab API URL for the forked repository.

        To send a MR to GitLab via API, one needs to send request to the
        API URL of the forked repository along with the target project ID
        (unlike GitHub where the PR is sent to the target project's API URL).
        """
        target_path = credentials["url"].rsplit("/", 1)[-1]
        cmd = ["remote", "get-url", "--push", credentials["username"]]
        fork_remotes = self.execute(
            cmd,
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).splitlines()
        fork_path = self.get_fork_path(fork_remotes[0])
        return credentials["url"].replace(target_path, fork_path)

    def get_headers(self, credentials: GitCredentials) -> dict[str, str]:
        headers = super().get_headers(credentials)
        headers["Authorization"] = f"Bearer {credentials['token']}"
        return headers

    def get_target_project_id(self, credentials: GitCredentials):
        response_data, response, error = self.request(
            "get", credentials, credentials["url"]
        )
        if "id" not in response_data:
            detail = error or response.reason_phrase
            report_message(
                "Could not get GitLab project",
                extra_log=f"{response.status_code}: {detail or 'Unknown error'}",
            )
            raise RepositoryInternalError(
                0,
                "gitlab_project_failed" if detail else "gitlab_project_failed_unknown",
                params={
                    "status": str(response.status_code),
                    **({"error": detail} if detail else {}),
                },
            )
        return response_data["id"]

    def configure_fork_features(
        self, credentials: GitCredentials, forked_url: str
    ) -> None:
        """
        Disable features in fork.

        GitLab initializes a lot of the features in the fork
        that are not desirable, such as merge requests, issues, etc.
        This function is intended to disable all such features by
        editing the forked repo.
        """
        access_level_dict = {
            "issues_access_level": "disabled",
            "forking_access_level": "disabled",
            "builds_access_level": "enabled",
            "lfs_enabled": False,
            "wiki_access_level": "disabled",
            "snippets_access_level": "disabled",
            "pages_access_level": "disabled",
        }
        response_data, response, error = self.request(
            "put", credentials, forked_url, json=access_level_dict
        )
        if "web_url" not in response_data:
            report_message("Could not modify fork")
            raise RepositoryError(
                0,
                f"Could not modify fork {error or self.get_response_status_message(response)}",
            )

    def create_fork(self, credentials: GitCredentials) -> None:
        get_fork_url = f"{credentials['url']}/forks?owned=True"
        fork_url = f"{credentials['url']}/fork"
        forked_repo = None

        # Check if a fork already exists owned by the current user.
        # If fork already exists, set that fork as remote.
        # Else, create a new fork
        response_data, response, error = self.request("get", credentials, get_fork_url)
        if error:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)
        for fork in response_data:
            # Since owned=True returns forks from both the user's repo and the forks
            # in all the groups owned by the user, hence we need the below logic
            # to find the fork within the user repo and not the groups
            if "owner" in fork and fork["owner"]["username"] == credentials["username"]:
                forked_repo = fork

        if forked_repo is None:
            forked_repo, response, error = self.request("post", credentials, fork_url)
            # If a repo with the name of the fork already exist, append numeric
            # as suffix to name and path to use that as repo name and path.
            if "ssh_url_to_repo" not in response_data and "has already been taken" in (
                error or ""
            ):
                fork_name = (
                    f"{credentials['url'].split('%2F')[-1]}-{self.get_random_suffix()}"
                )
                forked_repo, response, error = self.request(
                    "post",
                    credentials,
                    fork_url,
                    json={"name": fork_name, "path": fork_name},
                )

            if (
                "ssh_url_to_repo" not in forked_repo
                or "http_url_to_repo" not in forked_repo
            ):
                report_message("Could not fork repository")
                raise self.get_fork_failed_error(error, credentials, response)

        self.configure_fork_features(credentials, forked_repo["_links"]["self"])

        self.configure_fork_remote(
            forked_repo["ssh_url_to_repo"], forked_repo["http_url_to_repo"], credentials
        )

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        """
        Create pull request.

        Use to merge branch in forked repository into branch of remote repository.
        """
        target_project_id = None
        pr_url = f"{credentials['url']}/merge_requests"
        if fork_remote != "origin":
            # GitLab MR works a little differently from GitHub. The MR needs
            # to be sent with the fork's API URL along with a parameter mentioning
            # the target project ID
            target_project_id = self.get_target_project_id(credentials)
            pr_url = f"{self.get_forked_url(credentials)}/merge_requests"

        title, description = self.get_merge_message()
        request = {
            "source_branch": fork_branch,
            "target_branch": origin_branch,
            "title": title,
            "description": description,
        }
        if target_project_id is not None:
            request["target_project_id"] = target_project_id
        try:
            response_data, response, error = self.request(
                "post", credentials, pr_url, data=request
            )
        except GitAPIRequestError as request_error:
            self.failed_pull_request(
                request_error.error,
                pr_url,
                request_error.response,
                request_error.response_data,
            )

        if response.status_code == 409:
            for existing in self.list_pull_requests_for_url(
                credentials,
                pr_url,
                {
                    "state": "opened",
                    "source_branch": fork_branch,
                    "target_branch": origin_branch,
                    "scope": "all",
                },
            ):
                if (
                    target_project_id is None
                    or existing.get("target_project_id") == target_project_id
                ):
                    return existing.get("web_url")
            return None
        if "web_url" not in response_data:
            self.failed_pull_request(error, pr_url, response, response_data)
        return response_data.get("web_url")


class PagureRepository(GitMergeRequestBase):
    supports_nested_slug: ClassVar[bool] = True
    allows_empty_owner: ClassVar[bool] = True
    name: ClassVar[StrOrPromise] = gettext_lazy("Pagure merge request")
    api_service_name: ClassVar[str] = "Pagure"
    identifier: ClassVar[str] = "pagure"
    API_TEMPLATE: ClassVar[str] = "{scheme}://{host}/api/0"
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a Pagure merge request."
    )

    def create_fork(self, credentials: GitCredentials) -> None:
        fork_url = f"{credentials['url']}/fork"

        base_params = {
            "repo": credentials["slug"],
            "wait": True,
        }
        params: list[dict]

        if credentials["owner"]:
            # We have no info on whether the URL part is namespace
            # or username, try both
            params = [
                {"namespace": credentials["owner"]},
                {"username": credentials["owner"]},
            ]
        else:
            params = [{}]

        for param in params:
            param.update(base_params)
            _response_data, response, error = self.request(
                "post", credentials, fork_url, data=param
            )
            error_text = error or ""
            if '" cloned to "' in error_text or "already exists" in error_text:
                break

        error_text = error or ""
        if '" cloned to "' not in error_text and "already exists" not in error_text:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error, credentials, response)

        self.configure_fork_remote(
            f"ssh://git@{credentials['hostname']}/forks/{credentials['username']}/{credentials['slug']}.git",
            f"https://{credentials['hostname']}/forks/{credentials['username']}/{credentials['slug']}.git",
            credentials,
        )

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        """
        Create pull request.

        Use to merge a branch in the forked repository
        into a branch of the remote repository.
        """
        if credentials["owner"]:
            pr_list_url = f"{credentials['url']}/{credentials['owner']}/{credentials['slug']}/pull-requests"
            pr_create_url = f"{credentials['url']}/{credentials['owner']}/{credentials['slug']}/pull-request/new"
        else:
            pr_list_url = f"{credentials['url']}/{credentials['slug']}/pull-requests"
            pr_create_url = (
                f"{credentials['url']}/{credentials['slug']}/pull-request/new"
            )

        # List existing pull requests
        try:
            response_data, response, error_message = self.request(
                "get",
                credentials,
                pr_list_url,
                params={"author": credentials["username"]},
            )
        except GitAPIRequestError as error:
            response = error.response
            error_message = self.get_response_status_message(response)
            response_data = {}

        if error_message:
            report_message("Pull request listing failed")
            raise RepositoryInternalError(
                0,
                (
                    "pull_request_listing_failed_retry"
                    if 500 <= response.status_code <= 599
                    else "pull_request_listing_failed"
                ),
                params={"error": error_message},
            )

        if response_data["total_requests"] > 0:
            # Open pull request from us is already there.
            requests = response_data.get("requests", [])
            return (
                self.get_pull_request_web_url(requests[0], pr_list_url)
                if requests
                else None
            )

        title, description = self.get_merge_message()
        request = {
            "branch_from": fork_branch,
            "branch_to": origin_branch,
            "title": title,
            "initial_comment": description,
        }
        if fork_remote != "origin":
            request["repo_from"] = credentials["slug"]
            request["repo_from_username"] = credentials["username"]

        try:
            response_data, response, error_message = self.request(
                "post", credentials, pr_create_url, data=request
            )
        except GitAPIRequestError as error:
            self.failed_pull_request(
                error.error, pr_create_url, error.response, error.response_data
            )

        if "id" not in response_data:
            self.failed_pull_request(
                error_message, pr_create_url, response, response_data
            )

        return self.get_pull_request_web_url(response_data, pr_list_url)

    @staticmethod
    def get_pull_request_web_url(data: dict, list_url: str) -> str | None:
        if data.get("full_url"):
            return data["full_url"]
        if data.get("id"):
            repo_url = list_url.removesuffix("/pull-requests").replace(
                "/api/0/", "/", 1
            )
            return f"{repo_url}/pull-request/{data['id']}"
        return None


class BitbucketServerRepository(GitMergeRequestBase):
    # Translators: Bitbucket Data Center is a product name, it differs from Bitbucked Cloud
    name: ClassVar[StrOrPromise] = gettext_lazy("Bitbucket Data Center pull request")
    api_service_name: ClassVar[str] = "Bitbucket Data Center"
    identifier: ClassVar[str] = "bitbucketserver"
    # Reconfigure remotes saved before fork ownership was checked.
    fork_configuration_version: ClassVar[int | None] = 1
    API_TEMPLATE: ClassVar[str] = (
        "{scheme}://{host}/rest/api/1.0/projects/{owner}/repos/{slug}"
    )
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes and create a Bitbucket Data Center pull request."
    )

    def parse_repo_url(
        self, repo: str | None = None
    ) -> tuple[str | None, str | None, str | None, str, str, str]:
        scheme, username, password, host, owner, slug = super().parse_repo_url(repo)
        if owner == "scm" and "/" in slug:
            owner, slug = slug.split("/", 1)
        return scheme, username, password, host, owner, slug

    def __init__(
        self,
        path: str,
        *,
        branch: str | None = None,
        component: Component | None = None,
        local: bool = False,
    ) -> None:
        super().__init__(path, branch=branch, component=component, local=local)
        self.bb_fork: dict = {}

    def get_headers(self, credentials: GitCredentials) -> dict[str, str]:
        headers = super().get_headers(credentials)
        headers["Authorization"] = f"Bearer {credentials['token']}"
        return headers

    @staticmethod
    def is_owned_fork(fork: dict, credentials: GitCredentials) -> bool:
        """Bitbucket personal projects use ``~userSlug`` as their project key."""
        project = fork.get("project")
        return (
            isinstance(project, dict)
            and isinstance(project.get("key"), str)
            and project["key"].casefold() == f"~{credentials['username']}".casefold()
        )

    def create_fork(self, credentials: GitCredentials) -> None:
        bb_fork, response, error_message = self.request(
            "post", credentials, credentials["url"], json={}
        )
        self.bb_fork = bb_fork if self.is_owned_fork(bb_fork, credentials) else {}

        # If A fork already exists, get forks from origin and find the user's fork.
        # Since Bitbucket uses projectKey which can be any string (that is not
        # at all related to its name) we need to compare user's forks against
        # remote.
        if "This repository URL is already taken." in (error_message or ""):
            page = 0
            self.bb_fork = {}
            forks_url = f"{credentials['url']}/forks"
            while True:
                forks, response, error_message = self.request(
                    "get", credentials, forks_url, params={"limit": 1000, "start": page}
                )
                values = forks.get("values", [])
                for fork in values:
                    fork_slug = fork["origin"]["slug"]
                    fork_project_key = fork["origin"]["project"]["key"]
                    if (
                        fork_slug == credentials["slug"]
                        and fork_project_key.upper() == credentials["owner"].upper()
                        and self.is_owned_fork(fork, credentials)
                    ):
                        self.bb_fork = fork
                        break

                if self.bb_fork or forks.get("isLastPage", True) or not values:
                    break

                next_page = forks.get("nextPageStart")
                if (
                    not isinstance(next_page, int)
                    or isinstance(next_page, bool)
                    or next_page <= page
                ):
                    break
                page = next_page

        ssh_url = http_url = None
        if "links" in self.bb_fork:
            clone_urls = self.bb_fork["links"]["clone"]
            for link in clone_urls:
                if link["name"] == "ssh":
                    ssh_url = link["href"]
                if link["name"] == "http":
                    http_url = link["href"]

        if not ssh_url or not http_url:
            report_message("Could not fork repository")
            raise self.get_fork_failed_error(error_message, credentials, response)

        self.configure_fork_remote(ssh_url, http_url, credentials)

    def get_default_reviewers(self, credentials: GitCredentials, fork_branch: str):
        target_repo, _response, error_message = self.request(
            "get", credentials, credentials["url"]
        )
        if "id" not in target_repo:
            return []

        url = credentials["url"].replace("/rest/api/", "/rest/default-reviewers/")
        url = f"{url}/reviewers"
        params = {
            "targetRepoId": target_repo["id"],
            "sourceRepoId": self.bb_fork["id"],
            "targetRefId": self.branch,
            "sourceRefId": fork_branch,
        }
        users, _response, error_message = self.request(
            "get", credentials, url, params=params
        )
        if error_message or not users:
            return []

        return [{"user": user} for user in users]

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        # Make sure there's always a fork reference
        if not self.bb_fork:
            self.create_fork(credentials)

        pr_url = f"{credentials['url']}/pull-requests"
        title, description = self.get_merge_message()
        request_body = {
            "title": title,
            "description": description,
            "toRef": {
                "id": f"refs/heads/{origin_branch}",
                "repository": {
                    "slug": credentials["slug"],
                    "project": {
                        "key": credentials["owner"].upper(),
                    },
                },
            },
            "fromRef": {
                "id": f"refs/heads/{fork_branch}",
                "repository": {
                    "slug": self.bb_fork["slug"],
                    "project": {"key": self.bb_fork["project"]["key"].upper()},
                },
            },
            "reviewers": self.get_default_reviewers(credentials, fork_branch),
        }

        try:
            response_data, response, error_message = self.request(
                "post", credentials, pr_url, json=request_body
            )
        except GitAPIRequestError as error:
            self.failed_pull_request(
                error.error, pr_url, error.response, error.response_data
            )

        # Bitbucket Data Center will return an error if a PR already exists.
        # The push method in the parent class pushes changes to the correct
        # fork or branch, and always calls this create_pull_request method after.
        # If the PR exists already just do nothing because Bitbucket will
        # auto-update the PR if the from ref is updated.
        if "id" not in response_data:
            pr_exist_message = (
                "Only one pull request may be open for a given source and target branch"
            )
            if pr_exist_message in (error_message or ""):
                for existing in self.list_pull_requests_for_url(
                    credentials,
                    pr_url,
                    {
                        "state": "OPEN",
                        "direction": "INCOMING",
                        "at": f"refs/heads/{origin_branch}",
                    },
                    "values",
                ):
                    source = existing.get("fromRef", {})
                    if (
                        source.get("id") == request_body["fromRef"]["id"]
                        and source.get("repository", {}).get("id") == self.bb_fork["id"]
                    ):
                        return self.get_pull_request_web_url(existing)
                return None
            self.failed_pull_request(error_message, pr_url, response, response_data)

        return self.get_pull_request_web_url(response_data)

    @staticmethod
    def get_pull_request_web_url(data: dict) -> str | None:
        links = data.get("links", {}).get("self", [])
        return links[0].get("href") if links else None


class BitbucketCloudRepository(GitMergeRequestBase):
    """Bitbucket Cloud repository implementation."""

    name: ClassVar[StrOrPromise] = gettext_lazy("Bitbucket Cloud merge request")
    api_service_name: ClassVar[str] = "Bitbucket Cloud"
    identifier: ClassVar[str] = "bitbucketcloud"
    API_TEMPLATE: ClassVar[str] = (
        "{scheme}://api.{host}/2.0/repositories/{owner}/{slug}"
    )
    REQUIRED_CONFIG: ClassVar[set[str]] = {"username", "token", "workspace"}

    def format_api_host(self, host: str) -> str:
        if host.lower() == "ssh.bitbucket.org":
            return "bitbucket.org"
        return host

    def get_credentials(self) -> GitCredentials:
        """Return credentials for Bitbucket Cloud."""
        super_credentials = super().get_credentials()
        credentials = self.get_credentials_by_hostname(super_credentials["hostname"])
        super_credentials["workspace"] = credentials["workspace"]
        return super_credentials

    def get_auth(self, credentials: GitCredentials) -> tuple[str, str]:
        """Return Bitbucket Cloud authentication App Password credentials."""
        return credentials["username"], credentials["token"]

    def get_headers(self, credentials: GitCredentials) -> dict[str, str]:
        """Return HTTP headers for Bitbucket Cloud API requests."""
        return {
            "Accept": "application/json",
        }

    def get_default_reviewers_uuids(self, credentials: GitCredentials) -> list[str]:
        """Get a list of uuids of default reviewers for a repository."""
        list_reviewers_url = f"{credentials['url']}/effective-default-reviewers"
        try:
            reviewers = self.build_full_paginated_result(
                credentials, list_reviewers_url, "Reviewers listing error: "
            )
        except RepositoryError:
            return []

        result = []
        for reviewer in reviewers:
            reviewer_uuid: str | None = reviewer.get("user", {}).get("uuid")
            if reviewer_uuid and reviewer_uuid not in result:
                result.append(reviewer_uuid)
        return result

    def build_full_paginated_result(
        self,
        credentials: GitCredentials,
        url: str,
        error_message: str,
    ) -> list[Any]:
        """
        Build result from paginated endpoint of Bitbucket Cloud.

        This method assumes that the result is an array of objects
        and that the request method is "GET"
        """
        result: list[Any] = []
        next_url: str | None = url

        while next_url:
            response_data, _response, error = self.request("get", credentials, next_url)

            if error:
                report_message("Could not paginate")
                raise RepositoryError(
                    0,
                    f"{error_message} {error}",
                )

            result.extend(response_data["values"])
            next_url = response_data.get("next")
        return result

    def create_pull_request(
        self,
        credentials: GitCredentials,
        origin_branch: str,
        fork_remote: str,
        fork_branch: str,
        retry_fork: bool = True,
    ) -> str | None:
        """
        Create pull request on Bitbucket Cloud.

        Returns the PR data is PR already exists
        """
        pr_url = f"{credentials['url']}/pullrequests"
        title, description = self.get_merge_message()

        payload = {
            "title": title,
            "description": description,
            "source": {
                "branch": {"name": fork_branch},
                "repository": {"type": "repository", "name": fork_remote},
            },
            "destination": {
                "branch": {"name": origin_branch},
            },
            "reviewers": [
                {"uuid": reviewer}
                for reviewer in self.get_default_reviewers_uuids(credentials)
            ],
        }

        try:
            response_data, response, error = self.request(
                "post", credentials, pr_url, json=payload
            )
        except GitAPIRequestError as request_error:
            self.failed_pull_request(
                request_error.error,
                pr_url,
                request_error.response,
                request_error.response_data,
            )
        # Bitbucket Cloud handles Pull request already exists
        # and just returns its data

        if response_data.get("type") == "error" or error:
            # gracefully handle nothing to merge case
            if "There are no changes to be pulled" in (error or ""):
                return None

            self.failed_pull_request(error, pr_url, response, response_data)
        return response_data.get("links", {}).get("html", {}).get("href")

    def create_fork(self, credentials: GitCredentials) -> None:
        """
        Create a fork of the given repository.

        This method will first check if a fork already exists.
        If it does, it will use that fork.
        If not, it will create a new fork.
        """
        fork_url = f"{credentials['url']}/forks"
        payload: dict[str, str | dict[str, str]] = {
            "workspace": {"slug": credentials["workspace"]}
        }

        forked_repo: dict | None = None

        # list forks of users, if fork already exist, set remote_fork as fork
        for fork in self.list_repo_forks(credentials):
            if fork["owner"]["username"] == credentials["workspace"]:
                forked_repo = fork

        if forked_repo is None:
            response_data, response, error = self.request(
                "post", credentials, fork_url, json=payload
            )

            # if name is already taken, append an numeric value at the end
            if "already has a repository with this name" in (error or ""):
                fork_name = f"{credentials['slug']}-{self.get_random_suffix()}"
                payload["name"] = fork_name

                response_data, response, error = self.request(
                    "post", credentials, fork_url, json=payload
                )

            if response_data.get("type") == "error" or error:
                report_message("Could not fork repository")
                raise self.get_fork_failed_error(error, credentials, response)

            forked_repo = response_data

        ssh_url_to_repo = next(
            (
                link["href"]
                for link in forked_repo["links"]["clone"]
                if link["name"] == "ssh"
            ),
            "",
        )
        http_url_to_repo = next(
            (
                link["href"]
                for link in forked_repo["links"]["clone"]
                if link["name"] == "https"
            ),
            "",
        )

        self.configure_fork_remote(ssh_url_to_repo, http_url_to_repo, credentials)

    def list_repo_forks(self, credentials: GitCredentials) -> list[dict[str, Any]]:
        """List all forks of a repository."""
        list_forks_url = f"{credentials['url']}/forks"
        return self.build_full_paginated_result(
            credentials, list_forks_url, "Forks listing error: "
        )
