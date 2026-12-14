# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Explicit recovery of repository checkouts during reset."""

from __future__ import annotations

import stat
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, TypeGuard
from uuid import uuid4

from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils.translation import gettext

from weblate.utils.data import data_path
from weblate.utils.files import REPO_TEMP_DIRNAME, get_repo_temp_dir, remove_tree
from weblate.vcs.base import RepositoryError, get_config_check_cache_key
from weblate.vcs.git import GitRepository, LocalRepository, SubversionRepository

if TYPE_CHECKING:
    from collections.abc import Generator

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.trans.models import Component
    from weblate.vcs.base import Repository


def _has_recreated_git_metadata(root: Path) -> bool:
    """Recognize the files Weblate can recreate after Git metadata is lost."""
    git_dir = root / ".git"
    config = git_dir / "config"
    with suppress(OSError):
        if not (
            stat.S_ISDIR(root.lstat().st_mode)
            and stat.S_ISDIR(git_dir.lstat().st_mode)
            and stat.S_ISREG(config.lstat().st_mode)
        ):
            return False
        entries = {entry.name for entry in git_dir.iterdir()}
        if entries == {"config", REPO_TEMP_DIRNAME}:
            temp_dir = git_dir / REPO_TEMP_DIRNAME
            if not stat.S_ISDIR(temp_dir.lstat().st_mode) or any(temp_dir.iterdir()):
                return False
        elif entries != {"config"}:
            return False
        # GitRepository.check_config() writes this via GitPython.
        recreated_config = b"[core]\n\tbare = false\n"
        with config.open("rb") as handle:
            return handle.read(len(recreated_config) + 1) == recreated_config
    return False


def checkout_needs_recovery(repository: Repository) -> TypeGuard[GitRepository]:
    """Whether Weblate can reconstruct this checkout."""
    return (
        isinstance(repository, GitRepository)
        and not isinstance(repository, SubversionRepository)
        and (
            repository.checkout_is_missing()
            or (
                isinstance(repository, LocalRepository)
                and _has_recreated_git_metadata(Path(repository.path))
            )
        )
    )


def validate_checkout_path(component: Component, original: Path) -> None:
    """Ensure the checkout to replace is still the storage of the component."""
    # The repository path was calculated before waiting for the repository lock
    # and the component might have been moved meanwhile. Replacing the stale
    # location could then follow symlinks from another checkout created there.
    try:
        # Resolves symlinks and refuses paths outside the VCS directory.
        current = type(component).objects.get(pk=component.pk).full_path
    except (ObjectDoesNotExist, ValueError):
        current = None
    if current != original.as_posix():
        raise RepositoryError(
            1, gettext("Invalid file path during repository recovery.")
        )


@contextmanager
# Keep preparation, filesystem replacement, and the caller inside one rollback boundary.
def recover_checkout(component: Component) -> Generator[bool]:
    """Stage recovery and restore the old checkout if reset subsequently fails."""
    repository = component.repository
    if not checkout_needs_recovery(repository):
        yield False
        return
    original = Path(repository.path)
    validate_checkout_path(component, original)
    recovery_root = get_repo_temp_dir(
        original.parent,
        temp_dir=data_path("repository-recovery") / str(component.pk),
    )
    preserved = recovery_root / uuid4().hex
    moved = False
    installed = False
    committed = False

    def mark_committed() -> None:
        nonlocal committed
        committed = True
        with repository.lock.without_recovery(), repository.lock:
            repository.finish_worktree_reset()

    component.log_info(
        "repository recovery started: component_id=%s path=%s",
        component.pk,
        original,
        sensitive=True,
        public_message="Repository recovery started.",
    )
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        with (
            transaction.atomic(durable=True),
            TemporaryDirectory(prefix="staging-", dir=recovery_root) as temporary,
        ):
            staged_path = Path(temporary) / "checkout"
            repository.stage_recovery_checkout(staged_path, original)
            # Cloning takes time, verify again right before touching the path.
            validate_checkout_path(component, original)
            if original.exists() or original.is_symlink():
                original.rename(preserved)
                moved = True
                component.log_info(
                    "repository preserved: component_id=%s path=%s",
                    component.pk,
                    preserved,
                    sensitive=True,
                )
            original.parent.mkdir(parents=True, exist_ok=True)
            staged_path.rename(original)
            installed = True
            repository.clean_revision_cache()
            repository._config_updated = False  # ruff: ignore[private-member-access]
            cache.delete(get_config_check_cache_key(component.pk))
            component.drop_template_store_cache()
            # Finalize worktree state before any later callback can fail.
            transaction.on_commit(mark_committed)
            with repository.defer_worktree_reset():
                yield True
            repository.supersede_worktree_publication_on_commit()
        component.log_info(
            "repository recovery completed: component_id=%s path=%s",
            component.pk,
            original,
            sensitive=True,
            public_message="Repository recovery completed.",
        )
    except BaseException:
        if committed:
            component.log_error(
                "repository recovery follow-up failed after commit: component_id=%s path=%s",
                component.pk,
                original,
            )
            raise
        if installed:
            remove_tree(original)
        if moved:
            preserved.rename(original)
        repository.clean_revision_cache()
        component.drop_template_store_cache()
        component.log_error(
            "repository recovery failed: component_id=%s path=%s",
            component.pk,
            original,
        )
        raise


def reset_with_recovery(
    component: Component,
    request: AuthenticatedHttpRequest | None,
    user: User | None,
    *,
    keep_changes: bool,
) -> str | None:
    """Recover before reset while preventing normal lock-session recovery."""
    with (
        component.repository.lock.without_recovery(),
        component.repository.lock,
        (
            recover_checkout(component) if keep_changes else nullcontext(False)
        ) as reconstructed,
    ):
        previous_head = component.reset_repository_to_remote(
            request, user, keep_changes=keep_changes
        )
        if reconstructed and previous_head is None:
            raise RepositoryError(
                1,
                gettext(
                    "Could not reapply translations to the reconstructed repository."
                ),
            )
        return previous_head
