# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for Git manipulation views."""

from __future__ import annotations

import os
import time
from contextlib import AbstractContextManager, ExitStack
from typing import Never
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.contrib.messages import get_messages
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test.utils import override_settings
from django.urls import reverse

from weblate.auth.data import SELECTION_ALL
from weblate.auth.models import (
    Group,
    Permission,
    Role,
    TeamMembership,
    User,
    get_anonymous,
)
from weblate.lang.models import Language
from weblate.trans.models import Component, PendingUnitChange, Project, Translation
from weblate.trans.repository import (
    REPOSITORY_OPERATION_RUNNING_TTL,
    QueuedRepositoryOperation,
    RepositoryOperationConflictError,
    acquire_repository_operation,
    get_repository_operation_key,
    get_repository_operation_published_key,
    get_repository_operation_scope_key,
    get_repository_operation_update_key,
    keep_repository_operation_reservation,
    queue_repository_operation,
    refresh_repository_operation,
    release_repository_operation,
    reserve_repository_operation,
    store_repository_operation_tracking,
)
from weblate.trans.tasks import perform_repository_operation
from weblate.trans.templatetags.translations import component_alerts
from weblate.trans.tests.test_views import ViewTestCase
from weblate.trans.tests.utils import get_optional_path
from weblate.utils.celery import (
    delete_task_metadata,
    get_task_metadata,
    get_task_metadata_key,
)


class GitNoChangeProjectTest(ViewTestCase):
    """Testing of git manipulations with no change in repo."""

    TEST_TYPE = "project"
    EXPECTED_COMMITS = 0
    EXPECTED_CHANGE_KEEP = False

    def setUp(self) -> None:
        super().setUp()
        # We need extra privileges for overwriting
        self.user.is_superuser = True
        self.user.save()

    def get_test_url(self, prefix):
        obj = getattr(self, self.TEST_TYPE)
        return reverse(prefix, kwargs={"path": obj.get_url_path()})

    def get_expected_redirect(self) -> str:
        return f"{getattr(self, f'{self.TEST_TYPE}_url')}#repository"

    def get_expected_redirect_progress(self) -> str:
        obj = getattr(self, self.TEST_TYPE)
        return f"{reverse('show_progress', kwargs={'path': obj.get_url_path()})}?info=1"

    def assert_progress_redirect(self, response) -> None:
        self.assertRedirects(
            response,
            self.get_expected_redirect_progress(),
            # Eager execution can finish before the progress page is retrieved.
            fetch_redirect_response=False,
        )

    def test_commit(self) -> None:
        has_changes = self.TEST_TYPE != "translation" or self.translation.needs_commit()
        response = self.client.post(self.get_test_url("commit"))
        if has_changes:
            self.assert_progress_redirect(response)
        else:
            self.assertRedirects(response, self.get_expected_redirect())

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_commit_queues_background_task(self) -> None:
        with patch(
            "weblate.trans.tasks.perform_repository_operation.apply_async"
        ) as queue_operation:
            response = self.client.post(self.get_test_url("commit"))

        if self.TEST_TYPE == "translation" and not self.translation.needs_commit():
            self.assertRedirects(response, self.get_expected_redirect())
            queue_operation.assert_not_called()
            self.assertEqual(list(get_messages(response.wsgi_request)), [])
        else:
            self.assert_progress_redirect(response)
            queue_operation.assert_called_once()
            self.assertEqual(
                queue_operation.call_args.kwargs["kwargs"]["operation"], "commit"
            )

    def test_update(self) -> None:
        response = self.client.post(self.get_test_url("update"))
        self.assertRedirects(
            response,
            self.get_expected_redirect_progress(),
            # Do not attempt to retrieve the redirected URL, the answer
            # to the `show_progress` view can differ depending on whether
            # there is actually (still) some on-going background processing for
            # the current component, or not.
            fetch_redirect_response=False,
        )

    def test_conflict_does_not_redirect_to_inaccessible_task(self) -> None:
        with (
            patch(
                "weblate.trans.views.git.queue_repository_operation",
                side_effect=RepositoryOperationConflictError("task-id"),
            ),
            patch(
                "weblate.trans.views.git.can_access_repository_operation_task",
                return_value=False,
            ),
        ):
            response = self.client.post(self.get_test_url("update"))

        self.assertRedirects(response, self.get_expected_redirect())

    def test_push(self) -> None:
        response = self.client.post(self.get_test_url("push"))
        self.assert_progress_redirect(response)

    def test_get_push_redirects_to_repository_status(self) -> None:
        response = self.client.get(self.get_test_url("push"))
        self.assertRedirects(
            response, self.get_expected_redirect(), fetch_redirect_response=False
        )
        messages = list(get_messages(response.wsgi_request))
        self.assertEqual(len(messages), 1)
        self.assertEqual(
            messages[0].message,
            "Use the button on the repository status page to run this action.",
        )

    def test_reset(self) -> None:
        response = self.client.post(self.get_test_url("reset"))
        self.assertRedirects(
            response,
            self.get_expected_redirect_progress(),
            # Do not attempt to retrieve the redirected URL, the answer
            # to the `show_progress` view can differ depending on whether
            # there is actually (still) some on-going background processing for
            # the current component, or not.
            fetch_redirect_response=False,
        )
        self.assertEqual(self.component.count_repo_outgoing, 0)
        self.assertEqual(PendingUnitChange.objects.count(), 0)
        self.assertEqual(self.get_unit().target, "")

    def test_reset_keep(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.get_test_url("reset"), {"keep_changes": "1"}
            )
        self.assertRedirects(
            response,
            self.get_expected_redirect_progress(),
            # Do not attempt to retrieve the redirected URL, the answer
            # to the `show_progress` view can differ depending on whether
            # there is actually (still) some on-going background processing for
            # the current component, or not.
            fetch_redirect_response=False,
        )
        # Only changed translations create commits; unchanged files keep their headers.
        self.assertEqual(self.component.count_repo_outgoing, self.EXPECTED_COMMITS)
        self.assertEqual(PendingUnitChange.objects.count(), 0)
        self.assertEqual(
            self.get_unit().target,
            "Nazdar světe!\n" if self.EXPECTED_CHANGE_KEEP else "",
        )

    def test_cleanup(self) -> None:
        response = self.client.post(self.get_test_url("cleanup"))
        self.assert_progress_redirect(response)

    def test_file_sync(self) -> None:
        response = self.client.post(self.get_test_url("file_sync"))
        self.assert_progress_redirect(response)

    def test_file_scan(self) -> None:
        response = self.client.post(self.get_test_url("file_scan"))
        self.assertRedirects(
            response,
            self.get_expected_redirect_progress(),
            # Do not attempt to retrieve the redirected URL, the answer
            # to the `show_progress` view can differ depending on whether
            # there is actually (still) some on-going background processing for
            # the current component, or not.
            fetch_redirect_response=False,
        )

    def test_status_does_not_check_project_needs_commit(self) -> None:
        with patch.object(
            Project,
            "needs_commit",
            side_effect=AssertionError("Project.needs_commit should not be evaluated"),
        ):
            response = self.client.get(self.get_test_url("git_status"))
        self.assertContains(response, "Repository status")

    def test_status_groups_recovery_actions_by_outcome(self) -> None:
        response = self.client.get(self.get_test_url("git_status"))
        self.assertContains(response, "Choose which translations to keep")
        self.assertContains(response, "Refresh translation files")
        self.assertContains(response, "Clean the local checkout")
        self.assertContains(response, "Use when:")
        self.assertContains(response, "Result:")
        self.assertContains(response, "Data loss:")
        self.assertContains(response, "Supported Git checkouts can be rebuilt")
        self.assertContains(
            response,
            f'<form action="{self.get_test_url("reset")}" method="post">',
            count=2,
        )
        self.assertContains(
            response,
            '<input type="hidden" name="keep_changes" value="1">',
            count=1,
        )
        for action in ("file_sync", "file_scan", "cleanup"):
            with self.subTest(action=action):
                self.assertContains(
                    response,
                    f'<form action="{self.get_test_url(action)}" method="post">',
                )

    def test_status_danger_zone_requires_confirmation(self) -> None:
        response = self.client.get(self.get_test_url("git_status"))
        for action in ("reset", "file_sync", "file_scan", "cleanup"):
            with self.subTest(action=action):
                # Danger zone buttons only open the confirmation dialog
                self.assertNotContains(
                    response, f'data-href="{self.get_test_url(action)}"'
                )
        for modal_id in (
            "repository-confirm-reset",
            "repository-confirm-reset-keep",
            "repository-confirm-file-sync",
            "repository-confirm-file-scan",
            "repository-confirm-cleanup",
        ):
            with self.subTest(modal_id=modal_id):
                self.assertContains(response, f'data-bs-target="#{modal_id}"')
                self.assertContains(response, f'id="{modal_id}"')

    def test_status_push_configuration(self) -> None:
        for push, needs_push_url, can_push in (
            ("", True, False),
            (self.component.repo, True, True),
            ("", False, True),
        ):
            with self.subTest(push=push, needs_push_url=needs_push_url):
                Component.objects.filter(pk=self.component.pk).update(
                    push=push, push_branch=""
                )
                with patch.object(
                    self.component.repository_class, "needs_push_url", needs_push_url
                ):
                    response = self.client.get(self.get_test_url("git_status"))
                self.assertEqual(response.context["can_push"], can_push)
                if can_push:
                    self.assertContains(
                        response,
                        '<button type="button" class="float-end btn btn-primary '
                        f'link-post" data-href="{self.get_test_url("push")}">Push</button>',
                        html=True,
                    )
                    self.assertNotContains(response, 'id="push-disabled-reason"')
                else:
                    self.assertContains(
                        response,
                        '<button type="button" class="float-end btn btn-primary" '
                        'disabled aria-describedby="push-disabled-reason">Push</button>',
                        html=True,
                    )
                    self.assertContains(
                        response,
                        "Pushing is disabled because no repository push URL is configured.",
                    )

    def test_status_repository_configuration_link(self) -> None:
        response = self.client.get(self.get_test_url("git_status"))
        settings_url = reverse(
            "settings", kwargs={"path": self.component.get_url_path()}
        )
        self.assertContains(
            response,
            f'<a class="btn btn-primary" href="{settings_url}#vcs">'
            "Edit repository configuration</a>",
            html=True,
        )


