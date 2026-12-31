# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for management views."""

from __future__ import annotations

import os.path
import pathlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import TYPE_CHECKING, ClassVar, Never, cast
from unittest.mock import patch
from urllib.parse import urlparse

from django.contrib.admin.models import DELETION, LogEntry
from django.core import mail
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.db.models.signals import post_save
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from lxml.html import fromstring

from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
from weblate.auth.data import SELECTION_ALL, SELECTION_MANUAL
from weblate.auth.models import (
    Group,
    Role,
    TeamMembership,
    User,
    validate_component_deletion,
)
from weblate.gitexport.models import get_export_url
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.forms import ComponentRenameForm
from weblate.trans.models import (
    Announcement,
    Category,
    Component,
    ComponentList,
    Project,
    Translation,
)
from weblate.trans.models.component import ComponentLink, ComponentQuerySet
from weblate.trans.tasks import category_removal, component_removal
from weblate.trans.tests.test_views import ViewTestCase
from weblate.trans.tests.utils import get_optional_path, get_test_actor
from weblate.trans.views.settings import locked_for_rename
from weblate.utils.change_origin import acting_user_context
from weblate.utils.data import data_dir
from weblate.utils.files import remove_tree
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.vcs.base import RepositoryLock
from weblate.vcs.models import GitWorktreeUpdate
from weblate.vcs.worktree import GitUpdateWorktree, Phase, journal_write_connection
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Generator

    from weblate.vcs.git import GitRepository


