# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Disposable worktrees for Git branch updates."""

from __future__ import annotations

import os
import shutil
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from enum import StrEnum
from errno import ENOTEMPTY
from hashlib import sha256
from heapq import nsmallest
from json import loads
from stat import S_ISDIR, S_ISREG
from typing import TYPE_CHECKING, Literal, overload
from uuid import uuid4

from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, transaction

from weblate.utils.errors import log_local_diagnostics, report_error
from weblate.utils.files import REPO_TEMP_DIRNAME, remove_tree
from weblate.vcs.base import (
    MERGE_CONFLICT_FILE_LIMIT,
    RepositoryCommandError,
    RepositoryError,
    RepositoryInternalError,
    RepositoryRecoveryEvent,
    RepositoryWorktreeError,
    is_valid_revision_hash,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from weblate.vcs.base import RepositoryConflicts
    from weblate.vcs.git import GitRepository
    from weblate.vcs.models import GitWorktreeUpdate


BRANCH_UPDATE_DIR = "branch-update"


class Phase(StrEnum):
    PREPARING = "preparing"
    PUBLISHING = "publishing"
    VERIFIED = "verified"
    CLEANUP = "cleanup"


def journal_model() -> type[GitWorktreeUpdate]:
    # Git is imported before Django loads its models.
    # ruff: ignore[import-outside-top-level]
    from weblate.vcs.models import GitWorktreeUpdate

    return GitWorktreeUpdate


@contextmanager
def journal_write_connection(*, transactional: bool = False) -> Generator[str]:
    """Make journal writes durable unless they must commit with other changes."""
    connection = connections[DEFAULT_DB_ALIAS]
    if transactional or connection.get_autocommit():
        yield DEFAULT_DB_ALIAS
        return
    alias = "worktree_journal"
    writer = connection.copy(alias=alias)
    writer.settings_dict["OPTIONS"]["pool"] = False
    connections[alias] = writer
    try:
        writer.set_autocommit(True)
        yield alias
    finally:
        try:
            writer.close()
        finally:
            del connections[alias]


@dataclass(frozen=True, slots=True)
class Publication:
    branch: str
    result: str


class GitUpdateWorktree:
    def __init__(self, repository: GitRepository) -> None:
        self.repository = repository
        self.directory = (
            repository.get_git_file_path(REPO_TEMP_DIRNAME).absolute()
            / BRANCH_UPDATE_DIR
        )
        self.journal: GitWorktreeUpdate | None = None
        self.marker = self.directory / "publication.json"
        self.marker_temp = self.directory / "publication.tmp"
        self.stage = "journal"
        self.observation: dict[str, bool] = {}
        self.checkout_refused = False

    @property
    def checkout(self) -> Path:
        name = "checkout"
        if self.journal is not None and not self.journal.legacy_checkout:
            name = f"checkout-{self.journal.operation_id.hex}"
        return self.directory / name

    @property
    def quarantine(self) -> Path:
        return self.checkout.with_name(f"{self.checkout.name}-recovery")

    @property
    def path_fingerprint(self) -> str:
        return sha256(os.fsencode(self.directory)).hexdigest()

    def pending(self) -> bool:
        try:
            return (
                journal_model()
                .objects.using(DEFAULT_DB_ALIAS)
                .filter(pk=self.repository.lock.name)
                .exists()
            )
        except DatabaseError as error:
            raise self.recovery_error() from error

    def publication_pending(self) -> bool:
        return journal_model().objects.using(DEFAULT_DB_ALIAS).filter(
            pk=self.repository.lock.name,
            phase__in=(Phase.PUBLISHING, Phase.VERIFIED),
        ).exists() or os.path.lexists(self.marker)

    def load_journal(self) -> GitWorktreeUpdate | None:
        model = journal_model()
        try:
            journal = model.objects.using(DEFAULT_DB_ALIAS).get(
                pk=self.repository.lock.name
            )
        except model.DoesNotExist:
            return None
        if (
            journal.path_fingerprint != self.path_fingerprint
            or journal.phase not in {phase.value for phase in Phase}
            or not is_valid_revision_hash(journal.original_revision)
            or (
                journal.phase in {Phase.PUBLISHING, Phase.VERIFIED}
                and not journal.result_revision
            )
            or (
                bool(journal.result_revision)
                and not is_valid_revision_hash(journal.result_revision)
            )
        ):
            raise self.recovery_error()
        return journal

    def create_journal(
        self, branch: str, original: str, *, legacy_checkout: bool = False
    ) -> None:
        if not self.repository.lock.is_locked:
            raise self.recovery_error()
        with journal_write_connection() as alias:
            journals = journal_model().objects.using(alias)
            # A surrounding transaction can have reconciled and deleted an
            # older journal locally. A durable insert must wait for that
            # transaction to finish, without blocking on its uncommitted row.
            if (
                alias != DEFAULT_DB_ALIAS
                and journals.filter(pk=self.repository.lock.name).exists()
            ):
                raise self.recovery_error()
            self.journal = journals.create(
                lock_name=self.repository.lock.name,
                operation_id=uuid4(),
                path_fingerprint=self.path_fingerprint,
                branch=branch,
                original_revision=original,
                result_revision=original if legacy_checkout else "",
                legacy_checkout=legacy_checkout,
                phase=Phase.PUBLISHING if legacy_checkout else Phase.PREPARING,
            )

    def advance_journal(
        self, phase: Phase, *, result: str | None = None, transactional: bool = False
    ) -> None:
        journal = self.journal
        if journal is None or not self.repository.lock.is_locked:
            raise self.recovery_error()
        if result is None:
            result = journal.result_revision
        with journal_write_connection(transactional=transactional) as alias:
            updated = (
                journal_model()
                .objects.using(alias)
                .filter(
                    pk=journal.pk,
                    operation_id=journal.operation_id,
                    phase=journal.phase,
                )
                .update(phase=phase, result_revision=result)
            )
        if updated != 1:
            raise self.recovery_error()
        journal.phase = phase
        journal.result_revision = result

    def clear_journal(self, *, transactional: bool = False) -> None:
        journal = self.journal
        if journal is None or not self.repository.lock.is_locked:
            raise self.recovery_error()
        with journal_write_connection(transactional=transactional) as alias:
            deleted, _ = (
                journal_model()
                .objects.using(alias)
                .filter(
                    pk=journal.pk,
                    operation_id=journal.operation_id,
                    phase=Phase.CLEANUP,
                )
                .delete()
            )
        if deleted != 1:
            raise self.recovery_error()
        self.journal = None

    def report_failure(self, error: Exception) -> None:
        if isinstance(error, RepositoryError):
            if error.reported:
                return
            error.reported = True
        # Git output and OSError messages can include private paths and content.
        # Report the type, status and stage, with the original stack for diagnosis.
        status = getattr(error, "retcode", getattr(error, "errno", None))
        captured = RepositoryError(
            status or 0, f"Git branch update {self.stage}: {type(error).__name__}"
        ).with_traceback(error.__traceback__)
        component = self.repository.component
        report_error(
            f"Git branch update {self.stage}",
            exception=captured,
            sentry_context={
                "stage": self.stage,
                "component_id": component.pk if component is not None else None,
                "operation_id": (
                    str(self.journal.operation_id) if self.journal is not None else None
                ),
                "journal_phase": self.journal.phase
                if self.journal is not None
                else None,
                "status": status,
                **self.observation,
            },
        )
        log_local_diagnostics("%s: %s", self.directory, error)

    @staticmethod
    def recovery_error() -> RepositoryInternalError:
        return RepositoryInternalError(
            1, "repository_recovery_failed", params={"operation": "branch update"}
        )

    def path_exists(self, path: Path, *, directory: bool = False) -> bool:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return False
        if not (S_ISDIR(mode) if directory else S_ISREG(mode)):
            raise self.recovery_error()
        return True

    def validate_directory(self) -> None:
        for path in (
            self.directory.parent.parent,
            self.directory.parent,
            self.directory,
        ):
            self.path_exists(path, directory=True)

    @overload
    def execute(self, args: list[str], *, raw: Literal[False] = False) -> str: ...

    @overload
    def execute(self, args: list[str], *, raw: Literal[True]) -> bytes: ...

    def execute(self, args: list[str], *, raw: bool = False) -> str | bytes:
        return self.repository.execute(
            ["-C", str(self.checkout), "-c", "submodule.recurse=false", *args],
            remote_op="none",
            raw=raw,
            merge_err=not raw,
            environment={
                "GIT_DIR": str(self.checkout / ".git"),
                "GIT_WORK_TREE": str(self.checkout),
                # Used by the gettext merge driver for rebases.
                **({"WEBLATE_MERGE_SKIP": "1"} if args[0] == "rebase" else {}),
            },
            log_status=False,
        )

    def get_conflicts(self) -> RepositoryConflicts:
        output = self.execute(
            [
                "diff",
                "--cached",
                "--name-only",
                "--diff-filter=U",
                "--no-renames",
                "--ignore-submodules=none",
                "-z",
                "--",
            ],
            raw=True,
        )
        # Git returns one NUL-terminated name per unmerged path.
        paths = output.split(b"\0")[:-1]
        display_paths = []
        for path in nsmallest(MERGE_CONFLICT_FILE_LIMIT, paths):
            name = path.decode(errors="backslashreplace")
            display_paths.append(name if name.isprintable() else repr(name))
        return {"paths": display_paths, "total": len(paths)}

    def is_registered(self) -> bool:
        registration = self.repository.execute(
            ["worktree", "list", "--porcelain", "-z"],
            remote_op="none",
            raw=True,
            merge_err=False,
        )
        matches = registration.split(b"\0").count(
            b"worktree " + os.fsencode(self.checkout.resolve())
        )
        if matches > 1:
            raise self.recovery_error()
        return matches == 1

    def inspect_checkout(self) -> tuple[bool, bool, bool, bool]:
        self.validate_directory()
        checkout = self.path_exists(self.checkout, directory=True)
        pointer = checkout and self.path_exists(self.checkout / ".git")
        quarantined = self.path_exists(self.quarantine, directory=True)
        registered = self.is_registered()
        self.observation = {
            "checkout_exists": checkout,
            "pointer_exists": pointer,
            "registered": registered,
            "quarantined": quarantined,
        }
        return checkout, pointer, registered, quarantined

    def remove_checkout(self) -> bool:
        if not self.repository.lock.is_locked:
            raise self.recovery_error()
        checkout, pointer, registered, quarantined = self.inspect_checkout()
        if checkout != registered or (checkout and not pointer):
            checkout, pointer, registered, quarantined = self.inspect_checkout()

        if checkout and quarantined:
            raise self.recovery_error()
        owned = self.journal is not None and not self.journal.legacy_checkout
        orphaned = checkout and not registered
        malformed = (
            checkout
            and pointer
            and registered
            and owned
            and not self.pointer_matches_registration()
        )
        if checkout and registered and (not pointer or malformed):
            self.stage = (
                "malformed worktree pointer"
                if malformed
                else "missing worktree pointer"
            )
            self.report_failure(self.recovery_error())
            self.stage = "cleanup"
            self.checkout.rename(self.quarantine)
            quarantined = True
        elif orphaned:
            if owned:
                self.quarantine_orphaned_checkout(pointer=pointer)
                quarantined = True
            else:
                if pointer:
                    raise self.recovery_error()
                self.checkout.rmdir()

        if registered:
            self.repository.execute(
                [
                    "worktree",
                    "remove",
                    "--force",
                    "--force",
                    str(self.checkout.resolve()),
                ],
                remote_op="none",
                log_status=False,
            )
        if self.path_exists(self.checkout, directory=True) or self.is_registered():
            raise self.recovery_error()
        if owned:
            # Confirm that the checkout name is no longer occupied.
            # rmdir cannot delete populated directories, even if a cached lookup
            # missed their entries.
            self.remove_empty_directory(self.checkout)
            if not orphaned:
                self.remove_registration_directory()
        if quarantined:
            remove_tree(self.quarantine)
        # A stale lookup may have missed the quarantine. Only clear the
        # journal after an empty-directory removal confirms it is gone.
        self.remove_empty_directory(self.quarantine)
        return quarantined

    def quarantine_orphaned_checkout(self, *, pointer: bool) -> None:
        if pointer and not self.pointer_matches_registration(
            require_registration=False
        ):
            raise self.recovery_error()
        self.remove_registration_directory()
        self.checkout.rename(self.quarantine)

    def pointer_matches_registration(
        self, *, require_registration: bool = True
    ) -> bool:
        pointer = self.checkout / ".git"
        self.path_exists(self.registration_dir.parent, directory=True)
        if require_registration and not self.path_exists(
            self.registration_dir, directory=True
        ):
            raise self.recovery_error()
        expected = self.registration_dir.resolve()
        locations = (
            b"gitdir: " + os.fsencode(expected),
            b"gitdir: "
            + os.fsencode(os.path.relpath(expected, self.checkout.resolve())),
        )
        try:
            with pointer.open("rb") as handle:
                data = handle.read(max(map(len, locations)) + 3)
        except FileNotFoundError:
            return False
        return data.rstrip(b"\r\n") in locations

    @property
    def registration_dir(self) -> Path:
        return self.repository.get_git_file_path(f"worktrees/{self.checkout.name}")

    def remove_registration_directory(self) -> None:
        if (
            self.journal is None
            or self.journal.legacy_checkout
            or not self.repository.lock.is_locked
        ):
            raise self.recovery_error()
        registration = self.registration_dir
        if not self.path_exists(registration.parent, directory=True):
            registration.parent.mkdir(exist_ok=True)
            if not self.path_exists(registration.parent, directory=True):
                raise self.recovery_error()
        if self.path_exists(registration, directory=True):
            self.remove_incomplete_registration(registration)
        # A negative Git listing or lookup can be stale. Reserving the exact
        # UUID registration name checks for an existing entry on the server.
        self.remove_empty_directory(registration)
        registration.mkdir()
        registration.rmdir()

    def remove_incomplete_registration(self, registration: Path) -> None:
        gitdir = registration / "gitdir"
        try:
            mode = gitdir.lstat().st_mode
        except FileNotFoundError:
            mode = None
        if mode is None or S_ISDIR(mode):
            # Git omits registrations with no link. Reserve the link name
            # before recursive removal so a stale lookup cannot hide a valid
            # link. A retry can remove an empty directory left by this check.
            if mode is not None:
                gitdir.rmdir()
            gitdir.mkdir()
            shutil.rmtree(registration)
            return
        if not S_ISREG(mode):
            raise self.recovery_error()

        # A truncated link is only safe to remove when the remaining metadata
        # matches an interrupted initialization.
        locked = registration / "locked"
        if (
            set(registration.iterdir()) == {locked, gitdir}
            and self.path_exists(locked)
            and locked.read_bytes() in {b"initializing\n", b"added with --lock\n"}
            and self.incomplete_gitdir(gitdir)
        ):
            gitdir.unlink()
            locked.unlink()

    def incomplete_gitdir(self, gitdir: Path) -> bool:
        if not self.path_exists(gitdir):
            return False
        pointer = self.checkout.resolve() / ".git"
        targets = (
            os.fsencode(pointer),
            os.fsencode(os.path.relpath(pointer, gitdir.parent)),
        )
        with gitdir.open("rb") as handle:
            value = handle.read(max(map(len, targets)) + 1)
        return any(
            len(value) < len(target) and target.startswith(value) for target in targets
        )

    @staticmethod
    def remove_empty_directory(path: Path) -> None:
        with suppress(FileNotFoundError):
            path.rmdir()

    def remove_directory(self) -> None:
        try:
            self.directory.rmdir()
        except FileNotFoundError:
            pass
        except OSError as error:
            if error.errno != ENOTEMPTY or self.journal is not None:
                raise

    def cleanup(self, *, transactional: bool = False) -> bool:
        self.stage = "cleanup"
        if self.journal is None or self.journal.legacy_checkout:
            self.cleanup_legacy_markers()
        elif self.legacy_present():
            raise self.recovery_error()
        repaired = self.remove_checkout()
        self.remove_directory()
        if self.journal is not None:
            self.clear_journal(transactional=transactional)
        return repaired

    def tracked_changes(self) -> list[bytes]:
        status = self.repository.execute(
            [
                "--no-optional-locks",
                "status",
                "--porcelain=v1",
                "-z",
                "--no-renames",
                "--untracked-files=no",
                "--ignore-submodules=all",
            ],
            remote_op="none",
            raw=True,
            merge_err=False,
        )
        if status:
            return [item[3:] for item in status.rstrip(b"\0").split(b"\0")]
        # Inspect the parent index without requiring nested checkouts to move.
        staged = self.repository.execute(
            ["diff", "--cached", "--name-only", "-z", "--ignore-submodules=none"],
            remote_op="none",
            raw=True,
            merge_err=False,
        )
        return staged.rstrip(b"\0").split(b"\0") if staged else []

    def untracked_paths(self) -> bytes:
        return self.repository.execute(
            ["ls-files", "--others", "-z"],
            remote_op="none",
            raw=True,
            merge_err=False,
        )

    def check_live_checkout(self, branch: str, revision: str) -> None:
        if (
            self.repository.get_current_branch() != branch
            or self.repository.get_last_revision().strip() != revision
        ):
            raise RepositoryInternalError(1, "repository_branch_update_changed")
        if changes := self.tracked_changes():
            paths = ", ".join(
                path.decode(errors="backslashreplace") for path in changes
            )
            raise RepositoryInternalError(
                1, "repository_branch_update_dirty", params={"paths": paths}
            )

    def run(
        self,
        *,
        operation: Literal["merge", "rebase"],
        arguments: list[str],
        upstream_first: bool,
    ) -> None:
        try:
            self.run_update(operation, arguments, upstream_first=upstream_first)
        except RepositoryError as error:
            if not self.expected_update_failure(error):
                self.report_failure(error)
            raise
        except (DatabaseError, OSError) as error:
            self.report_failure(error)
            wrapped = (
                RepositoryError(1, str(error))
                if isinstance(error, OSError)
                else self.recovery_error()
            )
            wrapped.reported = True
            raise wrapped from error
        finally:
            self.repository.clean_revision_cache()
            if self.journal is not None and self.journal.phase != Phase.PUBLISHING:
                try:
                    self.finish_cleanup()
                except (DatabaseError, OSError, RepositoryError) as error:
                    self.report_failure(error)

    def expected_update_failure(self, error: RepositoryError) -> bool:
        return (
            self.checkout_refused
            or (
                isinstance(error, RepositoryWorktreeError)
                and error.conflicts is not None
                and error.conflicts["total"] > 0
            )
            or (
                self.stage == "preparing publication"
                and isinstance(error, RepositoryInternalError)
                and error.code
                in {
                    "repository_branch_update_changed",
                    "repository_branch_update_dirty",
                }
            )
        )

    def run_update(
        self,
        operation: Literal["merge", "rebase"],
        arguments: list[str],
        *,
        upstream_first: bool,
    ) -> None:
        repository = self.repository
        if self.pending() or self.legacy_present():
            raise self.recovery_error()
        self.stage = "preparing publication"
        branch = repository.validate_branch_name(repository.get_local_branch_name())
        original = repository.get_last_revision().strip()
        self.check_live_checkout(branch, original)
        self.stage = "reading upstream revision"
        upstream = repository.execute(
            [
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"refs/remotes/{repository.get_remote_branch_name()}^{{commit}}",
            ],
            remote_op="none",
            merge_err=False,
        ).strip()
        start, other = (upstream, original) if upstream_first else (original, upstream)
        if not (is_valid_revision_hash(start) and is_valid_revision_hash(other)):
            raise RepositoryInternalError(1, "repository_branch_update_changed")
        self.stage = "creating worktree"
        self.validate_directory()
        self.create_journal(branch, original)
        self.directory.mkdir(parents=True, exist_ok=True)
        result = self.calculate_result(start, [operation, *arguments, other])
        if result != original:
            # The detached worktree keeps the result reachable during checkout.
            self.publish(
                Publication(branch, result),
                original=original,
                merge=operation == "merge",
            )

    def finish_cleanup(self) -> bool:
        self.stage = "cleanup"
        if self.journal is not None and self.journal.phase != Phase.CLEANUP:
            self.advance_journal(Phase.CLEANUP)
        return self.cleanup()

    def calculate_result(self, start: str, args: list[str]) -> str:
        self.repository.execute(
            [
                "-c",
                "submodule.recurse=false",
                "worktree",
                "add",
                "--no-checkout",
                "--detach",
                str(self.checkout),
                start,
            ],
            remote_op="none",
            log_status=False,
        )
        checkout, pointer, registered, quarantined = self.inspect_checkout()
        if not (checkout and pointer and registered) or quarantined:
            checkout, pointer, registered, quarantined = self.inspect_checkout()
            if not (checkout and pointer and registered) or quarantined:
                raise self.recovery_error()
        self.path_exists(self.registration_dir.parent, directory=True)
        if not self.path_exists(self.registration_dir, directory=True) or self.execute(
            ["rev-parse", "--absolute-git-dir"]
        ).strip() != str(self.registration_dir.resolve()):
            raise self.recovery_error()
        self.stage = "preparing checkout"
        self.execute(["reset", "--hard", start])
        self.stage = args[0]
        try:
            self.execute(args)
        except RepositoryCommandError as error:
            conflicts = None
            try:
                conflicts = self.get_conflicts()
            except RepositoryError as diagnostic_error:
                self.stage = "reading conflicts"
                self.report_failure(diagnostic_error)
                self.stage = args[0]
            try:
                status = self.execute(["--no-optional-locks", "status"])
            except RepositoryError as status_error:
                self.stage = "reading worktree status"
                self.report_failure(status_error)
                self.stage = args[0]
                raise RepositoryWorktreeError(
                    error, "", status_error.get_message(), conflicts=conflicts
                ) from error
            raise RepositoryWorktreeError(error, status, conflicts=conflicts) from error
        result = self.execute(["rev-parse", "--verify", "HEAD"]).strip()
        if not is_valid_revision_hash(result):
            raise self.recovery_error()
        return result

    def publish(self, publication: Publication, *, original: str, merge: bool) -> None:
        self.stage = "preparing publication"
        if merge:
            self.repository.execute(
                [
                    "merge-base",
                    "--is-ancestor",
                    original,
                    publication.result,
                ],
                remote_op="none",
            )
        self.check_live_checkout(publication.branch, original)
        untracked = self.untracked_paths()
        self.stage = "publishing"
        self.advance_journal(Phase.PUBLISHING, result=publication.result)
        try:
            self.repository.execute(
                [
                    "checkout",
                    "--no-overwrite-ignore",
                    "--no-recurse-submodules",
                    "-B",
                    publication.branch,
                    publication.result,
                ],
                remote_op="none",
            )
        except RepositoryCommandError as error:
            # Ordinary checkout refusals must not block later operations. Only
            # the running process can verify that nothing changed on disk.
            try:
                self.check_live_checkout(publication.branch, original)
                if self.untracked_paths() == untracked:
                    self.advance_journal(Phase.CLEANUP)
                    self.checkout_refused = "would be overwritten by checkout" in str(
                        error
                    )
            except (DatabaseError, OSError, RepositoryError) as recovery_error:
                # The durable publishing record is required for further access.
                self.report_failure(recovery_error)
            raise
        self.check_live_checkout(publication.branch, publication.result)
        self.advance_journal(Phase.CLEANUP)

    def read_legacy_publication(self) -> Publication | None:
        try:
            fields = loads(self.marker.read_bytes())
            record = Publication(fields["branch"], fields["result"])
        except FileNotFoundError:
            return None
        except (KeyError, OSError, TypeError, ValueError) as error:
            raise self.recovery_error() from error
        if (
            not isinstance(record.branch, str)
            or not isinstance(record.result, str)
            or not is_valid_revision_hash(record.result)
        ):
            raise self.recovery_error()
        return record

    def reconcile_publication(self, branch: str) -> RepositoryRecoveryEvent:
        repository = self.repository
        repository.clean_revision_cache()
        if (
            repository.component is not None and not repository.component._state.adding  # ruff: ignore[private-member-access]
        ):
            repository.component.store_local_revision()
            repository.component.drop_template_store_cache()
        return RepositoryRecoveryEvent(
            operation="branch-update-publication",
            details={"branch": branch, "outcome": "completed"},
        )

    def legacy_present(self) -> bool:
        self.validate_directory()
        return (
            self.path_exists(self.directory / "checkout", directory=True)
            or self.path_exists(self.directory / "checkout-recovery", directory=True)
            or self.path_exists(self.marker)
            or os.path.lexists(self.marker_temp)
        )

    def recover(self, *, reset: bool = False) -> list[RepositoryRecoveryEvent]:
        try:
            return self.recover_update(reset=reset)
        except (DatabaseError, OSError, RepositoryError) as error:
            self.report_failure(error)
            if isinstance(error, RepositoryError):
                raise
            raise self.recovery_error() from error

    def recover_update(self, *, reset: bool) -> list[RepositoryRecoveryEvent]:
        journal = self.load_journal()
        if journal is None and not (
            self.directory.exists() or self.directory.is_symlink()
        ):
            # Let the normal checkout validation diagnose a missing or invalid
            # repository when there is no worktree recovery state.
            return []
        self.journal = journal
        if journal is None:
            self.validate_directory()
            self.adopt_legacy_publication(reset=reset)
            journal = self.journal
        if (
            journal is not None
            and journal.phase in {Phase.PUBLISHING, Phase.VERIFIED}
            and not reset
        ):
            return self.reconcile_journal_publication(journal)
        if self.recover_cleanup():
            return [self.worktree_recovery_event()]
        return []

    def reconcile_journal_publication(
        self, journal: GitWorktreeUpdate
    ) -> list[RepositoryRecoveryEvent]:
        self.stage = "recovering publication"
        if journal.phase == Phase.PUBLISHING:
            try:
                self.check_live_checkout(journal.branch, journal.result_revision)
            except RepositoryError as error:
                raise self.recovery_error() from error
            # Later Git writes can survive a rollback of the caller's database
            # transaction. Verify the original publication only once.
            self.advance_journal(Phase.VERIFIED)

        # Retire the verified record together with the revision and history.
        # On rollback, reconcile against the current checkout on the next lock.
        with transaction.atomic():
            event = self.reconcile_publication(journal.branch)
            if self.repository.component is not None:
                self.repository.component.handle_repository_recovery([event])
            self.advance_journal(Phase.CLEANUP, transactional=True)
            if self.recover_cleanup(transactional=True):
                return [self.worktree_recovery_event()]
        return []

    def supersede_publication_on_commit(self) -> None:
        self.journal = self.load_journal()
        if self.journal is not None and self.journal.phase != Phase.CLEANUP:
            self.advance_journal(Phase.CLEANUP, transactional=True)

    def adopt_legacy_publication(self, *, reset: bool) -> None:
        self.stage = "reading legacy publication"
        marker_visible = self.path_exists(self.marker)
        if reset:
            self.marker.unlink(missing_ok=True)
        elif (publication := self.read_legacy_publication()) is not None:
            # The legacy format records only the expected result. First
            # persist it independently so a rollback cannot lose recovery.
            self.create_journal(
                publication.branch, publication.result, legacy_checkout=True
            )
        elif marker_visible:
            raise self.recovery_error()

    def cleanup_legacy_markers(self) -> None:
        if self.path_exists(self.marker):
            if self.journal is None or self.read_legacy_publication() != Publication(
                self.journal.branch, self.journal.result_revision
            ):
                raise self.recovery_error()
            self.marker.unlink()
        if self.path_exists(self.marker_temp):
            self.marker_temp.unlink()

    def recover_cleanup(self, *, transactional: bool = False) -> bool:
        # A journal transition must succeed before a failure can be treated as
        # cleanup-only. An unresolved publication must still block access.
        self.stage = "cleanup"
        if self.journal is not None and self.journal.phase != Phase.CLEANUP:
            self.advance_journal(Phase.CLEANUP, transactional=transactional)
        try:
            with transaction.atomic() if transactional else nullcontext():
                return self.cleanup(transactional=transactional)
        except (DatabaseError, OSError, RepositoryError) as error:
            self.report_failure(error)
            return False

    @staticmethod
    def worktree_recovery_event() -> RepositoryRecoveryEvent:
        return RepositoryRecoveryEvent(
            operation="branch-update-worktree",
            details={"outcome": "removed damaged worktree"},
        )