class RepositoryPermissionScopeTest(ViewTestCase):
    def assert_repository_info_hidden(self, component: Component, user: User) -> None:
        self.assertFalse(user.has_perm("meta:vcs.view", component))
        with ExitStack() as stack:
            for getter in (
                "get_repo_url",
                "get_repo_branch",
                "get_last_remote_commit",
                "get_last_commit",
                "get_export_url",
            ):
                stack.enter_context(
                    patch.object(
                        Component,
                        getter,
                        side_effect=AssertionError(
                            f"Unauthorized repository getter: {getter}"
                        ),
                    )
                )
            rendered = render_to_string(
                "snippets/git-info.html", {"object": component, "user": user}
            )
        self.assertEqual(rendered.strip(), "")

    def test_existing_chain_hides_private_repository_information(self) -> None:
        private_project = self.create_project(
            name="Private chain owner",
            slug="private-chain-owner",
            access_control=Project.ACCESS_PRIVATE,
        )
        private = self.create_po(
            project=private_project, name="Private repository component"
        )
        Component.objects.filter(pk=private.pk).update(
            repo="https://private-chain.example/repository.git",
            branch="private-chain-branch",
            git_export="https://private-chain.example/export.git",
        )
        public_project = self.create_project(name="Public chain", slug="public-chain")
        linked = self.create_link_existing(project=public_project)
        Component.objects.filter(pk=self.component.pk).update(
            repo=private.get_repo_link_url(), linked_component=private
        )
        linked.refresh_from_db()
        self.client.logout()

        self.assert_repository_info_hidden(linked, get_anonymous())
        response = self.client.get(linked.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Source code repository")
        self.assertNotContains(response, "private-chain.example")

    def test_anonymous_linked_repository_info_requires_source_access(self) -> None:
        public_project = self.create_project(name="Public", slug="public")
        linked = self.create_link_existing(project=public_project)
        self.client.logout()

        for restricted, access_control in (
            (True, Project.ACCESS_PUBLIC),
            (False, Project.ACCESS_PRIVATE),
        ):
            with self.subTest(restricted=restricted, access_control=access_control):
                self.component.restricted = restricted
                self.component.save(update_fields=["restricted"])
                self.project.access_control = access_control
                self.project.save(update_fields=["access_control"])
                linked.refresh_from_db()
                anonymous = get_anonymous()
                self.assertTrue(anonymous.has_perm("vcs.view", linked))
                self.assertFalse(anonymous.can_access_component(self.component))
                self.assert_repository_info_hidden(linked, anonymous)

                response = self.client.get(self.component.get_absolute_url())
                self.assertEqual(response.status_code, 404)
                response = self.client.get(linked.get_absolute_url())
                self.assertContains(response, linked.name)
                self.assertNotContains(response, "Source code repository")
                listing = self.client.get(public_project.get_absolute_url())
                self.assertContains(listing, "This component uses a linked repository.")
                self.assertNotContains(
                    listing, f"linked to the {self.component} repository"
                )
                self.assertNotContains(response, "Last remote commit")
                self.assertNotContains(response, "Linked component")
                self.assertNotContains(
                    response, f"{self.component.get_absolute_url()}#information"
                )

    def test_linked_repository_info_requires_both_view_permissions(self) -> None:
        linked = self.create_link_existing()
        self.user.groups.clear()
        self.user.clear_permissions_cache()
        self.grant_permission("vcs.view", component=linked)
        self.assertTrue(self.user.can_access_component(self.component))
        self.assertFalse(self.user.has_perm("vcs.view", self.component))
        self.assert_repository_info_hidden(linked, self.user)

        self.user.groups.clear()
        self.user.clear_permissions_cache()
        self.grant_permission("vcs.view", component=self.component)
        self.assertFalse(self.user.has_perm("vcs.view", linked))
        self.assert_repository_info_hidden(linked, self.user)

        self.grant_permission("vcs.view", component=linked)
        self.assertTrue(self.user.has_perm("meta:vcs.view", linked))
        with self.assertNumQueries(0):
            self.assertIn(
                str(self.component),
                str(next(iter(component_alerts(linked, self.user)))[1]),
            )
        response = self.client.get(linked.get_absolute_url())
        self.assertContains(response, "Source code repository")
        self.assertContains(response, "Repository branch")
        self.assertContains(response, "Linked component")
        self.assertContains(
            response,
            f'<a href="{self.component.get_absolute_url()}#information">{self.component}</a>',
            html=True,
        )

    def test_repository_info_preserves_unlinked_and_superuser_access(self) -> None:
        self.assertTrue(self.user.has_perm("meta:vcs.view", self.component))
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Source code repository")

        self.user.groups.clear()
        self.user.clear_permissions_cache()
        self.assert_repository_info_hidden(self.component, self.user)

        linked = self.create_link_existing()
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.assertTrue(self.user.has_perm("meta:vcs.view", linked))
        response = self.client.get(linked.get_absolute_url())
        self.assertContains(response, "Source code repository")

    def test_status_hides_linked_repository_info_without_source_view(self) -> None:
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(project=other_project)
        self.user.groups.clear()
        self.grant_permission("vcs.view", component=linked)
        self.grant_permission("vcs.update", component=self.component)
        status_url = reverse("git_status", kwargs={"path": linked.get_url_path()})

        response = self.client.get(status_url)
        self.assertContains(response, "Repository status")
        self.assertNotContains(response, "Source code repository")
        self.assertNotContains(response, "Last remote commit")

        self.grant_permission("vcs.view", component=self.component)
        response = self.client.get(status_url)
        self.assertContains(response, "Source code repository")
        self.assertContains(response, "Repository branch")

    def test_status_repository_configuration_link_permissions(self) -> None:
        self.user.groups.clear()
        self.grant_permission("vcs.view", project=self.project)
        self.grant_permission("vcs.push", project=self.project)
        for obj in (self.project, self.component, self.translation):
            with self.subTest(obj=obj):
                response = self.client.get(
                    reverse("git_status", kwargs={"path": obj.get_url_path()})
                )
                self.assertContains(response, "Repository status")
                self.assertNotContains(response, "Edit repository configuration")

    def test_status_linked_repository_configuration(self) -> None:
        linked = self.create_link_existing()
        self.user.groups.clear()
        self.grant_permission("vcs.view", project=self.project)
        self.grant_permission("vcs.push", project=self.project)
        self.grant_permission("component.edit", component=self.component)
        settings_url = reverse(
            "settings", kwargs={"path": self.component.get_url_path()}
        )
        linked_settings_url = reverse(
            "settings", kwargs={"path": linked.get_url_path()}
        )
        for obj in (self.project, linked):
            with self.subTest(obj=obj):
                response = self.client.get(
                    reverse("git_status", kwargs={"path": obj.get_url_path()})
                )
                self.assertContains(response, f'href="{settings_url}#vcs"', count=1)
                self.assertNotContains(response, f'href="{linked_settings_url}#vcs"')

    def test_status_cross_project_repository_configuration(self) -> None:
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(project=other_project)
        self.user.groups.clear()
        self.grant_permission("vcs.view", project=self.project)
        self.grant_permission("vcs.view", project=other_project)
        self.grant_permission("vcs.push", project=self.project)
        self.grant_permission("vcs.push", project=other_project)
        self.grant_permission("component.edit", component=linked)
        settings_url = reverse(
            "settings", kwargs={"path": self.component.get_url_path()}
        )
        linked_settings_url = reverse(
            "settings", kwargs={"path": linked.get_url_path()}
        )
        status_url = reverse(
            "git_status", kwargs={"path": other_project.get_url_path()}
        )

        response = self.client.get(status_url)
        self.assertContains(response, "Repository status")
        self.assertEqual(list(response.context["repositories"]), [linked])
        self.assertNotContains(response, "Edit repository configuration")
        self.assertNotContains(response, f'href="{linked_settings_url}#vcs"')

        self.grant_permission("component.edit", component=self.component)
        response = self.client.get(status_url)
        self.assertContains(response, f'href="{settings_url}#vcs"', count=1)
        self.assertNotContains(response, f'href="{linked_settings_url}#vcs"')

    def test_status_cross_project_repository_hides_restricted_link(self) -> None:
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(
            project=other_project, name="Hidden link", slug="hidden-link"
        )
        linked.restricted = True
        linked.save(update_fields=["restricted"])
        self.user.groups.clear()
        self.grant_permission("vcs.view", project=self.project)
        self.grant_permission("vcs.view", project=other_project)
        self.grant_permission("vcs.push", project=self.project)
        status_url = reverse(
            "git_status", kwargs={"path": other_project.get_url_path()}
        )
        self.assertFalse(self.user.can_access_component(linked))

        # The repository owner stands in for the inaccessible component
        response = self.client.get(status_url)
        self.assertContains(response, "Repository status")
        self.assertEqual(list(response.context["repositories"]), [self.component])
        self.assertNotContains(response, linked.name)
        self.assertNotContains(response, linked.get_absolute_url())

        # Accessible component of the project is preferred
        visible = self.create_link_existing(
            project=other_project, name="Visible link", slug="visible-link"
        )
        response = self.client.get(status_url)
        self.assertEqual(list(response.context["repositories"]), [visible])
        self.assertNotContains(response, linked.name)
        self.assertNotContains(response, linked.get_absolute_url())

        self.grant_permission("vcs.view", component=linked)
        response = self.client.get(status_url)
        self.assertEqual(list(response.context["repositories"]), [linked])

    def test_status_mixed_push_configuration(self) -> None:
        independent = self.create_po(project=self.project, name="Independent")
        Component.objects.filter(pk=self.component.pk).update(push="")
        Component.objects.filter(pk=independent.pk).update(push=independent.repo)
        self.user.groups.clear()
        self.grant_permission("vcs.view", project=self.project)
        self.grant_permission("vcs.push", project=self.project)
        response = self.client.get(
            reverse("git_status", kwargs={"path": self.project.get_url_path()})
        )
        self.assertTrue(response.context["can_push"])
        self.assertNotContains(response, 'id="push-disabled-reason"')

    def grant_permission(
        self,
        permission: str,
        *,
        component: Component | None = None,
        project: Project | None = None,
        language: Language | None = None,
    ) -> None:
        group = Group.objects.create(
            name=f"Repository scope {permission} {Group.objects.count()}",
            language_selection=SELECTION_ALL,
        )
        if component is not None:
            group.components.add(component)
        if project is not None:
            group.projects.add(project)
        role = Role.objects.create(
            name=f"Repository scope {permission} {Role.objects.count()}"
        )
        role.permissions.add(Permission.objects.get(codename=permission))
        group.roles.add(role)
        self.user.groups.add(group)
        if language is not None:
            TeamMembership.objects.get(user=self.user, group=group).limit_languages.add(
                language
            )
        self.user.clear_permissions_cache()

    def test_new_repository_operations_require_current_authority(self) -> None:
        self.user.groups.clear()
        self.grant_permission("vcs.view", project=self.project)
        self.grant_permission("vcs.reset", project=self.project)
        reset_group = self.user.groups.get(roles__permissions__codename="vcs.reset")
        url = reverse("reset", kwargs={"path": self.project.get_url_path()})
        with patch(
            "weblate.trans.views.git.queue_repository_operation",
            return_value=QueuedRepositoryOperation("task-id"),
        ) as queue:
            self.client.post(url)
            queue.assert_called_once()
            queue.reset_mock()

            self.user.groups.remove(reset_group)
            response = self.client.post(url)
            self.assertEqual(response.status_code, 403)
            queue.assert_not_called()

            self.grant_permission("vcs.reset", project=self.project)
            self.user.is_active = False
            self.user.save(update_fields=["is_active"])
            response = self.client.post(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/accounts/login/", response["Location"])
            queue.assert_not_called()

    def test_language_limited_reset_and_cleanup_are_denied(self) -> None:
        self.user.groups.clear()
        translation = self.get_translation("cs")
        self.grant_permission(
            "vcs.reset",
            project=self.project,
            language=Language.objects.get(code="cs"),
        )

        self.assertFalse(self.user.has_perm("vcs.reset", translation))
        self.assertFalse(self.user.has_perm("meta:vcs.status", translation))
        for view_name in (
            "reset",
            "cleanup",
            "file_sync",
            "file_scan",
            "remove_duplicate_units",
            "cleanup_unused",
            "remove_obsolete_units",
        ):
            with self.subTest(view_name=view_name):
                response = self.client.post(
                    reverse(view_name, kwargs={"path": translation.get_url_path()})
                )
                self.assertEqual(response.status_code, 403)

    def test_linked_child_reset_requires_owner_permission(self) -> None:
        self.user.groups.clear()
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(
            name="Linked repository permission",
            slug="linked-repository-permission",
            project=other_project,
        )
        self.grant_permission("vcs.reset", component=linked)

        self.assertFalse(self.user.has_perm("vcs.reset", linked))
        with patch.object(Component, "do_reset", autospec=True) as reset:
            response = self.client.post(
                reverse("reset", kwargs={"path": linked.get_url_path()})
            )
        self.assertEqual(response.status_code, 403)
        reset.assert_not_called()

    def test_linked_repository_status_explains_owner_permissions(self) -> None:
        self.user.groups.clear()
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(project=other_project)
        self.grant_permission("vcs.reset", component=linked)

        self.grant_permission("unit.edit", project=self.project)

        for hidden in (False, True):
            self.component.restricted = hidden
            self.component.save(update_fields=["restricted"])
            for obj in (linked, linked.translation_set.get(language__code="cs")):
                with (
                    self.subTest(hidden=hidden, obj=obj),
                    patch.object(
                        Component,
                        "all_repo_components",
                        new_callable=property,
                        fget=Mock(side_effect=AssertionError("Repository inspected")),
                    ),
                ):
                    response = self.client.get(
                        reverse("git_status", kwargs={"path": obj.get_url_path()})
                    )
                self.assertContains(response, "repository-owning component")
                self.assertContains(
                    response, "Reset changes in the internal repository"
                )
                self.assertNotContains(response, "data-href=")
                self.assertTemplateUsed(response, "js/git-repository-restrictions.html")
                self.assertTemplateNotUsed(response, "js/git-status.html")
                if hidden:
                    self.assertNotContains(response, self.component.full_slug)
                    self.assertContains(response, "coordinate access")
                else:
                    self.assertContains(response, self.component.get_absolute_url())
                    self.assertContains(response, "administrator of the owning project")

    def test_project_repository_operation_includes_owner_with_inaccessible_links(
        self,
    ) -> None:
        self.user.groups.clear()
        independent = self.create_po(project=self.project, name="Independent")
        other_project = self.create_project(name="Other", slug="other")
        self.create_link_existing(
            name="Blocked linked component",
            slug="blocked-linked-component",
            project=other_project,
        )
        self.grant_permission("vcs.reset", project=self.project)

        self.assertTrue(self.user.has_perm("vcs.reset", self.project))
        with patch.object(
            Component, "do_reset", autospec=True, return_value=True
        ) as reset:
            response = self.client.post(
                reverse("reset", kwargs={"path": self.project.get_url_path()})
            )

        self.assertRedirects(
            response,
            f"{reverse('show_progress', kwargs={'path': self.project.get_url_path()})}?info=1",
            fetch_redirect_response=False,
        )
        self.assertEqual(reset.call_count, 2)
        self.assertEqual(
            {call.args[0] for call in reset.call_args_list},
            {independent, self.component},
        )

    def test_project_repository_status_lists_restrictions_by_operation(self) -> None:
        self.user.groups.clear()
        self.create_po(project=self.project, name="Independent")
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(
            name="Blocked linked component",
            slug="blocked-linked-component",
            project=other_project,
        )
        self.grant_permission("vcs.reset", project=self.project)
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.grant_permission("vcs.reset", component=self.component)
        self.grant_permission("vcs.commit", project=self.project)
        self.grant_permission("vcs.push", project=self.project)
        self.grant_permission("vcs.update", project=self.project)
        PendingUnitChange.objects.create(unit=self.get_unit(), author=self.user)
        self.component.push_branch = "push"
        self.component.save(update_fields=["push_branch"])
        repository_class = self.component.repository_class

        with (
            patch.object(
                Component,
                "can_push",
                autospec=True,
                side_effect=lambda component: component == self.component,
            ),
            patch.object(
                Component,
                "count_repo_outgoing",
                new=property(lambda component: 7 if component == self.component else 0),
            ),
            patch.object(
                Component,
                "count_push_branch_outgoing",
                new=property(lambda component: 5 if component == self.component else 0),
            ),
            patch.object(
                Component,
                "count_repo_missing",
                new=property(lambda component: 9 if component == self.component else 0),
            ),
            patch.object(
                repository_class,
                "get_push_label",
                side_effect=lambda component: (
                    "Reset-only push label"
                    if component == self.component
                    else "Push-scoped label"
                ),
            ),
        ):
            response = self.client.get(
                reverse("git_status", kwargs={"path": self.project.get_url_path()})
            )

        operation_restrictions = dict(
            response.context["repository_operation_restrictions"]
        )
        self.assertEqual(
            set(operation_restrictions),
            {
                "Commit changes to the internal repository",
                "Push change from the internal repository",
                "Update the internal repository",
            },
        )
        for restrictions in operation_restrictions.values():
            self.assertEqual(len(restrictions), 1)
            self.assertEqual(restrictions[0].project_components, (self.component,))
            self.assertEqual(restrictions[0].permission_blockers, (self.component,))
        self.assertContains(
            response, "Some repository operations require additional permissions"
        )
        self.assertContains(response, "Push")
        self.assertContains(response, self.component.full_slug)
        self.assertNotContains(response, linked.full_slug)
        self.assertFalse(response.context["can_push"])
        self.assertEqual(response.context["outgoing_commits"], 0)
        self.assertFalse(response.context["has_push_branch"])
        self.assertEqual(response.context["push_branch_outgoing_commits"], 0)
        self.assertEqual(response.context["push_label"], "Push-scoped label")
        self.assertEqual(response.context["pending_units"]["total"], 0)
        self.assertEqual(response.context["missing_commits"], 0)

    def test_project_repository_status_hides_inaccessible_blockers(self) -> None:
        self.user.groups.clear()
        self.create_po(project=self.project, name="Independent")
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(
            name="Hidden linked component",
            slug="hidden-linked-component",
            project=other_project,
        )
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.grant_permission("vcs.reset", project=self.project)

        response = self.client.get(
            reverse("git_status", kwargs={"path": self.project.get_url_path()})
        )

        self.assertContains(
            response, "Some repository operations require additional permissions"
        )
        self.assertNotContains(response, self.component.full_slug)
        self.assertNotContains(response, linked.full_slug)


class ImmediateThread:
    """Run the heartbeat synchronously when the thread is started."""

    def __init__(self, *, target, **kwargs) -> None:
        self.target = target

    def start(self) -> None:
        self.target()

    def join(self, *, timeout) -> None:
        return None


class ImmediateEvent:
    """Let the heartbeat run a given number of times without waiting."""

    def __init__(self, beats: int = 1) -> None:
        self.beats = beats

    def wait(self, timeout) -> bool:
        self.beats -= 1
        return self.beats < 0

    def set(self) -> None:
        return None


class RepositoryOperationQueueTest(ViewTestCase):
    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_task_tracking_excludes_inaccessible_linked_components(self) -> None:
        self.user.groups.clear()
        other_project = self.create_project(name="Other", slug="other")
        linked = self.create_link_existing(
            name="Hidden linked component",
            slug="hidden-linked-component",
            project=other_project,
        )
        linked.restricted = True
        linked.save(update_fields=["restricted"])
        group = Group.objects.create(
            name="Visible repository scope", language_selection=SELECTION_ALL
        )
        group.projects.add(self.project)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.can_access_component(self.component))
        self.assertFalse(self.user.can_access_component(linked))

        with patch("weblate.trans.tasks.perform_repository_operation.apply_async"):
            queued = queue_repository_operation(self.component, "pull", self.user)

        self.addCleanup(
            release_repository_operation, [self.component.pk], queued.task_id
        )
        self.addCleanup(delete_task_metadata, queued.task_id)
        self.addCleanup(
            cache.delete_many,
            [
                get_repository_operation_update_key(self.component.pk),
                get_repository_operation_update_key(linked.pk),
            ],
        )
        metadata = get_task_metadata(queued.task_id)

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata["component_ids"], [self.component.pk])
        self.assertEqual(
            cache.get(get_repository_operation_update_key(self.component.pk)),
            queued.task_id,
        )
        self.assertIsNone(cache.get(get_repository_operation_update_key(linked.pk)))

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_progress_hides_aggregated_task_from_partial_viewer(self) -> None:
        hidden = self.create_po(project=self.project, name="Hidden")
        hidden.restricted = True
        hidden.save(update_fields=["restricted"])
        owner_group = Group.objects.create(
            name="Hidden component access", language_selection=SELECTION_ALL
        )
        owner_group.components.add(hidden)
        self.user.groups.add(owner_group)
        self.user.clear_permissions_cache()
        self.anotheruser.groups.add(Group.objects.get(name="Users"))
        self.anotheruser.clear_permissions_cache()
        self.assertTrue(self.user.can_access_component(hidden))
        self.assertTrue(self.anotheruser.can_access_component(self.component))
        self.assertFalse(self.anotheruser.can_access_component(hidden))

        task_id = "aggregated-task-id"
        component_ids = [self.component.pk, hidden.pk]
        store_repository_operation_tracking(
            task_id,
            component_ids,
            self.user.pk,
            authorization_component_ids=component_ids,
        )
        self.addCleanup(delete_task_metadata, task_id)
        self.addCleanup(
            cache.delete_many,
            [
                get_repository_operation_update_key(component_id)
                for component_id in component_ids
            ],
        )
        progress_url = reverse(
            "show_progress", kwargs={"path": self.component.get_url_path()}
        )
        pending_task = Mock(id=task_id)
        pending_task.ready.return_value = False

        with (
            patch(
                "weblate.trans.models.component.AsyncResult",
                return_value=pending_task,
            ),
            patch.object(Component, "get_progress", return_value=(10, ["Owner log"])),
        ):
            owner_response = self.client.get(progress_url)

        self.assertContains(owner_response, "Owner log")
        self.client.force_login(self.anotheruser)

        with (
            patch.object(
                Component,
                "get_progress",
                side_effect=AssertionError("Unauthorized task log was read"),
            ),
        ):
            response = self.client.get(progress_url)
            project_response = self.client.get(
                reverse("show_progress", kwargs={"path": self.project.get_url_path()})
            )

        self.assertEqual(response.status_code, 404)
        self.assertRedirects(
            project_response,
            self.project.get_absolute_url(),
            fetch_redirect_response=False,
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_progress_stores_completed_repository_message(self) -> None:
        task_id = "completed-task-id"
        component_ids = [self.component.pk]
        store_repository_operation_tracking(
            task_id,
            component_ids,
            self.user.pk,
            authorization_component_ids=component_ids,
        )
        self.addCleanup(delete_task_metadata, task_id)
        self.addCleanup(
            cache.delete, get_repository_operation_update_key(self.component.pk)
        )

        class CompletedTask:
            def __init__(self, result_task_id: str) -> None:
                self.id = result_task_id
                self.result = {
                    "result": False,
                    "completion_message": {
                        "level": "error",
                        "text": "Repository operation failed.",
                    },
                }

            def ready(self) -> bool:
                return True

        with patch("weblate.trans.models.component.AsyncResult", CompletedTask):
            response = self.client.get(
                reverse("show_progress", kwargs={"path": self.component.get_url_path()})
            )

        self.assertRedirects(
            response,
            f"{self.component.get_absolute_url()}#alerts",
            fetch_redirect_response=False,
        )
        stored_messages = list(get_messages(response.wsgi_request))
        self.assertEqual(len(stored_messages), 1)
        self.assertEqual(
            stored_messages[0].message, "Repository operation completed with errors."
        )
        self.assertTrue(
            response.wsgi_request.session[f"task-completion-message-{task_id}"]
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_tracking_failure_releases_repository_reservation(self) -> None:
        with (
            patch("weblate.trans.repository.uuid", return_value="task-id"),
            patch(
                "weblate.trans.repository.store_repository_operation_tracking",
                side_effect=RuntimeError("cache failure"),
            ),
            patch(
                "weblate.trans.tasks.perform_repository_operation.apply_async"
            ) as apply_async,
            self.assertRaisesRegex(RuntimeError, "cache failure"),
        ):
            queue_repository_operation(self.component, "pull", self.user)

        self.assertIsNone(cache.get(get_repository_operation_key(self.component.pk)))
        self.assertIsNone(cache.get(get_repository_operation_scope_key("task-id")))
        apply_async.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_operation_is_not_reused_before_publication(self) -> None:
        def fail_publication(**kwargs) -> Never:
            with self.assertRaises(RepositoryOperationConflictError):
                queue_repository_operation(self.component, "pull", self.user)
            msg = "broker failure"
            raise RuntimeError(msg)

        with (
            patch("weblate.trans.repository.uuid", return_value="task-id"),
            patch(
                "weblate.trans.tasks.perform_repository_operation.apply_async",
                side_effect=fail_publication,
            ),
            self.assertRaisesRegex(RuntimeError, "broker failure"),
        ):
            queue_repository_operation(self.component, "pull", self.user)

        self.assertIsNone(cache.get(get_repository_operation_key(self.component.pk)))
        self.assertIsNone(cache.get(get_repository_operation_published_key("task-id")))

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_eager_repository_failure_is_reported(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])

        with patch.object(Component, "do_update", return_value=False):
            response = self.client.post(
                reverse("update", kwargs={"path": self.project.get_url_path()})
            )

        self.assertRedirects(response, f"{self.project_url}#repository")
        messages = list(get_messages(response.wsgi_request))
        self.assertEqual(len(messages), 1)
        self.assertEqual(
            messages[0].message,
            "Repository operation completed with errors.",
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_project_progress_deduplicates_repository_task(self) -> None:
        second = self.create_po(project=self.project, name="Second")
        task_id = "task-id"
        component_ids = [self.component.pk, second.pk]
        store_repository_operation_tracking(
            task_id,
            component_ids,
            self.user.pk,
            authorization_component_ids=component_ids,
        )
        self.addCleanup(delete_task_metadata, task_id)
        self.addCleanup(
            cache.delete_many,
            [
                get_repository_operation_update_key(component_id)
                for component_id in component_ids
            ],
        )

        pending_task = Mock(id=task_id)
        pending_task.ready.return_value = False
        with patch(
            "weblate.trans.models.component.AsyncResult", return_value=pending_task
        ):
            response = self.client.get(
                reverse("show_progress", kwargs={"path": self.project.get_url_path()})
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["components"]), 1)

    def test_repository_progress_takes_precedence_over_normal_task(self) -> None:
        repository_task_id = "repository-task-id"
        normal_task_id = "normal-task-id"
        repository_key = get_repository_operation_update_key(self.component.pk)
        cache.set(repository_key, repository_task_id, 3600)
        cache.set(self.component.update_key, normal_task_id, 3600)
        self.addCleanup(cache.delete_many, [repository_key, self.component.update_key])

        with patch("weblate.trans.models.component.AsyncResult") as async_result:
            async_result.return_value.ready.return_value = False
            self.assertEqual(self.component.background_task_id, repository_task_id)

    def test_file_cleanup_respects_repository_reservation(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        acquire_repository_operation([self.component.pk], "pull", "task-id")
        self.addCleanup(release_repository_operation, [self.component.pk], "task-id")

        with patch.object(
            Translation, "do_remove_duplicate_units", autospec=True
        ) as remove_duplicates:
            response = self.client.post(
                reverse(
                    "remove_duplicate_units",
                    kwargs={"path": self.translation.get_url_path()},
                )
            )

        self.assertRedirects(response, f"{self.translation_url}#repository")
        remove_duplicates.assert_not_called()
        self.assertEqual(
            next(iter(get_messages(response.wsgi_request))).message,
            "Another repository operation is already in progress.",
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_reuses_identical_operation_and_rejects_conflict(self) -> None:
        with patch(
            "weblate.trans.tasks.perform_repository_operation.apply_async"
        ) as apply_async:
            first = queue_repository_operation(self.component, "pull", self.user)
            self.addCleanup(
                release_repository_operation, [self.component.pk], first.task_id
            )
            repeated = queue_repository_operation(self.component, "pull", self.user)

            self.assertEqual(repeated.task_id, first.task_id)
            self.assertTrue(repeated.reused)
            apply_async.assert_called_once()
            self.assertEqual(
                cache.get(get_repository_operation_key(self.component.pk)),
                {"operation": "pull", "task_id": first.task_id},
            )
            self.assertEqual(
                cache.get(get_repository_operation_scope_key(first.task_id)),
                [self.component.pk],
            )
            self.assertIs(
                cache.get(get_repository_operation_published_key(first.task_id)), True
            )

            with self.assertRaises(RepositoryOperationConflictError) as raised:
                queue_repository_operation(self.component, "push", self.user)

        self.assertEqual(raised.exception.task_id, first.task_id)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_worker_reacquires_expired_reservation(self) -> None:
        with patch("weblate.trans.tasks.perform_repository_operation.apply_async"):
            queued = queue_repository_operation(self.component, "pull", self.user)

        cache.delete(get_repository_operation_key(self.component.pk))
        cache.delete(get_repository_operation_scope_key(queued.task_id))
        acquire_repository_operation([self.component.pk], "pull", queued.task_id)
        self.addCleanup(
            release_repository_operation, [self.component.pk], queued.task_id
        )

        self.assertEqual(
            cache.get(get_repository_operation_key(self.component.pk)),
            {"operation": "pull", "task_id": queued.task_id},
        )
        self.assertEqual(
            cache.get(get_repository_operation_scope_key(queued.task_id)),
            [self.component.pk],
        )

    def test_reacquisition_conflict_releases_entire_owned_scope(self) -> None:
        second = self.create_po(project=self.project, name="Second")
        third = self.create_po(project=self.project, name="Third")
        component_ids = [self.component.pk, second.pk, third.pk]
        keys = [get_repository_operation_key(pk) for pk in component_ids]
        other_scope = get_repository_operation_scope_key("other-task")
        self.addCleanup(cache.delete_many, [*keys, other_scope])
        reservation = {"operation": "pull", "task_id": "task-id"}
        cache.set(keys[0], reservation)
        cache.set(other_scope, [second.pk])
        cache.set(keys[1], {"operation": "push", "task_id": "other-task"})
        cache.set(keys[2], reservation)

        with self.assertRaises(RepositoryOperationConflictError):
            acquire_repository_operation(component_ids, "pull", "task-id")

        self.assertIsNone(cache.get(keys[0]))
        self.assertEqual(
            cache.get(keys[1]), {"operation": "push", "task_id": "other-task"}
        )
        self.assertIsNone(cache.get(keys[2]))

    def test_heartbeat_refreshes_task_tracking(self) -> None:
        task_id = "task-id"
        component_ids = [self.component.pk]
        acquire_repository_operation(component_ids, "pull", task_id)
        store_repository_operation_tracking(task_id, component_ids, self.user.pk)
        self.addCleanup(release_repository_operation, component_ids, task_id)

        with patch.object(cache, "touch", wraps=cache.touch) as touch:
            refresh_repository_operation(component_ids, task_id, component_ids)

        touched_keys = {call.args[0] for call in touch.call_args_list}
        self.assertIn(get_repository_operation_key(self.component.pk), touched_keys)
        self.assertIn(get_repository_operation_scope_key(task_id), touched_keys)
        self.assertIn(get_task_metadata_key(task_id), touched_keys)
        self.assertIn(
            get_repository_operation_update_key(self.component.pk), touched_keys
        )

    def test_reservation_heartbeat_refreshes_long_operations(self) -> None:
        with (
            patch("weblate.trans.repository.Thread", ImmediateThread),
            patch("weblate.trans.repository.Event", ImmediateEvent),
            patch("weblate.trans.repository.refresh_repository_operation") as refresh,
            keep_repository_operation_reservation(
                [self.component.pk], "task-id", [self.component.pk]
            ),
        ):
            pass

        self.assertEqual(refresh.call_count, 2)

    def test_reservation_heartbeat_survives_refresh_error(self) -> None:
        with (
            patch("weblate.trans.repository.Thread", ImmediateThread),
            patch("weblate.trans.repository.Event", lambda: ImmediateEvent(beats=2)),
            patch(
                "weblate.trans.repository.refresh_repository_operation",
                side_effect=[None, ConnectionError, None],
            ) as refresh,
            patch("weblate.trans.repository.report_error") as report_error,
            keep_repository_operation_reservation([self.component.pk], "task-id"),
        ):
            pass

        # The failed refresh is reported and the heartbeat keeps going
        self.assertEqual(refresh.call_count, 3)
        report_error.assert_called_once()

    @staticmethod
    def advance_cache_clock(seconds: int) -> AbstractContextManager[Mock]:
        """Make the locmem cache see time as if it was later."""
        clock = Mock(wraps=time)
        clock.time.return_value = time.time() + seconds
        return patch("django.core.cache.backends.locmem.time", clock)

    def test_dead_worker_does_not_block_operations(self) -> None:
        # Killed while the operation is running
        self.assert_dead_worker_does_not_block(
            "weblate.trans.tasks.execute_repository_operation"
        )

    def test_worker_killed_when_starting_does_not_block_operations(self) -> None:
        # Killed after claiming the reservation, before the operation starts
        self.assert_dead_worker_does_not_block(
            "weblate.trans.tasks.store_repository_operation_tracking"
        )

    def assert_dead_worker_does_not_block(self, killed_in: str) -> None:
        class WorkerKilledError(BaseException):
            pass

        with patch(
            "weblate.trans.tasks.perform_repository_operation.apply_async"
        ) as apply_async:
            queued = queue_repository_operation(self.component, "reset", self.user)
        self.addCleanup(delete_task_metadata, queued.task_id)
        self.addCleanup(
            cache.delete_many,
            [
                get_repository_operation_key(self.component.pk),
                get_repository_operation_update_key(self.component.pk),
            ],
        )

        # The worker is killed, so it neither releases the reservation nor
        # keeps refreshing it.
        with (
            patch(killed_in, side_effect=WorkerKilledError),
            patch("weblate.trans.tasks.release_repository_operation"),
            self.assertRaises(WorkerKilledError),
        ):
            perform_repository_operation.apply(
                kwargs=apply_async.call_args.kwargs["kwargs"], task_id=queued.task_id
            )

        with (
            self.advance_cache_clock(REPOSITORY_OPERATION_RUNNING_TTL + 1),
            patch("weblate.trans.tasks.perform_repository_operation.apply_async"),
        ):
            requeued = queue_repository_operation(self.component, "reset", self.user)
        self.addCleanup(delete_task_metadata, requeued.task_id)
        self.addCleanup(
            release_repository_operation, [self.component.pk], requeued.task_id
        )

        self.assertFalse(requeued.reused)
        self.assertNotEqual(requeued.task_id, queued.task_id)

    def test_worker_killed_while_claiming_does_not_block_operations(self) -> None:
        class WorkerKilledError(BaseException):
            pass

        second = self.create_po(project=self.project, name="Second")
        component_ids = [self.component.pk, second.pk]
        with patch(
            "weblate.trans.tasks.perform_repository_operation.apply_async"
        ) as apply_async:
            queued = queue_repository_operation(self.project, "reset", self.user)
        self.addCleanup(delete_task_metadata, queued.task_id)
        self.addCleanup(
            cache.delete_many,
            [
                key
                for component_id in component_ids
                for key in (
                    get_repository_operation_key(component_id),
                    get_repository_operation_update_key(component_id),
                )
            ],
        )

        # The worker is killed after claiming the first repository, before
        # it gets to the second one.
        touch = cache.touch
        reservation_keys = {get_repository_operation_key(pk) for pk in component_ids}
        claimed: list[str] = []

        def claim(key: str, timeout: int) -> bool:
            if key in reservation_keys:
                if claimed:
                    raise WorkerKilledError
                claimed.append(key)
            return touch(key, timeout)

        with (
            patch.object(cache, "touch", side_effect=claim),
            self.assertRaises(WorkerKilledError),
        ):
            perform_repository_operation.apply(
                kwargs=apply_async.call_args.kwargs["kwargs"], task_id=queued.task_id
            )
        self.assertEqual(claimed, [get_repository_operation_key(self.component.pk)])

        with (
            self.advance_cache_clock(REPOSITORY_OPERATION_RUNNING_TTL + 1),
            patch("weblate.trans.tasks.perform_repository_operation.apply_async"),
        ):
            requeued = queue_repository_operation(self.project, "reset", self.user)
        self.addCleanup(delete_task_metadata, requeued.task_id)
        self.addCleanup(release_repository_operation, component_ids, requeued.task_id)

        self.assertFalse(requeued.reused)
        self.assertNotEqual(requeued.task_id, queued.task_id)

    def test_stale_reservation_is_removed_by_one_caller(self) -> None:
        key = get_repository_operation_key(self.component.pk)
        claim_key = f"{key}-stale-dead-task"
        self.addCleanup(cache.delete_many, [key, claim_key])
        cache.set(key, {"operation": "reset", "task_id": "dead-task"})

        # Another caller has claimed the cleanup of this stale reservation and
        # may already have replaced it, so this one must not delete the key.
        cache.set(claim_key, True)
        with self.assertRaises(RepositoryOperationConflictError):
            acquire_repository_operation([self.component.pk], "reset", "task-id")
        self.assertEqual(cache.get(key), {"operation": "reset", "task_id": "dead-task"})

        cache.delete(claim_key)
        acquire_repository_operation([self.component.pk], "reset", "task-id")
        self.addCleanup(release_repository_operation, [self.component.pk], "task-id")
        self.assertEqual(cache.get(key), {"operation": "reset", "task_id": "task-id"})

    def assert_stale_cleanup_keeps_replacement(self) -> None:
        key = get_repository_operation_key(self.component.pk)
        acquire_repository_operation([self.component.pk], "reset", "finished-task")

        # The task finishes and another one reserves the component while a
        # concurrent caller is still checking the original reservation.
        get = cache.get
        finished_scope_key = get_repository_operation_scope_key("finished-task")
        raced: list[bool] = []

        def racing_get(
            name: str, default: object = None, version: int | None = None
        ) -> object:
            if name == finished_scope_key and not raced:
                raced.append(True)
                release_repository_operation([self.component.pk], "finished-task")
                acquire_repository_operation(
                    [self.component.pk], "reset", "replacement-task"
                )
            return get(name, default, version)

        # The cache can be overridden for the test, so clean up right away.
        try:
            with (
                patch.object(cache, "get", side_effect=racing_get),
                self.assertRaises(RepositoryOperationConflictError) as error,
            ):
                acquire_repository_operation([self.component.pk], "reset", "task-id")

            self.assertEqual(raced, [True])
            self.assertEqual(error.exception.task_id, "replacement-task")
            self.assertEqual(
                cache.get(key), {"operation": "reset", "task_id": "replacement-task"}
            )
        finally:
            cache.delete(f"{key}-stale-finished-task")
            for task_id in ("finished-task", "replacement-task", "task-id"):
                release_repository_operation([self.component.pk], task_id)

    def test_stale_cleanup_keeps_replacement_reservation(self) -> None:
        self.assert_stale_cleanup_keeps_replacement()

    @skipUnless("CI_REDIS_HOST" in os.environ, "Redis is not configured")
    def test_stale_cleanup_keeps_replacement_reservation_redis(self) -> None:
        location = (
            f"redis://{os.environ['CI_REDIS_HOST']}:"
            f"{os.environ.get('CI_REDIS_PORT', '6379')}/1"
        )
        with override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django_redis.cache.RedisCache",
                    "LOCATION": location,
                }
            }
        ):
            self.assert_stale_cleanup_keeps_replacement()

    def test_dead_process_does_not_block_operations(self) -> None:
        # The process holding the reservation is killed in the middle of the
        # operation: the context is never exited and the heartbeat stops.
        dead = ExitStack()
        with patch("weblate.trans.repository.Thread"):
            dead.enter_context(
                reserve_repository_operation([self.component.pk], "reset")
            )
        self.addCleanup(cache.delete, get_repository_operation_key(self.component.pk))

        with (
            self.advance_cache_clock(REPOSITORY_OPERATION_RUNNING_TTL + 1),
            reserve_repository_operation([self.component.pk], "reset"),
        ):
            pass


