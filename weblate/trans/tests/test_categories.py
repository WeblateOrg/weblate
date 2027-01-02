# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for categories."""

from __future__ import annotations

import os
import pathlib
from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import call, patch

from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.test.utils import override_settings
from django.urls import reverse

from weblate.auth.models import Group
from weblate.lang.models import get_default_lang
from weblate.trans.actions import ActionEvents
from weblate.trans.forms import AddCategoryForm
from weblate.trans.models import Category, Component, ComponentLink, Project
from weblate.trans.removal import RemovalBatch
from weblate.trans.tasks import category_removal
from weblate.trans.tests.test_views import ViewTestCase
from weblate.trans.views.settings import locked_for_rename
from weblate.utils.change_origin import acting_user_context
from weblate.utils.stats import CategoryLanguage, GlobalStats

if TYPE_CHECKING:
    from weblate.utils.lock import AdvisoryLock


class CategoriesTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project.add_user(self.user, "Administration")

    def add_and_organize(self) -> Category:
        response = self.client.post(
            reverse("add-category", kwargs={"path": self.project.get_url_path()}),
            {"name": "Test category", "slug": "test-cat"},
            follow=True,
        )
        category_url = reverse(
            "show", kwargs={"path": [*self.project.get_url_path(), "test-cat"]}
        )
        category = Category.objects.get()
        self.assertRedirects(response, category_url)
        self.assertContains(response, "Nothing to list here.")
        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": self.project.pk,
                "category": category.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )
        new_component_url = reverse(
            "show",
            kwargs={
                "path": [*self.project.get_url_path(), "test-cat", self.component.slug]
            },
        )
        self.assertRedirects(response, new_component_url)
        response = self.client.get(category_url)
        self.assertNotContains(response, "Nothing to list here.")
        return category

    def test_add_move(self) -> None:
        category = self.add_and_organize()

        # Category/language view
        response = self.client.get(
            reverse(
                "show",
                kwargs={"path": [*self.project.get_url_path(), "test-cat", "-", "cs"]},
            )
        )
        self.assertContains(response, "Test category")

        response = self.client.post(
            reverse("rename", kwargs={"path": category.get_url_path()}),
            {
                "name": "Other",
                "slug": "renamed",
                "project": category.project.id,
                "category": "",
            },
            follow=True,
        )
        self.assertNotContains(response, "Nothing to list here.")
        category = Category.objects.get()
        self.assertEqual(category.name, "Other")
        self.assertEqual(category.slug, "renamed")

        # Add nested
        response = self.client.post(
            reverse("add-category", kwargs={"path": category.get_url_path()}),
            {"name": "Test category", "slug": "test-cat"},
            follow=True,
        )
        self.assertContains(response, "Nothing to list here.")
        # Another toplevel with same name
        response = self.client.post(
            reverse("add-category", kwargs={"path": self.project.get_url_path()}),
            {"name": "Test category", "slug": "test-cat"},
            follow=True,
        )
        self.assertContains(response, "Nothing to list here.")
        new_category = self.project.category_set.get(category=None, slug="test-cat")

        # Move to other category
        response = self.client.post(
            reverse("rename", kwargs={"path": category.get_url_path()}),
            {
                "project": self.project.pk,
                "category": new_category.pk,
                "name": category.name,
                "slug": category.slug,
            },
            follow=True,
        )
        self.assertContains(response, "Test category")
        self.assertNotContains(response, "Nothing to list here.")

        # Delete
        response = self.client.post(
            reverse("remove", kwargs={"path": new_category.get_url_path()}),
            {"confirm": new_category.full_slug},
            follow=True,
        )
        self.assertRedirects(response, self.project.get_absolute_url())
        self.assertEqual(Component.objects.count(), 0)

    def test_move_project(self) -> None:
        project = Project.objects.create(name="other", slug="other")
        category = Category.objects.create(
            name="Test category", slug="oc", project=self.project
        )
        # Move to other project
        response = self.client.post(
            reverse("rename", kwargs={"path": category.get_url_path()}),
            {
                "project": project.pk,
                "category": "",
                "name": category.name,
                "slug": category.slug,
            },
            follow=True,
        )
        self.assertContains(response, "Test category")
        self.assertContains(response, "Nothing to list here.")

    def test_move_nested_category_with_project_team_component_is_rejected(self) -> None:
        destination = self.create_project(name="Destination", slug="destination")
        destination.add_user(self.user, "Administration")
        parent = self.create_category(self.project)
        child = self.create_category(self.project, category=parent)
        self.component.category = child
        self.component.save(update_fields=["category"])
        team = Group.objects.create(
            name="Component team", defining_project=self.project
        )
        team.components.add(self.component)
        old_path = self.component.full_path

        response = self.client.post(
            reverse("rename", kwargs={"path": parent.get_url_path()}),
            {
                "project": destination.pk,
                "category": "",
                "name": parent.name,
                "slug": parent.slug,
            },
            follow=True,
        )
        self.assertRedirects(response, f"{parent.get_absolute_url()}#organize")
        self.assertContains(
            response,
            "Remove the component from project teams before moving it to another project.",
        )
        for obj in (parent, child, self.component):
            obj.refresh_from_db()
            self.assertEqual(obj.project, self.project)
        self.assertTrue(os.path.exists(old_path))

        parent.project = destination
        with self.assertRaisesMessage(ValidationError, "Remove the component"):
            parent.save(update_fields=["project"])
        self.assertEqual(Category.objects.get(pk=parent.pk).project, self.project)

    def test_move_nested_category_preserves_actor(self) -> None:
        destination = self.create_project(name="Destination", slug="destination")
        destination.add_user(self.user, "Administration")
        parent = self.create_category(self.project)
        child = self.create_category(self.project, category=parent)
        child.slug = "renamed-child"
        with acting_user_context(self.user):
            child.save(update_fields=["slug"])
        rename = child.change_set.get(action=ActionEvents.RENAME_CATEGORY)
        self.assertEqual(rename.project, self.project)
        self.component.category = child
        self.component.save(update_fields=["category"])
        previous_change = self.component.change_set.latest("pk").pk

        response = self.client.post(
            reverse("rename", kwargs={"path": parent.get_url_path()}),
            {
                "project": destination.pk,
                "category": "",
                "name": parent.name,
                "slug": parent.slug,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        for obj in (parent, child, self.component):
            obj.refresh_from_db()
            self.assertEqual(obj.project, destination)
        self.assertTrue(destination.change_set.filter(pk=previous_change).exists())
        category_changes = destination.change_set.filter(
            pk__gt=previous_change, action=ActionEvents.MOVE_CATEGORY
        )
        rename.refresh_from_db()
        self.assertEqual(rename.project, destination)
        self.assertEqual(rename.category, child)
        self.assertCountEqual(
            category_changes.values_list("category_id", flat=True),
            [parent.pk, child.pk],
        )
        component_change = self.component.change_set.get(
            pk__gt=previous_change, action=ActionEvents.MOVE_COMPONENT
        )
        self.assertEqual(component_change.user, self.user)
        self.assertFalse(category_changes.exclude(user=self.user).exists())

    def test_move_wrong(self) -> None:
        project = Project.objects.create(name="other", slug="other")
        category = Category.objects.create(name="other", slug="oc", project=project)
        response = self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": self.project.pk,
                "category": category.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )
        self.assertContains(
            response, "Error in parameter category: Select a valid choice."
        )

    def test_move_concurrent_cycle(self) -> None:
        first = Category.objects.create(
            name="First", slug="first", project=self.project
        )
        second = Category.objects.create(
            name="Second", slug="second", project=self.project
        )
        # Both moves were validated before the other one was stored
        first.category = Category.objects.get(pk=second.pk)
        first.clean()
        second.category = Category.objects.get(pk=first.pk)
        second.clean()

        first.save()
        with self.assertRaises(ValidationError):
            second.save()
        self.assertIsNone(Category.objects.get(pk=second.pk).category)

    def test_move_concurrent_project(self) -> None:
        other = Project.objects.create(name="other", slug="other")
        parent = Category.objects.create(
            name="Parent", slug="parent", project=self.project
        )
        child = Category.objects.create(
            name="Child", slug="child", project=self.project
        )
        # The move was validated before the parent was moved to other project
        child.category = parent
        child.clean()
        Category.objects.filter(pk=parent.pk).update(project=other)

        with self.assertRaises(ValidationError):
            child.save()
        self.assertIsNone(Category.objects.get(pk=child.pk).category)

    def test_cross_project_moves_lock_projects_in_the_same_order(self) -> None:
        other = Project.objects.create(name="Other", slug="other")
        first = Category.objects.create(
            name="First", slug="first", project=self.project
        )
        second = Category.objects.create(name="Second", slug="second", project=other)
        original_lock = Category.category_tree_lock

        def check_lock_order(source: Category, target: Category) -> None:
            locked_ids: list[int] = []

            def record_lock(project_id: int) -> AdvisoryLock:
                locked_ids.append(project_id)
                return original_lock(project_id)

            with (
                patch.object(Category, "category_tree_lock", side_effect=record_lock),
                locked_for_rename(source, target_project_id=target.project_id),
            ):
                pass
            self.assertEqual(locked_ids, sorted((first.project_id, second.project_id)))

        for source, target in ((first, second), (second, first)):
            with self.subTest(source=source.pk, target=target.pk):
                check_lock_order(source, target)

    def test_add_concurrent_nesting(self) -> None:
        top = Category.objects.create(name="Top", slug="top", project=self.project)
        other = Category.objects.create(
            name="Other", slug="other", project=self.project, category=top
        )
        parent = Category.objects.create(
            name="Parent", slug="parent", project=self.project
        )
        is_valid = AddCategoryForm.is_valid

        def move_parent(form: AddCategoryForm) -> bool:
            result = is_valid(form)
            # The parent is moved deeper after the form has been validated
            Category.objects.filter(pk=parent.pk).update(category=other)
            return result

        with patch.object(AddCategoryForm, "is_valid", move_parent):
            response = self.client.post(
                reverse("add-category", kwargs={"path": parent.get_url_path()}),
                {"name": "Child", "slug": "child"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request)],
            ["Too deep nesting of categories!"],
        )
        self.assertFalse(Category.objects.filter(slug="child").exists())

    def test_category_cycle_terminates(self) -> None:
        first = Category.objects.create(
            name="First", slug="first", project=self.project
        )
        second = Category.objects.create(
            name="Second", slug="second", project=self.project, category=first
        )
        # Such data can not be created using the application
        Category.objects.filter(pk=first.pk).update(category=second)

        first = Category.objects.get(pk=first.pk)
        self.assertFalse(first.can_add_category)
        with self.assertRaises(ValidationError):
            first.clean()
        with self.assertRaises(ValidationError):
            Category(
                name="Third", slug="third", project=self.project, category=first
            ).clean()

    def test_paths(self) -> None:
        old_path = self.component.full_path
        self.assertTrue(os.path.exists(old_path))
        self.assertTrue(
            os.path.exists(
                self.component.translation_set.get(language_code="cs").get_filename()
            )
        )

        # Add it to category
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        old_category_path = category.full_path
        self.assertTrue(os.path.exists(old_category_path))
        self.component.category = category
        self.component.save()
        category_path = self.component.full_path
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(category_path))
        self.assertTrue(
            os.path.exists(
                self.component.translation_set.get(language_code="cs").get_filename()
            )
        )

        # Rename category
        category.slug = "other"
        self.enterContext(acting_user_context(self.user))
        category.save()
        self.assertFalse(os.path.exists(old_category_path))
        self.assertTrue(os.path.exists(category.full_path))

        component = Component.objects.get(pk=self.component.pk)
        self.assertFalse(os.path.exists(old_path))
        self.assertFalse(os.path.exists(category_path))
        self.assertTrue(os.path.exists(component.full_path))
        self.assertTrue(
            os.path.exists(
                component.translation_set.get(language_code="cs").get_filename()
            )
        )

    def test_move_local_component_to_existing_empty_category_path(self) -> None:
        component = self.create_po(project=self.project, name="Local", vcs="local")
        old_path = component.full_path
        self.assertTrue(os.path.exists(os.path.join(old_path, ".git", "config")))

        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        os.makedirs(os.path.join(category.full_path, component.slug))

        component.category = category
        component.save()

        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(
            os.path.exists(os.path.join(component.full_path, ".git", "config"))
        )

    def test_category_created_after_component_validation(self) -> None:
        component = Component(
            name="Proposed",
            slug="shared",
            project=self.project,
            file_format="po",
            repo=self.component.repo,
            source_language=self.component.source_language,
        )
        component.clean_unique_together()
        category = Category.objects.create(
            project=self.project, name="Category", slug="shared"
        )
        with self.assertRaisesMessage(ValidationError, "same URL slug"):
            component.save()
        self.assertEqual(os.listdir(category.full_path), [])

    def test_stale_component_validation_rechecks_category_before_checkout(self) -> None:
        component = Component(
            name="Proposed",
            slug="shared",
            project=self.project,
            file_format="po",
            repo=self.component.repo,
            source_language=self.component.source_language,
        )
        component.clean_unique_together()
        Category.objects.create(project=self.project, name="Category", slug="shared")
        with (
            patch.object(
                Component,
                "validate_repository_access",
                side_effect=AssertionError("unexpected checkout"),
            ),
            self.assertRaisesMessage(ValidationError, "same URL slug"),
        ):
            component.clean_repo()

    def test_creation_rejects_stale_category_path(self) -> None:
        parent = Category.objects.create(
            project=self.project, name="Parent", slug="parent"
        )
        proposed = Component(
            project=self.project, category=parent, name="Child", slug="child"
        )
        Category.objects.filter(pk=parent.pk).update(slug="moved")
        with self.assertRaisesMessage(ValidationError, "parent category has changed"):
            proposed.save()

    def test_create_category_existing_non_empty_path(self) -> None:
        path = os.path.join(self.project.full_path, "blocked")
        git_path = pathlib.Path(path) / ".git"
        git_path.mkdir(parents=True)
        (git_path / "config").write_text("stale", encoding="utf-8")

        with self.assertRaisesMessage(
            ValidationError,
            "Repository path for this category already exists and is not empty.",
        ):
            Category.objects.create(
                project=self.project, name="Blocked", slug="blocked"
            )

        self.assertFalse(Category.objects.filter(slug="blocked").exists())

    def test_path_rejects_symlink(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        # Such a symlink can be present in a stale repository checkout
        os.symlink(
            os.path.join(self.component.full_path, ".git"),
            os.path.join(category.full_path, "linked"),
        )

        component = Component(
            project=self.project, category=category, name="Linked", slug="linked"
        )
        with self.assertRaisesRegex(ValueError, "contains a symbolic link"):
            self.assertIsInstance(component.full_path, str)
        with self.assertRaisesMessage(
            ValidationError, "Repository path for this component is not valid."
        ):
            component.clean_repo()

        self.component.category = category
        self.component.slug = "linked"
        with self.assertRaisesMessage(
            ValidationError, "Repository path for this component is not valid."
        ):
            self.component.clean()

        subcategory = Category(
            project=self.project, category=category, name="Linked", slug="linked"
        )
        with self.assertRaisesMessage(
            ValidationError, "Repository path for this category is not valid."
        ):
            subcategory.full_clean()
        existing_subcategory = Category.objects.create(
            project=self.project, category=category, name="Other", slug="other"
        )
        existing_subcategory.slug = "linked"
        with self.assertRaisesMessage(
            ValidationError, "Repository path for this category is not valid."
        ):
            existing_subcategory.full_clean()
        nested = Component(
            project=self.project, category=subcategory, name="Nested", slug="nested"
        )
        with self.assertRaisesRegex(ValueError, "contains a symbolic link"):
            self.assertIsInstance(nested.full_path, str)

    def test_glossary_not_created_over_category(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Terms", slug="glossary"
        )
        marker = pathlib.Path(category.full_path) / "marker"
        marker.mkdir()
        self.assertFalse(self.project.all_glossaries)

        self.component.create_glossary()

        self.assertFalse(
            Component.objects.filter(project=self.project, slug="glossary").exists()
        )
        self.assertTrue(marker.exists())

    def test_create(self) -> None:
        # Make superuser, otherwise user can not create due to no valid billing
        self.user.is_superuser = True
        self.user.save()

        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        response = self.client.post(
            reverse("create-component-vcs"),
            {
                "name": "Create Component",
                "slug": "create-component",
                "project": self.project.pk,
                "vcs": "git",
                "repo": self.component.get_repo_link_url(),
                "file_format": "po",
                "filemask": "po/*.po",
                "new_base": "po/project.pot",
                "new_lang": "add",
                "language_regex": "^[^.]+$",
                "source_language": get_default_lang(),
                "category": category.pk,
            },
        )
        self.assertEqual(response.status_code, 302)

    def test_move_category(self) -> None:
        category = self.add_and_organize()

        project = Project.objects.create(name="other", slug="other")
        project.add_user(self.user, "Administration")

        response = self.client.post(
            reverse("rename", kwargs={"path": category.get_url_path()}),
            {
                "project": project.pk,
                "category": "",
                "name": category.name,
                "slug": category.slug,
            },
            follow=True,
        )
        self.assertRedirects(
            response,
            reverse(
                "show",
                kwargs={"path": [*project.get_url_path(), "test-cat"]},
            ),
        )
        self.assertTrue(project.component_set.exists())
        self.assertFalse(category.component_set.filter(project=self.project).exists())

    def test_move_category_rejects_nested_restricted_descendant_on_public_only_plan(
        self,
    ) -> None:
        category = self.add_and_organize()
        nested = Category.objects.create(
            name="Nested restricted category",
            slug="nested-restricted",
            project=self.project,
            category=category,
        )
        self.component.category = nested
        self.component.restricted = True
        self.component.save(update_fields=["category", "restricted"])
        destination = Project.objects.create(name="Public only", slug="public-only")
        destination.add_user(self.user, "Administration")

        with patch(
            "weblate.auth.permissions.billing_plan_allows_access_control",
            return_value=False,
        ):
            response = self.client.post(
                reverse("rename", kwargs={"path": category.get_url_path()}),
                {
                    "project": destination.pk,
                    "category": "",
                    "name": category.name,
                    "slug": category.slug,
                },
                follow=True,
            )

        self.assertContains(
            response, "billing plan does not allow restricted components"
        )
        category.refresh_from_db()
        self.assertEqual(category.project_id, self.project.pk)

    def test_move_linked_component(self) -> None:
        project = Project.objects.create(name="other", slug="other")
        ComponentLink.objects.create(component=self.component, project=project)

        response = self.client.post(
            reverse("add-category", kwargs={"path": self.project.get_url_path()}),
            {"name": "Test category", "slug": "test-cat"},
            follow=True,
        )
        category_url = reverse(
            "show", kwargs={"path": [*self.project.get_url_path(), "test-cat"]}
        )
        category = Category.objects.get()
        self.assertRedirects(response, category_url)
        self.assertContains(response, "Nothing to list here.")
        self.client.post(
            reverse("rename", kwargs=self.kw_component),
            {
                "project": self.project.pk,
                "category": category.pk,
                "slug": self.component.slug,
                "name": self.component.name,
            },
            follow=True,
        )
        self.component.refresh_from_db()
        self.assertEqual(self.component.category, category)

    def test_move_category_linked_repo(self) -> None:
        component = self.create_link_existing()
        self.assertEqual(component.repo, "weblate://test/test")

        category = self.add_and_organize()

        component.refresh_from_db()
        self.assertEqual(component.repo, "weblate://test/test-cat/test")

        self.client.post(
            reverse("rename", kwargs={"path": category.get_url_path()}),
            {
                "project": self.project.pk,
                "category": "",
                "name": category.name,
                "slug": "test-rename",
            },
            follow=True,
        )

        component.refresh_from_db()
        self.assertEqual(component.repo, "weblate://test/test-rename/test")

        project = Project.objects.create(name="other", slug="other")
        project.add_user(self.user, "Administration")

        category = Category.objects.get()
        self.client.post(
            reverse("rename", kwargs={"path": category.get_url_path()}),
            {
                "project": project.pk,
                "category": "",
                "name": category.name,
                "slug": category.slug,
            },
            follow=True,
        )

        component.refresh_from_db()
        self.assertEqual(component.repo, "weblate://other/test-rename/test")

    def test_category_removal_batches_linked_alert_updates(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        first = self.create_link_existing(
            name="Linked A", slug="linked-a", category=category
        )
        second = self.create_link_existing(
            name="Linked B", slug="linked-b", category=category
        )

        with (
            patch.object(Component, "update_alerts", autospec=True) as update_alerts,
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(category.pk, self.user.pk)

        self.assertFalse(
            Component.objects.filter(pk__in=[first.pk, second.pk]).exists()
        )
        update_alerts.assert_called_once_with(self.component)

    def test_category_removal_skips_propagation_for_removed_components(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        first = self.create_po(
            project=self.project,
            name="Category A",
            slug="category-a",
            category=category,
        )
        second = self.create_po(
            project=self.project,
            name="Category B",
            slug="category-b",
            category=category,
        )
        first.allow_translation_propagation = True
        first.save(update_fields=["allow_translation_propagation"])
        second.allow_translation_propagation = True
        second.save(update_fields=["allow_translation_propagation"])

        with (
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as schedule,
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(category.pk, self.user.pk)

        self.assertEqual(
            [call(self.component), call(self.component)],
            schedule.call_args_list,
        )

    def test_category_removal_skips_propagation_for_cascaded_linked_components(
        self,
    ) -> None:
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        self.component.category = category
        self.component.save()

        linked = self.create_link_existing(name="Linked A", slug="linked-a")
        linked.allow_translation_propagation = True
        linked.save(update_fields=["allow_translation_propagation"])

        other = self.create_po(
            project=self.project,
            name="Category A",
            slug="category-a",
            category=category,
        )
        other.allow_translation_propagation = True
        other.save(update_fields=["allow_translation_propagation"])

        with (
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as schedule,
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(category.pk, self.user.pk)

        schedule.assert_not_called()

    def test_category_removal_batches_parent_stats_updates(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Category test", slug="testcat"
        )
        for pos in range(2):
            self.create_po(
                project=self.project,
                name=f"Category {pos}",
                slug=f"category-{pos}",
                category=category,
            )

        collected: list[set[str]] = []
        executed: list[str] = []
        original_flush = RemovalBatch.flush

        def record_flush(batch_self: RemovalBatch) -> None:
            collected.append(set(batch_self.stats_to_update))
            with ExitStack() as stack:
                for stats in batch_self.stats_to_update.values():
                    stack.enter_context(
                        patch.object(
                            stats,
                            "update_stats",
                            side_effect=lambda stats=stats: executed.append(
                                stats.cache_key
                            ),
                        )
                    )
                original_flush(batch_self)

        with (
            patch.object(
                RemovalBatch, "flush", autospec=True, side_effect=record_flush
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(category.pk, self.user.pk)

        self.assertEqual(1, len(collected))
        self.assertTrue(
            {
                category.stats.cache_key,
                self.project.stats.cache_key,
                GlobalStats().cache_key,
            }.issubset(collected[0])
        )
        self.assertTrue(set(executed).issubset(collected[0]))
        self.assertEqual(len(executed), len(set(executed)))
        self.assertNotIn(category.stats.cache_key, executed)
        self.assertLess(
            executed.index(self.project.stats.cache_key),
            executed.index(GlobalStats().cache_key),
        )
        self.assertEqual(
            2,
            self.project.change_set.filter(
                action=ActionEvents.REMOVE_COMPONENT
            ).count(),
        )
        self.assertEqual(
            [
                details["restricted"]
                for details in self.project.change_set.filter(
                    action=ActionEvents.REMOVE_COMPONENT
                ).values_list("details", flat=True)
            ],
            [False, False],
        )

    def test_category_removal_skips_deleted_categories_before_global(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Parent category", slug="parent"
        )
        child = Category.objects.create(
            project=self.project,
            category=category,
            name="Child category",
            slug="child",
        )
        self.create_po(
            project=self.project,
            name="Category A",
            slug="category-a",
            category=child,
        )

        executed: list[str] = []
        original_flush = RemovalBatch.flush

        def record_flush(batch_self: RemovalBatch) -> None:
            with ExitStack() as stack:
                for stats in batch_self.stats_to_update.values():
                    stack.enter_context(
                        patch.object(
                            stats,
                            "update_stats",
                            side_effect=lambda stats=stats: executed.append(
                                stats.cache_key
                            ),
                        )
                    )
                original_flush(batch_self)

        with (
            patch.object(
                RemovalBatch, "flush", autospec=True, side_effect=record_flush
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(category.pk, self.user.pk)

        self.assertNotIn(child.stats.cache_key, executed)
        self.assertNotIn(category.stats.cache_key, executed)
        self.assertLess(
            executed.index(self.project.stats.cache_key),
            executed.index(GlobalStats().cache_key),
        )

    @override_settings(STATS_LAZY=False)
    def test_category_removal_sorts_shared_category_dependencies(self) -> None:
        removed = Category.objects.create(
            project=self.project, name="Removed category", slug="removed"
        )
        target = Project.objects.create(name="Stats target", slug="stats-target")
        parent = Category.objects.create(
            project=target, name="Target parent", slug="target-parent"
        )
        child = Category.objects.create(
            project=target,
            category=parent,
            name="Target child",
            slug="target-child",
        )
        first = self.create_po(
            project=self.project,
            name="Shared with parent",
            slug="shared-parent",
            category=removed,
        )
        second = self.create_po(
            project=self.project,
            name="Shared with child",
            slug="shared-child",
            category=removed,
        )
        with self.captureOnCommitCallbacks(execute=True):
            ComponentLink.objects.create(
                component=first, project=target, category=parent
            )
            ComponentLink.objects.create(
                component=second, project=target, category=child
            )

        language = first.translation_set.get(language_code="cs").language
        self.assertGreater(parent.stats.all, 0)
        self.assertGreater(parent.stats.get_single_language_stats(language).all, 0)
        self.assertGreater(child.stats.all, 0)

        with self.captureOnCommitCallbacks(execute=True):
            category_removal(removed.pk, self.user.pk)

        parent = Category.objects.get(pk=parent.pk)
        child = Category.objects.get(pk=child.pk)
        self.assertEqual(child.stats.all, 0)
        self.assertEqual(parent.stats.all, 0)
        self.assertEqual(parent.stats.get_single_language_stats(language).all, 0)

    def test_nested_category_language_totals(self) -> None:
        parent = Category.objects.create(
            project=self.project, name="Parent", slug="parent"
        )
        child = Category.objects.create(
            project=self.project, category=parent, name="Child", slug="child"
        )
        grandchild = Category.objects.create(
            project=self.project, category=child, name="Grandchild", slug="grandchild"
        )
        Component.objects.filter(pk=self.component.pk).update(category=grandchild)
        translation = self.get_translation()
        shared_project = Project.objects.create(name="Shared", slug="shared")
        shared = self.create_po(project=shared_project, name="Shared", slug="shared")
        ComponentLink.objects.create(
            component=shared, project=self.project, category=child
        )
        shared_translation = shared.translation_set.get(language=translation.language)

        for category, translations in (
            (grandchild, (translation,)),
            (child, (translation, shared_translation)),
            (parent, (translation, shared_translation)),
        ):
            with self.subTest(category=category.slug):
                stats = CategoryLanguage(category, translation.language).stats
                for key in ("all", "all_words", "all_chars", "check:same"):
                    self.assertEqual(
                        getattr(stats, key),
                        sum(getattr(item.stats, key) for item in translations),
                    )

    def test_component_category_move_updates_warm_stats(self) -> None:
        old_category = Category.objects.create(
            project=self.project, name="Old category", slug="old"
        )
        new_category = Category.objects.create(
            project=self.project, name="New category", slug="new"
        )
        self.component.category = old_category
        with self.captureOnCommitCallbacks(execute=True):
            self.component.save(update_fields=["category"])

        self.assertEqual(old_category.stats.all, self.component.stats.all)
        self.assertEqual(new_category.stats.all, 0)
        project_total = self.project.stats.all

        self.component.category = new_category
        with self.captureOnCommitCallbacks(execute=True):
            self.component.save(update_fields=["category"])

        old_category = Category.objects.get(pk=old_category.pk)
        new_category = Category.objects.get(pk=new_category.pk)
        self.assertEqual(old_category.stats.all, 0)
        self.assertEqual(new_category.stats.all, self.component.stats.all)
        self.assertEqual(
            Project.objects.get(pk=self.project.pk).stats.all, project_total
        )
