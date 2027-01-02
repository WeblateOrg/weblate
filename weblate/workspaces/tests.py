# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import PropertyMock, patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import ValidationError
from django.http import Http404
from django.test import RequestFactory
from django.test.utils import override_settings
from django.urls import reverse
from lxml import html

from weblate.accounts.models import TeamAuditLog
from weblate.auth.admin import WeblateGroupAdmin
from weblate.auth.audit import record_team_event, team_state
from weblate.auth.data import SELECTION_ALL, SELECTION_MANUAL
from weblate.auth.models import Group, Role, User, get_anonymous
from weblate.billing.models import Billing, BillingQuerySet, Plan
from weblate.lang.models import Language
from weblate.machinery.models import MachineryInstallation
from weblate.memory.models import Memory, MemoryScope
from weblate.trans.actions import ActionEvents
from weblate.trans.formatting import get_breadcrumbs
from weblate.trans.models import (
    Change,
    ComponentLink,
    Project,
    Suggestion,
    Unit,
    WorkflowSetting,
)
from weblate.trans.tests.test_models import BaseTestCase
from weblate.trans.tests.test_views import (
    FixtureComponentTestCase,
    ReusableViewTestCase,
)
from weblate.trans.tests.utils import (
    create_another_user,
    create_test_billing,
    create_test_user,
    get_test_actor,
)
from weblate.utils.change_origin import acting_user_context
from weblate.utils.hash import hash_to_checksum
from weblate.utils.state import STATE_APPROVED, STATE_TRANSLATED
from weblate.utils.stats import ProjectLanguage, WorkspaceLanguage
from weblate.utils.tests import http_mock
from weblate.utils.tests.network import mock_dns
from weblate.utils.views import (
    UnsupportedPathObjectError,
    aparse_path,
    get_paginator,
    parse_path,
    parse_path_units,
)
from weblate.vcs.admin import GitHubInstallationAdmin
from weblate.vcs.github import GitHubAppCredentials, GitHubInstallation
from weblate.vcs.gitlab import GitLabInstallation
from weblate.vcs.tests.utils import generate_private_key
from weblate.workspaces.admin import WorkspaceAdmin
from weblate.workspaces.models import WORKSPACE_PROJECT_CREATORS_GROUP, Workspace

if TYPE_CHECKING:
    from django.core.handlers.wsgi import WSGIRequest


