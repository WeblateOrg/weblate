# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import errno
import os
import tempfile
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Never, cast
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import File
from django.test import SimpleTestCase

from weblate.utils.files import (
    REPO_TEMP_DIRNAME,
    PathMatchBudget,
    PathMatchLimitError,
    _realpath_allow_missing,
    bounded_glob,
    get_archive_vcs_metadata_members,
    get_repo_temp_dir,
    is_excluded,
    is_managed_vcs_metadata_path,
    is_path_within_directory,
    is_unsafe_path,
    match_path_pattern,
    read_file_bytes,
    remove_tree,
    resolve_path,
    should_skip,
)
from weblate.utils.unittest import tempdir_setting

if TYPE_CHECKING:
    from collections.abc import Iterator


class BoundedGlobTest(SimpleTestCase):
    def setUp(self) -> None:
        # enterContext closes the temporary directory during test cleanup.
        # pylint: disable-next=consider-using-with
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "locale").mkdir()
        for name in ("cs.po", "de.po", ".hidden.po", "[en].po"):
            (self.root / "locale" / name).touch()

    def matches(self, pattern: str) -> set[str]:
        return {
            str(Path(path).relative_to(self.root))
            for path in bounded_glob(str(self.root), pattern, budget=PathMatchBudget())
        }

    def test_masks(self) -> None:
        cases = {
            "locale/*.po": {"locale/cs.po", "locale/de.po", "locale/[en].po"},
            "*/c?.po": {"locale/cs.po"},
            "locale/[cd]*.po": {"locale/cs.po", "locale/de.po"},
            "locale/[[]en[]].po": {"locale/[en].po"},
            "locale/.*.po": {"locale/.hidden.po"},
            "locale/cs.po": {"locale/cs.po"},
            "locale/**.po": {"locale/cs.po", "locale/de.po", "locale/[en].po"},
            "**/cs.po": {"locale/cs.po"},
            "missing/*.po": set(),
        }
        for pattern, expected in cases.items():
            with self.subTest(pattern=pattern):
                self.assertEqual(self.matches(pattern), expected)

    def test_safe_aliases_and_cycles(self) -> None:
        (self.root / "alias").symlink_to("locale", target_is_directory=True)
        (self.root / "other").symlink_to("locale", target_is_directory=True)
        (self.root / "locale" / "cycle").symlink_to("..", target_is_directory=True)
        self.assertEqual(
            self.matches("*/cs.po"),
            {"locale/cs.po", "alias/cs.po", "other/cs.po"},
        )
        self.assertEqual(self.matches("locale/cycle/*/cs.po"), set())

    def test_unsafe_and_dangling_links(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "cs.po").touch()
            (self.root / "outside").symlink_to(outside, target_is_directory=True)
            (self.root / "dangling").symlink_to("missing")
            (self.root / ".git").mkdir()
            (self.root / ".git" / "cs.po").touch()
            (self.root / "metadata").symlink_to(".git", target_is_directory=True)
            for pattern in ("outside/*.po", "dangling", "metadata/*.po", ".git/*.po"):
                with self.subTest(pattern=pattern):
                    self.assertEqual(self.matches(pattern), set())

    def test_work_limit_counts_nonmatches(self) -> None:
        budget = PathMatchBudget(max_work=3)
        with self.assertRaisesMessage(PathMatchLimitError, "work limit"):
            bounded_glob(str(self.root), "locale/*.missing", budget=budget)
        self.assertEqual(budget.work, 4)

    def test_intermediate_wildcard_skips_files(self) -> None:
        # Templates next to language directories, as in locale/<name>.pot
        # with locale/*/<name>.po, must not be visited one by one.
        for number in range(200):
            (self.root / "locale" / f"template{number}.pot").touch()
        (self.root / "locale" / "pl").mkdir()
        (self.root / "locale" / "pl" / "app.po").touch()
        budget = PathMatchBudget(max_work=250)
        self.assertEqual(
            bounded_glob(str(self.root), "locale/*/app.po", budget=budget),
            [str(self.root / "locale" / "pl" / "app.po")],
        )
        self.assertLess(budget.work, 250)

    def test_limit_does_not_return_partial_matches(self) -> None:
        with self.assertRaises(PathMatchLimitError):
            bounded_glob(
                str(self.root), "locale/*.po", budget=PathMatchBudget(max_work=4)
            )

    def test_deadline_and_iterator_cleanup(self) -> None:
        budget = PathMatchBudget(deadline=10)
        iterator = os.scandir(self.root / "locale")
        self.addCleanup(iterator.close)

        def open_directory(directory: Path) -> Iterator[os.DirEntry[str]]:
            self.assertEqual(directory, self.root / "locale")
            clock.return_value = 11
            return iterator

        with (
            patch("weblate.utils.files.monotonic", return_value=0) as clock,
            patch("weblate.utils.files.os.scandir", side_effect=open_directory),
            self.assertRaisesMessage(PathMatchLimitError, "deadline"),
        ):
            bounded_glob(str(self.root), "locale/*.po", budget=budget)
        # A closed scandir iterator yields no further entries.
        self.assertEqual(list(iterator), [])

    def test_narrow_literal_prefix(self) -> None:
        with patch("weblate.utils.files.os.scandir", wraps=os.scandir) as scandir:
            self.assertEqual(self.matches("locale/cs.po"), {"locale/cs.po"})
        scandir.assert_not_called()

    def test_symlinked_repository_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "checkout"
            root.symlink_to(self.root, target_is_directory=True)
            self.assertEqual(
                bounded_glob(str(root), "locale/cs.po", budget=PathMatchBudget()),
                [str(root / "locale/cs.po")],
            )

    def test_missing_repository_root(self) -> None:
        self.assertEqual(
            bounded_glob(str(self.root / "missing"), "*.po", budget=PathMatchBudget()),
            [],
        )


