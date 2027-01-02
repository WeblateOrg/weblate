# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import copy
import json
import os.path
import re
import shutil

# ruff: ignore[suspicious-subprocess-import]
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from datetime import datetime
from io import BytesIO
from os import utime
from pathlib import Path
from time import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, NoReturn, Protocol
from unittest.mock import MagicMock, call, patch
from zipfile import ZIP_DEFLATED, ZipFile

import httpx2
from celery.utils.serialization import get_pickleable_exception
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ValidationError
from django.db import connections, transaction
from django.test import SimpleTestCase, TestCase
from django.test.utils import override_settings
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import override as translation_override

from weblate.trans import defaults
from weblate.trans.models import Component, Project
from weblate.trans.tests.utils import (
    TEST_VCS_ALLOW_SCHEMES,
    RepoTestMixin,
    TempDirMixin,
    can_lock_repository,
)
from weblate.utils.commands import CommandOutputLimitError
from weblate.utils.files import REPO_TEMP_DIRNAME
from weblate.utils.lock import LockScope, WeblateLock, WeblateLockTimeoutError
from weblate.utils.render import render_template
from weblate.utils.tests import http_mock
from weblate.utils.tests.network import mock_dns
from weblate.utils.validators import ResolvedRepositoryURL
from weblate.utils.zip import ZipSafetyLimits
from weblate.vcs import git as git_module
from weblate.vcs.base import (
    LocalRepositoryInitializationConflictError,
    Repository,
    RepositoryCommandError,
    RepositoryError,
    RepositoryInternalError,
    RepositoryLock,
    RepositoryRedirectError,
    RepositoryRestrictedPathError,
    RepositorySymlinkError,
    RepositoryValidationError,
    get_config_check_cache_key,
    get_repository_error_diagnoses,
    is_ssh_host_key_mismatch_error,
    is_ssh_host_key_verification_error,
    parse_commit_date,
    should_auto_add_ssh_host_key,
    try_add_ssh_host_key,
)
from weblate.vcs.git import (
    GIT_UPLOAD_PACK_MEDIA_TYPE,
    SSH_PROXY_PATH,
    AzureDevOpsRepository,
    BitbucketCloudRepository,
    BitbucketServerRepository,
    GiteaRepository,
    GitForcePushRepository,
    GithubRepository,
    GitLabRepository,
    GitMergeRequestBase,
    GitRepository,
    GitWithGerritRepository,
    LocalRepository,
    PagureRepository,
    SubversionRepository,
)
from weblate.vcs.mercurial import HgRepository
from weblate.vcs.models import GitWorktreeUpdate
from weblate.vcs.ssh import SSH_WRAPPER, add_host_key
from weblate.vcs.validation import (
    remaining_validation_timeout,
    repository_validation_deadline,
)
from weblate.vcs.worktree import GitUpdateWorktree, Phase, journal_write_connection

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from weblate.vcs.base import RepositoryRecoveryEvent


class AzureDevOpsFakeRepository(AzureDevOpsRepository):
    _is_supported = None


class GithubFakeRepository(GithubRepository):
    _is_supported = None


class GitLabFakeRepository(GitLabRepository):
    _is_supported = None


class ExecuteSideEffect(Protocol):
    def __call__(self, args: list[str], **kwargs: object) -> str: ...


class GitLockRecoveryMocks(NamedTuple):
    has_rev: MagicMock
    merge: MagicMock
    rebase: MagicMock
    checkout_with_temp_cleanup: MagicMock
    execute: MagicMock


class GiteaFakeRepository(GiteaRepository):
    _is_supported = None


class PagureFakeRepository(PagureRepository):
    _is_supported = None


class BitbucketServerFakeRepository(BitbucketServerRepository):
    _is_supported = None


class BitbucketCloudFakeRepository(BitbucketCloudRepository):
    _is_supported = None


class GitTestRepository(GitRepository):
    _is_supported = None


class NonExistingRepository(GitRepository):
    _is_supported = None
    _cmd = "nonexisting-command"


class GitVersionRepository(GitRepository):
    _is_supported = None
    req_version = "200000"


class GitNoVersionRepository(GitRepository):
    _is_supported = None
    req_version = None


class BrokenGitRepository(GitRepository):
    @classmethod
    def _get_version(cls) -> str:
        msg = "missing git"
        raise FileNotFoundError(msg)


class BrokenGitChildRepository(BrokenGitRepository):
    @classmethod
    def _get_version(cls) -> str:
        return "1.0"


class RepositoryErrorTest(SimpleTestCase):
    def test_local_initialization_conflict_survives_serialization(self) -> None:
        error = LocalRepositoryInitializationConflictError()

        self.assertIs(get_pickleable_exception(error), error)


class RevisionInfoCacheTest(SimpleTestCase):
    def test_revision_info_cache_is_scoped_to_component(self) -> None:
        revision = "a" * 40
        # A new component can reuse the path of a renamed or deleted one.
        private = GitRepository("/reused/checkout", local=True)
        private.component = MagicMock(spec=Component, pk=1)
        public = GitRepository("/reused/checkout", local=True)
        public.component = MagicMock(spec=Component, pk=2)
        date = timezone.now()

        def revision_info(message: str) -> dict[str, str | datetime]:
            return {
                "revision": revision,
                "shortrevision": revision[:7],
                "author": "author",
                "authordate": date,
                "commit": "committer",
                "commitdate": date,
                "message": message,
                "summary": message,
            }

        with (
            patch("weblate.vcs.base.cache", LocMemCache("revision-info-test", {})),
            patch.object(
                private, "_get_revision_info", return_value=revision_info("private")
            ) as private_lookup,
            patch.object(
                public, "_get_revision_info", return_value=revision_info("public")
            ) as public_lookup,
        ):
            self.assertEqual(private.get_revision_info(revision)["message"], "private")
            self.assertEqual(public.get_revision_info(revision)["message"], "public")
            self.assertEqual(public.get_revision_info(revision)["message"], "public")

        private_lookup.assert_called_once_with(revision)
        public_lookup.assert_called_once_with(revision)


