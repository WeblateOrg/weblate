# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from django.conf import settings
from django.contrib.messages import get_messages
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from weblate.trans.models import Component, Unit
from weblate.trans.recovery import (
    checkout_needs_recovery,
    recover_checkout,
    reset_with_recovery,
)
from weblate.trans.tests.test_views import ComponentTestCase
from weblate.trans.tests.utils import RepoTestMixin, clear_users_cache, get_test_actor
from weblate.utils.data import data_path
from weblate.utils.files import REPO_TEMP_DIRNAME, remove_tree
from weblate.utils.state import STATE_FUZZY, STATE_TRANSLATED
from weblate.vcs.base import (
    RepositoryError,
    RepositoryInternalError,
)
from weblate.vcs.git import GitRepository, LocalRepository, SubversionRepository
from weblate.vcs.models import VCS_REGISTRY, GitWorktreeUpdate
from weblate.vcs.worktree import GitUpdateWorktree, Phase, journal_write_connection


class CheckoutPathTest(SimpleTestCase):
    def test_only_local_checkouts_with_recreated_metadata_are_eligible(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout"
            git_dir = root / ".git"
            git_dir.mkdir(parents=True)
            repository = LocalRepository(str(root))
            repository.git_config_update(git_dir / "config", ("core", "bare", "false"))
            self.assertTrue(checkout_needs_recovery(repository))
            self.assertFalse(checkout_needs_recovery(GitRepository(str(root))))

            head = git_dir / "HEAD"
            head.write_text("ref: refs/heads/main\n")
            self.assertFalse(checkout_needs_recovery(repository))
            head.unlink()

            temp_dir = git_dir / REPO_TEMP_DIRNAME
            temp_dir.mkdir()
            pending = temp_dir / "pending"
            pending.touch()
            self.assertFalse(checkout_needs_recovery(repository))
            pending.unlink()
            temp_dir.rmdir()

            config = git_dir / "config"
            with config.open("ab") as handle:
                handle.write(b"[user]\n\tname = Local\n")
            self.assertFalse(checkout_needs_recovery(repository))

    def test_recreated_metadata_with_symlinks_is_ineligible(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout"
            git_dir = root / ".git"
            git_dir.mkdir(parents=True)
            repository = LocalRepository(str(root))
            repository.git_config_update(git_dir / "config", ("core", "bare", "false"))

            linked_root = root.with_name("linked-checkout")
            linked_root.symlink_to(root, target_is_directory=True)
            self.assertFalse(checkout_needs_recovery(LocalRepository(str(linked_root))))

            temp_dir = git_dir / REPO_TEMP_DIRNAME
            temp_dir.symlink_to(root, target_is_directory=True)
            self.assertFalse(checkout_needs_recovery(repository))
            temp_dir.unlink()

            config = git_dir / "config"
            moved_config = config.rename(root / "config")
            config.symlink_to(moved_config)
            self.assertFalse(checkout_needs_recovery(repository))
            config.unlink()
            moved_config.rename(config)

            moved_git_dir = git_dir.rename(root / "metadata")
            git_dir.symlink_to(moved_git_dir, target_is_directory=True)
            self.assertFalse(checkout_needs_recovery(repository))

    def test_reconstruction_requires_absent_checkout_or_git_directory(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout"
            repository = GitRepository(str(root))
            self.assertTrue(repository.checkout_is_missing())
            root.mkdir()
            self.assertTrue(repository.checkout_is_missing())
            git_dir = root / ".git"
            git_dir.mkdir()
            self.assertFalse(repository.checkout_is_missing())
            git_dir.rmdir()
            git_dir.symlink_to("missing-metadata", target_is_directory=True)
            self.assertFalse(repository.checkout_is_missing())

    def test_live_symlinked_checkout_is_not_reconstructed(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "mounted-checkout"
            target.mkdir()
            checkout = root / "checkout"
            checkout.symlink_to(target, target_is_directory=True)
            repository = GitRepository(str(checkout))
            self.assertFalse(repository.checkout_is_missing())

    def test_checkout_diagnosis_checks_local_metadata(self) -> None:
        with TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            GitRepository.create_blank_repository(str(checkout))
            repository = GitRepository(str(checkout))
            self.assertIsNone(repository.diagnose_checkout_error())
            (checkout / ".git" / "index").write_bytes(b"bad")
            self.assertEqual(repository.diagnose_checkout_error(), "checkout_invalid")

    def test_missing_command_checkout_has_recovery_diagnosis(self) -> None:
        with TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "missing"
            with self.assertRaises(RepositoryInternalError) as raised:
                GitRepository._popen(  # ruff: ignore[private-member-access]
                    ["status"], cwd=str(checkout)
                )
        self.assertEqual(raised.exception.code, "repository_checkout_missing")
        self.assertEqual(raised.exception.diagnoses, [{"code": "checkout_missing"}])

    def test_recovery_rejects_escaping_path(self) -> None:
        with TemporaryDirectory() as temporary, self.assertRaises(RepositoryError):
            GitRepository.recovery_checkout_path(Path(temporary), "../outside.po")

    def test_recovery_rejects_symlink_to_git_metadata(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "metadata-alias").symlink_to(".git", target_is_directory=True)
            with self.assertRaises(RepositoryError):
                GitRepository.recovery_checkout_path(root, "metadata-alias/config")

    def test_recovery_allows_internal_symlinks(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "working-files"
            target.mkdir()
            (root / "working-alias").symlink_to(
                "working-files", target_is_directory=True
            )
            self.assertEqual(
                GitRepository.recovery_checkout_path(root, "working-alias/file"),
                root / "working-alias/file",
            )

    def test_recovery_rejects_external_absolute_symlink(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout"
            root.mkdir()
            (root / "external").symlink_to(Path(temporary) / "outside")
            with self.assertRaises(RepositoryError):
                GitRepository.recovery_checkout_path(root, "external")

    def test_recovery_reports_symlink_resolution_loop(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")),
                self.assertRaises(RepositoryError),
            ):
                GitRepository.recovery_checkout_path(root, "loop")

    def test_git_svn_skips_checkout_recovery(self) -> None:
        with TemporaryDirectory() as temporary:
            repository = SubversionRepository(str(Path(temporary) / "missing"))
            component = cast("Component", SimpleNamespace(repository=repository))
            with (
                patch.object(
                    repository,
                    "checkout_is_missing",
                    side_effect=AssertionError("Unexpected checkout validation"),
                ),
                recover_checkout(component) as reconstructed,
            ):
                self.assertFalse(reconstructed)


class CheckoutConfigurationTest(TestCase):
    def test_occupied_checkout_configuration_is_invalid(self) -> None:
        with TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            checkout.write_text("occupied")
            repository = GitRepository(str(checkout))
            with self.assertRaises(RepositoryInternalError) as raised:
                repository.check_config()
        self.assertEqual(raised.exception.code, "repository_checkout_invalid")

    def test_dangling_git_directory_configuration_is_invalid(self) -> None:
        with TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            checkout.mkdir()
            (checkout / ".git").symlink_to("missing-metadata", target_is_directory=True)
            repository = GitRepository(str(checkout))
            with self.assertRaises(RepositoryInternalError) as raised:
                repository.check_config()
        self.assertEqual(raised.exception.code, "repository_checkout_invalid")


class RepositoryRecoveryTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_po_new_base(new_lang="add")

    def create_recovery_link(self) -> Component:
        return self.create_link_existing()

    def test_reset_reapplies_translations_when_worktree_cleanup_fails(self) -> None:
        if self.component.is_repo_local:
            self.skipTest("Requires a Git repository with an upstream branch")
        repository = cast("GitRepository", self.component.repository)
        worktree = GitUpdateWorktree(repository)

        def clear_test_journal() -> None:
            with journal_write_connection() as alias:
                GitWorktreeUpdate.objects.using(alias).filter(
                    pk=repository.lock.name
                ).delete()

        self.addCleanup(clear_test_journal)
        unit = self.get_translation().unit_set.order_by("pk")[0]
        Unit.objects.filter(pk=unit.pk).update(
            target="Reapplied after cleanup failure", state=STATE_TRANSLATED
        )
        with repository.lock:
            revision = repository.get_last_revision().strip()
            worktree.create_journal(repository.get_current_branch(), revision)
            worktree.advance_journal(Phase.PUBLISHING, result=revision)

        with (
            patch.object(
                GitUpdateWorktree,
                "remove_checkout",
                side_effect=OSError("Temporary worktree could not be removed"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertEqual(
            GitWorktreeUpdate.objects.get(pk=repository.lock.name).phase, Phase.CLEANUP
        )
        translation = unit.translation
        translation.component = self.component
        self.assertEqual(
            translation.load_store().find_unit(unit.context, unit.source)[0].target,
            "Reapplied after cleanup failure",
        )
        with repository.lock:
            self.assertFalse(worktree.pending())

    def test_reset_reapply_missing_checkout(self) -> None:
        unit = self.get_translation().unit_set.order_by("pk")[0]
        Unit.objects.filter(pk=unit.pk).update(
            target="Recovered translation", state=STATE_TRANSLATED
        )
        count = self.component.translation_set.count()
        remove_tree(self.component.full_path)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertTrue(cast("GitRepository", self.component.repository).is_valid())
        unit.refresh_from_db()
        self.component.drop_template_store_cache()
        self.assertEqual(unit.target, "Recovered translation")
        self.assertEqual(self.component.translation_set.count(), count)
        translation = unit.translation
        translation.component = self.component
        self.assertEqual(
            translation.load_store().find_unit(unit.context, unit.source)[0].target,
            unit.target,
        )

    def test_discard_does_not_reconstruct_missing_checkout(self) -> None:
        remove_tree(self.component.full_path)
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.assertFalse(self.component.do_reset(self.get_request()))
        clone.assert_not_called()

    def test_missing_git_directory_is_preserved(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        sentinel = path / "untracked-data"
        sentinel.write_text("keep me")
        recovery_root = data_path("repository-recovery") / str(self.component.pk)
        before = set(recovery_root.iterdir()) if recovery_root.exists() else set()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        preserved = set(recovery_root.iterdir()) - before
        self.assertEqual(len(preserved), 1)
        self.assertEqual(
            (next(iter(preserved)) / "untracked-data").read_text(), "keep me"
        )

    def test_dangling_checkout_symlink_is_not_reconstructed(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path)
        path.symlink_to("missing-checkout", target_is_directory=True)
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        clone.assert_not_called()
        self.assertTrue(path.is_symlink())

    def test_live_checkout_symlink_is_not_reconstructed(self) -> None:
        path = Path(self.component.full_path)
        target = path.with_name(f"{path.name}-mounted")
        path.rename(target)
        self.addCleanup(remove_tree, target)
        remove_tree(target / ".git")
        path.symlink_to(target, target_is_directory=True)
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        clone.assert_not_called()
        self.assertTrue(path.is_symlink())

    def test_moved_component_checkout_is_not_reconstructed(self) -> None:
        # The component was renamed while the reset waited for the repository lock
        path = Path(self.component.repository.path)
        moved = path.with_name("moved")
        path.rename(moved)
        Component.objects.filter(pk=self.component.pk).update(slug="moved")
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        clone.assert_not_called()
        self.assertFalse(path.exists())
        self.assertTrue((moved / ".git").is_dir())

    def test_checkout_below_symlink_is_not_reconstructed(self) -> None:
        # The parent directory was replaced by a symlink pointing elsewhere
        path = Path(self.component.repository.path)
        with TemporaryDirectory() as temporary:
            target = Path(temporary) / path.name
            target.mkdir()
            (target / "config").write_text("keep me")
            parent = path.parent.with_name(f"{path.parent.name}-moved")
            path.parent.rename(parent)
            path.parent.symlink_to(temporary, target_is_directory=True)
            try:
                with patch.object(
                    type(self.component.repository), "clone_from"
                ) as clone:
                    self.assertFalse(
                        self.component.do_reset(self.get_request(), keep_changes=True)
                    )
            finally:
                path.parent.unlink()
                parent.rename(path.parent)
            clone.assert_not_called()
            self.assertEqual((target / "config").read_text(), "keep me")
            self.assertEqual(list(target.iterdir()), [target / "config"])

    def test_recovery_can_stage_next_to_checkout(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        before = set(path.parent.iterdir())
        with (
            patch("weblate.trans.recovery.get_repo_temp_dir", return_value=path.parent),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        preserved = set(path.parent.iterdir()) - before
        self.assertEqual(len(preserved), 1)
        self.assertFalse((next(iter(preserved)) / ".git").exists())

    def test_failed_reapply_keeps_original_and_database(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        original_units = list(
            self.component.source_translation.unit_set.order_by("pk").values_list(
                "pk", "source", "target"
            )
        )
        with patch(
            "weblate.trans.models.Component.restore_pending_translation_files",
            side_effect=RepositoryError(1, "Cannot restore file"),
        ):
            request = self.get_request()
            self.assertFalse(self.component.do_reset(request, keep_changes=True))
        self.assertFalse((path / ".git" / "config").exists())
        self.assertFalse((path / ".git").exists())
        self.assertEqual(
            list(
                self.component.source_translation.unit_set.order_by("pk").values_list(
                    "pk", "source", "target"
                )
            ),
            original_units,
        )
        self.assertTrue(
            any(
                "Cannot restore file" in str(message)
                for message in get_messages(request)
            )
        )

    def test_failure_after_replacement_restores_original(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        with (
            self.component.repository.lock.without_recovery(),
            self.component.repository.lock,
            self.assertRaisesMessage(RepositoryError, "later failure"),
            recover_checkout(self.component),
        ):
            self.assertTrue((path / ".git" / "HEAD").exists())
            raise RepositoryError(1, "later failure")
        self.assertFalse((path / ".git").exists())

    def test_missing_checkout_configuration_is_repository_error(self) -> None:
        remove_tree(self.component.full_path)
        raised = self.assertRaises(RepositoryError)
        with raised, self.component.repository.lock:
            self.component.repository.check_config()
        self.assertEqual(raised.exception.diagnoses, [{"code": "checkout_missing"}])

    def test_malformed_config_is_not_reconstructed(self) -> None:
        (Path(self.component.full_path) / ".git" / "config").write_text("[invalid\n")
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        clone.assert_not_called()

    def test_config_directory_is_not_reconstructed(self) -> None:
        config = Path(self.component.full_path) / ".git" / "config"
        config.unlink()
        config.mkdir()
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        clone.assert_not_called()
        self.assertTrue(config.is_dir())

    def test_truncated_index_is_not_reconstructed(self) -> None:
        (Path(self.component.full_path) / ".git" / "index").write_bytes(b"bad")
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.component.do_reset(self.get_request(), keep_changes=True)
        clone.assert_not_called()

    def test_recovery_restores_push_destination(self) -> None:
        if self.component.is_repo_local:
            self.skipTest("Local repository has no push destination")
        push_url = "ssh://git@example.com/project.git"
        self.component.push = push_url
        remove_tree(self.component.full_path)
        with (
            self.component.repository.lock.without_recovery(),
            self.component.repository.lock,
            recover_checkout(self.component) as reconstructed,
        ):
            self.assertTrue(reconstructed)
            self.assertEqual(
                cast("GitRepository", self.component.repository).get_config(
                    "remote.origin.pushurl"
                ),
                push_url,
            )

    def test_missing_origin_is_not_reconstructed(self) -> None:
        if self.component.is_repo_local:
            self.skipTest("Local repository has no origin")
        with self.component.repository.lock:
            self.component.repository.execute(
                ["remote", "remove", "origin"], remote_op="none"
            )
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.component.do_reset(self.get_request(), keep_changes=True)
        clone.assert_not_called()

    def test_wrong_origin_url_is_not_reconstructed(self) -> None:
        if self.component.is_repo_local:
            self.skipTest("Local repository has no origin")
        repository = cast("GitRepository", self.component.repository)
        with repository.lock:
            repository.execute(
                ["remote", "set-url", "origin", "https://example.com/wrong.git"],
                remote_op="none",
            )
        with patch.object(type(self.component.repository), "clone_from") as clone:
            self.component.do_reset(self.get_request(), keep_changes=True)
        clone.assert_not_called()

    def test_recovery_restores_gerrit_remote(self) -> None:
        if self.component.is_repo_local or "gerrit" not in VCS_REGISTRY:
            self.skipTest("Gerrit repository is not available")
        push_url = "ssh://git@example.com/project.git"
        self.component.vcs = "gerrit"
        self.component.push = push_url
        self.component.drop_repository_cache()
        remove_tree(self.component.full_path)
        with (
            self.component.repository.lock.without_recovery(),
            self.component.repository.lock,
            recover_checkout(self.component) as reconstructed,
        ):
            self.assertTrue(reconstructed)
            self.assertEqual(
                cast("GitRepository", self.component.repository).get_config(
                    "remote.gerrit.url"
                ),
                push_url,
            )
            self.assertEqual(
                cast("GitRepository", self.component.repository).get_config(
                    "gitreview.username"
                ),
                "git",
            )

    def test_filesystem_access_failure_does_not_reconstruct(self) -> None:
        with (
            patch.object(
                self.component.repository,
                "checkout_is_missing",
                side_effect=PermissionError("Permission denied"),
            ),
            patch.object(type(self.component.repository), "clone_from") as clone,
        ):
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        clone.assert_not_called()

    def test_clone_failure_leaves_missing_checkout_and_translations(self) -> None:
        original_count = Unit.objects.filter(
            translation__component=self.component
        ).count()
        remove_tree(self.component.full_path)
        with patch.object(
            type(self.component.repository),
            "clone_from",
            side_effect=RepositoryError(1, "Clone failed"),
        ):
            self.assertFalse(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(),
            original_count,
        )
        self.assertFalse(Path(self.component.full_path).exists())

    def test_missing_config_can_be_created_during_configuration(self) -> None:
        config = Path(self.component.full_path) / ".git" / "config"
        config.unlink()
        with self.component.repository.lock:
            self.component.repository.check_config()
        self.assertTrue(config.is_file())
        self.assertEqual(
            cast("GitRepository", self.component.repository).get_config("gc.auto"),
            "0",
        )

    def test_recovery_preserves_linked_translations(self) -> None:
        linked = self.create_recovery_link()
        unit = linked.translation_set.get(language__code="cs").unit_set.order_by("pk")[
            0
        ]
        Unit.objects.filter(pk=unit.pk).update(
            target="Recovered linked translation", state=STATE_TRANSLATED
        )
        remove_tree(self.component.full_path)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Recovered linked translation")
        translation = unit.translation
        self.assertEqual(
            translation.load_store().find_unit(unit.context, unit.source)[0].target,
            unit.target,
        )


class LocalRepositoryRecoveryTest(RepositoryRecoveryTest):
    def create_component(self) -> Component:
        return self.make_local(self.create_tbx())

    def make_local(self, component: Component) -> Component:
        # The shared remote fixture deliberately includes escaping symlinks.
        root = Path(component.full_path)
        for filename in root.rglob("*"):
            if filename.is_symlink() and not filename.resolve().is_relative_to(root):
                filename.unlink()
        Component.objects.filter(pk=component.pk).update(vcs="local", repo="local:")
        component.refresh_from_db()
        component.drop_repository_cache()
        return component

    def create_recovery_link(self) -> Component:
        root = Path(self.component.full_path)
        copytree(root / "tbx", root / "linked-tbx")
        return self.create_link_existing(file_format="tbx", filemask="linked-tbx/*.tbx")

    def test_reset_reapply_with_only_recreated_git_metadata(self) -> None:
        translation = self.get_translation()
        unit = translation.unit_set.order_by("pk")[0]
        Unit.objects.filter(pk=unit.pk).update(
            target="Recovered glossary term", state=STATE_TRANSLATED
        )
        root = Path(self.component.full_path)
        git_dir = root / ".git"
        remove_tree(git_dir)
        (git_dir / REPO_TEMP_DIRNAME).mkdir(parents=True)
        repository = self.component.repository
        repository.check_config()
        original_config = (git_dir / "config").read_bytes()
        sentinel = root / "untracked-data"
        sentinel.write_text("keep me")
        recovery_root = data_path("repository-recovery") / str(self.component.pk)
        before = set(recovery_root.iterdir()) if recovery_root.exists() else set()

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )

        self.assertTrue(LocalRepository.has_initialized_checkout(str(root)))
        self.assertEqual(sentinel.read_text(), "keep me")
        self.component.drop_template_store_cache()
        translation.component = self.component
        self.assertEqual(
            translation.load_store().find_unit(unit.context, unit.source)[0].target,
            "Recovered glossary term",
        )
        (preserved,) = set(recovery_root.iterdir()) - before
        self.assertEqual((preserved / ".git" / "config").read_bytes(), original_config)
        self.assertTrue((preserved / ".git" / REPO_TEMP_DIRNAME).is_dir())
        self.assertEqual((preserved / "untracked-data").read_text(), "keep me")

    def test_missing_required_template_keeps_database(self) -> None:
        linked = self.create_link_existing()
        count = Unit.objects.filter(translation__component=linked).count()
        remove_tree(self.component.full_path)
        request = self.get_request()
        self.assertFalse(self.component.do_reset(request, keep_changes=True))
        self.assertEqual(
            Unit.objects.filter(translation__component=linked).count(), count
        )
        self.assertTrue(
            any(
                "could not reapply" in str(message).lower()
                for message in get_messages(request)
            )
        )

    def test_recovery_keeps_surviving_working_files(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        sentinel = path / "untracked-data"
        sentinel.write_text("keep me")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertEqual(sentinel.read_text(), "keep me")
        repository = cast("GitRepository", self.component.repository)
        self.assertEqual(
            repository.execute(
                ["ls-files", "--error-unmatch", "--", "untracked-data"],
                remote_op="none",
                needs_lock=False,
            ).strip(),
            "untracked-data",
        )
        with repository.lock:
            repository.cleanup_files()
        self.assertEqual(sentinel.read_text(), "keep me")
        self.assertEqual(
            cast("GitRepository", self.component.repository).get_config("user.name"),
            settings.DEFAULT_COMMITER_NAME,
        )

    def test_recovery_keeps_weblate_tmp_working_file(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        working = path / "weblate-tmp" / "note.txt"
        working.parent.mkdir()
        working.write_text("keep me")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertEqual(working.read_text(), "keep me")

    def test_recovery_keeps_readme_symlink(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        sentinel = path / "working-file"
        sentinel.write_text("keep me")
        readme = path / "README.md"
        if readme.exists() or readme.is_symlink():
            readme.unlink()
        readme.symlink_to(sentinel.name)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertTrue(readme.is_symlink())
        self.assertEqual(readme.read_text(), "keep me")

    def test_recovery_keeps_absolute_internal_symlink(self) -> None:
        path = Path(self.component.full_path)
        remove_tree(path / ".git")
        sentinel = path / "working-file"
        sentinel.write_text("keep me")
        link = path / "absolute-link"
        link.symlink_to(sentinel.resolve())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_text(), "keep me")


class LocalTemplateReapplyTest(LocalRepositoryRecoveryTest):
    def create_component(self) -> Component:
        return self.make_local(self.create_json_mono())

    def test_missing_template_entry_keeps_pending_edit(self) -> None:
        unit = self.translation.unit_set.order_by("pk")[0]
        unit.translate(self.user, "Edited translation", STATE_TRANSLATED)

        source_store = self.component.source_translation.load_store()
        target_store = self.translation.load_store()
        source_store.delete_unit(
            source_store.find_unit(unit.context, unit.source)[0].unit
        )
        target_store.delete_unit(
            target_store.find_unit(unit.context, unit.source)[0].unit
        )
        target_store.save()
        source_store.save()
        self.component.drop_template_store_cache()

        self.component.commit_pending("test", None)

        pending_change = unit.pending_changes.get()
        self.assertTrue(pending_change.metadata["blocking_unit"])
        self.assertIn("last_failed", pending_change.metadata)
        unit.refresh_from_db()
        self.assertEqual(unit.state, STATE_FUZZY)


class RemoteSourceRecoveryTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_json_mono()

    def test_recovery_does_not_recreate_strings_removed_upstream(self) -> None:
        unit = self.get_translation().unit_set.order_by("pk")[0]
        filenames = []
        for translation in self.component.translation_set.all():
            if not translation.filename:
                continue
            store = translation.load_store()
            store.delete_unit(store.find_unit(unit.context, unit.source)[0].unit)
            store.save()
            filenames.append(translation.filename)
        with self.component.repository.lock:
            self.component.repository.commit("Remove obsolete strings", files=filenames)
            self.component.repository.push(self.component.push_branch)
        remove_tree(self.component.full_path)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )
        self.component.drop_template_store_cache()
        for translation in self.component.translation_set.all():
            if translation.filename:
                self.assertNotIn(
                    unit.context,
                    {item.context for item in translation.load_store().content_units},
                )


class RepositoryRecoveryTransactionTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        self.clone_test_repos()
        super().setUp()
        clear_users_cache()
        self.addCleanup(clear_users_cache)
        self.component = self.create_component()
        self.path = Path(self.component.full_path)
        remove_tree(self.path / ".git")

    def reset_with_callback(self, *args: object, **kwargs: object) -> str:
        Component.objects.filter(pk=self.component.pk).update(name="Recovered")
        transaction.on_commit(self.fail_followup)
        return self.component.repository.last_revision

    def create_interrupted_publication(self) -> GitUpdateWorktree:
        repository = cast("GitRepository", self.component.repository)
        worktree = GitUpdateWorktree(repository)
        revision = self.component.local_revision.strip()
        with repository.lock.without_recovery(), repository.lock:
            worktree.create_journal(self.component.branch, revision)
            worktree.advance_journal(Phase.PUBLISHING, result=revision)
        return worktree

    def test_failed_reapply_preserves_publication_journal(self) -> None:
        worktree = self.create_interrupted_publication()
        before = GitWorktreeUpdate.objects.get(pk=worktree.repository.lock.name)
        translation = self.component.translation_set.get(language__code="cs")
        filename = self.path / translation.filename
        reset = worktree.repository.reset
        reset_calls = 0

        def reset_with_missing_file() -> None:
            nonlocal reset_calls
            reset()
            reset_calls += 1
            if reset_calls == 1:
                filename.unlink()

        with (
            patch.object(
                worktree.repository, "reset", side_effect=reset_with_missing_file
            ),
            patch.object(
                Component, "can_restore_missing_translation_file", return_value=True
            ),
            patch.object(
                Component,
                "restore_missing_translation_file",
                side_effect=RepositoryError(1, "Could not recreate the file"),
            ) as restore,
            self.assertRaisesMessage(RepositoryError, "Could not reapply translations"),
        ):
            reset_with_recovery(
                self.component, None, get_test_actor(self), keep_changes=True
            )
        restore.assert_called_once()
        self.assertEqual(reset_calls, 2)
        self.assertFalse((self.path / ".git").exists())
        after = GitWorktreeUpdate.objects.get(pk=before.pk)
        self.assertEqual(after.operation_id, before.operation_id)
        self.assertEqual(after.phase, Phase.PUBLISHING)

    def test_successful_reapply_clears_publication_journal_after_commit(self) -> None:
        worktree = self.create_interrupted_publication()
        repository = worktree.repository
        finish_reset = repository.finish_worktree_reset

        def check_commit() -> None:
            self.assertFalse(connection.in_atomic_block)
            self.assertTrue(repository.lock.is_locked)
            self.assertEqual(
                GitWorktreeUpdate.objects.get(pk=repository.lock.name).phase,
                Phase.CLEANUP,
            )
            finish_reset()

        with patch.object(
            repository, "finish_worktree_reset", side_effect=check_commit
        ) as finish:
            self.assertIsNotNone(
                reset_with_recovery(
                    self.component, None, get_test_actor(self), keep_changes=True
                )
            )
        finish.assert_called_once_with()
        self.assertFalse(worktree.pending())

    def test_committed_reconstruction_recovers_without_cleanup_callback(self) -> None:
        worktree = self.create_interrupted_publication()
        repository = worktree.repository
        with repository.lock.without_recovery(), repository.lock:
            worktree.advance_journal(Phase.PUBLISHING, result="1" * 40)
        with patch.object(repository, "finish_worktree_reset"):
            self.assertIsNotNone(
                reset_with_recovery(
                    self.component, None, get_test_actor(self), keep_changes=True
                )
            )
        self.assertEqual(
            GitWorktreeUpdate.objects.get(pk=repository.lock.name).phase, Phase.CLEANUP
        )
        with repository.lock:
            self.assertTrue(repository.is_valid())
            self.assertFalse(worktree.pending())

    @staticmethod
    def fail_followup() -> None:
        msg = "Follow-up failed"
        raise RuntimeError(msg)

    def test_followup_failure_keeps_committed_checkout(self) -> None:
        with (
            patch.object(
                Component,
                "reset_repository_to_remote",
                side_effect=self.reset_with_callback,
            ),
            self.assertRaisesMessage(RuntimeError, "Follow-up failed"),
        ):
            reset_with_recovery(self.component, None, None, keep_changes=True)
        self.component.refresh_from_db()
        self.assertEqual(self.component.name, "Recovered")
        self.assertTrue((self.path / ".git" / "HEAD").exists())
        self.assertTrue(cast("GitRepository", self.component.repository).is_valid())

    def test_commit_failure_restores_original_checkout(self) -> None:
        original_name = self.component.name
        with (
            patch.object(
                Component,
                "reset_repository_to_remote",
                side_effect=self.reset_with_callback,
            ),
            patch.object(
                connection, "_commit", side_effect=IntegrityError("Commit failed")
            ),
            self.assertRaisesMessage(IntegrityError, "Commit failed"),
        ):
            reset_with_recovery(self.component, None, None, keep_changes=True)
        self.component.refresh_from_db()
        self.assertEqual(self.component.name, original_name)
        self.assertFalse((self.path / ".git").exists())

    def test_nested_transaction_does_not_replace_checkout(self) -> None:
        original_name = self.component.name
        with (
            patch.object(type(self.component.repository), "clone_from") as clone,
            self.assertRaisesMessage(
                RuntimeError, "durable atomic block cannot be nested"
            ),
            transaction.atomic(),
        ):
            reset_with_recovery(self.component, None, None, keep_changes=True)
        clone.assert_not_called()
        self.component.refresh_from_db()
        self.assertEqual(self.component.name, original_name)
        self.assertFalse((self.path / ".git").exists())
