# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Mercurial version control system abstraction for Weblate needs."""

from __future__ import annotations

import os.path
import re
import shutil
import stat
from configparser import RawConfigParser
from pathlib import Path
from shutil import which
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import urlparse

from django.conf import settings
from django.utils.translation import gettext, gettext_lazy

from weblate.auth.utils import format_address
from weblate.vcs.base import (
    Repository,
    RepositoryError,
    RepositoryInternalError,
    RepositoryValidationError,
)
from weblate.vcs.ssh import SSH_WRAPPER

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import datetime

    from django_stubs_ext import StrOrPromise

    from weblate.utils.validators import ResolvedRepositoryURL
    from weblate.vcs.base import RawCommitInfo, RemoteOperation, RepositoryRecoveryEvent


VERSION_RE = re.compile(r".*\(version ([^)]*)\).*")
UNSAFE_CONFIG_CHARS_RE = re.compile(r"[\r\n\x00]")
NO_IGNORE_EXTENSION = Path(__file__).with_name("hgext_no_ignore.py")


class HgRepository(Repository):
    """Repository implementation for Mercurial."""

    metadata_dir_name: ClassVar[str] = ".hg"

    BACKUP_METADATA_FILES: ClassVar[frozenset[str]] = frozenset(
        {"bookmarks", "bookmarks.current", "branch", "dirstate", "requires"}
    )
    BACKUP_STORE_FILES: ClassVar[frozenset[str]] = frozenset(
        {"bookmarks", "fncache", "obsstore", "phaseroots", "requires"}
    )
    BACKUP_STORE_DIRS: ClassVar[frozenset[str]] = frozenset({"data", "dh", "meta"})

    _cmd: ClassVar[str] = "rhg" if which("rhg") is not None else "hg"
    _cmd_options: ClassVar[tuple[str, ...]] = (
        "--config",
        "subrepos.allowed=false",
        # Mercurial loads these extensions on its own once .hg/requires lists
        # them, and that file is repository data restored from project backups.
        # Disabling them makes Mercurial refuse such a repository instead.
        "--config",
        "extensions.git=!",
        "--config",
        "extensions.largefiles=!",
        "--config",
        "extensions.lfs=!",
        # A tracked .hgignore can include files outside the checkout.
        "--config",
        f"extensions.weblate_no_ignore={NO_IGNORE_EXTENSION}",
        "--config",
        "extensions.weblate_no_ignore:required=yes",
    )
    _cmd_last_revision: ClassVar[list[str]] = [
        "log",
        "--limit",
        "1",
        "--template",
        "{node}",
    ]
    _cmd_last_remote_revision: ClassVar[list[str]] = [
        "log",
        "--limit",
        "1",
        "--template",
        "{node}",
        "--branch",
        ".",
    ]
    _cmd_list_changed_files: ClassVar[list[str]] = ["status"]
    name: ClassVar[StrOrPromise] = "Mercurial"
    push_label: ClassVar[StrOrPromise] = gettext_lazy(
        "This will push changes to the upstream Mercurial repository."
    )
    req_version: ClassVar[str] = "6.8"
    default_branch: ClassVar[str] = "default"
    ref_to_remote: ClassVar[str] = "head() and branch(.) and not closed() - ."
    ref_from_remote: ClassVar[str] = "outgoing()"
    remote_revset_markers: ClassVar[tuple[str, ...]] = ("remote(", "outgoing(")
    url_prefixes: ClassVar[tuple[str, ...]] = (
        "file://",
        "http://",
        "https://",
        "ssh://",
    )

    @staticmethod
    def sanitize_error_message(errormessage: str) -> str:
        match = re.match(
            r"(.*?does not appear to be an hg repository):", errormessage, re.DOTALL
        )
        if match:
            return match[1]
        return errormessage

    def is_valid(self) -> bool:
        """Check whether this is a valid repository."""
        return os.path.exists(os.path.join(self.path, ".hg", "requires"))

    def validate_checkout(self) -> None:
        """Reject ambiguous metadata before Mercurial can use it."""
        try:
            with os.scandir(self.path) as entries:
                metadata = {
                    entry.name.casefold()
                    for entry in entries
                    if entry.name.casefold() in {".git", ".hg"}
                }
        except (FileNotFoundError, NotADirectoryError):
            return
        if metadata == {".git", ".hg"}:
            raise RepositoryInternalError(
                0,
                "repository_checkout_invalid",
                diagnoses=[{"code": "checkout_invalid"}],
            )

    def cleanup_nested_metadata(self) -> None:
        """Remove nested VCS metadata without following checkout symlinks."""
        if not self.lock.is_locked:
            msg = "Repository operation without lock held!"
            raise RuntimeError(msg)
        self.validate_checkout()
        try:
            metadata = os.stat(os.path.join(self.path, ".hg"), follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            return
        if not stat.S_ISDIR(metadata.st_mode):
            return

        def raise_walk_error(error: OSError) -> None:
            raise error

        for folder, directories, filenames, directory_fd in os.fwalk(
            self.path, follow_symlinks=False, onerror=raise_walk_error
        ):
            for name in directories.copy():
                if name.casefold() not in {".hg", ".git"}:
                    continue
                directories.remove(name)
                if folder == self.path and name == ".hg":
                    continue
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(name, dir_fd=directory_fd)
                else:
                    os.unlink(name, dir_fd=directory_fd)
            for name in filenames:
                if name.casefold() in {".hg", ".git"} and not (
                    folder == self.path and name == ".hg"
                ):
                    os.unlink(name, dir_fd=directory_fd)

    # Recovery removes nested VCS metadata throughout the checkout.
    exclusive_read_recovery = True

    def recover_lock_session(self) -> list[RepositoryRecoveryEvent]:
        try:
            self.cleanup_nested_metadata()
        except OSError as error:
            raise RepositoryError(
                1, gettext("Could not remove nested repository metadata.")
            ) from error
        return super().recover_lock_session()

    @classmethod
    def is_safe_backup_metadata_path(cls, parts: tuple[str, ...]) -> bool:
        """Return whether Mercurial metadata can be restored from a backup."""
        if not parts:
            return False
        if len(parts) == 1:
            return parts[0] in cls.BACKUP_METADATA_FILES
        if parts[0] != "store":
            return False
        if len(parts) == 2:
            return parts[1] in cls.BACKUP_STORE_FILES or parts[1].startswith(
                ("00changelog.", "00manifest.")
            )
        return parts[1] in cls.BACKUP_STORE_DIRS

    @classmethod
    def create_blank_repository(cls, path: str) -> None:
        """Initialize the repository."""
        cls._popen(["init", path])

    def check_config(self) -> None:
        """Check VCS configuration."""
        self.set_config_values(("ui", "ssh", SSH_WRAPPER.filename.as_posix()))

    @classmethod
    def validate_remote_url(cls, url: str) -> ResolvedRepositoryURL | None:
        """Reject URLs that Mercurial interprets as local paths or revsets."""
        if "#" in url:
            raise RepositoryValidationError(0, "repository_url_invalid")
        target = super().validate_remote_url(url)
        if urlparse(url).scheme and not url.startswith(cls.url_prefixes):
            raise RepositoryValidationError(0, "repository_url_parse_invalid")
        return target

    def _clone(self, source: str, target: str, branch: str) -> None:
        """Clone repository."""
        self._popen(["clone", f"--branch={branch}", "--", source, target])

    def get_config(self, section: str, option: str) -> str | None:
        """Read entry from configuration."""
        result = None
        filename = os.path.join(self.path, ".hg", "hgrc")
        config = RawConfigParser()
        config.read(filename)
        if config.has_option(section, option):
            result = config.get(section, option)
        return result

    def set_config_values(self, *values: tuple[str, str, str]) -> None:
        """Set entry in local configuration."""
        if not self.lock.is_locked:
            msg = "Repository operation without lock held!"
            raise RuntimeError(msg)
        self.validate_checkout()
        filename = os.path.join(self.path, ".hg", "hgrc")
        self.set_config_file(filename, *values)

    @staticmethod
    def set_config_file(filename: str | Path, *values: tuple[str, str, str]) -> None:
        if any(
            UNSAFE_CONFIG_CHARS_RE.search(item)
            for section, option, value in values
            for item in (section, option, value)
        ):
            raise RepositoryValidationError(0, "repository_url_invalid")
        config = RawConfigParser()
        config.read(filename)
        changed = False
        for section, option, value in values:
            if not config.has_section(section):
                config.add_section(section)
            if (
                config.has_option(section, option)
                and config.get(section, option) == value
            ):
                continue
            config.set(section, option, value)
            changed = True
        if changed:
            with open(filename, "w", encoding="utf-8") as handle:
                config.write(handle)

    def set_committer(self, name: str, mail: str) -> None:
        """Configure committer name."""
        self.set_config_values(("ui", "username", format_address(name, mail)))

    def reset(self) -> None:
        """Reset working copy to match remote branch."""
        self.set_config_values(("extensions", "strip", ""))
        self.execute(["update", "--clean", "remote(.)"], remote_op="pull")
        if self.needs_push():
            self.execute(["strip", "roots(outgoing())"], remote_op="pull")
        self.clean_revision_cache()

    def reset_to_revision(self, revision: str) -> None:
        """Reset working copy to a local revision."""
        self.set_config_values(("extensions", "strip", ""))
        self.execute(["update", "--clean", revision], remote_op="none")
        self.execute(
            ["strip", f"descendants({revision}) - {revision}"], remote_op="none"
        )
        self.clean_revision_cache()

    def configure_merge(self) -> None:
        """Select the correct merge tool."""
        updates: list[tuple[str, str, str]] = [
            ("ui", "merge", "internal:merge"),
        ]
        merge_driver = self.get_merge_driver("po")
        if merge_driver is not None:
            updates.extend(
                (
                    (
                        "merge-tools",
                        "weblate-merge-gettext-po.executable",
                        merge_driver,
                    ),
                    (
                        "merge-tools",
                        "weblate-merge-gettext-po.args",
                        "$base $local $other $output",
                    ),
                    (
                        "merge-patterns",
                        "**.po",
                        "weblate-merge-gettext-po",
                    ),
                )
            )
        self.set_config_values(*updates)

    def rebase(self, abort: bool = False) -> None:
        """Rebase working copy on top of remote branch."""
        self.set_config_values(("extensions", "rebase", ""))
        if abort:
            self.execute(["rebase", "--abort"], remote_op="none")
        elif self.needs_merge():
            if self.needs_ff():
                self.execute(["update", "--clean", "remote(.)"], remote_op="pull")
            else:
                self.configure_merge()
                try:
                    self.execute(["rebase", "-d", "remote(.)"], remote_op="pull")
                except RepositoryError as error:
                    # Mercurial 3.8 changed error code and output
                    if (
                        error.retcode in {1, 255}
                        and "nothing to rebase" in error.args[0]
                    ):
                        self.execute(
                            ["update", "--clean", "remote(.)"],
                            remote_op="pull",
                        )
                        self.clean_revision_cache()
                        return
                    raise
        self.clean_revision_cache()

    def merge(
        self, abort: bool = False, message: str | None = None, no_ff: bool = False
    ) -> None:
        """Merge remote branch or reverts the merge."""
        if abort:
            self.execute(["update", "--clean", "."], remote_op="none")
        elif self.needs_merge():
            if self.needs_ff() and not no_ff:
                self.execute(["update", "--clean", "remote(.)"], remote_op="pull")
            else:
                self.configure_merge()
                # Fallback to merge
                try:
                    self.execute(["merge", "-r", "remote(.)"], remote_op="pull")
                except RepositoryError as error:
                    if error.retcode == 255:
                        # Nothing to merge
                        self.clean_revision_cache()
                        return
                    raise
                self.execute(["commit", "--message", "Merge"], remote_op="none")
        self.clean_revision_cache()

    @staticmethod
    def get_file_argument(path: str) -> str:
        """Anchor a path so Mercurial parses it as a literal file name."""
        if not path:
            msg = "Mercurial file path can not be empty."
            raise ValueError(msg)
        return os.path.join(os.curdir, path)

    def needs_commit(self, filenames: list[str] | None = None) -> bool:
        """Check whether repository needs commit."""
        if filenames == []:
            return False
        cmd = ["status", "--"]
        if filenames is not None:
            cmd.extend(self.get_file_argument(name) for name in filenames)
        status = self.execute(cmd, remote_op="none", needs_lock=False)
        return bool(status)

    def _get_revision_info(self, revision: str) -> RawCommitInfo:
        """Return dictionary with detailed revision information."""
        template = """
        author_name: {person(author)}
        author_email: {email(author)}
        author: {author}
        authordate: {rfc822date(date)}
        commit_name: {person(author)}
        commit_email: {email(author)}
        commit: {author}
        commitdate: {rfc822date(date)}
        shortrevision: {short(node)}
        message:
        {desc}
        """
        text = self.execute(
            ["log", "--limit", "1", "--template", template, f"--rev={revision}"],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )

        result = {"revision": revision}

        message = []
        header = True

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if not header:
                message.append(line)
                continue
            if line == "message:":
                header = False
                continue
            name, value = line.strip().split(":", 1)
            value = value.strip()
            name = name.lower()
            result[name] = value

        result["message"] = "\n".join(message)
        result["summary"] = message[0] if message else ""

        return cast("RawCommitInfo", result)

    def log_revisions(self, refspec: str) -> list[str]:
        """Return revision log for given refspec."""
        return self.execute(
            ["log", "--template", "{node}\n", f"--rev={refspec}"],
            remote_op=self.get_revset_remote_op(refspec),
            needs_lock=False,
            merge_err=False,
        ).splitlines()

    @classmethod
    def get_revset_remote_op(cls, refspec: str) -> RemoteOperation:
        """Determine whether a revset can contact the configured remote."""
        if any(marker in refspec for marker in cls.remote_revset_markers):
            return "pull"
        return "none"

    def needs_ff(self) -> bool:
        """
        Check whether repository needs a fast-forward to upstream.

        Checks whether the path to the upstream is linear.
        """
        return bool(self.log_revisions(".::remote(.) - ."))

    @classmethod
    def _get_version(cls) -> str:
        """Return VCS program version."""
        output = cls._popen(["version", "-q"], merge_err=False)
        matches = VERSION_RE.match(output)
        if matches is None:
            msg = f"Could not parse version string: {output}"
            raise OSError(msg)
        return matches.group(1)

    def commit(
        self,
        message: str,
        author: str | None = None,
        timestamp: datetime | None = None,
        files: list[str] | None = None,
    ) -> bool:
        """Create new revision."""
        if files == []:
            return False
        # Mercurial scans global options before parsing command option values.
        cmd = ["commit", f"--message={message}"]
        if author is not None:
            cmd.append(f"--user={author}")
        if timestamp is not None:
            cmd.append(f"--date={timestamp.ctime()}")

        # Add files one by one, this has to deal with
        # removed, untracked and non existing files
        commit_files = []
        if files is not None:
            for name in files:
                file_argument = self.get_file_argument(name)
                try:
                    self.execute(["add", "--", file_argument], remote_op="none")
                except RepositoryError:
                    try:
                        self.execute(["remove", "--", file_argument], remote_op="none")
                    except RepositoryError:
                        continue
                commit_files.append(file_argument)

        if commit_files:
            cmd.extend(["--", *commit_files])

        # Bail out if there is nothing to commit.
        # This can easily happen with squashing and reverting changes.
        if not self.needs_commit(files):
            return False

        # Execute it
        self.execute(cmd, remote_op="none")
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
        self.execute(
            [
                "remove",
                "--force",
                "--",
                *(self.get_file_argument(name) for name in files),
            ],
            remote_op="none",
        )
        self.commit(message, author, files=files + (extra_commit_files or []))

    def configure_remote(
        self, pull_url: str, push_url: str, branch: str, fast: bool = True
    ) -> None:
        """Configure remote repository."""
        self.validate_checkout()
        old_pull = self.get_config("paths", "default")
        old_push = self.get_config("paths", "default-push")

        updates: list[tuple[str, str, str]] = [
            # We enable some necessary extensions here
            ("extensions", "strip", ""),
            ("extensions", "rebase", ""),
            ("experimental", "evolution", "all"),
            ("phases", "publish", "False"),
        ]

        if old_pull != pull_url:
            # No origin existing or URL changed?
            updates.append(("paths", "default", pull_url))

        if old_push != push_url:
            updates.append(("paths", "default-push", push_url))

        self.set_config_values(*updates)
        self.set_committer(
            settings.DEFAULT_COMMITER_NAME, settings.DEFAULT_COMMITER_EMAIL
        )

        self.branch = branch

    def on_branch(self, branch: str) -> bool:
        return (
            branch
            == self.execute(["branch"], remote_op="none", merge_err=False).strip()
        )

    def configure_branch(self, branch: str) -> None:
        """Configure repository branch."""
        if not self.on_branch(branch):
            escaped = branch.replace("\\", "\\\\").replace("'", "\\'")
            self.execute(["update", "--", f"revset('{escaped}')"], remote_op="none")
        self.branch = branch

    def describe(self) -> str:
        """Verbosely describes current revision."""
        return self.execute(
            [
                "log",
                "-r",
                ".",
                "--template",
                "{latesttag}-{latesttagdistance}-{node|short}",
            ],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        ).strip()

    def push(self, branch: str) -> None:
        """Push given branch to remote repository."""
        try:
            self.execute(["push", f"--branch={self.branch}"], remote_op="push")
        except RepositoryError as error:
            if error.retcode == 1:
                # No changes found
                return
            raise

    def get_file(self, path: str, revision: str) -> str:
        """Return content of file at given revision."""
        return self.execute(
            ["cat", f"--rev={revision}", "--", self.get_file_argument(path)],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )

    def remove_stale_branches(self) -> None:
        """Remove stale branches and tags from the repository."""
        return

    def cleanup_files(self) -> None:
        """Remove not tracked files from the repository."""
        self.set_config_values(("extensions", "purge", ""))
        self.execute(["purge"], remote_op="none")

    def update_remote(self) -> None:
        """Update remote repository."""
        self.execute(["pull", f"--branch={self.branch}"], remote_op="pull")
        self.clean_revision_cache()

    def parse_changed_files(self, lines: list[str]) -> Iterator[str]:
        """Parse output with changed files."""
        # Strip action prefix we do not use
        yield from (line[2:] for line in lines)

    def list_changed_files(self, refspec: str) -> list[str]:
        try:
            lines = self.execute(
                [*self._cmd_list_changed_files, f"--rev={refspec}"],
                remote_op="none",
                needs_lock=False,
                merge_err=False,
            ).splitlines()
            return list(self.parse_changed_files(lines))
        except RepositoryError as error:
            if error.retcode == 255:
                # Empty revision set
                return []
            raise

    @classmethod
    def global_setup(cls) -> None:
        """Perform global settings."""
        if cls._cmd == "rhg":
            cls.set_config_file(
                Path.home() / ".hgrc",
                ("rhg", "fallback-executable", "hg"),
                ("rhg", "on-unsupported", "fallback"),
            )

    def show(self, revision: str) -> str:
        return self.execute(
            ["diff", f"--change={revision}"],
            remote_op="none",
            needs_lock=False,
            merge_err=False,
        )