class RepositoryTest(TestCase):
    def create_git_repository(
        self,
        tempdir: str,
        *,
        branch: str = "main",
        git_dirs: tuple[str, ...] = (),
    ) -> tuple[GitRepository, Path]:
        git_dir = Path(tempdir) / ".git"
        git_dir.mkdir()
        (git_dir / "config").touch()
        for git_dir_name in git_dirs:
            (git_dir / git_dir_name).mkdir()
        return GitRepository(tempdir, branch=branch, local=True), git_dir

    def test_backup_metadata_paths(self) -> None:
        cases = (
            (Repository, "config", False),
            (GitRepository, "head", True),
            (GitRepository, "packed-refs", True),
            (GitRepository, "shallow", True),
            (GitRepository, "refs/heads/main", True),
            (GitRepository, f"objects/01/{'0' * 38}", True),
            (GitRepository, f"objects/pack/pack-{'0' * 40}.pack", True),
            (GitRepository, "objects/info/commit-graph", True),
            (GitRepository, "objects/info/packs", True),
            (GitRepository, "commondir", False),
            (GitRepository, "config", False),
            (GitRepository, "evil/config", False),
            (GitRepository, "hooks/pre-commit", False),
            (GitRepository, "info/attributes", False),
            (GitRepository, "modules/submodule/config", False),
            (GitRepository, "objects/evil/config", False),
            (GitRepository, "objects/info/alternates", False),
            (GitRepository, "worktrees/evil/config", False),
            (
                GitRepository,
                "svn/refs/remotes/origin/.rev_map.uuid",
                False,
            ),
            (
                SubversionRepository,
                "svn/refs/remotes/origin/.rev_map.uuid",
                True,
            ),
            (
                SubversionRepository,
                "svn/refs/remotes/origin/unhandled.log",
                False,
            ),
            (HgRepository, "requires", True),
            (HgRepository, "dirstate", True),
            (HgRepository, "store/00changelog.i", True),
            (HgRepository, "store/data/hgrc.i", True),
            (HgRepository, "store/meta/manifest.i", True),
            (HgRepository, "hgrc", False),
            (HgRepository, "hgrc-not-shared", False),
            (HgRepository, "sharedpath", False),
            (HgRepository, "cache/branch2-served", False),
            (HgRepository, "store/unknown", False),
        )
        for repository_class, path, expected in cases:
            with self.subTest(repository=repository_class.__name__, path=path):
                self.assertEqual(
                    repository_class.is_safe_backup_metadata_path(
                        tuple(path.split("/"))
                    ),
                    expected,
                )

    def test_git_finalize_backup_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repository, _ = self.create_git_repository(tempdir)
            with (
                patch.object(repository, "ensure_lock_session_recovered"),
                repository.lock,
                patch.object(repository, "execute", side_effect=[None, b""]) as execute,
            ):
                repository.finalize_backup_restore()
        environment = {
            "GIT_DIR": str(Path(repository.path) / ".git"),
            "GIT_WORK_TREE": repository.path,
        }
        self.assertEqual(
            execute.call_args_list,
            [
                call(
                    ["read-tree", "--reset", "HEAD"],
                    remote_op="none",
                    environment=environment,
                ),
                call(
                    ["ls-files", "--stage", "-z"],
                    remote_op="none",
                    environment=environment,
                    raw=True,
                ),
            ],
        )

    def make_stale_lock(self, lockfile: Path) -> None:
        lockfile.parent.mkdir(parents=True, exist_ok=True)
        lockfile.touch()
        past_timestamp = time() - 7200
        utime(lockfile, (past_timestamp, past_timestamp))

    def enter_patch_contexts(
        self, *contexts: AbstractContextManager[MagicMock]
    ) -> tuple[MagicMock, ...]:
        stack = ExitStack()
        self.addCleanup(stack.close)
        return tuple(stack.enter_context(context) for context in contexts)

    def mock_git_lock_recovery(
        self, repo: GitRepository, *, current_branch: str
    ) -> GitLockRecoveryMocks:
        _, has_rev, _, merge, rebase, checkout, execute = self.enter_patch_contexts(
            patch.object(repo, "get_current_branch", return_value=current_branch),
            patch.object(repo, "has_rev", return_value=False),
            patch.object(repo, "has_git_file", return_value=False),
            patch.object(repo, "merge"),
            patch.object(repo, "rebase"),
            patch.object(repo, "checkout_with_temp_cleanup"),
            patch.object(repo, "execute"),
        )
        return GitLockRecoveryMocks(
            has_rev=has_rev,
            merge=merge,
            rebase=rebase,
            checkout_with_temp_cleanup=checkout,
            execute=execute,
        )

    def mock_interrupted_git_rebase_recovery(
        self, repo: GitRepository, *, execute_side_effect: ExecuteSideEffect
    ) -> None:
        self.enter_patch_contexts(
            patch.object(repo, "has_rev", return_value=False),
            patch.object(repo, "needs_commit", return_value=False),
            patch.object(repo, "get_current_branch", return_value="main"),
            patch.object(repo, "execute", side_effect=execute_side_effect),
        )

    def test_not_supported(self) -> None:
        self.assertFalse(NonExistingRepository.is_supported())
        with self.assertRaises(FileNotFoundError):
            NonExistingRepository.get_version()
        # Test exception caching
        with self.assertRaises(FileNotFoundError):
            NonExistingRepository.get_version()

    def test_not_supported_version(self) -> None:
        self.assertFalse(GitVersionRepository.is_supported())

    def test_is_supported(self) -> None:
        self.assertTrue(GitTestRepository.is_supported())

    def test_is_supported_no_version(self) -> None:
        self.assertTrue(GitNoVersionRepository.is_supported())

    def test_gerrit_requires_supported_git(self) -> None:
        with patch.object(GitRepository, "is_supported", return_value=False):
            self.assertFalse(GitWithGerritRepository.is_supported())

    def test_parse_commit_date_normalizes_naive_datetime(self) -> None:
        # ruff: ignore[call-datetime-without-tzinfo]
        parsed = parse_commit_date(datetime(2026, 5, 7, 12, 30))
        self.assertTrue(timezone.is_aware(parsed))

    def test_parse_commit_date_normalizes_naive_string(self) -> None:
        parsed = parse_commit_date("2026-05-07 12:30:00")
        self.assertTrue(timezone.is_aware(parsed))

    def test_is_supported_cache(self) -> None:
        GitTestRepository.is_supported()
        self.assertTrue(GitTestRepository.is_supported())

    def test_version_error_cache_is_per_class(self) -> None:
        with self.assertRaises(FileNotFoundError):
            BrokenGitRepository.get_version()

        self.assertEqual(BrokenGitChildRepository.get_version(), "1.0")

    def test_repository_command_error_negative_retcode_shows_signal_hint(self) -> None:
        error = RepositoryCommandError(-15, "Rebasing (59/194)")

        self.assertEqual(
            str(error),
            "Rebasing (59/194)\n\n"
            "The underlying command was terminated by signal SIGTERM, usually because the worker or host was restarted or stopped during the operation. (-15)",
        )

    def test_repository_error_negative_retcode_keeps_original_message(self) -> None:
        error = RepositoryError(-1, "Can not switch subversion URL")

        self.assertEqual(str(error), "Can not switch subversion URL (-1)")

    def test_repository_error_diagnoses_not_temporary(self) -> None:
        for message in (
            "The requested URL returned error: 401",
            "The requested URL returned error: 403",
            "The requested URL returned error: 404",
            "The requested URL returned error: 501",
            "The requested URL returned error: 5020",
            (
                "fatal: could not read Username for 'https://git.example': "
                "terminal prompts disabled"
            ),
            "fatal: repository 'https://git.example/repo/' not found",
        ):
            with self.subTest(message=message):
                self.assertNotIn(
                    "temporary_failure",
                    {
                        diagnosis["code"]
                        for diagnosis in get_repository_error_diagnoses(message)
                    },
                )

    def test_repository_error_diagnoses(self) -> None:
        cases = (
            ("The requested URL returned error: 301", "repository_redirect"),
            ("fatal: terminal prompts disabled", "missing_credentials"),
            (
                (
                    "remote: Authentication failed: your SSH key has expired. To restore "
                    "access, visit https://aka.ms/ado-ssh-public-key-expired for guidance."
                ),
                "azure_devops_ssh_key_expired",
            ),
            ("rejected: fetch first", "branch_behind"),
            ("Repository not found.", "repository_not_found"),
            ("push denied to user", "repository_permission"),
            (
                "The repository exists, but forking is disabled.",
                "github_forking_disabled",
            ),
            ("push prohibited by Gerrit", "gerrit_permission"),
            (
                "remote: GitLab: LFS objects are missing. Ensure LFS is properly set up.",
                "git_lfs_missing_objects",
            ),
            ("Connection timed out", "temporary_failure"),
            ("The requested URL returned error: 500", "temporary_failure"),
            ("The requested URL returned error: 502", "temporary_failure"),
            ("The requested URL returned error: 503", "temporary_failure"),
            ("The requested URL returned error: 504", "temporary_failure"),
            ("Host key verification failed", "ssh_host_key_unverified"),
            (
                (
                    "REMOTE HOST IDENTIFICATION HAS CHANGED!\n"
                    "Host key verification failed."
                ),
                "ssh_host_key_mismatch",
            ),
        )
        for message, expected in cases:
            with self.subTest(message=message):
                self.assertIn(
                    expected,
                    {
                        diagnosis["code"]
                        for diagnosis in get_repository_error_diagnoses(message)
                    },
                )

        for message in (
            "The local repository checkout is missing.",
            "The local repository checkout is invalid.",
            "fatal: not a git repository: '.../.git'",
        ):
            with self.subTest(message=message):
                self.assertFalse(
                    any(
                        diagnosis["code"] in {"checkout_missing", "checkout_invalid"}
                        for diagnosis in get_repository_error_diagnoses(message)
                    )
                )

    def test_repository_redirect_error_is_not_localized(self) -> None:
        with translation_override("fr"):
            error = RepositoryRedirectError(
                "https://example.com/old",
                "https://example.com/new",
                301,
            )

        self.assertEqual(
            error.get_message(),
            "The repository URL permanently redirects to a canonical URL.",
        )
        self.assertEqual(error.diagnoses, [{"code": "repository_redirect"}])

    def test_repository_validation_error_is_structured(self) -> None:
        with (
            translation_override("fr"),
            self.assertRaises(RepositoryValidationError) as raised,
        ):
            GitRepository.validate_remote_url("https://exa mple.com")

        self.assertEqual(raised.exception.code, "repository_url_invalid")
        self.assertEqual(raised.exception.params, {})
        self.assertEqual(raised.exception.get_message(), "Enter a valid URL.")
        with translation_override("fr"):
            # spellchecker:off
            self.assertEqual(
                raised.exception.get_message(gettext),
                "Saisissez une URL valide.",  # codespell:ignore valide
            )
            # spellchecker:on

    @override_settings(VCS_ALLOW_SCHEMES={"https"})
    def test_eager_repository_validation_error_is_structured(self) -> None:
        with (
            translation_override("fr"),
            self.assertRaises(RepositoryValidationError) as raised,
        ):
            GitRepository.validate_remote_url("ftp://example.com/repository")

        self.assertEqual(raised.exception.code, "repository_url_scheme_not_allowed")
        self.assertEqual(raised.exception.params, {"scheme": "ftp"})
        self.assertEqual(
            raised.exception.get_message(),
            "Fetching VCS repository using ftp is not allowed.",
        )
        self.assertEqual(
            raised.exception.get_message(lambda message: f"Translated: {message}"),
            "Translated: Fetching VCS repository using ftp is not allowed.",
        )

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_ssh_destination_validation_error_is_structured(self) -> None:
        process_error = subprocess.CalledProcessError(
            255,
            ["ssh", "-G"],
            stderr="Invalid SSH configuration",
        )
        with (
            translation_override("fr"),
            patch.object(SSH_WRAPPER, "create"),
            patch("weblate.vcs.ssh.subprocess.run", side_effect=process_error),
            self.assertRaises(RepositoryValidationError) as raised,
        ):
            GitRepository.validate_remote_url("ssh://git@git.example/repository")

        self.assertEqual(
            raised.exception.code,
            "repository_ssh_destination_unresolved_with_error",
        )
        self.assertEqual(
            raised.exception.params,
            {"error": "Invalid SSH configuration"},
        )
        self.assertEqual(
            raised.exception.get_message(),
            "Could not determine the effective SSH destination: Invalid SSH configuration",
        )

    def test_popen_interactive_timeout(self) -> None:
        with (
            patch(
                "weblate.vcs.base.run_bounded_process_group",
                side_effect=subprocess.TimeoutExpired(["git", "ls-remote"], 15),
            ) as run,
            self.assertRaises(RepositoryCommandError),
        ):
            # ruff: ignore[private-member-access]
            GitRepository._popen(["ls-remote"], local=True, timeout=15)
        self.assertEqual(run.call_args.kwargs["timeout"], 15)
        run.assert_called_once()

    def test_popen_rejects_excessive_output(self) -> None:
        with (
            patch(
                "weblate.vcs.base.run_bounded_process_group",
                side_effect=CommandOutputLimitError(1024),
            ),
            self.assertRaisesMessage(
                RepositoryCommandError, "VCS command output exceeded 1024 bytes"
            ),
        ):
            GitRepository._popen(["ls-remote"], local=True)  # ruff: ignore[private-member-access]

    def test_popen_validation_deadline_is_shared(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["git", "ls-remote"], returncode=0, stdout="", stderr=None
        )
        with (
            patch("weblate.vcs.validation.monotonic", side_effect=[0, 55, 61]),
            patch(
                "weblate.vcs.base.run_bounded_process_group", return_value=completed
            ) as run,
            repository_validation_deadline(),
        ):
            with repository_validation_deadline():
                GitRepository._popen(["ls-remote"], local=True)  # ruff: ignore[private-member-access]
            with self.assertRaisesRegex(
                RepositoryCommandError, "Repository validation timed out"
            ):
                GitRepository._popen(["clone"], local=True)  # ruff: ignore[private-member-access]

        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_component_clean_repo_starts_validation_deadline(self) -> None:
        def verify_deadline(**_kwargs: object) -> None:
            self.assertEqual(remaining_validation_timeout(3600), 55)

        component = Component()
        with (
            patch.object(component, "_clean_repo_with_deadline", verify_deadline),
            patch("weblate.vcs.validation.monotonic", side_effect=[0, 5]),
        ):
            component.clean_repo()
        self.assertEqual(remaining_validation_timeout(3600), 3600)

    def test_popen_retry_does_not_duplicate_command(self) -> None:
        failed_process = subprocess.CompletedProcess(
            args=["git", "reset", "--hard"],
            returncode=1,
            stdout="fatal: lock failed",
            stderr=None,
        )
        successful_process = subprocess.CompletedProcess(
            args=["git", "reset", "--hard"],
            returncode=0,
            stdout="",
            stderr=None,
        )

        with (
            tempfile.TemporaryDirectory() as cwd,
            patch.object(GitRepository, "should_retry_popen", return_value=True),
            patch(
                "weblate.vcs.base.run_bounded_process_group",
                side_effect=[failed_process, successful_process],
            ) as run,
        ):
            # ruff: ignore[private-member-access]
            GitRepository._popen(["reset", "--hard"], cwd=cwd, timeout=15)

        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            [call.kwargs["timeout"] for call in run.call_args_list], [15, 15]
        )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [["git", "reset", "--hard"], ["git", "reset", "--hard"]],
        )

    def test_popen_missing_working_tree_raises_checkout_error(self) -> None:
        cwd = os.path.join(tempfile.gettempdir(), "missing-working-tree")
        error = FileNotFoundError(2, "No such file or directory", cwd)

        with (
            patch("weblate.vcs.base.run_bounded_process_group", side_effect=error),
            self.assertRaises(RepositoryInternalError) as context,
        ):
            # ruff: ignore[private-member-access]
            GitRepository._popen(["status"], cwd=cwd)

        self.assertIs(context.exception.__cause__, error)
        self.assertEqual(context.exception.retcode, 2)
        self.assertEqual(context.exception.code, "repository_checkout_missing")
        self.assertEqual(context.exception.diagnoses, [{"code": "checkout_missing"}])

    def test_popen_occupied_working_tree_raises_invalid_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            checkout.write_text("occupied")
            with self.assertRaises(RepositoryInternalError) as raised:
                GitRepository._popen(  # ruff: ignore[private-member-access]
                    ["status"], cwd=str(checkout)
                )
        self.assertEqual(raised.exception.code, "repository_checkout_invalid")
        self.assertEqual(raised.exception.diagnoses, [{"code": "checkout_invalid"}])

    def test_popen_dangling_checkout_symlink_is_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            checkout.symlink_to("missing-checkout", target_is_directory=True)
            with self.assertRaises(RepositoryInternalError) as raised:
                GitRepository._popen(  # ruff: ignore[private-member-access]
                    ["status"], cwd=str(checkout)
                )
        self.assertEqual(raised.exception.code, "repository_checkout_invalid")

    def test_config_check_cache_key_is_versioned(self) -> None:
        self.assertRegex(
            get_config_check_cache_key(42),
            r"^sp-config-check-v\d+-[0-9a-f]{64}-42$",
        )

    def test_mercurial_repository_uses_hg_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = Path(tempdir)
            (repo_path / ".hg").mkdir()

            repo = HgRepository(tempdir, local=True)

            self.assertEqual(
                repo.get_repo_temp_dir(), repo_path / ".hg" / REPO_TEMP_DIRNAME
            )

    def test_mercurial_recovery_cleans_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = Path(tempdir)
            (repo_path / ".hg").mkdir()

            repo = HgRepository(tempdir, local=True)
            temp_dir = repo.get_repo_temp_dir()
            if temp_dir is None:
                self.fail("Expected Mercurial temp dir to exist")
            temp_file = temp_dir / "leftover.tmp"
            temp_file.write_text("temp", encoding="utf-8")

            with repo.lock:
                repo.recover_lock_session()

            self.assertFalse(temp_file.exists())

    def test_cleanup_repo_temp_dir_unlinks_directory_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = Path(tempdir)
            (repo_path / ".hg").mkdir()

            repo = HgRepository(tempdir, local=True)
            temp_dir = repo.get_repo_temp_dir()
            if temp_dir is None:
                self.fail("Expected Mercurial temp dir to exist")

            target_dir = repo_path / "target-dir"
            target_dir.mkdir()
            symlink_path = temp_dir / "linked-dir"
            try:
                symlink_path.symlink_to(target_dir, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"Symlinks are not supported: {error}")

            repo.cleanup_repo_temp_dir()

            self.assertFalse(symlink_path.exists())
            self.assertTrue(target_dir.exists())

    def test_cleanup_repo_temp_dir_ignores_unlink_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = Path(tempdir)
            (repo_path / ".hg").mkdir()

            repo = HgRepository(tempdir, local=True)
            temp_dir = repo.get_repo_temp_dir()
            if temp_dir is None:
                self.fail("Expected Mercurial temp dir to exist")

            blocked_file = temp_dir / "blocked.tmp"
            blocked_file.write_text("blocked", encoding="utf-8")
            removable_file = temp_dir / "removable.tmp"
            removable_file.write_text("removable", encoding="utf-8")

            original_unlink = Path.unlink

            def mocked_unlink(path: Path, *args, **kwargs) -> None:
                if path == blocked_file:
                    msg = "blocked"
                    raise PermissionError(msg)
                original_unlink(path, *args, **kwargs)

            with (
                self.assertLogs("weblate.vcs", level="WARNING") as captured_logs,
                patch.object(Path, "unlink", autospec=True, side_effect=mocked_unlink),
            ):
                repo.cleanup_repo_temp_dir()

            self.assertTrue(blocked_file.exists())
            self.assertFalse(removable_file.exists())
            self.assertIn(
                "Failed to clean repository temp entry", captured_logs.output[0]
            )

    def test_status_uses_shared_lock_and_exclusive_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            self.create_git_repository(tempdir)
            component = Component(
                pk=123, slug="component", project=Project(slug="project")
            )
            repo = GitRepository(tempdir, component=component, local=True)
            check_key = get_config_check_cache_key(123)
            cache.delete(check_key)
            self.addCleanup(cache.delete, check_key)
            attempts = []

            def run(args, **kwargs) -> str:
                if args[0] == "branch":
                    return "main"
                exclusive = repo.lock.is_locked
                self.assertTrue(repo.lock.is_read_locked)
                self.assertEqual(
                    can_lock_repository(component.pk, shared=True), not exclusive
                )
                self.assertFalse(can_lock_repository(component.pk))
                attempts.append(exclusive)
                if not exclusive:
                    self.assertFalse(kwargs["retry"])
                    if args[-1] == "stale":
                        raise RepositoryCommandError(1, "stale index lock")
                return " M file"

            def configure() -> None:
                self.assertTrue(repo.lock.is_locked)

            with (
                patch.object(repo, "_popen", side_effect=run),
                patch.object(repo, "check_config", side_effect=configure) as config,
                patch.object(repo, "ensure_lock_session_recovered"),
            ):
                self.assertTrue(repo.needs_commit())
                self.assertTrue(repo.needs_commit(["file"]))
                self.assertTrue(repo.needs_commit(["stale"]))
                with repo.lock:
                    self.assertTrue(repo.needs_commit())
                self.assertFalse(repo.needs_commit([]))
            self.assertEqual(attempts, [True, False, False, True, True])
            config.assert_called_once_with()

    def test_read_lock_recovers_interrupted_checkout_exclusively(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(tempdir)
            marker = git_dir / "MERGE_HEAD"
            marker.touch()

            def recover() -> list[RepositoryRecoveryEvent]:
                self.assertTrue(repo.lock.is_locked)
                marker.unlink()
                return []

            with (
                patch.object(repo, "get_current_branch", return_value="main"),
                patch.object(
                    repo, "recover_lock_session", side_effect=recover
                ) as recovery,
            ):
                for _ in range(2):
                    with repo.lock.read():
                        self.assertFalse(repo.lock.is_locked)
                        self.assertTrue(repo.lock.is_read_locked)
                        self.assertFalse(marker.exists())
                recovery.assert_called_once_with()

    def test_lock_session_recovery_runs_once_per_outer_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = Path(tempdir)
            (repo_path / ".hg").mkdir()

            repo = HgRepository(tempdir, local=True)

            with patch.object(repo, "recover_lock_session") as recover_lock_session:
                with repo.lock:
                    self.assertEqual(recover_lock_session.call_count, 1)
                    repo.ensure_lock_session_recovered()
                    with repo.lock:
                        self.assertEqual(recover_lock_session.call_count, 1)

                with repo.lock:
                    self.assertEqual(recover_lock_session.call_count, 2)

    def test_lock_session_recovery_can_be_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = Path(tempdir)
            (repo_path / ".hg").mkdir()

            repo = HgRepository(tempdir, local=True)

            with (
                patch.object(
                    repo,
                    "recover_lock_session",
                    side_effect=RepositoryError(128, "recovery failed"),
                ) as recover_lock_session,
                repo.lock.without_recovery(),
                repo.lock,
            ):
                pass

            recover_lock_session.assert_not_called()

    def test_git_lock_session_recovery_aborts_interrupted_rebase(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(
                tempdir, git_dirs=("rebase-merge",)
            )
            lockfile = git_dir / "CHERRY_PICK_HEAD.lock"
            self.make_stale_lock(lockfile)

            abort_attempts = 0

            def mocked_execute(args: list[str], **kwargs) -> str:
                nonlocal abort_attempts
                if args == ["rebase", "--abort"]:
                    abort_attempts += 1
                    if abort_attempts == 1:
                        raise RepositoryCommandError(
                            128,
                            f"fatal: cannot lock ref 'CHERRY_PICK_HEAD': Unable to create '{lockfile}': File exists.",
                        )
                    (git_dir / "rebase-merge").rmdir()
                    return ""
                msg = f"Unexpected command: {args!r}"
                raise AssertionError(msg)

            self.mock_interrupted_git_rebase_recovery(
                repo, execute_side_effect=mocked_execute
            )
            with repo.lock:
                pass

            self.assertEqual(abort_attempts, 2)
            self.assertFalse(lockfile.exists())

    def test_git_lock_session_recovery_cleans_successful_rebase_abort_lock(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(
                tempdir, git_dirs=("rebase-merge",)
            )
            lockfile = git_dir / "AUTO_MERGE.lock"
            self.make_stale_lock(lockfile)

            abort_attempts = 0

            def mocked_execute(args: list[str], **kwargs) -> str:
                nonlocal abort_attempts
                if args == ["rebase", "--abort"]:
                    abort_attempts += 1
                    if abort_attempts == 1:
                        return (
                            "warning: cleanup failed\n"
                            f"Unable to create '{lockfile}': File exists."
                        )
                    (git_dir / "rebase-merge").rmdir()
                    return ""
                msg = f"Unexpected command: {args!r}"
                raise AssertionError(msg)

            self.mock_interrupted_git_rebase_recovery(
                repo, execute_side_effect=mocked_execute
            )
            with repo.lock:
                pass

            self.assertEqual(abort_attempts, 2)
            self.assertFalse(lockfile.exists())

    def test_git_lock_session_recovery_aborts_interrupted_rebase_with_branch_ref_lock(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(
                tempdir, git_dirs=("rebase-merge",)
            )
            lockfile = git_dir / "refs" / "heads" / "main.lock"
            self.make_stale_lock(lockfile)

            abort_attempts = 0

            def mocked_execute(args: list[str], **kwargs) -> str:
                nonlocal abort_attempts
                if args == ["rebase", "--abort"]:
                    abort_attempts += 1
                    if abort_attempts == 1:
                        raise RepositoryCommandError(
                            128,
                            f"fatal: cannot lock ref 'refs/heads/main': Unable to create '{lockfile}': File exists.",
                        )
                    (git_dir / "rebase-merge").rmdir()
                    return ""
                msg = f"Unexpected command: {args!r}"
                raise AssertionError(msg)

            self.mock_interrupted_git_rebase_recovery(
                repo, execute_side_effect=mocked_execute
            )
            with repo.lock:
                pass

            self.assertEqual(abort_attempts, 2)
            self.assertFalse(lockfile.exists())

    def test_git_lock_session_recovery_reports_failed_rebase_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(
                tempdir, git_dirs=("rebase-merge",)
            )

            def mocked_execute(args: list[str], **kwargs) -> str:
                if args == ["rebase", "--abort"]:
                    raise RepositoryCommandError(128, "fatal: rebase abort failed")
                msg = f"Unexpected command: {args!r}"
                raise AssertionError(msg)

            self.mock_interrupted_git_rebase_recovery(
                repo, execute_side_effect=mocked_execute
            )
            with self.assertRaises(RepositoryCommandError), repo.lock:
                pass

            self.assertTrue((git_dir / "rebase-merge").exists())

    def test_git_reset_clears_interrupted_operation_state(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(
                tempdir, git_dirs=("rebase-merge", "sequencer")
            )
            for filename in (
                "AUTO_MERGE",
                "CHERRY_PICK_HEAD",
                "MERGE_HEAD",
                "MERGE_MODE",
                "MERGE_MSG",
                "REBASE_HEAD",
                "REVERT_HEAD",
            ):
                (git_dir / filename).touch()

            with (
                patch.object(repo, "get_current_branch", return_value="main"),
                patch.object(repo, "execute", return_value="") as execute,
            ):
                repo.reset()

            execute.assert_called_once_with(
                ["reset", "--hard", "origin/main"], remote_op="none"
            )
            self.assertFalse((git_dir / "rebase-merge").exists())
            self.assertFalse((git_dir / "sequencer").exists())
            self.assertIsNone(repo.get_interrupted_operation())

    def test_git_reset_checks_out_real_branch_from_temporary_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, _ = self.create_git_repository(tempdir)

            with (
                patch.object(
                    repo, "get_current_branch", return_value="weblate-squash-tmp"
                ),
                patch.object(repo, "execute", return_value="") as execute,
            ):
                repo.reset()

            self.assertEqual(
                execute.call_args_list,
                [
                    call(["checkout", "--force", "main"], remote_op="none"),
                    call(["branch", "-D", "weblate-squash-tmp"], remote_op="none"),
                    call(["reset", "--hard", "origin/main"], remote_op="none"),
                ],
            )

    def test_git_reset_reattaches_detached_head_to_real_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, _ = self.create_git_repository(tempdir)

            with (
                patch.object(repo, "get_current_branch", return_value=""),
                patch.object(repo, "execute", return_value="") as execute,
            ):
                repo.reset()

            self.assertEqual(
                execute.call_args_list,
                [
                    call(["checkout", "--force", "main"], remote_op="none"),
                    call(["reset", "--hard", "origin/main"], remote_op="none"),
                ],
            )

    def test_gerrit_reset_uses_local_branch_without_push_options(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = GitWithGerritRepository(
                tempdir, branch="main%topic=l10n", local=True
            )

            with (
                patch.object(GitWithGerritRepository, "_popen", return_value=""),
                patch.object(repo, "get_current_branch", return_value="main"),
                patch.object(repo, "execute", return_value="") as execute,
            ):
                repo.reset()

            execute.assert_called_once_with(
                ["reset", "--hard", "origin/main"], remote_op="none"
            )

    def test_execute_abort_preserves_fresh_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(tempdir)
            lockfile = git_dir / "CHERRY_PICK_HEAD.lock"
            lockfile.touch()

            error = RepositoryCommandError(
                128,
                f"fatal: cannot lock ref 'CHERRY_PICK_HEAD': Unable to create '{lockfile}': File exists.",
            )

            _, execute = self.enter_patch_contexts(
                patch.object(repo, "ensure_lock_session_recovered"),
                patch.object(repo, "execute", side_effect=error),
            )
            with self.assertRaises(RepositoryCommandError), repo.lock:
                repo.execute_abort(["rebase", "--abort"])

            execute.assert_called_once_with(["rebase", "--abort"], remote_op="none")
            self.assertTrue(lockfile.exists())

    def test_execute_abort_retries_after_zero_exit_lock_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(tempdir)
            (git_dir / "CHERRY_PICK_HEAD").touch()
            lockfile = git_dir / "CHERRY_PICK_HEAD.lock"
            self.make_stale_lock(lockfile)

            execute_attempts = 0

            def mocked_execute(args: list[str], **kwargs) -> str:
                nonlocal execute_attempts
                if args == ["cherry-pick", "--abort"]:
                    execute_attempts += 1
                    if execute_attempts == 1:
                        return (
                            "warning: cleanup failed\n"
                            f"Unable to create '{lockfile}': File exists."
                        )
                    return ""
                msg = f"Unexpected command: {args!r}"
                raise AssertionError(msg)

            _, execute = self.enter_patch_contexts(
                patch.object(repo, "ensure_lock_session_recovered"),
                patch.object(repo, "execute", side_effect=mocked_execute),
            )
            with repo.lock:
                repo.execute_abort(["cherry-pick", "--abort"])

            self.assertEqual(execute_attempts, 2)
            self.assertFalse(lockfile.exists())
            self.assertEqual(
                execute.call_args_list,
                [
                    call(["cherry-pick", "--abort"], remote_op="none"),
                    call(["cherry-pick", "--abort"], remote_op="none"),
                ],
            )

    def test_execute_abort_skips_retry_after_zero_exit_clears_operation(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(
                tempdir, git_dirs=("rebase-merge",)
            )
            lockfile = git_dir / "REBASE_HEAD.lock"
            self.make_stale_lock(lockfile)

            def mocked_execute(args: list[str], **kwargs) -> str:
                if args == ["rebase", "--abort"]:
                    (git_dir / "rebase-merge").rmdir()
                    return (
                        "warning: cleanup failed\n"
                        f"Unable to create '{lockfile}': File exists."
                    )
                msg = f"Unexpected command: {args!r}"
                raise AssertionError(msg)

            _, execute = self.enter_patch_contexts(
                patch.object(repo, "ensure_lock_session_recovered"),
                patch.object(repo, "execute", side_effect=mocked_execute),
            )
            with repo.lock:
                repo.execute_abort(["rebase", "--abort"])

            self.assertFalse(lockfile.exists())
            execute.assert_called_once_with(["rebase", "--abort"], remote_op="none")

    def test_execute_abort_recovers_stale_revert_head_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, git_dir = self.create_git_repository(tempdir)
            (git_dir / "REVERT_HEAD").touch()
            lockfile = git_dir / "REVERT_HEAD.lock"
            self.make_stale_lock(lockfile)
            remote_git_dir = Path(tempdir) / "remote" / ".git"
            remote_git_dir.mkdir(parents=True)
            remote_lock = remote_git_dir / "index.lock"
            self.make_stale_lock(remote_lock)

            error = RepositoryCommandError(
                128,
                f"remote: Unable to create '{remote_lock}': File exists.\n"
                f"fatal: cannot lock ref 'REVERT_HEAD': Unable to create '{lockfile}': File exists.",
            )

            _, execute = self.enter_patch_contexts(
                patch.object(repo, "ensure_lock_session_recovered"),
                patch.object(repo, "execute", side_effect=[error, ""]),
            )
            with repo.lock:
                repo.execute_abort(["revert", "--abort"])

            self.assertFalse(lockfile.exists())
            self.assertTrue(remote_lock.exists())
            self.assertEqual(
                execute.call_args_list,
                [
                    call(["revert", "--abort"], remote_op="none"),
                    call(["revert", "--abort"], remote_op="none"),
                ],
            )

    def test_merge_request_abort_recovers_stale_merge_head_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            _, git_dir = self.create_git_repository(tempdir)
            repo = GitMergeRequestBase(tempdir, branch="main", local=True)
            (git_dir / "MERGE_HEAD").touch()
            lockfile = git_dir / "MERGE_HEAD.lock"
            self.make_stale_lock(lockfile)

            error = RepositoryCommandError(
                128,
                f"fatal: Unable to create '{lockfile}': File exists.",
            )

            _, _, execute = self.enter_patch_contexts(
                patch.object(repo, "ensure_lock_session_recovered"),
                patch.object(repo, "validate_branch_name", return_value="main"),
                patch.object(repo, "execute", side_effect=[error, "", ""]),
            )
            with repo.lock:
                repo.merge(abort=True)

            self.assertFalse(lockfile.exists())
            self.assertEqual(
                execute.call_args_list,
                [
                    call(["merge", "--abort"], remote_op="none"),
                    call(["merge", "--abort"], remote_op="none"),
                    call(["checkout", "main"], remote_op="none"),
                ],
            )

    def test_subversion_rebase_abort_recovers_stale_rebase_head_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            _, git_dir = self.create_git_repository(tempdir, git_dirs=("rebase-merge",))
            repo = SubversionRepository(tempdir, branch="main", local=True)
            lockfile = git_dir / "REBASE_HEAD.lock"
            self.make_stale_lock(lockfile)

            error = RepositoryCommandError(
                128,
                f"fatal: Unable to create '{lockfile}': File exists.",
            )

            _, execute = self.enter_patch_contexts(
                patch.object(repo, "ensure_lock_session_recovered"),
                patch.object(repo, "execute", side_effect=[error, ""]),
            )
            with repo.lock:
                repo.rebase(abort=True)

            self.assertFalse(lockfile.exists())
            self.assertEqual(
                execute.call_args_list,
                [
                    call(["rebase", "--abort"], remote_op="none"),
                    call(["rebase", "--abort"], remote_op="none"),
                ],
            )

    def test_git_lock_session_recovery_preserves_temp_branch_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, _ = self.create_git_repository(tempdir)
            mocks = self.mock_git_lock_recovery(
                repo, current_branch="weblate-squash-tmp"
            )
            with repo.lock:
                pass

            mocks.merge.assert_not_called()
            mocks.rebase.assert_not_called()
            mocks.checkout_with_temp_cleanup.assert_called_once_with("main")
            mocks.execute.assert_any_call(["reset", "--hard"], remote_op="none")
            mocks.execute.assert_any_call(
                ["branch", "-D", "weblate-squash-tmp"], remote_op="none"
            )

    def test_git_lock_session_recovery_skips_abort_without_git_state(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo, _ = self.create_git_repository(tempdir)
            mocks = self.mock_git_lock_recovery(repo, current_branch="main")
            with repo.lock:
                pass

            mocks.merge.assert_not_called()
            mocks.rebase.assert_not_called()
            mocks.has_rev.assert_not_called()
            mocks.execute.assert_not_called()

    def test_clone_runtime_private_url_rejected(self) -> None:
        component = Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            source_language_id=1,
            pk=-1,
        )
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(GitTestRepository, "_clone") as mock_clone,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            repo = GitTestRepository(tempdir, branch="main", component=component)
            repo.clone_from("https://private.example/repo.git")

        mock_clone.assert_not_called()
        self.assertIn("internal or non-public address", str(error.exception))

    def test_clone_runtime_malformed_idna_rejected(self) -> None:
        component = Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            source_language_id=1,
            pk=-1,
        )
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(GitTestRepository, "_clone") as mock_clone,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                side_effect=UnicodeError("label empty or too long"),
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            repo = GitTestRepository(tempdir, branch="main", component=component)
            repo.clone_from("git@a..b:repo.git")

        mock_clone.assert_not_called()
        self.assertIn("Could not resolve the URL domain", str(error.exception))

    def test_clone_runtime_file_host_rejected(self) -> None:
        component = Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            source_language_id=1,
            pk=-1,
        )
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(GitTestRepository, "_clone") as mock_clone,
            self.assertRaises(RepositoryError) as error,
        ):
            repo = GitTestRepository(tempdir, branch="main", component=component)
            repo.clone_from("file://localhost/repo.git")

        mock_clone.assert_not_called()
        self.assertIn(
            "Fetching VCS repository using file is not allowed.",
            str(error.exception),
        )

    def test_clone_runtime_disallowed_scheme_rejected(self) -> None:
        component = Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            source_language_id=1,
            pk=-1,
        )
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(GitTestRepository, "_clone") as mock_clone,
            self.assertRaises(RepositoryError) as error,
        ):
            repo = GitTestRepository(tempdir, branch="main", component=component)
            repo.clone_from("git://example.com/repo.git")

        mock_clone.assert_not_called()
        self.assertIn(
            "Fetching VCS repository using git is not allowed.", str(error.exception)
        )


class GitCrashRecoveryTest(TestCase, RepoTestMixin, TempDirMixin):
    def setUp(self) -> None:
        super().setUp()
        if not GitRepository.is_supported():
            self.skipTest("Not supported")
        self.clone_test_repos()
        self.create_temp()
        self.repo = GitRepository.clone(
            self.format_test_repo_url(self.git_repo_path),
            self.tempdir,
            "main",
            component=Component(
                slug="test",
                name="Test",
                project=Project(name="Test", slug="test", pk=-1),
                source_language_id=1,
                branch="main",
                vcs="git",
                repo=self.format_test_repo_url(self.git_repo_path),
                pk=-1,
            ),
        )
        self.addCleanup(self.clear_test_journal)

    def clear_test_journal(self) -> None:
        with journal_write_connection() as alias:
            GitWorktreeUpdate.objects.using(alias).filter(
                pk=self.repo.lock.name
            ).delete()

    def assert_publication_pending(self) -> None:
        journal = GitWorktreeUpdate.objects.get(pk=self.repo.lock.name)
        self.assertEqual(journal.phase, Phase.PUBLISHING)

    def tearDown(self) -> None:
        self.remove_temp()

    def test_checkout_with_temp_cleanup_requires_lock(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "without lock held"):
            self.repo.checkout_with_temp_cleanup("main")

    def test_configure_branch_requires_lock_for_branch_creation(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "without lock held"):
            self.repo.configure_branch("translations")

    def test_configure_branch_recovers_temp_branch_on_next_lock(self) -> None:
        with self.repo.lock:
            self.repo.execute(
                ["checkout", "-b", "weblate-squash-tmp"],
                remote_op="none",
            )
            temp_dir = self.repo.get_repo_temp_dir()
            if temp_dir is None:
                self.fail("Expected Git temp dir to exist")
            temp_path = temp_dir / "leftover.tmp"
            temp_path.write_text("TEMP FILE\n", encoding="utf-8")

        with self.repo.lock:
            head = (Path(self.tempdir) / ".git" / "HEAD").read_text(encoding="utf-8")
            self.assertEqual(head.strip(), "ref: refs/heads/main")
            self.assertFalse(temp_path.exists())
            self.repo.configure_branch("main")

            self.assertEqual(self.repo.get_current_branch(), "main")
            self.assertNotIn("weblate-squash-tmp", self.repo.list_branches())
            self.assertFalse(
                self.repo.execute(
                    ["status", "--short"],
                    remote_op="none",
                    needs_lock=False,
                ).strip()
            )

    def test_recovery_overwrites_conflicting_untracked_file(self) -> None:
        conflict_path = Path(self.tempdir) / "recovery-conflict.txt"
        with self.repo.lock:
            original_revision = self.repo.get_last_revision()
            conflict_path.write_text("TRACKED\n", encoding="utf-8")
            self.assertTrue(
                self.repo.commit("Add recovery conflict", files=[conflict_path.name])
            )
            self.repo.execute(
                [
                    "checkout",
                    "-b",
                    "weblate-squash-tmp",
                    original_revision,
                ],
                remote_op="none",
            )
            conflict_path.write_text("UNTRACKED\n", encoding="utf-8")

        with self.repo.lock:
            self.assertEqual(self.repo.get_current_branch(), "main")
            self.assertEqual(conflict_path.read_text(encoding="utf-8"), "TRACKED\n")
            self.assertNotIn("weblate-squash-tmp", self.repo.list_branches())
            self.assertFalse(
                self.repo.execute(
                    ["status", "--short"],
                    remote_op="none",
                    needs_lock=False,
                ).strip()
            )

    def prepare_worktree_update(self) -> tuple[str, str]:
        with self.repo.lock:
            original = self.repo.get_last_revision()
            self.repo.execute(["checkout", "--detach"], remote_op="none")
            Path(self.tempdir, "worktree-update.txt").write_text(
                "Updated\n", encoding="utf-8"
            )
            Path(self.tempdir, "README.md").write_text(
                "Upstream README\n", encoding="utf-8"
            )
            self.assertTrue(
                self.repo.commit(
                    "Upstream update", files=["worktree-update.txt", "README.md"]
                )
            )
            result = self.repo.get_last_revision()
            self.repo.execute(
                ["update-ref", "refs/remotes/origin/main", result], remote_op="none"
            )
            self.repo.execute(["checkout", "main"], remote_op="none")
        return original, result

    def test_partial_publication_preserves_files_for_repair(self) -> None:
        unrelated = Path(self.tempdir, "unrelated.txt")
        unrelated.write_text("Committed\n", encoding="utf-8")
        with self.repo.lock:
            self.repo.commit("Track another file", files=[unrelated.name])
        original, _ = self.prepare_worktree_update()
        root = Path(self.tempdir)
        readme = root / "README.md"
        execute = self.repo.execute

        def interrupt_checkout(args, **kwargs):
            if args[:2] == ["checkout", "--no-overwrite-ignore"]:
                readme.write_text("Upstream README\n", encoding="utf-8")
                (root / "worktree-update.txt").write_text("Updated\n", encoding="utf-8")
                self.repo.get_git_file_path("index.lock").touch()
                raise RepositoryCommandError(1, "Interrupted before replacing index")
            return execute(args, **kwargs)

        lockfile = self.repo.get_git_file_path("index.lock")
        self.addCleanup(lockfile.unlink, missing_ok=True)
        with self.repo.lock, patch.object(self.repo, "execute", interrupt_checkout):
            with self.assertRaisesRegex(RepositoryCommandError, "Interrupted"):
                self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), original)
            self.assertEqual(
                self.repo.execute(
                    ["diff", "--cached", "--name-only"], remote_op="none"
                ),
                "",
            )
        unrelated.write_text("Keep this file\n", encoding="utf-8")
        with self.assertRaises(RepositoryInternalError), self.repo.lock.read():
            self.fail("An interrupted checkout requires repair")
        self.assertEqual(readme.read_text(encoding="utf-8"), "Upstream README\n")
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "Keep this file\n")
        self.assertTrue((root / "worktree-update.txt").exists())
        self.assertTrue(lockfile.exists())
        self.assert_publication_pending()

    def test_branch_update_ref_lock_requires_explicit_repair(self) -> None:
        original, result = self.prepare_worktree_update()
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            lockfile = self.repo.get_git_file_path("refs/heads/main.lock")
            lockfile.touch()
            try:
                with self.assertRaises(RepositoryCommandError):
                    self.repo.merge()
                self.assert_publication_pending()
                self.assertEqual(self.repo.get_last_revision(), original)
                self.assertTrue(Path(self.tempdir, "worktree-update.txt").exists())
                registrations = self.repo.execute(
                    ["worktree", "list", "--porcelain"], remote_op="none"
                )
                self.assertIn(f"HEAD {result}\ndetached\n", registrations)
            finally:
                lockfile.unlink()

        with self.assertRaises(RepositoryInternalError), self.repo.lock.read():
            self.fail("An interrupted checkout requires repair")
        self.assert_publication_pending()
        self.assertTrue(Path(self.tempdir, "worktree-update.txt").exists())
        with self.repo.lock.without_recovery(), self.repo.lock:
            self.repo.reset()
        self.assertFalse(worktree.directory.exists())
        self.assertFalse(self.repo.needs_commit())

    def test_branch_update_interrupted_after_only_adding_a_file(self) -> None:
        repo = self.repo
        original, _ = self.prepare_worktree_update()
        incoming = Path(self.tempdir, "worktree-update.txt")
        execute = repo.execute

        def interrupt_checkout(args, **kwargs):
            if args[:2] == ["checkout", "--no-overwrite-ignore"]:
                incoming.write_text("Updated\n", encoding="utf-8")
                raise RepositoryCommandError(1, "Interrupted before replacing index")
            return execute(args, **kwargs)

        with repo.lock, patch.object(repo, "execute", interrupt_checkout):
            with self.assertRaisesRegex(RepositoryCommandError, "Interrupted"):
                repo.merge()
            self.assertEqual(repo.get_last_revision(), original)
        with self.assertRaises(RepositoryInternalError), repo.lock.read():
            self.fail("An interrupted checkout requires repair")
        self.assert_publication_pending()
        self.assertEqual(incoming.read_text(encoding="utf-8"), "Updated\n")

    def test_partial_publication_preserves_file_directory_replacements(self) -> None:
        root = Path(self.tempdir)
        readme = root / "README.md"
        original_dir = root / "original-dir"
        original_file = original_dir / "child"
        original_dir.mkdir()
        original_file.write_text("Original child\n", encoding="utf-8")
        repo = self.repo
        execute = repo.execute

        def make_replacements():
            readme.unlink()
            readme.mkdir()
            (readme / "child").write_text("Replacement child\n", encoding="utf-8")
            original_file.unlink()
            original_dir.rmdir()
            original_dir.write_text("Replacement file\n", encoding="utf-8")

        def interrupt_checkout(args, **kwargs):
            if args[:2] == ["checkout", "--no-overwrite-ignore"]:
                make_replacements()
                raise RepositoryCommandError(1, "Interrupted before replacing index")
            return execute(args, **kwargs)

        with repo.lock:
            repo.commit(
                "Track a directory", files=[str(original_file.relative_to(root))]
            )
            repo.execute(["checkout", "--detach"], remote_op="none")
            make_replacements()
            repo.execute(
                ["add", "-A", "--", readme.name, original_dir.name], remote_op="none"
            )
            repo.commit("Replace a file and a directory")
            repo.execute(
                ["update-ref", "refs/remotes/origin/main", "HEAD"], remote_op="none"
            )
            repo.execute(["checkout", "main"], remote_op="none")
            with (
                patch.object(repo, "execute", interrupt_checkout),
                self.assertRaisesRegex(RepositoryCommandError, "Interrupted"),
            ):
                repo.merge()
        unrelated = readme / "unrelated"
        unrelated.write_text("Keep me\n", encoding="utf-8")
        with self.assertRaises(RepositoryInternalError), repo.lock.read():
            self.fail("An interrupted checkout requires repair")
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "Keep me\n")
        self.assertTrue((readme / "child").exists())
        self.assertEqual(original_dir.read_text(encoding="utf-8"), "Replacement file\n")
        self.assert_publication_pending()

    def test_branch_update_preserves_merge_order_and_rebase_refs(self) -> None:
        _, upstream = self.prepare_worktree_update()
        repo = self.repo
        with repo.lock:
            Path(self.tempdir, "worktree-local.txt").write_text(
                "Local change\n", encoding="utf-8"
            )
            repo.commit("Local change", files=["worktree-local.txt"])
            original = repo.get_last_revision()
            repo.execute(["branch", "other-local"], remote_op="none")
            repo.config_update(("rebase", "updateRefs", True))
        forge = GitMergeRequestBase(
            repo.path, branch=repo.branch, component=repo.component
        )

        for backend, expected in (
            (repo, [upstream, original]),
            (forge, [original, upstream]),
        ):
            with self.subTest(backend=type(backend)), backend.lock:
                backend.execute(["checkout", "-B", "main", original], remote_op="none")
                backend.merge(no_ff=True)
                parents = backend.execute(
                    ["show", "-s", "--format=%P", "HEAD"], remote_op="none"
                ).split()
                self.assertEqual(parents, expected)
                self.assertFalse(backend.needs_commit())

        with repo.lock:
            repo.execute(["checkout", "-B", "main", original], remote_op="none")
            repo.rebase()
            self.assertNotEqual(repo.get_last_revision(), original)
            self.assertEqual(
                repo.execute(
                    ["rev-parse", "HEAD^", "other-local"], remote_op="none"
                ).splitlines(),
                [upstream, original],
            )
            self.assertEqual(
                repo.execute(
                    ["rev-parse", "--abbrev-ref", "main@{u}"],
                    remote_op="none",
                ).strip(),
                "origin/main",
            )
            self.assertFalse(repo.needs_commit())

    def test_branch_update_publish_preserves_local_file_collisions(self) -> None:
        original, _ = self.prepare_worktree_update()
        filename = "worktree-update.txt"
        local = Path(self.tempdir, filename)
        local.write_text("Keep this file\n", encoding="utf-8")
        for ignored in (False, True):
            with self.subTest(ignored=ignored):
                if ignored:
                    self.repo.get_git_file_path("info/exclude").write_text(
                        f"/{filename}\n", encoding="utf-8"
                    )
                report = MagicMock()
                with (
                    patch("weblate.vcs.worktree.report_error", report),
                    self.repo.lock,
                    self.assertRaises(RepositoryCommandError),
                ):
                    self.repo.merge()
                report.assert_not_called()
                with self.repo.lock.read():
                    self.assertEqual(self.repo.get_last_revision(), original)
                    self.assertEqual(
                        local.read_text(encoding="utf-8"), "Keep this file\n"
                    )
                    self.assertFalse(GitUpdateWorktree(self.repo).directory.exists())

    def test_branch_update_rejects_tracked_edit(self) -> None:
        original, _ = self.prepare_worktree_update()
        readme = Path(self.tempdir, "README.md")
        readme.write_text("Keep this tracked edit\n", encoding="utf-8")
        with (
            self.repo.lock,
            self.assertRaisesRegex(RepositoryError, "README.md"),
        ):
            self.repo.rebase()
        self.assertEqual(self.repo.get_last_revision(), original)
        self.assertEqual(readme.read_text(encoding="utf-8"), "Keep this tracked edit\n")
        self.assertFalse(GitUpdateWorktree(self.repo).directory.exists())

    def test_branch_update_recovery_keeps_ambiguous_live_changes(self) -> None:
        original, result = self.prepare_worktree_update()
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            self.repo.merge()
            worktree.directory.mkdir(parents=True)
            worktree.marker.write_text(
                json.dumps({"branch": "main", "result": result}), encoding="utf-8"
            )
            readme = Path(self.tempdir, "README.md")
            readme.write_text(
                "Unrecognized change after publishing\n", encoding="utf-8"
            )
        with self.assertRaises(RepositoryError), self.repo.lock:
            self.fail("Recovery must reject an ambiguous checkout")
        self.assertEqual(self.repo.get_last_revision(), result)
        self.assertEqual(
            readme.read_text(encoding="utf-8"), "Unrecognized change after publishing\n"
        )
        self.assertTrue(worktree.marker.exists())
        with self.repo.lock.without_recovery(), self.repo.lock:
            self.repo.reset()
        self.assertFalse(worktree.marker.exists())
        self.assertNotEqual(original, self.repo.get_last_revision())

    def test_legacy_publication_journal_survives_recovery_rollback(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            revision = self.repo.get_last_revision().strip()
            worktree.directory.mkdir(parents=True)
            worktree.marker.write_text(
                json.dumps({"branch": "main", "result": revision}), encoding="utf-8"
            )

        with transaction.atomic():
            with self.repo.lock:
                self.assertFalse(worktree.marker.exists())
                self.assertFalse(worktree.pending())
            transaction.set_rollback(True)

        journal = GitWorktreeUpdate.objects.get(pk=self.repo.lock.name)
        self.assertTrue(journal.legacy_checkout)
        self.assertEqual(journal.phase, Phase.VERIFIED)
        self.assertEqual(journal.result_revision, revision)
        with transaction.atomic():
            with self.repo.lock:
                self.assertFalse(worktree.pending())
            transaction.set_rollback(True)

    def test_abandoned_legacy_temp_marker_is_cleanup_only(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        for operation in ("lstat", "unlink"):
            with self.subTest(operation=operation):
                with self.repo.lock:
                    worktree.directory.mkdir(parents=True)
                    worktree.marker_temp.touch()
                original = getattr(Path, operation)

                def inaccessible_marker(path, *args, original=original, **kwargs):
                    if path == worktree.marker_temp:
                        msg = "Temporary marker is inaccessible"
                        raise PermissionError(msg)
                    return original(path, *args, **kwargs)

                with patch.object(Path, operation, inaccessible_marker), self.repo.lock:
                    self.assertEqual(self.repo.get_current_branch(), "main")
                self.assertTrue(worktree.marker_temp.is_file())
                with self.repo.lock:
                    self.assertFalse(worktree.marker_temp.exists())

    def test_branch_update_changes_parent_submodule_pointer(self) -> None:
        repo = self.repo
        module = Path(self.tempdir, "nested")
        with repo.lock:
            module.mkdir()

            def nested(*args: str) -> str:
                return repo.execute(
                    ["-C", str(module), *args],
                    remote_op="none",
                    environment={
                        "GIT_DIR": str(module / ".git"),
                        "GIT_WORK_TREE": str(module),
                    },
                )

            nested("init")
            nested("commit", "--allow-empty", "-m", "Nested original")
            old_module_head = nested("rev-parse", "HEAD").strip()
            nested("commit", "--allow-empty", "-m", "Nested update")
            new_module_head = nested("rev-parse", "HEAD").strip()
            nested("checkout", "--detach", old_module_head)

            def stage_pointer(revision: str) -> None:
                repo.execute(
                    [
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"160000,{revision},nested",
                    ],
                    remote_op="none",
                )

            stage_pointer(old_module_head)
            repo.execute(["commit", "-m", "Track nested repository"], remote_op="none")
            original = repo.get_last_revision()
            stage_pointer(new_module_head)
            tree = repo.execute(["write-tree"], remote_op="none").strip()
            upstream = repo.execute(
                ["commit-tree", tree, "-p", original, "-m", "Update nested pointer"],
                remote_op="none",
            ).strip()
            repo.execute(
                ["update-ref", "refs/remotes/origin/main", upstream], remote_op="none"
            )

            with self.assertRaisesRegex(RepositoryInternalError, "nested"):
                repo.merge()
            stage_pointer(old_module_head)
            self.assertEqual(
                repo.execute(["rev-parse", "HEAD:nested"], remote_op="none").strip(),
                old_module_head,
            )
            repo.merge()
            self.assertEqual(
                repo.execute(["rev-parse", ":nested"], remote_op="none").strip(),
                new_module_head,
            )
            self.assertEqual(nested("rev-parse", "HEAD").strip(), old_module_head)
            self.assertFalse(GitUpdateWorktree(repo).directory.exists())

    def test_branch_update_recovers_only_its_abandoned_worktree(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        other = Path(self.tempdir, ".git", "other-worktree")
        with self.repo.lock:
            worktree.directory.mkdir(parents=True)
            self.repo.execute(
                ["worktree", "add", "--detach", str(worktree.checkout)],
                remote_op="none",
            )
            self.repo.execute(
                ["worktree", "add", "--detach", str(other)], remote_op="none"
            )
            for path in (worktree.checkout, other):
                self.repo.execute(["worktree", "lock", str(path)], remote_op="none")
        with self.repo.lock.read():
            self.assertFalse(worktree.directory.exists())
            self.assertTrue(other.is_dir())
            registrations = self.repo.execute(
                ["worktree", "list", "--porcelain"],
                remote_op="none",
                needs_lock=False,
            )
            self.assertNotIn(str(worktree.checkout.resolve()), registrations)
            self.assertIn(str(other.resolve()), registrations)

    @override_settings(DEBUG=False, SENTRY_DSN="https://public@example.com/1")
    def test_branch_update_recovers_registered_checkout_with_missing_pointer(
        self,
    ) -> None:
        worktree = GitUpdateWorktree(self.repo)
        _, upstream = self.prepare_worktree_update()
        with self.repo.lock:
            worktree.directory.mkdir(parents=True)
            self.repo.execute(
                ["worktree", "add", "--detach", "--lock", str(worktree.checkout)],
                remote_op="none",
            )
            (worktree.checkout / ".git").unlink()

        sentry = MagicMock()
        with (
            patch("weblate.utils.errors.get_sentry_sdk", return_value=sentry),
            self.repo.lock,
        ):
            self.assertFalse(worktree.checkout.exists())
            self.assertFalse(worktree.is_registered())
            self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), upstream)
        sentry.capture_exception.assert_called_once()
        captured = sentry.capture_exception.call_args.args[0]
        self.assertIn("missing worktree pointer", str(captured))
        scope = sentry.new_scope.return_value.__enter__.return_value
        name, context = scope.set_context.call_args.args
        self.assertEqual(name, "repository_operation")
        self.assertTrue(context["registered"])
        self.assertFalse(context["pointer_exists"])
        self.assertFalse(worktree.directory.exists())
        self.assertFalse(worktree.pending())

    def test_branch_update_resumes_cleanup_after_quarantine(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            worktree.directory.mkdir(parents=True)
            self.repo.execute(
                ["worktree", "add", "--detach", str(worktree.checkout)],
                remote_op="none",
            )
            (worktree.checkout / ".git").unlink()
            worktree.checkout.rename(worktree.quarantine)

        with self.repo.lock:
            self.assertFalse(worktree.is_registered())
            self.assertFalse(worktree.quarantine.exists())

    def test_missing_worktree_list_entry_preserves_checkout(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            worktree.directory.mkdir(parents=True)
            self.repo.execute(
                ["worktree", "add", "--detach", str(worktree.checkout)],
                remote_op="none",
            )

        report = MagicMock()
        with (
            patch.object(GitUpdateWorktree, "is_registered", return_value=False),
            patch("weblate.vcs.worktree.report_error", report),
            self.repo.lock,
        ):
            self.assertTrue((worktree.checkout / ".git").is_file())
            with self.assertRaises(RepositoryInternalError):
                self.repo.merge()
        self.assertEqual(report.call_count, 2)

    def test_branch_update_journal_survives_caller_rollback(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            original = self.repo.get_last_revision().strip()
            with transaction.atomic():
                worktree.create_journal("main", original)
                worktree.advance_journal(Phase.PUBLISHING, result=original)
                transaction.set_rollback(True)

        self.assert_publication_pending()
        self.assertFalse(worktree.directory.exists())
        with transaction.atomic():
            with self.repo.lock:
                self.assertFalse(worktree.pending())
                with self.assertRaises(RepositoryInternalError):
                    GitUpdateWorktree(self.repo).create_journal("main", original)
            # Release the journal row before the autocommit fixture cleanup.
            transaction.set_rollback(True)

    def test_incomplete_filesystem_view_cannot_clear_checkout_journal(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            worktree.create_journal("main", self.repo.get_last_revision().strip())
            worktree.directory.mkdir(parents=True)
            self.repo.execute(
                ["worktree", "add", "--detach", str(worktree.checkout)],
                remote_op="none",
            )
        path_exists = GitUpdateWorktree.path_exists

        def hide_checkout(update, path, *, directory=False):
            if path == worktree.checkout:
                return False
            return path_exists(update, path, directory=directory)

        report = MagicMock()
        with (
            patch.object(GitUpdateWorktree, "path_exists", hide_checkout),
            patch.object(GitUpdateWorktree, "is_registered", return_value=False),
            patch("weblate.vcs.worktree.report_error", report),
            self.repo.lock,
        ):
            self.assertTrue(worktree.pending())
            self.assertTrue((worktree.checkout / ".git").is_file())
        report.assert_called_once()

        with self.repo.lock:
            self.assertFalse(worktree.pending())
            self.assertFalse(worktree.checkout.exists())

    def test_branch_update_retries_failed_worktree_cleanup(self) -> None:
        original, upstream = self.prepare_worktree_update()
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            worktree.create_journal("main", original)
            worktree.advance_journal(Phase.CLEANUP)

        with patch.object(
            GitUpdateWorktree,
            "remove_checkout",
            side_effect=PermissionError("Temporary worktree inaccessible"),
        ):
            with self.repo.lock.read():
                self.assertEqual(self.repo.get_last_revision(), original)
            with self.repo.lock, self.assertRaises(RepositoryInternalError):
                self.repo.merge()
            self.assertTrue(worktree.pending())

        with self.repo.lock:
            self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), upstream)
            self.assertFalse(worktree.pending())

    def test_stale_registration_lookup_preserves_journal(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        lstat = Path.lstat
        rmdir = Path.rmdir

        def stale_rmdir(path):
            if path == worktree.registration_dir:
                raise FileNotFoundError(path)
            return rmdir(path)

        for checkout_exists, hidden_entry in (
            (True, "registration"),
            (False, "registration"),
            (True, "gitdir"),
        ):
            with self.subTest(
                checkout_exists=checkout_exists, hidden_entry=hidden_entry
            ):
                with self.repo.lock:
                    worktree.create_journal(
                        "main", self.repo.get_last_revision().strip()
                    )
                    worktree.directory.mkdir(parents=True)
                    self.repo.execute(
                        ["worktree", "add", "--detach", str(worktree.checkout)],
                        remote_op="none",
                    )
                    registration = worktree.registration_dir
                    gitdir = registration / "gitdir"
                    if not checkout_exists:
                        shutil.rmtree(worktree.checkout)
                hidden_path = registration if hidden_entry == "registration" else gitdir

                def stale_lstat(path, *args, hidden_path=hidden_path, **kwargs):
                    if path == hidden_path:
                        raise FileNotFoundError(path)
                    return lstat(path, *args, **kwargs)

                report = MagicMock()
                with (
                    patch.object(Path, "lstat", stale_lstat),
                    patch.object(
                        GitUpdateWorktree, "is_registered", return_value=False
                    ),
                    patch.object(Path, "rmdir", stale_rmdir),
                    patch("weblate.vcs.worktree.report_error", report),
                    self.repo.lock,
                ):
                    self.assertTrue(worktree.pending())
                    self.assertEqual(worktree.checkout.exists(), checkout_exists)
                report.assert_called_once()
                self.assertTrue(gitdir.is_file())

                with self.repo.lock:
                    self.assertFalse(worktree.pending())
                    self.assertFalse(registration.exists())

    def test_branch_update_recovers_checkout_without_complete_registration(
        self,
    ) -> None:
        worktree = GitUpdateWorktree(self.repo)
        _, upstream = self.prepare_worktree_update()
        other = Path(self.tempdir, ".git", "other-worktree")
        with self.repo.lock:
            self.repo.execute(
                ["worktree", "add", "--detach", str(other)], remote_op="none"
            )
        for missing in ("registration", "registration and pointer", "gitdir"):
            with self.subTest(missing=missing):
                with self.repo.lock:
                    worktree.create_journal(
                        "main", self.repo.get_last_revision().strip()
                    )
                    worktree.directory.mkdir(parents=True)
                    self.repo.execute(
                        ["worktree", "add", "--detach", str(worktree.checkout)],
                        remote_op="none",
                    )
                    if missing == "gitdir":
                        (worktree.registration_dir / "gitdir").unlink()
                    else:
                        shutil.rmtree(worktree.registration_dir)
                    if missing == "registration and pointer":
                        (worktree.checkout / ".git").unlink()
                    self.assertTrue((worktree.checkout / "README.md").is_file())
                    self.assertFalse(worktree.is_registered())

                with self.repo.lock:
                    self.assertFalse(worktree.pending())
                    self.assertFalse(worktree.directory.exists())
                    self.assertTrue((other / ".git").is_file())

        with self.repo.lock:
            self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), upstream)

    def test_branch_update_recovers_partial_git_registration(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        _, upstream = self.prepare_worktree_update()
        other_registration = self.repo.get_git_file_path("worktrees/other")
        other_registration.mkdir(parents=True)
        (other_registration / "locked").write_bytes(b"initializing\n")
        for interrupted_write in ("before", "empty", "truncated", "reservation"):
            with self.subTest(interrupted_write=interrupted_write):
                with self.repo.lock:
                    worktree.create_journal(
                        "main", self.repo.get_last_revision().strip()
                    )
                    registration = worktree.registration_dir
                    registration.mkdir()
                    (registration / "locked").write_bytes(b"initializing\n")
                    gitdir = registration / "gitdir"
                    if interrupted_write == "empty":
                        gitdir.touch()
                    elif interrupted_write == "truncated":
                        # Git resolves symlinked parents before writing the link.
                        pointer = worktree.checkout.resolve() / ".git"
                        gitdir.write_bytes(os.fsencode(pointer)[:-1])
                    elif interrupted_write == "reservation":
                        gitdir.mkdir()
                    self.assertFalse(worktree.is_registered())

                with self.repo.lock:
                    self.assertFalse(worktree.pending())
                    self.assertFalse(registration.exists())
                    self.assertTrue((other_registration / "locked").is_file())

        with self.repo.lock:
            self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), upstream)

    def test_branch_update_recovers_registration_left_by_interrupted_removal(
        self,
    ) -> None:
        worktree = GitUpdateWorktree(self.repo)
        _, upstream = self.prepare_worktree_update()
        other = Path(self.tempdir, ".git", "other-worktree")
        with self.repo.lock:
            worktree.create_journal("main", self.repo.get_last_revision().strip())
            worktree.advance_journal(Phase.CLEANUP)
            worktree.directory.mkdir(parents=True)
            for checkout in (worktree.checkout, other):
                self.repo.execute(
                    ["worktree", "add", "--detach", str(checkout)], remote_op="none"
                )
            registration = worktree.registration_dir
            shutil.rmtree(worktree.checkout)
            (registration / "gitdir").unlink()
            self.assertTrue((registration / "HEAD").is_file())
            self.assertTrue((registration / "commondir").is_file())
            self.assertFalse(worktree.is_registered())

        with self.repo.lock:
            self.assertFalse(worktree.pending())
            self.assertFalse(registration.exists())
            self.assertTrue((other / ".git").is_file())
            self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), upstream)
            registrations = self.repo.execute(
                ["worktree", "list", "--porcelain"], remote_op="none"
            )
            self.assertIn(str(other.resolve()), registrations)

    def test_branch_update_recovers_registered_checkout_with_malformed_pointer(
        self,
    ) -> None:
        worktree = GitUpdateWorktree(self.repo)
        _, upstream = self.prepare_worktree_update()
        for contents in (b"", b"gitdir: /truncated"):
            with self.subTest(contents=contents):
                with self.repo.lock:
                    worktree.create_journal(
                        "main", self.repo.get_last_revision().strip()
                    )
                    worktree.directory.mkdir(parents=True)
                    self.repo.execute(
                        ["worktree", "add", "--detach", str(worktree.checkout)],
                        remote_op="none",
                    )
                    checkout = worktree.checkout
                    (checkout / ".git").write_bytes(contents)
                    self.assertTrue(worktree.is_registered())

                with self.repo.lock:
                    self.assertFalse(worktree.pending())
                    self.assertFalse(checkout.exists())
                    self.assertFalse(worktree.is_registered())

        with self.repo.lock:
            self.repo.merge()
            self.assertEqual(self.repo.get_last_revision(), upstream)

    def test_hidden_quarantine_cannot_clear_checkout_journal(self) -> None:
        worktree = GitUpdateWorktree(self.repo)
        with self.repo.lock:
            worktree.create_journal("main", self.repo.get_last_revision().strip())
            worktree.advance_journal(Phase.CLEANUP)
            worktree.quarantine.mkdir(parents=True)
            (worktree.quarantine / "file").touch()
        path_exists = GitUpdateWorktree.path_exists

        def hide_quarantine(update, path, *, directory=False):
            if path == worktree.quarantine:
                return False
            return path_exists(update, path, directory=directory)

        with (
            patch.object(GitUpdateWorktree, "path_exists", hide_quarantine),
            self.repo.lock,
        ):
            self.assertTrue(worktree.pending())
            self.assertTrue(worktree.quarantine.is_dir())

        with self.repo.lock:
            self.assertFalse(worktree.pending())
            self.assertFalse(worktree.quarantine.exists())