class ProjectSaveTransactionTest(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        # enterContext keeps the directory alive until test cleanups run.
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.enterContext(override_settings(DATA_DIR=directory))
        self.project = Project.objects.create(
            name="Save transaction", slug="save-transaction", web="https://example.com/"
        )

        self.enterContext(acting_user_context(get_test_actor(self)))

    def test_concurrent_slug_updates_preserve_both_checkouts(self) -> None:
        other = Project.objects.create(name="Other project", slug="other-project")
        projects = {project.pk: project for project in (self.project, other)}
        old_paths = {
            pk: pathlib.Path(project.full_path) for pk, project in projects.items()
        }
        for pk, path in old_paths.items():
            (path / "probe.txt").write_text(projects[pk].name)

        ready = Barrier(2, timeout=10)
        actor = get_test_actor(self)

        def rename(pk: int, slug: str) -> bool:
            try:
                project = Project.objects.get(pk=pk)
                project.slug = slug
                ready.wait()
                with acting_user_context(actor):
                    project.save(update_fields=["slug"])
            except IntegrityError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(rename, self.project.pk, "Shared-path")
            second = pool.submit(rename, other.pk, "shared-path")
            self.assertCountEqual(
                [first.result(timeout=20), second.result(timeout=20)], [True, False]
            )

        self.assertEqual(Project.objects.filter(slug__iexact="shared-path").count(), 1)
        for project in Project.objects.filter(pk__in=projects):
            path = pathlib.Path(project.full_path)
            self.assertEqual((path / "probe.txt").read_text(), project.name)
            self.assertEqual(
                old_paths[project.pk].exists(), old_paths[project.pk] == path
            )

    def test_failed_setup_discards_audit_without_outer_transaction(self) -> None:
        self.assertFalse(connection.in_atomic_block)
        changes = self.project.change_set.count()
        self.project.access_control = Project.ACCESS_PRIVATE
        with (
            patch.object(Role.objects, "get", side_effect=RuntimeError("missing role")),
            self.assertRaisesMessage(RuntimeError, "missing role"),
        ):
            self.project.save(update_fields=["access_control"])
        self.assertEqual(self.project.change_set.count(), changes)
        self.assertEqual(
            Project.objects.get(pk=self.project.pk).access_control,
            Project.ACCESS_PUBLIC,
        )
        self.project.save(update_fields=["access_control"])
        self.assertEqual(self.project.change_set.count(), changes + 1)

    def test_commit_callback_failure_keeps_committed_repository_move(self) -> None:
        def fail_callback() -> Never:
            msg = "commit callback failed"
            raise RuntimeError(msg)

        def register_failure(sender, **kwargs) -> None:
            transaction.on_commit(fail_callback, using=kwargs["using"])

        post_save.connect(register_failure, sender=Project)
        self.addCleanup(post_save.disconnect, register_failure, sender=Project)
        old_path = pathlib.Path(self.project.full_path)
        (old_path / "probe.txt").write_text("repository contents")
        self.project.slug = "committed-rename"
        with self.assertRaisesMessage(RuntimeError, "commit callback failed"):
            self.project.save(update_fields=["slug"])
        persisted = Project.objects.get(pk=self.project.pk)
        self.assertEqual(persisted.slug, "committed-rename")
        self.assertFalse(old_path.exists())
        self.assertEqual(
            (pathlib.Path(persisted.full_path) / "probe.txt").read_text(),
            "repository contents",
        )

    def test_save_failure_restores_checkout_after_rename_reported_missing(self) -> None:
        old_slug = self.project.slug
        old_path = pathlib.Path(self.project.full_path)
        new_path = old_path.with_name("new-path")
        probe = old_path / "probe.txt"
        probe.write_text("repository contents")
        self.project.slug = new_path.name
        rename = os.rename

        def rename_then_report_missing(source: str, destination: str) -> None:
            rename(source, destination)
            if pathlib.Path(source) == old_path:
                raise FileNotFoundError

        with (
            patch(
                "weblate.trans.mixins.os.rename", side_effect=rename_then_report_missing
            ),
            patch.object(
                self.project,
                "_update_component_repository_links",
                side_effect=RuntimeError("could not update repository links"),
            ),
            self.assertRaisesMessage(RuntimeError, "could not update repository links"),
        ):
            self.project.save(update_fields=["slug"])

        self.project.refresh_from_db()
        self.assertEqual(self.project.slug, old_slug)
        self.assertEqual(probe.read_text(), "repository contents")
        self.assertFalse(new_path.exists())

    def test_new_project_can_retry_after_failed_setup(self) -> None:
        project = Project(
            name="Retry creation", slug="retry-creation", web="https://example.com/"
        )
        path = pathlib.Path(project.full_path)
        with (
            patch.object(Role.objects, "get", side_effect=RuntimeError("missing role")),
            self.assertRaisesMessage(RuntimeError, "missing role"),
        ):
            project.save()
        self.assertIsNone(project.pk)
        self.assertFalse(Project.objects.filter(slug=project.slug).exists())
        self.assertFalse(path.exists())
        project.save()
        self.assertTrue(project.defined_groups.get(name="Administration").internal)
        self.assertTrue(path.is_dir())

    def test_failed_creation_preserves_existing_repository_directory(self) -> None:
        project = Project(
            name="Existing directory",
            slug="existing-directory",
            web="https://example.com/",
        )
        path = pathlib.Path(project.full_path)
        path.mkdir(parents=True)
        probe = path / "probe.txt"
        probe.write_text("existing repository contents")
        with (
            patch.object(Role.objects, "get", side_effect=RuntimeError("missing role")),
            self.assertRaisesMessage(RuntimeError, "missing role"),
        ):
            project.save()
        self.assertEqual(probe.read_text(), "existing repository contents")
        self.assertFalse(Project.objects.filter(slug=project.slug).exists())

    def test_failed_creation_removes_repository_files_created_by_receiver(self) -> None:
        def fail_setup(sender, instance, **kwargs) -> Never:
            (pathlib.Path(instance.full_path) / "probe.txt").write_text("new contents")
            msg = "setup failed"
            raise RuntimeError(msg)

        post_save.connect(fail_setup, sender=Project)
        self.addCleanup(post_save.disconnect, fail_setup, sender=Project)
        project = Project(
            name="Failed receiver", slug="failed-receiver", web="https://example.com/"
        )
        path = pathlib.Path(project.full_path)
        with self.assertRaisesMessage(RuntimeError, "setup failed"):
            project.save()
        self.assertFalse(path.exists())
        self.assertFalse(Project.objects.filter(slug=project.slug).exists())

    def test_failed_directory_creation_preserves_directory_created_concurrently(
        self,
    ) -> None:
        project = Project(
            name="Concurrent directory",
            slug="concurrent-directory",
            web="https://example.com/",
        )
        path = pathlib.Path(project.full_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        probe = path / "probe.txt"

        def create_concurrently(*args, **kwargs) -> Never:
            path.mkdir()
            probe.write_text("concurrent repository contents")
            raise FileExistsError(path)

        with (
            patch("weblate.trans.mixins.os.makedirs", side_effect=create_concurrently),
            self.assertRaises(FileExistsError),
        ):
            project.save()
        self.assertEqual(probe.read_text(), "concurrent repository contents")
        self.assertFalse(Project.objects.filter(slug=project.slug).exists())


class RemovalTest(ViewTestCase):
    def test_removing_used_secondary_language_is_blocked(self) -> None:
        language = Language.objects.create(
            code="xx-secondary-test", name="Secondary test language"
        )
        workspace = Workspace.objects.create(name="Secondary test workspace")
        self.project.workspace = workspace
        self.project.secondary_language = language
        self.project.save(update_fields=["workspace", "secondary_language"])
        category = Category.objects.create(
            name="Secondary category",
            slug="secondary-category",
            project=self.project,
            secondary_language=language,
        )
        self.component.category = category
        self.component.secondary_language = language
        self.component.save(update_fields=["category", "secondary_language"])
        workspace.secondary_language = language
        workspace.save(update_fields=["secondary_language"])
        team = Group.objects.create(name="Language cascade team")
        team.components.add(self.component)

        self.assertFalse(language.has_no_children())
        with (
            transaction.atomic(),
            self.assertRaises(ProtectedError) as blocked,
        ):
            language.delete()
        self.assertIn(self.component, blocked.exception.protected_objects)

        self.component.refresh_from_db()
        category.refresh_from_db()
        self.project.refresh_from_db()
        workspace.refresh_from_db()
        self.assertEqual(self.component.secondary_language_id, language.pk)
        self.assertEqual(category.secondary_language_id, language.pk)
        self.assertEqual(self.project.secondary_language_id, language.pk)
        self.assertEqual(workspace.secondary_language_id, language.pk)
        self.assertEqual(list(team.components.all()), [self.component])

        self.component.secondary_language = None
        self.component.save(update_fields=["secondary_language"])
        category.secondary_language = None
        category.save(update_fields=["secondary_language"])
        self.project.secondary_language = None
        self.project.save(update_fields=["secondary_language"])
        workspace.secondary_language = None
        workspace.save(update_fields=["secondary_language"])
        self.assertTrue(language.has_no_children())
        language.delete()
        self.assertFalse(Language.objects.filter(pk=language.pk).exists())

    def test_source_language_deletion_cannot_expand_team_scope(self) -> None:
        component = self.create_po_mono(
            name="Source language scope", project=self.project
        )
        team = Group.objects.create(
            name="Source language team", defining_project=self.project
        )
        team.projects.add(self.project)
        team.components.add(component)

        with (
            transaction.atomic(),
            self.assertRaises(ProtectedError) as blocked,
        ):
            component.source_language.delete()
        self.assertIn(component, blocked.exception.protected_objects)

        self.assertTrue(Component.objects.filter(pk=component.pk).exists())
        self.assertTrue(team.components.filter(pk=component.pk).exists())

    def test_used_source_language_cannot_be_deleted_without_a_team(self) -> None:
        language = Language.objects.create(code="xx-source-test", name="Source")
        Component.objects.filter(pk=self.component.pk).update(source_language=language)

        with (
            transaction.atomic(),
            self.assertRaises(ProtectedError),
        ):
            language.delete()

        self.assertTrue(Language.objects.filter(pk=language.pk).exists())
        self.assertTrue(Component.objects.filter(pk=self.component.pk).exists())

    def test_bulk_source_language_deletion_checks_all_scoped_components(self) -> None:
        scoped = self.create_po_mono(name="Bulk source scope", project=self.project)
        other_language = Language.objects.create(
            code="xx-bulk-source", name="Bulk source language"
        )
        other = self.create_po(
            name="Other bulk source", slug="other-bulk-source", project=self.project
        )
        Component.objects.filter(pk=scoped.pk).update(source_language=other_language)
        scoped.refresh_from_db()
        self.assertLess(other.source_language_id, scoped.source_language_id)
        team = Group.objects.create(
            name="Bulk source team", defining_project=self.project
        )
        team.projects.add(self.project)
        team.components.add(scoped)

        with (
            transaction.atomic(),
            self.assertRaises(ProtectedError),
        ):
            Language.objects.filter(
                pk__in=(other.source_language_id, scoped.source_language_id)
            ).delete()

        self.assertTrue(Component.objects.filter(pk=scoped.pk).exists())
        self.assertTrue(Component.objects.filter(pk=other.pk).exists())
        self.assertTrue(team.components.filter(pk=scoped.pk).exists())

    def test_admin_component_list_deletion_reports_team_scope_error(self) -> None:
        first = ComponentList.objects.create(name="First list", slug="first")
        second = ComponentList.objects.create(name="Second list", slug="second")
        team = Group.objects.create(name="List deletion team")
        team.componentlists.add(first)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "testpassword"},
        )

        response = self.client.post(
            reverse("admin:trans_componentlist_delete", args=(first.pk,)),
            {"post": "yes"},
            follow=True,
        )
        self.assertContains(response, "Remove the component list from its teams")

        team.componentlists.add(second)
        response = self.client.post(
            reverse("admin:trans_componentlist_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [first.pk, second.pk],
                "post": "yes",
            },
            follow=True,
        )
        self.assertContains(response, "Remove the component list from its teams")
        self.assertNotContains(response, "Successfully deleted")
        self.assertCountEqual(team.componentlists.all(), [first, second])
        self.assertFalse(
            LogEntry.objects.filter(
                content_type__model="componentlist", action_flag=DELETION
            ).exists()
        )

    def test_admin_component_deletion_reports_team_scope_error(self) -> None:
        team = Group.objects.create(name="Admin deletion team")
        team.components.add(self.component)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "testpassword"},
        )

        response = self.client.post(
            reverse("admin:trans_component_delete", args=(self.component.pk,)),
            {"post": "yes"},
            follow=True,
        )
        self.assertContains(response, "Remove the component from its teams")
        self.assertNotContains(response, "Successfully deleted")
        self.assertTrue(Component.objects.filter(pk=self.component.pk).exists())

    def test_admin_bulk_component_deletion_reports_team_scope_error(self) -> None:
        team = Group.objects.create(name="Admin bulk deletion team")
        team.components.add(self.component)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "testpassword"},
        )

        response = self.client.post(
            reverse("admin:trans_component_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [self.component.pk],
                "post": "yes",
            },
            follow=True,
        )
        self.assertContains(response, "Remove the component from its teams")
        self.assertNotContains(response, "Successfully deleted")
        self.assertTrue(Component.objects.filter(pk=self.component.pk).exists())

    def test_last_team_component_cannot_be_deleted(self) -> None:
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        member = User.objects.create_user("component-member", "member@example.com")
        team = Group.objects.create(
            name="Component administrators", defining_project=self.project
        )
        team.projects.add(self.project)
        team.components.add(self.component)
        team.roles.add(Role.objects.get(name="Administration"))
        member.groups.add(team)
        member.clear_permissions_cache()
        self.assertTrue(member.has_perm("component.edit", self.component))
        self.assertFalse(member.has_perm("project.edit", self.project))

        self.client.force_login(member)
        response = self.client.post(
            reverse("remove", kwargs=self.kw_component),
            {"confirm": self.component.full_slug},
            follow=True,
        )
        self.assertContains(response, "Remove the component from its teams")
        self.assertTrue(Component.objects.filter(pk=self.component.pk).exists())

        with self.assertRaisesMessage(ValidationError, "Remove the component"):
            component_removal(self.component.pk, member.pk)
        with (
            transaction.atomic(),
            self.assertRaisesMessage(ValidationError, "Remove the component"),
        ):
            Component.objects.filter(pk=self.component.pk).delete()
        member.clear_permissions_cache()
        self.assertFalse(member.has_perm("project.edit", self.project))

        team.components.remove(self.component)
        member.clear_permissions_cache()
        self.assertTrue(member.has_perm("project.edit", self.project))
        component_removal(self.component.pk, member.pk)
        self.assertFalse(Component.objects.filter(pk=self.component.pk).exists())

    def test_category_removal_cannot_delete_all_team_components(self) -> None:
        category = Category.objects.create(
            name="Team category", slug="team-category", project=self.project
        )
        other = self.create_po(name="Second", slug="second", project=self.project)
        Component.objects.filter(pk__in=(self.component.pk, other.pk)).update(
            category=category
        )
        team = Group.objects.create(name="Category team", defining_project=self.project)
        team.components.add(self.component, other)

        with self.assertRaisesMessage(ValidationError, "Remove the component"):
            category_removal(category.pk, self.user.pk)
        self.assertTrue(Component.objects.filter(pk=self.component.pk).exists())
        self.assertTrue(Component.objects.filter(pk=other.pk).exists())
        with (
            transaction.atomic(),
            self.assertRaisesMessage(ValidationError, "Remove the component"),
        ):
            Component.objects.filter(pk__in=(self.component.pk, other.pk)).delete()
        with (
            transaction.atomic(),
            self.assertRaisesMessage(ValidationError, "Remove the component"),
        ):
            Category.objects.filter(pk=category.pk).delete()

    def test_component_deletion_keeps_remaining_team_scope(self) -> None:
        other = self.create_po(name="Second", slug="second", project=self.project)
        team = Group.objects.create(
            name="Component team", defining_project=self.project
        )
        team.projects.add(self.project)
        team.components.add(self.component, other)
        team.roles.add(Role.objects.get(name="Administration"))
        member = User.objects.create_user("remaining-member", "remaining@example.com")
        member.groups.add(team)

        component_removal(self.component.pk, self.user.pk)
        member.clear_permissions_cache()
        self.assertFalse(member.has_perm("project.edit", self.project))
        self.assertTrue(member.has_perm("component.edit", other))

    def test_project_deletion_can_remove_assigned_components(self) -> None:
        team = Group.objects.create(name="Project team", defining_project=self.project)
        team.components.add(self.component)
        self.create_po(name="Second", slug="second", project=self.project)
        self.create_po(name="Third", slug="third", project=self.project)

        with patch(
            "weblate.auth.models.validate_component_deletion",
            wraps=validate_component_deletion,
        ) as validate:
            Project.objects.filter(pk=self.project.pk).delete()
        validate.assert_called_once()
        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())

    def test_project_deletion_preserves_surviving_team_scope(self) -> None:
        team = Group.objects.create(name="Global component team")
        team.components.add(self.component)

        with (
            transaction.atomic(),
            self.assertRaisesMessage(ValidationError, "Remove the component"),
        ):
            Project.objects.filter(pk=self.project.pk).delete()
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())

    def test_bulk_removal_preflights_all_delete_templates(self) -> None:
        self.make_manager()
        other = self.create_po(name="Other", project=self.project)
        category = self.create_category(self.project)
        translations = [
            component.translation_set.get(language_code="cs")
            for component in (self.component, other)
        ]
        filenames = [
            get_optional_path(translation.get_filename())
            for translation in translations
        ]
        heads = [
            component.repository.last_revision for component in (self.component, other)
        ]
        Component.objects.filter(pk=other.pk).update(
            delete_message="{% invalid %}", inherit_delete_message=False
        )
        for parent in (self.project, category):
            with self.subTest(parent=parent):
                if isinstance(parent, Category):
                    Component.objects.filter(
                        pk__in=[self.component.pk, other.pk]
                    ).update(category=parent)
                path = [*parent.get_url_path(), "-", "cs"]
                response = self.client.post(
                    reverse("remove", kwargs={"path": path}),
                    {"confirm": "/".join(path)},
                    follow=True,
                )
                self.assertContains(
                    response, "Could not render delete message template"
                )
                for translation, filename, head in zip(
                    translations, filenames, heads, strict=True
                ):
                    self.assertTrue(
                        Translation.objects.filter(pk=translation.pk).exists()
                    )
                    self.assertTrue(filename.exists())
                    self.assertEqual(
                        translation.component.repository.get_last_revision(), head
                    )

    def test_invalid_delete_template_is_handled(self) -> None:
        self.make_manager()
        Component.objects.filter(pk=self.component.pk).update(
            delete_message="{% invalid %}", inherit_delete_message=False
        )
        response = self.client.post(
            reverse("remove", kwargs=self.kw_translation),
            {"confirm": "test/test/cs"},
            follow=True,
        )
        self.assertContains(response, "Could not render delete message template")
        self.assertTrue(
            self.component.translation_set.filter(language_code="cs").exists()
        )

    def test_translation_remove_is_atomic(self) -> None:
        translation = self.get_translation()
        original_delete = Translation.delete

        def wrapped_delete(instance, *args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            return original_delete(instance, *args, **kwargs)

        with (
            patch.object(
                Translation,
                "delete",
                autospec=True,
                side_effect=wrapped_delete,
            ),
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as schedule,
            self.captureOnCommitCallbacks(execute=True),
        ):
            translation.remove(self.user)

        self.assertFalse(Translation.objects.filter(pk=translation.pk).exists())
        schedule.assert_called_once_with(self.component)

    def test_translation(self) -> None:
        self.make_manager()
        url = reverse("remove", kwargs=self.kw_translation)
        response = self.client.post(url, {"confirm": ""}, follow=True)
        self.assertContains(
            response, "The slug does not match the one marked for deletion!"
        )
        response = self.client.post(url, {"confirm": "test/test/cs"}, follow=True)
        self.assertContains(response, "The translation has been removed.")

    def test_project_language_view_remove_is_atomic(self) -> None:
        self.make_manager()
        atomic_states: list[bool] = []
        url = reverse("remove", kwargs={"path": [self.project.slug, "-", "cs"]})

        def wrapped_remove(instance, user, *, commit_message=None) -> None:
            atomic_states.append(connection.in_atomic_block)

        with patch.object(
            Translation, "remove", autospec=True, side_effect=wrapped_remove
        ):
            response = self.client.post(url, {"confirm": "test/-/cs"}, follow=True)

        self.assertContains(response, "A language in the project was removed.")
        self.assertTrue(atomic_states)
        self.assertEqual(set(atomic_states), {True})

    def test_component(self) -> None:
        self.make_manager()
        url = reverse("remove", kwargs=self.kw_component)
        response = self.client.post(url, {"confirm": ""}, follow=True)
        self.assertContains(
            response, "The slug does not match the one marked for deletion!"
        )
        response = self.client.post(url, {"confirm": "test/test"}, follow=True)
        self.assertContains(
            response, "The translation component was scheduled for removal."
        )

    def test_component_with_memory(self) -> None:
        self.make_manager()
        url = reverse("remove", kwargs=self.kw_component)

        with patch(
            "weblate.trans.views.settings.component_removal.delay"
        ) as mocked_removal:
            response = self.client.post(
                url,
                {"confirm": "test/test", "delete_memory": "on"},
                follow=True,
            )

        self.assertContains(
            response, "The translation component was scheduled for removal."
        )
        mocked_removal.assert_called_once_with(self.component.pk, self.user.pk, True)

    def test_component_memory_warning(self) -> None:
        self.make_manager()

        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(
            response,
            "Translation memory is retained by default. If this component is restricted",
        )
        self.assertContains(
            response,
            "Leave it unselected to retain them. Personal and uploaded entries are always preserved.",
        )

    def test_category_with_memory(self) -> None:
        self.make_manager()
        category = Category.objects.create(
            name="Removal category",
            slug="removal-category",
            project=self.project,
        )
        self.component.category = category
        self.component.save(update_fields=["category"])
        url = reverse("remove", kwargs={"path": category.get_url_path()})

        response = self.client.get(category.get_absolute_url())
        self.assertContains(
            response,
            "Translation memory is retained by default. If this category contains restricted components",
        )
        self.assertContains(
            response,
            "Delete translation memory created from components in this category",
        )
        self.assertContains(
            response,
            "Leave it unselected to retain them. Personal and uploaded entries are always preserved.",
        )

        with patch(
            "weblate.trans.views.settings.category_removal.delay"
        ) as mocked_removal:
            response = self.client.post(
                url,
                {"confirm": category.full_slug, "delete_memory": "on"},
                follow=True,
            )

        self.assertContains(response, "The category was scheduled for removal.")
        mocked_removal.assert_called_once_with(category.pk, self.user.pk, True)

    def test_project(self) -> None:
        self.make_manager()
        url = reverse("remove", kwargs={"path": self.project.get_url_path()})
        response = self.client.post(url, {"confirm": ""}, follow=True)
        self.assertContains(
            response, "The slug does not match the one marked for deletion!"
        )
        response = self.client.post(url, {"confirm": "test"}, follow=True)
        self.assertContains(response, "The project was scheduled for removal.")

    def test_project_language(self) -> None:
        self.make_manager()
        self.assertEqual(Translation.objects.count(), 4)
        url = reverse("remove", kwargs={"path": [self.project.slug, "-", "cs"]})
        response = self.client.post(url, {"confirm": ""}, follow=True)
        self.assertContains(
            response, "The slug does not match the one marked for deletion!"
        )
        response = self.client.post(url, {"confirm": "test/-/cs"}, follow=True)
        self.assertContains(response, "A language in the project was removed.")
        self.assertEqual(Translation.objects.count(), 3)


class RenameTest(ViewTestCase):
    lock_timeout_message = (
        "There appears to be an ongoing operation on the repository. "
        "Please try again later."
    )

    def test_project_rename_rechecks_permission_after_wait(self) -> None:
        self.make_manager()
        original_lock = locked_for_rename

        @contextmanager
        def revoke_after_lock(
            obj: Project, *, target_project_id: int | None = None
        ) -> Generator[Project, None, None]:
            with original_lock(obj, target_project_id=target_project_id) as current:
                # Access is removed while the request waits for repository locks.
                self.user.groups.clear()
                yield cast("Project", current)

        with patch("weblate.trans.views.settings.locked_for_rename", revoke_after_lock):
            response = self.client.post(
                reverse("rename", kwargs={"path": self.project.get_url_path()}),
                {"slug": "revoked-project", "name": self.project.name},
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            Project.objects.get(pk=self.project.pk).slug, self.project.slug
        )

    def test_category_rename_rechecks_current_project_after_wait(self) -> None:
        self.project.add_user(self.user, "Administration")
        other = Project.objects.create(name="Other", slug="other")
        category = Category.objects.create(
            name="Category", slug="category", project=self.project
        )
        path = category.get_url_path()
        original_lock = locked_for_rename

        @contextmanager
        def move_before_lock(
            obj: Category, *, target_project_id: int | None = None
        ) -> Generator[Category, None, None]:
            Category.objects.filter(pk=obj.pk).update(project=other)
            with original_lock(obj, target_project_id=target_project_id) as current:
                yield cast("Category", current)

        with patch("weblate.trans.views.settings.locked_for_rename", move_before_lock):
            response = self.client.post(
                reverse("rename", kwargs={"path": path}),
                {
                    "slug": "renamed-category",
                    "name": category.name,
                    "project": self.project.pk,
                    "category": "",
                },
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Category.objects.get(pk=category.pk).project, other)

    def test_failed_project_setup_restores_repository_path(self) -> None:
        self.project.translation_review = False
        self.project.source_review = False
        self.project.save()
        self.project.defined_groups.filter(name="Review", internal=True).delete()
        linked = self.create_link_existing()
        original_repo = linked.repo
        old_slug = self.project.slug
        old_path = pathlib.Path(self.project.full_path)
        repository_config = pathlib.Path(self.component.full_path) / ".git" / "config"
        config = repository_config.read_bytes()
        changes = self.project.change_set.count()
        self.project.slug = "failed-setup-rename"
        self.project.translation_review = True
        new_path = old_path.with_name(self.project.slug)
        with (
            patch.object(Role.objects, "get", side_effect=RuntimeError("missing role")),
            self.assertRaisesMessage(RuntimeError, "missing role"),
        ):
            self.project.save(update_fields=["slug", "translation_review"])
        persisted = Project.objects.get(pk=self.project.pk)
        self.assertEqual(persisted.slug, old_slug)
        self.assertFalse(persisted.translation_review)
        self.assertTrue(old_path.is_dir())
        self.assertFalse(new_path.exists())
        self.assertEqual(repository_config.read_bytes(), config)
        self.assertEqual(self.project.change_set.count(), changes)
        linked.refresh_from_db()
        self.assertEqual(linked.repo, original_repo)

        self.project.save(update_fields=["slug", "translation_review"])
        persisted.refresh_from_db()
        self.assertEqual(persisted.slug, "failed-setup-rename")
        self.assertTrue(persisted.translation_review)
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.is_dir())
        linked.refresh_from_db()
        self.assertIn("failed-setup-rename", linked.repo)

    def test_denied(self) -> None:
        self.assertNotContains(
            self.client.get(self.project.get_absolute_url()), "#organize"
        )
        self.assertNotContains(
            self.client.get(self.component.get_absolute_url()), "#organize"
        )
        response = self.client.post(
            reverse("rename", kwargs={"path": self.project.get_url_path()}),
            {"project": self.project.pk, "slug": "xxxx", "name": self.project.name},
        )
        self.assertEqual(response.status_code, 403)

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {"project": self.project.pk, "slug": "xxxx", "name": self.component.name},
        )
        self.assertEqual(response.status_code, 403)

        other = Project.objects.create(name="Other", slug="other")
        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": other.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_move_component(self) -> None:
        self.make_manager()
        other = Project.objects.create(
            name="Other project", slug="other", language_aliases="de:fr"
        )
        # Other project should be visible as target for moving
        self.assertContains(
            self.client.get(self.component.get_absolute_url()),
            "Other project",
        )
        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": other.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
        )
        self.assertRedirects(response, "/projects/other/test/")
        component = Component.objects.get(pk=self.component.pk)
        self.assertEqual(component.project.slug, "other")
        self.assertEqual(component.git_export, get_export_url(component))
        self.assertIsNotNone(component.repository.last_remote_revision)

    def test_move_restricted_component_rejects_public_only_project(self) -> None:
        self.make_manager()
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        destination = Project.objects.create(name="Public only", slug="public-only")

        with patch(
            "weblate.auth.permissions.billing_plan_allows_access_control",
            return_value=False,
        ):
            response = self.client.post(
                reverse("rename", kwargs=self.kw_component),
                {
                    "project": destination.pk,
                    "slug": self.component.slug,
                    "name": self.component.name,
                },
                follow=True,
            )

        self.assertContains(
            response, "billing plan does not allow restricted components"
        )
        self.component.refresh_from_db()
        self.assertEqual(self.component.project_id, self.project.pk)

    def test_move_restricted_component_when_billing_allows_access_control(self) -> None:
        self.make_manager()
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        destination = Project.objects.create(
            name="Private permitted", slug="private-permitted"
        )

        with patch(
            "weblate.auth.permissions.billing_plan_allows_access_control",
            return_value=True,
        ) as allows_access_control:
            response = self.client.post(
                reverse("rename", kwargs=self.kw_component),
                {
                    "project": destination.pk,
                    "slug": self.component.slug,
                    "name": self.component.name,
                },
            )

        allows_access_control.assert_any_call(destination)
        self.assertEqual(response.status_code, 302)
        self.component.refresh_from_db()
        self.assertEqual(self.component.project_id, destination.pk)

    def test_move_component_rejects_destination_language_alias_collision(self) -> None:
        self.make_manager()
        destination = Project.objects.create(
            name="Destination", slug="destination", language_aliases="de:cs"
        )
        original_url = self.component.get_absolute_url()
        original_path = pathlib.Path(self.component.full_path)
        translations = set(self.component.translation_set.values_list("pk", flat=True))

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": destination.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response,
            "There is more than one file for Czech language: po/de.po, po/cs.po",
        )
        self.assertNotContains(response, "Open component settings")
        self.component.refresh_from_db()
        self.assertEqual(self.component.project_id, self.project.pk)
        self.assertTrue(original_path.is_dir())
        self.assertEqual(
            set(self.component.translation_set.values_list("pk", flat=True)),
            translations,
        )

    def test_move_component_rejects_destination_alias_for_source_template(self) -> None:
        self.make_manager()
        component = self.create_po_mono(name="Monolingual", project=self.project)
        destination = Project.objects.create(
            name="Destination", slug="destination", language_aliases="en:fr"
        )
        original_url = component.get_absolute_url()
        source_id = component.source_translation.pk

        response = self.client.post(
            reverse("rename", kwargs={"path": component.get_url_path()}),
            {
                "project": destination.pk,
                "slug": component.slug,
                "name": component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response, "Template language (fr) does not match source language (en)!"
        )
        component.refresh_from_db()
        self.assertEqual(component.project_id, self.project.pk)
        self.assertEqual(component.source_translation.pk, source_id)

    def test_move_component_rejects_destination_with_only_unknown_languages(
        self,
    ) -> None:
        self.make_manager()
        destination = Project.objects.create(
            name="Destination",
            slug="destination",
            language_aliases="cs:zzreviewcs,de:zzreviewde,it:zzreviewit,xx:zzreviewxx",
        )
        original_url = self.component.get_absolute_url()
        translations = set(self.component.translation_set.values_list("pk", flat=True))

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": destination.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response,
            "Could not find any matching language, please check the file mask.",
        )
        self.component.refresh_from_db()
        self.assertEqual(self.component.project_id, self.project.pk)
        self.assertEqual(
            set(self.component.translation_set.values_list("pk", flat=True)),
            translations,
        )
        self.assertFalse(Language.objects.filter(code__startswith="zzreview").exists())

    def test_move_component_requires_destination_instructions_in_url_mode(self) -> None:
        self.make_manager()
        self.project.instructions = "Follow the translation guide."
        self.project.save(update_fields=["instructions"])
        Component.objects.filter(pk=self.component.pk).update(
            new_lang="url", inherit_new_lang=False
        )
        destination = Project.objects.create(name="Destination", slug="destination")
        original_url = self.component.get_absolute_url()

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": destination.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response,
            "Please either fill in an instruction URL "
            "or use a different option for adding a new language.",
        )
        self.assertNotContains(response, "Open component settings")
        self.component.refresh_from_db()
        self.assertEqual(self.component.project_id, self.project.pk)

    def test_move_linked_component_incompatible_inherited_settings(self) -> None:
        self.make_manager()
        self.project.new_lang = "none"
        self.project.inherit_new_lang = False
        self.project.save()
        destination = Project.objects.create(
            name="Destination",
            slug="destination",
            new_lang="add",
            inherit_new_lang=False,
        )
        component = self.create_link_existing(
            filemask="po/*.po", new_lang="none", inherit_new_lang=True
        )
        original_url = component.get_absolute_url()
        original_repo = component.repo
        original_path = component.full_path
        translation_ids = set(component.translation_set.values_list("pk", flat=True))

        response = self.client.post(
            reverse("rename", kwargs={"path": component.get_url_path()}),
            {
                "project": destination.pk,
                "category": "",
                "slug": component.slug,
                "name": component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response,
            "You have set up Weblate to add new translation "
            "files, but did not provide a base file to do that.",
        )
        component.refresh_from_db()
        self.assertEqual(component.project_id, self.project.pk)
        self.assertEqual(component.new_lang, "none")
        self.assertTrue(component.inherit_new_lang)
        self.assertEqual(component.repo, original_repo)
        self.assertEqual(component.full_path, original_path)
        self.assertEqual(
            set(component.translation_set.values_list("pk", flat=True)), translation_ids
        )

    def test_move_linked_component_explicit_settings(self) -> None:
        self.assert_move_linked_component(inherit_new_lang=False)

    def test_move_linked_component_compatible_inherited_settings(self) -> None:
        self.assert_move_linked_component(inherit_new_lang=True)

    def assert_move_linked_component(self, *, inherit_new_lang: bool) -> None:
        self.make_manager()
        self.project.new_lang = "none"
        self.project.inherit_new_lang = False
        self.project.save()
        destination = Project.objects.create(
            name="Destination",
            slug="destination",
            new_lang="none" if inherit_new_lang else "add",
            inherit_new_lang=False,
        )
        component = self.create_link_existing(
            filemask="po/*.po", new_lang="none", inherit_new_lang=inherit_new_lang
        )
        original_repo = component.repo
        original_path = component.full_path
        translation_ids = set(component.translation_set.values_list("pk", flat=True))

        response = self.client.post(
            reverse("rename", kwargs={"path": component.get_url_path()}),
            {
                "project": destination.pk,
                "category": "",
                "slug": component.slug,
                "name": component.name,
            },
        )

        component.refresh_from_db()
        self.assertRedirects(response, component.get_absolute_url())
        self.assertEqual(component.project_id, destination.pk)
        self.assertEqual(component.inherit_new_lang, inherit_new_lang)
        self.assertEqual(component.repo, original_repo)
        self.assertEqual(component.full_path, original_path)
        self.assertEqual(
            set(component.translation_set.values_list("pk", flat=True)), translation_ids
        )

    def test_rename_form_model_errors(self) -> None:
        self.make_manager()
        field_error = ValidationError(
            "Invalid %(value)s", code="invalid", params={"value": "name"}
        )
        missing_field_error = ValidationError(
            "Invalid %(value)s", code="invalid_base", params={"value": "base"}
        )
        non_field_error = ValidationError("Invalid settings", code="invalid_settings")
        form = ComponentRenameForm(
            self.get_request(),
            {
                "name": self.component.name,
                "slug": self.component.slug,
                "project": self.project.pk,
                "category": "",
            },
            instance=self.component,
        )
        with patch.object(
            Component,
            "clean",
            side_effect=ValidationError(
                {
                    "name": field_error,
                    "new_base": missing_field_error,
                    NON_FIELD_ERRORS: non_field_error,
                }
            ),
        ):
            self.assertFalse(form.is_valid())
        errors = form.errors.as_data()
        self.assertEqual(set(errors), {"name", NON_FIELD_ERRORS})
        self.assertEqual(errors["name"], [field_error])
        self.assertEqual(
            errors[NON_FIELD_ERRORS], [missing_field_error, non_field_error]
        )

    def test_rename_form_non_field_model_error(self) -> None:
        self.make_manager()
        form = ComponentRenameForm(
            self.get_request(),
            {
                "name": self.component.name,
                "slug": self.component.slug,
                "project": self.project.pk,
                "category": "",
            },
            instance=self.component,
        )
        error = ValidationError("Invalid settings", code="invalid_settings")
        with patch.object(Component, "clean", side_effect=error):
            self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data(), {NON_FIELD_ERRORS: [error]})

    def test_move_component_assigned_to_project_team_is_rejected(self) -> None:
        self.make_manager()
        destination = Project.objects.create(name="Destination", slug="destination")
        team = Group.objects.create(
            name="Component team", defining_project=self.project
        )
        team.components.add(self.component)
        old_path = self.component.full_path

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": destination.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )
        self.assertRedirects(response, f"{self.component.get_absolute_url()}#organize")
        self.assertContains(
            response,
            "Remove the component from project teams before moving it to another project.",
        )
        self.component.refresh_from_db()
        self.assertEqual(self.component.project, self.project)
        self.assertTrue(os.path.exists(old_path))

        self.component.project = destination
        with self.assertRaisesMessage(ValidationError, "Remove the component"):
            self.component.save(update_fields=["project"])
        self.assertEqual(
            Component.objects.get(pk=self.component.pk).project, self.project
        )

    def test_move_component_assigned_to_sitewide_team_succeeds(self) -> None:
        self.make_manager()
        destination = Project.objects.create(name="Destination", slug="destination")
        team = Group.objects.create(name="Sitewide component team")
        team.components.add(self.component)
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": destination.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
        )
        self.assertEqual(
            urlparse(response["Location"]).path, reverse("first-factor-verify")
        )
        self.component.refresh_from_db()
        self.assertEqual(self.component.project, self.project)
        verified = self.client.post(response["Location"], {"password": "testpassword"})
        self.assertRedirects(verified, "/projects/destination/test/")
        self.assertEqual(
            Component.objects.get(pk=self.component.pk).project, destination
        )

    def test_component_move_requires_source_project_edit(self) -> None:
        destination = Project.objects.create(name="Destination", slug="destination")
        destination.add_user(self.user, "Administration")
        team = Group.objects.create(
            name="Sitewide component administrators",
            project_selection=SELECTION_MANUAL,
            language_selection=SELECTION_ALL,
        )
        team.roles.add(Role.objects.get(name="Administration"))
        team.components.add(self.component)
        self.user.groups.add(team)
        self.assertTrue(self.user.has_perm("component.edit", self.component))
        self.assertFalse(self.user.has_perm("project.edit", self.project))
        self.assertTrue(self.user.has_perm("project.edit", destination))
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()

        url = reverse("rename", kwargs=self.kw_component)
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, f'action="{url}"')
        response = self.client.post(
            url,
            {
                "project": self.project.pk,
                "slug": self.component.slug,
                "name": "Renamed component",
            },
        )
        self.assertRedirects(response, self.component.get_absolute_url())
        self.assertEqual(
            Component.objects.get(pk=self.component.pk).name, "Renamed component"
        )

        response = self.client.post(
            url,
            {
                "project": destination.pk,
                "slug": self.component.slug,
                "name": "Renamed component",
            },
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            url,
            {
                "project": self.project.pk,
                "slug": "changed",
                "name": "Renamed component",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            Component.objects.get(pk=self.component.pk).project, self.project
        )

    def test_move_component_with_unsupported_manage_units_links_to_settings(
        self,
    ) -> None:
        self.make_manager()
        component = self._create_component(
            "xwiki-java-properties",
            "java/swing_messages_*.properties",
            "java/swing_messages.properties",
            name="XWiki",
            project=self.project,
            manage_units=False,
        )
        Component.objects.filter(pk=component.pk).update(manage_units=True)
        category = Category.objects.create(
            name="Category", slug="category", project=component.project
        )
        original_url = component.get_absolute_url()
        original_path = pathlib.Path(component.full_path)
        settings_url = reverse("settings", kwargs={"path": component.get_url_path()})

        response = self.client.post(
            reverse("rename", kwargs={"path": component.get_url_path()}),
            {
                "project": component.project_id,
                "category": category.pk,
                "slug": component.slug,
                "name": component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response, f'<a href="{settings_url}">Open component settings</a>', html=True
        )
        self.assertContains(
            response,
            "Adding and removing strings is not supported with this file format.",
        )
        component.refresh_from_db()
        self.assertIsNone(component.category_id)
        self.assertEqual(pathlib.Path(component.full_path), original_path)
        self.assertTrue(original_path.is_dir())
        self.assertTrue(component.manage_units)

    def test_move_component_to_category_with_incompatible_new_lang(self) -> None:
        self.make_manager()
        self.project.new_lang = "none"
        self.project.inherit_new_lang = False
        self.project.save()
        category = Category.objects.create(
            name="Category",
            slug="category",
            project=self.project,
            new_lang="add",
            inherit_new_lang=False,
        )
        component = self.component
        Component.objects.filter(pk=component.pk).update(inherit_new_lang=True)
        original_url = component.get_absolute_url()
        original_path = pathlib.Path(component.full_path)

        response = self.client.post(
            reverse("rename", kwargs={"path": component.get_url_path()}),
            {
                "project": self.project.pk,
                "category": category.pk,
                "slug": component.slug,
                "name": component.name,
            },
            follow=True,
        )

        self.assertRedirects(response, f"{original_url}#organize")
        self.assertContains(
            response,
            "You have set up Weblate to add new translation "
            "files, but did not provide a base file to do that.",
        )
        component.refresh_from_db()
        self.assertIsNone(component.category_id)
        self.assertEqual(component.get_absolute_url(), original_url)
        self.assertTrue(original_path.is_dir())

    def test_rename_component(self) -> None:
        self.make_manager()
        original_url = self.component.get_absolute_url()
        self.assertContains(self.client.get(original_url), "#organize")
        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {"project": self.project.pk, "slug": "xxxx", "name": self.component.name},
        )
        self.assertRedirects(response, "/projects/test/xxxx/")
        component = Component.objects.get(pk=self.component.pk)
        self.assertEqual(component.slug, "xxxx")
        self.assertEqual(component.git_export, get_export_url(component))
        self.assertEqual(
            component.change_set.get(action=ActionEvents.RENAME_COMPONENT).user,
            self.user,
        )
        self.assertIsNotNone(component.repository.last_remote_revision)
        response = self.client.get(component.get_absolute_url())
        self.assertContains(response, "/projects/test/xxxx/")

        # Test rename redirect for the old name in middleware
        response = self.client.get(original_url)
        self.assertRedirects(response, component.get_absolute_url(), status_code=301)

    def test_rename_component_repository_locked(self) -> None:
        self.make_manager()
        url = reverse("rename", kwargs=self.kw_component)
        lock_error = WeblateLockTimeoutError(
            "repository locked", lock=self.component.repository.lock.lock_object
        )

        with patch.object(Component, "locked_for_update", side_effect=lock_error):
            response = self.client.post(
                url,
                {
                    "project": self.project.pk,
                    "slug": "locked-rename",
                    "name": "Locked rename",
                },
                follow=True,
            )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#organize")
        self.assertContains(response, self.lock_timeout_message)
        self.component.refresh_from_db()
        self.assertEqual(self.component.slug, "test")
        self.assertEqual(self.component.name, "Test")

    def test_rename_project_repository_locked(self) -> None:
        self.make_manager()
        url = reverse("rename", kwargs={"path": self.project.get_url_path()})
        lock_error = WeblateLockTimeoutError(
            "repository locked", lock=self.component.repository.lock.lock_object
        )

        with patch.object(RepositoryLock, "__enter__", side_effect=lock_error):
            response = self.client.post(
                url,
                {"slug": "locked-project", "name": "Locked project"},
                follow=True,
            )

        self.assertRedirects(response, f"{self.project.get_absolute_url()}#organize")
        self.assertContains(response, self.lock_timeout_message)
        self.project.refresh_from_db()
        self.assertEqual(self.project.slug, "test")
        self.assertEqual(self.project.name, "Test")

    def test_rename_category_repository_locked(self) -> None:
        self.make_manager()
        category = Category.objects.create(
            name="Category", slug="category", project=self.project
        )
        Component.objects.filter(pk=self.component.pk).update(category=category)
        url = reverse("rename", kwargs={"path": category.get_url_path()})
        lock_error = WeblateLockTimeoutError(
            "repository locked", lock=self.component.repository.lock.lock_object
        )

        with patch.object(RepositoryLock, "__enter__", side_effect=lock_error):
            response = self.client.post(
                url,
                {
                    "project": self.project.pk,
                    "slug": "locked-category",
                    "name": "Locked category",
                },
                follow=True,
            )

        self.assertRedirects(response, f"{category.get_absolute_url()}#organize")
        self.assertContains(response, self.lock_timeout_message)
        category.refresh_from_db()
        self.assertEqual(category.slug, "category")
        self.assertEqual(category.name, "Category")

    def test_rename_component_replaces_stale_target_dir(self) -> None:
        self.make_manager()
        old_path = self.component.full_path
        target = os.path.join(data_dir("vcs"), self.project.slug, "stale-target")
        os.makedirs(os.path.join(target, ".git"))
        pathlib.Path(os.path.join(target, ".git", "config")).write_text(
            "[stale]\n", encoding="utf-8"
        )
        self.addCleanup(remove_tree, target, True)

        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": self.project.pk,
                "slug": "stale-target",
                "name": self.component.name,
            },
        )

        self.assertRedirects(response, "/projects/test/stale-target/")
        component = Component.objects.get(pk=self.component.pk)
        config = pathlib.Path(component.full_path) / ".git" / "config"
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.isdir(component.full_path))
        self.assertTrue(config.is_file())
        self.assertNotIn("[stale]", config.read_text(encoding="utf-8"))

    def test_rename_project_locks_repositories_before_path_move(self) -> None:
        self.make_manager()
        other_component = self.create_json(project=self.project, name="JSON")
        expected_locks = {self.component.pk, other_component.pk}
        events: list[tuple[str, int]] = []
        original_lock_enter = RepositoryLock.__enter__
        original_lock_exit = RepositoryLock.__exit__
        original_atomic_exit = transaction.Atomic.__exit__
        original_rename = os.rename

        def record_lock_enter(lock):
            component = lock.repository.component
            if component is not None and component.pk in expected_locks:
                events.append(("repo_lock", component.pk))
            return original_lock_enter(lock)

        def record_lock_exit(lock, exc_type, exc_value, traceback):
            component = lock.repository.component
            if component is not None and component.pk in expected_locks:
                events.append(("repo_unlock", component.pk))
            return original_lock_exit(lock, exc_type, exc_value, traceback)

        def record_atomic_exit(atomic, exc_type, exc_value, traceback):
            events.append(("atomic_exit", 0))
            return original_atomic_exit(atomic, exc_type, exc_value, traceback)

        def record_rename(old_path, new_path):
            events.append(("rename", 0))
            return original_rename(old_path, new_path)

        with (
            patch.object(
                RepositoryLock,
                "__enter__",
                autospec=True,
                side_effect=record_lock_enter,
            ),
            patch.object(
                RepositoryLock,
                "__exit__",
                autospec=True,
                side_effect=record_lock_exit,
            ),
            patch.object(
                transaction.Atomic,
                "__exit__",
                autospec=True,
                side_effect=record_atomic_exit,
            ),
            patch("weblate.trans.mixins.os.rename", side_effect=record_rename),
        ):
            response = self.client.post(
                reverse("rename", kwargs={"path": self.project.get_url_path()}),
                {"slug": "locked-project", "name": self.project.name},
            )

        self.assertRedirects(response, "/projects/locked-project/")
        rename_index = events.index(("rename", 0))
        self.assertEqual(
            {
                component_pk
                for event, component_pk in events[:rename_index]
                if event == "repo_lock"
            },
            expected_locks,
        )
        atomic_exit_index = next(
            index
            for index, event in enumerate(events)
            if index > rename_index and event == ("atomic_exit", 0)
        )
        for event in expected_locks:
            unlock_index = events.index(("repo_unlock", event))
            self.assertLess(atomic_exit_index, unlock_index)

    def test_rename_category_locks_linked_repository_before_path_move(self) -> None:
        self.make_manager()
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        self.create_link_existing(category=category)
        events: list[tuple[str, int]] = []
        original_lock_enter = RepositoryLock.__enter__
        original_rename = os.rename

        def record_lock_enter(lock):
            component = lock.repository.component
            if component is not None:
                events.append(("repo_lock", component.pk))
            return original_lock_enter(lock)

        def record_rename(old_path, new_path):
            events.append(("rename", 0))
            return original_rename(old_path, new_path)

        with (
            patch.object(
                RepositoryLock,
                "__enter__",
                autospec=True,
                side_effect=record_lock_enter,
            ),
            patch("weblate.trans.mixins.os.rename", side_effect=record_rename),
        ):
            response = self.client.post(
                reverse("rename", kwargs={"path": category.get_url_path()}),
                {
                    "project": self.project.pk,
                    "category": "",
                    "slug": "renamed-category",
                    "name": category.name,
                },
            )

        self.assertRedirects(response, "/projects/test/renamed-category/")
        rename_index = events.index(("rename", 0))
        self.assertIn(("repo_lock", self.component.pk), events[:rename_index])
        self.assertEqual(
            self.project.change_set.get(
                action=ActionEvents.RENAME_CATEGORY,
                old="testcat",
                target="renamed-category",
            ).user,
            self.user,
        )

    def test_rename_project_missing_source_path(self) -> None:
        self.make_manager()
        old_path = self.project.full_path
        original_rename = os.rename

        def move_source(old_path, new_path) -> Never:
            original_rename(old_path, new_path)
            raise FileNotFoundError(2, "No such file or directory", old_path, new_path)

        with patch("weblate.trans.mixins.os.rename", side_effect=move_source):
            response = self.client.post(
                reverse("rename", kwargs={"path": self.project.get_url_path()}),
                {"slug": "missing-source", "name": self.project.name},
            )

        self.assertRedirects(response, "/projects/missing-source/")
        project = Project.objects.get(pk=self.project.pk)
        self.assertEqual(project.slug, "missing-source")
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.isdir(project.full_path))

    def test_rename_project_requires_destination_on_missing_source(self) -> None:
        self.make_manager()

        def remove_source(old_path, new_path) -> Never:
            remove_tree(old_path, ignore_errors=True)
            raise FileNotFoundError(2, "No such file or directory", old_path, new_path)

        with (
            patch("weblate.trans.mixins.os.rename", side_effect=remove_source),
            self.assertRaises(FileNotFoundError),
        ):
            self.client.post(
                reverse("rename", kwargs={"path": self.project.get_url_path()}),
                {"slug": "missing-source", "name": self.project.name},
            )

        self.assertFalse(Project.objects.filter(slug="missing-source").exists())

    def test_rename_project_keeps_destination_file_not_found(self) -> None:
        self.make_manager()
        old_path = self.project.full_path

        with (
            patch(
                "weblate.trans.mixins.os.rename",
                side_effect=FileNotFoundError(2, "No such file or directory", old_path),
            ),
            self.assertRaises(FileNotFoundError),
        ):
            self.client.post(
                reverse("rename", kwargs={"path": self.project.get_url_path()}),
                {"slug": "missing-destination", "name": self.project.name},
            )

        self.assertTrue(os.path.exists(old_path))

    def test_rename_component_locks_component_before_binding_form(self) -> None:
        self.make_manager()
        events: list[tuple[str, int]] = []
        original_get_for_update = ComponentQuerySet.get_for_update
        original_form_init = ComponentRenameForm.__init__

        def record_get_for_update(*args, **kwargs):
            events.append(("lock", kwargs["pk"]))
            return original_get_for_update(*args, **kwargs)

        def record_form_init(*args, **kwargs):
            events.append(("form_init", kwargs["instance"].pk))
            return original_form_init(*args, **kwargs)

        with (
            patch.object(
                ComponentQuerySet,
                "get_for_update",
                autospec=True,
                side_effect=record_get_for_update,
            ),
            patch.object(
                ComponentRenameForm,
                "__init__",
                autospec=True,
                side_effect=record_form_init,
            ),
        ):
            response = self.client.post(
                reverse("rename", kwargs=self.kw_component),
                {
                    "project": self.project.pk,
                    "slug": "locked-rename",
                    "name": self.component.name,
                },
            )

        self.assertRedirects(response, "/projects/test/locked-rename/")
        lock_index = events.index(("lock", self.component.pk))
        form_init_index = events.index(("form_init", self.component.pk))
        self.assertLess(
            lock_index,
            form_init_index,
            "Component row should be locked before the bound rename form is created",
        )

    def test_rename_component_acquires_repository_lock_before_row_lock(self) -> None:
        self.make_manager()
        events: list[tuple[str, int]] = []
        original_lock_enter = RepositoryLock.__enter__
        original_get_for_update = ComponentQuerySet.get_for_update

        def record_lock_enter(lock):
            component = lock.repository.component
            if component is not None:
                events.append(("repo_lock", component.pk))
            return original_lock_enter(lock)

        def record_get_for_update(*args, **kwargs):
            events.append(("row_lock", kwargs["pk"]))
            return original_get_for_update(*args, **kwargs)

        with (
            patch.object(
                RepositoryLock,
                "__enter__",
                autospec=True,
                side_effect=record_lock_enter,
            ),
            patch.object(
                ComponentQuerySet,
                "get_for_update",
                autospec=True,
                side_effect=record_get_for_update,
            ),
        ):
            response = self.client.post(
                reverse("rename", kwargs=self.kw_component),
                {
                    "project": self.project.pk,
                    "slug": "repo-locked-rename",
                    "name": self.component.name,
                },
            )

        self.assertRedirects(response, "/projects/test/repo-locked-rename/")
        self.assertLess(
            events.index(("repo_lock", self.component.pk)),
            events.index(("row_lock", self.component.pk)),
            "Component repository lock should be acquired before the row lock",
        )

    def test_rename_project(self) -> None:
        # Remove stale dir from previous tests
        target = os.path.join(data_dir("vcs"), "xxxx")
        if os.path.exists(target):
            remove_tree(target)
        self.make_manager()
        self.assertContains(
            self.client.get(self.project.get_absolute_url()), "#organize"
        )
        response = self.client.post(
            reverse("rename", kwargs={"path": self.project.get_url_path()}),
            {"slug": "xxxx", "name": self.project.name},
        )
        self.assertRedirects(response, "/projects/xxxx/")
        project = Project.objects.get(pk=self.project.pk)
        self.assertEqual(project.slug, "xxxx")
        self.assertEqual(
            project.change_set.get(action=ActionEvents.RENAME_PROJECT).user, self.user
        )
        for component in project.component_set.iterator():
            self.assertIsNotNone(component.repository.last_remote_revision)
            response = self.client.get(component.get_absolute_url())
            self.assertContains(response, "/projects/xxxx/")

        # Test rename redirect in middleware
        response = self.client.get(self.project.get_absolute_url())
        self.assertRedirects(response, project.get_absolute_url(), status_code=301)

    def test_rename_project_conflict(self) -> None:
        # Test rename conflict
        self.make_manager()
        Project.objects.create(name="Other project", slug="other")
        response = self.client.post(
            reverse("rename", kwargs={"path": self.project.get_url_path()}),
            {"slug": "other", "name": self.project.name},
            follow=True,
        )
        self.assertContains(response, "Project with this URL slug already exists.")

    def test_rename_project_waits_for_worktree_cleanup_at_original_path(self) -> None:
        self.make_manager()
        repository = cast("GitRepository", self.component.repository)
        worktree = GitUpdateWorktree(repository)
        old_path = pathlib.Path(self.component.full_path)

        def clear_test_journal() -> None:
            with journal_write_connection() as alias:
                GitWorktreeUpdate.objects.using(alias).filter(
                    pk=repository.lock.name
                ).delete()

        self.addCleanup(clear_test_journal)
        with repository.lock:
            worktree.create_journal(
                repository.get_current_branch(), repository.get_last_revision().strip()
            )
            worktree.advance_journal(Phase.CLEANUP)
        url = reverse("rename", kwargs={"path": self.project.get_url_path()})
        data = {"slug": "journal-rename", "name": self.project.name}
        with patch.object(
            GitUpdateWorktree, "remove_checkout", side_effect=OSError("Cleanup failed")
        ):
            response = self.client.post(url, data, follow=True)
        self.assertContains(
            response, "Finish repository recovery before moving the repository."
        )
        self.assertTrue(old_path.is_dir())
        self.assertTrue(worktree.pending())

        self.assertRedirects(self.client.post(url, data), "/projects/journal-rename/")
        self.assertFalse(worktree.pending())
        self.component.refresh_from_db()
        self.assertFalse(old_path.exists())
        self.assertTrue(pathlib.Path(self.component.full_path).is_dir())

    def test_rename_component_conflict(self) -> None:
        # Test rename conflict
        self.make_manager()
        self.create_link_existing()
        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {"project": self.project.pk, "slug": "test2", "name": self.component.name},
            follow=True,
        )
        self.assertContains(
            response,
            "Component or category with the same URL slug already exists at this level.",
        )


