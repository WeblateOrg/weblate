# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for component links."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse

from weblate.auth.permissions import _get_upload_child_translations
from weblate.trans.models import Category, Component, Project
from weblate.trans.models.component import ComponentLink
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.utils.stats import CategoryLanguage, GlobalStats, ProjectLanguage

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from weblate.lang.models import Language
    from weblate.trans.tests.test_views import ComponentTestCase


class ComponentLinkTestCase(ReusableViewTestCase):
    _fixture_other_pk: int
    _fixture_link_pk: int

    @classmethod
    def build_fixture(cls, builder: ComponentTestCase) -> None:
        super().build_fixture(builder)
        other = Project.objects.create(name="Other", slug="other")
        cls._fixture_other_pk = other.pk
        cls._fixture_link_pk = ComponentLink.objects.create(
            component=builder.component, project=other
        ).pk

    def setUp(self) -> None:
        super().setUp()
        self.other = Project.objects.get(pk=self._fixture_other_pk)
        self.link = ComponentLink.objects.get(pk=self._fixture_link_pk)

    def test_list(self) -> None:
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())
        response = self.client.get(self.other.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())

    def test_language_views_hide_restricted_shared_component(self) -> None:
        category = Category.objects.create(
            name="Target category", slug="target-category", project=self.other
        )
        self.link.category = category
        self.link.save(update_fields=["category"])
        self.project.name = "restricted-shared-project"
        self.project.save(update_fields=["name"])
        self.component.name = "restricted-shared-language"
        self.component.restricted = True
        self.component.save(update_fields=["name", "restricted"])
        self.user.clear_permissions_cache()

        language = self.component.translation_set.get(language_code="cs").language
        for url in (
            ProjectLanguage(self.other, language).get_absolute_url(),
            CategoryLanguage(category, language).get_absolute_url(),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertNotContains(response, self.component.name, status_code=200)
                self.assertNotContains(response, self.project.name)

    def test_language_removal_lists_only_removed_translations(self) -> None:
        category = Category.objects.create(
            name="Target category", slug="target-category", project=self.other
        )
        own = self.create_po(project=self.other, category=category, name="Own")
        self.link.category = category
        self.link.save(update_fields=["category"])
        self.project.name = "restricted-shared-project"
        self.project.save(update_fields=["name"])
        self.component.name = "restricted-shared-language"
        self.component.restricted = True
        self.component.save(update_fields=["name", "restricted"])
        self.other.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()

        language = self.component.translation_set.get(language_code="cs").language
        own_url = own.translation_set.get(language=language).get_absolute_url()
        shared_url = self.component.translation_set.get(
            language=language
        ).get_absolute_url()
        for obj in (
            ProjectLanguage(self.other, language),
            CategoryLanguage(category, language),
        ):
            with self.subTest(url=obj.get_absolute_url()):
                self.assertTrue(self.user.has_perm("translation.delete", obj))
                response = self.client.get(obj.get_absolute_url())
                self.assertContains(
                    response, "The following translations will be removed"
                )
                self.assertContains(response, own_url)
                self.assertNotContains(response, shared_url)
                self.assertNotContains(response, self.component.name)
                self.assertNotContains(response, self.project.name)

    def test_shared_with_source_category_visible_at_root(self) -> None:
        """Shared component with a category in its source project should still appear at root of target project when the link has no category."""
        source_cat = Category.objects.create(
            name="Source Cat", slug="source-cat", project=self.project
        )
        self.component.category = source_cat
        self.component.save(update_fields=["category"])

        # self.link has no category - component should appear at other's root
        response = self.client.get(self.other.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())

        # Categorize the link - component should move from root to category
        self.make_manager()
        target_cat = Category.objects.create(
            name="Target Cat", slug="target-cat", project=self.other
        )
        self.link.category = target_cat
        self.link.save(update_fields=["category"])

        # Not at root
        response = self.client.get(self.other.get_absolute_url())
        self.assertNotContains(response, self.component.get_absolute_url())

        # Visible under the target category
        response = self.client.get(target_cat.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())

    def test_categorized_shared_not_at_root(self) -> None:
        """Shared component categorized in one project must not appear at that project's root, even when shared uncategorized in another."""
        self.make_manager()
        self.assertIsNone(self.component.category)

        # Share into a third project with no category
        third = Project.objects.create(name="Third", slug="third")
        ComponentLink.objects.create(component=self.component, project=third)

        cat = Category.objects.create(
            name="Target Cat", slug="target-cat", project=self.other
        )
        self.link.category = cat
        self.link.save(update_fields=["category"])

        # 'other' root should NOT show it (categorized there)
        response = self.client.get(self.other.get_absolute_url())
        self.assertNotContains(response, self.component.get_absolute_url())

        # 'other' category SHOULD show it
        response = self.client.get(cat.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())

        # 'third' root SHOULD show it (uncategorized link)
        response = self.client.get(third.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())

    def test_stats(self) -> None:
        project = Project.objects.get(pk=self.project.pk)
        other = Project.objects.get(pk=self.other.pk)

        self.maxDiff = None
        self.assertEqual(project.stats.get_data(), other.stats.get_data())

    def test_stats_edit(self) -> None:
        self.other.stats.force_load()
        start_data = self.other.stats.get_data()
        global_changes = GlobalStats().total_changes

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

        project = Project.objects.get(pk=self.project.pk)
        other = Project.objects.get(pk=self.other.pk)

        self.maxDiff = None
        self.assertEqual(project.stats.get_data(), other.stats.get_data())
        self.assertNotEqual(start_data, other.stats.get_data())
        global_stats = GlobalStats()
        self.assertGreater(global_stats.total_changes, global_changes)
        self.assertEqual(
            global_stats.total_changes,
            sum(item.stats.total_changes for item in Project.objects.all()),
        )

    def test_stats_languages_count_with_shared_components(self) -> None:
        """Project stats should count distinct languages across own and shared components."""
        own_component = self.create_po(project=self.other, name="Other")

        shared_language_ids = set(
            self.component.translation_set.values_list("language_id", flat=True)
        )
        own_language_ids = set(
            own_component.translation_set.values_list("language_id", flat=True)
        )
        self.assertEqual(shared_language_ids, own_language_ids)

        other = Project.objects.get(pk=self.other.pk)
        self.assertEqual(other.get_languages_count(), len(shared_language_ids))
        self.assertEqual(other.stats.languages, len(shared_language_ids))

    def test_languages_query_with_shared_components(self) -> None:
        """Project languages should stay distinct with shared components."""
        own_component = self.create_po(project=self.other, name="Other")

        shared_language_ids = set(
            self.component.translation_set.values_list("language_id", flat=True)
        )
        own_language_ids = set(
            own_component.translation_set.values_list("language_id", flat=True)
        )
        self.assertEqual(shared_language_ids, own_language_ids)

        other = Project.objects.get(pk=self.other.pk)
        languages = cast("QuerySet[Language]", other.languages)

        self.assertEqual({language.pk for language in languages}, shared_language_ids)
        self.assertIn("UNION", str(languages.query))

    def test_project_language_stats_with_shared_components(self) -> None:
        owned = self.create_po(project=self.other, name="Owned")
        third = Project.objects.create(name="Third", slug="third")
        unrelated = self.create_po(project=third, name="Unrelated")
        ComponentLink.objects.create(component=self.component, project=third)
        category = Category.objects.create(
            project=self.other, name="Category", slug="category"
        )

        for placement in (None, category):
            ComponentLink.objects.filter(pk=self.link.pk).update(category=placement)
            for language in (self.translation.language, self.component.source_language):
                owned_translation = owned.translation_set.get(language=language)
                shared_translation = self.component.translation_set.get(
                    language=language
                )
                unrelated_translation = unrelated.translation_set.get(language=language)
                for project, expected in (
                    (self.project, [shared_translation.pk]),
                    (self.other, [owned_translation.pk, shared_translation.pk]),
                    (third, [unrelated_translation.pk, shared_translation.pk]),
                ):
                    with self.subTest(
                        placement=placement, language=language, project=project
                    ):
                        stats = ProjectLanguage(project, language).stats
                        queryset = stats.get_child_objects()
                        self.assertIn("UNION", str(queryset.query))
                        self.assertNotIn("LEFT OUTER JOIN", str(queryset.query))
                        with self.assertNumQueries(1):
                            translations = list(queryset)
                        self.assertCountEqual(
                            [translation.pk for translation in translations], expected
                        )

    def test_has_language_with_shared_components(self) -> None:
        """Project language membership should not load the full language listing."""
        other = Project.objects.get(pk=self.other.pk)
        language = self.translation.language

        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(other.has_language(language))

        sql = " ".join(query["sql"] for query in queries)
        self.assertNotIn("lang_language", sql)

    def test_labels(self) -> None:
        self.other.label_set.create(name="test other", color="navy")
        self.project.label_set.create(name="test project", color="navy")
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

        project = Project.objects.get(pk=self.project.pk)
        other = Project.objects.get(pk=self.other.pk)

        self.maxDiff = None
        self.assertEqual(project.stats.get_data(), other.stats.get_data())

    def test_cycle(self) -> None:
        ignore_keys = ("last_changed", "stats_timestamp")

        def compare_stats(one: dict, other: dict, *, equals: bool = True) -> None:
            for key in ignore_keys:
                for data in (one, other):
                    data.pop(key)
            if equals:
                self.assertEqual(one, other)
            else:
                self.assertNotEqual(one, other)

        third_project = Project.objects.create(name="Third", slug="third")

        self.other.label_set.create(name="test other", color="navy")
        self.project.label_set.create(name="test project", color="navy")
        third_project.label_set.create(name="test third", color="navy")

        self.maxDiff = None
        other_component = self.create_po(project=self.other)

        third_component = self.create_po(project=third_project)

        ComponentLink.objects.create(component=other_component, project=third_project)
        ComponentLink.objects.create(component=third_component, project=self.project)

        # The stats should now match as all the components are same and
        # each project has two of them
        project = Project.objects.get(pk=self.project.pk)
        other = Project.objects.get(pk=self.other.pk)
        third_project = Project.objects.get(pk=third_project.pk)

        compare_stats(project.stats.get_data(), other.stats.get_data())
        compare_stats(project.stats.get_data(), third_project.stats.get_data())

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

        project = Project.objects.get(pk=self.project.pk)
        other = Project.objects.get(pk=self.other.pk)
        third_project = Project.objects.get(pk=third_project.pk)

        compare_stats(project.stats.get_data(), other.stats.get_data())
        # This one should be different as it does not have the shared component
        compare_stats(
            project.stats.get_data(), third_project.stats.get_data(), equals=False
        )

    def test_categorize_shared_component(self) -> None:
        """Shared component can be placed into a category in the target project."""
        self.make_manager()
        cat = Category.objects.create(
            name="Test Category", slug="test-cat", project=self.other
        )

        self.client.post(
            reverse(
                "component-link-categories",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_id": self.link.pk, "category": cat.pk},
        )

        self.link.refresh_from_db()
        self.assertEqual(self.link.category, cat)

        # Component should appear under category
        components = cat.get_child_components_access(self.user)
        self.assertIn(self.component, components)

        cat = Category.objects.get(pk=cat.pk)
        child_objects = cat.stats.get_child_objects()
        child_ids = set(child_objects.values_list("pk", flat=True))
        self.assertIn(self.component.pk, child_ids)

        # The categorized shared component should be excluded from root
        categorized_ids = ComponentLink.objects.filter(
            project=self.other, category__isnull=False
        ).values_list("component_id", flat=True)
        self.assertIn(self.component.pk, list(categorized_ids))

        self.client.post(
            reverse(
                "component-link-categories",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_id": self.link.pk, "category": ""},
        )
        self.link.refresh_from_db()
        self.assertIsNone(self.link.category)

    def test_view_reject_wrong_project_category(self) -> None:
        """Cannot assign a category from a different project to a link."""
        self.make_manager()
        wrong_cat = Category.objects.create(
            name="Wrong Category", slug="wrong-cat", project=self.project
        )
        self.client.post(
            reverse(
                "component-link-categories",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_id": self.link.pk, "category": wrong_cat.pk},
        )
        self.link.refresh_from_db()
        self.assertIsNone(self.link.category)

    def test_view_add_delete_link(self) -> None:
        """POST to component-link-add creates a new link and component-link-delete removes it."""
        self.make_manager()
        third = Project.objects.create(name="Third", slug="third")
        self.client.post(
            reverse(
                "component-link-add",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_add-project": third.pk, "link_add-category": ""},
        )
        self.assertTrue(
            ComponentLink.objects.filter(
                component=self.component, project=third
            ).exists()
        )

        self.client.post(
            reverse(
                "component-link-delete",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_id": self.link.pk},
        )
        self.assertFalse(ComponentLink.objects.filter(pk=self.link.pk).exists())

        cat = Category.objects.create(
            name="Test Category", slug="test-cat", project=self.other
        )
        self.client.post(
            reverse(
                "component-link-add",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_add-project": self.other.pk, "link_add-category": cat.pk},
        )
        link = ComponentLink.objects.get(component=self.component, project=self.other)
        self.assertEqual(link.category, cat)

    def test_view_add_link_duplicate(self) -> None:
        """Adding a link to an already linked project does not create duplicate."""
        self.make_manager()
        self.client.post(
            reverse(
                "component-link-add",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_add-project": self.other.pk, "link_add-category": ""},
        )
        self.assertEqual(
            ComponentLink.objects.filter(
                component=self.component, project=self.other
            ).count(),
            1,
        )

    def test_view_delete_link_invalid(self) -> None:
        """Deleting a non-existent link returns 404."""
        self.make_manager()
        response = self.client.post(
            reverse(
                "component-link-delete",
                kwargs={"path": self.component.get_url_path()},
            ),
            {"link_id": 99999},
        )
        self.assertEqual(response.status_code, 404)

    def test_category_deletion_clears_link(self) -> None:
        """Deleting a category sets link.category to NULL."""
        cat = Category.objects.create(
            name="Test Category", slug="test-cat", project=self.other
        )
        self.link.category = cat
        self.link.save()

        cat.delete()
        self.link.refresh_from_db()
        self.assertIsNone(self.link.category)

    @override_settings(STATS_LAZY=False)
    def test_nested_category_deletion_refreshes_shared_stats(self) -> None:
        parent = Category.objects.create(
            name="Parent category", slug="parent-category", project=self.other
        )
        child = Category.objects.create(
            name="Child category",
            slug="child-category",
            project=self.other,
            category=parent,
        )
        grandchild = Category.objects.create(
            name="Grandchild category",
            slug="grandchild-category",
            project=self.other,
            category=child,
        )
        self.link.category = grandchild
        with self.captureOnCommitCallbacks(execute=True):
            self.link.save(update_fields=["category"])

        language = self.component.translation_set.get(language_code="cs").language
        self.assertEqual(parent.stats.all, self.component.stats.all)
        self.assertGreater(parent.stats.get_single_language_stats(language).all, 0)

        with self.captureOnCommitCallbacks(execute=True):
            child.delete()

        self.link.refresh_from_db()
        parent = Category.objects.get(pk=parent.pk)
        self.assertIsNone(self.link.category)
        self.assertEqual(parent.stats.all, 0)
        self.assertEqual(parent.stats.get_single_language_stats(language).all, 0)

    def test_category_stats(self) -> None:
        """Category stats and languages should include shared components."""
        cat = Category.objects.create(
            name="Test Category", slug="test-cat", project=self.other
        )

        child_ids = set(cat.stats.get_child_objects().values_list("pk", flat=True))
        self.assertNotIn(self.component.pk, child_ids)

        self.link.category = cat
        self.link.save()

        cat = Category.objects.get(pk=cat.pk)
        child_ids = set(cat.stats.get_child_objects().values_list("pk", flat=True))
        self.assertIn(self.component.pk, child_ids)

    def test_category_component_queries_preserve_scope(self) -> None:
        parent = Category.objects.create(
            project=self.other, name="Parent", slug="parent"
        )
        child = Category.objects.create(
            project=self.other, category=parent, name="Child", slug="child"
        )
        grandchild = Category.objects.create(
            project=self.other, category=child, name="Grandchild", slug="grandchild"
        )
        unrelated = Category.objects.create(
            project=self.other, name="Unrelated", slug="unrelated"
        )
        owned = self.create_po(project=self.other, name="Owned", category=child)
        language = self.translation.language
        owned_translation = owned.translation_set.get(language=language)
        shared_translation = self.component.translation_set.get(language=language)

        self.assertIn("UNION", str(parent.stats.get_child_objects().query))
        for placement in (parent, child, grandchild, unrelated, None):
            ComponentLink.objects.filter(pk=self.link.pk).update(category=placement)
            for category in (parent, child, grandchild, unrelated):
                with self.subTest(placement=placement, category=category):
                    direct_components = set()
                    direct_translations = set()
                    if category == child:
                        direct_components.add(owned.pk)
                        direct_translations.add(owned_translation.pk)
                    if category == placement:
                        direct_components.add(self.component.pk)
                        direct_translations.add(shared_translation.pk)
                    with self.assertNumQueries(1):
                        components = list(category.stats.get_child_objects())
                    self.assertEqual(
                        {component.pk for component in components}, direct_components
                    )
                    stats = CategoryLanguage(category, language).stats
                    with self.assertNumQueries(1):
                        translations = list(stats.get_child_objects())
                    self.assertEqual(
                        {translation.pk for translation in translations},
                        direct_translations,
                    )

                    subtree_components = set()
                    if category in {parent, child}:
                        subtree_components.add(owned.pk)
                    if (
                        placement == category
                        or (placement in {child, grandchild} and category == parent)
                        or (placement == grandchild and category == child)
                    ):
                        subtree_components.add(self.component.pk)
                    expected_translations = set(
                        Component.objects.filter(pk__in=subtree_components).values_list(
                            "translation__pk", flat=True
                        )
                    )
                    with self.assertNumQueries(1):
                        upload_translations = list(
                            _get_upload_child_translations(category)
                        )
                    self.assertEqual(
                        {translation.pk for translation in upload_translations},
                        expected_translations,
                    )

    def test_category_source_language_ids_query(self) -> None:
        parent = Category.objects.create(
            project=self.other, name="Parent", slug="parent"
        )
        child = Category.objects.create(
            project=self.other, category=parent, name="Child", slug="child"
        )
        owned = self.create_po(project=self.other, name="Owned", category=child)
        # Distinguish owned and shared sources without rewriting repository files.
        Component.objects.filter(pk=owned.pk).update(
            source_language=self.translation.language
        )
        for placement in (None, child):
            ComponentLink.objects.filter(pk=self.link.pk).update(category=placement)
            category = Category.objects.get(pk=parent.pk)
            expected: set[int | None] = {self.translation.language_id}
            if placement is not None:
                expected.add(self.component.source_language_id)
            with self.subTest(placement=placement), self.assertNumQueries(1):
                self.assertEqual(category.source_language_ids, expected)
            with self.assertNumQueries(0):
                self.assertEqual(category.source_language_ids, expected)

        Component.objects.filter(pk=owned.pk).update(
            source_language=self.component.source_language
        )
        category = Category.objects.get(pk=parent.pk)
        with self.assertNumQueries(1):
            self.assertEqual(
                category.source_language_ids, {self.component.source_language_id}
            )

        Component.objects.filter(pk=owned.pk).update(category=None)
        ComponentLink.objects.filter(pk=self.link.pk).update(category=None)
        category = Category.objects.get(pk=parent.pk)
        with self.assertNumQueries(1):
            self.assertEqual(category.source_language_ids, set())

    def test_category_languages_include_shared(self) -> None:
        """An empty category with only a shared component should show that component's languages and translations in the language tab."""
        cat = Category.objects.create(
            name="Empty Cat", slug="empty-cat", project=self.other
        )
        child = Category.objects.create(
            name="Nested Cat",
            slug="nested-cat",
            project=self.other,
            category=cat,
        )
        self.assertEqual(cat.component_set.count(), 0)
        self.assertEqual(len(cat.languages), 0)

        self.link.category = child
        self.link.save()

        cat = Category.objects.get(pk=cat.pk)
        component_ids = cat.get_component_ids_with_links()
        self.assertIn("UNION", str(component_ids.query))
        self.assertIn(self.component.pk, set(component_ids))
        self.assertNotIn(self.component.pk, cat.all_component_ids)
        self.assertNotEqual(len(cat.languages), 0)

        comp_languages = set(
            self.component.translation_set.values_list("language_id", flat=True)
        )
        cat_language_ids = {lang.pk for lang in cat.languages}
        self.assertTrue(comp_languages.issubset(cat_language_ids))

        language_stats = cat.stats.get_language_stats()
        self.assertGreater(len(language_stats), 0)
        for stat in language_stats:
            self.assertGreater(stat.all, 0)

    def assert_categorized_link_stats_refresh(self) -> None:
        category = Category.objects.create(
            name="Stats category", slug="stats-category", project=self.other
        )
        self.link.category = category
        with self.captureOnCommitCallbacks(execute=True):
            self.link.save(update_fields=["category"])

        before_changes = category.stats.total_changes
        language = self.component.translation_set.get(language_code="cs").language
        before_language_changes = category.stats.get_single_language_stats(
            language
        ).total_changes

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Ahoj, světe! test\n")

        category = Category.objects.get(pk=category.pk)
        self.assertGreater(category.stats.total_changes, before_changes)
        self.assertGreater(
            category.stats.get_single_language_stats(language).total_changes,
            before_language_changes,
        )
        self.assertEqual(category.stats.all, self.component.stats.all)

        with self.captureOnCommitCallbacks(execute=True):
            self.link.delete()
        category = Category.objects.get(pk=category.pk)
        self.assertEqual(category.stats.all, 0)
        self.assertEqual(category.stats.get_single_language_stats(language).all, 0)

    def test_categorized_link_stats_refresh_lazy(self) -> None:
        self.assert_categorized_link_stats_refresh()

    @override_settings(STATS_LAZY=False)
    def test_categorized_link_stats_refresh_eager(self) -> None:
        self.assert_categorized_link_stats_refresh()

    def test_link_stats_callback_discarded_on_rollback(self) -> None:
        category = Category.objects.create(
            name="Rollback category", slug="rollback-category", project=self.other
        )
        with (
            patch(
                "weblate.utils.tasks.update_component_topology_stats.delay"
            ) as update,
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaises(RuntimeError),
            transaction.atomic(),
        ):
            self.link.category = category
            self.link.save(update_fields=["category"])
            raise RuntimeError
        update.assert_not_called()

    def test_link_stats_update_is_queued(self) -> None:
        category = Category.objects.create(
            name="Queued category", slug="queued-category", project=self.other
        )
        with (
            patch(
                "weblate.utils.tasks.update_component_topology_stats.delay"
            ) as update,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.link.category = category
            self.link.save(update_fields=["category"])

        update.assert_called_once_with(
            [self.component.pk], [self.other.pk], [category.pk]
        )

    def test_project_cascade_does_not_queue_link_stats(self) -> None:
        with patch(
            "weblate.utils.tasks.update_component_topology_stats.delay"
        ) as update:
            self.other.delete()

        update.assert_not_called()

    def test_stats_dependencies_are_unique_and_global_last(self) -> None:
        category = Category.objects.create(
            name="Ordered category", slug="ordered-category", project=self.other
        )
        self.link.category = category
        self.link.save(update_fields=["category"])

        dependencies = list(
            self.component.stats._iterate_update_objects()  # ruff: ignore[private-member-access]
        )
        keys = [stats.cache_key for stats in dependencies]
        global_index = keys.index(GlobalStats().cache_key)
        self.assertEqual(len(keys), len(set(keys)))
        self.assertLess(keys.index(category.stats.cache_key), global_index)
        self.assertLess(keys.index(self.other.stats.cache_key), global_index)
        self.assertLess(keys.index(self.project.stats.cache_key), global_index)

    def test_add_link_requires_managed_project(self) -> None:
        """Cannot add a link to a project the user does not manage."""
        self.project.add_user(self.user, "Administration")
        third = Project.objects.create(name="Third", slug="third")
        add_url = reverse(
            "component-link-add",
            kwargs={"path": self.component.get_url_path()},
        )

        # Cannot link to non-managed project
        self.client.post(
            add_url, {"link_add-project": third.pk, "link_add-category": ""}
        )
        response = self.client.get(third.get_absolute_url())
        self.assertNotContains(response, self.component.get_absolute_url())

        # Can link after gaining management
        third.add_user(self.user, "Administration")
        self.client.post(
            add_url, {"link_add-project": third.pk, "link_add-category": ""}
        )
        response = self.client.get(third.get_absolute_url())
        self.assertContains(response, self.component.get_absolute_url())

    def test_categorize_requires_managed_project(self) -> None:
        """Cannot read or change link category in a project the user does not manage."""
        self.project.add_user(self.user, "Administration")
        current = Category.objects.create(
            name="Current category", slug="current-category", project=self.other
        )
        hidden = Category.objects.create(
            name="Hidden category", slug="hidden-category", project=self.other
        )
        self.link.category = current
        self.link.save(update_fields=["category"])
        path = {"path": self.component.get_url_path()}
        categories_url = reverse("component-link-categories", kwargs=path)
        delete_url = reverse("component-link-delete", kwargs=path)

        # Categories of a non-managed project are not listed
        response = self.client.get(self.component.get_absolute_url())
        self.assertNotContains(response, current.name)
        self.assertNotContains(response, hidden.name)
        self.assertNotContains(response, categories_url)
        # The link itself can still be removed
        self.assertContains(response, delete_url)

        # Cannot move or uncategorize the link in a non-managed project
        for category in (hidden.pk, ""):
            response = self.client.post(
                categories_url, {"link_id": self.link.pk, "category": category}
            )
            self.assertEqual(response.status_code, 403)
            self.link.refresh_from_db()
            self.assertEqual(self.link.category, current)

        # Can categorize after gaining management
        self.other.add_user(self.user, "Administration")
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, current.name)
        self.assertContains(response, hidden.name)
        self.assertContains(response, categories_url)
        self.client.post(
            categories_url, {"link_id": self.link.pk, "category": hidden.pk}
        )
        self.link.refresh_from_db()
        self.assertEqual(self.link.category, hidden)