class GitBranchValidationTest(SimpleTestCase):
    def test_exact_remote_branch(self) -> None:
        repo = GitRepository(".", local=True)
        ref = "refs/heads/release/v1"
        with (
            patch.object(repo, "get_auth_environment", return_value={}),
            patch.object(
                repo,
                "execute",
                side_effect=[f"abc\t{ref}\n", f"abc\trefs/heads/other/{ref}\n", ""],
            ) as execute,
        ):
            self.assertTrue(repo.has_remote_branch("release/v1", timeout=15))
            self.assertFalse(repo.has_remote_branch("release/v1", timeout=15))
            self.assertFalse(repo.has_remote_branch("release/v1", timeout=15))
            self.assertFalse(repo.has_remote_branch("release/*", timeout=15))
        self.assertEqual(execute.call_count, 3)
        execute.assert_called_with(
            ["ls-remote", "--heads", "origin", ref],
            remote_op="pull",
            needs_lock=False,
            environment={},
            merge_err=False,
            timeout=15,
            log_status=False,
        )

    def test_remote_branch_lookup_timeout(self) -> None:
        repo = GitRepository(".", local=True)
        with (
            patch.object(GitRepository, "get_auth_environment", return_value={}),
            patch.object(
                GitRepository, "execute", return_value="abc\trefs/heads/feature\n"
            ) as execute,
        ):
            self.assertEqual(repo.list_remote_branches(timeout=15), ["feature"])
        self.assertEqual(execute.call_args.kwargs["timeout"], 15)
        self.assertEqual(execute.call_args.kwargs["remote_op"], "pull")
        self.assertFalse(execute.call_args.kwargs["needs_lock"])
        self.assertFalse(execute.call_args.kwargs["log_status"])

    def test_remote_branch_failure_skips_checkout_status(self) -> None:
        repo = GitRepository(".", local=True)
        repo.local = False
        error = RepositoryCommandError(1, "Remote lookup failed")
        with (
            patch.object(GitRepository, "get_auth_environment", return_value={}),
            patch.object(GitRepository, "validate_pull_url", return_value=None),
            patch.object(GitRepository, "_popen", side_effect=error) as popen,
            patch.object(GitRepository, "status") as status,
            patch.object(GitRepository, "log") as log,
            self.assertRaises(RepositoryCommandError) as raised,
        ):
            repo.list_remote_branches(timeout=15)
        self.assertIs(raised.exception, error)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.kwargs["timeout"], 15)
        status.assert_not_called()
        log.assert_called_once_with(f"failure {error}")

    def test_other_command_failures_keep_checkout_status(self) -> None:
        repo = GitRepository(".", local=True)
        repo.local = False
        error = RepositoryCommandError(1, "Command failed")
        with (
            patch.object(GitRepository, "_popen", side_effect=error),
            patch.object(
                GitRepository, "status", return_value="checkout status"
            ) as status,
            patch.object(GitRepository, "log") as log,
            self.assertRaises(RepositoryCommandError),
        ):
            repo.execute(["diff"], remote_op="none", needs_lock=False)
        status.assert_called_once_with()
        self.assertEqual(log.call_count, 2)

    def test_empty_branch_in_constructor_uses_default(self) -> None:
        repo = GitRepository(".", branch="", local=True)

        self.assertEqual(repo.branch, repo.default_branch)

    def test_usage_error_is_normalized(self) -> None:
        with (
            patch.object(
                GitRepository, "_popen", side_effect=RepositoryError(129, "usage: git")
            ),
            self.assertRaises(RepositoryError) as cm,
        ):
            GitRepository.validate_branch_name("main")

        self.assertEqual(str(cm.exception), "'main' is not a valid branch name")

    def test_literal_ref_validation_is_used(self) -> None:
        with patch.object(GitRepository, "_popen", return_value="") as mocked:
            self.assertEqual("main", GitRepository.validate_branch_name("main"))

        mocked.assert_called_once_with(
            ["check-ref-format", "refs/heads/main"],
            merge_err=False,
        )

    def test_generic_git_branch_accepts_gerrit_option_delimiters(self) -> None:
        with patch.object(GitRepository, "_popen", return_value=""):
            self.assertEqual(
                "main%topic=l10n", GitRepository.validate_branch_name("main%topic=l10n")
            )

    def test_gerrit_branch_accepts_review_targets(self) -> None:
        branches = (
            "review-branch",
            "main%topic=l10n",
            "main%hashtag=translations",
            "main%topic=l10n,hashtag=translations",
        )
        with patch.object(GitWithGerritRepository, "_popen", return_value=""):
            for branch in branches:
                with self.subTest(branch=branch):
                    self.assertEqual(
                        branch,
                        GitWithGerritRepository.validate_review_target(branch),
                    )

    def test_gerrit_branch_rejects_review_target_without_base_branch(self) -> None:
        with (
            patch.object(GitWithGerritRepository, "_popen", return_value=""),
            self.assertRaises(RepositoryError) as cm,
        ):
            GitWithGerritRepository.validate_review_target("%topic=l10n")

        self.assertEqual(str(cm.exception), "'' is not a valid branch name")

    def test_gerrit_branch_extracts_fetch_branch_from_review_target(self) -> None:
        with patch.object(GitWithGerritRepository, "_popen", return_value=""):
            self.assertEqual(
                "main",
                GitWithGerritRepository.get_gerrit_branch_name(
                    "main%topic=l10n,hashtag=translations"
                ),
            )

    def test_gerrit_branch_validation_uses_base_review_target_branch(self) -> None:
        with patch.object(GitWithGerritRepository, "_popen", return_value=""):
            self.assertEqual(
                "main",
                GitWithGerritRepository.validate_branch_name(
                    "main%topic=l10n,hashtag=translations"
                ),
            )

    def test_gerrit_remote_branch_uses_base_review_target_branch(self) -> None:
        repo = GitWithGerritRepository(".", branch="main", local=True)

        with patch.object(GitWithGerritRepository, "_popen", return_value=""):
            self.assertEqual(
                "origin/main",
                repo.get_remote_branch_name("main%topic=l10n,hashtag=translations"),
            )

    def test_shorthand_branch_is_rejected(self) -> None:
        with self.assertRaises(RepositoryError) as cm:
            GitRepository.validate_branch_name("@{-1}")

        self.assertEqual(str(cm.exception), "'@{-1}' is not a valid branch name")

    def test_full_ref_branch_is_rejected(self) -> None:
        with self.assertRaises(RepositoryError) as cm:
            GitRepository.validate_branch_name("refs/heads/main")

        self.assertEqual(
            str(cm.exception), "'refs/heads/main' is not a valid branch name"
        )

    def test_empty_branch_uses_default_remote_branch(self) -> None:
        repo = GitMergeRequestBase(".", branch="main", local=True)

        self.assertEqual(repo.get_remote_branch_name(""), "origin/main")

    def test_merge_request_templates_use_git_component_repository(self) -> None:
        component = Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            source_language_id=1,
            branch="main",
            vcs="git",
            repo="https://example.invalid/repo.git",
            pk=-1,
        )
        component.pull_message = "Title\n\nBody"
        component.inherit_pull_message = False

        repo = GithubFakeRepository(".", branch="main", component=component, local=True)

        self.assertEqual(repo.get_merge_message(), ("Title", "Body"))
        self.assertEqual(
            render_template("{{ component_remote_branch }}", component=component),
            "origin/main",
        )
        self.assertIsInstance(component.repository, GitRepository)

    def test_invalid_pull_message_is_repository_error(self) -> None:
        component = Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            source_language_id=1,
            branch="main",
            vcs="git",
            repo="https://example.invalid/repo.git",
            pk=-1,
            pull_message="{% invalid %}",
            inherit_pull_message=False,
        )
        repo = GithubFakeRepository(".", branch="main", component=component, local=True)
        with self.assertRaisesMessage(RepositoryError, "pull request message"):
            repo.get_merge_message()

    def test_default_pull_message_title_ignores_multiline_names(self) -> None:
        component = Component(
            slug="test",
            name="Test\ncomponent",
            project=Project(name="Test\nproject", slug="test", pk=-1),
            source_language_id=1,
            branch="main",
            vcs="git",
            repo="https://example.invalid/repo.git",
            pk=-1,
        )
        component.pull_message = defaults.DEFAULT_PULL_MESSAGE
        component.inherit_pull_message = False

        repo = GithubFakeRepository(".", branch="main", component=component, local=True)

        with patch.object(
            Component, "get_linked_children_for_template", return_value=[]
        ):
            title, body = repo.get_merge_message()
        self.assertEqual(title, "chore(l10n): update translations")
        self.assertIn("Test\nproject/Test\ncomponent", body)
        self.assertIn("/matrix-auto.svg", body)


class RepositoryHostKeyErrorTest(SimpleTestCase):
    def test_forged_unknown_host_error_does_not_rescan_pinned_host(self) -> None:
        target = SimpleNamespace(
            scheme="ssh",
            hostname="pinned.example",
            port=22,
            requires_pinning=True,
            addresses=("192.0.2.1",),
        )
        error = RepositoryError(1, "Host key verification failed.")
        with (
            patch("weblate.vcs.base.has_host_key", return_value=True),
            patch("weblate.vcs.base.add_host_key") as scan_host_key,
        ):
            self.assertFalse(try_add_ssh_host_key(target, error))  # type: ignore[arg-type]
        scan_host_key.assert_not_called()

    def test_changed_host_key_is_not_tofu_retry(self) -> None:
        errormessage = (
            "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\n"
            "Host key for kallithea-scm.org has changed and you have requested strict checking.\n"
            "Host key verification failed.\n"
        )

        self.assertTrue(is_ssh_host_key_verification_error(errormessage))
        self.assertTrue(is_ssh_host_key_mismatch_error(errormessage))
        self.assertFalse(should_auto_add_ssh_host_key(errormessage))

    def test_missing_host_key_can_still_use_tofu_retry(self) -> None:
        errormessage = "No ED25519 host key is known for example.com.\nHost key verification failed.\n"

        self.assertTrue(is_ssh_host_key_verification_error(errormessage))
        self.assertFalse(is_ssh_host_key_mismatch_error(errormessage))
        self.assertTrue(should_auto_add_ssh_host_key(errormessage))

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_host_key_scan_uses_validated_address(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, stdout="93.184.216.34 ssh-ed25519 AAAATEST\n", stderr=""
        )
        with (
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 22))],
            ),
            patch("weblate.vcs.ssh.subprocess.run", return_value=result) as run,
            patch("weblate.vcs.ssh.store_host_key_scan_result") as store,
        ):
            add_host_key(None, "git.example", 22, restrict_private=True)

        self.assertEqual(
            run.call_args.args[0], ["ssh-keyscan", "-p", "22", "--", "93.184.216.34"]
        )
        scanned_result = store.call_args.args[1]
        self.assertEqual(scanned_result.stdout, "git.example ssh-ed25519 AAAATEST")

    def test_host_key_storage_error_is_reported(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, stdout="git.example ssh-ed25519 AAAATEST\n", stderr=""
        )
        with (
            patch("weblate.vcs.ssh.subprocess.run", return_value=result),
            patch(
                "weblate.vcs.ssh.store_host_key_scan_result",
                side_effect=OSError("read-only filesystem"),
            ),
            patch("weblate.vcs.ssh.messages.error") as error,
        ):
            add_host_key(None, "git.example")

        self.assertIn("read-only filesystem", str(error.call_args.args[1]))

    def test_host_key_scan_uses_effective_addresses_and_alias(self) -> None:
        result = subprocess.CompletedProcess(
            [],
            0,
            stdout="93.184.216.34 ssh-ed25519 AAAATEST\n",
            stderr="",
        )
        with (
            patch("weblate.vcs.ssh.subprocess.run", return_value=result) as run,
            patch("weblate.vcs.ssh.store_host_key_scan_result") as store,
            patch("weblate.vcs.ssh.resolve_repo_hostname") as resolve_hostname,
        ):
            add_host_key(
                None,
                "alias.example",
                2222,
                restrict_private=True,
                validated_addresses=(
                    "93.184.216.34",
                    "2001:4860:4860::8888",
                ),
            )

        resolve_hostname.assert_not_called()
        self.assertEqual(
            run.call_args.args[0],
            [
                "ssh-keyscan",
                "-p",
                "2222",
                "--",
                "93.184.216.34",
                "2001:4860:4860::8888",
            ],
        )
        scanned_result = store.call_args.args[1]
        self.assertEqual(
            scanned_result.stdout,
            "[alias.example]:2222 ssh-ed25519 AAAATEST",
        )


class GitRuntimeConfigTest(SimpleTestCase):
    def test_global_setup_only_writes_installation_config(self) -> None:
        execute = GitRepository._popen  # ruff: ignore[private-member-access]
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(DATA_DIR=directory),
            patch.object(
                GitRepository,
                "get_merge_driver",
                return_value="/bin/git-merge-gettext-po",
            ),
        ):
            home = Path(directory, "home")
            home.mkdir()
            GitRepository.global_setup()

            self.assertEqual(
                execute(["config", "--global", "--name-only", "--list"]).splitlines(),
                [
                    "merge.weblate-merge-gettext-po.name",
                    "merge.weblate-merge-gettext-po.driver",
                ],
            )
            self.assertEqual(
                (home / ".config" / "git" / "attributes").read_text(encoding="utf-8"),
                "*.po merge=weblate-merge-gettext-po\n",
            )

    def test_runtime_policy_overrides_persisted_git_config(self) -> None:
        execute = GitRepository._popen  # ruff: ignore[private-member-access]
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(
                DATA_DIR=directory,
                DEFAULT_COMMITER_NAME="Weblate Ž",
                DEFAULT_COMMITER_EMAIL="weblate@example.org",
            ),
        ):
            home = Path(directory, "home")
            home.mkdir()
            shared_config = home / ".gitconfig"
            shared_config.write_text(
                '[protocol "http"]\n    allow = never\n'
                "[maintenance]\n    auto = true\n",
                encoding="utf-8",
            )
            checkout = Path(directory, "repo")
            GitRepository.create_blank_repository(str(checkout))
            checkout_config = checkout / ".git" / "config"
            with checkout_config.open("a", encoding="utf-8") as config:
                config.write(
                    "[user]\n    name = Stale\n    email = stale@example.org\n"
                    "[committer]\n    name = Stale\n    email = stale@example.org\n"
                    "[gc]\n    auto = 100\n"
                    "[push]\n    default = nothing\n"
                )

            original_shared = shared_config.read_bytes()
            checkout_defaults = checkout_config.read_text(encoding="utf-8")
            for schemes, stale, expected in (
                ({"http", "https", "ssh"}, "never", "always"),
                ({"https", "ssh"}, "always", "never"),
            ):
                checkout_config.write_text(
                    checkout_defaults + f'[protocol "http"]\n    allow = {stale}\n',
                    encoding="utf-8",
                )
                original_checkout = checkout_config.read_bytes()
                with (
                    self.subTest(schemes=schemes),
                    override_settings(VCS_ALLOW_SCHEMES=schemes),
                ):
                    for key, value in (
                        ("protocol.http.allow", expected),
                        ("maintenance.auto", "0"),
                        ("gc.auto", "0"),
                        ("push.default", "current"),
                    ):
                        self.assertEqual(
                            execute(
                                ["config", "--get", key], cwd=str(checkout)
                            ).strip(),
                            value,
                        )
                    self.assertEqual(checkout_config.read_bytes(), original_checkout)

            original_checkout = checkout_config.read_bytes()
            execute(
                [
                    "commit",
                    "--allow-empty",
                    "--author=Translator <translator@example.org>",
                    "--message=Test identity",
                ],
                cwd=str(checkout),
            )
            self.assertEqual(
                execute(
                    ["log", "-1", "--format=%an <%ae>%n%cn <%ce>"],
                    cwd=str(checkout),
                ).splitlines(),
                [
                    "Translator <translator@example.org>",
                    "Weblate Ž <weblate@example.org>",
                ],
            )
            self.assertEqual(
                (shared_config.read_bytes(), checkout_config.read_bytes()),
                (original_shared, original_checkout),
            )


class RepositoryRemotePinningTest(SimpleTestCase):
    @staticmethod
    def get_command_config(environment: dict[str, str]) -> dict[str, str]:
        return {
            environment[f"GIT_CONFIG_KEY_{index}"]: environment[
                f"GIT_CONFIG_VALUE_{index}"
            ]
            for index in range(int(environment["GIT_CONFIG_COUNT"]))
        }

    def test_git_lfs_transfers_are_disabled(self) -> None:
        # ruff: ignore[private-member-access]
        environment = GitRepository._getenv(
            {
                "GIT_LFS_SKIP_PUSH": "0",
                "GIT_LFS_SKIP_SMUDGE": "0",
            }
        )

        self.assertEqual(environment["GIT_LFS_SKIP_PUSH"], "1")
        self.assertEqual(environment["GIT_LFS_SKIP_SMUDGE"], "1")

    @http_mock.activate
    def test_git_redirect_probe_uses_smart_http_and_validated_address(self) -> None:
        probe_url = (
            "https://user:secret@git.example/owner/repo/"
            "info/refs?service=git-upload-pack"
        )
        http_mock.register(
            "GET",
            probe_url,
            status_code=301,
            headers={
                "Location": "/owner/repo.git/info/refs?service=git-upload-pack",
            },
        )
        target = SimpleNamespace(
            requires_pinning=True,
            addresses=("93.184.216.34",),
        )

        with (
            patch(
                "weblate.utils.requests.get_environment_proxy",
                return_value=None,
            ),
            patch("weblate.utils.version.USER_AGENT", "Weblate/test"),
        ):
            result = git_module._request_git_probe(  # ruff: ignore[private-member-access]
                "https://user:secret@git.example/owner/repo",
                target,  # type: ignore[arg-type]
                None,
            )

        self.assertEqual(
            result,
            (
                301,
                "/owner/repo.git/info/refs?service=git-upload-pack",
                "",
            ),
        )
        self.assertEqual(len(http_mock.calls), 1)
        request = http_mock.calls[0].request
        self.assertEqual(
            str(http_mock.get_transport_url(request)),
            "https://user:secret@93.184.216.34/owner/repo/"  # kingfisher:ignore
            "info/refs?service=git-upload-pack",
        )
        self.assertEqual(request.headers["Host"], "git.example")
        self.assertEqual(request.extensions["sni_hostname"], "git.example")
        self.assertEqual(
            request.headers["Accept"],
            "application/x-git-upload-pack-advertisement",
        )
        self.assertEqual(request.headers["Git-Protocol"], "version=2")
        self.assertEqual(request.headers["User-Agent"], "Weblate/test")
        self.assertEqual(request.headers["Authorization"], "Basic dXNlcjpzZWNyZXQ=")

    def test_git_redirect_probe_allows_shared_proxy_routing(self) -> None:
        target = SimpleNamespace(
            requires_pinning=True,
            addresses=("93.184.216.34",),
        )
        validators = git_module.GitProbeRedirectValidators(
            target,  # type: ignore[arg-type]
        )

        self.assertEqual(
            validators.validate_request_url(
                "https://git.example/owner/repo",
                used_proxy=True,
            ),
            (),
        )

    def test_git_redirect_probe_rejects_invalid_hostname(self) -> None:
        with self.assertRaisesMessage(
            RepositoryError,
            "HTTP redirect with an invalid hostname",
        ):
            git_module._repository_url_from_probe_redirect(  # ruff: ignore[private-member-access]
                "https://git.example/owner/repo",
                "https://git.example/owner/repo/info/refs?service=git-upload-pack",
                "https://invalid host/repo.git/info/refs?service=git-upload-pack",
            )

    def test_git_redirect_preserves_default_port_ipv6_brackets(self) -> None:
        source_url = "https://[2001:db8::1]/owner/repo"

        canonical_url = git_module._repository_url_from_probe_redirect(  # ruff: ignore[private-member-access]
            source_url,
            f"{source_url}/info/refs?service=git-upload-pack",
            "/owner/repo.git/info/refs?service=git-upload-pack",
        )

        self.assertEqual(
            canonical_url,
            "https://[2001:db8::1]/owner/repo.git",
        )

    def test_permanent_same_host_redirect_returns_canonical_url(self) -> None:
        original_url = "https://user:secret@git.example/owner/repo"
        original_target = SimpleNamespace(scheme="https")
        redirected_target = SimpleNamespace(scheme="https")
        error = RepositoryCommandError(
            128,
            "fatal: unable to access repository URL: "
            "The requested URL returned error: 301",
        )

        with (
            patch(
                "weblate.vcs.git.GitRepository.probe_remote_redirect",
                side_effect=[
                    (
                        301,
                        "/owner/repo.git/info/refs?service=git-upload-pack",
                        "",
                    ),
                    (200, None, "application/x-git-upload-pack-advertisement"),
                ],
            ) as probe,
            patch.object(
                GitRepository,
                "validate_remote_url",
                return_value=redirected_target,
            ) as validate,
            self.assertRaises(RepositoryRedirectError) as raised,
        ):
            GitRepository.handle_remote_command_error(
                error,
                original_url,
                original_target,  # type: ignore[arg-type]
                None,
            )

        self.assertEqual(raised.exception.original_url, original_url)
        self.assertEqual(
            raised.exception.canonical_url,
            "https://user:secret@git.example/owner/repo.git",
        )
        self.assertEqual(raised.exception.status_code, 301)
        validate.assert_called_once_with(
            "https://user:secret@git.example/owner/repo.git"
        )
        self.assertEqual(probe.call_count, 2)

    @http_mock.activate
    def test_redirect_probe_scoped_auth(self) -> None:
        source = "https://git.example/group/old.git"
        target = "https://git.example/group/new.git"
        suffix = "/info/refs?service=git-upload-pack"
        http_mock.register(
            "GET",
            source + suffix,
            status_code=301,
            headers={"Location": target + suffix},
        )
        http_mock.register(
            "GET", target + suffix, headers={"Content-Type": GIT_UPLOAD_PACK_MEDIA_TYPE}
        )
        remote = ResolvedRepositoryURL(
            scheme="https",
            hostname="git.example",
            port=None,
            requires_pinning=True,
            addresses=("93.184.216.34",),
            proxy_url=None,
        )
        header = "Authorization: Basic dGVzdA=="
        env = git_module.with_git_config(None, (f"http.{source}.extraHeader", header))
        with (
            patch("weblate.utils.requests.get_environment_proxy", return_value=None),
            patch.object(GitRepository, "validate_remote_url", return_value=remote),
            self.assertRaises(RepositoryRedirectError),
        ):
            GitRepository.handle_remote_command_error(
                RepositoryCommandError(128, "The requested URL returned error: 301"),
                source,
                remote,
                env,
            )
        self.assertEqual(
            http_mock.calls[-1].request.headers["Authorization"], "Basic dGVzdA=="
        )
        self.assertEqual(env["GIT_CONFIG_KEY_0"], f"http.{source}.extraHeader")

    def test_permanent_redirect_errors_are_probed(self) -> None:
        for status_code in (301, 308):
            with (
                self.subTest(status_code=status_code),
                patch.object(
                    GitRepository,
                    "probe_remote_redirect",
                    return_value=(200, None, GIT_UPLOAD_PACK_MEDIA_TYPE),
                ) as probe,
            ):
                GitRepository.handle_remote_command_error(
                    RepositoryCommandError(
                        128,
                        f"The requested URL returned error: {status_code}",
                    ),
                    "https://git.example/repo",
                    SimpleNamespace(scheme="https"),  # type: ignore[arg-type]
                    None,
                )

            probe.assert_called_once()

    def test_unrelated_http_errors_are_not_probed(self) -> None:
        errors = (
            "The requested URL returned error: 401",
            "! [rejected] main -> main (non-fast-forward)",
            "Failed to connect to git.example: Connection timed out",
        )

        with patch.object(GitRepository, "probe_remote_redirect") as probe:
            for message in errors:
                with self.subTest(message=message):
                    GitRepository.handle_remote_command_error(
                        RepositoryCommandError(128, message),
                        "https://git.example/repo",
                        SimpleNamespace(scheme="https"),  # type: ignore[arg-type]
                        None,
                    )

        probe.assert_not_called()

    def test_cross_host_redirect_is_rejected(self) -> None:
        error = RepositoryCommandError(128, "The requested URL returned error: 301")
        with (
            patch(
                "weblate.vcs.git.GitRepository.probe_remote_redirect",
                return_value=(
                    301,
                    "https://other.example/repo.git/info/refs?service=git-upload-pack",
                    "",
                ),
            ),
            self.assertRaisesMessage(
                RepositoryError,
                "Automatic cross-host redirects are disabled",
            ),
        ):
            GitRepository.handle_remote_command_error(
                error,
                "https://git.example/repo",
                SimpleNamespace(scheme="https"),  # type: ignore[arg-type]
                None,
            )

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_https_remote_is_pinned(self) -> None:
        with (
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[
                    (0, 0, 0, "", ("93.184.216.34", 443)),
                    (0, 0, 0, "", ("2001:4860:4860::8888", 443, 0, 0)),
                ],
            ),
            patch("weblate.vcs.base.get_environment_proxy", return_value=None),
            patch.object(
                GitRepository,
                "_popen",
                return_value="ref: refs/heads/main\tHEAD\n",
            ) as popen,
        ):
            branch = GitRepository.get_remote_branch("https://git.example/repo.git")

        self.assertEqual(branch, "main")
        self.assertEqual(
            self.get_command_config(popen.call_args.kwargs["environment"]),
            {
                "http.proxy": "",
                "http.curloptResolve": "git.example:443:93.184.216.34,[2001:4860:4860::8888]",
                "http.followRedirects": "false",
            },
        )
        environment = popen.call_args.kwargs["environment"]
        self.assertIn(
            "*:443:93.184.216.34,[2001:4860:4860::8888]",
            [
                environment[f"GIT_CONFIG_VALUE_{index}"]
                for index in range(int(environment["GIT_CONFIG_COUNT"]))
            ],
        )

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_https_remote_forwards_environment_proxy(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"https_proxy": "http://proxy.example:8080"},
                clear=True,
            ),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                side_effect=OSError("Name or service not known"),
            ) as getaddrinfo,
            patch.object(
                GitRepository,
                "_popen",
                return_value="ref: refs/heads/main\tHEAD\n",
            ) as popen,
        ):
            branch = GitRepository.get_remote_branch("https://git.example/repo.git")

        self.assertEqual(branch, "main")
        getaddrinfo.assert_not_called()
        self.assertEqual(
            self.get_command_config(popen.call_args.kwargs["environment"]),
            {
                "http.proxy": "http://proxy.example:8080",
                "http.followRedirects": "false",
            },
        )

    def test_https_proxy_preserves_command_authentication(self) -> None:
        authentication = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic secret",
        }
        target = SimpleNamespace(
            scheme="https",
            proxy_url="http://proxy.example:8080",
        )

        _args, environment = GitRepository.prepare_remote_command(
            ["fetch"],
            authentication,
            target,  # type: ignore[arg-type]
        )

        self.assertIsNotNone(environment)
        runtime_environment = GitRepository._getenv(  # ruff: ignore[private-member-access]
            environment
        )
        config = self.get_command_config(runtime_environment)
        self.assertEqual(config["http.extraHeader"], "Authorization: Basic secret")
        self.assertEqual(config["http.proxy"], "http://proxy.example:8080")
        self.assertEqual(config["http.followRedirects"], "false")
        self.assertEqual(config["protocol.https.allow"], "always")
        self.assertEqual(authentication["GIT_CONFIG_COUNT"], "1")

    def test_url_password_enables_proactive_authentication(self) -> None:
        repository = GitRepository(".", local=True)
        environment = repository._get_auth_environment(  # ruff: ignore[private-member-access]
            "https://user:password@git.example/repo.git"
        )
        self.assertEqual(
            self.get_command_config(environment), {"http.proactiveAuth": "auto"}
        )

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_https_idn_remote_uses_ascii_resolve_hostname(self) -> None:
        with (
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
            ) as getaddrinfo,
            patch("weblate.vcs.base.get_environment_proxy", return_value=None),
            patch.object(
                GitRepository,
                "_popen",
                return_value="ref: refs/heads/main\tHEAD\n",
            ) as popen,
        ):
            GitRepository.get_remote_branch("https://faß.example/repo.git")

        self.assertEqual(
            self.get_command_config(popen.call_args.kwargs["environment"])[
                "http.curloptResolve"
            ],
            "xn--fa-hia.example:443:93.184.216.34",
        )
        self.assertEqual(getaddrinfo.call_args.args[0], "xn--fa-hia.example")

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_https_address_literal_does_not_need_resolve_override(self) -> None:
        for url in (
            "https://93.184.216.34/repo.git",
            "https://[2606:4700:4700::1111]/repo.git",
        ):
            with (
                self.subTest(url=url),
                patch("weblate.vcs.base.get_environment_proxy", return_value=None),
                patch.object(
                    GitRepository,
                    "_popen",
                    return_value="ref: refs/heads/main\tHEAD\n",
                ) as popen,
            ):
                GitRepository.get_remote_branch(url)

            self.assertEqual(
                self.get_command_config(popen.call_args.kwargs["environment"]),
                {"http.proxy": "", "http.followRedirects": "false"},
            )

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_clone_carries_validated_address_to_subprocess(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
            ) as getaddrinfo,
            patch("weblate.vcs.base.get_environment_proxy", return_value=None),
            patch.object(GitRepository, "validate_branch_name", return_value="main"),
            patch.object(GitRepository, "_popen", return_value="") as popen,
        ):
            repository = GitRepository(tempdir, branch="main", local=True)
            repository.clone_from("https://git.example/repo.git")

        args = popen.call_args.args[0]
        getaddrinfo.assert_called_once()
        self.assertEqual(
            self.get_command_config(popen.call_args.kwargs["environment"])[
                "http.curloptResolve"
            ],
            "git.example:443:93.184.216.34",
        )
        self.assertIn("https://git.example/repo.git", args)

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_first_ssh_connection_retries_with_validated_host_key(self) -> None:
        url = "git@alias.example:repo.git"
        unknown_key = RepositoryCommandError(
            255,
            "No ED25519 host key is known for [alias.example]:2222.\n"
            "Host key verification failed.\n",
        )
        changed_key = RepositoryCommandError(
            255,
            "REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.",
        )
        for clone in (True, False):
            for error, retry in ((unknown_key, True), (changed_key, False)):
                with (
                    self.subTest(clone=clone, error=error),
                    tempfile.TemporaryDirectory() as tempdir,
                    patch("weblate.vcs.ssh.SSH_WRAPPER.create"),
                    patch(
                        "weblate.vcs.git.resolve_ssh_destination",
                        return_value=("effective.example", 2222),
                    ),
                    patch(
                        "weblate.utils.outbound._bounded_getaddrinfo",
                        return_value=[(0, 0, 0, "", ("93.184.216.34", 2222))],
                    ) as getaddrinfo,
                    patch.object(
                        GitRepository, "validate_branch_name", return_value="main"
                    ),
                    patch.object(
                        GitRepository,
                        "_popen",
                        side_effect=[error, "ref: refs/heads/main\tHEAD\n"],
                    ) as popen,
                    patch("weblate.vcs.base.add_host_key") as scan,
                ):
                    if clone:
                        repository = GitRepository(tempdir, branch="main", local=True)
                        operation = repository.clone_from
                    else:
                        operation = GitRepository.get_remote_branch
                    if retry:
                        self.assertEqual(operation(url), None if clone else "main")
                        scan.assert_called_once_with(
                            None,
                            "alias.example",
                            2222,
                            restrict_private=True,
                            validated_addresses=("93.184.216.34",),
                        )
                        self.assertEqual(popen.call_args_list, [popen.call_args] * 2)
                    else:
                        with self.assertRaises(RepositoryCommandError) as raised:
                            operation(url)
                        self.assertIs(raised.exception, error)
                        scan.assert_not_called()
                        popen.assert_called_once()
                    getaddrinfo.assert_called_once()

    @override_settings(VCS_ALLOW_HOSTS={"alias.example"}, VCS_ALLOW_SCHEMES={"ssh"})
    def test_first_ssh_connection_scans_effective_allowlisted_destination(self) -> None:
        error = RepositoryCommandError(
            255,
            "Host key verification failed.\n",
        )
        for url, explicit_port, effective_port, host_key_alias in (
            ("git@alias.example:repo.git", None, 2222, "repo-key"),
            ("ssh://git@alias.example:2022/repo.git", 2022, 2022, None),
        ):
            configuration = f"hostname effective.example\nport {effective_port}\n"
            if host_key_alias:
                configuration += f"hostkeyalias {host_key_alias}\n"
            scanned_host = f"[effective.example]:{effective_port}"
            key = "ssh-ed25519 AAAATEST"
            for clone in (True, False):
                with (
                    self.subTest(url=url, clone=clone),
                    tempfile.TemporaryDirectory() as tempdir,
                    patch.object(SSH_WRAPPER, "create"),
                    patch("weblate.vcs.ssh.data_path", return_value=Path(tempdir)),
                    patch(
                        "weblate.vcs.ssh.subprocess.run",
                        side_effect=[
                            SimpleNamespace(stdout=configuration),
                            SimpleNamespace(stdout=f"{scanned_host} {key}\n"),
                        ],
                    ) as run,
                    patch.object(
                        GitRepository, "validate_branch_name", return_value="main"
                    ),
                    patch.object(
                        GitRepository,
                        "_popen",
                        side_effect=[error, "ref: refs/heads/main\tHEAD\n"],
                    ) as popen,
                ):
                    if clone:
                        repository = GitRepository(tempdir, branch="main", local=True)
                        repository.clone_from(url)
                    else:
                        self.assertEqual(GitRepository.get_remote_branch(url), "main")

                    resolve_args = [SSH_WRAPPER.filename.as_posix(), "-G"]
                    if explicit_port is not None:
                        resolve_args.extend(("-p", str(explicit_port)))
                    resolve_args.extend(("--", "git@alias.example"))
                    self.assertEqual(
                        [invocation.args[0] for invocation in run.call_args_list],
                        [
                            resolve_args,
                            [
                                "ssh-keyscan",
                                "-p",
                                str(effective_port),
                                "--",
                                "effective.example",
                            ],
                        ],
                    )
                    self.assertEqual(
                        (Path(tempdir) / "known_hosts").read_text(),
                        f"{host_key_alias or scanned_host} {key}\n",
                    )
                    self.assertEqual(popen.call_args_list, [popen.call_args] * 2)

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_ssh_remote_is_pinned_with_original_host_key_alias(self) -> None:
        with (
            patch(
                "weblate.vcs.git.resolve_ssh_destination",
                return_value=("git.example", 22),
            ) as resolve_destination,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[
                    (0, 0, 0, "", ("93.184.216.34", 22)),
                    (0, 0, 0, "", ("2001:4860:4860::8888", 22, 0, 0)),
                ],
            ),
            patch.object(
                GitRepository,
                "_popen",
                return_value="ref: refs/heads/main\tHEAD\n",
            ) as popen,
        ):
            branch = GitRepository.get_remote_branch("git@git.example:repo.git")

        self.assertEqual(branch, "main")
        resolve_destination.assert_called_once_with("git.example", "git", None)
        environment = popen.call_args.kwargs["environment"]
        command = environment["GIT_SSH_COMMAND"]
        self.assertIn("ProxyCommand=", command)
        self.assertIn(" -I ", command)
        self.assertIn(SSH_PROXY_PATH.as_posix(), command)
        self.assertNotIn(" -m ", command)
        self.assertIn("93.184.216.34", command)
        self.assertIn("2001:4860:4860::8888", command)
        self.assertNotIn("Hostname=", command)
        self.assertIn("HostKeyAlias=git.example", command)

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_ssh_custom_port_uses_matching_host_key_alias(self) -> None:
        with (
            patch(
                "weblate.vcs.git.resolve_ssh_destination",
                return_value=("git.example", 2222),
            ) as resolve_destination,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 2222))],
            ),
            patch.object(
                GitRepository,
                "_popen",
                return_value="ref: refs/heads/main\tHEAD\n",
            ) as popen,
        ):
            GitRepository.get_remote_branch("ssh://git@git.example:2222/repo.git")

        resolve_destination.assert_called_once_with("git.example", "git", 2222)
        environment = popen.call_args.kwargs["environment"]
        self.assertIn(
            "'HostKeyAlias=[git.example]:2222'",
            environment["GIT_SSH_COMMAND"],
        )

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_ssh_remote_pins_effective_config_destination(self) -> None:
        with (
            patch(
                "weblate.vcs.git.resolve_ssh_destination",
                return_value=("effective.example", 2222),
            ) as resolve_destination,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 2222))],
            ) as getaddrinfo,
            patch.object(
                GitRepository,
                "_popen",
                return_value="ref: refs/heads/main\tHEAD\n",
            ) as popen,
        ):
            GitRepository.get_remote_branch("git@alias.example:repo.git")

        resolve_destination.assert_called_once_with("alias.example", "git", None)
        self.assertEqual(getaddrinfo.call_args.args[0], "effective.example")
        command = popen.call_args.kwargs["environment"]["GIT_SSH_COMMAND"]
        self.assertIn("2222 93.184.216.34", command)
        self.assertIn("'HostKeyAlias=[alias.example]:2222'", command)

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_unpinned_backend_fails_closed(self) -> None:
        for repository_class in (HgRepository, SubversionRepository):
            with (
                self.subTest(repository_class=repository_class),
                patch(
                    "weblate.utils.outbound._bounded_getaddrinfo",
                    return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
                ),
                self.assertRaisesMessage(
                    RepositoryValidationError, "cannot safely connect"
                ),
            ):
                repository_class.validate_remote_url("https://vcs.example/repo")

    @override_settings(VCS_ALLOW_SCHEMES={"https", "ssh"})
    def test_mercurial_scp_style_rejected(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(HgRepository, "_clone") as clone,
            self.assertRaisesMessage(RepositoryValidationError, "Could not parse URL"),
        ):
            repository = HgRepository(tempdir, branch="default", local=True)
            repository.clone_from("git@github.com:repository")

        clone.assert_not_called()

    @override_settings(
        VCS_ALLOW_HOSTS={"hg.example"},
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_allowlisted_backend_remains_available(self) -> None:
        target = HgRepository.validate_remote_url("https://hg.example/repo")

        self.assertIsNotNone(target)
        assert target is not None
        self.assertFalse(target.requires_pinning)
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(HgRepository, "_clone") as clone,
        ):
            repository = HgRepository(tempdir, branch="default", local=True)
            repository.clone_from("https://hg.example/repo")

        clone.assert_called_once_with("https://hg.example/repo", tempdir, "default")

    @override_settings(
        VCS_ALLOW_HOSTS={"hg.example"},
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_mercurial_local_path_urls_rejected(self) -> None:
        # Mercurial opens all of these as a path on the server
        for url in (
            "local:",
            "local:/../../repo",
            "weblate://project/component",
            "weblate://project/component/../../../repo",
            "HTTPS://hg.example/../../repo",
            "Ssh://hg.example/../../repo",
            " ssh://hg.example/../../repo",
            "\x01ssh://hg.example/../../repo",
        ):
            with (
                self.subTest(url=url),
                tempfile.TemporaryDirectory() as tempdir,
                patch.object(HgRepository, "_clone") as clone,
            ):
                repository = HgRepository(tempdir, branch="default", local=True)
                with self.assertRaises(RepositoryValidationError):
                    repository.clone_from(url)
                with self.assertRaises(RepositoryValidationError):
                    repository.validate_push_url(url)
                clone.assert_not_called()

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_PRIVATE_ALLOWLIST=[".internal.example"],
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_private_allowlisted_backends_are_available(self) -> None:
        for repository_class in (HgRepository, SubversionRepository):
            with self.subTest(repository_class=repository_class):
                target = repository_class.validate_remote_url(
                    "https://vcs.internal.example/repo"
                )

                self.assertIsNotNone(target)
                assert target is not None
                self.assertFalse(target.requires_pinning)

    @override_settings(
        VCS_ALLOW_HOSTS=set(),
        VCS_ALLOW_SCHEMES={"https", "ssh"},
        VCS_RESTRICT_PRIVATE=True,
    )
    def test_subversion_configure_remote_validates_before_probe(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
            ),
            patch.object(SubversionRepository, "get_remote_args") as get_remote_args,
            self.assertRaisesMessage(
                RepositoryValidationError, "cannot safely connect"
            ),
        ):
            repository = SubversionRepository(tempdir, branch="main", local=True)
            repository.configure_remote(
                "https://svn.example/repository",
                "",
                "main",
            )

        get_remote_args.assert_not_called()


