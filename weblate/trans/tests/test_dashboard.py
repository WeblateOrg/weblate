# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse

from weblate.accounts.models import Profile
from weblate.lang.models import Language
from weblate.trans.models import Announcement, ComponentList, Project
from weblate.trans.models.component import translation_prefetch_tasks
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.trans.views.dashboard import get_visible_componentlists
from weblate.utils.state import STATE_APPROVED
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from unittest.mock import Mock


class DashboardTest(FixtureTestCase):
    """Test for home/index view."""

    def setUp(self) -> None:
        super().setUp()
        self.user.profile.languages.add(Language.objects.get(code="cs"))

    def test_view_home_anonymous(self) -> None:
        self.client.logout()
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Browse 1 project")

    def test_view_home(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertContains(response, "test/test")

    def test_view_projects(self) -> None:
        response = self.client.get(reverse("projects"))
        self.assertContains(response, "Test")
        self.assertNotContains(response, "Unreviewed")

    def test_view_projects_review_columns(self) -> None:
        no_review = Project.objects.create(name="No review", slug="no-review")
        self.create_po(project=no_review, name="Other")
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        self.change_unit("Nazdar svete!\n", state=STATE_APPROVED)

        response = self.client.get(reverse("projects"))

        self.assertContains(response, "Approved")
        self.assertContains(response, "Unreviewed")
        self.assertContains(response, "No review")

        content = response.content.decode()
        marker = 'href="/projects/no-review/"'
        row_start = content.rfind("<tr", 0, content.index(marker))
        row_end = content.index("</tr>", row_start)
        no_review_row = content[row_start:row_end]
        self.assertIn('class="number zero-width-540" data-value="0"', no_review_row)
        self.assertIn('class="number zero-width-640" data-value="0"', no_review_row)
        self.assertNotIn("q=state:translated ", no_review_row)

        response = self.client.get(reverse("projects"), {"sort_by": "unreviewed"})
        self.assertEqual(
            [project.slug for project in response.context["projects"]],
            ["no-review", "test"],
        )

        response = self.client.get(reverse("projects"), {"sort_by": "approved"})
        self.assertEqual(
            [project.slug for project in response.context["projects"]],
            ["no-review", "test"],
        )

        response = self.client.get(reverse("projects"), {"sort_by": "-approved"})
        self.assertEqual(
            [project.slug for project in response.context["projects"]],
            ["test", "no-review"],
        )

    def test_view_projects_slash(self) -> None:
        response = self.client.get("/projects")
        self.assertRedirects(response, reverse("projects"), status_code=301)

    def test_home_with_announcement(self) -> None:
        msg = Announcement(message="test_message")
        msg.save()

        response = self.client.get(reverse("home"))
        self.assertContains(response, "announcement")
        self.assertContains(response, "test_message")

    def test_home_without_announcement(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertNotContains(response, "announcement")

    def test_component_list(self) -> None:
        clist = ComponentList.objects.create(name="TestCL", slug="testcl")
        clist.components.add(self.component)

        response = self.client.get(reverse("home"))
        self.assertContains(response, "TestCL")
        self.assertContains(
            response, reverse("component-list", kwargs={"name": "testcl"})
        )
        self.assertEqual(len(response.context["componentlists"]), 1)

    def test_component_list_restricted(self) -> None:
        restricted = self.create_po(
            project=self.component.project, name="Restricted", restricted=True
        )
        clist = ComponentList.objects.create(name="RestrictedCL", slug="restrictedcl")
        clist.components.add(restricted)

        response = self.client.get(reverse("home"))
        self.assertNotContains(response, "RestrictedCL")
        self.assertEqual(len(response.context["all_componentlists"]), 0)

        clist.components.add(self.component)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "RestrictedCL")
        self.assertEqual(len(response.context["all_componentlists"]), 1)
        self.assertGreater(restricted.stats.all, 0)
        self.assertEqual(
            response.context["all_componentlists"][0].stats.all,
            self.component.stats.all,
        )

    def test_component_list_dashboard_stats_prefetch(self) -> None:
        for index in range(3):
            componentlist = ComponentList.objects.create(
                name=f"List {index}", slug=f"list-{index}"
            )
            componentlist.components.add(self.component)

        with CaptureQueriesContext(connection) as queries:
            componentlists = get_visible_componentlists(self.user)

        self.assertEqual(len(componentlists), 3)
        self.assertIs(
            componentlists[0].visible_components[0],
            componentlists[1].visible_components[0],
        )
        # ruff: ignore[private-member-access]
        through_table = ComponentList.components.through._meta.db_table
        self.assertEqual(sum(through_table in query["sql"] for query in queries), 2)

    def test_component_list_ghost(self) -> None:
        new_component = self.create_po_new_base(
            project=self.component.project, name="New component", new_lang="add"
        )
        clist = ComponentList.objects.create(name="TestCL", slug="testcl")
        clist.components.add(new_component)

        response = self.client.get(reverse("home"))
        self.assertNotContains(response, "Spanish")

        self.user.profile.languages.add(Language.objects.get(code="es"))

        response = self.client.get(
            reverse("component-list-dashboard", kwargs={"name": "testcl"})
        )
        # testing for language name in text is insufficient as profile languages name
        # is always present in the languages drop down in the top bar and hence, it would
        # pass the test even if the ghost translation was not added.
        self.assertContains(response, f"{new_component} — Spanish")

    @patch(
        "weblate.trans.views.dashboard.translation_prefetch_tasks",
        wraps=translation_prefetch_tasks,
    )
    def test_component_list_dashboard_fetches_only_requested_list(
        self, prefetch_tasks: Mock
    ) -> None:
        requested = ComponentList.objects.create(name="Requested", slug="requested")
        requested.components.add(self.component)
        unrelated = ComponentList.objects.create(name="Unrelated", slug="unrelated")
        unrelated.components.add(self.component)

        response = self.client.get(
            reverse("component-list-dashboard", kwargs={"name": requested.slug})
        )

        self.assertContains(response, "test/test")
        prefetch_tasks.assert_called_once()

    def test_user_component_list(self) -> None:
        clist = ComponentList.objects.create(name="TestCL", slug="testcl")
        clist.components.add(self.component)

        self.user.profile.dashboard_view = Profile.DASHBOARD_COMPONENT_LIST
        self.user.profile.dashboard_component_list = clist
        self.user.profile.save()

        response = self.client.get(reverse("home"))
        self.assertContains(response, "TestCL")
        self.assertEqual(response.context["active_tab_slug"], "list-testcl")

    def test_subscriptions(self) -> None:
        # no subscribed projects at first
        response = self.client.get(reverse("home"))
        self.assertFalse(len(response.context["watched_projects"]))

        # subscribe a project
        self.user.profile.watched.add(self.project)
        response = self.client.get(reverse("home"))
        self.assertEqual(len(response.context["watched_projects"]), 1)

    def test_language_filters(self) -> None:
        # check language filters
        response = self.client.get(reverse("home"))
        self.assertFalse(response.context["usersubscriptions"])

        # add a language
        response = self.client.get(reverse("home"))
        self.assertFalse(response.context["usersubscriptions"])

        # add a subscription
        self.user.profile.watched.add(self.project)
        response = self.client.get(reverse("home"))
        self.assertEqual(len(response.context["usersubscriptions"]), 1)

    def test_watched_translations_show_inherited_license_badge(self) -> None:
        self.project.license = "MIT"
        self.project.save(update_fields=["license"])
        self.component.license = ""
        self.component.inherit_license = True
        self.component.save(update_fields=["license", "inherit_license"])
        self.user.profile.watched.add(self.project)

        response = self.client.get(reverse("home"))

        self.assertContains(response, "MIT License")
        self.assertContains(response, 'class="license badge">MIT</span>')

    def test_watched_translations_include_category(self) -> None:
        workspace = Workspace.objects.create()
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])
        self.user.profile.watched.add(self.project)

        response = self.client.get(reverse("home"))

        self.assertContains(
            response,
            f'<a href="{workspace.get_absolute_url()}">{self.project.name}</a>/'
            f'<a href="{self.project.get_absolute_url()}">{self.project.name}</a>/'
            f'<a href="{category.get_absolute_url()}">{category.name}</a>/'
            f'<a href="{self.component.get_absolute_url()}">{self.component.name}</a>',
        )

    def test_dashboard_links_prefetch_workspace_labels(self) -> None:
        workspace = Workspace.objects.create()
        other_workspace = Workspace.objects.create()
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        another_project = Project.objects.create(
            name="Other dashboard project",
            slug="other-dashboard-project",
            workspace=other_workspace,
        )
        self.create_po(project=another_project, name="Other dashboard component")
        self.user.profile.watched.add(self.project, another_project)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("home"))
        for project, scope in (
            (self.project, workspace),
            (another_project, other_workspace),
        ):
            self.assertContains(
                response,
                f'<a href="{scope.get_absolute_url()}">{project.name}</a>/',
            )
        workspace_label_queries = [
            query["sql"] for query in queries if 'AS "_display_name"' in query["sql"]
        ]
        self.assertTrue(
            any(
                workspace.pk.hex in query.replace("-", "")
                and other_workspace.pk.hex in query.replace("-", "")
                for query in workspace_label_queries
            ),
            workspace_label_queries,
        )
        for query in workspace_label_queries:
            self.assertNotIn('WHERE "workspaces_workspace"."id" = ', query)

    def test_watched_translations_are_sorted_by_language(self) -> None:
        self.user.profile.languages.add(Language.objects.get(code="de"))
        self.user.profile.watched.add(self.project)

        response = self.client.get(reverse("home"))

        self.assertEqual(
            [
                translation.language.code
                for translation in response.context["usersubscriptions"]
            ],
            ["cs", "de"],
        )

    def test_user_nolang(self) -> None:
        self.user.profile.languages.clear()
        # This picks up random language
        self.client.get(reverse("home"), headers={"accept-language": "en"})
        self.client.get(reverse("home"))

        # Pick language from request
        response = self.client.get(reverse("home"), headers={"accept-language": "cs"})
        self.assertTrue(response.context["suggestions"])
        self.assertFalse(self.user.profile.languages.exists())

    def test_user_hide_completed(self) -> None:
        self.user.profile.hide_completed = True
        self.user.profile.save()

        response = self.client.get(reverse("home"))
        self.assertContains(response, "test/test")

    @override_settings(SINGLE_PROJECT=True)
    def test_single_project(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, self.component.get_absolute_url())

    @override_settings(SINGLE_PROJECT=True)
    def test_single_restricted_component_redirects_to_project(self) -> None:
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.client.logout()

        response = self.client.get(reverse("home"))

        self.assertRedirects(response, self.project.get_absolute_url())
        self.assertEqual(
            self.client.get(self.component.get_absolute_url()).status_code, 404
        )

    @override_settings(SINGLE_PROJECT="test")
    def test_single_project_slug(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, self.project.get_absolute_url())

    @override_settings(SINGLE_PROJECT=True)
    def test_single_project_restricted(self) -> None:
        # Additional component to redirect to a project
        self.create_link_existing()
        # Make the project private
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        self.client.logout()
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, "/accounts/login/?next=/projects/test/")