class WorkspaceViewTest(BaseTestCase):
    def create_project(
        self,
        workspace: Workspace,
        *,
        name: str,
        slug: str,
        access_control: int = Project.ACCESS_PUBLIC,
        source_review: bool = False,
        translation_review: bool = False,
    ) -> Project:
        return Project.objects.create(
            name=name,
            slug=slug,
            web="https://example.com/",
            workspace=workspace,
            access_control=access_control,
            source_review=source_review,
            translation_review=translation_review,
        )

    def test_metric_ids_are_generated_without_replacing_uuid_primary_key(self) -> None:
        first = Workspace.objects.create(name="First metric workspace")
        second = Workspace.objects.create(name="Second metric workspace")

        self.assertNotEqual(first.metric_id, second.metric_id)
        self.assertIsInstance(first.metric_id, int)
        self.assertNotEqual(first.pk, first.metric_id)

    def test_workspace_name_defaults_to_automatic_unless_supplied(self) -> None:
        self.assertTrue(Workspace.objects.create().name_managed)
        workspace = Workspace.objects.create(name="Explicit workspace")
        self.assertFalse(workspace.name_managed)
        with self.assertNumQueries(0):
            self.assertEqual(str(workspace), str(workspace.pk))
            self.assertEqual(workspace.get_display_name(), workspace.name)

    def test_workspace_team_audit_uses_uuid_for_named_workspace(self) -> None:
        workspace = Workspace.objects.create(name="Explicit audit workspace")
        actor = get_test_actor(self)
        team = workspace.get_owners_group()
        state = team_state(team) or {}
        self.assertEqual(state.get("workspace_name"), str(workspace.pk))
        record_team_event(team, actor, TeamAuditLog.Event.CHANGED, {"current": state})
        record = TeamAuditLog.objects.get(
            team=team,
            workspace=workspace,
            actor=actor,
            event=TeamAuditLog.Event.CHANGED,
        )
        self.assertEqual(record.scope_label, str(workspace.pk))

    def test_billing_or_none_without_billing_relation(self) -> None:
        workspace = Workspace.objects.create(name="Unbilled workspace")

        with patch.object(
            Workspace,
            "billing",
            new_callable=PropertyMock,
            side_effect=AttributeError,
        ):
            self.assertIsNone(workspace.billing_or_none)

    def test_workspace_lists_accessible_projects(self) -> None:
        workspace = Workspace.objects.create(name="Test workspace")
        visible = self.create_project(
            workspace,
            name="Visible project",
            slug="visible-project",
        )
        hidden = self.create_project(
            workspace,
            name="Hidden project",
            slug="hidden-project",
            access_control=Project.ACCESS_PRIVATE,
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, visible.name)
        self.assertNotContains(response, hidden.name, status_code=200)
        widget_url = reverse(
            "widget-image",
            kwargs={
                "path": workspace.get_url_path(),
                "widget": "open",
                "color": "graph",
                "extension": "png",
            },
        )
        self.assertContains(response, f'content="http://example.com{widget_url}"')

    def test_my_workspaces_lists_only_explicit_assignments(self) -> None:
        user = create_test_user()
        assigned = Workspace.objects.create(name="Assigned workspace")
        unassigned = Workspace.objects.create(name="Unassigned workspace")
        assigned.add_owner(user)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(reverse("workspaces"))

        self.assertContains(response, assigned.name)
        self.assertNotContains(response, unassigned.name, status_code=200)

    @override_settings(OFFER_HOSTING=True)
    def test_single_public_libre_project_names_workspace(self) -> None:
        billing = Billing.objects.create(
            plan=Plan.objects.create(
                name="Libre", slug="libre", change_access_control=False
            )
        )
        workspace = billing.workspace
        project = self.create_project(
            workspace, name="Libre example", slug="libre-example"
        )
        for url in (workspace.get_absolute_url(), project.get_absolute_url()):
            response = self.client.get(url)
            self.assertContains(
                response, f'href="{workspace.get_absolute_url()}">{project.name}</a>'
            )
        self.assertEqual(str(workspace), str(workspace.pk))

        owner = create_test_user()
        workspace.add_owner(owner)
        self.client.force_login(owner)
        response = self.client.get(reverse("workspaces"), {"q": project.name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            html.fromstring(response.content).xpath(
                'normalize-space(//th[@class="object-link"]/a[@href=$url])',
                url=workspace.get_absolute_url(),
            ),
            project.name,
        )

    def test_workspace_name_stays_opaque_for_a_restricted_project(self) -> None:
        reader = create_test_user()
        creator = create_another_user()
        self.client.force_login(creator)
        for access in (Project.ACCESS_PRIVATE, Project.ACCESS_CUSTOM):
            with self.subTest(access=access):
                workspace = Workspace.objects.create(name_managed=True)
                workspace.add_owner(reader)
                creator.groups.add(
                    workspace.defined_groups.get(name=WORKSPACE_PROJECT_CREATORS_GROUP)
                )
                project = self.create_project(
                    workspace,
                    name=f"Restricted name {access}",
                    slug=f"restricted-name-{access}",
                    access_control=access,
                )
                team = Group.objects.create(
                    name="Project readers", defining_project=project
                )
                team.projects.add(project)
                team.roles.add(Role.objects.get(name="Administration"))
                reader.groups.add(team)
                response = self.client.get(workspace.get_absolute_url())
                self.assertContains(response, str(workspace.pk))
                self.assertNotContains(response, project.name)
                response = self.client.get(reverse("workspaces"), {"q": project.name})
                self.assertEqual(list(response.context["object_list"]), [])

                self.client.force_login(reader)
                response = self.client.get(workspace.get_absolute_url())
                self.assertContains(response, project.name)
                self.assertEqual(response.context["title"], str(workspace.pk))
                response = self.client.get(reverse("workspaces"), {"q": project.name})
                self.assertEqual(list(response.context["object_list"]), [])
                self.client.force_login(creator)

    def test_automatic_workspace_label_tracks_project_changes(self) -> None:
        workspace = Workspace.objects.create(name_managed=True)
        destination = Workspace.objects.create(name_managed=True)
        project = self.create_project(
            workspace, name="Original project", slug="original"
        )
        self.assertEqual(workspace.get_display_name(), project.name)
        with acting_user_context(get_test_actor(self)):
            project.name = "Renamed project"
            project.save(update_fields=["name"])
            self.assertEqual(workspace.get_display_name(), project.name)
            project.access_control = Project.ACCESS_PROTECTED
            project.save(update_fields=["access_control"])
            self.assertEqual(workspace.get_display_name(), str(workspace.pk))
            project.access_control = Project.ACCESS_PRIVATE
            project.save(update_fields=["access_control"])
            self.assertEqual(workspace.get_display_name(), str(workspace.pk))
            audit_state = team_state(workspace.get_owners_group()) or {}
            self.assertEqual(audit_state.get("workspace_name"), str(workspace.pk))
            sibling = self.create_project(
                workspace, name="Public project", slug="public"
            )
            self.assertEqual(workspace.get_display_name(), str(workspace.pk))
            sibling.workspace = destination
            sibling.save(update_fields=["workspace"])
            self.assertEqual(destination.get_display_name(), sibling.name)
            move = sibling.change_set.get(action=ActionEvents.MOVE_PROJECT)
            self.assertEqual(move.details["workspace_name"], str(destination.pk))
            self.assertEqual(move.details["old_workspace_name"], str(workspace.pk))
            sibling.delete()
            self.assertEqual(destination.get_display_name(), str(destination.pk))
            project.workspace = destination
            project.save(update_fields=["workspace"])
            move = project.change_set.get(action=ActionEvents.MOVE_PROJECT)
            self.assertEqual(move.details["old_workspace_name"], str(workspace.pk))

    def test_workspace_display_names_use_one_query(self) -> None:
        user = create_test_user()
        for name in ("Zulu", "Alpha"):
            workspace = Workspace.objects.create(name_managed=True)
            workspace.add_owner(user)
            self.create_project(workspace, name=name, slug=name.lower())
        workspaces = (
            Workspace.objects.relevant_to(user)
            .with_display_names()
            .only("id")
            .order_by_display_name()
        )
        with self.assertNumQueries(1):
            self.assertEqual(
                [workspace.display_name for workspace in workspaces], ["Alpha", "Zulu"]
            )

    def test_my_workspaces_does_not_expand_superuser_access(self) -> None:
        user = create_test_user()
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        assigned = Workspace.objects.create(name="Assigned admin workspace")
        unassigned = Workspace.objects.create(name="Unassigned admin workspace")
        assigned.add_owner(user)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(reverse("workspaces"))

        self.assertContains(response, assigned.name)
        self.assertNotContains(response, unassigned.name, status_code=200)

    def test_navigation_anonymous(self) -> None:
        user = create_test_user()
        for name in ("First workspace", "Second workspace"):
            Workspace.objects.create(name=name).add_owner(user)

        anonymous = get_anonymous()
        with self.assertNumQueries(0):
            self.assertEqual(list(Workspace.objects.relevant_to(anonymous)), [])

        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [])
        self.assertNotContains(response, 'id="workspaces-menu"')

    def test_navigation_ignores_public_single_project_workspaces(self) -> None:
        user = create_test_user()
        for index in range(12):
            workspace = Workspace.objects.create(name=f"Public workspace {index}")
            self.create_project(
                workspace, name=f"Public {index}", slug=f"public-{index}"
            )

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [])
        self.assertNotContains(response, 'id="workspaces-menu"')

    def test_navigation_ignores_watched_single_project_workspaces(self) -> None:
        user = create_test_user()
        for index in range(3):
            workspace = Workspace.objects.create(name=f"Watched workspace {index}")
            project = self.create_project(
                workspace, name=f"Watched {index}", slug=f"watched-{index}"
            )
            user.profile.watched.add(project)

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [])
        self.assertNotContains(response, 'id="workspaces-menu"')

    def test_navigation_watched_workspace_counts_all_projects(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Watched multi-project workspace")
        watched = self.create_project(workspace, name="Watched project", slug="watched")
        hidden = self.create_project(
            workspace,
            name="Hidden project",
            slug="hidden",
            access_control=Project.ACCESS_PRIVATE,
        )
        user.profile.watched.add(watched)

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [workspace])
        self.assertNotContains(response, 'id="workspaces-menu"')

        response = self.client.get(reverse("workspaces"))
        self.assertContains(response, workspace.name)
        response = self.client.get(workspace.get_absolute_url())
        self.assertContains(response, watched.name)
        self.assertNotContains(response, hidden.name)

    def test_navigation_explicit_single_project_and_empty_workspaces(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Assigned single-project workspace")
        workspace.add_owner(user)
        self.create_project(workspace, name="Assigned project", slug="assigned")

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [workspace])
        self.assertNotContains(response, 'id="workspaces-menu"')

        empty = Workspace.objects.create(name="Assigned empty workspace")
        empty.add_owner(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [empty, workspace])
        self.assertContains(response, 'id="workspaces-menu"', count=1)
        links = html.fromstring(response.content).xpath(
            '//ul[@aria-labelledby="workspaces-menu"]//a/@href'
        )
        self.assertEqual(
            links,
            [
                empty.get_absolute_url(),
                workspace.get_absolute_url(),
                reverse("workspaces"),
            ],
        )

    def test_navigation_deduplicates_watched_and_explicit_workspaces(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Overlapping workspace")
        workspace.add_owner(user)
        for index in range(2):
            project = self.create_project(
                workspace, name=f"Overlap {index}", slug=f"overlap-{index}"
            )
            user.profile.watched.add(project)

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [workspace])
        self.assertNotContains(response, 'id="workspaces-menu"')
        response = self.client.get(reverse("workspaces"))
        self.assertEqual(list(response.context["object_list"]), [workspace])

    def test_navigation_filters_inaccessible_watched_projects(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Inaccessible workspace")
        for index in range(2):
            project = self.create_project(
                workspace,
                name=f"Private {index}",
                slug=f"private-{index}",
                access_control=Project.ACCESS_PRIVATE,
            )
            user.profile.watched.add(project)

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [])
        self.assertNotContains(response, 'id="workspaces-menu"')
        response = self.client.get(reverse("workspaces"))
        self.assertNotContains(response, workspace.name)
        self.assertEqual(self.client.get(workspace.get_absolute_url()).status_code, 404)

    def test_navigation_workspace_permissions_do_not_grant_project_access(self) -> None:
        user = create_test_user()
        for index in range(2):
            workspace = Workspace.objects.create(
                name=f"Explicit private workspace {index}"
            )
            workspace.add_owner(user)
            hidden = self.create_project(
                workspace,
                name=f"Private assigned {index}",
                slug=f"private-assigned-{index}",
                access_control=Project.ACCESS_PRIVATE,
            )

            self.client.force_login(user)
            response = self.client.get(workspace.get_absolute_url())
            self.assertNotContains(response, hidden.name)
            self.assertEqual(
                self.client.get(hidden.get_absolute_url()).status_code, 404
            )

        response = self.client.get(reverse("about"))
        self.assertContains(response, 'id="workspaces-menu"')

    def test_navigation_does_not_expand_superuser_access(self) -> None:
        user = create_test_user()
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        for index in range(2):
            workspace = Workspace.objects.create(name=f"Unassigned workspace {index}")
            for project_index in range(2):
                self.create_project(
                    workspace,
                    name=f"Project {index} {project_index}",
                    slug=f"project-{index}-{project_index}",
                )

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], [])
        self.assertNotContains(response, 'id="workspaces-menu"')

    def test_navigation_bounded_and_ordered_with_full_listing(self) -> None:
        user = create_test_user()
        workspaces = []
        for index in range(12):
            workspace = Workspace.objects.create(name=f"Workspace {index:02d}")
            workspaces.append(workspace)
            # Watched-only workspaces must also remain reachable beyond the cap.
            for project_index in range(2):
                project = self.create_project(
                    workspace,
                    name=f"Project {index} {project_index}",
                    slug=f"project-{index}-{project_index}",
                )
                user.profile.watched.add(project)

        # Make creation order differ from alphabetical order.
        workspaces[-1].name = "First workspace"
        with acting_user_context(user):
            workspaces[-1].save(update_fields=["name"])
        expected = [workspaces[-1], *workspaces[:-1]]

        self.client.force_login(user)
        response = self.client.get(reverse("about"))
        self.assertEqual(response.context["navigation_workspaces"], expected[:10])
        links = html.fromstring(response.content).xpath(
            '//ul[@aria-labelledby="workspaces-menu"]//a/@href'
        )
        self.assertEqual(
            links,
            [workspace.get_absolute_url() for workspace in expected[:10]]
            + [reverse("workspaces")],
        )
        response = self.client.get(reverse("workspaces"))
        self.assertEqual(list(response.context["object_list"]), expected)

        # Permission caches may take queries to initialize. Once constructed,
        # the queryset must select workspaces and their link data in one query.
        queryset = (
            Workspace.objects.relevant_to(user)
            .only("id", "name")
            .order_by("name", "pk")
        )
        with self.assertNumQueries(1):
            self.assertEqual(
                [
                    (str(workspace), workspace.get_absolute_url())
                    for workspace in queryset
                ],
                [
                    (str(workspace), workspace.get_absolute_url())
                    for workspace in expected
                ],
            )

    def test_workspace_operations_always_offer_project_creation(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Project creation workspace")
        workspace.add_owner(user)
        self.create_project(
            workspace,
            name="Existing project",
            slug="existing-project",
        )

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        create_url = f"{reverse('create-project')}?workspace={workspace.pk}"
        self.assertContains(response, create_url)

    def test_workspace_always_shows_upload_placeholder(self) -> None:
        workspace = Workspace.objects.create(name="Upload workspace")
        self.create_project(
            workspace,
            name="Empty project",
            slug="empty-project",
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, "Upload translation")
        self.assertContains(
            response, "Uploading translations at this level is not supported."
        )
        self.assertContains(response, 'data-bs-target="#projects"')
        self.assertNotContains(
            response,
            "Download translation files as ZIP file",
            status_code=200,
        )

    def test_workspace_project_sort_does_not_affect_search_sort(self) -> None:
        workspace = Workspace.objects.create(name="Test workspace")
        self.create_project(
            workspace,
            name="Visible project",
            slug="visible-project",
        )

        response = self.client.get(workspace.get_absolute_url(), {"sort_by": "name"})

        self.assertEqual(response.context["projects"].paginator.sort_by, "name")
        self.assertEqual(
            response.context["search_form"].sort_query, "component,-priority"
        )

    def test_workspace_project_listing_shows_review_columns(self) -> None:
        workspace = Workspace.objects.create(name="Review workspace")
        self.create_project(
            workspace,
            name="Review project",
            slug="review-project",
            translation_review=True,
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, "Approved")
        self.assertContains(response, "Unreviewed")

    def test_workspace_project_listing_hides_review_columns(self) -> None:
        workspace = Workspace.objects.create(name="No review workspace")
        self.create_project(
            workspace,
            name="No review project",
            slug="no-review-project",
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertNotContains(response, "Unreviewed", status_code=200)

    def test_workspace_project_listing_ignores_hidden_review_projects(self) -> None:
        workspace = Workspace.objects.create(name="Hidden review workspace")
        self.create_project(
            workspace,
            name="Visible no review project",
            slug="visible-no-review-project",
        )
        self.create_project(
            workspace,
            name="Hidden review project",
            slug="hidden-review-project",
            access_control=Project.ACCESS_PRIVATE,
            translation_review=True,
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, "Visible no review project")
        self.assertNotContains(response, "Hidden review project", status_code=200)
        self.assertNotContains(response, "Unreviewed", status_code=200)

    def test_workspace_without_accessible_projects_is_not_visible(self) -> None:
        workspace = Workspace.objects.create(name="Private workspace")
        self.create_project(
            workspace,
            name="Private project",
            slug="private-project",
            access_control=Project.ACCESS_PRIVATE,
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertEqual(response.status_code, 404)

    def test_empty_workspace_is_not_visible(self) -> None:
        workspace = Workspace.objects.create(name="Empty workspace")

        response = self.client.get(workspace.get_absolute_url())

        self.assertEqual(response.status_code, 404)

    def test_empty_workspace_is_visible_to_site_admin(self) -> None:
        user = create_test_user()
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        workspace = Workspace.objects.create(name="Empty admin workspace")

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, workspace.name)
        self.assertNotContains(response, 'data-bs-target="#billing"', status_code=200)

    def test_workspace_settings_are_visible_to_workspace_owner(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Settings workspace")
        workspace.add_owner(user)
        settings_url = reverse("settings", kwargs={"path": workspace.get_url_path()})
        integrations_url = reverse("workspace-integrations", args=[workspace.pk])

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, settings_url)
        self.assertContains(response, integrations_url)
        self.assertNotContains(response, 'data-bs-target="#settings"', status_code=200)

        response = self.client.get(settings_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["object"], workspace)

    @override_settings(DEFAULT_COMMIT_MESSAGE="Site default workspace commit")
    def test_workspace_settings_show_site_default_message_control(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Settings workspace")
        workspace.add_owner(user)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(
            reverse("settings", kwargs={"path": workspace.get_url_path()})
        )

        self.assertContains(
            response, 'data-site-default-value="Site default workspace commit"'
        )
        self.assertContains(response, "Restore site default")

    def test_workspace_settings_are_hidden_without_workspace_edit(self) -> None:
        workspace = Workspace.objects.create(name="Public workspace")
        self.create_project(
            workspace,
            name="Public project",
            slug="public-project",
        )
        settings_url = reverse("settings", kwargs={"path": workspace.get_url_path()})

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, "Public project")
        self.assertNotContains(response, settings_url, status_code=200)
        self.assertNotContains(response, 'data-bs-target="#settings"', status_code=200)

    def test_empty_workspace_can_be_removed_by_owner(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Removal workspace")
        workspace.add_owner(user)
        moved_project = self.create_project(
            workspace,
            name="Moved project",
            slug="moved-before-workspace-removal",
        )
        moved_project_change = Change.objects.create(
            user=get_test_actor(self),
            project=moved_project,
            action=ActionEvents.CREATE_PROJECT,
        )
        workspace_change = Change.objects.create(
            user=get_test_actor(self),
            workspace=workspace,
            action=ActionEvents.WORKSPACE_SETTING_CHANGE,
        )
        moved_project.workspace = None
        self.enterContext(acting_user_context(user))
        moved_project.save(update_fields=["workspace"])
        moved_project_change.refresh_from_db()
        self.assertEqual(moved_project_change.workspace_id, workspace.pk)

        workspace_id = workspace.pk
        workspace_group_ids = list(
            workspace.defined_groups.values_list("pk", flat=True)
        )
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, 'data-bs-target="#organize"')
        self.assertContains(response, remove_url)
        self.assertContains(response, "Workspace to remove")

        response = self.client.post(
            remove_url,
            {"confirm": workspace.name},
        )

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "The workspace has been removed.")
        self.assertFalse(Workspace.objects.filter(pk=workspace_id).exists())
        self.assertFalse(Group.objects.filter(pk__in=workspace_group_ids).exists())
        moved_project_change.refresh_from_db()
        self.assertIsNone(moved_project_change.workspace_id)
        self.assertEqual(moved_project_change.project_id, moved_project.pk)
        self.assertFalse(Change.objects.filter(pk=workspace_change.pk).exists())

    @http_mock.activate
    @mock_dns("api.github.com")
    def test_workspace_removal_uninstalls_github_app(self) -> None:
        """Cascading the installation away must not orphan the app on GitHub."""
        user = create_test_user()
        workspace = Workspace.objects.create(name="GitHub removal workspace")
        workspace.add_owner(user)
        GitHubAppCredentials.objects.create(
            hostname="github.com",
            app_id="99999",
            app_slug="weblate-app",
            private_key=generate_private_key(),
            webhook_secret="secret",
            client_id="Iv1.testclientid",
            client_secret="client-secret",
        )
        GitHubInstallation.objects.create(
            installation_id="12345",
            target_type="Organization",
            target_login="test-org",
            workspace=workspace,
        )
        http_mock.register(
            "DELETE",
            "https://api.github.com/app/installations/12345",
            status_code=204,
        )
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        verification = self.client.post(remove_url, {"confirm": workspace.name})
        self.assertTrue(
            verification["Location"].startswith(reverse("first-factor-verify"))
        )
        self.assertTrue(Workspace.objects.filter(pk=workspace.pk).exists())
        self.assertEqual(len(http_mock.calls), 0)
        response = self.client.post(
            verification["Location"], {"password": "testpassword"}
        )

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertFalse(Workspace.objects.filter(pk=workspace.pk).exists())
        self.assertEqual(
            [(call.request.method, call.request.url) for call in http_mock.calls],
            [("DELETE", "https://api.github.com/app/installations/12345")],
        )

    @http_mock.activate
    @mock_dns("api.github.com")
    def test_workspace_removal_survives_github_failure(self) -> None:
        """A GitHub outage must not block removing the workspace."""
        user = create_test_user()
        workspace = Workspace.objects.create(name="GitHub failure workspace")
        workspace.add_owner(user)
        GitHubAppCredentials.objects.create(
            hostname="github.com",
            app_id="99999",
            app_slug="weblate-app",
            private_key=generate_private_key(),
            webhook_secret="secret",
            client_id="Iv1.testclientid",
            client_secret="client-secret",
        )
        GitHubInstallation.objects.create(
            installation_id="12345",
            target_type="Organization",
            target_login="test-org",
            workspace=workspace,
        )
        uninstall = http_mock.register(
            "DELETE",
            "https://api.github.com/app/installations/12345",
            status_code=500,
        )
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        verification = self.client.post(remove_url, {"confirm": workspace.name})
        with patch("weblate.vcs.github.report_error"):
            response = self.client.post(
                verification["Location"], {"password": "testpassword"}
            )

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertFalse(Workspace.objects.filter(pk=workspace.pk).exists())
        self.assertEqual(len(uninstall.calls), 1)

    def test_workspace_removal_requires_matching_name(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Confirmation workspace")
        workspace.add_owner(user)
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.post(
            remove_url,
            {"confirm": "Wrong workspace"},
            follow=True,
        )

        self.assertContains(
            response,
            "The workspace name does not match the one marked for removal!",
        )
        self.assertTrue(Workspace.objects.filter(pk=workspace.pk).exists())

    def test_workspace_removal_is_hidden_without_workspace_edit(self) -> None:
        workspace = Workspace.objects.create(name="Protected workspace")
        project = self.create_project(
            workspace,
            name="Visible project",
            slug="visible-removal-project",
        )
        user = create_another_user()
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(project.get_absolute_url())
        self.assertEqual(response.status_code, 200)

        response = self.client.get(workspace.get_absolute_url())

        self.assertNotContains(response, 'data-bs-target="#organize"', status_code=200)
        self.assertNotContains(response, remove_url, status_code=200)

        response = self.client.post(remove_url, {"confirm": workspace.name})

        self.assertEqual(response.status_code, 404)
        self.assertTrue(Workspace.objects.filter(pk=workspace.pk).exists())

    def test_workspace_with_projects_can_not_be_removed(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Project workspace")
        workspace.add_owner(user)
        self.create_project(
            workspace,
            name="Remaining project",
            slug="remaining-project",
        )
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, 'data-bs-target="#organize"')
        self.assertContains(
            response,
            "The workspace cannot be removed while it contains projects.",
        )
        self.assertNotContains(response, remove_url, status_code=200)

        response = self.client.post(
            remove_url,
            {"confirm": workspace.name},
            follow=True,
        )

        self.assertContains(
            response,
            "The workspace cannot be removed while it contains projects.",
        )
        self.assertTrue(Workspace.objects.filter(pk=workspace.pk).exists())

    def test_billing_workspace_can_not_be_removed(self) -> None:
        user = create_test_user()
        billing = create_test_billing(user, invoice=False)
        workspace = billing.workspace
        remove_url = reverse("workspace-remove", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, 'data-bs-target="#organize"')
        self.assertContains(
            response,
            "A workspace associated with billing cannot be removed.",
        )
        self.assertNotContains(response, remove_url, status_code=200)

        response = self.client.post(
            remove_url,
            {"confirm": workspace.name},
            follow=True,
        )

        self.assertContains(
            response,
            "A workspace associated with billing cannot be removed.",
        )
        self.assertTrue(Workspace.objects.filter(pk=workspace.pk).exists())

    def test_workspace_settings_update_name_as_workspace_owner(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Original view workspace")
        workspace.add_owner(user)
        settings_url = reverse("settings", kwargs={"path": workspace.get_url_path()})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.post(settings_url, {"name": "Renamed view workspace"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], settings_url)
        workspace.refresh_from_db()
        self.assertEqual(workspace.name, "Renamed view workspace")
        change = workspace.change_set.get(action=ActionEvents.WORKSPACE_SETTING_CHANGE)
        self.assertEqual(change.user, user)
        self.assertEqual(change.details["field"], "name")

    def test_managed_empty_name_can_save_other_settings(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="", name_managed=True)
        workspace.add_owner(user)
        url = reverse("settings", kwargs={"path": workspace.get_url_path()})
        self.client.force_login(user)

        response = self.client.post(url, {"name": "", "propagation_scope": "workspace"})

        self.assertEqual(response.status_code, 302)
        workspace.refresh_from_db()
        self.assertEqual(workspace.name, "")
        self.assertTrue(workspace.name_managed)
        self.assertEqual(workspace.propagation_scope, "workspace")

    def test_automatic_mode_ignores_submitted_name(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Customer name", name_managed=True)
        workspace.add_owner(user)
        url = reverse("settings", kwargs={"path": workspace.get_url_path()})
        self.client.force_login(user)

        response = self.client.post(
            url, {"name_managed_present": "1", "name_managed": "on", "name": "x" * 101}
        )

        self.assertEqual(response.status_code, 302)
        workspace.refresh_from_db()
        self.assertEqual(workspace.name, "Customer name")
        self.assertTrue(workspace.name_managed)

    def test_workspace_naming_mode_switches_between_custom_and_billing(self) -> None:
        user = create_test_user()
        billing = create_test_billing(user)
        workspace = billing.workspace
        url = reverse("settings", kwargs={"path": workspace.get_url_path()})
        self.client.force_login(user)

        response = self.client.post(
            url, {"name_managed_present": "1", "name": "Custom"}
        )
        self.assertEqual(response.status_code, 302)
        workspace.refresh_from_db()
        self.assertFalse(workspace.name_managed)
        self.assertEqual(workspace.name, "Custom")
        change = workspace.change_set.get(
            action=ActionEvents.WORKSPACE_SETTING_CHANGE, details__field="name_managed"
        )
        self.assertEqual(change.user, user)

        billing.customer_name = "Customer"
        billing.save(update_fields=["customer_name"])
        workspace.refresh_from_db()
        self.assertEqual(workspace.name, "Custom")

        response = self.client.post(url, {"name_managed_present": "1", "name": ""})
        self.assertEqual(response.status_code, 302)
        workspace.refresh_from_db()
        self.assertEqual(workspace.get_display_name(), str(workspace.pk))

        response = self.client.post(
            url, {"name_managed_present": "1", "name_managed": "on"}
        )
        self.assertEqual(response.status_code, 302)
        workspace.refresh_from_db()
        self.assertTrue(workspace.name_managed)
        self.assertEqual(workspace.get_display_name(), "Customer")

    def test_customerless_workspace_can_be_found_by_uuid(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="", name_managed=True)
        workspace.add_owner(user)
        self.client.force_login(user)

        response = self.client.get(reverse("workspaces"), {"q": str(workspace.pk)[:8]})

        self.assertContains(response, str(workspace.pk))

    def test_workspace_propagation_settings(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Propagation settings")
        workspace.add_owner(user)
        url = reverse("settings", kwargs={"path": workspace.get_url_path()})
        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(url)
        self.assertContains(response, 'name="propagation_scope"')
        self.assertEqual(workspace.propagation_scope, "project")
        for scope in ("workspace", "component_name", "project"):
            with self.subTest(scope=scope):
                response = self.client.post(url, {"propagation_scope": scope})
                self.assertEqual(response.status_code, 302)
                workspace.refresh_from_db()
                self.assertEqual(workspace.propagation_scope, scope)
                change = workspace.change_set.filter(
                    details__field="propagation_scope"
                ).latest("pk")
                self.assertEqual(change.user, user)
        response = self.client.post(url, {"propagation_scope": "invalid"})
        self.assertEqual(response.status_code, 200)
        workspace.refresh_from_db()
        self.assertEqual(workspace.propagation_scope, "project")
        self.client.post(url, {"propagation_scope": "workspace"})
        self.client.post(url, {"name": "Renamed"})
        workspace.refresh_from_db()
        self.assertEqual(workspace.propagation_scope, "workspace")

    def test_workspace_settings_update_denied_without_workspace_edit(self) -> None:
        workspace = Workspace.objects.create(name="Read-only workspace")
        self.create_project(
            workspace,
            name="Read-only project",
            slug="read-only-project",
        )
        user = create_another_user()

        self.client.login(username=user.username, password="testpassword")
        response = self.client.post(
            reverse("settings", kwargs={"path": workspace.get_url_path()}),
            {"name": "Denied workspace", "propagation_scope": "workspace"},
        )

        self.assertEqual(response.status_code, 404)
        workspace.refresh_from_db()
        self.assertEqual(workspace.name, "Read-only workspace")
        self.assertEqual(workspace.propagation_scope, "project")

    def test_empty_billing_workspace_is_visible_to_workspace_owner(self) -> None:
        user = create_test_user()
        billing = create_test_billing(user, invoice=False)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(billing.workspace.get_absolute_url())

        self.assertContains(response, billing.workspace.name)
        self.assertContains(
            response, f"{reverse('create-project')}?workspace={billing.workspace_id}"
        )
        self.assertContains(response, "Add new translation project")
        self.assertContains(response, billing.get_absolute_url())
        self.assertNotContains(response, 'data-bs-target="#billing"', status_code=200)
        self.assertNotContains(response, "Billing plan", status_code=200)

    def test_empty_billing_workspace_project_url_checks_current_billing(self) -> None:
        user = create_test_user()
        billing = create_test_billing(user, invoice=False)
        other = Billing.objects.create(plan=billing.plan)
        other.workspace.add_owner(user)
        self.create_project(
            other.workspace,
            name="Other billed project",
            slug="other-billed-project",
        )

        self.client.login(username=user.username, password="testpassword")
        with patch.object(
            BillingQuerySet,
            "for_user_within_limits",
            side_effect=AssertionError,
        ):
            response = self.client.get(billing.workspace.get_absolute_url())

        self.assertContains(response, billing.workspace.name)
        self.assertContains(
            response, f"{reverse('create-project')}?workspace={billing.workspace_id}"
        )

    def test_project_breadcrumbs_include_workspace(self) -> None:
        workspace = Workspace.objects.create(name="Breadcrumb workspace")
        project = self.create_project(
            workspace,
            name="Breadcrumb project",
            slug="breadcrumb-project",
        )
        project = parse_path(None, (project.slug,), (Project,))
        self.assertIsInstance(project, Project)

        with self.assertNumQueries(0):
            breadcrumbs = list(get_breadcrumbs(project))

        self.assertEqual(
            breadcrumbs,
            [
                (workspace.get_absolute_url(), workspace.name),
                (project.get_absolute_url(), project.name),
            ],
        )

    def test_workspace_url_path_parsing(self) -> None:
        workspace = Workspace.objects.create(name="Path workspace")

        self.assertEqual(
            workspace.get_url_path(), ("-", "workspace", str(workspace.pk))
        )
        self.assertEqual(
            parse_path(None, workspace.get_url_path(), (Workspace,)), workspace
        )

    def test_workspace_url_path_requires_opt_in(self) -> None:
        workspace = Workspace.objects.create(name="Unsupported path workspace")

        with self.assertRaises(UnsupportedPathObjectError):
            parse_path(None, workspace.get_url_path(), (Project,))

    def test_workspace_with_deferred_name_does_not_eager_load(self) -> None:
        workspace = Workspace.objects.create(name="Deferred workspace")

        deferred = Workspace.objects.only("id").get(pk=workspace.pk)

        self.assertEqual(deferred.pk, workspace.pk)
        self.assertIn("name", deferred.get_deferred_fields())

    def test_workspace_url_path_rejects_invalid_uuid(self) -> None:
        with self.assertRaisesMessage(Http404, "Invalid workspace id"):
            parse_path(None, ("-", "workspace", "not-a-uuid"), (Workspace,))

    def test_workspace_name_change_history(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Original workspace")
        workspace.add_owner(user)

        self.enterContext(acting_user_context(user))
        workspace.name = "Renamed workspace"
        workspace.save()

        change = workspace.change_set.get(action=ActionEvents.WORKSPACE_SETTING_CHANGE)
        self.assertEqual(change.user, user)
        self.assertEqual(change.path_object, workspace)
        self.assertEqual(change.get_absolute_url(), workspace.get_absolute_url())
        self.assertEqual(change.details["field"], "name")
        self.assertEqual(change.details["old"], "Original workspace")
        self.assertEqual(change.details["target"], "Renamed workspace")
        self.assertEqual(
            change.get_details_display(viewer=user),
            'Workspace name changed from "Original workspace" to "Renamed workspace".',
        )

    def test_workspace_history_tab_shows_changes(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Original tab workspace")
        workspace.add_owner(user)
        self.enterContext(acting_user_context(user))
        workspace.name = "Renamed tab workspace"
        workspace.save()

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, 'data-bs-target="#history"')
        self.assertContains(response, "Insights")
        self.assertContains(response, "Failing checks")
        self.assertContains(response, "Workspace name changed")
        self.assertContains(response, "Browse all workspace changes")
        self.assertContains(
            response, reverse("changes", kwargs={"path": workspace.get_url_path()})
        )
        self.assertContains(
            response, reverse("checks", kwargs={"path": workspace.get_url_path()})
        )

    def test_workspace_history_tab_shows_project_changes(self) -> None:
        workspace = Workspace.objects.create(name="History tab workspace")
        visible = self.create_project(
            workspace,
            name="Visible tab history project",
            slug="visible-tab-history-project",
        )
        hidden = self.create_project(
            workspace,
            name="Hidden tab history project",
            slug="hidden-tab-history-project",
            access_control=Project.ACCESS_PRIVATE,
        )
        visible.change_set.create(
            user=get_test_actor(self), action=ActionEvents.CREATE_PROJECT
        )
        hidden.change_set.create(
            user=get_test_actor(self), action=ActionEvents.CREATE_PROJECT
        )

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, "Visible tab history project")
        self.assertNotContains(response, "Hidden tab history project", status_code=200)

    def test_workspace_changes_include_workspace_changes(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Original browse workspace")
        workspace.add_owner(user)
        self.enterContext(acting_user_context(user))
        workspace.name = "Renamed browse workspace"
        workspace.save()

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(
            reverse("changes", kwargs={"path": workspace.get_url_path()})
        )

        self.assertContains(response, "Changes in Renamed browse workspace")
        self.assertContains(response, "Workspace name changed")

    def test_workspace_changes_denied_without_workspace_access(self) -> None:
        workspace = Workspace.objects.create(name="Denied history workspace")
        self.create_project(
            workspace,
            name="Denied history project",
            slug="denied-history-project",
            access_control=Project.ACCESS_PRIVATE,
        )

        response = self.client.get(
            reverse("changes", kwargs={"path": workspace.get_url_path()})
        )

        self.assertEqual(response.status_code, 404)

    def test_workspace_changes_include_accessible_project_changes(self) -> None:
        workspace = Workspace.objects.create(name="History workspace")
        visible = self.create_project(
            workspace,
            name="Visible history project",
            slug="visible-history-project",
        )
        hidden = self.create_project(
            workspace,
            name="Hidden history project",
            slug="hidden-history-project",
            access_control=Project.ACCESS_PRIVATE,
        )
        other_workspace = Workspace.objects.create(name="Other history workspace")
        other = self.create_project(
            other_workspace,
            name="Other history project",
            slug="other-history-project",
        )
        visible.change_set.create(
            user=get_test_actor(self), action=ActionEvents.CREATE_PROJECT
        )
        hidden.change_set.create(
            user=get_test_actor(self), action=ActionEvents.CREATE_PROJECT
        )
        other.change_set.create(
            user=get_test_actor(self), action=ActionEvents.CREATE_PROJECT
        )

        response = self.client.get(
            reverse("changes", kwargs={"path": workspace.get_url_path()})
        )

        self.assertContains(response, visible.name)
        self.assertNotContains(response, hidden.name, status_code=200)
        self.assertNotContains(response, other.name, status_code=200)

    def test_workspace_changes_rss(self) -> None:
        workspace = Workspace.objects.create(name_managed=True)
        project = self.create_project(
            workspace,
            name="RSS history project",
            slug="rss-history-project",
        )
        project.change_set.create(
            user=get_test_actor(self), action=ActionEvents.CREATE_PROJECT
        )

        response = self.client.get(
            reverse("changes-rss", kwargs={"path": workspace.get_url_path()})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/rss+xml; charset=utf-8")
        self.assertContains(response, f"Recent changes in {project.name}")
        self.assertContains(
            response, f"All recent changes made using Weblate in {project.name}."
        )

    def test_workspace_language_label_resolves_automatic_name(self) -> None:
        workspace = Workspace.objects.create(name_managed=True)
        project = self.create_project(
            workspace,
            name="Workspace language project",
            slug="workspace-language-project",
        )
        language = Language.objects.get(code="cs")
        expected = f"{project.name} - {language}"
        self.assertEqual(str(WorkspaceLanguage(workspace, language)), expected)

        annotated = Workspace.objects.with_display_names().get(pk=workspace.pk)
        with self.assertNumQueries(0):
            self.assertEqual(str(WorkspaceLanguage(annotated, language)), expected)

    def test_billing_link_is_shown_to_workspace_owner(self) -> None:
        user = create_test_user()
        billing = create_test_billing(user, invoice=False)
        project = Project.objects.create(
            name="Billed project",
            slug="billed-project",
            web="https://example.com/",
            access_control=Project.ACCESS_PUBLIC,
        )
        billing.add_project(project)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(billing.workspace.get_absolute_url())

        self.assertContains(response, billing.get_absolute_url())
        self.assertNotContains(response, 'data-bs-target="#billing"', status_code=200)
        self.assertNotContains(response, "Billing plan", status_code=200)

    def test_billing_link_is_hidden_without_billing_access(self) -> None:
        owner = create_test_user()
        user = create_another_user()
        billing = create_test_billing(owner, invoice=False)
        project = Project.objects.create(
            name="Shared project",
            slug="shared-project",
            web="https://example.com/",
            access_control=Project.ACCESS_PUBLIC,
        )
        billing.add_project(project)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(billing.workspace.get_absolute_url())

        self.assertContains(response, project.name)
        self.assertNotContains(response, 'data-bs-target="#billing"', status_code=200)
        self.assertNotContains(response, "Billing plan", status_code=200)
        self.assertNotContains(response, billing.get_absolute_url(), status_code=200)

    def test_access_tab_is_shown_to_workspace_owner(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Access workspace")
        workspace.add_owner(user)
        access_url = reverse("workspace-access", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, access_url)
        self.assertNotContains(response, 'data-bs-target="#access"', status_code=200)
        self.assertNotContains(response, "Project creators", status_code=200)

        response = self.client.get(access_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["object"], workspace)
        self.assertEqual(response.context["workspace"], workspace)

    def test_access_tab_is_hidden_without_member_management(self) -> None:
        user = create_test_user()
        workspace = Workspace.objects.create(name="Project creator workspace")
        groups = workspace.setup_groups()
        user.add_team(None, groups[WORKSPACE_PROJECT_CREATORS_GROUP])
        access_url = reverse("workspace-access", kwargs={"pk": workspace.pk})

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, workspace.name)
        self.assertNotContains(response, access_url, status_code=200)
        self.assertNotContains(response, 'data-bs-target="#access"', status_code=200)
        self.assertNotContains(response, "Access control", status_code=200)
        self.assertNotContains(response, "Code-hosting connections", status_code=200)

        response = self.client.get(access_url)

        self.assertEqual(response.status_code, 404)

    def test_workspace_team_names_are_unique(self) -> None:
        workspace = Workspace.objects.create(name="Team workspace")
        workspace.setup_groups()

        with self.assertRaisesMessage(
            ValidationError, "A team with this name already exists in this workspace."
        ):
            Group.objects.create(name="Owners", defining_workspace=workspace)

    def test_workspace_teams_use_all_languages(self) -> None:
        workspace = Workspace.objects.create(name="Language workspace")

        groups = workspace.setup_groups()

        self.assertEqual(
            groups[WORKSPACE_PROJECT_CREATORS_GROUP].language_selection, SELECTION_ALL
        )

    def test_workspace_team_save_normalizes_languages(self) -> None:
        workspace = Workspace.objects.create(name="Saved language workspace")
        group = Group.objects.create(name="Team", defining_workspace=workspace)
        Group.objects.filter(pk=group.pk).update(language_selection=SELECTION_MANUAL)

        group.refresh_from_db()
        group.name = "Renamed team"
        group.save(update_fields=["name"])

        group.refresh_from_db()
        self.assertEqual(group.language_selection, SELECTION_ALL)


class WorkspaceLanguageTest(FixtureComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = Workspace.objects.create(name="Review workspace")
        self.project.workspace = self.workspace
        self.project.translation_review = True
        self.project.save(update_fields=["workspace", "translation_review"])
        self.scope = WorkspaceLanguage(self.workspace, self.translation.language)
        self.client.force_login(self.user)

    def test_language_tab_and_overview(self) -> None:
        response = self.client.get(self.workspace.get_absolute_url())
        self.assertContains(response, 'data-bs-target="#languages"')
        self.assertContains(response, self.scope.get_absolute_url())
        response = self.client.get(self.scope.get_absolute_url())
        self.assertContains(response, self.scope.get_translate_url())
        self.assertContains(response, self.workspace.get_absolute_url())
        self.assertContains(response, "Approved")
        self.assertEqual(
            {translation.pk for translation in response.context["translations"]},
            {self.translation.pk},
        )

    def test_component_navigation_preserves_tab(self) -> None:
        page = get_paginator(
            self.get_request(), [self.translation] * 2, max_page_limit=1
        )
        with patch("weblate.workspaces.views.get_paginator", return_value=page):
            response = self.client.get(self.scope.get_absolute_url())
        document = html.fromstring(response.content)
        components = document.get_element_by_id("components")
        links = components.xpath('.//th//a[contains(@href, "sort_by=")]/@href')
        self.assertTrue(links)
        for link in links:
            self.assertTrue(link.endswith("#components"), link)
        next_page = components.xpath('.//a[@rel="next"]/@href')[0]
        self.assertTrue(next_page.endswith("#components"), next_page)
        self.assertEqual(components.xpath(".//form/@action"), ["#components"])

    def test_path_parsing(self) -> None:
        for parser in (parse_path, async_to_sync(aparse_path)):
            with self.subTest(parser=parser):
                obj = parser(None, self.scope.get_url_path(), (WorkspaceLanguage,))
                self.assertEqual(obj.workspace, self.workspace)
                self.assertEqual(obj.language, self.translation.language)
                with self.assertRaises(UnsupportedPathObjectError):
                    parser(None, self.scope.get_url_path(), (Workspace,))
                with self.assertRaises(Http404):
                    parser(
                        None,
                        [*self.workspace.get_url_path(), "-", "unknown"],
                        (WorkspaceLanguage,),
                    )
                with self.assertRaises(UnsupportedPathObjectError):
                    parser(
                        None,
                        [*self.scope.get_url_path(), "extra"],
                        (WorkspaceLanguage,),
                    )

    def test_shared_components_are_listed_but_not_in_editor_scope(self) -> None:
        shared_workspace = Workspace.objects.create(name="Shared workspace")
        shared_project = Project.objects.create(
            workspace=shared_workspace,
            name="Shared project",
            slug="shared-language-project",
            web="https://example.com/",
        )
        ComponentLink.objects.create(component=self.component, project=shared_project)
        scope = WorkspaceLanguage(shared_workspace, self.translation.language)
        response = self.client.get(scope.get_absolute_url())
        self.assertEqual(
            [translation.pk for translation in response.context["translations"]],
            [self.translation.pk],
        )
        request = self.get_request()
        _obj, units, _context = parse_path_units(
            request, scope.get_url_path(), (WorkspaceLanguage,)
        )
        self.assertFalse(units.exists())
        response = self.client.get(scope.get_translate_url())
        self.assertRedirects(response, f"{scope.get_absolute_url()}?q=#search")

    def test_linked_components_are_listed_once(self) -> None:
        shared_project = Project.objects.create(
            workspace=self.workspace,
            name="Shared project",
            slug="shared-language-project",
            web="https://example.com/",
        )
        ComponentLink.objects.create(component=self.component, project=shared_project)
        response = self.client.get(self.scope.get_absolute_url())
        self.assertEqual(len(response.context["translations"]), 1)

    def test_search_and_editor_preserve_scope(self) -> None:
        units = set(self.translation.unit_set.values_list("pk", flat=True))
        response = self.client.get(
            reverse("search", kwargs={"path": self.scope.get_url_path()}), {"q": ""}
        )
        self.assertEqual({unit.pk for unit in response.context["page_obj"]}, units)
        self.assertContains(response, self.scope.get_translate_url())
        for mode in ("translate", "zen"):
            with self.subTest(mode=mode):
                response = self.client.get(
                    reverse(mode, kwargs={"path": self.scope.get_url_path()})
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["object"].workspace, self.workspace)
                self.assertContains(response, self.scope.get_translate_url())
                if mode == "translate":
                    self.assertIsNone(response.context["project"])
                    self.assertEqual(response.context["unit_project"], self.project)
                    self.assertTrue(
                        response.context["next_unit_url"].startswith(
                            self.scope.get_translate_url()
                        )
                    )
                else:
                    for item in response.context["unitdata"]:
                        self.assertIn(item["unit"].pk, units)
                        self.assertEqual(
                            item["form"].helper.form_action,
                            reverse(
                                "save_zen", kwargs={"path": self.scope.get_url_path()}
                            ),
                        )
                        self.assertEqual(
                            item["suggestion_urls"]["unit_url"],
                            reverse(
                                "zen_unit", kwargs={"path": self.scope.get_url_path()}
                            ),
                        )

    def test_private_projects_and_restricted_components_are_filtered(self) -> None:
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        self.client.logout()
        self.assertEqual(
            self.client.get(self.scope.get_absolute_url()).status_code, 404
        )
        self.assertEqual(
            self.client.get(self.scope.get_translate_url()).status_code, 404
        )

    def test_scope_filters_units_and_rejects_other_language(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        other = self.component.translation_set.get(
            language=self.component.source_language
        )
        unit = other.unit_set.order_by("pk")[0]
        original = unit.target
        data = {
            "unit_id": str(unit.pk),
            "checksum": unit.checksum,
            "contentsum": hash_to_checksum(unit.edit_content_hash),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "initial_state": str(unit.state),
            "target_0": "Out of scope",
            "review": str(STATE_TRANSLATED),
        }
        response = self.client.post(self.scope.get_translate_url(), data)
        self.assertRedirects(response, self.scope.get_absolute_url())
        response = self.client.post(
            reverse("save_zen", kwargs={"path": self.scope.get_url_path()}), data
        )
        self.assertEqual(response.status_code, 400)
        unit.refresh_from_db()
        self.assertEqual(unit.target, original)

    def test_translation_and_review_save_preserve_scope(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        unit = self.translation.unit_set.order_by("pk")[0]
        data = {
            "unit_id": str(unit.pk),
            "checksum": unit.checksum,
            "contentsum": hash_to_checksum(unit.edit_content_hash),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "initial_state": str(unit.state),
            "target_0": "Workspace translation\n",
            "review": str(STATE_APPROVED),
        }
        response = self.client.post(self.scope.get_translate_url(), data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(self.scope.get_translate_url()))
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Workspace translation\n")
        self.assertEqual(unit.state, STATE_APPROVED)
        self.assertEqual(unit.change_set.order_by("-pk")[0].user, self.user)


class WorkspaceLanguageEditorTest(ReusableViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = Workspace.objects.create(name="Cross project reviews")
        self.project.workspace = self.workspace
        self.project.translation_review = True
        self.project.save(update_fields=["workspace", "translation_review"])
        self.second_project = self.create_project(
            name="Second", slug="second", workspace=self.workspace
        )
        self.second_component = self.create_po(
            name="second", project=self.second_project
        )
        self.second_translation = self.second_component.translation_set.get(
            language=self.translation.language
        )
        self.scope = WorkspaceLanguage(self.workspace, self.translation.language)

    def test_cross_project_navigation_and_project_settings(self) -> None:
        expected_ids = set(self.translation.unit_set.values_list("pk", flat=True))
        expected_ids.update(
            self.second_translation.unit_set.values_list("pk", flat=True)
        )
        url = self.scope.get_translate_url()
        seen = set()
        for offset in range(1, len(expected_ids) + 1):
            response = self.client.get(url, {"offset": offset})
            self.assertEqual(response.status_code, 200)
            unit = response.context["unit"]
            seen.add(unit.pk)
            self.assertEqual(
                response.context["unit_project"], unit.translation.component.project
            )
            self.assertTrue(response.context["next_unit_url"].startswith(url))
        self.assertEqual(seen, expected_ids)
        response = self.client.get(url, {"offset": len(expected_ids) + 1})
        self.assertRedirects(response, self.scope.get_absolute_url())

    def test_project_entry_uses_unit_owner_for_editor_features(self) -> None:
        unit = self.second_translation.unit_set.get(source=self.get_unit().source)
        navigation = ProjectLanguage(self.project, self.translation.language)
        units = Unit.objects.filter(pk=unit.pk).prefetch()

        with override_settings(
            WEBLATE_MACHINERY=(
                *settings.WEBLATE_MACHINERY,
                "weblate.machinery.dummy.DummyTranslation",
            )
        ):
            navigation_service = MachineryInstallation.objects.create(
                project=self.project, engine="dummy"
            )
            owner_service = MachineryInstallation.objects.create(
                project=self.second_project, engine="dummy"
            )
            allowed = MachineryInstallation.objects.create(
                workspace=self.workspace,
                engine="deepl",
                configuration={
                    "allowed_target_languages": [unit.translation.language.code]
                },
            )
            excluded = MachineryInstallation.objects.create(
                project=self.second_project,
                engine="deepl",
                configuration={"allowed_target_languages": ["zh_Hant"]},
            )
            with patch(
                "weblate.trans.views.edit.parse_path_units",
                return_value=(navigation, units, {"project": self.project}),
            ):
                response = self.client.get(navigation.get_translate_url())

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["project"], self.project)
            self.assertEqual(response.context["unit_project"], self.second_project)
            services = json.loads(response.context["machinery_services"])
            self.assertIn(owner_service.selector, services)
            self.assertNotIn(navigation_service.selector, services)
            self.assertIn(allowed.selector, services)
            self.assertNotIn(excluded.selector, services)
            response = self.client.post(
                reverse(
                    "js-translate",
                    kwargs={"unit_id": unit.pk, "service": owner_service.selector},
                )
            )
            self.assertContains(response, "Ahoj")

    def test_project_entry_matches_glossaries_for_each_owner_in_zen(self) -> None:
        self.create_po(
            name="owner-glossary", project=self.second_project, is_glossary=True
        )
        canonical = self.get_unit()
        child = self.second_translation.unit_set.get(source=canonical.source)
        navigation = ProjectLanguage(self.project, self.translation.language)
        units = Unit.objects.filter(pk__in=[canonical.pk, child.pk]).prefetch()

        with (
            patch(
                "weblate.trans.views.edit.parse_path_units",
                return_value=(navigation, units, {"project": self.project}),
            ),
            patch("weblate.trans.views.edit.fetch_glossary_terms") as fetch_terms,
        ):
            response = self.client.get(
                reverse("zen", kwargs={"path": navigation.get_url_path()})
            )

        self.assertEqual(response.status_code, 200)
        fetch_terms.assert_called_once_with([child], full=False)

    def test_search_filters_labels_by_owner(self) -> None:
        local = self.get_unit()
        shared = self.second_translation.unit_set.get(source=local.source)
        local.source_unit.labels.add(
            self.project.label_set.create(name="Review", color="black")
        )
        shared.source_unit.labels.add(
            self.second_project.label_set.create(name="Review", color="blue"),
            self.second_project.label_set.create(name="Urgent", color="red"),
        )
        units = Unit.objects.filter(pk__in=[local.pk, shared.pk])
        for query, expected in (
            ("label:=review", {local.pk, shared.pk}),
            ("label:urg", {shared.pk}),
            ("label:=urg", set()),
            ("label:Review AND label:Urgent", {shared.pk}),
        ):
            with self.subTest(query=query):
                matches = units.search(query, project=self.project)
                self.assertEqual(set(matches.values_list("pk", flat=True)), expected)

    def test_project_entry_filters_labels_by_owner(self) -> None:
        local = self.get_unit()
        shared = self.second_translation.unit_set.get(source=local.source)
        label = self.second_project.label_set.create(name="Urgent", color="red")
        shared.source_unit.labels.add(label)
        navigation = ProjectLanguage(self.project, self.translation.language)
        units = Unit.objects.filter(pk__in=[local.pk, shared.pk]).prefetch()

        with patch(
            "weblate.trans.views.edit.parse_path_units",
            return_value=(navigation, units, {"project": self.project}),
        ):
            response = self.client.get(
                navigation.get_translate_url(), {"q": label.filter_name}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unit"], shared)
        self.assertEqual(response.context["filter_count"], 1)

    def test_editor_filters_glossary_terms_by_owner(self) -> None:
        glossary = self.create_po(
            name="owner-glossary", project=self.second_project, is_glossary=True
        )
        canonical = self.get_unit()
        child = self.second_translation.unit_set.get(source=canonical.source)
        glossary.source_translation.unit_set.filter(source=canonical.source).update(
            source="Owner term", state=STATE_TRANSLATED
        )
        glossary.invalidate_glossary_cache()
        Unit.objects.filter(pk__in=[canonical.pk, child.pk]).update(
            source="An Owner term here"
        )
        navigation = ProjectLanguage(self.project, self.translation.language)
        units = Unit.objects.filter(pk__in=[canonical.pk, child.pk]).prefetch()

        for scope in (units.filter(pk=child.pk), units):
            with self.assertNumQueries(5):
                matching_ids = list(
                    scope.search("has:glossary", glossary_scope=scope).values_list(
                        "pk", flat=True
                    )
                )
            self.assertEqual(matching_ids, [child.pk])

        with patch(
            "weblate.trans.views.edit.parse_path_units",
            return_value=(navigation, units, {"project": self.project}),
        ):
            response = self.client.get(
                navigation.get_translate_url(), {"q": "has:glossary"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unit"], child)
        self.assertEqual(response.context["filter_count"], 1)

        response = self.client.get(
            self.scope.get_translate_url(),
            {"q": f"has:glossary AND (id:{canonical.pk} OR id:{child.pk})"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unit"], child)
        self.assertEqual(response.context["filter_count"], 1)

        ComponentLink.objects.create(component=glossary, project=self.project)
        with self.assertNumQueries(5):
            shared_matching_ids = set(
                units.search("has:glossary", glossary_scope=units).values_list(
                    "pk", flat=True
                )
            )
        self.assertEqual(shared_matching_ids, {canonical.pk, child.pk})

    def test_project_entry_searches_and_orders_effective_sources(self) -> None:
        canonical = self.get_unit()
        child = self.second_translation.unit_set.get(source=canonical.source)
        parent = self.second_component.translation_set.get(
            language__code="de"
        ).unit_set.get(source=canonical.source)
        WorkflowSetting.objects.create(
            project=self.second_project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        Unit.objects.filter(pk=canonical.pk).update(source="Editor middle")
        Unit.objects.filter(pk=parent.pk).update(target="Editor first")
        Unit.objects.filter(pk=child.pk).update(
            source="Editor last", translation_parent=parent
        )
        navigation = ProjectLanguage(self.project, self.translation.language)
        units = Unit.objects.filter(pk__in=[canonical.pk, child.pk]).prefetch()

        with patch(
            "weblate.trans.views.edit.parse_path_units",
            return_value=(navigation, units, {"project": self.project}),
        ):
            url = navigation.get_translate_url()
            response = self.client.get(url, {"q": 'source:="Editor first"'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["unit"], child)
            self.assertEqual(
                response.context["unit"].effective_source_language.code, "de"
            )
            response = self.client.get(url, {"q": "source:Editor", "sort_by": "source"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["unit"], child)
            response = self.client.get(
                reverse("zen", kwargs={"path": navigation.get_url_path()}),
                {"q": "source:Editor", "sort_by": "-source", "offset": "1"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                [item["unit"] for item in response.context["unitdata"]],
                [canonical, child],
            )

    def test_merge_keeps_workspace_scope(self) -> None:
        unit = self.second_translation.unit_set.get(source=self.get_unit().source)
        peer_component = self.create_po(name="merge-peer", project=self.second_project)
        peer = peer_component.translation_set.get(
            language=self.translation.language
        ).unit_set.get(source=unit.source)
        peer_target = "Merged workspace translation\n"
        Unit.objects.filter(pk=peer.pk).update(
            target=peer_target, state=STATE_TRANSLATED
        )
        query = f"id:{unit.pk} OR id:{self.get_unit().pk}"
        url = self.scope.get_translate_url()
        response = self.client.get(url, {"q": query})
        self.assertEqual(response.status_code, 200)
        if response.context["unit"] != unit:
            response = self.client.get(response.context["next_unit_url"])
        self.assertEqual(response.context["unit"], unit)
        expected_redirect = response.context["next_unit_url"]
        (action,) = html.fromstring(response.content).xpath(
            '//div[@id="others"]/form/@action'
        )
        self.assertTrue(action.startswith(response.context["this_unit_url"]))
        response = self.client.post(action, {"merge": peer.pk})
        self.assertRedirects(response, expected_redirect, fetch_redirect_response=False)
        unit.refresh_from_db()
        self.assertEqual(unit.target, peer_target)

    def test_full_editor_save_retains_workspace_snapshot(self) -> None:
        unit = self.second_translation.unit_set.get(source=self.get_unit().source)
        url = self.scope.get_translate_url()
        response = self.client.get(
            url,
            {"q": f"id:{unit.pk} OR id:{self.get_unit().pk}", "sort_by": "component"},
        )
        self.assertEqual(response.status_code, 200)
        if response.context["unit"] != unit:
            response = self.client.get(response.context["next_unit_url"])
        self.assertEqual(response.context["unit"], unit)
        action = response.context["this_unit_url"]
        key = f"search_{self.scope.cache_key}_{response.context['search_url']}"
        snapshot = self.client.session[key]["ids"]
        response = self.client.post(
            action,
            {
                "unit_id": unit.pk,
                "checksum": unit.checksum,
                "contentsum": hash_to_checksum(unit.edit_content_hash),
                "translationsum": hash_to_checksum(unit.get_target_hash()),
                "initial_state": str(unit.state),
                "target_0": "Workspace translation\n",
                "review": str(STATE_TRANSLATED),
                "save-stay": "1",
            },
        )
        self.assertRedirects(response, action, fetch_redirect_response=False)
        self.assertEqual(self.client.session[key]["ids"], snapshot)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Workspace translation\n")

    def test_zen_load_and_refresh_preserve_cross_project_scope(self) -> None:
        url = reverse("zen", kwargs={"path": self.scope.get_url_path()})
        response = self.client.get(url)
        self.assertEqual(
            {item["unit"].translation_id for item in response.context["unitdata"]},
            {self.translation.pk, self.second_translation.pk},
        )
        response = self.client.get(
            reverse("load_zen", kwargs={"path": self.scope.get_url_path()}),
            {"offset": 1},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["object"].workspace, self.workspace)
        response = self.client.get(url, {"refresh": "1", "offset": "2"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_zen"])
        self.assertEqual(response.context["object"].workspace, self.workspace)

    def test_restricted_components_are_not_listed_or_editable(self) -> None:
        self.second_component.restricted = True
        self.second_component.save(update_fields=["restricted"])
        self.user.clear_permissions_cache()
        response = self.client.get(self.scope.get_absolute_url())
        self.assertEqual(
            {translation.pk for translation in response.context["translations"]},
            {self.translation.pk},
        )
        request = self.get_request()
        _obj, units, _context = parse_path_units(
            request, self.scope.get_url_path(), (WorkspaceLanguage,)
        )
        self.assertEqual(
            set(units.values_list("translation_id", flat=True)), {self.translation.pk}
        )

    def test_zen_review_uses_each_projects_permissions_and_workflow(self) -> None:
        self.project.add_user(self.user, "Review")
        self.user.clear_permissions_cache()
        url = reverse("save_zen", kwargs={"path": self.scope.get_url_path()})
        for translation, expected_state in (
            (self.translation, STATE_APPROVED),
            (self.second_translation, STATE_TRANSLATED),
        ):
            with self.subTest(project=translation.component.project.slug):
                unit = translation.unit_set.order_by("pk")[0]
                self.assertEqual(
                    bool(self.user.has_perm("unit.review", unit)),
                    expected_state == STATE_APPROVED,
                )
                response = self.client.post(
                    url,
                    {
                        "unit_id": str(unit.pk),
                        "checksum": unit.checksum,
                        "contentsum": hash_to_checksum(unit.edit_content_hash),
                        "translationsum": hash_to_checksum(unit.get_target_hash()),
                        "initial_state": str(unit.state),
                        "target_0": "Workspace translation\n",
                        "review": str(expected_state),
                    },
                )
                self.assertEqual(response.status_code, 200)
                unit.refresh_from_db()
                self.assertEqual(unit.target, "Workspace translation\n")
                self.assertEqual(unit.state, expected_state)
                self.assertEqual(unit.change_set.order_by("-pk")[0].user, self.user)

    def test_zen_suggestion_updates_keep_workspace_scope(self) -> None:
        unit = self.get_unit()
        suggestion, _result = Suggestion.objects.add(
            unit, ["First suggestion\n"], None, user=self.anotheruser
        )
        if suggestion is None:
            self.fail("Expected a suggestion")
        Suggestion.objects.add(
            unit, ["Second suggestion\n"], None, user=self.anotheruser
        )
        expected_url = reverse(
            "zen_suggestion", kwargs={"path": self.scope.get_url_path()}
        )
        response = self.client.get(
            reverse("zen_unit", kwargs={"path": self.scope.get_url_path()}),
            {"unit_id": unit.pk, "checksum": unit.checksum},
        )
        self.assertIn(expected_url, response.json()["suggestions_html"])
        response = self.client.post(
            reverse("save_zen", kwargs={"path": self.scope.get_url_path()}),
            {
                "unit_id": str(unit.pk),
                "checksum": unit.checksum,
                "contentsum": hash_to_checksum(unit.edit_content_hash),
                "translationsum": hash_to_checksum(unit.get_target_hash()),
                "initial_state": str(unit.state),
                "target_0": "Workspace translation\n",
                "review": str(STATE_TRANSLATED),
            },
        )
        self.assertIn(expected_url, response.json()["suggestions_html"])
        response = self.client.post(
            expected_url,
            {
                "unit_id": unit.pk,
                "checksum": unit.checksum,
                "accept": suggestion.pk,
            },
        )
        self.assertEqual(response.json()["state"], "success")
        self.assertIn(expected_url, response.json()["suggestions_html"])
        unit.refresh_from_db()
        self.assertEqual(unit.target, "First suggestion\n")

    def test_submissions_outside_workspace_are_rejected(self) -> None:
        self.second_project.workspace = None
        self.second_project.save(update_fields=["workspace"])
        unit = self.second_translation.unit_set.order_by("pk")[0]
        original = unit.target
        data = {
            "unit_id": str(unit.pk),
            "checksum": unit.checksum,
            "contentsum": hash_to_checksum(unit.edit_content_hash),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "initial_state": str(unit.state),
            "target_0": "Outside workspace",
            "review": str(STATE_TRANSLATED),
        }
        response = self.client.post(self.scope.get_translate_url(), data)
        self.assertRedirects(response, self.scope.get_absolute_url())
        response = self.client.post(
            reverse("save_zen", kwargs={"path": self.scope.get_url_path()}), data
        )
        self.assertEqual(response.status_code, 400)
        unit.refresh_from_db()
        self.assertEqual(unit.target, original)


class WorkspaceStatsTest(FixtureComponentTestCase):
    def test_workspace_stats_sum_shared_component_for_each_project(self) -> None:
        workspace = Workspace.objects.create(name="Statistics workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        shared_project = Project.objects.create(
            workspace=workspace,
            name="Shared statistics project",
            slug="shared-statistics-project",
            web="https://example.com/",
        )
        ComponentLink.objects.create(
            component=self.component,
            project=shared_project,
        )

        self.assertEqual(workspace.stats.all, self.component.stats.all * 2)
        self.assertEqual(
            workspace.stats.languages,
            self.component.translation_set.values("language_id").distinct().count(),
        )

    def test_component_sharing_refreshes_workspace_stats(self) -> None:
        workspace = Workspace.objects.create(name="Updated statistics workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        shared_project = Project.objects.create(
            workspace=workspace,
            name="Updated shared statistics project",
            slug="updated-shared-statistics-project",
            web="https://example.com/",
        )
        self.assertEqual(workspace.stats.all, self.component.stats.all)

        with self.captureOnCommitCallbacks(execute=True):
            ComponentLink.objects.create(
                component=self.component,
                project=shared_project,
            )

        refreshed = Workspace.objects.get(pk=workspace.pk)
        self.assertEqual(refreshed.stats.all, self.component.stats.all * 2)

    def test_workspace_overview_includes_inaccessible_project_stats(self) -> None:
        workspace = Workspace.objects.create(name="Overview workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        hidden = Project.objects.create(
            workspace=workspace,
            name="Hidden statistics project",
            slug="hidden-statistics-project",
            web="https://example.com/",
            access_control=Project.ACCESS_PRIVATE,
        )
        ComponentLink.objects.create(component=self.component, project=hidden)

        response = self.client.get(workspace.get_absolute_url())

        self.assertNotContains(response, hidden.name, status_code=200)
        self.assertContains(response, 'data-bs-target="#information"')
        self.assertContains(response, ">Overview</a>")
        self.assertContains(response, "String statistics")
        self.assertEqual(
            response.context["workspace"].stats.all,
            self.component.stats.all * 2,
        )

    def test_workspace_tab_order_matches_project_navigation(self) -> None:
        workspace = Workspace.objects.create(name="Navigation workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        self.client.login(username="testuser", password="testpassword")

        response = self.client.get(workspace.get_absolute_url())

        content = response.content
        tab_targets = [
            content.index(f'data-bs-target="#{target}"'.encode())
            for target in ("projects", "diagnostics", "information", "search")
        ]
        self.assertEqual(tab_targets, sorted(tab_targets))

    def test_project_move_schedules_workspace_stats(self) -> None:
        old_workspace = Workspace.objects.create(name="Old statistics workspace")
        new_workspace = Workspace.objects.create(name="New statistics workspace")
        self.project.workspace = old_workspace
        self.project.save(update_fields=["workspace"])

        with patch(
            "weblate.utils.tasks.update_workspace_stats.delay_on_commit"
        ) as update_workspace_stats:
            self.project.workspace = new_workspace
            self.project.save(update_fields=["workspace"])

        update_workspace_stats.assert_called_once_with(
            [str(old_workspace.pk), str(new_workspace.pk)]
        )


class WorkspaceAdminTest(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.factory = RequestFactory()
        self.site = AdminSite()
        self.site.register(Group, WeblateGroupAdmin)
        self.workspace_admin = WorkspaceAdmin(Workspace, self.site)
        self.actor = User.objects.create_user(
            "workspace-admin", "workspace-admin@example.com", "testpassword"
        )
        self.actor.is_superuser = True
        self.actor.save(update_fields=["is_superuser"])

    def get_request(self) -> WSGIRequest:
        request = self.factory.post("/")
        request.user = self.actor
        return request

    def test_automatic_workspace_names_in_admin(self) -> None:
        workspaces = {}
        for label in ("Admin label Alpha", "Admin label Beta"):
            workspace = Workspace.objects.create()
            Project.objects.create(
                name=label, slug=label.replace(" ", "-").lower(), workspace=workspace
            )
            workspaces[label] = workspace

        request = self.get_request()
        with self.assertNumQueries(1):
            queryset = self.workspace_admin.get_queryset(request).filter(
                pk__in=[workspace.pk for workspace in workspaces.values()]
            )
            self.assertEqual(
                [
                    self.workspace_admin.workspace_name(workspace)
                    for workspace in queryset
                ],
                list(workspaces),
            )

        self.client.force_login(self.actor)
        verification = self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "testpassword"},
        )
        self.assertRedirects(
            verification, reverse("profile"), fetch_redirect_response=False
        )
        response = self.client.get(
            reverse("admin:autocomplete"),
            {
                "app_label": "vcs",
                "model_name": "githubinstallation",
                "field_name": "workspace",
                "term": "Admin label",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["results"],
            [
                {"id": str(workspace.pk), "text": label}
                for label, workspace in workspaces.items()
            ],
        )

        installation_admin = GitHubInstallationAdmin(GitHubInstallation, self.site)
        field = installation_admin.formfield_for_foreignkey(
            GitHubInstallation._meta.get_field("workspace"),  # ruff: ignore[private-member-access]
            request,
        )
        if field is None:
            self.fail("GitHub installation admin did not expose a workspace field")
        self.assertIn(
            "Admin label Alpha",
            field.widget.render("workspace", str(workspaces["Admin label Alpha"].pk)),
        )

    def test_gitlab_connection_blocks_admin_removal(self) -> None:
        workspace = Workspace.objects.create(name="GitLab workspace")
        installation = GitLabInstallation.objects.create(
            workspace=workspace,
            hostname="gitlab.com",
            target_type="Group",
            installation_id="123",
            target_login="example",
        )
        *_, protected = self.workspace_admin.get_deleted_objects(
            [workspace], self.get_request()
        )
        self.assertIn(str(installation), protected)

    def test_workspace_groups_do_not_block_admin_removal(self) -> None:
        workspace = Workspace.objects.create(name="Admin removal workspace")
        group_ids = list(workspace.defined_groups.values_list("pk", flat=True))

        (
            _deleted_objects,
            _model_count,
            perms_needed,
            protected,
        ) = self.workspace_admin.get_deleted_objects([workspace], self.get_request())

        self.assertNotIn("Group", perms_needed)
        self.assertEqual(protected, [])

        workspace_id = workspace.pk
        self.workspace_admin.delete_model(self.get_request(), workspace)

        self.assertFalse(Workspace.objects.filter(pk=workspace_id).exists())
        self.assertFalse(Group.objects.filter(pk__in=group_ids).exists())

    def test_workspace_admin_removal_cleans_memory_scopes(self) -> None:
        workspace = Workspace.objects.create(name="Admin memory removal workspace")
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "origin": "workspace-admin-removal",
            "status": Memory.STATUS_ACTIVE,
        }
        workspace_memory = Memory.objects.create(
            source="Workspace admin removal source",
            target="Workspace admin removal target",
            **values,
        )
        mixed_memory = Memory.objects.create(
            source="Mixed workspace admin removal source",
            target="Mixed workspace admin removal target",
            **values,
        )
        MemoryScope.objects.create(
            memory=workspace_memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
        )
        MemoryScope.objects.create(
            memory=mixed_memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
        )
        MemoryScope.objects.create(
            memory=mixed_memory,
            scope=MemoryScope.SCOPE_USER,
            user=self.actor,
        )

        self.workspace_admin.delete_model(self.get_request(), workspace)

        self.assertFalse(Memory.objects.filter(pk=workspace_memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=mixed_memory.pk).exists())
        self.assertFalse(
            mixed_memory.scopes.filter(scope=MemoryScope.SCOPE_WORKSPACE).exists()
        )
        self.assertTrue(
            mixed_memory.scopes.filter(scope=MemoryScope.SCOPE_USER).exists()
        )

    def test_workspace_project_remains_protected_in_admin(self) -> None:
        workspace = Workspace.objects.create(name="Protected admin workspace")
        Project.objects.create(
            name="Protected project",
            slug="protected-admin-project",
            web="https://example.com/",
            workspace=workspace,
        )

        (
            _deleted_objects,
            _model_count,
            perms_needed,
            protected,
        ) = self.workspace_admin.get_deleted_objects([workspace], self.get_request())

        self.assertNotIn("Group", perms_needed)
        self.assertTrue(protected)

    def test_workspace_billing_remains_protected_in_admin(self) -> None:
        billing = create_test_billing(self.actor, invoice=False)

        (
            _deleted_objects,
            _model_count,
            perms_needed,
            protected,
        ) = self.workspace_admin.get_deleted_objects(
            [billing.workspace], self.get_request()
        )

        self.assertNotIn("Group", perms_needed)
        self.assertTrue(protected)