class HostingAPIPathTest(SimpleTestCase):
    def test_rejects_api_path_injection(self) -> None:
        for repository_class in (
            GithubRepository,
            GiteaRepository,
            BitbucketServerRepository,
            BitbucketCloudRepository,
        ):
            repository = repository_class(".", local=True)
            for owner, slug in (
                ("../owner", "repo"),
                ("owner/pull-requests/5", "repo"),
                ("owner", "repo/pull-requests/5/approve"),
                ("owner", "../repo"),
                ("owner", "repo?version=0"),
                ("owner", "repo#"),
                ("owner", "%252e%252e"),
            ):
                with (
                    self.subTest(
                        repository=repository_class.__name__, owner=owner, slug=slug
                    ),
                    self.assertRaises(RepositoryError),
                ):
                    repository.format_url("https", "forge.example", owner, slug)

    def test_provider_namespaces_remain_valid(self) -> None:
        self.assertEqual(
            GitLabRepository(".", local=True).format_url(
                "https", "gitlab.example", "group", "subgroup/repo"
            ),
            "https://gitlab.example/api/v4/projects/group%2Fsubgroup%2Frepo",
        )
        self.assertEqual(
            AzureDevOpsRepository(".", local=True).format_url(
                "https", "dev.azure.example", "org/project", "repo"
            ),
            "https://dev.azure.example/org/project/_apis/git/repositories/repo",
        )
        self.assertEqual(
            AzureDevOpsRepository(".", local=True).format_url(
                "https", "dev.azure.example", "org/My%20Project", "r%C3%A9po"
            ),
            "https://dev.azure.example/org/My%20Project/_apis/git/repositories/r%C3%A9po",
        )
        self.assertEqual(
            GitLabRepository(".", local=True).format_url(
                "https", "gitlab.example", "group", "sub%20group/repo"
            ),
            "https://gitlab.example/api/v4/projects/group%2Fsub+group%2Frepo",
        )

    def test_azure_clone_url_escapes_are_preserved(self) -> None:
        repository = AzureDevOpsRepository(".", local=True)
        scheme, _, _, host, owner, slug = repository.parse_repo_url(
            "https://dev.azure.com/organization/My%20Project/_git/r%C3%A9po.git"
        )
        assert scheme is not None
        self.assertEqual(
            repository.format_url(scheme, host, owner, slug),
            "https://dev.azure.com/organization/My%20Project/_apis/git/repositories/r%C3%A9po",
        )