class GitNoChangeComponentTest(GitNoChangeProjectTest):
    """Testing of component git manipulations."""

    TEST_TYPE = "component"

    def test_status_shows_pull_request_url(self) -> None:
        pull_request_url = "https://example.com/WeblateOrg/test/pull/1"
        self.component.pull_request_url = pull_request_url
        self.component.save(update_fields=["pull_request_url"])

        response = self.client.get(self.get_test_url("git_status"))

        self.assertContains(response, f'href="{pull_request_url}"')

    def test_status_shows_linked_pull_request_url(self) -> None:
        url = "https://example.com/WeblateOrg/test/pull/1"
        self.component.pull_request_url = url
        self.component.save(update_fields=["pull_request_url"])
        linked = self.create_link_existing()
        response = self.client.get(
            reverse("git_status", kwargs={"path": linked.get_url_path()})
        )
        self.assertContains(response, f'href="{url}"')

    def test_status_hides_unsafe_pull_request_url(self) -> None:
        self.component.pull_request_url = "javascript:alert(1)"
        self.component.save(update_fields=["pull_request_url"])
        response = self.client.get(self.get_test_url("git_status"))
        self.assertNotContains(response, "javascript:alert(1)")


class GitNoChangeTranslationTest(GitNoChangeProjectTest):
    """Testing of translation git manipulations."""

    TEST_TYPE = "translation"

    def test_status_shows_remove_obsolete_units(self) -> None:
        cleanup_url = reverse(
            "remove_obsolete_units", kwargs={"path": self.translation.get_url_path()}
        )

        response = self.client.get(self.get_test_url("git_status"))

        self.assertContains(response, "File management")
        self.assertContains(response, cleanup_url)
        self.assertContains(response, "Remove obsolete")

    def test_remove_obsolete_units(self) -> None:
        translation_file = get_optional_path(self.translation.get_filename())
        translation_file.write_text(
            translation_file.read_text(encoding="utf-8")
            + '\n#~ msgid "Obsolete string"\n#~ msgstr "Zastaraly retezec"\n',
            encoding="utf-8",
        )
        self.translation.drop_store_cache()

        response = self.client.post(self.get_test_url("remove_obsolete_units"))

        self.assertRedirects(response, self.get_expected_redirect())
        self.assertNotIn("#~ msgid", translation_file.read_text(encoding="utf-8"))

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_commit_clean_translation_does_not_queue_sibling_changes(self) -> None:
        sibling = self.component.translation_set.exclude(pk=self.translation.pk).first()
        self.assertIsNotNone(sibling)
        self.change_unit("Hallo Welt!\n", translation=sibling)
        self.assertFalse(self.translation.needs_commit())
        self.assertTrue(sibling.needs_commit())

        with patch.object(
            Component, "queue_commit_pending", autospec=True
        ) as queue_commit:
            response = self.client.post(self.get_test_url("commit"))

        self.assertRedirects(response, self.get_expected_redirect())
        queue_commit.assert_not_called()
        self.assertEqual(list(get_messages(response.wsgi_request)), [])