class MatchPathPatternTest(SimpleTestCase):
    def test_patterns(self) -> None:
        cases = (
            ("src/app.py", "src/*.py", True),
            ("src/app.py", "*.py", True),
            ("src/app.py", "app.py", True),
            ("lib/src/app.py", "src/*.py", True),
            ("src/lib/app.py", "src/*.py", False),
            ("src/lib/app.py", "src/**/*.py", True),
            ("src/app.py", "src/**/*.py", False),
            ("src/app.py", "s?c/[a-c]pp.py", True),
            ("src/app.py", "s?c/[!a-c]pp.py", False),
            ("src/.hidden.py", "src/*.py", True),
            ("src/App.py", "src/app.py", False),
            ("app.py", "src/*.py", False),
            ("src/app.py", "./src//*.py", True),
            ("src/app.py", "/src/*.py", False),
            ("src/app.py", "", False),
        )
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertIs(match_path_pattern(path, pattern), expected)

    def test_repeated_wildcards(self) -> None:
        # PurePosixPath.match backtracks exponentially on these
        name = "pack-7f3a9d1c5b8e2046a1d3c5e7f9b0a2c4d6e8f0a1.idx"
        self.assertFalse(
            match_path_pattern(f".git/objects/pack/{name}", "*?" * 20 + "Z")
        )
        self.assertTrue(match_path_pattern(f".git/objects/pack/{name}", "*?" * 20))