@override_settings(
    VCS_RESTRICT_PRIVATE=True,
    VCS_ALLOW_HOSTS=[],
    VCS_PRIVATE_ALLOWLIST=[],
    VCS_API_DELAY=0,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class HostingAPIOutboundTest(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = BitbucketCloudRepository(".", local=True)
        self.credentials = git_module.GitCredentials(
            url="https://forge.example/api",
            owner="owner",
            slug="repo",
            hostname="forge.example",
            username="bot",
            token="secret",
            scheme="https",
            push_scheme="ssh",
        )
        self.enterContext(
            patch("weblate.vcs.git.WeblateLock", return_value=nullcontext())
        )
        self.enterContext(
            patch("weblate.utils.requests.get_environment_proxy", return_value=None)
        )
        self.resolve = self.enterContext(
            patch(
                "weblate.utils.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
            )
        )
        cache.clear()

    @override_settings(VCS_API_DELAY=120)
    def test_throttle_contention_retries_with_configured_budget(self) -> None:
        lock = WeblateLock(
            scope=LockScope.VCS_API_THROTTLE, key=self.repo.get_identifier()
        )
        busy = WeblateLockTimeoutError("busy", lock=lock)
        response = httpx2.Response(200)
        with (
            patch("weblate.vcs.git.WeblateLock", return_value=lock) as constructor,
            patch.object(
                self.repo,
                "send_api_request",
                side_effect=[busy, (False, {}, response, False)],
            ) as send,
        ):
            self.assertEqual(
                self.repo.request("get", self.credentials, self.credentials["url"]),
                ({}, response, ""),
            )
        self.assertEqual(send.call_count, 2)
        constructor.assert_called_with(
            scope=LockScope.VCS_API_THROTTLE,
            key=self.repo.get_identifier(),
            timeout=360,
        )

    @http_mock.activate
    def test_public_redirect_pins_each_request(self) -> None:
        http_mock.register(
            "GET",
            self.credentials["url"],
            status_code=302,
            headers={"Location": "https://other.example/api"},
        )
        http_mock.register("GET", "https://other.example/api", json={"values": []})
        data, _response, error = self.repo.request(
            "get", self.credentials, self.credentials["url"]
        )
        self.assertEqual(data, {"values": []})
        self.assertEqual(error, "")
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(len(http_mock.calls), 2)
        for request_call in http_mock.calls:
            self.assertEqual(
                http_mock.get_transport_url(request_call.request).host, "93.184.216.34"
            )

    @http_mock.activate
    def test_private_initial_url_rejected(self) -> None:
        with self.assertRaises(RepositoryError):
            self.repo.request("get", self.credentials, "http://127.0.0.1/api")
        self.assertEqual(len(http_mock.calls), 0)

    @http_mock.activate
    def test_private_redirect_rejected(self) -> None:
        http_mock.register(
            "GET",
            self.credentials["url"],
            status_code=302,
            headers={"Location": "http://169.254.169.254/api"},
        )
        with self.assertRaises(RepositoryError):
            self.repo.request("get", self.credentials, self.credentials["url"])
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    def test_redirect_dns_rebinding_rejected(self) -> None:
        self.resolve.side_effect = [
            [(0, 0, 0, "", ("93.184.216.34", 443))],
            [(0, 0, 0, "", ("10.0.0.1", 443))],
        ]
        http_mock.register(
            "GET",
            self.credentials["url"],
            status_code=302,
            headers={"Location": "/next"},
        )
        with self.assertRaises(RepositoryError):
            self.repo.request("get", self.credentials, self.credentials["url"])
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    @override_settings(VCS_PRIVATE_ALLOWLIST=["forge.example"])
    def test_allowlisted_host_does_not_exempt_redirect_target(self) -> None:
        http_mock.register(
            "GET",
            self.credentials["url"],
            status_code=302,
            headers={"Location": "http://127.0.0.1/api"},
        )
        with self.assertRaises(RepositoryError):
            self.repo.request("get", self.credentials, self.credentials["url"])
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    def test_private_pagination_rejected(self) -> None:
        http_mock.register(
            "GET",
            self.credentials["url"],
            json={"values": [], "next": "http://127.0.0.1/api"},
        )
        with self.assertRaises(RepositoryError):
            self.repo.build_full_paginated_result(
                self.credentials, self.credentials["url"], "Could not paginate"
            )
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    def test_private_dns_rejected(self) -> None:
        self.resolve.return_value = [(0, 0, 0, "", ("10.0.0.1", 443))]
        with self.assertRaises(RepositoryError):
            self.repo.request("get", self.credentials, self.credentials["url"])
        self.assertEqual(len(http_mock.calls), 0)

    @http_mock.activate
    def test_private_peer_rejected(self) -> None:
        http_mock.register("GET", self.credentials["url"], json={"values": []})
        with (
            patch(
                "weblate.utils.requests._get_response_peer_ip", return_value="10.0.0.1"
            ),
            self.assertRaises(RepositoryError),
        ):
            self.repo.request("get", self.credentials, self.credentials["url"])
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    def test_private_host_exemptions(self) -> None:
        self.resolve.return_value = [(0, 0, 0, "", ("10.0.0.1", 443))]
        http_mock.register("GET", self.credentials["url"], json={"values": []})
        for configuration in (
            {"VCS_RESTRICT_PRIVATE": False},
            {"VCS_ALLOW_HOSTS": ["forge.example"]},
            {"VCS_PRIVATE_ALLOWLIST": [".example"]},
        ):
            with (
                self.subTest(configuration=configuration),
                override_settings(**configuration),
            ):
                data, _response, error = self.repo.request(
                    "get", self.credentials, self.credentials["url"]
                )
                self.assertEqual(data, {"values": []})
                self.assertEqual(error, "")
        self.assertEqual(len(http_mock.calls), 3)


class VCSGitTest(TestCase, RepoTestMixin, TempDirMixin):
    _class: type[Repository] = GitRepository
    _vcs = "git"
    _sets_push = True
    _remote_branches: ClassVar[list[str]] = ["main", "translations"]
    _remote_branch = "main"

    def setUp(self) -> None:
        super().setUp()
        if not self._class.is_supported():
            self.skipTest("Not supported")

        self.clone_test_repos()

        self.create_temp()
        self.repo = self.clone_repo(self.tempdir)
        self.fixup_repo(self.repo)

    def fixup_repo(self, repo) -> None:
        return

    def get_remote_repo_url(self):
        return self.format_test_repo_url(
            getattr(self, f"{self._vcs}_repo_path"), self._vcs
        )

    def get_fake_component(self):
        return Component(
            slug="test",
            name="Test",
            project=Project(name="Test", slug="test", pk=-1),
            branch=self._remote_branch,
            vcs=self._vcs,
            repo=self.get_remote_repo_url(),
            pk=-1,
        )

    def create_unrelated_git_repository(self, path: str) -> None:
        GitRepository.create_blank_repository(path)
        unrelated = GitRepository(path, branch=GitRepository.default_branch, local=True)
        with unrelated.lock:
            unrelated.config_update(
                ("user", "name", "Test"), ("user", "email", "test@example.net")
            )
            Path(path, "README.md").write_text("Unrelated\n", encoding="utf-8")
            unrelated.commit(
                "Initial commit",
                "Test <test@example.net>",
                timezone.now(),
                ["README.md"],
            )
            if self._remote_branch != GitRepository.default_branch:
                unrelated.execute(["branch", self._remote_branch], remote_op="none")

    def assert_no_popen_sequence(
        self,
        mocked_popen,
        *sequence: str,
    ) -> None:
        width = len(sequence)

        self.assertFalse(
            any(
                any(
                    tuple(call.args[0][index : index + width]) == sequence
                    for index in range(len(call.args[0]) - width + 1)
                )
                for call in mocked_popen.call_args_list
            ),
            mocked_popen.call_args_list,
        )

    def clone_repo(self, path):
        return self._class.clone(
            self.get_remote_repo_url(),
            path,
            self._remote_branch,
            component=self.get_fake_component(),
        )

    def test_weblate_repo_init(self) -> None:
        """Test repo workflow as used by Weblate."""
        with tempfile.TemporaryDirectory() as tempdir:
            repo = self._class(
                tempdir, branch=self._remote_branch, component=self.get_fake_component()
            )
            self.assertFalse(repo.is_valid())
            with repo.lock:
                repo.clone_from(self.get_remote_repo_url())
                repo.configure_remote(
                    self.get_remote_repo_url(),
                    "",
                    self._remote_branch,
                )
                repo.update_remote()
                repo.configure_branch(self._remote_branch)
                repo.merge()

    def tearDown(self) -> None:
        self.remove_temp()

    def add_remote_commit(self, conflict=False, rename=False) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = self.clone_repo(tempdir)
            self.fixup_repo(repo)

            with repo.lock:
                if rename:
                    shutil.move(
                        os.path.join(tempdir, "README.md"),
                        os.path.join(tempdir, "READ ME.md"),
                    )
                    if self._vcs == "mercurial":
                        repo.remove(["README.md"], "Removed readme")
                        filenames = ["READ ME.md"]
                    else:
                        filenames = None
                else:
                    filename = "testfile" if conflict else "test2"
                    # Create test file
                    Path(os.path.join(tempdir, filename)).write_text(
                        "SECOND TEST FILE\n", encoding="utf-8"
                    )
                    filenames = [filename]

                # Commit it
                repo.commit(
                    "Test commit", "Foo Bar <foo@bar.com>", timezone.now(), filenames
                )

                # Push it
                repo.push("")

    def test_clone(self) -> None:
        # Verify that VCS directory exists
        if self._vcs == "mercurial":
            dirname = ".hg"
        elif self._vcs == "local":
            dirname = ".git"
        else:
            dirname = f".{self._vcs}"
        self.assertTrue(os.path.exists(os.path.join(self.tempdir, dirname)))

    @override_settings(VCS_CLONE_DEPTH=1)
    def test_clone_does_not_fetch_tags(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("GitRepository-specific regression test")

        with self.repo.lock:
            self.repo.execute(
                ["update-ref", "refs/tags/--list", self.repo.last_revision],
                remote_op="none",
            )
            self.repo.execute(
                ["push", "origin", "refs/tags/--list:refs/tags/--list"],
                remote_op="push",
            )

        with tempfile.TemporaryDirectory() as tempdir:
            cloned = self.clone_repo(tempdir)
            with cloned.lock:
                self.assertEqual(
                    "",
                    cloned.execute(
                        ["tag", "--list"], remote_op="none", merge_err=False
                    ),
                )

    def test_revision(self) -> None:
        self.assertEqual(self.repo.last_revision, self.repo.last_remote_revision)

    def test_update_remote(self) -> None:
        with self.repo.lock:
            self.repo.update_remote()

    def test_update_remote_fetches_branch_over_same_named_tag(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("GitRepository-specific regression test")

        branch = self._remote_branch
        with tempfile.TemporaryDirectory() as tempdir:
            remote_repo = self.clone_repo(tempdir)
            with remote_repo.lock:
                old_revision = remote_repo.last_revision
                remote_repo.execute(["tag", branch, old_revision], remote_op="none")
                remote_repo.execute(
                    ["push", "origin", f"refs/tags/{branch}:refs/tags/{branch}"],
                    remote_op="push",
                )

                filename = "same-name-tag"
                Path(os.path.join(tempdir, filename)).write_text(
                    "SECOND TEST FILE\n", encoding="utf-8"
                )
                remote_repo.commit(
                    "Test commit", "Foo Bar <foo@bar.com>", timezone.now(), [filename]
                )
                new_revision = remote_repo.last_revision
                remote_repo.execute(
                    ["push", "origin", f"refs/heads/{branch}:refs/heads/{branch}"],
                    remote_op="push",
                )

        with self.repo.lock:
            self.assertEqual(old_revision, self.repo.last_remote_revision)
            self.repo.update_remote()
            self.assertEqual(new_revision, self.repo.last_remote_revision)
            self.assertEqual(
                "",
                self.repo.execute(
                    ["tag", "--list", branch], remote_op="none", merge_err=False
                ),
            )

    def test_list_remote_branches_runtime_private_url_rejected(self) -> None:
        if self._class in {SubversionRepository, HgRepository, LocalRepository}:
            self.skipTest("Covered by backend-specific behavior")
        self.repo.component.repo = "https://private.example/repo.git"
        with (
            self.repo.lock,
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.list_remote_branches()

        mock_popen.assert_not_called()
        self.assertIn("internal or non-public address", str(error.exception))

    def test_remove_stale_branches_runtime_private_url_rejected(self) -> None:
        if self._class in {SubversionRepository, HgRepository, LocalRepository}:
            self.skipTest("Covered by backend-specific behavior")
        self.repo.component.repo = "https://private.example/repo.git"
        with (
            self.repo.lock,
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryValidationError) as error,
        ):
            self.repo.remove_stale_branches()

        self.assert_no_popen_sequence(mock_popen, "remote", "prune", "origin")
        self.assertIn("internal or non-public address", str(error.exception))

    def test_remove_stale_branches_ignores_command_errors(self) -> None:
        if self._class in {SubversionRepository, HgRepository, LocalRepository}:
            self.skipTest("Covered by backend-specific behavior")

        original_execute = self.repo.execute

        def mocked_execute(args: list[str], **kwargs):
            if tuple(args[-3:]) == ("remote", "prune", "origin"):
                raise RepositoryCommandError(128, "remote unavailable")
            return original_execute(args, **kwargs)

        with (
            self.repo.lock,
            patch.object(self.repo, "execute", side_effect=mocked_execute),
        ):
            self.repo.remove_stale_branches()

    def test_maintenance_treats_option_like_branch_as_operand(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("GitRepository-specific regression test")

        with (
            self.repo.lock,
            patch.object(self.repo, "get_auth_environment", return_value={}),
            patch.object(
                self.repo,
                "list_branches",
                return_value=[self.repo.branch, "--list", "stale-branch"],
            ),
            patch.object(
                self.repo,
                "execute",
                side_effect=["", "", "", "", "stale-tag\n", "", ""],
            ) as execute,
        ):
            self.repo.maintenance()

        self.assertEqual(
            execute.call_args_list,
            [
                call(["reflog", "expire"], remote_op="none"),
                call(["remote", "prune", "origin"], remote_op="pull", environment={}),
                call(
                    ["branch", "--delete", "--force", "--", "--list"], remote_op="none"
                ),
                call(
                    ["branch", "--delete", "--force", "--", "stale-branch"],
                    remote_op="none",
                ),
                call(["tag", "--list"], remote_op="none", merge_err=False),
                call(["tag", "--delete", "--", "stale-tag"], remote_op="none"),
                call(["gc"], remote_op="none"),
            ],
        )

    def test_maintenance_deletes_option_like_tag(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("GitRepository-specific regression test")

        with self.repo.lock:
            self.repo.execute(
                ["update-ref", "refs/tags/--list", self.repo.last_revision],
                remote_op="none",
            )
            self.repo.maintenance()
            self.assertEqual(
                "",
                self.repo.execute(["tag", "--list"], remote_op="none", merge_err=False),
            )

    def test_update_remote_runtime_private_url_rejected(self) -> None:
        if self._class in {SubversionRepository, HgRepository, LocalRepository}:
            self.skipTest("Covered by backend-specific behavior")
        self.repo.component.repo = "https://private.example/repo.git"
        with (
            self.repo.lock,
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.update_remote()

        self.assert_no_popen_sequence(mock_popen, "fetch")
        self.assertIn("internal or non-public address", str(error.exception))

    def test_push(self, branch: str = "") -> None:
        with self.repo.lock:
            self.repo.push(branch)

    def test_push_runtime_private_url_rejected(self) -> None:
        if self._class in {SubversionRepository, HgRepository, LocalRepository}:
            self.skipTest("Covered by backend-specific behavior")
        self.repo.component.push = "https://private.example/repo.git"
        with (
            self.repo.lock,
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.push("")

        self.assert_no_popen_sequence(mock_popen, "push")
        self.assert_no_popen_sequence(mock_popen, "review")
        self.assertIn("internal or non-public address", str(error.exception))

    def test_get_remote_branch_runtime_private_url_rejected(self) -> None:
        if not issubclass(self._class, GitRepository) or self._class is LocalRepository:
            self.skipTest("Covered by backend-specific behavior")
        with (
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self._class.get_remote_branch("https://private.example/repo.git")

        mock_popen.assert_not_called()
        self.assertIn("internal or non-public address", str(error.exception))

    def test_push_commit(self) -> None:
        self.test_commit()
        self.test_push()

    def test_push_branch(self) -> None:
        self.test_commit()
        self.test_push("push-branch")

    def test_validate_branch_name(self) -> None:
        if not issubclass(self._class, GitRepository):
            self.skipTest("Git only")
        self.assertEqual("main", GitRepository.validate_branch_name("main"))
        with self.assertRaises(RepositoryError):
            GitRepository.validate_branch_name("--orphan")

    def test_configure_branch_rejects_option_like_name(self) -> None:
        if not issubclass(self._class, GitRepository):
            self.skipTest("Git only")
        with (
            patch.object(self.repo, "execute") as mocked,
            self.assertRaises(RepositoryError),
        ):
            self.repo.configure_branch("--orphan")
        mocked.assert_not_called()

    def test_has_rev_uses_end_of_options(self) -> None:
        if not issubclass(self._class, GitRepository):
            self.skipTest("Git only")
        with patch.object(self.repo, "execute", return_value="HEAD") as mocked:
            self.assertTrue(self.repo.has_rev("--verify"))
        mocked.assert_called_once_with(
            ["rev-parse", "--verify", "--end-of-options", "--verify"],
            remote_op="none",
            needs_lock=False,
        )

    def test_reset(self) -> None:
        with self.repo.lock:
            original = self.repo.last_revision
            self.repo.reset()
            self.assertEqual(original, self.repo.last_revision)
        self.test_commit()
        with self.repo.lock:
            self.assertNotEqual(original, self.repo.last_revision)
            self.repo.reset()
            self.assertEqual(original, self.repo.last_revision)

    def test_cleanup(self) -> None:
        with self.repo.lock:
            self.repo.cleanup()

    def test_resolve_symlinks_rejects_prefix_collision(self) -> None:
        repo_path = os.path.realpath(self.repo.path)
        outside_path = f"{repo_path}_outside"
        os.makedirs(outside_path)
        self.addCleanup(shutil.rmtree, outside_path, True)

        Path(os.path.join(outside_path, "secrets.po")).write_text(
            "TOPSECRET\n", encoding="utf-8"
        )
        os.symlink(outside_path, os.path.join(self.repo.path, "prefix-collision"))

        with self.assertRaises(RepositorySymlinkError):
            self.repo.resolve_symlinks("prefix-collision/secrets.po")

    def test_resolve_symlinks_rejects_unresolvable_path(self) -> None:
        os.symlink("loop", os.path.join(self.repo.path, "loop"))

        with self.assertRaises(RepositorySymlinkError):
            self.repo.resolve_symlinks("loop/secrets.po")

    def test_resolve_symlinks_rejects_vcs_metadata_path(self) -> None:
        path = f"{self.repo.metadata_dir_name}/config"
        with self.assertRaises(RepositoryRestrictedPathError):
            self.repo.resolve_symlinks(path)

    def test_resolve_symlinks_allows_foreign_metadata_link(self) -> None:
        metadata = Path(self.repo.path) / "CVS"
        metadata.mkdir()
        (metadata / "Root").write_text("metadata", encoding="utf-8")
        Path(self.repo.path, "cvs_link").symlink_to(metadata, target_is_directory=True)
        self.assertEqual(self.repo.resolve_symlinks("cvs_link/Root"), "CVS/Root")

    def test_resolve_symlinks_allows_missing_excluded_repository_path(self) -> None:
        filename = "dist/appstream/messages.pot"

        self.assertEqual(self.repo.resolve_symlinks(filename), filename)

    def test_resolve_symlinks_allows_missing_regular_repository_path(self) -> None:
        filename = "locale/missing.po"

        self.assertEqual(self.repo.resolve_symlinks(filename), filename)

    def test_resolve_symlinks_allows_regular_repository_path(self) -> None:
        filename = "locale/cs.po"
        full_path = os.path.join(self.repo.path, filename)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        Path(full_path).write_text("TEST\n", encoding="utf-8")

        self.assertEqual(self.repo.resolve_symlinks(filename), filename)

    def test_merge_commit(self) -> None:
        self.test_commit()
        self.test_merge()

    def test_rebase_commit(self) -> None:
        self.test_commit()
        self.test_rebase()

    def test_merge_remote(self) -> None:
        self.add_remote_commit()
        self.test_merge()

    def test_merge_remote_no_ff(self) -> None:
        self.add_remote_commit()
        self.test_merge(no_ff=True)

    def test_rebase_remote(self) -> None:
        self.add_remote_commit()
        self.test_rebase()

    def test_merge_both(self) -> None:
        self.add_remote_commit()
        self.test_commit()
        self.test_merge()

    def test_rebase_both(self) -> None:
        self.add_remote_commit()
        self.test_commit()
        self.test_rebase()

    def test_merge_conflict(self) -> None:
        self.add_remote_commit(conflict=True)
        self.test_commit()
        with self.assertRaises(RepositoryError):
            self.test_merge()

    def test_rebase_conflict(self) -> None:
        self.add_remote_commit(conflict=True)
        self.test_commit()
        with self.assertRaises(RepositoryError):
            self.test_rebase()

    def test_validate_remote_compatibility_allows_merge_conflict(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Plain Git specific validation")

        self.add_remote_commit(conflict=True)
        self.test_commit()

        self.repo.validate_remote_compatibility(
            self.get_remote_repo_url(), self._remote_branch
        )
        self.assertFalse(
            self.repo.has_rev(f"refs/weblate/validation/{self._remote_branch}")
        )

    def test_validate_remote_compatibility_rejects_unrelated_history(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Plain Git specific validation")

        if self.repo.is_shallow():
            with self.repo.lock:
                self.repo.unshallow()

        with tempfile.TemporaryDirectory() as tempdir:
            self.create_unrelated_git_repository(tempdir)

            with self.assertRaises(RepositoryValidationError) as raised:
                self.repo.validate_remote_compatibility(
                    self.format_test_repo_url(tempdir), self._remote_branch
                )

        self.assertEqual(raised.exception.code, "repository_remote_branch_unrelated")
        self.assertEqual(
            raised.exception.get_message(),
            "Remote branch does not share common history with the existing repository.",
        )
        with translation_override("cs"):
            self.assertNotEqual(
                raised.exception.get_message(gettext), raised.exception.get_message()
            )

    def test_validate_remote_compatibility_rejects_inconclusive_shallow_history(
        self,
    ) -> None:
        if self._class is not GitRepository:
            self.skipTest("Plain Git specific validation")

        self.assertTrue(self.repo.is_shallow())

        with tempfile.TemporaryDirectory() as tempdir:
            self.create_unrelated_git_repository(tempdir)

            with self.assertRaises(RepositoryValidationError) as raised:
                self.repo.validate_remote_compatibility(
                    self.format_test_repo_url(tempdir), self._remote_branch
                )

        self.assertEqual(raised.exception.code, "repository_remote_branch_shallow")
        self.assertEqual(
            raised.exception.get_message(),
            "Remote branch could not be verified against the shallow existing "
            "repository.",
        )
        with translation_override("cs"):
            self.assertNotEqual(
                raised.exception.get_message(gettext), raised.exception.get_message()
            )

    def test_validate_remote_compatibility_allows_shallow_fork(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Plain Git specific validation")

        branch = self._remote_branch
        with tempfile.TemporaryDirectory() as tempdir:
            origin_path = os.path.join(tempdir, "origin.git")
            fork_path = os.path.join(tempdir, "fork.git")
            work_path = os.path.join(tempdir, "work")
            shallow_path = os.path.join(tempdir, "shallow")
            git = GitRepository(tempdir, branch=branch, local=True)

            git.execute(
                ["init", "--bare", "--initial-branch", branch, origin_path],
                remote_op="none",
                needs_lock=False,
            )
            git.execute(
                ["init", "--initial-branch", branch, work_path],
                remote_op="none",
                needs_lock=False,
            )
            work = GitRepository(work_path, branch=branch, local=True)
            with work.lock:
                work.config_update(
                    ("user", "name", "Test"), ("user", "email", "test@example.net")
                )
                Path(work_path, "README.md").write_text("A\n", encoding="utf-8")
                work.commit(
                    "A", "Test <test@example.net>", timezone.now(), ["README.md"]
                )
                base_revision = work.last_revision
                for commit_id in range(2):
                    Path(work_path, "README.md").write_text(
                        f"{commit_id}\n", encoding="utf-8"
                    )
                    work.commit(
                        f"Commit {commit_id}",
                        "Test <test@example.net>",
                        timezone.now(),
                        ["README.md"],
                    )
                work.execute(["remote", "add", "origin", origin_path], remote_op="none")
                work.push("")

                git.execute(
                    ["init", "--bare", "--initial-branch", branch, fork_path],
                    remote_op="none",
                    needs_lock=False,
                )
                work.execute(
                    ["checkout", "-B", "fork-main", base_revision], remote_op="none"
                )
                Path(work_path, "fork.txt").write_text("D\n", encoding="utf-8")
                work.commit(
                    "D", "Test <test@example.net>", timezone.now(), ["fork.txt"]
                )
                work.execute(
                    ["push", fork_path, f"HEAD:refs/heads/{branch}"], remote_op="none"
                )

            component = self.get_fake_component()
            component.repo = self.format_test_repo_url(origin_path)
            component.branch = branch
            with override_settings(VCS_CLONE_DEPTH=1):
                shallow = GitRepository.clone(
                    component.repo, shallow_path, branch, component=component
                )

            self.assertTrue(shallow.is_shallow())
            shallow.validate_remote_compatibility(
                self.format_test_repo_url(fork_path), branch
            )

    def test_upstream_changes(self) -> None:
        self.add_remote_commit()
        with self.repo.lock:
            self.repo.update_remote()
        self.assertEqual(["test2"], self.repo.get_changed_files())

    def test_upstream_changes_rename(self) -> None:
        self.add_remote_commit(rename=True)
        with self.repo.lock:
            self.repo.update_remote()
        self.assertEqual(["README.md", "READ ME.md"], self.repo.get_changed_files())

    def test_merge(self, **kwargs) -> None:
        self.test_update_remote()
        with self.repo.lock:
            self.repo.merge(**kwargs)

    def test_rebase(self) -> None:
        self.test_update_remote()
        with self.repo.lock:
            self.repo.rebase()

    def test_status(self) -> None:
        status = self.repo.status()
        # Older git print up-to-date, newer up to date
        self.assertIn("date with 'origin/main'.", status)

    def test_needs_commit(self) -> None:
        self.assertFalse(self.repo.needs_commit())
        with open(
            os.path.join(self.tempdir, "README.md"), "a", encoding="utf-8"
        ) as handle:
            handle.write("CHANGE")
        self.assertTrue(self.repo.needs_commit())
        self.assertTrue(self.repo.needs_commit(["README.md"]))
        self.assertFalse(self.repo.needs_commit(["dummy"]))

    def test_empty_commit_file_list(self) -> None:
        with Path(self.tempdir, "README.md").open("a", encoding="utf-8") as handle:
            handle.write("Unrelated change\n")
        old_revision = self.repo.last_revision

        with self.repo.lock:
            self.assertFalse(self.repo.commit("Empty file list", files=[]))

        self.assertEqual(self.repo.last_revision, old_revision)
        self.assertFalse(self.repo.needs_commit([]))
        self.assertTrue(self.repo.needs_commit())

        with self.repo.lock:
            self.assertTrue(self.repo.commit("Whole working tree", files=None))

        self.assertNotEqual(self.repo.last_revision, old_revision)

    def check_valid_info(self, info) -> None:
        self.assertIn("summary", info)
        self.assertNotEqual(info["summary"], "")
        self.assertIn("author", info)
        self.assertNotEqual(info["author"], "")
        self.assertIn("authordate", info)
        self.assertNotEqual(info["authordate"], "")
        self.assertIn("commit", info)
        self.assertNotEqual(info["commit"], "")
        self.assertIn("commitdate", info)
        self.assertNotEqual(info["commitdate"], "")
        self.assertIn("revision", info)
        self.assertNotEqual(info["revision"], "")
        self.assertIn("shortrevision", info)
        self.assertNotEqual(info["shortrevision"], "")

    def test_revision_info(self) -> None:
        # Latest commit
        info = self.repo.get_revision_info(self.repo.last_revision)
        self.check_valid_info(info)

    def test_revision_info_rejects_git_option(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Plain Git specific validation")
        output = Path(self.tempdir) / "unexpected-git-output"
        with self.assertRaises(RepositoryError):
            self.repo.get_revision_info(f"--output={output}")
        self.assertFalse(output.exists())

    def test_compatibility_ignores_invalid_stored_revisions(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Plain Git specific validation")
        self.repo.component.local_revision = "--output=unexpected"
        self.repo.component.remote_revision = "invalid"
        self.assertEqual(
            list(self.repo.get_compatibility_revisions(self._remote_branch)),
            ["HEAD", self.repo.get_remote_branch_name(self._remote_branch)],
        )

    def test_needs_merge(self) -> None:
        self.assertFalse(self.repo.needs_merge())
        self.assertFalse(self.repo.needs_push())

    def test_needs_push(self) -> None:
        self.test_commit()
        self.assertTrue(self.repo.needs_push())

    def test_is_supported(self) -> None:
        self.assertTrue(self._class.is_supported())

    def test_get_version(self) -> None:
        self.assertNotEqual(self._class.get_version(), "")

    def test_commit(self, committer="Foo Bar") -> None:
        committer_email = f"{committer} <foo@example.com>"
        # Create test file
        Path(os.path.join(self.tempdir, "testfile")).write_bytes(b"TEST FILE\n")

        oldrev = self.repo.last_revision
        # Commit it
        with self.repo.lock:
            self.repo.commit(
                "Test commit",
                committer_email,
                timezone.now(),
                ["testfile", "nonexistingfile"],
            )
        # Check we have new revision
        self.assertNotEqual(oldrev, self.repo.last_revision)
        info = self.repo.get_revision_info(self.repo.last_revision)
        self.assertEqual(info["author"], committer_email)

        # Check file hash
        self.assertEqual(
            self.repo.get_object_hash("testfile"),
            "fafd745150eb1f20fc3719778942a96e2106d25b",
        )

        # Check no-op commit
        oldrev = self.repo.last_revision
        with self.repo.lock:
            self.repo.commit("test commit", committer_email)
        self.assertEqual(oldrev, self.repo.last_revision)

    def test_delete(self, committer="Foo Bar") -> None:
        self.test_commit(committer)
        committer_email = f"{committer} <foo@example.com>"

        # Delete the file created before
        oldrev = self.repo.last_revision
        os.unlink(os.path.join(self.tempdir, "testfile"))

        # Commit it
        with self.repo.lock:
            self.repo.commit(
                "Test remove commit",
                committer_email,
                timezone.now(),
                ["testfile"],
            )

        # Check we have new revision
        self.assertNotEqual(oldrev, self.repo.last_revision)
        info = self.repo.get_revision_info(self.repo.last_revision)
        self.assertEqual(info["author"], committer_email)

    def test_commit_unicode(self) -> None:
        self.test_commit("Zkouška Sirén")

    def test_remove(self) -> None:
        self.assertTrue(os.path.exists(os.path.join(self.tempdir, "po/cs.po")))
        with self.repo.lock:
            self.repo.remove(["po/cs.po"], "Remove Czech translation")
        self.assertFalse(os.path.exists(os.path.join(self.tempdir, "po/cs.po")))

    def test_object_hash(self) -> None:
        obj_hash = self.repo.get_object_hash("README.md")
        self.assertEqual(len(obj_hash), 40)

    def test_configure_remote(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote("pullurl", "pushurl", "branch")
            self.assertEqual(self.repo.get_config("remote.origin.url"), "pullurl")
            if self._sets_push:
                self.assertEqual(
                    self.repo.get_config("remote.origin.pushURL"), "pushurl"
                )
            # Test that we handle not set fetching
            self.repo.execute(
                ["config", "--unset", "remote.origin.fetch"],
                remote_op="none",
            )
            self.repo.configure_remote("pullurl", "pushurl", "branch")
            self.assertEqual(
                self.repo.get_config("remote.origin.fetch"),
                "+refs/heads/branch:refs/remotes/origin/branch",
            )
            self.repo.configure_remote("pullurl", "pushurl", "branch", fast=False)
            self.assertEqual(
                self.repo.get_config("remote.origin.fetch"),
                "+refs/heads/*:refs/remotes/origin/*",
            )

    def test_configure_remote_no_push(self) -> None:
        with self.repo.lock:
            if self._sets_push:
                self.repo.configure_remote("pullurl", "", "branch")
                with self.assertRaises(RepositoryError):
                    self.repo.get_config("remote.origin.pushURL")
                self.repo.configure_remote("pullurl", "push", "branch")
                self.assertEqual(self.repo.get_config("remote.origin.pushURL"), "push")

                # Inject blank value
                self.repo.config_update(('remote "origin"', "pushurl", ""))

                # Try to remove it
                self.repo.configure_remote("pullurl", None, "branch")

                with self.assertRaises(RepositoryError):
                    self.repo.get_config("remote.origin.pushURL")

    def test_configure_branch(self) -> None:
        # Existing branch
        with self.repo.lock:
            self.repo.configure_branch(
                self.repo.get_remote_branch(self.format_test_repo_url(self.tempdir))
            )

            with self.assertRaises(RepositoryError):
                self.repo.configure_branch("branch")

    def test_get_file(self) -> None:
        self.assertIn("msgid", self.repo.get_file("po/cs.po", self.repo.last_revision))

    def test_remote_branches(self) -> None:
        self.assertEqual(self._remote_branches, self.repo.list_remote_branches())

    def test_remote_branch(self) -> None:
        self.assertEqual(
            self._remote_branch,
            self.repo.get_remote_branch(self.format_test_repo_url(self.tempdir)),
        )

    def test_push_command_without_force_param(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Force push parameter applies to plain Git only")
        self.assertEqual(self.repo.get_push_command(), ["push"])

    def test_false_string_does_not_force_push(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Force push parameter applies to plain Git only")
        self.repo.component.vcs_params = {"git_force_push": "false"}
        self.assertEqual(self.repo.get_push_command(), ["push"])

    def test_push_command_with_force_param(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Force push parameter applies to plain Git only")
        self.repo.component.vcs_params = {"git_force_push": True}
        self.assertEqual(self.repo.get_push_command(), ["push", "--force"])

    def test_push_forces_with_param(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Force push parameter applies to plain Git only")
        self.repo.component.vcs_params = {"git_force_push": True}
        self.test_commit()
        with self.repo.lock, patch.object(self.repo, "execute") as mocked:
            self.repo.push("")
        self.assertIn("--force", mocked.call_args[0][0])

    def test_push_label_follows_force_param(self) -> None:
        if self._class is not GitRepository:
            self.skipTest("Force push parameter applies to plain Git only")
        component = self.repo.component
        self.assertNotIn("force", str(self._class.get_push_label(component)))
        component.vcs_params = {"git_force_push": True}
        self.assertIn("force push", str(self._class.get_push_label(component)))


class VCSGitForcePushTest(VCSGitTest):
    """The retired backend keeps force pushing regardless of parameters."""

    _class = GitForcePushRepository

    def test_always_forces(self) -> None:
        self.assertEqual(self.repo.get_push_command(), ["push", "--force"])
        self.repo.component.vcs_params = {"git_force_push": False}
        self.assertEqual(self.repo.get_push_command(), ["push", "--force"])


class VCSGitUpstreamTest(VCSGitTest):
    _repo_override: str = ""

    def setUp(self) -> None:
        self.enterContext(
            mock_dns(
                "api.bitbucket.org",
                "api.github.com",
                "api.selfhosted.com",
                "bitbucket.org",
                "dev.azure.com",
                "github.com",
                "gitlab.com",
                "pagure.io",
                "ssh.bitbucket.org",
                "try.gitea.io",
            )
        )
        super().setUp()
        # Set repo URL to match configured credentials
        if self._repo_override:
            self.repo.component.repo = self._repo_override

    def add_remote_commit(self, conflict=False, rename=False) -> None:
        # Use Git to create changed upstream repo
        backup = self._class
        self._class = GitRepository
        try:
            super().add_remote_commit(conflict, rename)
        finally:
            self._class = backup


@override_settings(
    GITEA_CREDENTIALS={"try.gitea.io": {"username": "test", "token": "token"}}
)
class VCSGiteaTest(VCSGitUpstreamTest):
    _class = GiteaFakeRepository
    _vcs = "git"
    _sets_push = False
    _repo_override = "https://try.gitea.io/WeblateOrg/test.git"

    def test_fork_remote_name_from_url_credentials(self) -> None:
        url = "https://--output=.:token@try.gitea.io/WeblateOrg/test.git"  # kingfisher:ignore
        for field in ("push", "repo"):
            with self.subTest(field=field):
                self.repo.component.repo = self._repo_override
                self.repo.component.push = ""
                setattr(self.repo.component, field, url)
                with self.assertRaisesRegex(
                    RepositoryError, "not a valid fork remote name"
                ):
                    self.repo.get_credentials()

    def test_fork_remote_name_from_configuration(self) -> None:
        with (
            override_settings(
                GITEA_CREDENTIALS={
                    "try.gitea.io": {"username": "--force", "token": "token"}
                }
            ),
            self.assertRaisesRegex(RepositoryError, "not a valid fork remote name"),
        ):
            self.repo.get_credentials()

    def test_fork_remote_name_must_be_valid_ref_component(self) -> None:
        self.repo.component.push = (
            "https://bad name:token@try.gitea.io/WeblateOrg/test.git"
        )
        with self.assertRaisesRegex(RepositoryError, "not a valid fork remote name"):
            self.repo.get_credentials()

    def test_fork_remote_name_accepts_valid_url_credentials(self) -> None:
        self.repo.component.push = (
            "https://alice:token@try.gitea.io/WeblateOrg/test.git"  # kingfisher:ignore
        )
        self.assertEqual(self.repo.get_credentials()["username"], "alice")

    @http_mock.activate
    def test_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_pull_request_response(
            {"url": "https://example.com/api/pulls/1", "html_url": url}, 201
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    @http_mock.activate
    def test_existing_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_pull_request_response(
            {"message": "pull request already exists for these targets"}, 409
        )
        http_mock.register(
            "GET",
            f"{credentials['url']}/pulls",
            json=[
                {
                    "head": {"ref": "weblate", "repo": {"full_name": "other/repo"}},
                    "base": {"ref": "main"},
                    "html_url": "https://wrong.example.com/",
                },
                {
                    "head": {
                        "ref": "weblate",
                        "repo": {"full_name": "WeblateOrg/test"},
                    },
                    "base": {"ref": "main"},
                    "html_url": url,
                },
            ],
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    def mock_responses(self, pr_response, pr_status=200) -> None:
        """
        Mock response helper function.

        This function will mock request responses for both fork and PRs
        """
        http_mock.register(
            "POST",
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks",
            json={
                "ssh_url": "git@gitea.io:test/test.git",
                "clone_url": "https://gitea.io/test/test.git",
            },
            match=[http_mock.header_matcher({"Content-Type": "application/json"})],
        )
        http_mock.register(
            "POST",
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/pulls",
            json=pr_response,
            status_code=pr_status,
            match=[http_mock.header_matcher({"Content-Type": "application/json"})],
        )

    def mock_pull_request_response(self, pr_response, pr_status=200) -> None:
        http_mock.register(
            "POST",
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/pulls",
            json=pr_response,
            status_code=pr_status,
            match=[http_mock.header_matcher({"Content-Type": "application/json"})],
        )

    def assert_pr_head(self, head: str) -> None:
        pr_calls = [
            call
            for call in http_mock.calls
            if call.request.url
            == "https://try.gitea.io/api/v1/repos/WeblateOrg/test/pulls"
        ]
        self.assertEqual(len(pr_calls), 1)
        request = json.loads(pr_calls[0].request.content or b"{}")
        self.assertEqual(request["head"], head)
        self.assertEqual(request["base"], self._remote_branch)

    def test_get_fork_push_url(self) -> None:
        credentials = self.repo.get_credentials()
        self.repo.configure_fork_remote(
            "git@gitea.io:test/test.git",
            "https://gitea.io/test/test.git",
            credentials,
        )

        self.assertEqual(
            self.repo.get_fork_push_url(credentials),
            "git@gitea.io:test/test.git",
        )

    def test_configure_fork_remote_log_hides_token(self) -> None:
        credentials = {**self.repo.get_credentials(), "push_scheme": "https"}
        with self.assertLogs("weblate.vcs", level="INFO") as captured_logs:
            self.repo.configure_fork_remote(
                "git@gitea.io:test/test.git",
                "https://gitea.io/test/test.git",
                credentials,
            )

        self.assertEqual(
            self.repo.get_fork_push_url(credentials),
            "https://test:token@gitea.io/test/test.git",  # kingfisher:ignore
        )
        logged = "\n".join(captured_logs.output)
        self.assertIn("https://gitea.io/test/test.git", logged)
        self.assertNotIn("token", logged)

    def test_fork_remote_marker_is_unversioned(self) -> None:
        credentials = self.repo.get_credentials()

        self.assertEqual(
            self.repo.get_fork_remote_marker(credentials),
            f"gitea:{credentials['url']}:{credentials['push_scheme']}",
        )

    def test_api_url_try_gitea(self) -> None:
        self.repo.component.repo = "https://try.gitea.io/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "http://try.gitea.io/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "http://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "git@try.gitea.io:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "https://try.gitea.io/WeblateOrg/test"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "https://try.gitea.io/WeblateOrg/test/"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "git@try.gitea.io:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "try.gitea.io:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "try.gitea.io:WeblateOrg/test.github.io"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test.github.io",
        )
        with override_settings(
            GITEA_CREDENTIALS={
                "try.gitea.io": {"username": "test", "token": "token", "scheme": "http"}
            }
        ):
            self.repo.component.repo = "git@try.gitea.io:WeblateOrg/test.git"
            self.assertEqual(
                self.repo.get_credentials()["url"],
                "http://try.gitea.io/api/v1/repos/WeblateOrg/test",
            )

        with override_settings(
            GITEA_CREDENTIALS={
                "try.gitea.io": {
                    "username": "test",
                    "token": "token",
                    "scheme": "https",
                }
            }
        ):
            self.repo.component.repo = "http://try.gitea.io/WeblateOrg/test/"
            self.assertEqual(
                self.repo.get_credentials()["url"],
                "https://try.gitea.io/api/v1/repos/WeblateOrg/test",
            )

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_responses(
            pr_response={"url": "https://try.gitea.io/WeblateOrg/test/pull/1"}
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_reconfigures_stale_fork_remote(self) -> None:
        self.repo.config_update(
            ('remote "test"', "pushurl", "git@github.com:test/test.git")
        )

        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            self.mock_responses(
                pr_response={"url": "https://try.gitea.io/WeblateOrg/test/pull/1"}
            )

            super().test_push("")

        http_mock.assert_call_count(
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks", 1
        )
        self.assertEqual(
            self.repo.get_config("remote.test.pushURL"), "git@gitea.io:test/test.git"
        )

    @http_mock.activate
    def test_push_with_existing_fork_configures_fork_remote(self) -> None:
        http_mock.register(
            "POST",
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks",
            json={"message": "repository is already forked by user"},
            status_code=409,
            match=[http_mock.header_matcher({"Content-Type": "application/json"})],
        )
        http_mock.register(
            "GET",
            "https://try.gitea.io/api/v1/repos/test/test",
            json={
                "fork": True,
                "parent": {"full_name": "weblateorg/TEST"},
                "ssh_url": "git@gitea.io:test/test.git",
                "clone_url": "https://gitea.io/test/test.git",
            },
        )
        self.mock_pull_request_response(
            pr_response={"url": "https://try.gitea.io/WeblateOrg/test/pull/1"}
        )

        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            super().test_push("")

        mocked_push.assert_called_once_with(
            self.repo.get_credentials(), self._remote_branch, "weblate-test-test"
        )
        http_mock.assert_call_count(
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks", 1
        )
        http_mock.assert_call_count("https://try.gitea.io/api/v1/repos/test/test", 1)
        self.assertEqual(
            self.repo.get_config("remote.test.pushURL"), "git@gitea.io:test/test.git"
        )

    @http_mock.activate
    def test_push_with_same_name_non_fork_rejected(self) -> None:
        http_mock.register(
            "POST",
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks",
            json={"message": "repository is already forked by user"},
            status_code=409,
            match=[http_mock.header_matcher({"Content-Type": "application/json"})],
        )
        http_mock.register(
            "GET",
            "https://try.gitea.io/api/v1/repos/test/test",
            json={
                "fork": False,
                "ssh_url": "git@gitea.io:test/test.git",
                "clone_url": "https://gitea.io/test/test.git",
            },
        )

        with (
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push,
            self.assertRaisesMessage(
                RepositoryError,
                "Existing repository test/test is not a fork of WeblateOrg/test.",
            ),
        ):
            super().test_push("")

        mocked_push.assert_not_called()
        http_mock.assert_call_count(
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks", 1
        )
        http_mock.assert_call_count("https://try.gitea.io/api/v1/repos/test/test", 1)
        http_mock.assert_call_count(
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/pulls", 0
        )

    @http_mock.activate
    def test_empty_push_url_with_push_branch_uses_upstream_branch(self) -> None:
        self.repo.component.push = ""
        self.repo.component.push_branch = "upstream-branch"
        self.mock_responses(
            pr_response={"url": "https://try.gitea.io/WeblateOrg/test/pull/1"}
        )

        super().test_push(self.repo.component.push_branch)

        http_mock.assert_call_count(
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks", 0
        )
        self.assert_pr_head("upstream-branch")

    @http_mock.activate
    def test_push_url_with_push_branch_uses_upstream_branch(self) -> None:
        self.repo.component.push = "https://try.gitea.io/WeblateOrg/test.git"
        self.repo.component.push_branch = "upstream-branch"
        self.mock_responses(
            pr_response={"url": "https://try.gitea.io/WeblateOrg/test/pull/1"}
        )

        super().test_push(self.repo.component.push_branch)

        http_mock.assert_call_count(
            "https://try.gitea.io/api/v1/repos/WeblateOrg/test/forks", 0
        )
        self.assert_pr_head("upstream-branch")

    @http_mock.activate
    def test_pull_request_error(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock PR to return error
        self.mock_responses(pr_status=422, pr_response={"message": "Some error"})

        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_pull_request_exists(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Check that it doesn't raise error when pull request already exists
        self.mock_responses(
            pr_status=422,
            pr_response={"message": "pull request already exists for these targets"},
        )

        super().test_push(branch)
        mock_push_to_fork.stop()


@override_settings(
    AZURE_DEVOPS_CREDENTIALS={
        "dev.azure.com": {
            "username": "test",
            "token": "token",
            "organization": "organization",
        },
        "summanv.visualstudio.com": {
            "username": "test",
            "token": "token",
            "organization": "organization",
        },
    }
)
class VCSAzureDevOpsTest(VCSGitUpstreamTest):
    _class = AzureDevOpsFakeRepository
    _vcs = "git"
    _sets_push = False
    _mock_push_to_fork = None
    _repo_override = "https://dev.azure.com/organization/WeblateOrg/test.git"

    @http_mock.activate
    def test_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_responses(
            {
                "url": "https://example.com/api/pulls/1",
                "_links": {"web": {"href": url}},
            },
            201,
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    @http_mock.activate
    def test_existing_pull_request_returns_browser_url(self) -> None:
        credentials = self.repo.get_credentials()
        self.mock_responses({"message": "TF401179"}, 409)
        http_mock.register(
            "GET",
            f"{credentials['url']}/pullrequests",
            json={
                "value": [
                    {
                        "repository": {"webUrl": "https://example.com/team/repo"},
                        "pullRequestId": 1,
                    }
                ]
            },
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            "https://example.com/team/repo/pullrequest/1",
        )

    def setUp(self) -> None:
        super().setUp()
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        self._mock_push_to_fork = mock_push_to_fork_patcher.start()
        self._mock_push_to_fork.return_value = ""

    def tearDown(self) -> None:
        if self._mock_push_to_fork is not None:
            self._mock_push_to_fork.stop()
        super().tearDown()

    def mock_responses(self, pr_response, pr_status=200) -> None:
        """
        Mock response helper function.

        This function will mock request responses for PRs
        """
        http_mock.register(
            "POST",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullrequests",
            json=pr_response,
            status_code=pr_status,
        )
        http_mock.register(
            "POST",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories",
            json={
                "sshUrl": "git@ssh.dev.azure.com:v3/organization/WeblateOrg/test",
                "remoteUrl": "https://dev.azure.com/v3/organization/WeblateOrg/test.git",
            },
        )
        http_mock.register(
            "GET",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
            json={"id": "repo-id", "project": {"id": "org-id"}},
        )
        http_mock.register(
            "GET",
            "https://dev.azure.com/organization/_apis/projects/WeblateOrg",
            json={"id": "proj-id"},
        )
        http_mock.register(
            "POST",
            "https://dev.azure.com/organization/_apis/Contribution/HierarchyQuery?api-version=5.0-preview.1",
            json={
                "dataProviders": {
                    "ms.vss-features.my-organizations-data-provider": {
                        "organizations": [{"id": "org-id"}]
                    }
                }
            },
        )
        http_mock.register(
            "GET",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/forks/org-id",
            json={"value": []},
        )

    def test_api_url_devops_com(self) -> None:
        # https with .git
        self.repo.component.repo = (
            "https://WeblateOrg@dev.azure.com/organization/WeblateOrg/_git/test.git"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # http with .git
        self.repo.component.repo = (
            "http://WeblateOrg@dev.azure.com/organization/WeblateOrg/_git/test.git"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "http://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # https with without .git
        self.repo.component.repo = (
            "https://WeblateOrg@dev.azure.com/organization/WeblateOrg/_git/test"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # https with without .git
        self.repo.component.repo = (
            "http://WeblateOrg@dev.azure.com/organization/WeblateOrg/_git/test"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "http://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # https with trailing slash
        self.repo.component.repo = (
            "https://WeblateOrg@dev.azure.com/organization/WeblateOrg/_git/test/"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # http with trailing slash
        self.repo.component.repo = (
            "http://WeblateOrg@dev.azure.com/organization/WeblateOrg/_git/test"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "http://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # ssh with username
        self.repo.component.repo = (
            "git@ssh.dev.azure.com:v3/organization/WeblateOrg/test"
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )
        # ssh without username
        self.repo.component.repo = "ssh.dev.azure.com:v3/organization/WeblateOrg/test"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
        )

    def test_api_url_visualstudio_com(self) -> None:
        # HTTPS with PAT
        self.repo.component.repo = "https://username:PAT@summanv.visualstudio.com/Lancelot/_git/GoSuite"  # kingfisher:ignore
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://summanv.visualstudio.com/Lancelot/_apis/git/repositories/GoSuite",
        )

    @http_mock.activate
    def test_pull_request_error(self, branch: str = "") -> None:
        # Mock PR to return error
        self.mock_responses(pr_status=403, pr_response={"message": "Some error"})

        with self.assertRaises(RepositoryError):
            super().test_push(branch)

    @http_mock.activate
    def test_pull_request_exists(self, branch: str = "") -> None:
        # Check that it doesn't raise error when pull request already exists
        self.mock_responses(
            pr_status=409,
            pr_response={
                "message": "TF401179: An active pull request for the source and target branch already exists."
            },
        )

        super().test_push(branch)

    @override_settings(
        AZURE_DEVOPS_CREDENTIALS={
            "dev.azure.com": {
                "username": "test",
                "token": "token",
                "organization": "organization",
                "workItemIds": [1111, 2222],
            }
        }
    )
    @http_mock.activate
    def test_pull_request_work_item_refs(self, branch: str = "") -> None:
        # Mock PR to return success
        response = {"url": "https://example.com"}
        self.mock_responses(response)
        http_mock.unregister(
            "POST",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullrequests",
        )
        http_mock.register(
            "POST",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullrequests",
            match=[
                http_mock.json_params_matcher(
                    {"workItemRefs": [{"id": "1111"}, {"id": "2222"}]},
                    strict_match=False,
                )
            ],
            json=response,
            status_code=201,
        )

        super().test_push(branch)

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        self.mock_responses(
            pr_response={
                "url": "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullRequests/1"
            }
        )
        super().test_push(branch)

    @http_mock.activate
    def test_fork_repository_already_exists(self, branch: str = "") -> None:
        # Mock PR to return success
        repositories_url = (
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories"
        )
        http_mock.register(
            "POST",
            repositories_url,
            json={
                "message": "TF400948: A Git repository with the name already exists."
            },
            status_code=409,
        )
        self.mock_responses({"url": f"{repositories_url}/test/pullRequests/1"})

        super().test_push(branch)

        http_mock.assert_call_count(repositories_url, 2)

    @http_mock.activate
    def test_push_where_finds_existing_fork(self, branch: str = "") -> None:
        repositories_url = (
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories"
        )
        self.mock_responses(
            pr_response={"url": f"{repositories_url}/test/pullRequests/1"}
        )

        fork_url = f"{repositories_url}/test/forks/org-id"

        http_mock.replace(
            "GET",
            fork_url,
            json={
                "value": [
                    {
                        "project": {"name": "test"},
                        "sshUrl": "git@ssh.dev.azure.com:v3/organization/WeblateOrg/test",
                        "remoteUrl": "https://dev.azure.com/organization/WeblateOrg/test.git",
                    }
                ]
            },
        )

        super().test_push(branch)

        http_mock.assert_call_count(repositories_url, 0)

    @http_mock.activate
    def test_push_when_remote_fork_is_deleted(self, branch: str = "") -> None:
        self.mock_responses(
            pr_response={
                "url": "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullRequests/1"
            }
        )

        with self.repo.lock:
            self.repo.execute(
                [
                    "remote",
                    "add",
                    "test",
                    "git@ssh.this.does.not.exist:v3/org/proj/repo",
                ],
                remote_op="none",
            )

        http_mock.register(
            "POST",
            "https://this.does.not.exist/org/proj/_apis/git/repositories/repo",
            json={"message": "Not found"},
            status_code=404,
        )

        super().test_push(branch)

    @http_mock.activate
    def test_fork_parent_repo_not_found(self, branch: str = "") -> None:
        self.mock_responses(pr_response={})

        http_mock.replace(
            "GET",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test",
            json={"message": "Not found"},
        )

        with self.assertRaises(RepositoryError):
            super().test_push(branch)

    @http_mock.activate
    def test_creating_fork_fails(self, branch: str = "") -> None:
        self.mock_responses(pr_response={})

        http_mock.replace(
            "POST",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories",
            json={"message": "Some error"},
        )

        with self.assertRaises(RepositoryError):
            super().test_push(branch)

    @http_mock.activate
    def test_getting_organization_id_fails(self, branch: str = "") -> None:
        self.mock_responses(
            pr_response={
                "url": "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullRequests/1"
            }
        )

        http_mock.replace(
            "POST",
            "https://dev.azure.com/organization/_apis/Contribution/HierarchyQuery?api-version=5.0-preview.1",
            json={"message": "Some error"},
        )

        with self.assertRaises(RepositoryError):
            super().test_push(branch)

    @http_mock.activate
    def test_getting_existing_forks_fails(self, branch: str = "") -> None:
        self.mock_responses(
            pr_response={
                "url": "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/pullRequests/1"
            }
        )

        http_mock.replace(
            "GET",
            "https://dev.azure.com/organization/WeblateOrg/_apis/git/repositories/test/forks/org-id",
            json={"message": "Some error"},
            status_code=418,
        )

        with self.assertRaises(RepositoryError):
            super().test_push(branch)

    @http_mock.activate
    def test_fails_when_token_is_considered_invalid(self, branch: str = "") -> None:
        http_mock.register(
            method="GET",
            url=re.compile(r".*"),
            text="<html><head>Sign in please</head><body></body></html>",
            status_code=203,
        )

        with self.assertRaises(RepositoryError) as cm:
            super().test_push(branch)

        self.assertEqual("Invalid token", cm.exception.get_message())


@override_settings(
    GITHUB_CREDENTIALS={"api.github.com": {"username": "test", "token": "token"}}
)
class VCSGitHubTest(VCSGitUpstreamTest):
    _class = GithubFakeRepository
    _vcs = "git"
    _sets_push = False
    _repo_override = "https://github.com/WeblateOrg/test.git"

    def test_merge_commit_message_uses_real_refs(self) -> None:
        self.test_merge_remote_no_ff()
        with self.repo.lock:
            message = self.repo.execute(
                ["log", "-1", "--format=%s"], remote_op="none"
            ).strip()
        self.assertEqual(
            message,
            f"Merge remote-tracking branch '{self.repo.get_remote_branch_name()}'"
            f" into {self.repo.get_local_branch_name()}",
        )

    def mock_responses(
        self,
        pr_response: dict | None = None,
        pr_status: int = 200,
        pr_body: str | None = None,
        pr_content_type: str | None = None,
        pull_request_creation_policy: str = "all",
    ) -> None:
        """
        Mock response helper function.

        This function will mock request responses for both fork and PRs
        """
        http_mock.register(
            "POST",
            "https://api.github.com/repos/WeblateOrg/test/forks",
            json={
                "ssh_url": "git@github.com:test/test.git",
                "clone_url": "https://github.com/test/test.git",
                "url": "https://api.github.com/repos/test/test",
            },
        )
        http_mock.register(
            "PUT",
            "https://api.github.com/repos/test/test/actions/permissions",
            status_code=204,
        )
        http_mock.register(
            "GET",
            "https://api.github.com/repos/WeblateOrg/test",
            json={
                "pull_request_creation_policy": pull_request_creation_policy,
            },
        )
        http_mock.register("GET", "https://api.github.com/user", json={"login": "test"})
        if pr_body is None:
            http_mock.register(
                "POST",
                "https://api.github.com/repos/WeblateOrg/test/pulls",
                status_code=pr_status,
                json=pr_response or {},
            )
        else:
            headers = (
                {"Content-Type": pr_content_type}
                if pr_content_type is not None
                else None
            )
            http_mock.register(
                "POST",
                "https://api.github.com/repos/WeblateOrg/test/pulls",
                status_code=pr_status,
                text=pr_body,
                headers=headers,
            )

    def test_api_url_github_com(self) -> None:
        self.repo.component.repo = "https://github.com/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://api.github.com/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "http://github.com/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "http://api.github.com/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "https://github.com/WeblateOrg/test"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://api.github.com/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "https://github.com/WeblateOrg/test/"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://api.github.com/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "git@github.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://api.github.com/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "github.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://api.github.com/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "github.com:WeblateOrg/test.github.io"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://api.github.com/repos/WeblateOrg/test.github.io",
        )

    @override_settings(
        GITHUB_CREDENTIALS={
            "self-hosted-ghes.com": {
                "username": "test",
                "token": "token",
            }
        }
    )
    def test_api_url_ghes(self) -> None:
        self.repo.component.repo = "https://self-hosted-ghes.com/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://self-hosted-ghes.com/api/v3/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "https://self-hosted-ghes.com/WeblateOrg/test"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://self-hosted-ghes.com/api/v3/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "https://self-hosted-ghes.com/WeblateOrg/test/"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://self-hosted-ghes.com/api/v3/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "git@self-hosted-ghes.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://self-hosted-ghes.com/api/v3/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "self-hosted-ghes.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://self-hosted-ghes.com/api/v3/repos/WeblateOrg/test",
        )
        self.repo.component.repo = "self-hosted-ghes.com:WeblateOrg/test.github.io"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://self-hosted-ghes.com/api/v3/repos/WeblateOrg/test.github.io",
        )

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_responses(
            pr_response={"url": "https://github.com/WeblateOrg/test/pull/1"}
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_returns_pull_request_url(self) -> None:
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            html_url = "https://github.com/WeblateOrg/test/pull/1"
            self.mock_responses(
                pr_response={
                    "url": "https://api.github.com/repos/WeblateOrg/test/pulls/1",
                    "html_url": html_url,
                }
            )
            with self.repo.lock:
                self.assertEqual(self.repo.push(""), html_url)

        http_mock.assert_call_count("https://api.github.com/user", 0)
        http_mock.assert_call_count("https://api.github.com/repos/WeblateOrg/test", 0)

    @http_mock.activate
    def test_push_returns_existing_pull_request_url(self) -> None:
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            html_url = "https://github.com/WeblateOrg/test/pull/7"
            self.mock_responses(
                pr_status=422,
                pr_response={
                    "message": "Validation Failed",
                    "errors": [
                        {"message": "A pull request already exists for test:branch."}
                    ],
                },
            )
            http_mock.register(
                "GET",
                "https://api.github.com/repos/WeblateOrg/test/pulls",
                json=[{"html_url": html_url}],
            )
            with self.repo.lock:
                self.assertEqual(self.repo.push(""), html_url)

    @http_mock.activate
    def test_pull_request_error(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock PR to return error
        self.mock_responses(pr_status=422, pr_response={"message": "Some error"})

        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_pull_request_empty_server_error(self) -> None:
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            self.mock_responses(pr_status=500, pr_body="")

            with self.assertRaises(RepositoryError) as error:
                super().test_push("")

        message = error.exception.get_message()
        self.assertIn(
            "GitHub API request failed while creating a pull request", message
        )
        self.assertIn("500 Internal Server Error", message)
        self.assertIn("Please retry later.", message)
        self.assertNotIn("JSONDecodeError", message)

    @http_mock.activate
    def test_pull_request_html_server_error(self) -> None:
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            self.mock_responses(
                pr_status=502,
                pr_body="<html><body>Bad gateway</body></html>",
                pr_content_type="text/html",
            )

            with self.assertRaises(RepositoryError) as error:
                super().test_push("")

        message = error.exception.get_message()
        self.assertIn(
            "GitHub API request failed while creating a pull request", message
        )
        self.assertIn("502 Bad Gateway", message)
        self.assertIn("Please retry later.", message)
        self.assertNotIn("<html>", message)

    @http_mock.activate
    def test_pull_request_client_errors_do_not_suggest_retry(self) -> None:
        for status in (401, 403, 404, 422):
            with self.subTest(status=status):
                http_mock.reset()
                with patch(
                    "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
                ) as mocked_push:
                    mocked_push.return_value = ""
                    self.mock_responses(
                        pr_status=status,
                        pr_response={"message": "Some error"},
                    )

                    with self.assertRaises(RepositoryError) as error:
                        super().test_push("")

                message = error.exception.get_message()
                self.assertIn(
                    "GitHub API request failed while creating a pull request", message
                )
                self.assertIn(str(status), message)
                self.assertIn("Some error", message)
                self.assertNotIn("Please retry later.", message)
                self.assertEqual(
                    error.exception.diagnoses,
                    [
                        {
                            "code": "github_pull_request_access_unexplained",
                            "params": {"github_app": "no"},
                        }
                    ]
                    if status == 404
                    else [],
                )
                http_mock.assert_call_count(
                    "https://api.github.com/user", 1 if status == 404 else 0
                )

    @http_mock.activate
    def test_pull_request_html_not_found_diagnosed(self) -> None:
        self.mock_responses(
            pr_status=404, pr_body="<html>Not Found</html>", pr_content_type="text/html"
        )
        with (
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork"),
            self.assertRaises(RepositoryError) as error,
        ):
            super().test_push("")
        self.assertIn("404 Not Found", error.exception.get_message())
        self.assertEqual(
            error.exception.diagnoses,
            [
                {
                    "code": "github_pull_request_access_unexplained",
                    "params": {"github_app": "no"},
                }
            ],
        )
        http_mock.assert_call_count("https://api.github.com/user", 1)

    @http_mock.activate
    def test_pull_request_creation_restricted(self) -> None:
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            self.mock_responses(
                pr_status=404,
                pr_response={"message": "Not Found"},
                pull_request_creation_policy="collaborators_only",
            )

            with self.assertRaises(RepositoryError) as error:
                super().test_push("")

        message = error.exception.get_message()
        self.assertIn("404 Not Found", message)
        self.assertEqual(
            error.exception.diagnoses,
            [
                {
                    "code": "github_pull_request_creation_restricted",
                    "params": {"username": "test"},
                }
            ],
        )
        http_mock.assert_call_count("https://api.github.com/repos/WeblateOrg/test", 1)

    @http_mock.activate
    def test_pull_request_creation_policy_not_queried_for_other_errors(self) -> None:
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            self.mock_responses(
                pr_status=403,
                pr_response={"message": "Forbidden"},
                pull_request_creation_policy="collaborators_only",
            )

            with self.assertRaises(RepositoryError) as error:
                super().test_push("")

        self.assertEqual(error.exception.diagnoses, [])
        http_mock.assert_call_count("https://api.github.com/repos/WeblateOrg/test", 0)

    def test_pull_request_creation_policy_lookup_failure(self) -> None:
        repository = SimpleNamespace(
            request=MagicMock(side_effect=RepositoryError(0, "API failed"))
        )

        diagnoses = GithubRepository.get_pull_request_failure_diagnoses(
            repository,  # type: ignore[arg-type]
            {"url": "https://api.github.com/repos/WeblateOrg/test"},
            SimpleNamespace(status_code=404),  # type: ignore[arg-type]
        )

        self.assertEqual(
            diagnoses,
            [
                {
                    "code": "github_pull_request_access_unexplained",
                    "params": {"github_app": "no"},
                }
            ],
        )

    def test_pull_request_account_diagnoses(self) -> None:
        credentials = self.repo.get_credentials()
        fallback = {
            "code": "github_pull_request_access_unexplained",
            "params": {"github_app": "no"},
        }
        for data, status, remote, expected in (
            ({"login": "TEST"}, 200, "test", [fallback]),
            (
                {"login": "other"},
                200,
                "test",
                [
                    {
                        "code": "github_pull_request_account_mismatch",
                        "params": {"username": "test", "authenticated_user": "other"},
                    },
                    fallback,
                ],
            ),
            ({"login": "other"}, 200, "origin", [fallback]),
            ({}, 401, "test", [{"code": "github_api_credentials_rejected"}]),
            ({}, 403, "test", [fallback]),
            ([], 200, "test", [fallback]),
            ({"login": 123}, 200, "test", [fallback]),
        ):
            with (
                self.subTest(data=data, status=status, remote=remote),
                patch.object(
                    self.repo,
                    "request",
                    side_effect=[
                        (
                            {"pull_request_creation_policy": "all"},
                            httpx2.Response(200),
                            "",
                        ),
                        (data, httpx2.Response(status), ""),
                    ],
                ) as request,
            ):
                self.assertEqual(
                    self.repo.get_pull_request_failure_diagnoses(
                        credentials, httpx2.Response(404), remote
                    ),
                    expected,
                )
                self.assertEqual(
                    request.call_args.args,
                    ("get", credentials, "https://api.github.com/user"),
                )

    def test_pull_request_diagnostic_lookup_errors(self) -> None:
        credentials = self.repo.get_credentials()
        credentials["url"] = "https://enterprise.example/api/v3/repos/owner/repo"
        with patch.object(
            self.repo,
            "request",
            side_effect=[
                ([], httpx2.Response(200), ""),
                RepositoryError(0, "lookup failed"),
            ],
        ) as request:
            diagnoses = self.repo.get_pull_request_failure_diagnoses(
                credentials, httpx2.Response(404), "test"
            )
        self.assertEqual(diagnoses[0]["code"], "github_pull_request_access_unexplained")
        self.assertEqual(
            request.call_args.args[2], "https://enterprise.example/api/v3/user"
        )

    def test_pull_request_app_diagnosis_skips_user(self) -> None:
        credentials = self.repo.get_credentials()
        credentials["github_app"] = True
        with patch.object(
            self.repo, "request", return_value=({}, httpx2.Response(200), "")
        ) as request:
            self.assertEqual(
                self.repo.get_pull_request_failure_diagnoses(
                    credentials, httpx2.Response(404)
                ),
                [
                    {
                        "code": "github_pull_request_access_unexplained",
                        "params": {"github_app": "yes"},
                    }
                ],
            )
        request.assert_called_once()

    def test_pull_request_account_breadcrumb_omits_profile(self) -> None:
        response = httpx2.Response(
            200,
            json={"login": "test", "email": "private@example.com"},
            request=httpx2.Request("GET", "https://enterprise.example/api/v3/user"),
        )
        with patch.object(GithubRepository, "add_breadcrumb") as breadcrumb:
            GithubRepository.add_response_breadcrumb(response)
        breadcrumb.assert_called_once_with("http.response", status_code=200)

    def test_pull_request_failure_support_details(self) -> None:
        credentials = self.repo.get_credentials()
        response = httpx2.Response(
            404,
            headers={
                "X-GitHub-Request-Id": "request-id",
                "X-Accepted-GitHub-Permissions": "pull_requests=write",
                "Authorization": "secret",
            },
        )
        with (
            patch.object(
                self.repo, "get_pull_request_failure_diagnoses", return_value=[]
            ),
            patch.object(self.repo, "add_breadcrumb") as breadcrumb,
            patch.object(self.repo, "log") as log,
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.failed_github_pull_request(
                credentials,
                "test",
                "test:branch",
                "master",
                "Not Found",
                credentials["url"] + "/pulls",
                response,
                {"message": "Not Found"},
            )
        self.assertIn("404 Not Found", error.exception.get_message())
        self.assertEqual(
            breadcrumb.call_args.kwargs["headers"],
            {
                "X-GitHub-Request-Id": "request-id",
                "X-Accepted-GitHub-Permissions": "pull_requests=write",
            },
        )
        self.assertNotIn("secret", str(log.call_args_list))

    def test_pull_request_creation_restricted_for_github_app(self) -> None:
        credentials = self.repo.get_credentials()
        credentials["github_app"] = True
        credentials["username"] = "x-access-token"
        with patch.object(
            self.repo,
            "request",
            return_value=(
                {"pull_request_creation_policy": "collaborators_only"},
                SimpleNamespace(is_success=True),
                "",
            ),
        ):
            diagnoses = self.repo.get_pull_request_failure_diagnoses(
                credentials,
                SimpleNamespace(status_code=404),  # type: ignore[arg-type]
            )

        self.assertEqual(
            diagnoses,
            [{"code": "github_pull_request_creation_restricted"}],
        )

    @http_mock.activate
    def test_pull_request_exists(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Check that it doesn't raise error when pull request already exists
        self.mock_responses(
            pr_status=422,
            pr_response={"errors": [{"message": "A pull request already exists"}]},
        )
        http_mock.register(
            "GET",
            "https://api.github.com/repos/WeblateOrg/test/pulls",
            json=[{"html_url": "https://github.com/WeblateOrg/test/pull/1"}],
        )

        super().test_push(branch)
        mock_push_to_fork.stop()

    def test_merge_message(self) -> None:
        repo = self.repo
        component = repo.component
        component.inherit_pull_message = False
        component.pull_message = "Test message\n\nBody"
        self.assertEqual(repo.get_merge_message(), ("Test message", "Body"))
        component.pull_message = "Test message\r\n\r\nBody"
        self.assertEqual(repo.get_merge_message(), ("Test message", "Body"))
        component.pull_message = "Test message"
        self.assertEqual(repo.get_merge_message(), ("Test message", ""))
        component.pull_message = "\nTest message\n\n\nBody"
        self.assertEqual(repo.get_merge_message(), ("Test message", "Body"))

    GRAPHQL_URL = "https://api.github.com/graphql"
    MERGE_URL = "https://api.github.com/repos/WeblateOrg/test/pulls/1/merge"
    LABELS_URL = "https://api.github.com/repos/WeblateOrg/test/issues/1/labels"
    ASSIGNEES_URL = "https://api.github.com/repos/WeblateOrg/test/issues/1/assignees"

    def get_calls(self, url: str) -> list:
        return [
            call for call in http_mock.calls if str(call.request.url).startswith(url)
        ]

    def mock_automerge_response(self, data: dict, status: int = 200) -> None:
        http_mock.register("POST", self.GRAPHQL_URL, json=data, status_code=status)

    PULLS_URL = "https://api.github.com/repos/WeblateOrg/test/pulls"
    PULL_REQUEST: ClassVar[dict] = {
        "url": "https://github.com/WeblateOrg/test/pull/1",
        "number": 1,
        "labels": [],
        "assignees": [],
    }

    def push_with_customization(
        self, acting_user: str | None = None, existing: dict | None = None, **params
    ) -> tuple[MagicMock, MagicMock]:
        """Push with pull request customization, returning the alert handlers."""
        if existing is None:
            self.mock_responses(pr_response=self.PULL_REQUEST)
        else:
            self.mock_responses(
                pr_status=422,
                pr_response={"errors": [{"message": "A pull request already exists"}]},
            )
            http_mock.register(
                "GET",
                self.PULLS_URL,
                json=[{**self.PULL_REQUEST, "base": {"ref": "main"}, **existing}],
            )
        self.repo.component.vcs_params = params
        with (
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""),
            patch.object(
                self.repo, "get_acting_user_github_login", return_value=acting_user
            ),
            patch.object(
                self.repo.component, "handle_pull_request_update_failure"
            ) as handle_failure,
            patch.object(
                self.repo.component, "handle_pull_request_update_success"
            ) as handle_success,
        ):
            super().test_push("")
        return handle_failure, handle_success

    def get_payload(self, url: str) -> dict:
        calls = self.get_calls(url)
        self.assertEqual(len(calls), 1)
        return json.loads(calls[0].request.content)

    @http_mock.activate
    def test_pull_request_labels_and_assignees(self) -> None:
        http_mock.register("POST", self.LABELS_URL, json=[])
        http_mock.register(
            "POST",
            self.ASSIGNEES_URL,
            json={"assignees": [{"login": "Maintainer"}, {"login": "translator"}]},
            status_code=201,
        )

        handle_failure, handle_success = self.push_with_customization(
            acting_user="translator",
            merge_request_assignee="maintainer",
            merge_request_assign_acting_user=True,
            merge_request_labels="translations, documentation",
        )

        self.assertEqual(
            self.get_payload(self.LABELS_URL),
            {"labels": ["translations", "documentation"]},
        )
        self.assertEqual(
            self.get_payload(self.ASSIGNEES_URL),
            {"assignees": ["maintainer", "translator"]},
        )
        handle_failure.assert_not_called()
        handle_success.assert_called_once()

    @http_mock.activate
    def test_pull_request_ignored_assignee_is_reported(self) -> None:
        http_mock.register(
            "POST",
            self.ASSIGNEES_URL,
            json={"assignees": [{"login": "translator"}]},
            status_code=201,
        )

        handle_failure, handle_success = self.push_with_customization(
            merge_request_assignee="maintainer"
        )

        handle_failure.assert_called_once_with(
            {
                "code": "pull_request_assignees_ignored",
                "retcode": 0,
                "params": {"assignees": "maintainer"},
            }
        )
        handle_success.assert_not_called()

    @http_mock.activate
    def test_pull_request_ignored_acting_user_is_reported(self) -> None:
        http_mock.register(
            "POST",
            self.ASSIGNEES_URL,
            json={"assignees": [{"login": "maintainer"}]},
            status_code=201,
        )

        handle_failure, handle_success = self.push_with_customization(
            acting_user="translator",
            merge_request_assignee="maintainer",
            merge_request_assign_acting_user=True,
        )

        handle_failure.assert_called_once_with(
            {
                "code": "pull_request_assignees_ignored",
                "retcode": 0,
                "params": {"assignees": "translator"},
            }
        )
        handle_success.assert_not_called()

    @http_mock.activate
    def test_pull_request_customization_applied_to_existing_request(self) -> None:
        http_mock.register("POST", self.LABELS_URL, json=[])

        self.push_with_customization(existing={}, merge_request_labels="translations")

        self.assertEqual(
            self.get_payload(self.LABELS_URL), {"labels": ["translations"]}
        )

    @http_mock.activate
    def test_pull_request_existing_customization_skips_present_values(self) -> None:
        handle_failure, handle_success = self.push_with_customization(
            acting_user="translator",
            existing={
                "labels": [{"name": "Translations"}],
                "assignees": [{"login": "maintainer"}],
            },
            merge_request_labels="translations",
            merge_request_assignee="maintainer",
            merge_request_assign_acting_user=True,
        )

        # Nothing is missing and the pushing user is not assigned to an open
        # pull request
        self.assertEqual(self.get_calls(self.LABELS_URL), [])
        self.assertEqual(self.get_calls(self.ASSIGNEES_URL), [])
        handle_failure.assert_not_called()
        handle_success.assert_called_once()

    @http_mock.activate
    def test_pull_request_customization_error_does_not_fail_push(self) -> None:
        http_mock.register(
            "POST",
            self.LABELS_URL,
            status_code=403,
            json={"message": "Resource not accessible by integration"},
        )
        http_mock.register(
            "POST", self.ASSIGNEES_URL, json={"assignees": []}, status_code=201
        )

        handle_failure, _handle_success = self.push_with_customization(
            merge_request_labels="translations", merge_request_assignee="maintainer"
        )

        # The first failure is reported, the assignees are still applied
        handle_failure.assert_called_once()
        stored_error = handle_failure.call_args[0][0]
        self.assertEqual(stored_error["code"], "pull_request_update_failed_with_error")
        self.assertEqual(
            stored_error["params"]["error"], "Resource not accessible by integration"
        )
        self.assertEqual(len(self.get_calls(self.ASSIGNEES_URL)), 1)

    @http_mock.activate
    def test_pull_request_customization_lookup_error_is_reported(self) -> None:
        self.mock_responses(
            pr_status=422,
            pr_response={"errors": [{"message": "A pull request already exists"}]},
        )
        http_mock.register(
            "GET", self.PULLS_URL, status_code=403, json={"message": "Forbidden"}
        )
        self.repo.component.vcs_params = {"merge_request_labels": "translations"}

        with (
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""),
            patch.object(
                self.repo.component, "handle_pull_request_update_failure"
            ) as handle_failure,
        ):
            super().test_push("")

        handle_failure.assert_called_once()
        stored_error = handle_failure.call_args[0][0]
        self.assertEqual(stored_error["code"], "pull_request_update_failed_with_error")
        self.assertEqual(stored_error["params"]["error"], "Forbidden")

    def push_with_automerge(self, branch: str = "", **vcs_params) -> None:
        self.repo.component.vcs_params = {
            "merge_request_automerge": True,
            **vcs_params,
        }
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            super().test_push(branch)

    @http_mock.activate
    def test_automerge_enabled(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        self.mock_automerge_response({"data": {"enablePullRequestAutoMerge": {}}})

        self.push_with_automerge()

        graphql_calls = self.get_calls(self.GRAPHQL_URL)
        self.assertEqual(len(graphql_calls), 1)
        payload = json.loads(graphql_calls[0].request.content or b"{}")
        self.assertEqual(payload["variables"]["pullRequestId"], "PR_node")
        self.assertEqual(payload["variables"]["mergeMethod"], "MERGE")
        self.assertEqual(self.get_calls(self.MERGE_URL), [])

    @http_mock.activate
    def test_automerge_merge_method(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        self.mock_automerge_response({"data": {"enablePullRequestAutoMerge": {}}})

        self.push_with_automerge(merge_request_merge_method="squash")

        payload = json.loads(
            self.get_calls(self.GRAPHQL_URL)[0].request.content or b"{}"
        )
        self.assertEqual(payload["variables"]["mergeMethod"], "SQUASH")

    @http_mock.activate
    def test_automerge_not_used_by_default(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork") as mocked_push:
            mocked_push.return_value = ""
            super().test_push("")

        self.assertEqual(self.get_calls(self.GRAPHQL_URL), [])

    @http_mock.activate
    def test_automerge_clean_status_merges_directly(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        self.mock_automerge_response(
            {"errors": [{"message": "Pull request is in clean status"}]}
        )
        http_mock.register("PUT", self.MERGE_URL, json={"merged": True})

        self.push_with_automerge(merge_request_merge_method="rebase")

        merge_calls = self.get_calls(self.MERGE_URL)
        self.assertEqual(len(merge_calls), 1)
        self.assertEqual(
            json.loads(merge_calls[0].request.content or b"{}"),
            {"merge_method": "rebase"},
        )

    @http_mock.activate
    def test_automerge_error_does_not_fail_push(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        self.mock_automerge_response(
            {"errors": [{"message": "Auto-merge is not allowed for this repository"}]}
        )

        with patch.object(
            self.repo.component, "handle_automerge_failure"
        ) as handle_failure:
            # The commits and the pull request already landed, so the push
            # must not be reported as failed.
            self.push_with_automerge()

        handle_failure.assert_called_once()
        stored_error = handle_failure.call_args[0][0]
        self.assertEqual(stored_error["code"], "automerge_failed_with_error")
        self.assertIn("Auto-merge is not allowed", stored_error["params"]["error"])

    @http_mock.activate
    def test_automerge_transport_error_does_not_fail_push(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        original_request = self.repo.request

        def request(*args, **kwargs):
            if args[2] == self.GRAPHQL_URL:
                raise RepositoryError(0, "transport failed")
            return original_request(*args, **kwargs)

        with (
            patch.object(self.repo, "request", side_effect=request),
            patch.object(
                self.repo.component, "handle_automerge_failure"
            ) as handle_failure,
        ):
            self.push_with_automerge()

        handle_failure.assert_called_once_with("transport failed")

    @http_mock.activate
    def test_automerge_success_clears_alert(self) -> None:
        self.mock_responses(
            pr_response={
                "url": "https://github.com/WeblateOrg/test/pull/1",
                "node_id": "PR_node",
                "number": 1,
            }
        )
        self.mock_automerge_response({"data": {"enablePullRequestAutoMerge": {}}})

        with patch.object(
            self.repo.component, "handle_automerge_success"
        ) as handle_success:
            self.push_with_automerge()

        handle_success.assert_called_once()

    @http_mock.activate
    def test_automerge_applied_to_existing_pull_request(self) -> None:
        self.mock_responses(
            pr_status=422,
            pr_response={"errors": [{"message": "A pull request already exists"}]},
        )
        http_mock.register(
            "GET",
            "https://api.github.com/repos/WeblateOrg/test/pulls",
            json=[
                {
                    "node_id": "PR_existing",
                    "number": 1,
                    "base": {"ref": "main"},
                }
            ],
        )
        self.mock_automerge_response({"data": {"enablePullRequestAutoMerge": {}}})

        self.push_with_automerge()

        payload = json.loads(
            self.get_calls(self.GRAPHQL_URL)[0].request.content or b"{}"
        )
        self.assertEqual(payload["variables"]["pullRequestId"], "PR_existing")
        lookup_call = self.get_calls(
            "https://api.github.com/repos/WeblateOrg/test/pulls"
        )[-1]
        self.assertEqual(lookup_call.request.url.params["base"], "main")

    @http_mock.activate
    def test_automerge_ignores_existing_pull_request_for_different_base(self) -> None:
        self.mock_responses(
            pr_status=422,
            pr_response={"errors": [{"message": "A pull request already exists"}]},
        )
        http_mock.register(
            "GET",
            "https://api.github.com/repos/WeblateOrg/test/pulls",
            json=[
                {
                    "node_id": "PR_existing",
                    "number": 1,
                    "base": {"ref": "old-branch"},
                }
            ],
        )

        self.push_with_automerge()

        self.assertEqual(self.get_calls(self.GRAPHQL_URL), [])

    @http_mock.activate
    def test_automerge_existing_pull_request_lookup_failure_is_reported(self) -> None:
        self.mock_responses(
            pr_status=422,
            pr_response={"errors": [{"message": "A pull request already exists"}]},
        )
        http_mock.register(
            "GET",
            "https://api.github.com/repos/WeblateOrg/test/pulls",
            status_code=403,
            json={"message": "Forbidden"},
        )

        with patch.object(
            self.repo.component, "handle_automerge_failure"
        ) as handle_failure:
            self.push_with_automerge()

        handle_failure.assert_called_once()
        stored_error = handle_failure.call_args[0][0]
        self.assertEqual(stored_error["code"], "automerge_failed_with_error")
        self.assertEqual(stored_error["params"]["error"], "Forbidden")
        self.assertEqual(self.get_calls(self.GRAPHQL_URL), [])

    @http_mock.activate
    def test_push_without_merge_request(self) -> None:
        self.repo.component.vcs_params = {"create_merge_request": False}
        self.mock_responses()

        with patch.object(self.repo, "execute") as mocked_execute:
            mocked_execute.return_value = ""
            with self.repo.lock:
                self.repo.push("")

        # No fork and no pull request, changes are pushed to origin directly
        self.assertEqual(
            self.get_calls("https://api.github.com/repos/WeblateOrg/test/pulls"), []
        )
        self.assertEqual(
            self.get_calls("https://api.github.com/repos/WeblateOrg/test/forks"), []
        )
        push_calls = [
            call for call in mocked_execute.call_args_list if "push" in call[0][0]
        ]
        self.assertEqual(len(push_calls), 1)
        self.assertNotIn("--force", push_calls[0][0][0])
        self.assertIn("origin", push_calls[0][0][0])

    def test_push_label_without_merge_request(self) -> None:
        component = self.repo.component
        self.assertIn("pull request", str(self._class.get_push_label(component)))
        component.vcs_params = {"create_merge_request": False}
        self.assertNotIn("pull request", str(self._class.get_push_label(component)))


@override_settings(
    GITLAB_CREDENTIALS={
        "gitlab.com": {"username": "test", "token": "token"},
        "gitlab.company": {"username": "test", "token": "token"},
    }
)
class VCSGitLabTest(VCSGitUpstreamTest):
    _class = GitLabFakeRepository
    _vcs = "git"
    _sets_push = False
    _repo_override = "https://gitlab.com/WeblateOrg/test.git"

    @http_mock.activate
    def test_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_pr_responses({"web_url": url}, 201)
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    @http_mock.activate
    def test_gitlab_existing_request_url(self) -> None:
        url = "https://gitlab.example.com/team/repo/-/merge_requests/1"
        credentials = self.repo.get_credentials()
        fork_url = "https://gitlab.com/api/v4/projects/10"
        http_mock.register("GET", credentials["url"], json={"id": 42})
        http_mock.register(
            "POST",
            f"{fork_url}/merge_requests",
            json={"message": "Already exists"},
            status_code=409,
        )
        http_mock.register(
            "GET",
            f"{fork_url}/merge_requests",
            json=[
                {"target_project_id": 99, "web_url": "https://wrong.example.com/"},
                {"target_project_id": 42, "web_url": url},
            ],
        )
        with patch.object(self.repo, "get_forked_url", return_value=fork_url):
            self.assertEqual(
                self.repo.create_pull_request(credentials, "main", "bot", "weblate"),
                url,
            )
        params = http_mock.calls[-1].request.url.params
        self.assertEqual(params["source_branch"], "weblate")
        self.assertEqual(params["target_branch"], "main")

    def test_existing_request_lookup_failure(self) -> None:
        for result in (
            ({}, MagicMock(status_code=500), "Unavailable"),
            ({"unexpected": "data"}, MagicMock(status_code=200), ""),
        ):
            with patch.object(self.repo, "request", return_value=result):
                self.assertEqual(
                    self.repo.list_pull_requests_for_url(
                        self.repo.get_credentials(), "https://example.com/api", {}
                    ),
                    [],
                )
        with patch.object(
            self.repo, "request", side_effect=RepositoryError(0, "Unavailable")
        ):
            self.assertEqual(
                self.repo.list_pull_requests_for_url(
                    self.repo.get_credentials(), "https://example.com/api", {}
                ),
                [],
            )

    def mock_fork_responses(self, get_forks, repo_state=200) -> None:
        if repo_state == 409:
            # Response to mock existing of repo with duplicate name
            # In case repo name already taken, append number at the end
            http_mock.register(
                "POST",
                "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/fork",
                json={
                    "message": {
                        "name": ["has already been taken"],
                        "path": ["has already been taken"],
                    }
                },
                status_code=409,
            )
            http_mock.register(
                "POST",
                "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/fork",
                json={
                    "ssh_url_to_repo": "git@gitlab.com:test/test-6184.git",
                    "http_url_to_repo": "https://gitlab.com/test/test-6184.git",
                    "_links": {"self": "https://gitlab.com/api/v4/projects/20227391"},
                },
            )
        elif repo_state == 403:
            http_mock.register(
                "POST",
                "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/fork",
                json={
                    "message": "error",
                },
                status_code=403,
            )
        else:
            http_mock.register(
                "POST",
                "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/fork",
                json={
                    "ssh_url_to_repo": "git@gitlab.com:test/test.git",
                    "http_url_to_repo": "https://gitlab.com/test/test.git",
                    "_links": {"self": "https://gitlab.com/api/v4/projects/20227391"},
                },
            )
        # Mock GET responses to get forks for the repo
        http_mock.register(
            "GET",
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/forks?owned=True",
            json=get_forks or [],
        )

    def mock_pr_responses(self, pr_response, pr_status) -> None:
        # PR response in case fork is create with a suffix due to duplicate
        # repo name
        http_mock.register(
            "POST",
            "https://gitlab.com/api/v4/projects/test%2Ftest-6184/merge_requests",
            json=pr_response,
            status_code=pr_status,
        )

        # In case the remote is origin, we send the PR to itself
        http_mock.register(
            "POST",
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/merge_requests",
            json=pr_response,
            status_code=pr_status,
        )

        # General PR response
        http_mock.register(
            "POST",
            "https://gitlab.com/api/v4/projects/test%2Ftest/merge_requests",
            json=pr_response,
            status_code=pr_status,
        )

    def mock_configure_fork_features(self) -> None:
        http_mock.register(
            "PUT",
            "https://gitlab.com/api/v4/projects/20227391",
            json={"web_url": "https://gitlab.com/test/test"},
        )

    def mock_get_project_id(self) -> None:
        http_mock.register(
            "GET",
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest",
            json={"id": 20227391},
        )

    def test_fork_remote_marker_is_versioned(self) -> None:
        credentials = self.repo.get_credentials()

        self.assertEqual(
            self.repo.get_fork_remote_marker(credentials),
            f"gitlab:{credentials['url']}:{credentials['push_scheme']}:v1",
        )

    @http_mock.activate
    def test_configure_fork_features_disables_lfs(self) -> None:
        self.mock_configure_fork_features()

        self.repo.configure_fork_features(
            self.repo.get_credentials(),
            "https://gitlab.com/api/v4/projects/20227391",
        )

        request = json.loads(http_mock.calls[0].request.content or b"{}")
        self.assertEqual(
            request,
            {
                "issues_access_level": "disabled",
                "forking_access_level": "disabled",
                "builds_access_level": "enabled",
                "lfs_enabled": False,
                "wiki_access_level": "disabled",
                "snippets_access_level": "disabled",
                "pages_access_level": "disabled",
            },
        )

    @http_mock.activate
    def test_existing_fork_remote_marker_is_upgraded(self) -> None:
        credentials = self.repo.get_credentials()
        fork = {
            "ssh_url_to_repo": "git@gitlab.com:test/test.git",
            "http_url_to_repo": "https://gitlab.com/test/test.git",
            "owner": {"username": "test"},
            "_links": {"self": "https://gitlab.com/api/v4/projects/20227391"},
        }
        self.repo.configure_fork_remote(
            fork["ssh_url_to_repo"], fork["http_url_to_repo"], credentials
        )
        legacy_marker = f"gitlab:{credentials['url']}:{credentials['push_scheme']}"
        self.repo.config_update(
            ('remote "test"', "weblate-url", legacy_marker),
        )
        self.mock_fork_responses([fork])
        self.mock_configure_fork_features()

        with self.repo.lock:
            self.repo.fork(credentials)

        self.assertEqual(
            self.repo.get_config("remote.test.weblate-url"),
            f"{legacy_marker}:v1",
        )
        http_mock.assert_call_count(
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/forks?owned=True",
            1,
        )
        http_mock.assert_call_count("https://gitlab.com/api/v4/projects/20227391", 1)
        http_mock.assert_call_count(
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/fork", 0
        )

        with self.repo.lock:
            self.repo.fork(credentials)

        http_mock.assert_call_count(
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/forks?owned=True",
            1,
        )
        http_mock.assert_call_count("https://gitlab.com/api/v4/projects/20227391", 1)

    @http_mock.activate
    def test_failed_fork_reconfiguration_keeps_legacy_marker(self) -> None:
        credentials = self.repo.get_credentials()
        fork = {
            "ssh_url_to_repo": "git@gitlab.com:test/test.git",
            "http_url_to_repo": "https://gitlab.com/test/test.git",
            "owner": {"username": "test"},
            "_links": {"self": "https://gitlab.com/api/v4/projects/20227391"},
        }
        self.repo.configure_fork_remote(
            fork["ssh_url_to_repo"], fork["http_url_to_repo"], credentials
        )
        legacy_marker = f"gitlab:{credentials['url']}:{credentials['push_scheme']}"
        self.repo.config_update(
            ('remote "test"', "weblate-url", legacy_marker),
        )
        self.mock_fork_responses([fork])
        http_mock.register(
            "PUT",
            "https://gitlab.com/api/v4/projects/20227391",
            json={"message": "forbidden"},
            status_code=403,
        )

        with self.repo.lock, self.assertRaises(RepositoryError):
            self.repo.fork(credentials)

        self.assertEqual(self.repo.get_config("remote.test.weblate-url"), legacy_marker)

    def mock_responses(
        self, pr_response, pr_status=200, get_forks=None, repo_state: int = 409
    ) -> None:
        """
        Mock response helper function.

        This function will mock request responses for both fork and PRs,
        GET request to get all forks and target project id, and PUT request
        to disable fork features
        """
        self.mock_fork_responses(get_forks, repo_state)
        self.mock_pr_responses(pr_response, pr_status)
        self.mock_configure_fork_features()
        self.mock_get_project_id()

    def test_api_url(self) -> None:
        self.repo.component.repo = "https://gitlab.com/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest",
        )
        self.repo.component.repo = "http://gitlab.com/WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "http://gitlab.com/api/v4/projects/WeblateOrg%2Ftest",
        )
        self.repo.component.repo = (
            "https://user:pass@gitlab.com/WeblateOrg/test.git"  # kingfisher:ignore
        )
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest",
        )
        self.repo.component.repo = "git@gitlab.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest",
        )
        self.repo.component.repo = "ssh://git@gitlab.company:222/aaa/bbb.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://gitlab.company/api/v4/projects/aaa%2Fbbb",
        )
        self.repo.component.repo = "git@gitlab.company:222/aaa/bbb.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://gitlab.company/api/v4/projects/222%2Faaa%2Fbbb",
        )

    def test_get_fork_path(self) -> None:
        self.assertEqual(
            self.repo.get_fork_path("git@gitlab.com:WeblateOrg/test.git"),
            "WeblateOrg%2Ftest",
        )
        self.assertEqual(
            self.repo.get_fork_path("ssh://git@gitlab.company:222/aaa/bbb.git"),
            "aaa%2Fbbb",
        )
        self.assertEqual(
            self.repo.get_fork_path(
                "git@gitlab.domain.com:group1/subgroup/project.git"
            ),
            "group1%2Fsubgroup%2Fproject",
        )

    def test_parse_repo_url(self) -> None:
        self.assertEqual(
            self.repo.parse_repo_url(
                "git@gitlab.domain.com:group1/subgroup/project.git"
            ),
            (None, None, None, "gitlab.domain.com", "group1", "subgroup/project"),
        )
        self.assertEqual(
            self.repo.parse_repo_url(
                "https://bot:glpat@gitlab.com/path/group/repo.git"  # kingfisher:ignore
            ),
            ("https", "bot", "glpat", "gitlab.com", "path", "group/repo"),
        )

    def test_pull_request_target_project_form_value(self) -> None:
        credentials = self.repo.get_credentials()
        response = MagicMock(status_code=201)
        request_result = (
            {"web_url": "https://gitlab.com/WeblateOrg/test/-/merge_requests/1"},
            response,
            "",
        )

        with patch.object(
            self.repo, "request", return_value=request_result
        ) as mocked_request:
            self.repo.create_pull_request(
                credentials,
                "main",
                "origin",
                "weblate",
            )

        self.assertNotIn("target_project_id", mocked_request.call_args.kwargs["data"])

        with (
            patch.object(self.repo, "get_target_project_id", return_value=20227391),
            patch.object(
                self.repo,
                "get_forked_url",
                return_value="https://gitlab.com/api/v4/projects/test%2Ftest",
            ),
            patch.object(
                self.repo, "request", return_value=request_result
            ) as mocked_request,
        ):
            self.repo.create_pull_request(
                credentials,
                "main",
                "test",
                "weblate",
            )

        self.assertEqual(
            mocked_request.call_args.kwargs["data"]["target_project_id"],
            20227391,
        )

    @override_settings(
        GITLAB_CREDENTIALS={
            "gitlab.example.com": {"username": "test", "token": "token"}
        }
    )
    def test_api_url_self_hosted(self) -> None:
        self.repo.component.repo = "git@gitlab.example.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            "https://gitlab.example.com/api/v4/projects/WeblateOrg%2Ftest",
        )
        self.repo.component.repo = "git@gitlab.example.com:WeblateOrg/test.git"
        self.assertEqual(
            self.repo.get_credentials(),
            {
                "url": "https://gitlab.example.com/api/v4/projects/WeblateOrg%2Ftest",
                "owner": "WeblateOrg",
                "slug": "test",
                "hostname": "gitlab.example.com",
                "scheme": "https",
                "push_scheme": "ssh",
                "username": "test",
                "token": "token",
            },
        )
        self.repo.component.repo = "git@gitlab.example.com:foo/bar/test.git"
        self.assertEqual(
            self.repo.get_credentials(),
            {
                "url": "https://gitlab.example.com/api/v4/projects/foo%2Fbar%2Ftest",
                "owner": "foo",
                "slug": "bar/test",
                "hostname": "gitlab.example.com",
                "scheme": "https",
                "push_scheme": "ssh",
                "username": "test",
                "token": "token",
            },
        )
        self.repo.component.repo = "https://bot:pat@gitlab.example.com/foo/bar/test.git"
        self.assertEqual(
            self.repo.get_credentials(),
            {
                "url": "https://gitlab.example.com/api/v4/projects/foo%2Fbar%2Ftest",
                "owner": "foo",
                "slug": "bar/test",
                "hostname": "gitlab.example.com",
                "scheme": "https",
                "push_scheme": "https",
                "username": "bot",
                "token": "pat",
            },
        )

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            pr_response={
                "web_url": "https://gitlab.com/WeblateOrg/test/-/merge_requests/1"
            }
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_with_existing_fork(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            pr_response={
                "web_url": "https://gitlab.com/WeblateOrg/test/-/merge_requests/1"
            },
            get_forks=[
                {
                    "ssh_url_to_repo": "git@gitlab.com:test/test.git",
                    "http_url_to_repo": "https://gitlab.com/test/test.git",
                    "owner": {"username": "test"},
                    "_links": {"self": "https://gitlab.com/api/v4/projects/20227391"},
                }
            ],
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

        # Test that the POST request to create a new fork was not called
        call_count = len(
            [1 for call in http_mock.calls if call.request.method == "POST"]
        )
        self.assertEqual(call_count, 1)

    @http_mock.activate
    def test_fork_listing_non_json_server_error(self, branch: str = "") -> None:
        """Test fork discovery with non-JSON server errors."""
        fork_list_url = (
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/forks?owned=True"
        )
        fork_create_url = "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest/fork"

        for body, content_type in (
            ("", None),
            ("<html><body>Bad gateway</body></html>", "text/html"),
            (b"\xff", "application/json"),
        ):
            with self.subTest(body=body):
                http_mock.reset()
                headers = (
                    {"Content-Type": content_type} if content_type is not None else None
                )
                if isinstance(body, bytes):
                    http_mock.register(
                        "GET",
                        fork_list_url,
                        status_code=502,
                        content=body,
                        headers=headers,
                    )
                else:
                    http_mock.register(
                        "GET",
                        fork_list_url,
                        status_code=502,
                        text=body,
                        headers=headers,
                    )
                http_mock.register(
                    "POST",
                    fork_create_url,
                    json={
                        "ssh_url_to_repo": "git@gitlab.com:test/test.git",
                        "http_url_to_repo": "https://gitlab.com/test/test.git",
                        "_links": {
                            "self": "https://gitlab.com/api/v4/projects/20227391"
                        },
                    },
                )

                with (
                    self.assertRaises(RepositoryError) as error,
                    patch(
                        "weblate.vcs.git.GitMergeRequestBase.push_to_fork",
                        return_value="",
                    ),
                ):
                    super().test_push(branch)

                message = error.exception.get_message()
                self.assertIn("Could not fork repository", message)
                self.assertIn("502 Bad Gateway", message)
                self.assertIn("Please retry later.", message)
                self.assertNotIn("<html>", message)
                fork_create_calls = [
                    call
                    for call in http_mock.calls
                    if call.request.method == "POST"
                    and call.request.url == fork_create_url
                ]
                self.assertEqual(fork_create_calls, [])

    @http_mock.activate
    def test_push_duplicate_repo_name(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            pr_response={
                "web_url": "https://gitlab.com/WeblateOrg/test/-/merge_requests/1"
            },
            repo_state=409,
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

        # Test that the POST request to create a new fork was called again to
        # create different repo name
        call_count = len(
            [1 for call in http_mock.calls if call.request.method == "POST"]
        )
        self.assertEqual(call_count, 3)

    @http_mock.activate
    def test_push_rejected(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            pr_response={
                "web_url": "https://gitlab.com/WeblateOrg/test/-/merge_requests/1"
            },
            repo_state=403,
        )
        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()

        # Test that the POST request to create a new fork was called again to
        # create different repo name
        call_count = len(
            [1 for call in http_mock.calls if call.request.method == "POST"]
        )
        self.assertEqual(call_count, 1)

    @http_mock.activate
    def test_get_target_project_id_auth_error(self) -> None:
        http_mock.register(
            "GET",
            "https://gitlab.com/api/v4/projects/WeblateOrg%2Ftest",
            json={
                "error": "invalid_token",
                "error_description": "Token is expired.",
            },
            status_code=401,
        )

        with (
            patch("weblate.vcs.git.report_message") as mock_report_message,
            self.assertRaisesMessage(
                RepositoryError,
                "Could not get GitLab project (401): invalid_token, Token is expired.",
            ),
        ):
            self.repo.get_target_project_id(self.repo.get_credentials())

        mock_report_message.assert_called_once_with(
            "Could not get GitLab project",
            extra_log="401: invalid_token, Token is expired.",
        )

    @http_mock.activate
    def test_pull_request_error(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(pr_status=422, pr_response={"message": "Some error"})
        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_pull_request_exists(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Check that it doesn't raise error when pull request already exists
        self.mock_responses(
            pr_status=409,
            pr_response={"message": ["Another open merge request already exists"]},
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

    def test_count_outgoing_after_merge(self) -> None:
        """Test that count_outgoing correctly detects no pending changes after merge."""
        # Make a commit locally
        self.test_commit()

        # Verify there are outgoing commits before any push/merge
        initial_count = self.repo.count_outgoing()
        self.assertGreater(initial_count, 0)

        # Scenario 1: Simulate the commit being pushed to fork
        # The fork branch name is from get_fork_branch_name() method
        credentials = self.repo.get_credentials()
        fork_branch_name = self.repo.get_fork_branch_name()
        fork_ref = f"refs/remotes/{credentials['username']}/{fork_branch_name}"
        self.repo.execute(
            ["update-ref", fork_ref, "HEAD"],
            remote_op="none",
            needs_lock=False,
        )

        # count_outgoing should now be 0 since fork has our commits
        # (even though origin doesn't yet - MR is pending)
        self.assertEqual(self.repo.count_outgoing(), 0)
        self.assertFalse(self.repo.needs_push(self.repo.branch))

        # Scenario 2: Simulate the merge request being merged to origin
        # In a real scenario, after a merge request is merged and git fetch is done,
        # origin/{branch} would contain the local commits
        origin_ref = f"refs/remotes/origin/{self.repo.branch}"
        self.repo.execute(
            ["update-ref", origin_ref, "HEAD"],
            remote_op="none",
            needs_lock=False,
        )

        # count_outgoing should still return 0 since origin has our commits
        self.assertEqual(self.repo.count_outgoing(), 0)

        # Verify with explicit branch parameter
        self.assertEqual(self.repo.count_outgoing(self.repo.branch), 0)

    def test_count_outgoing_non_default_branch(self) -> None:
        """Test count_outgoing with non-default branch doesn't check fork."""
        # Make a commit locally
        self.test_commit()

        # When called with a different branch than self.branch,
        # should_use_fork() returns False, so fork checking is skipped
        # Create a different branch name
        different_branch = "develop" if self.repo.branch != "develop" else "feature"

        # Update origin ref for the different branch
        origin_ref = f"refs/remotes/origin/{different_branch}"
        self.repo.execute(
            ["update-ref", origin_ref, "HEAD"],
            remote_op="none",
            needs_lock=False,
        )

        # count_outgoing with different branch should return 0
        # (commits are in origin for that branch, fork not checked)
        self.assertEqual(self.repo.count_outgoing(different_branch), 0)

    def test_needs_push_non_default_branch_ignores_stale_fork(self) -> None:
        """Direct-push branch checks should not be suppressed by stale fork refs."""
        self.test_commit()

        credentials = self.repo.get_credentials()
        fork_branch_name = self.repo.get_fork_branch_name()
        fork_ref = f"refs/remotes/{credentials['username']}/{fork_branch_name}"
        self.repo.execute(
            ["update-ref", fork_ref, "HEAD"],
            remote_op="none",
            needs_lock=False,
        )

        different_branch = "develop" if self.repo.branch != "develop" else "feature"
        self.assertTrue(self.repo.needs_push(different_branch))


@override_settings(
    PAGURE_CREDENTIALS={"pagure.io": {"username": "test", "token": "token"}}
)
class VCSPagureTest(VCSGitUpstreamTest):
    _class = PagureFakeRepository
    _vcs = "git"
    _sets_push = False
    _repo_override = "https://pagure.io/testrepo.git"

    @http_mock.activate
    def test_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_responses({}, {"total_requests": 0})
        http_mock.replace(
            "POST",
            f"{credentials['url']}/{credentials['slug']}/pull-request/new",
            json={"id": 1, "full_url": url},
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    @http_mock.activate
    def test_existing_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_responses({}, {"total_requests": 1, "requests": [{"full_url": url}]})
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    def mock_responses(self, pr_response: dict, existing_response: dict) -> None:
        """Mock response helper function."""
        http_mock.register(
            "POST",
            "https://pagure.io/api/0/fork",
            json=pr_response,
            status_code=200,
        )
        http_mock.register(
            "POST",
            "https://pagure.io/api/0/fork/test/testrepo/pull-request/new",
            json={"id": 1},
            status_code=200,
        )
        http_mock.register(
            "GET",
            "https://pagure.io/api/0/testrepo/pull-requests",
            json=existing_response,
            status_code=200,
        )
        http_mock.register(
            "POST",
            "https://pagure.io/api/0/testrepo/pull-request/new",
            json={"id": 1},
            status_code=200,
        )

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            {"message": 'Repo "im-chooser" cloned to "nijel/im-chooser"'},
            {"total_requests": 0},
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_with_existing_fork(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            {
                "error": 'Repo "forks/nijel/im-chooser" already exists',
                "error_code": "ENOCODE",
            },
            {"total_requests": 0},
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

        # Test that the POST request to create a new fork was not called
        call_count = len(
            [1 for call in http_mock.calls if call.request.method == "POST"]
        )
        self.assertEqual(call_count, 2)

    @http_mock.activate
    def test_push_with_existing_request(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        # Mock post, put and get requests for both the fork and PR requests sent.
        self.mock_responses(
            {
                "error": 'Repo "forks/nijel/im-chooser" already exists',
                "error_code": "ENOCODE",
            },
            {"total_requests": 1},
        )
        super().test_push(branch)
        mock_push_to_fork.stop()

        # Test that the POST request to create a new fork and pull request were
        # not called
        call_count = len(
            [1 for call in http_mock.calls if call.request.method == "POST"]
        )
        self.assertEqual(call_count, 1)


class VCSGerritTest(VCSGitUpstreamTest):
    _class = GitWithGerritRepository
    _vcs = "git"
    _sets_push = True

    def fixup_repo(self, repo) -> None:
        # Create commit-msg hook, so that git-review doesn't try
        # to create one
        hook = os.path.join(repo.path, ".git", "hooks", "commit-msg")
        Path(hook).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(hook, 0o755)  # ruff: ignore[bad-file-permissions]  # nosec
        if isinstance(repo, GitWithGerritRepository):
            repo.config_update(('remote "gerrit"', "url", self.get_remote_repo_url()))

    def test_configure_remote_sets_gerrit_fetch(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                "pullurl", "ssh://sshuser@domain.com:29418/repo.git", "branch"
            )
            self.assertEqual(
                self.repo.get_config("remote.gerrit.fetch"),
                "+refs/heads/branch:refs/remotes/gerrit/branch",
            )
            self.assertEqual(self.repo.get_config("remote.gerrit.tagOpt"), "--no-tags")

    def test_configure_remote_removes_gerrit_fetch_without_push(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                "pullurl", "ssh://sshuser@domain.com:29418/repo.git", "branch"
            )
            self.repo.configure_remote("pullurl", "", "branch")
            with self.assertRaises(RepositoryError):
                self.repo.get_config("remote.gerrit.url")
            with self.assertRaises(RepositoryError):
                self.repo.get_config("remote.gerrit.fetch")
            with self.assertRaises(RepositoryError):
                self.repo.get_config("remote.gerrit.tagOpt")

    def test_push_branch_targets_gerrit_review_branch(self) -> None:
        with (
            self.repo.lock,
            patch.object(self.repo, "needs_push", return_value=True) as needs_push,
            patch.object(self.repo, "execute") as execute,
        ):
            self.repo.push("review-branch")

        needs_push.assert_called_once_with("review-branch")
        execute.assert_called_once_with(
            ["review", "--remote", "gerrit", "--yes", "review-branch"],
            remote_op="push",
        )
        self.assertEqual(
            self.repo.get_config("remote.gerrit.fetch"),
            "+refs/heads/review-branch:refs/remotes/gerrit/review-branch",
        )

    def test_push_rejects_gitreview_symlink_outside_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "service-secret"
            secret.write_text("synthetic-service-secret", encoding="utf-8")
            gitreview = Path(self.repo.path) / ".gitreview"
            gitreview.unlink(missing_ok=True)
            gitreview.symlink_to(secret)

            with (
                self.repo.lock,
                patch.object(self.repo, "needs_push", return_value=True),
                patch.object(self.repo, "execute") as execute,
                self.assertRaisesMessage(
                    RepositoryError, "Invalid .gitreview file"
                ) as error,
            ):
                self.repo.push("review-branch")

            execute.assert_not_called()
            self.assertNotIn(str(secret), str(error.exception))
            self.assertNotIn("synthetic-service-secret", str(error.exception))

    def test_push_ignores_checkout_selected_destination(self) -> None:
        token = "test-push-token"
        push_url = f"https://gerrit-user:{token}@domain.com/repo.git"

        with self.repo.lock:
            self.repo.config_update(
                ('remote "gerrit"', "pushurl", "https://attacker.example/repo.git"),
                ("gitreview", "usepushurl", "1"),
                ("gitreview", "username", f"gerrit-user:{token}"),
            )
            self.repo.configure_remote("pullurl", push_url, "review-branch")
            self.assertEqual(self.repo.get_config("remote.gerrit.url"), push_url)
            self.assertEqual(self.repo.get_config("gitreview.username"), "gerrit-user")
            self.assertEqual(self.repo.get_config("gitreview.usepushurl"), "0")
            with self.assertRaises(RepositoryError):
                self.repo.get_config("remote.gerrit.pushurl")

            # Old checkout configuration must also be reset immediately before
            # git-review is invoked, even if it was changed after setup.
            self.repo.config_update(
                ('remote "gerrit"', "pushurl", "https://attacker.example/repo.git"),
                ("gitreview", "usepushurl", "1"),
                ("gitreview", "username", f"gerrit-user:{token}"),
            )

            with (
                patch.object(self.repo, "needs_push", return_value=True),
                patch.object(self.repo, "execute") as execute,
            ):
                self.repo.push("review-branch")

            self.assertEqual(self.repo.get_config("remote.gerrit.url"), push_url)
            self.assertEqual(self.repo.get_config("gitreview.usepushurl"), "0")
            with self.assertRaises(RepositoryError):
                self.repo.get_config("remote.gerrit.pushurl")
            with self.assertRaises(RepositoryError):
                self.repo.get_config("gitreview.username")

        execute.assert_called_once_with(
            ["review", "--remote", "gerrit", "--yes", "review-branch"],
            remote_op="push",
        )

    def test_push_branch_targets_gerrit_review_branch_with_options(self) -> None:
        with (
            self.repo.lock,
            patch.object(self.repo, "needs_push", return_value=True) as needs_push,
            patch.object(self.repo, "execute") as execute,
        ):
            self.repo.push("review-branch%topic=l10n,hashtag=translations")

        needs_push.assert_called_once_with(
            "review-branch%topic=l10n,hashtag=translations"
        )
        execute.assert_called_once_with(
            [
                "review",
                "--remote",
                "gerrit",
                "--yes",
                "review-branch%topic=l10n,hashtag=translations",
            ],
            remote_op="push",
        )
        self.assertEqual(
            self.repo.get_config("remote.gerrit.fetch"),
            "+refs/heads/review-branch:refs/remotes/gerrit/review-branch",
        )

    def test_branch_targets_gerrit_review_branch_with_options(self) -> None:
        self.repo.branch = "review-branch%topic=l10n,hashtag=translations"

        with (
            self.repo.lock,
            patch.object(self.repo, "needs_push", return_value=True) as needs_push,
            patch.object(self.repo, "execute") as execute,
        ):
            self.repo.push("")

        needs_push.assert_called_once_with("")
        execute.assert_called_once_with(
            [
                "review",
                "--remote",
                "gerrit",
                "--yes",
                "review-branch%topic=l10n,hashtag=translations",
            ],
            remote_op="push",
        )
        self.assertEqual(
            self.repo.get_config("remote.gerrit.fetch"),
            "+refs/heads/review-branch:refs/remotes/gerrit/review-branch",
        )

    def test_remove_stale_branches_keeps_gerrit_review_target_branch(self) -> None:
        self.repo.branch = "main%topic=l10n,hashtag=translations"

        with (
            self.repo.lock,
            patch.object(self.repo, "list_branches", return_value=["main", "stale"]),
            patch.object(self.repo, "execute", return_value="") as execute,
        ):
            self.repo.remove_stale_branches()

        execute.assert_any_call(
            ["branch", "--delete", "--force", "--", "stale"], remote_op="none"
        )
        self.assertNotIn(
            call(["branch", "--delete", "--force", "--", "main"], remote_op="none"),
            execute.mock_calls,
        )

    def test_push_branch(self) -> None:
        self.test_commit()
        self.test_push("translations")

    def test_set_gitreview_username_git(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                "pullurl", "git@domain.com:gituser/repo.git", "branch"
            )
            self.assertEqual(self.repo.get_config("gitreview.username"), "gituser")

    def test_set_gitreview_username_ssh(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                "pullurl", "ssh://sshuser@domain.com:29418/repo.git", "branch"
            )
            self.assertEqual(self.repo.get_config("gitreview.username"), "sshuser")

    def test_set_gitreview_username_https(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                "pullurl", "https://httpsuser@domain.com/user/repo.git", "branch"
            )
            self.assertEqual(self.repo.get_config("gitreview.username"), "httpsuser")

    def test_set_gitreview_username_https_pathuser(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                "pullurl", "https://domain.com/httpspathuser/repo.git", "branch"
            )
            self.assertEqual(
                self.repo.get_config("gitreview.username"), "httpspathuser"
            )


@override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
class VCSSubversionTest(VCSGitTest):
    _class = SubversionRepository
    _vcs = "subversion"
    _remote_branches: ClassVar[list[str]] = []
    _remote_branch = "master"

    def test_clone(self) -> None:
        self.assertTrue(os.path.exists(os.path.join(self.tempdir, ".git", "svn")))

    def test_revision_info(self) -> None:
        # Latest commit
        info = self.repo.get_revision_info(self.repo.last_revision)
        self.check_valid_info(info)

    def test_status(self) -> None:
        status = self.repo.status()
        self.assertIn("nothing to commit", status)

    def test_configure_remote(self) -> None:
        with self.repo.lock, self.assertRaises(RepositoryError):
            self.repo.configure_remote("pullurl", "pushurl", "branch")
        self.verify_pull_url()

    def test_configure_remote_no_push(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote(
                self.format_file_url(self.subversion_repo_path),
                self.format_file_url(self.subversion_repo_path),
                "main",
            )
            with self.assertRaises(RepositoryError):
                self.repo.configure_remote("pullurl", "", "branch")
        self.verify_pull_url()

    def verify_pull_url(self) -> None:
        self.assertEqual(
            self.repo.get_config("svn-remote.svn.url"),
            self.format_file_url(self.subversion_repo_path),
        )

    def test_push_runtime_private_repo_rejected_even_with_safe_push_url(self) -> None:
        self.repo.component.repo = "https://private.example/repo"
        self.repo.component.push = "https://example.com/repo"
        with (
            self.repo.lock,
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.push("")

        self.assert_no_popen_sequence(mock_popen, "svn", "dcommit")
        self.assertIn("internal or non-public address", str(error.exception))


class VCSSubversionBranchTest(VCSSubversionTest):
    """Cloning subversion branch directly."""

    def clone_test_repos(self) -> None:
        super().clone_test_repos()
        self.subversion_repo_path += "/trunk"


class MercurialFilePatternTest(SimpleTestCase):
    def test_empty_file_argument_is_rejected_before_commit(self) -> None:
        repository = object.__new__(HgRepository)
        with (
            patch.object(repository, "execute") as execute,
            self.assertRaises(ValueError),
        ):
            repository.commit("message", files=[""])
        execute.assert_not_called()

    def test_file_arguments_are_anchored(self) -> None:
        filename = "listfile:/private/key"
        self.assertEqual(HgRepository.get_file_argument(filename), f"./{filename}")
        self.assertEqual(
            HgRepository.get_file_argument("/absolute/path"), "/absolute/path"
        )

        repository = object.__new__(HgRepository)
        with patch.object(repository, "execute", return_value="content") as execute:
            self.assertEqual(repository.get_file(filename, "revision"), "content")
            self.assertEqual(execute.call_args.args[0][-1], f"./{filename}")

            self.assertTrue(repository.needs_commit([filename]))
            self.assertEqual(
                execute.call_args.args[0], ["status", "--", f"./{filename}"]
            )

        with (
            patch.object(repository, "execute", return_value="") as execute,
            patch.object(repository, "needs_commit", return_value=True),
            patch.object(repository, "clean_revision_cache"),
        ):
            self.assertTrue(repository.commit("message", files=[filename]))
            self.assertEqual(
                execute.call_args_list[0].args[0], ["add", "--", f"./{filename}"]
            )
            self.assertEqual(execute.call_args_list[1].args[0][-1], f"./{filename}")

        with (
            patch.object(repository, "execute") as execute,
            patch.object(repository, "commit"),
        ):
            repository.remove([filename], "remove")
            self.assertEqual(
                execute.call_args.args[0],
                ["remove", "--force", "--", f"./{filename}"],
            )


class MercurialRevsetSafetyTest(SimpleTestCase):
    def test_branch_name_is_quoted_for_revset(self) -> None:
        repository = MagicMock(spec=HgRepository)
        repository.on_branch.return_value = False
        HgRepository.configure_branch(
            repository, r"revset(outgoing('http\x3a//localhost'))"
        )
        repository.execute.assert_called_once_with(
            [
                "update",
                "--",
                r"revset('revset(outgoing(\'http\\x3a//localhost\'))')",
            ],
            remote_op="none",
        )

    def test_remote_url_fragment_is_rejected(self) -> None:
        with self.assertRaises(RepositoryValidationError):
            HgRepository.validate_remote_url(
                "https://example.org/repo#revset(outgoing('static-http://localhost'))"
            )

    def test_response_body_is_removed_after_redirect_notice(self) -> None:
        message = (
            "real URL is https://example.org/repo\n"
            "abort: 'https://example.org/repo' does not appear to be an hg repository:"
            "\n<html>private response</html>"
        )
        self.assertNotIn(
            "private response", HgRepository.sanitize_error_message(message)
        )


@override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
class VCSHgTest(VCSGitTest):
    """Mercurial repository testing."""

    _class = HgRepository
    _vcs = "mercurial"
    _remote_branches: ClassVar[list[str]] = []
    _remote_branch = "default"

    def test_configure_remote(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote("/pullurl", "/pushurl", "branch")
        self.assertEqual(self.repo.get_config("paths", "default"), "/pullurl")
        self.assertEqual(self.repo.get_config("paths", "default-push"), "/pushurl")

    def test_configure_remote_no_push(self) -> None:
        with self.repo.lock:
            self.repo.configure_remote("/pullurl", "", "branch")
        self.assertEqual(self.repo.get_config("paths", "default-push"), "")
        with self.repo.lock:
            self.repo.configure_remote("/pullurl", "/push", "branch")
        self.assertEqual(self.repo.get_config("paths", "default-push"), "/push")

    def test_configure_remote_rejects_unsafe_config_values(self) -> None:
        filename = Path(self.tempdir, ".hg", "hgrc")
        original = filename.read_bytes()

        for character in ("\r", "\n", "\x00"):
            with (
                self.subTest(character=repr(character)),
                self.repo.lock,
                self.assertRaises(RepositoryValidationError),
            ):
                self.repo.configure_remote(
                    f"ssh://example.com/repository{character}[alias]",
                    "",
                    "branch",
                )
            self.assertEqual(filename.read_bytes(), original)

    def test_revision_info(self) -> None:
        # Latest commit
        info = self.repo.get_revision_info(self.repo.last_revision)
        self.check_valid_info(info)

    def test_set_committer(self) -> None:
        with self.repo.lock:
            self.repo.set_committer("Foo Bar Žač", "foo@example.net")
        self.assertEqual(
            self.repo.get_config("ui", "username"), "Foo Bar Žač <foo@example.net>"
        )

    def test_ensure_config_updated_refreshes_ssh_path(self) -> None:
        old_cache_key = f"sp-config-check-{self.repo.component.pk}"
        new_cache_key = get_config_check_cache_key(self.repo.component.pk)
        cache.set(old_cache_key, True, 86400)
        cache.delete(new_cache_key)

        with self.repo.lock:
            self.repo.set_config_values(
                ("ui", "ssh", os.path.join(self.tempdir, "legacy-ssh-wrapper"))
            )

        repo = self._class(
            self.tempdir,
            branch=self._remote_branch,
            component=self.get_fake_component(),
        )
        with repo.lock:
            repo.ensure_config_updated()

        self.assertEqual(repo.get_config("ui", "ssh"), SSH_WRAPPER.filename.as_posix())

    def test_status(self) -> None:
        status = self.repo.status()
        self.assertEqual(status, "")

    def test_tracked_ignore_file_is_not_read(self) -> None:
        ignore = Path(self.tempdir, ".hgignore")
        with tempfile.TemporaryDirectory() as outside:
            included = Path(outside, "included")
            included.write_text("PRIVATE(\n", encoding="utf-8")
            for directive in ("include", "subinclude"):
                with self.subTest(directive=directive):
                    ignore.write_text(f"{directive}:{included}\n", encoding="utf-8")
                    self.assertEqual(self.repo.status(), "? .hgignore\n")
                    self.assertTrue(self.repo.needs_commit())
            ignore.unlink()
            ignore.symlink_to(included)
            self.assertEqual(self.repo.status(), "? .hgignore\n")

        ignore.unlink()
        ignore.write_text("syntax: glob\n*.orig\n", encoding="utf-8")
        Path(self.tempdir, "README.md.orig").write_text("BACKUP\n", encoding="utf-8")
        self.assertEqual(self.repo.status(), "? .hgignore\n? README.md.orig\n")

    def test_requirements_do_not_load_extensions(self) -> None:
        for filename in ("requires", "store/requires"):
            requires = Path(self.tempdir, ".hg", filename)
            original = requires.read_text(encoding="utf-8")
            for extension in ("git", "largefiles", "lfs"):
                with self.subTest(filename=filename, extension=extension):
                    requires.write_text(f"{original}{extension}\n", encoding="utf-8")
                    with self.assertRaises(RepositoryError) as raised:
                        self.repo.status()
                    self.assertIn(
                        f"requires features unknown to this Mercurial: {extension}",
                        str(raised.exception),
                    )
            requires.write_text(original, encoding="utf-8")

    def test_get_file_option_shaped_filename(self) -> None:
        filename = "--config=alias.cat=version"
        content = "OPTION-SHAPED FILE\n"
        Path(self.tempdir, filename).write_text(content, encoding="utf-8")

        with self.repo.lock:
            self.repo.commit(
                "Add option-shaped filename",
                "Test <test@example.net>",
                timezone.now(),
                [filename],
            )

        self.assertEqual(self.repo.get_file(filename, self.repo.last_revision), content)

    def test_commit_option_shaped_filename(self) -> None:
        filename = "--config=alias.commit=version"
        Path(self.tempdir, filename).write_text("COMMITTED FILE\n", encoding="utf-8")
        old_revision = self.repo.last_revision

        with self.repo.lock:
            self.repo.commit(
                "Add option-shaped filename",
                "Test <test@example.net>",
                timezone.now(),
                [filename],
            )

        self.assertNotEqual(self.repo.last_revision, old_revision)
        self.assertEqual(
            self.repo.get_file(filename, self.repo.last_revision), "COMMITTED FILE\n"
        )

    def test_commit_option_shaped_message_and_author(self) -> None:
        for filename, message, author in (
            (
                "message-file",
                "--config=alias.commit=version",
                "Test <test@example.net>",
            ),
            (
                "author-file",
                "First line\nSecond line",
                "--config=alias.commit=version",
            ),
        ):
            with self.subTest(filename=filename):
                Path(self.tempdir, filename).write_text("CONTENT\n", encoding="utf-8")
                old_revision = self.repo.last_revision

                with self.repo.lock:
                    self.repo.commit(message, author, timezone.now(), [filename])

                self.assertNotEqual(self.repo.last_revision, old_revision)
                self.assertEqual(
                    self.repo.execute(
                        ["log", "--rev=.", "--template={desc}"],
                        remote_op="none",
                        needs_lock=False,
                    ),
                    message,
                )
                self.assertEqual(
                    self.repo.get_revision_info(self.repo.last_revision)["author"],
                    author,
                )

    def test_count_outgoing_runtime_private_url_rejected(self) -> None:
        self.repo.component.repo = "https://private.example/repo"
        with (
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.count_outgoing()

        mock_popen.assert_not_called()
        self.assertIn("internal or non-public address", str(error.exception))

    def test_reset_runtime_private_url_rejected(self) -> None:
        self.repo.component.repo = "https://private.example/repo"
        with (
            self.repo.lock,
            patch.object(self._class, "_popen") as mock_popen,
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(RepositoryError) as error,
        ):
            self.repo.reset()

        self.assert_no_popen_sequence(mock_popen, "update", "--clean", "remote(.)")
        self.assert_no_popen_sequence(mock_popen, "strip", "roots(outgoing())")
        self.assertIn("internal or non-public address", str(error.exception))


class VCSLocalTest(VCSGitTest):
    """Local repository testing."""

    _class = LocalRepository
    _vcs = "local"
    _remote_branches: ClassVar[list[str]] = []
    _remote_branch = "main"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Global setup to configure git committer
        GitRepository.global_setup()

    def test_status(self) -> None:
        status = self.repo.status()
        # Older git print up-to-date, newer up to date
        self.assertIn("On branch main", status)

    def test_from_files_rejects_outside_paths_before_replacing_target(self) -> None:
        target = Path(self.tempdir, "new-repository")
        target.mkdir()
        sentinel = target / "sentinel.txt"
        sentinel.write_bytes(b"original")
        outside = Path(self.tempdir, "outside.txt")
        outside.write_bytes(b"outside original")

        for name in (str(outside), "../outside.txt"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                LocalRepository.from_files(str(target), {name: b"replacement"})
            self.assertEqual(sentinel.read_bytes(), b"original")
            self.assertEqual(outside.read_bytes(), b"outside original")

        repo = LocalRepository.from_files(
            str(target), {"nested/translation.txt": b"translation"}
        )
        self.assertTrue(repo.is_valid())
        self.assertEqual(
            (target / "nested" / "translation.txt").read_bytes(), b"translation"
        )

    def test_from_files_holds_supplied_lock_through_cleanup(self) -> None:
        target = os.path.join(self.tempdir, "shared-lock")
        lock = RepositoryLock(
            LocalRepository(target),
            WeblateLock(
                scope=LockScope.REPOSITORY,
                key="local-initialization-test",
                timeout=0,
            ),
        )

        def acquire_competing_lock() -> bool:
            competing = WeblateLock(
                scope=LockScope.REPOSITORY,
                key="local-initialization-test",
                timeout=0,
            )
            try:
                with competing:
                    return True
            except WeblateLockTimeoutError:
                return False
            finally:
                connections.close_all()

        original_remove_tree = git_module.remove_tree
        with ThreadPoolExecutor(max_workers=1) as executor:

            def remove_while_locked(path, **kwargs):
                self.assertFalse(
                    executor.submit(acquire_competing_lock).result(timeout=5)
                )
                return original_remove_tree(path, **kwargs)

            # Successful initialization reenters the caller's lock, and no
            # competing component operation may write during file population.
            with (
                lock,
                LocalRepository.build_local_repo(
                    target, "Initialize test repository", lock=lock
                ),
            ):
                self.assertFalse(
                    executor.submit(acquire_competing_lock).result(timeout=5)
                )
                Path(target, "translation.txt").write_bytes(b"translation")
            self.assertTrue(executor.submit(acquire_competing_lock).result(timeout=5))

            with (
                patch.object(LocalRepository, "commit", side_effect=OSError("failed")),
                patch.object(
                    git_module, "remove_tree", side_effect=remove_while_locked
                ),
                self.assertRaisesRegex(OSError, "failed"),
            ):
                LocalRepository.from_files(
                    target, {"translation.txt": b"translation"}, lock=lock
                )

            self.assertFalse(Path(target).exists())
            self.assertTrue(executor.submit(acquire_competing_lock).result(timeout=5))
            repo = LocalRepository.from_files(
                target, {"translation.txt": b"retry"}, lock=lock
            )
            self.assertTrue(repo.is_valid())
            self.assertFalse(repo.needs_commit())

    def test_from_files_preserves_unseen_destination_on_mkdir_failure(self) -> None:
        target = os.path.join(self.tempdir, "unseen-destination")
        os.mkdir(target)
        sentinel = Path(target, "sentinel")
        sentinel.write_bytes(b"preserve")
        exists = os.path.exists

        def stale_exists(path: str) -> bool:
            return path != target and exists(path)

        with (
            patch.object(os.path, "exists", side_effect=stale_exists),
            self.assertRaises(FileExistsError),
        ):
            LocalRepository.from_files(target, {"translation.txt": b"replacement"})

        self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_upstream_changes(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_upstream_changes_rename(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_get_file(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_remove(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_needs_push(self) -> None:
        self.test_commit()
        self.assertFalse(self.repo.needs_push())

    def test_reset(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_merge_conflict(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_rebase_conflict(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_configure_remote(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_configure_remote_no_push(self) -> NoReturn:
        self.skipTest("Not supported")

    def test_should_retry_popen(self) -> None:
        # This really belongs to the Git class, but we want to test it just once
        with tempfile.TemporaryDirectory() as tempdir_name:
            tempdir = Path(tempdir_name) / "attacker"
            gitdir = tempdir / ".git"
            tempdir.mkdir()
            gitdir.mkdir()
            lockfile = gitdir / "HEAD.lock"
            lockfile.touch()
            past_timestamp = time() - 7200
            utime(lockfile, (past_timestamp, past_timestamp))

            # Remote commands without a checkout can not trigger cleanup.
            self.assertFalse(
                self.repo.should_retry_popen(f"""
fatal: cannot lock ref 'HEAD': Unable to create '{lockfile}': File exists.
""")
            )
            self.assertTrue(lockfile.exists())

            victim = Path(tempdir_name) / "victim"
            victim_gitdir = victim / ".git"
            victim_gitdir.mkdir(parents=True)
            victim_lock = victim / "Gemfile.lock"
            victim_lock.touch()
            utime(victim_lock, (past_timestamp, past_timestamp))
            traversal_lock = victim_gitdir / ".." / victim_lock.name

            # A path in another checkout remains outside the failed command scope.
            self.assertFalse(
                self.repo.should_retry_popen(
                    f"Unable to create '{traversal_lock}': File exists",
                    cwd=str(tempdir),
                )
            )
            self.assertTrue(victim_lock.exists())

            # A lock outside the Git directory is never removed.
            worktree_lock = tempdir / "Gemfile.lock"
            worktree_lock.touch()
            utime(worktree_lock, (past_timestamp, past_timestamp))
            for worktree_lock_name in (str(worktree_lock), worktree_lock.name):
                self.assertFalse(
                    self.repo.should_retry_popen(
                        f"Unable to create '{worktree_lock_name}': File exists",
                        cwd=str(tempdir),
                    )
                )
            self.assertTrue(worktree_lock.exists())

            # A remote's unrelated lock message does not hide a local Git lock.
            mixed_lock = gitdir / "mixed.lock"
            mixed_lock.touch()
            utime(mixed_lock, (past_timestamp, past_timestamp))
            self.assertTrue(
                self.repo.should_retry_popen(
                    f"remote: Unable to create 'foo.lock': File exists\n"
                    f"Unable to create '{mixed_lock}': File exists",
                    cwd=str(tempdir),
                )
            )
            self.assertFalse(mixed_lock.exists())

            # Another checkout's .git lock must not suppress local recovery.
            remote_lock = victim_gitdir / "index.lock"
            remote_lock.touch()
            utime(remote_lock, (past_timestamp, past_timestamp))
            mixed_lock.touch()
            utime(mixed_lock, (past_timestamp, past_timestamp))
            self.assertTrue(
                self.repo.should_retry_popen(
                    f"remote: Unable to create '{remote_lock}': File exists\n"
                    f"Unable to create '{mixed_lock}': File exists",
                    cwd=str(tempdir),
                )
            )
            self.assertTrue(remote_lock.exists())
            self.assertFalse(mixed_lock.exists())

            # Reject a long lookalike sent by the remote.
            self.assertFalse(
                self.repo.should_retry_popen(
                    f"remote: Unable to create '{'.git/' * 40000}",
                    cwd=str(tempdir),
                )
            )

            symlink_lock = gitdir / "symlink.lock"
            symlink_lock.symlink_to(victim_lock)
            self.assertFalse(
                self.repo.should_retry_popen(
                    f"Unable to create '{symlink_lock}': File exists",
                    cwd=str(tempdir),
                )
            )
            self.assertTrue(symlink_lock.is_symlink())
            self.assertTrue(victim_lock.exists())

            fresh_lock = gitdir / "fresh.lock"
            fresh_lock.touch()
            self.assertFalse(
                self.repo.should_retry_popen(
                    f"Unable to create '{fresh_lock}': File exists",
                    cwd=str(tempdir),
                )
            )
            self.assertTrue(fresh_lock.exists())

            raced_lock = gitdir / "raced.lock"
            raced_lock.touch()
            utime(raced_lock, (past_timestamp, past_timestamp))

            def concurrent_unlink(path: Path, *, missing_ok: bool = False) -> None:
                os.unlink(path)
                if not missing_ok:
                    raise FileNotFoundError(path)

            with patch.object(
                Path, "unlink", autospec=True, side_effect=concurrent_unlink
            ):
                self.assertTrue(
                    self.repo.should_retry_popen(
                        f"Unable to create '{raced_lock}': File exists",
                        cwd=str(tempdir),
                    )
                )
            self.assertFalse(raced_lock.exists())

            self.assertTrue(
                self.repo.should_retry_popen(
                    f"""
fatal: cannot lock ref 'HEAD': Unable to create '{lockfile}': File exists.

Another git process seems to be running in this repository, e.g.
an editor opened by 'git commit'. Please make sure all processes
are terminated then try again. If it still fails, a git process
may have crashed in this repository earlier:
remove the file manually to continue.
""",
                    cwd=str(tempdir),
                )
            )
            self.assertFalse(lockfile.exists())

    def test_from_zip_rejects_symlink_entry(self) -> None:
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            zipfile.writestr("symlink", "ignored")
            info = zipfile.getinfo("symlink")
            info.external_attr = 0o120777 << 16
        archive.seek(0)
        target = os.path.join(self.tempdir, "from-zip-symlink")

        with self.assertRaisesRegex(
            RepositoryError, "ZIP file contains unsupported symbolic links"
        ):
            LocalRepository.from_zip(target, archive)

    def test_from_zip_rejects_path_outside_target(self) -> None:
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            zipfile.writestr("../../outside.txt", "blocked")
        archive.seek(0)
        target = os.path.join(self.tempdir, "from-zip-path")

        with self.assertRaisesRegex(RepositoryError, "ZIP file contains invalid path"):
            LocalRepository.from_zip(target, archive)
        self.assertFalse(os.path.exists(target))

    def test_from_zip_removes_repository_after_extraction_failure(self) -> None:
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            zipfile.writestr("translation.po", "msgid ''\nmsgstr ''\n")
        archive.seek(0)
        target = os.path.join(self.tempdir, "from-zip-extraction-failure")

        with (
            patch("weblate.vcs.git.extract_zip_member", side_effect=OSError("failed")),
            self.assertRaisesRegex(OSError, "failed"),
        ):
            LocalRepository.from_zip(target, archive)

        self.assertFalse(os.path.exists(target))

    def test_from_zip_excludes_casefolded_vcs_metadata(self) -> None:
        metadata_paths = (
            ".svn/entries",
            ".bzr/README",
            "CVS/Root",
            "_darcs/patches",
            "RCS/foo,v",
            "SCCS/s.1",
            "CVSROOT/passwd",
            "_FOSSIL_",
            ".fslckout",
            "_MTN/options",
            ".pijul/changes/one",
            ".pc/patch.diff/file",
            "BitKeeper/etc/config",
            "ChangeSet/1.1",
            "nested/.SVN/wc.db",
            "nested/cVs/Entries",
        )
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            for path in metadata_paths:
                zipfile.writestr(path, "metadata sentinel")
            zipfile.writestr(".GIT/config", "[casefold]\nsentinel = true\n")
            zipfile.writestr(".git./config", "[ntfs-dot]\nsentinel = true\n")
            zipfile.writestr(".git /config", "[ntfs-space]\nsentinel = true\n")
            zipfile.writestr(".HG/hgrc", "casefold sentinel")
            zipfile.writestr("locale/cs.po", "msgid ''\nmsgstr ''\n")
        archive.seek(0)
        target = Path(self.tempdir) / "from-zip-casefolded-metadata"
        target.mkdir()
        old_file = target / "old-file"
        old_file.write_bytes(b"replace")

        repo = LocalRepository.from_zip(str(target), archive)

        self.assertTrue(repo.is_valid())
        self.assertFalse(old_file.exists())
        self.assertTrue((target / "locale" / "cs.po").is_file())
        self.assertNotIn(
            "casefold", (target / ".git" / "config").read_text(encoding="utf-8")
        )
        self.assertFalse((target / ".hg" / "hgrc").exists())
        self.assertFalse((target / ".git." / "config").exists())
        self.assertFalse((target / ".git " / "config").exists())
        for path in metadata_paths:
            with self.subTest(path=path):
                self.assertFalse((target / path).exists())
        with repo.lock:
            committed = repo.execute(
                ["ls-tree", "-r", "--name-only", "HEAD"], remote_op="none"
            ).splitlines()
        self.assertIn("locale/cs.po", committed)
        for path in (
            *metadata_paths,
            ".GIT/config",
            ".git./config",
            ".git /config",
            ".HG/hgrc",
        ):
            with self.subTest(path=path):
                self.assertNotIn(path, committed)

    def test_from_zip_preserves_similar_vcs_names(self) -> None:
        ordinary_paths = (
            "CVS/translation.po",
            "CVSROOT/translation.po",
            "RCS/translation.po",
            "SCCS/translation.po",
            "ChangeSet/translation.po",
            "BK/current",
        )
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            for path in ordinary_paths:
                zipfile.writestr(path, "ordinary content")
        archive.seek(0)
        target = Path(self.tempdir) / "from-zip-similar-vcs-names"

        repo = LocalRepository.from_zip(str(target), archive)

        self.assertTrue(repo.is_valid())
        for path in ordinary_paths:
            with self.subTest(path=path):
                self.assertTrue((target / path).is_file())

    def test_from_zip_allows_disabled_aggregate_cap(self) -> None:
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            zipfile.writestr("translation.po", "msgid ''\nmsgstr ''\n")
        archive.seek(0)
        target = Path(self.tempdir) / "from-zip-no-aggregate-cap"

        with patch.object(
            LocalRepository,
            "ZIP_IMPORT_LIMITS",
            ZipSafetyLimits(max_total_uncompressed_size=None),
        ):
            repo = LocalRepository.from_zip(str(target), archive)

        self.assertTrue(repo.is_valid())
        self.assertTrue((target / "translation.po").is_file())

    def test_from_zip_rejects_too_many_entries(self) -> None:
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            zipfile.writestr("first.po", "msgid ''\nmsgstr ''\n")
            zipfile.writestr("second.po", "msgid ''\nmsgstr ''\n")
        archive.seek(0)
        target = os.path.join(self.tempdir, "from-zip-too-many")

        with (
            patch.object(
                LocalRepository,
                "ZIP_IMPORT_LIMITS",
                ZipSafetyLimits(max_members=1),
            ),
            patch(
                "weblate.vcs.git.get_archive_vcs_metadata_members"
            ) as metadata_members,
            self.assertRaisesRegex(RepositoryError, "contains too many entries"),
        ):
            LocalRepository.from_zip(target, archive)
        metadata_members.assert_not_called()

    def test_from_zip_rejects_compressed_large_entry(self) -> None:
        archive = BytesIO()
        with ZipFile(archive, "w") as zipfile:
            zipfile.writestr("large.po", b"a" * 5000, compress_type=ZIP_DEFLATED)
        archive.seek(0)
        target = os.path.join(self.tempdir, "from-zip-compressed")

        with (
            patch.object(
                LocalRepository,
                "ZIP_IMPORT_LIMITS",
                ZipSafetyLimits(
                    max_compressed_entry_size=100,
                    min_compressed_ratio_size=10,
                    max_compressed_entry_ratio=5,
                ),
            ),
            self.assertRaisesRegex(
                RepositoryError, "compressed entry that is too large"
            ),
        ):
            LocalRepository.from_zip(target, archive)


@override_settings(
    BITBUCKETSERVER_CREDENTIALS={
        "api.selfhosted.com": {"username": "test", "token": "token"}
    }
)
class VCSBitbucketServerTest(VCSGitUpstreamTest):
    _class = BitbucketServerFakeRepository
    _vcs = "git"
    _sets_push = False

    _bbhost = "https://api.selfhosted.com"
    _repo_override = f"{_bbhost}/bb_pk/bb_repo.git"
    _bb_api_error_stub: ClassVar[dict] = {
        "errors": [{"context": "<string>", "message": "<string>"}]
    }
    _bb_fork_stub: ClassVar[dict] = {
        "id": "222",
        "slug": "bb_fork",
        "project": {"key": "~test"},
        "links": {
            "clone": [
                {
                    "name": "http",
                    "href": "https://api.selfhosted.com/~test/bb_fork.git",
                },
                {
                    "name": "ssh",
                    "href": "ssh://git@api.selfhosted.com/~test/bb_fork.git",
                },
            ]
        },
    }

    @http_mock.activate
    def test_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.repo.bb_fork = self._bb_fork_stub
        self.mock_repo_response(200)
        self.mock_reviewer_response(200, "weblate")
        http_mock.register(
            "POST",
            f"{credentials['url']}/pull-requests",
            json={"id": 1, "links": {"self": [{"href": url}]}},
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    @http_mock.activate
    def test_existing_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.repo.bb_fork = self._bb_fork_stub
        self.mock_repo_response(200)
        self.mock_reviewer_response(200, "weblate")
        self.mock_pr_response(409)
        http_mock.register(
            "GET",
            f"{credentials['url']}/pull-requests",
            json={
                "values": [
                    {
                        "fromRef": {
                            "id": "refs/heads/weblate",
                            "repository": {"id": 2},
                        },
                        "links": {"self": [{"href": "https://wrong.example.com/"}]},
                    },
                    {
                        "fromRef": {
                            "id": "refs/heads/weblate",
                            "repository": {"id": self._bb_fork_stub["id"]},
                        },
                        "links": {"self": [{"href": url}]},
                    },
                ]
            },
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    def mock_fork_response(self, status: int) -> None:
        body: dict[str, Any] = {}
        if status == 201:
            body = self._bb_fork_stub
        elif status == 409:
            body = {
                "errors": [
                    {
                        "context": "name",
                        "message": "This repository URL is already taken.",
                    }
                ]
            }
        else:
            body = self._bb_api_error_stub

        http_mock.register(
            "POST",
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
            json=body,
            status_code=status,
        )

    def mock_repo_response(self, status: int) -> None:
        body = {"id": 111} if status == 200 else self._bb_api_error_stub

        http_mock.register(  # get remote repo id
            "GET",
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
            json=body,
            status_code=status,
        )

    def mock_repo_forks_response(
        self,
        status: int,
        pages: int = 0,
        *,
        foreign_first: bool = False,
        owned: bool = True,
    ) -> None:
        body: dict[str, Any] = {}
        path = "rest/api/1.0/projects/bb_pk/repos/bb_repo/forks"
        if status == 200:
            origin: dict[str, Any] = copy.deepcopy(self._bb_fork_stub)
            origin["slug"] = "bb_repo"
            origin["project"]["key"] = "bb_pk"
            fork = copy.deepcopy(self._bb_fork_stub)
            fork["origin"] = origin
            values = [fork] if owned else []
            if foreign_first:
                foreign = copy.deepcopy(fork)
                foreign["id"] = "333"
                foreign["project"]["key"] = "~attacker"
                foreign["links"]["clone"][0]["href"] = (
                    "https://api.selfhosted.com/~attacker/bb_fork.git"
                )
                foreign["links"]["clone"][1]["href"] = (
                    "ssh://git@api.selfhosted.com/~attacker/bb_fork.git"
                )
                values.insert(0, foreign)
            body = {"values": values, "isLastPage": True}
        elif status == 204:
            body = {"values": [], "isLastPage": True}
        else:
            body = self._bb_api_error_stub

        if pages > 0:  # Add paginated irrelevant responses
            for page in range(pages):
                fork_stub = copy.deepcopy(self._bb_fork_stub)
                fork_stub["slug"] = "not_the_slug_you_are_looking_for"
                page_body = {
                    "values": [{"origin": fork_stub}],
                    "isLastPage": False,
                    "nextPageStart": (page + 1) * 100,
                }

                params = f"limit=1000&start={page * 100}"
                http_mock.register(  # get remote repo id
                    "GET",
                    f"{self._bbhost}/{path}?{params}",
                    json=page_body,
                    status_code=status,
                )

        params = f"limit=1000&start={pages * 100}"
        http_mock.register(  # add actual relevant response
            "GET",
            f"{self._bbhost}/{path}?{params}",
            json=body,
            status_code=status,
        )

    def mock_reviewer_response(self, status, branch: str = "") -> None:
        path = "rest/default-reviewers/1.0/projects/bb_pk/repos/bb_repo/reviewers"
        body: dict[str, Any] | list = []
        if status == 200:
            body = {"name": "user name", "id": 123}
        elif status == 400:
            body = self._bb_api_error_stub

        if not branch:
            branch = "weblate-test-test"
        params = "targetRepoId=111&sourceRepoId=222"
        params += f"&targetRefId=main&sourceRefId={branch}"
        http_mock.register(
            "GET",
            f"{self._bbhost}/{path}?{params}",
            json=body,
            status_code=status,
        )

    def mock_pr_response(self, status) -> None:
        body: dict[str, Any] = {}
        if status == 201:
            body = {"id": "333"}
        elif status == 409:
            pr_exist_message = (
                "Only one pull request may be open for a given source and target branch"
            )
            body = {"errors": [{"context": "<string>", "message": pr_exist_message}]}
        else:
            body = self._bb_api_error_stub

        http_mock.register(
            "POST",
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo/pull-requests",
            json=body,
            status_code=status,
        )

    def test_api_url(self) -> None:
        self.repo.component.repo = f"{self._bbhost}/bb_pk/bb_repo.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
        )
        self.repo.component.repo = f"{self._bbhost}/bb_pk/bb_repo"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
        )
        self.repo.component.repo = f"{self._bbhost}/bb_pk/bb_repo/"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
        )
        self.repo.component.repo = "git@api.selfhosted.com:bb_pk/bb_repo.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
        )
        self.repo.component.repo = "api.selfhosted.com:bb_pk/bb_repo.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
        )
        self.repo.component.repo = "api.selfhosted.com:bb_pk/bb_repo.com"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo.com",
        )

    def test_scm_api_url(self) -> None:
        self.repo.component.repo = f"{self._bbhost}/scm/bb_pk/bb_repo.git"
        self.assertEqual(
            self.repo.get_credentials()["url"],
            f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
        )

    def test_hostile_push_url_does_not_reach_api(self) -> None:
        self.repo.component.push = (
            "git@api.selfhosted.com:bb_pk/bb_repo/pull-requests/5/approve"
        )
        with (
            patch.object(self.repo, "request") as request,
            self.assertRaises(RepositoryError),
        ):
            self.repo.get_credentials()
        request.assert_not_called()

    def test_get_headers(self) -> None:
        stub_credentials = {"token": "bbs_token"}
        self.assertEqual(
            self.repo.get_headers(stub_credentials)["Authorization"], "Bearer bbs_token"
        )

    @http_mock.activate
    def test_default_reviewers_repo_error(self) -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_repo_response(400)  # get target repo info
        credentials = {
            "url": f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
            "token": "bbs_token",
        }
        self.assertEqual(
            self.repo.get_default_reviewers(credentials, "test-branch"), []
        )
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_default_reviewers_error(self) -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_repo_response(200)  # get target repo info
        self.mock_reviewer_response(400)  # get default reviewers
        self.repo.bb_fork = {"id": "222"}
        credentials = {
            "url": f"{self._bbhost}/rest/api/1.0/projects/bb_pk/repos/bb_repo",
            "token": "bbs_token",
        }
        self.assertEqual(
            self.repo.get_default_reviewers(credentials, "weblate-test-test"), []
        )
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_fork_response(201)  # fork created
        self.mock_repo_response(200)  # get target repo info
        self.mock_reviewer_response(200, branch)  # get default reviewers
        self.mock_pr_response(201)  # create pr ok
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_with_existing_pr(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_fork_response(201)  # fork created
        self.mock_repo_response(200)  # get target repo info
        self.mock_reviewer_response(200, branch)  # get default reviewers
        self.mock_pr_response(409)  # create pr error, PR already exists
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_pr_error_response(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_fork_response(201)  # fork created
        self.mock_repo_response(200)  # get target repo info
        self.mock_reviewer_response(200, branch)  # get default reviewers
        self.mock_pr_response(401)  # create pr error
        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_push_with_existing_fork(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_fork_response(status=409)  # fork already exists
        self.mock_repo_forks_response(status=200, pages=3)  # simulate pagination
        self.mock_repo_response(200)  # get target repo info
        self.mock_reviewer_response(200, branch)  # get default reviewers
        self.mock_pr_response(201)  # create pr ok
        super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_create_fork_unexpected_fail(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_fork_response(status=401)
        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()

    @http_mock.activate
    def test_existing_fork_skips_foreign_owner_and_repairs_remote(self) -> None:
        credentials = self.repo.get_credentials()
        foreign_url = "ssh://git@api.selfhosted.com/~attacker/bb_fork.git"
        remote_name = credentials["username"]
        self.mock_fork_response(status=409)
        self.mock_repo_forks_response(status=200, pages=2, foreign_first=True)
        with self.repo.lock:
            self.repo.execute(
                ["remote", "add", remote_name, foreign_url], remote_op="none"
            )
            self.repo.config_update(
                (f'remote "{remote_name}"', "pushurl", foreign_url),
                (
                    f'remote "{remote_name}"',
                    "weblate-url",
                    f"bitbucketserver:{credentials['url']}:{credentials['push_scheme']}",
                ),
            )
            self.assertFalse(self.repo.has_current_fork_remote(credentials))
            self.repo.fork(credentials)

            self.assertEqual(self.repo.bb_fork["project"]["key"], "~test")
            self.assertEqual(
                self.repo.get_fork_push_url(credentials),
                "ssh://git@api.selfhosted.com/~test/bb_fork.git",
            )
            self.assertTrue(self.repo.has_current_fork_remote(credentials))

    @http_mock.activate
    def test_existing_fork_fails_without_owned_entry(self) -> None:
        self.mock_fork_response(status=409)
        self.mock_repo_forks_response(status=200, foreign_first=True, owned=False)

        with self.assertRaises(RepositoryError):
            self.repo.create_fork(self.repo.get_credentials())
        self.assertFalse(self.repo.bb_fork)

    @http_mock.activate
    def test_created_fork_must_belong_to_configured_user(self) -> None:
        credentials = self.repo.get_credentials()
        foreign = copy.deepcopy(self._bb_fork_stub)
        foreign["project"]["key"] = "~attacker"
        http_mock.register("POST", credentials["url"], json=foreign, status_code=201)

        with self.assertRaises(RepositoryError):
            self.repo.create_fork(credentials)
        self.assertFalse(self.repo.bb_fork)

    @http_mock.activate
    def test_existing_fork_not_found(self, branch: str = "") -> None:
        # Patch push_to_fork() function because we don't want to actually
        # make a git push request
        mock_push_to_fork_patcher = patch(
            "weblate.vcs.git.GitMergeRequestBase.push_to_fork"
        )
        mock_push_to_fork = mock_push_to_fork_patcher.start()
        mock_push_to_fork.return_value = ""

        self.mock_fork_response(status=409)  # fork already exists
        # can't find fork that should exist
        self.mock_repo_forks_response(status=204, pages=3)
        with self.assertRaises(RepositoryError):
            super().test_push(branch)
        mock_push_to_fork.stop()


@override_settings(
    BITBUCKETCLOUD_CREDENTIALS={
        "bitbucket.org": {
            "username": "weblate",
            "token": "app-password",
            "workspace": "test-workspace",
        }
    }
)
class VCSBitbucketCloudTest(VCSGitUpstreamTest):
    _class = BitbucketCloudFakeRepository
    _vcs = "git"
    _sets_push = False
    _apihost = "bitbucket.org"
    _repo_override = "git@bitbucket.org:WeblateOrg/test.git"

    @http_mock.activate
    def test_pull_request_returns_browser_url(self) -> None:
        url = "https://example.com/team/repo/pull/1"
        credentials = self.repo.get_credentials()
        self.mock_responses()
        http_mock.replace(
            "POST",
            f"{credentials['url']}/pullrequests",
            json={"links": {"html": {"href": url}}},
        )
        self.assertEqual(
            self.repo.create_pull_request(credentials, "main", "origin", "weblate"),
            url,
        )

    def mock_responses(self) -> None:
        """
        Mock the successful responses Bitbucket Cloud API.

            - list repo forks
            - create a fork
            - list default reviewers
            - create a pull request
        """
        http_mock.register(
            "GET",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/forks",
            json={
                "values": [],
                "pagelen": 10,
                "page": 1,
            },
            status_code=200,
        )

        http_mock.register(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/forks",
            json={
                "type": "repository",
                "fullname": "test-workspace/test",
                "name": "test",
                "slug": "test",
                "parent": {
                    "type": "repository",
                    "full_name": "WeblateOrg/test",
                    "name": "test",
                },
                "links": {
                    "clone": [
                        {
                            "name": "https",
                            "href": "https://weblate@bitbucket.org/test-workspace/test.git",
                        },
                        {
                            "name": "ssh",
                            "href": "git@bitbucket.org:test-workspace/test.git",
                        },
                    ]
                },
                "owner": {"username": "test-workspace"},
            },
            status_code=200,
        )

        http_mock.register(
            "GET",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/effective-default-reviewers",
            json={
                "values": [
                    {
                        "type": "default_reviewer",
                        "reviewer_type": "project",
                        "user": {
                            "display_name": "reviewer_1",
                            "uuid": "reviewer-uuid",
                        },
                    }
                ],
                "pagelen": 10,
                "page": 1,
            },
            status_code=200,
        )

        http_mock.register(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/pullrequests",
            json={
                "type": "pullrequest",
                "id": 1,
                "title": "PR title",
                "description": "PR description",
                "state": "OPEN",
                "destination": {"branch": {"name": "main"}},
            },
            status_code=200,
        )

    @http_mock.activate
    def test_push(self, branch: str = "") -> None:
        """Test push to bitbucket cloud."""
        self.mock_responses()
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""):
            super().test_push(branch)

    @http_mock.activate
    def test_push_with_ssh_host(self) -> None:
        pull_request_url = "https://bitbucket.org/WeblateOrg/test/pull-requests/1"
        self.mock_responses()
        http_mock.replace(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/pullrequests",
            json={"links": {"html": {"href": pull_request_url}}},
        )
        self.repo.component.push = ""
        for repo_url in (
            "git@ssh.bitbucket.org:WeblateOrg/test.git",
            "ssh://git@ssh.bitbucket.org/WeblateOrg/test.git",
            "git@SSH.BITBUCKET.ORG:WeblateOrg/test.git",
        ):
            with self.subTest(repo_url=repo_url):
                self.repo.component.repo = repo_url
                with self.repo.lock, patch.object(self.repo, "push_to_fork"):
                    self.assertEqual(self.repo.push(""), pull_request_url)

    @http_mock.activate
    def test_push_with_http(self, branch: str = "") -> None:
        """Test push to bitbucket cloud with HTTP repo link."""
        self.mock_responses()
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""):
            super().test_push(branch)

    @http_mock.activate
    def test_push_with_missing_permission(self, branch: str = "") -> None:
        """Test push with missing permission for App Password."""
        self.mock_responses()
        http_mock.replace(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/pullrequests",
            json={
                "type": "error",
                "error": {
                    "message": "Your credentials lack one or more required privilege scopes.",
                    "detail": {
                        "required": ["pullrequest:write"],
                        "granted": ["pullrequest"],
                    },
                },
            },
        )

        with (
            self.assertRaises(RepositoryError),
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""),
        ):
            super().test_push(branch)

    @http_mock.activate
    def test_pull_request_non_json_server_error(self, branch: str = "") -> None:
        """Test pull request creation with non-JSON server errors."""
        for body, content_type in (
            ("", None),
            ("<html><body>Bad gateway</body></html>", "text/html"),
            (b"\xff", "application/json"),
        ):
            with self.subTest(body=body):
                http_mock.reset()
                self.mock_responses()
                headers = (
                    {"Content-Type": content_type} if content_type is not None else None
                )
                pull_request_url = (
                    "https://api.bitbucket.org/2.0/repositories/"
                    "WeblateOrg/test/pullrequests"
                )
                if isinstance(body, bytes):
                    http_mock.replace(
                        "POST",
                        pull_request_url,
                        status_code=502,
                        content=body,
                        headers=headers,
                    )
                else:
                    http_mock.replace(
                        "POST",
                        pull_request_url,
                        status_code=502,
                        text=body,
                        headers=headers,
                    )

                with (
                    self.assertRaises(RepositoryError) as error,
                    patch(
                        "weblate.vcs.git.GitMergeRequestBase.push_to_fork",
                        return_value="",
                    ),
                ):
                    super().test_push(branch)

                message = error.exception.get_message()
                self.assertIn(
                    "Bitbucket Cloud API request failed while creating a pull request",
                    message,
                )
                self.assertIn("502 Bad Gateway", message)
                self.assertIn("Please retry later.", message)
                self.assertNotIn("<html>", message)

    @http_mock.activate
    def test_fork_non_json_server_error(self, branch: str = "") -> None:
        """Test fork creation with a non-JSON server error."""
        self.mock_responses()
        http_mock.replace(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/forks",
            text="",
            status_code=502,
        )

        with (
            self.assertRaises(RepositoryError) as error,
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""),
        ):
            super().test_push(branch)

        message = error.exception.get_message()
        self.assertIn("Could not fork repository", message)
        self.assertIn("502 Bad Gateway", message)
        self.assertIn("Please retry later.", message)

    @http_mock.activate
    def test_default_reviewers_error(self, branch: str = "") -> None:
        """Test default reviewers error, push expected to be successful."""
        self.mock_responses()

        http_mock.replace(
            "GET",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/effective-default-reviewers",
            json={
                "type": "error",
                "error": {
                    "message": "Some unexpected error.",
                },
            },
            status_code=400,
        )
        credentials = {
            "url": "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test",
            "token": "token",
            "username": "weblate",
        }
        self.assertEqual(self.repo.get_default_reviewers_uuids(credentials), [])

    @http_mock.activate
    def test_paginated_reviewers_list(self, branch: str = "") -> None:
        """Test the 'build_full_paginated_result' with default reviewers list."""
        self.mock_responses()

        http_mock.replace(
            "GET",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/effective-default-reviewers",
            json={
                "values": [
                    {
                        "type": "default_reviewer",
                        "reviewer_type": "project",
                        "user": {
                            "display_name": "reviewer_1",
                            "uuid": "reviewer-uuid-1",
                        },
                    }
                ],
                "pagelen": 1,
                "page": 1,
                "next": "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/effective-default-reviewers?page=2",
            },
            status_code=200,
        )

        http_mock.register(
            "GET",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/effective-default-reviewers?page=2",
            json={
                "values": [
                    {
                        "type": "default_reviewer",
                        "reviewer_type": "repository",
                        "user": {
                            "display_name": "reviewer_2",
                            "uuid": "reviewer-uuid-2",
                        },
                    }
                ],
                "pagelen": 1,
                "page": 2,
            },
            status_code=200,
        )

        credentials = {
            "url": "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test",
            "token": "token",
            "username": "weblate",
        }
        self.assertEqual(
            self.repo.get_default_reviewers_uuids(credentials),
            ["reviewer-uuid-1", "reviewer-uuid-2"],
        )

    @http_mock.activate
    def test_push_nothing_to_merge(self, branch: str = "") -> None:
        """Test push to bitbucket cloud with no changes to be merged."""
        self.mock_responses()

        http_mock.replace(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/pullrequests",
            json={
                "type": "error",
                "error": {"message": "There are no changes to be pulled"},
            },
            status_code=400,
        )

        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""):
            super().test_push(branch)

    @http_mock.activate
    def test_fork_already_exists(self, branch: str = "") -> None:
        """Test push to bitbucket cloud with HTTP repo link."""
        self.mock_responses()

        http_mock.replace(
            "GET",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/forks",
            json={
                "values": [
                    {
                        "type": "repository",
                        "full_name": "test-workspace/test",
                        "links": {
                            "clone": [
                                {
                                    "name": "https",
                                    "href": "https://weblate@bitbucket.org/test-workspace/test.git",
                                },
                                {
                                    "name": "ssh",
                                    "href": "git@bitbucket.org:test-workspace/test.git",
                                },
                            ]
                        },
                        "owner": {"username": "test-workspace"},
                    }
                ],
                "pagelen": 10,
                "page": 1,
            },
            status_code=200,
        )

        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""):
            super().test_push(branch)

    @http_mock.activate
    def test_fork_name_already_taken(self, branch: str = "") -> None:
        """Test push to bitbucket cloud with HTTP repo link."""
        http_mock.register(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/forks",
            json={
                "type": "error",
                "error": {
                    "message": "name: weblate already has a repository with this name.",
                    "fields": {
                        "name": ["weblate already has a repository with this name."]
                    },
                },
            },
            status_code=400,
        )
        self.mock_responses()
        with patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""):
            super().test_push(branch)

    @http_mock.activate
    def test_fork_error(self, branch: str = "") -> None:
        """Test push to bitbucket cloud with HTTP repo link."""
        self.mock_responses()
        http_mock.replace(
            "POST",
            "https://api.bitbucket.org/2.0/repositories/WeblateOrg/test/forks",
            json={
                "type": "error",
                "error": {
                    "message": "name: Unknown error not related to name.",
                    "fields": {"name": ["Unknown error not related to name."]},
                },
            },
            status_code=400,
        )
        with (
            self.assertRaises(RepositoryError),
            patch("weblate.vcs.git.GitMergeRequestBase.push_to_fork", return_value=""),
        ):
            super().test_push(branch)