class GitChangeProjectTest(GitNoChangeProjectTest):
    """Testing of project git manipulations with not committed change."""

    EXPECTED_COMMITS = 1
    EXPECTED_CHANGE_KEEP = True

    def setUp(self) -> None:
        super().setUp()
        self.change_unit("Nazdar světe!\n")


class GitChangeComponentTest(GitChangeProjectTest):
    """Testing of component git manipulations with not committed change."""

    TEST_TYPE = "component"


class GitChangeTranslationTest(GitChangeProjectTest):
    """Testing of translation git manipulations with not committed change."""

    TEST_TYPE = "translation"


class GitCommittedChangeProjectTest(GitChangeProjectTest):
    """Testing of project git manipulations with committed change in repo."""

    def setUp(self) -> None:
        super().setUp()
        self.project.commit_pending("test", self.user)


class GitCommittedChangeComponentTest(GitCommittedChangeProjectTest):
    """Testing of component git manipulations with committed change."""

    TEST_TYPE = "component"


class GitCommittedChangeTranslationTest(GitCommittedChangeProjectTest):
    """Testing of translation git manipulations with committed change."""

    TEST_TYPE = "translation"


class GitBrokenProjectTest(GitNoChangeProjectTest):
    """Testing of project git manipulations with disappeared remote."""

    def setUp(self) -> None:
        super().setUp()
        repo = self.component.repository
        with repo.lock:
            repo.execute(
                ["branch", "--delete", "--remotes", "origin/main"],
                remote_op="none",
            )


class GitBrokenComponentTest(GitBrokenProjectTest):
    """Testing of component git manipulations with disappeared remote."""

    TEST_TYPE = "component"


class GitBrokenTranslationTest(GitBrokenProjectTest):
    """Testing of translation git manipulations with disappeared remote."""

    TEST_TYPE = "translation"