class AnnouncementPermissionTestCase(ViewTestCase):
    data: ClassVar[dict[str, str]] = {
        "message": "Announcement testing",
        "severity": "warning",
    }
    outbox = 0

    def set_user_permissions(self) -> None:
        group = Group.objects.create(
            name="Coordinators",
            defining_project=self.project,
            language_selection=SELECTION_ALL,
        )
        group.roles.add(Role.objects.get(name="Translation coordinator"))
        group.projects.add(self.project)
        group.user_set.add(self.user)

    def perform_test(self, url) -> None:
        response = self.client.post(url, self.data, follow=True)
        self.assertEqual(response.status_code, 403)

        self.set_user_permissions()

        # Add second user to receive notifications
        self.project.add_user(self.anotheruser, "Administration")
        czech = Language.objects.get(code="cs")
        self.anotheruser.profile.languages.add(czech)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, self.data, follow=True)
        self.assertContains(response, self.data["message"])
        self.assertEqual(len(mail.outbox), self.outbox)

    def test_translation(self) -> None:
        url = reverse("announcement", kwargs=self.kw_translation)
        self.perform_test(url)

    def test_component(self) -> None:
        url = reverse("announcement", kwargs=self.kw_component)
        self.perform_test(url)

    def test_project(self) -> None:
        url = reverse("announcement", kwargs={"path": self.project.get_url_path()})
        self.perform_test(url)

    def test_project_language(self) -> None:
        czech = Language.objects.get(code="cs")
        project_language = ProjectLanguage(project=self.project, language=czech)
        url = reverse("announcement", kwargs={"path": project_language.get_url_path()})
        self.perform_test(url)
        announcement = Announcement.objects.get(message=self.data["message"])
        self.assertEqual(announcement.project, self.project)
        self.assertEqual(announcement.language, czech)
        self.assertIsNone(announcement.category)
        self.assertIsNone(announcement.component)

    def test_category(self) -> None:
        category = Category(
            project=self.project, name="Test Category", slug="test-category"
        )
        category.save()
        url = reverse("announcement", kwargs={"path": category.get_url_path()})
        self.perform_test(url)
        announcement = Announcement.objects.get(message=self.data["message"])
        self.assertEqual(announcement.category, category)
        self.assertIsNone(announcement.project)

    def test_category_language(self) -> None:
        parent = self.create_category(self.project)
        category = self.create_category(self.project, category=parent)
        self.component.category = category
        self.component.save(update_fields=["category"])
        obj = CategoryLanguage(category, Language.objects.get(code="cs"))
        url = reverse("announcement", kwargs={"path": obj.get_url_path()})

        response = self.client.get(obj.get_absolute_url())
        self.assertNotContains(response, 'data-bs-target="#announcement"')
        self.assertIsNone(response.context["announcement_form"])
        self.perform_test(url)

        announcement = Announcement.objects.get(message=self.data["message"])
        self.assertEqual(announcement.category, category)
        self.assertEqual(announcement.language, obj.language)
        self.assertIsNone(announcement.project)
        self.assertIsNone(announcement.component)
        Announcement.objects.create(
            user=self.user,
            category=parent,
            language=obj.language,
            message="Inherited announcement",
        )
        Announcement.objects.create(
            user=self.user, project=self.project, message="Project announcement"
        )
        Announcement.objects.create(
            user=self.user,
            category=category,
            language=Language.objects.get(code="de"),
            message="Other language announcement",
        )
        response = self.client.get(obj.get_absolute_url())
        self.assertContains(response, 'data-bs-target="#announcement"')
        self.assertIsNotNone(response.context["announcement_form"])
        banners = fromstring(response.content).find_class("announcement")
        self.assertEqual(len(banners), 3)
        for banner, message in zip(
            banners,
            (self.data["message"], "Inherited announcement", "Project announcement"),
            strict=True,
        ):
            self.assertIn(message, banner.text_content())

    def test_category_language_invalid(self) -> None:
        self.set_user_permissions()
        parent = self.create_category(self.project)
        category = self.create_category(self.project, category=parent)
        self.component.category = category
        self.component.save(update_fields=["category"])
        obj = CategoryLanguage(category, Language.objects.get(code="cs"))
        url = reverse("announcement", kwargs={"path": obj.get_url_path()})

        response = self.client.post(url, {"severity": "warning"})

        self.assertRedirects(response, f"{obj.get_absolute_url()}#announcement")
        self.assertFalse(Announcement.objects.exists())

    def test_category_language_limited_permissions(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])
        czech = Language.objects.get(code="cs")
        group = Group.objects.create(
            name="Czech announcement coordinators",
            defining_project=self.project,
            language_selection=SELECTION_MANUAL,
        )
        group.roles.add(Role.objects.get(name="Translation coordinator"))
        group.projects.add(self.project)
        group.languages.add(czech)
        group.user_set.add(self.user)

        for language in (Language.objects.get(code="de"), czech):
            with self.subTest(language=language):
                obj = CategoryLanguage(category, language)
                response = self.client.get(obj.get_absolute_url())
                self.assertEqual(
                    response.context["announcement_form"] is not None,
                    language == czech,
                )
                response = self.client.post(
                    reverse("announcement", kwargs={"path": obj.get_url_path()}),
                    {"message": "Scoped permission test", "severity": "info"},
                )
                if language == czech:
                    self.assertRedirects(response, obj.get_absolute_url())
                else:
                    self.assertEqual(response.status_code, 403)
                    self.assertFalse(Announcement.objects.exists())

    def test_delete_announcement(self) -> None:
        second_component = self.create_link_existing()

        announcement = Announcement.objects.create(
            user=self.user,
            message="test component",
            component=self.component,
            project=self.project,
        )
        second_announcement = Announcement.objects.create(
            user=self.user,
            message="test second announcement",
            component=second_component,
            project=self.project,
        )
        project_announcement = Announcement.objects.create(
            user=self.user,
            message="test project announcement",
            project=self.project,
        )
        category = Category.objects.create(
            project=self.project, name="Test Category", slug="test-category"
        )
        category_announcement = Announcement.objects.create(
            user=self.user,
            message="test category announcement",
            category=category,
        )

        group = Group.objects.create(
            name="Component deleters",
            defining_project=self.project,
            project_selection=SELECTION_MANUAL,
            language_selection=SELECTION_ALL,
        )
        group.roles.add(Role.objects.get(name="Translation coordinator"))
        group.projects.add(self.project)
        group.components.add(self.component)
        self.user.groups.add(group)

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": announcement.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Announcement.objects.filter(pk=announcement.pk).count(), 0)

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": second_announcement.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            Announcement.objects.filter(pk=second_announcement.pk).count(), 1
        )

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": project_announcement.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            Announcement.objects.filter(pk=project_announcement.pk).count(), 1
        )

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": category_announcement.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            Announcement.objects.filter(pk=category_announcement.pk).count(), 1
        )

        group.components.clear()
        group.save()
        self.user.clear_permissions_cache()

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": second_announcement.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Announcement.objects.filter(pk=second_announcement.pk).count(), 0
        )

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": project_announcement.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Announcement.objects.filter(pk=project_announcement.pk).count(), 0
        )

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": category_announcement.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Announcement.objects.filter(pk=category_announcement.pk).count(), 0
        )
        self.assertEqual(Announcement.objects.count(), 0)

    def test_delete_global_announcement(self) -> None:
        announcement = Announcement.objects.create(
            user=self.user, message="test global"
        )

        group = Group.objects.create(
            name="Project deleters",
            defining_project=self.project,
            language_selection=SELECTION_ALL,
        )
        group.roles.add(Role.objects.get(name="Translation coordinator"))
        group.projects.add(self.project)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        self.client.post(reverse("announcement-delete", kwargs={"pk": announcement.pk}))
        self.assertEqual(Announcement.objects.count(), 1)

        self.user.is_superuser = True
        self.user.save()
        self.user.clear_permissions_cache()

        self.client.post(reverse("announcement-delete", kwargs={"pk": announcement.pk}))
        self.assertEqual(Announcement.objects.count(), 0)

    def test_language_announcement(self) -> None:
        czech = Language.objects.get(code="cs")
        announcement = Announcement.objects.create(
            user=self.user, language=czech, message="test language"
        )

        response = self.client.get(
            reverse("show_language", kwargs={"lang": czech.code})
        )
        self.assertContains(response, "test language")

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": announcement.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Announcement.objects.count(), 1)

        self.user.is_superuser = True
        self.user.save()
        self.user.clear_permissions_cache()

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": announcement.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Announcement.objects.count(), 0)


class CategoryLanguageAnnouncementTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.target_project = self.create_project("Shared", "shared")
        self.parent = self.create_category(self.target_project)
        self.category = self.create_category(self.target_project, category=self.parent)
        ComponentLink.objects.create(
            component=self.component,
            project=self.target_project,
            category=self.category,
        )
        self.czech = Language.objects.get(code="cs")
        self.german = Language.objects.get(code="de")
        self.group = Group.objects.create(
            name="Category announcement coordinators",
            defining_project=self.target_project,
            language_selection=SELECTION_MANUAL,
        )
        self.group.roles.add(Role.objects.get(name="Translation coordinator"))
        self.group.projects.add(self.target_project)
        self.group.languages.add(self.czech)
        self.group.user_set.add(self.user)

    def test_shared_category_permissions(self) -> None:
        obj = CategoryLanguage(self.category, self.czech)
        self.assertFalse(obj.has_action_translations)
        self.assertTrue(obj.translation_set)
        response = self.client.get(obj.get_absolute_url())
        self.assertContains(response, 'data-bs-target="#announcement"')
        self.assertIsNotNone(response.context["announcement_form"])

        response = self.client.post(
            reverse("announcement", kwargs={"path": obj.get_url_path()}),
            {"message": "Shared category announcement", "severity": "info"},
            follow=True,
        )
        self.assertRedirects(response, obj.get_absolute_url())
        self.assertContains(response, "Shared category announcement")
        announcement = Announcement.objects.get(message="Shared category announcement")
        self.assertEqual(announcement.category, self.category)
        self.assertEqual(announcement.language, self.czech)

        # Source-project rights do not grant authority over a linking category.
        self.group.projects.set([self.project])
        self.user.clear_permissions_cache()
        response = self.client.get(obj.get_absolute_url())
        self.assertIsNone(response.context["announcement_form"])
        response = self.client.post(
            reverse("announcement", kwargs={"path": obj.get_url_path()}),
            {"message": "Unauthorized announcement", "severity": "info"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            Announcement.objects.filter(message="Unauthorized announcement").exists()
        )
        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": announcement.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Announcement.objects.filter(pk=announcement.pk).exists())

    def test_delete_language_limits(self) -> None:
        owned_category = self.create_category(self.project)
        self.component.category = owned_category
        self.component.save(update_fields=["category"])
        owned_group = Group.objects.create(
            name="Owned category announcement coordinators",
            defining_project=self.project,
            language_selection=SELECTION_MANUAL,
        )
        owned_group.roles.add(Role.objects.get(name="Translation coordinator"))
        owned_group.projects.add(self.project)
        owned_group.languages.add(self.czech)
        owned_group.user_set.add(self.user)
        groups = (self.group, owned_group)

        for limit in ("team", "membership"):
            if limit == "membership":
                for group in groups:
                    group.language_selection = SELECTION_ALL
                    group.save(update_fields=["language_selection"])
                    membership = TeamMembership.objects.get(user=self.user, group=group)
                    membership.limit_languages.add(self.czech)
            for category in (owned_category, self.category):
                for language in (self.german, self.czech):
                    with self.subTest(
                        limit=limit, category=category, language=language
                    ):
                        self.user.clear_permissions_cache()
                        obj = CategoryLanguage(category, language)
                        announcement = Announcement.objects.create(
                            user=self.user,
                            category=category,
                            language=language,
                            message="Scoped deletion",
                        )
                        url = reverse(
                            "announcement-delete", kwargs={"pk": announcement.pk}
                        )
                        response = self.client.get(obj.get_absolute_url())
                        self.assertEqual(
                            response.context["announcement_form"] is not None,
                            language == self.czech,
                        )
                        if language == self.czech:
                            self.assertContains(response, f'data-action="{url}"')
                        else:
                            self.assertNotContains(response, f'data-action="{url}"')
                        response = self.client.post(url)
                        self.assertEqual(
                            response.status_code, 200 if language == self.czech else 403
                        )
                        self.assertEqual(
                            Announcement.objects.filter(pk=announcement.pk).exists(),
                            language != self.czech,
                        )

    def test_delete_after_last_translation_unlinked(self) -> None:
        announcements = [
            Announcement.objects.create(
                user=self.user,
                category=self.category,
                language=language,
                message="Orphaned announcement",
            )
            for language in (self.czech, self.german)
        ]
        ComponentLink.objects.filter(category=self.category).delete()
        obj = CategoryLanguage(self.category, self.czech)
        self.assertFalse(obj.translation_set)

        response = self.client.get(obj.get_absolute_url())
        self.assertIsNone(response.context["announcement_form"])
        response = self.client.post(
            reverse("announcement", kwargs={"path": obj.get_url_path()}),
            {"message": "Empty category announcement", "severity": "info"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            Announcement.objects.filter(message="Empty category announcement").exists()
        )

        for language, announcement in zip(
            (self.czech, self.german), announcements, strict=True
        ):
            with self.subTest(language=language):
                url = reverse("announcement-delete", kwargs={"pk": announcement.pk})
                obj = CategoryLanguage(self.category, language)
                response = self.client.get(obj.get_absolute_url())
                if language == self.czech:
                    self.assertContains(response, f'data-action="{url}"')
                else:
                    self.assertNotContains(response, f'data-action="{url}"')
                response = self.client.post(url)
                allowed = language == self.czech
                self.assertEqual(response.status_code, 200 if allowed else 403)
                self.assertEqual(
                    Announcement.objects.filter(pk=announcement.pk).exists(),
                    not allowed,
                )

    def test_linked_translation_announcements(self) -> None:
        for category in (self.parent, self.category):
            for language in (None, self.czech, self.german):
                Announcement.objects.create(
                    user=self.user,
                    category=category,
                    language=language,
                    message=f"Linked category {category.pk} {language}",
                )
        expected = [
            f"Linked category {category.pk} {language}"
            for category in (self.parent, self.category)
            for language in (None, self.czech)
        ]
        self.assertCountEqual(
            Announcement.objects.context_filter(
                component=self.component, language=self.czech
            ).values_list("message", flat=True),
            expected,
        )
        translation = self.component.translation_set.get(language=self.czech)
        response = self.client.get(translation.get_absolute_url())
        banners = fromstring(response.content).find_class("announcement")
        self.assertEqual(len(banners), len(expected))
        for banner, message in zip(banners, expected, strict=True):
            self.assertIn(message, banner.text_content())

        # A link from a private project must not expose its announcements to
        # users who can only access the original component.
        self.target_project.access_control = Project.ACCESS_PRIVATE
        self.target_project.save(update_fields=["access_control"])
        self.group.user_set.remove(self.user)
        self.user.clear_permissions_cache()
        response = self.client.get(translation.get_absolute_url())
        self.assertFalse(fromstring(response.content).find_class("announcement"))

        self.group.user_set.add(self.user)
        self.user.clear_permissions_cache()
        response = self.client.get(translation.get_absolute_url())
        self.assertEqual(
            len(fromstring(response.content).find_class("announcement")), len(expected)
        )


class AnnouncementTest(AnnouncementPermissionTestCase):
    def set_user_permissions(self) -> None:
        self.make_manager()

    def test_delete(self) -> None:
        self.test_project()
        message = Announcement.objects.all()[0]
        self.client.post(reverse("announcement-delete", kwargs={"pk": message.pk}))
        self.assertEqual(Announcement.objects.count(), 0)

    def test_delete_deny(self) -> None:
        message = Announcement.objects.create(user=self.user, message="test")
        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": message.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Announcement.objects.count(), 1)

    def test_delete_hides_private_announcement(self) -> None:
        private_project = self.create_project(
            name="Private announcement",
            slug="private-announcement",
            access_control=Project.ACCESS_PRIVATE,
        )
        private_component = self.create_po(
            project=private_project, name="private-announcement"
        )
        announcement = Announcement.objects.create(
            user=self.user,
            project=private_project,
            component=private_component,
            message="Hidden announcement",
        )

        response = self.client.post(
            reverse("announcement-delete", kwargs={"pk": announcement.pk})
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Announcement.objects.count(), 1)


class AnnouncementNotifyTest(AnnouncementTest):
    data: ClassVar[dict[str, str]] = {
        "message": "Announcement testing",
        "severity": "warning",
        "notify": "1",
    }
    outbox = 1