class FilesTestCase(SimpleTestCase):
    @tempdir_setting("DATA_DIR")
    def test_remove(self, callback=None) -> None:
        target = os.path.join(settings.DATA_DIR, "test")
        nested = os.path.join(target, "nested")
        filename = os.path.join(target, "file")
        os.makedirs(target)
        os.makedirs(nested)
        Path(filename).write_text("test", encoding="utf-8")
        if callback:
            callback(target, nested, filename)
        remove_tree(target)
        self.assertFalse(os.path.exists(target))

    def test_remove_readonly(self) -> None:
        def callback_readonly(target, nested, filename) -> None:
            os.chmod(target, 0)

        self.test_remove(callback_readonly)

    def test_remove_nested(self) -> None:
        def callback_readonly(target, nested, filename) -> None:
            os.chmod(nested, 0)

        self.test_remove(callback_readonly)

    def test_remove_nonempty_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "upload"
            target.mkdir()
            error = OSError(errno.ENOTEMPTY, "Directory not empty", str(target))
            with (
                patch("weblate.utils.files.os.rmdir", side_effect=error) as rmdir,
                patch("weblate.utils.files.os.chmod") as chmod,
                self.assertRaises(OSError) as raised,
            ):
                remove_tree(target)
            self.assertIs(raised.exception, error)
            rmdir.assert_called_once()
            chmod.assert_not_called()

    def test_remove_persistent_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "upload"
            target.mkdir()
            error = PermissionError(errno.EACCES, "Permission denied", str(target))
            with (
                patch("weblate.utils.files.os.open", side_effect=error) as open_dir,
                self.assertRaises(PermissionError) as raised,
            ):
                remove_tree(target)
            self.assertIs(raised.exception, error)
            self.assertEqual(open_dir.call_count, 2)

    def test_read_file_bytes_rejects_oversized_file(self) -> None:
        with self.assertRaisesMessage(ValidationError, "Uploaded file is too big."):
            read_file_bytes(File(BytesIO(b"test"), name="test.bin"), max_size=3)

    def test_read_file_bytes_rejects_oversized_file_without_size(self) -> None:
        class FileWithoutSize(BytesIO):
            @property
            def size(self) -> Never:
                raise AttributeError

        with self.assertRaisesMessage(ValidationError, "Uploaded file is too big."):
            read_file_bytes(cast("File", FileWithoutSize(b"test")), max_size=3)

    def test_read_file_bytes_resets_position_to_start(self) -> None:
        filelike = File(BytesIO(b"test"), name="test.bin")
        filelike.seek(2)

        self.assertEqual(read_file_bytes(filelike, max_size=10), b"test")
        self.assertEqual(filelike.tell(), 0)

    def test_is_excluded_rejects_path_traversal_and_absolute_paths(self) -> None:
        self.assertTrue(is_excluded("../outside.po"))
        self.assertTrue(is_excluded("/etc/passwd"))
        self.assertTrue(is_excluded(r"C:\temp\escape.po"))

    def test_is_excluded_allows_regular_relative_paths(self) -> None:
        self.assertFalse(is_excluded("locale/cs/messages.po"))

    def test_is_excluded_rejects_casefolded_paths(self) -> None:
        for path in (
            ".GIT/config",
            ".Git/CONFIG",
            "nested/.gIt/config",
            ".HG/HGRC",
            r"nested\.Hg\hgrc",
        ):
            with self.subTest(path=path):
                self.assertTrue(is_excluded(path))

    def test_managed_metadata_paths_are_excluded(self) -> None:
        for name in (".git", ".hg"):
            for spelling in (name, name.upper(), name.lower(), name.title()):
                for path in (
                    spelling,
                    f"{spelling}.",
                    f"{spelling} ",
                    f"{spelling}. ",
                    f"nested/{spelling}/data",
                    f"nested/{spelling}./data",
                    f"nested\\{spelling}\\data",
                    f"nested\\{spelling} \\data",
                ):
                    with self.subTest(path=path):
                        self.assertTrue(is_managed_vcs_metadata_path(path))
                        self.assertTrue(is_excluded(path))

    def test_archive_vcs_metadata_members(self) -> None:
        metadata = (
            ".svn/entries",
            ".bzr/README",
            "CVS/Root",
            "CVS/Entries/file",
            "CVSROOT/passwd",
            "_darcs/patches",
            "RCS/foo,v",
            "SCCS/s.foo",
            "_FOSSIL_",
            ".fslckout",
            "_MTN/options",
            ".pijul/changes/one",
            ".pc/patch.diff/file",
            "BitKeeper/etc/config",
            "ChangeSet/1.1",
        )
        ordinary = (
            "CVS/translation.po",
            "CVSROOT/translation.po",
            "RCS/translation.po",
            "SCCS/translation.po",
            "ChangeSet/translation.po",
            "BK/current",
        )

        excluded = get_archive_vcs_metadata_members(metadata)

        self.assertEqual(excluded, frozenset(path.casefold() for path in metadata))
        self.assertEqual(get_archive_vcs_metadata_members(ordinary), frozenset())

    def test_archive_vcs_metadata_members_normalizes_ntfs_suffixes(self) -> None:
        metadata = (
            ".svn./entries",
            "nested/.BZR /README",
            "nested\\CVS.\\Root",
        )

        self.assertEqual(
            get_archive_vcs_metadata_members(metadata),
            frozenset((".svn/entries", "nested/.bzr/readme", "nested/cvs/root")),
        )

    def test_archive_vcs_metadata_members_many_roots(self) -> None:
        paths = tuple(
            path
            for index in range(10_000)
            for path in (f"root-{index}/.svn/entries", f"root-{index}/regular.po")
        )

        excluded = get_archive_vcs_metadata_members(paths)

        self.assertEqual(len(excluded), 10_000)
        self.assertNotIn("root-9999/regular.po", excluded)

    def test_archive_vcs_metadata_members_deep_path(self) -> None:
        prefix = "/".join("d" for _index in range(5_000))
        metadata = f"{prefix}/.svn/entries"
        ordinary = f"{prefix}/regular.po"

        excluded = get_archive_vcs_metadata_members((metadata, ordinary))

        self.assertEqual(excluded, frozenset((metadata,)))

    def test_is_excluded_preserves_mixed_case_excludes(self) -> None:
        self.assertTrue(is_excluded(".DS_Store"))
        self.assertTrue(is_excluded("__MACOSX/metadata"))

    def test_is_excluded_allows_similar_names(self) -> None:
        for path in (
            ".gitignore",
            ".gitignore. ",
            ".hgignore",
            "docs/.gitish/config",
            "docs/.git\N{NO-BREAK SPACE}/config",
            "CVS-backup/Root",
            ".svnignore",
            "docs/my_darcs/file",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_excluded(path))
                self.assertFalse(is_managed_vcs_metadata_path(path))

    def test_is_unsafe_path(self) -> None:
        self.assertTrue(is_unsafe_path("../outside.po"))
        self.assertTrue(is_unsafe_path("/etc/passwd"))
        self.assertTrue(is_unsafe_path(r"C:\temp\escape.po"))
        self.assertFalse(is_unsafe_path("build/translation.txt"))

    def test_is_managed_vcs_metadata_path(self) -> None:
        for path in (
            ".git/config",
            "path/.hg/hgrc",
            ".GIT/CONFIG",
            r"path\.Hg\hgrc",
        ):
            with self.subTest(path=path):
                self.assertTrue(is_managed_vcs_metadata_path(path))
        self.assertFalse(is_managed_vcs_metadata_path("build/translation.txt"))
        self.assertFalse(is_managed_vcs_metadata_path("node_modules/translation.txt"))
        self.assertFalse(is_managed_vcs_metadata_path("docs/.gitish/config"))
        self.assertFalse(is_managed_vcs_metadata_path(".svn/wc.db"))
        self.assertFalse(is_managed_vcs_metadata_path("path/CVS/Root"))
        self.assertFalse(is_managed_vcs_metadata_path("docs/.svnignore"))
        self.assertFalse(is_managed_vcs_metadata_path("docs/.bzrignore"))

    def test_is_path_within_directory_accepts_descendants(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = os.path.join(tempdir, "repo")
            nested_path = os.path.join(repo_path, "locale", "cs.po")
            os.makedirs(os.path.dirname(nested_path))
            Path(nested_path).write_text("test", encoding="utf-8")

            self.assertTrue(is_path_within_directory(nested_path, repo_path))

    def test_is_path_within_directory_rejects_prefix_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path = os.path.join(tempdir, "repo")
            outside_path = os.path.join(tempdir, "repo_outside", "secrets.po")
            os.makedirs(repo_path)
            os.makedirs(os.path.dirname(outside_path))
            Path(outside_path).write_text("test", encoding="utf-8")

            self.assertFalse(is_path_within_directory(outside_path, repo_path))

    @staticmethod
    def create_unresolvable_symlink(tempdir: str) -> tuple[str, str]:
        """Create a symlink escaping the repository stored beyond PATH_MAX."""
        repo_path = os.path.join(tempdir, "repo")
        outside_path = os.path.join(tempdir, "outside")
        os.makedirs(repo_path)
        os.makedirs(outside_path)
        Path(outside_path, "secrets.po").write_text("test", encoding="utf-8")
        # Deep enough to exceed PATH_MAX regardless of the temporary directory.
        # Keep each link target below macOS's shorter symlink target limit.
        parts = ["d" * 238] * 17
        link_indices = range(2, len(parts) - 1, 3)
        fd = os.open(repo_path, os.O_RDONLY)
        try:
            for index, part in enumerate(parts):
                os.mkdir(part, dir_fd=fd)
                child = os.open(part, os.O_RDONLY, dir_fd=fd)
                os.close(fd)
                fd = child
                if index in link_indices:
                    target = "/".join(parts[index + 1 : index + 4])
                    if index + 4 < len(parts):
                        target += "/next"
                    os.symlink(target, "next", dir_fd=fd)
            os.symlink("../" * len(parts) + "../outside", "L" * 250, dir_fd=fd)
        finally:
            os.close(fd)
        # The kernel follows shorter links while the resolved path exceeds PATH_MAX.
        os.symlink("/".join(parts[:3]), os.path.join(repo_path, "short"))
        return repo_path, os.path.join(
            repo_path, "short", "next", "L" * 250, "secrets.po"
        )

    def test_is_path_within_directory_rejects_unresolvable_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo_path, filename = self.create_unresolvable_symlink(tempdir)

            self.assertTrue(os.path.exists(filename))
            self.assertFalse(is_path_within_directory(filename, repo_path))

    def test_resolve_path(self) -> None:
        for resolve in (resolve_path, _realpath_allow_missing):
            with (
                self.subTest(resolve=resolve.__name__),
                tempfile.TemporaryDirectory() as tempdir,
            ):
                repo_path, filename = self.create_unresolvable_symlink(tempdir)
                repo_path = os.path.realpath(repo_path)
                os.symlink("loop", os.path.join(repo_path, "loop"))
                os.symlink("missing/target", os.path.join(repo_path, "dangling"))
                os.symlink("missing/../target", os.path.join(repo_path, "ambiguous"))

                with self.assertRaises(OSError):
                    resolve(filename)
                with self.assertRaises(OSError):
                    resolve(os.path.join(repo_path, "loop", "cs.po"))
                self.assertEqual(
                    os.fspath(resolve(os.path.join(repo_path, "locale", "cs.po"))),
                    os.path.join(repo_path, "locale", "cs.po"),
                )
                self.assertEqual(
                    os.fspath(resolve(os.path.join(repo_path, "dangling", "cs.po"))),
                    os.path.join(repo_path, "missing", "target", "cs.po"),
                )
                with self.assertRaises(FileNotFoundError):
                    resolve(os.path.join(repo_path, "missing", "..", "cs.po"))
                with self.assertRaises(FileNotFoundError):
                    resolve(os.path.join(repo_path, "ambiguous", "cs.po"))

    def test_resolve_path_walks_missing_suffix_once(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            path = os.path.join(
                os.path.realpath(tempdir), "missing", *("nested" for _ in range(200))
            )
            with patch("weblate.utils.files.os.lstat", wraps=os.lstat) as lstat:
                self.assertEqual(resolve_path(path), Path(path))
            self.assertLess(lstat.call_count, 10)

    def test_should_skip_rejects_prefix_collision(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            self.settings(
                DATA_DIR=os.path.join(tempdir, "data"),
            ),
        ):
            location = os.path.join(tempdir, "weblate-other", "locale", "django.po")
            os.makedirs(os.path.dirname(location))
            Path(location).write_text("test", encoding="utf-8")

            self.assertTrue(should_skip(location))

    def test_get_repo_temp_dir_prefers_explicit_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = Path(tempdir) / "repo"
            locale = repo / "locale"
            locale.mkdir(parents=True)
            (repo / ".git").mkdir()
            filename = locale / "cs.po"
            temp_dir = repo / ".git" / REPO_TEMP_DIRNAME

            self.assertEqual(
                get_repo_temp_dir(filename, temp_dir=temp_dir),
                temp_dir,
            )

    def test_get_repo_temp_dir_does_not_create_unused_target_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = Path(tempdir) / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            filename = repo / "locale" / "cs.po"
            temp_dir = repo / ".git" / REPO_TEMP_DIRNAME

            self.assertEqual(
                get_repo_temp_dir(filename, temp_dir=temp_dir),
                temp_dir,
            )
            self.assertTrue(temp_dir.is_dir())
            self.assertFalse(filename.parent.exists())

    def test_get_repo_temp_dir_avoids_cross_device_explicit_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = Path(tempdir) / "repo"
            locale = repo / "locale"
            locale.mkdir(parents=True)
            (repo / ".git").mkdir()
            filename = locale / "docs.pot"
            temp_dir = repo / ".git" / REPO_TEMP_DIRNAME
            resolved_locale = locale.resolve(strict=False)
            resolved_temp_dir = temp_dir.resolve(strict=False)

            def fake_get_path_device_id(path: Path) -> int | None:
                resolved = path.resolve(strict=False)
                if resolved == resolved_locale:
                    return 1
                if resolved == resolved_temp_dir:
                    return 2
                return None

            with patch(
                "weblate.utils.files._get_path_device_id",
                side_effect=fake_get_path_device_id,
            ):
                self.assertEqual(
                    get_repo_temp_dir(filename, temp_dir=temp_dir).resolve(
                        strict=False
                    ),
                    resolved_locale,
                )

    def test_get_repo_temp_dir_avoids_unknown_explicit_device(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = Path(tempdir) / "repo"
            locale = repo / "locale"
            locale.mkdir(parents=True)
            (repo / ".git").mkdir()
            filename = locale / "docs.pot"
            temp_dir = repo / ".git" / REPO_TEMP_DIRNAME
            resolved_locale = locale.resolve(strict=False)
            resolved_temp_dir = temp_dir.resolve(strict=False)

            def fake_get_path_device_id(path: Path) -> int | None:
                resolved = path.resolve(strict=False)
                if resolved == resolved_locale:
                    return 1
                if resolved == resolved_temp_dir:
                    return None
                return 1

            with patch(
                "weblate.utils.files._get_path_device_id",
                side_effect=fake_get_path_device_id,
            ):
                self.assertEqual(
                    get_repo_temp_dir(filename, temp_dir=temp_dir).resolve(
                        strict=False
                    ),
                    resolved_locale,
                )
