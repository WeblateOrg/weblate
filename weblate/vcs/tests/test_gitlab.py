# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import httpx2
from bs4 import BeautifulSoup
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from weblate.accounts.utils import remove_user
from weblate.trans.alerts.vcs import GitLabAuthorization
from weblate.trans.models import Category, Component, Project
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.utils.tests import http_mock
from weblate.utils.tests.network import mock_dns
from weblate.vcs.forms import GitLabRegistrationForm
from weblate.vcs.git import GitRepository
from weblate.vcs.gitlab import (
    GitLabAppCredentials,
    GitLabInstallation,
    GitLabInstallationCredential,
    GitLabIntegrationRepository,
)
from weblate.vcs.tasks import (
    maintain_gitlab,
    maintain_gitlab_installation,
    setup_periodic_tasks,
)
from weblate.workspaces.models import Workspace

HOST = "https://gitlab.com"
PROJECT: dict = {
    "id": 42,
    "path_with_namespace": "org/sub/project",
    "http_url_to_repo": f"{HOST}/org/sub/project.git",
    "default_branch": "main",
    "visibility": "private",
}
GRANT = {"access_token": "access", "refresh_token": "refresh", "expires_in": 3600}


class GitLabTest(ReusableViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock_dns("gitlab.com"))
        self.user.is_superuser = True
        self.user.save()
        self.workspace = Workspace.objects.create(name="GitLab")
        self.project.workspace = self.workspace
        self.project.save(update_fields=["workspace"])
        self.app = GitLabAppCredentials.objects.create(
            hostname="gitlab.com", client_id="client", client_secret="secret"
        )

    def installation(self, workspace: Workspace | None = None) -> GitLabInstallation:
        item = GitLabInstallation.objects.create(
            workspace=workspace or self.workspace,
            hostname=self.app.hostname,
            installation_id="7",
            target_type="Group",
            target_login="org",
            repositories=[PROJECT],
        )
        credential = GitLabInstallationCredential(
            installation=item, authorized_by=self.user
        )
        credential.set_oauth(GRANT)
        credential.save()
        return item

    def assert_list_markup(self, content: bytes, selector: str) -> None:
        """Check the rendered lists, including inherited breadcrumb markup."""
        document = BeautifulSoup(content, "html.parser")
        listing = document.select_one(selector)
        if listing is None:
            self.fail(f"Missing list: {selector}")
        allowed = {"dt", "dd"} if listing.name == "dl" else {"li"}
        self.assertEqual(
            {child.name for child in listing.find_all(recursive=False)}, allowed
        )
        self.assertFalse(
            any(text.strip() for text in listing.find_all(string=True, recursive=False))
        )
        if listing.name == "ol":
            for item in document.select(".breadcrumb-item"):
                self.assertIs(item.parent, listing)

    def begin(self, version: str = "19.1.0", *, next_url: str = "") -> str:
        response = self.client.post(
            reverse("gitlab-connect", args=[self.workspace.pk, self.app.pk]),
            {"next": next_url},
        )
        query = parse_qs(urlparse(response["Location"]).query)
        verifier = self.client.session["gitlab_state"][1]
        self.assertEqual(
            query["code_challenge"],
            [
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .decode()
                .rstrip("=")
            ],
        )
        http_mock.register("POST", f"{HOST}/oauth/token", json=GRANT)
        http_mock.register("GET", f"{HOST}/api/v4/version", json={"version": version})
        http_mock.register(
            "GET", f"{HOST}/api/v4/user", json={"id": 5, "username": "alice"}
        )
        http_mock.register(
            "GET",
            f"{HOST}/api/v4/groups?min_access_level=50&page=1&per_page=100",
            json=[{"id": 7, "full_path": "org"}],
        )
        return reverse(
            "gitlab-callback", query={"state": query["state"][0], "code": "test"}
        )

    @http_mock.activate
    def test_personal_namespace(self) -> None:
        # A GitLab group and a user can have the same numeric ID.
        group = self.installation()
        group.installation_id = "5"
        group.save()
        http_mock.register(
            "GET", f"{HOST}/api/v4/users/5", json={"id": 5, "username": "alice"}
        )
        picker = reverse("gitlab-repositories", query={"project": self.project.pk})
        self.assertContains(self.client.get(self.begin(next_url=picker)), "alice")
        http_mock.register(
            "GET",
            f"{HOST}/api/v4/users/5/projects?archived=false&page=1&per_page=100",
            json=[
                PROJECT,
                {
                    **PROJECT,
                    "id": 43,
                    "path_with_namespace": "alice/personal",
                    "http_url_to_repo": f"{HOST}/alice/personal.git",
                },
                {
                    **PROJECT,
                    "id": 44,
                    "path_with_namespace": "alice/private",
                    "http_url_to_repo": "https://other.invalid/alice/private.git",
                },
            ],
        )
        response = self.client.post(
            reverse("gitlab-select"),
            {"namespace": "personal", "nonce": self.client.session["gitlab_grant"]},
        )
        self.assertRedirects(response, picker)
        item = GitLabInstallation.objects.get(
            workspace=self.workspace, target_type="User", installation_id="5"
        )
        group.refresh_from_db()
        self.assertEqual(group.target_type, "Group")
        self.assertEqual(item.gitlab_credential.kind, "oauth")
        self.assertEqual([repo["id"] for repo in item.repositories], [43])

    @http_mock.activate
    def test_picker_workspace(self) -> None:
        item = self.installation()
        url = reverse("gitlab-repositories", query={"project": self.project.pk})
        self.assertContains(self.client.get(url), "org/sub/project")
        self.project.workspace = Workspace.objects.create(name="Other")
        self.project.save(update_fields=["workspace"])
        self.assertNotContains(self.client.get(url), "org/sub/project")
        response = self.client.post(
            reverse(
                "gitlab-manage", args=[item.pk], query={"project": self.project.pk}
            ),
            {"action": "import", "project": 42},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(item.gitlab_hooks.exists())

    @http_mock.activate
    def test_lost_workspace_permission(self) -> None:
        url = self.begin()
        self.user.is_superuser = False
        self.user.save()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_management_connections(self) -> None:
        remove = reverse("manage-gitlab-app-remove", args=[self.app.pk])
        overview = reverse("manage-github-accounts")
        self.assertContains(self.client.get(overview), remove)
        item = self.installation()
        connections = reverse(
            "manage-gitlab-connections", query={"host": self.app.hostname}
        )
        response = self.client.get(overview)
        self.assert_list_markup(response.content, ".main-content dl")
        self.assertContains(response, connections)
        self.assertNotContains(response, remove)
        update = reverse("gitlab-register", query={"host": self.app.hostname})
        self.assertContains(response, update)
        response = self.client.get(update)
        self.assertContains(response, 'value="client"')
        self.assertNotContains(response, 'value="secret"')
        response = self.client.get(connections)
        self.assertContains(response, item.target_login)
        self.assertContains(
            response, reverse("workspace-integrations", args=[self.workspace.pk])
        )
        detail = reverse("manage-gitlab-account-detail", args=[item.pk])
        self.assertContains(response, detail)
        response = self.client.get(detail)
        self.assertContains(response, "org/sub/project")
        self.assertContains(response, reverse("gitlab-manage", args=[item.pk]))
        self.assertNotContains(response, "Connected GitHub account")
        self.client.post(remove)
        self.assertTrue(GitLabAppCredentials.objects.filter(pk=self.app.pk).exists())
        item.delete()
        self.client.post(remove)
        self.assertFalse(GitLabAppCredentials.objects.filter(pk=self.app.pk).exists())

    def test_picker_pagination(self) -> None:
        item = self.installation()
        item.repositories = [
            *item.repositories,
            {
                **PROJECT,
                "id": 43,
                "path_with_namespace": "org/test",
                "visibility": "internal",
            },
        ]
        item.save()
        url = reverse("gitlab-repositories", query={"project": self.project.pk})
        with patch("weblate.vcs.views.LIST_PAGE_SIZE", 1):
            first = self.client.get(url)
            second = self.client.get(f"{url}&page=2")
        self.assertContains(first, "org/sub/project")
        self.assertNotContains(first, "org/test")
        self.assertContains(second, "org/test")
        self.assertContains(second, "Internal")
        self.assertContains(
            second,
            reverse(
                "gitlab-manage", args=[item.pk], query={"project": self.project.pk}
            ),
        )

    @http_mock.activate
    def test_reject_external_return_url(self) -> None:
        url = self.begin("19.0.4", next_url="https://other.invalid/")
        self.assertRedirects(
            self.client.get(url),
            reverse("workspace-integrations", args=[self.workspace.pk]),
        )

    def test_removal_warning_hides_inaccessible_projects(self) -> None:
        self.installation()
        self.set_component_repository()
        Project.objects.filter(pk=self.project.pk).update(
            access_control=Project.ACCESS_PRIVATE
        )
        self.workspace.add_owner(self.anotheruser)
        self.client.login(username=self.anotheruser.username, password="testpassword")
        response = self.client.get(
            reverse("workspace-integrations", args=[self.workspace.pk])
        )
        self.assertContains(response, "Remove connected account?")
        self.assertNotContains(response, "will lose access to its repository")

    def test_removal_warning(self) -> None:
        item = self.installation()
        root = Category.objects.create(name="Root", slug="root", project=self.project)
        parent = Category.objects.create(
            name="Parent", slug="parent", project=self.project, category=root
        )
        self.component.category = Category.objects.create(
            name="Child", slug="child", project=self.project, category=parent
        )
        Component.objects.filter(pk=self.component.pk).update(
            vcs="gitlab-integration",
            repo=PROJECT["http_url_to_repo"],
            category=self.component.category,
        )
        # A pinned component remains affected even if its URL is no longer cached.
        item.update_projects(iter([]))
        other = GitLabInstallation.objects.create(
            workspace=self.workspace,
            hostname=self.app.hostname,
            installation_id="9",
            target_type="Group",
            target_login="other-group",
        )
        credential = GitLabInstallationCredential(
            installation=other, authorized_by=self.user
        )
        credential.set_oauth(GRANT)
        credential.save()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("workspace-integrations", args=[self.workspace.pk])
            )
        self.assertContains(response, "other-group")
        self.assertFalse(
            any('FROM "trans_category"' in query["sql"] for query in queries)
        )
        self.assertEqual(
            sum(
                'FROM "trans_component"' in query["sql"]
                and "'gitlab-integration'" in query["sql"]
                for query in queries.captured_queries
            ),
            1,
        )
        self.assertContains(response, "will lose access to its repository")
        self.assert_list_markup(response.content, ".modal-body .alert ul")
        self.assertContains(response, str(self.component))
        item.gitlab_credential.status = "needs_reauthorization"
        item.gitlab_credential.save()
        response = self.client.get(
            reverse("workspace-integrations", args=[self.workspace.pk])
        )
        self.assertContains(response, "Reauthorization required")
        self.assertContains(response, "Reconnect")
        self.assertNotContains(response, "Personal OAuth access ()")

    @override_settings(
        VCS_RESTRICT_PRIVATE=True, VCS_ALLOW_HOSTS=[], VCS_PRIVATE_ALLOWLIST=[]
    )
    def test_invalid_registration_hosts(self) -> None:
        with mock_dns(unresolved_hosts=["unknown.invalid"]):
            for host in (
                "user@gitlab.com",
                "gitlab.com/path",
                "gitlab.com:443",
                "127.0.0.1",
                "unknown.invalid",
            ):
                with self.subTest(host=host):
                    response = self.client.post(
                        reverse("gitlab-register"),
                        {
                            "hostname": host,
                            "client_id": "test",
                            "client_secret": "secret",
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("hostname", response.context["form"].errors)

    def test_malformed_registration_host(self) -> None:
        form = GitLabRegistrationForm({"hostname": "invalid host"})
        self.assertFormError(form, "hostname", "Enter a valid GitLab host.")

    @http_mock.activate
    def test_head_preserves_callback(self) -> None:
        url = self.begin()
        self.assertEqual(self.client.head(url).status_code, 405)
        response = self.client.get(url)
        self.assertContains(response, "Choose a namespace")
        self.assert_list_markup(response.content, "ol.breadcrumb")

    def test_workspace_removal_requires_disconnect(self) -> None:
        empty = Workspace.objects.create(name="Empty")
        item = self.installation(empty)
        remove_url = reverse("workspace-remove", args=[empty.pk])
        response = self.client.get(empty.get_absolute_url())
        self.assertNotContains(response, remove_url)
        self.assertContains(
            response, "Remove connected GitLab accounts before removing this workspace."
        )
        for data in ({}, {"confirm": empty.name}):
            with self.subTest(data=data):
                response = self.client.post(remove_url, data)
                self.assertRedirects(
                    response, reverse("workspace-integrations", args=[empty.pk])
                )
        item.refresh_from_db()

    def test_connection_alert_access(self) -> None:
        self.assertEqual(
            GitLabAuthorization.get_user_url(self.user, self.component),
            reverse("workspace-integrations", args=[self.workspace.pk]),
        )
        self.project.add_user(self.anotheruser, "Administration")
        self.assertEqual(
            GitLabAuthorization.get_user_url(self.anotheruser, self.component), ""
        )
        self.installation()
        self.client.login(username=self.anotheruser.username, password="testpassword")
        response = self.client.get(
            reverse("workspace-integrations", args=[self.workspace.pk])
        )
        self.assertContains(response, "Personal OAuth access")
        self.assertNotContains(response, "Connect the group again")

    @http_mock.activate
    def test_namespace_unavailable(self) -> None:
        item = self.installation()
        self.set_component_repository()
        for status in (429, 403, 404):
            with self.subTest(status=status):
                GitLabInstallationCredential.objects.filter(installation=item).update(
                    status="active"
                )
                http_mock.register("GET", f"{HOST}/api/v4/groups/7", status_code=status)
                with self.assertRaises(httpx2.HTTPStatusError):
                    item.refresh_repositories()
                if status == 429:
                    GitLabIntegrationRepository.validate_component(self.component)
                else:
                    with self.assertRaises(ValidationError):
                        GitLabIntegrationRepository.validate_component(self.component)

    def test_maintenance(self) -> None:
        item = self.installation()
        with patch.object(maintain_gitlab_installation, "delay") as queue:
            maintain_gitlab()
            queue.assert_called_once_with(item.pk)
            queue.reset_mock()
            item.gitlab_credential.status = "needs_reauthorization"
            item.gitlab_credential.save()
            maintain_gitlab()
            queue.assert_not_called()
        with patch.object(GitLabInstallation, "refresh_repositories") as refresh:
            maintain_gitlab_installation(item.pk)
            refresh.assert_not_called()
        sender = Mock()
        setup_periodic_tasks(sender)
        sender.add_periodic_task.assert_any_call(
            86400, maintain_gitlab.s(), name="maintain-gitlab"
        )

    def test_maintenance_failure(self) -> None:
        item = self.installation()
        with (
            patch.object(
                GitLabInstallation,
                "refresh_repositories",
                side_effect=ValueError("private"),
            ) as refresh,
            patch.object(GitLabInstallation, "alert") as alert,
            self.assertLogs("weblate.vcs.tasks", level="WARNING") as logs,
        ):
            maintain_gitlab_installation(item.pk)
        refresh.assert_called_once_with(rotate=True)
        alert.assert_called_once_with()
        self.assertIn("ValueError", logs.output[0])
        self.assertNotIn("private", logs.output[0])

    @http_mock.activate
    def test_initial_refresh_failure(self) -> None:
        with patch.object(
            GitLabInstallation, "refresh_repositories", side_effect=ValueError
        ):
            self.connect_group(201)
        response = self.client.get(
            reverse("workspace-integrations", args=[self.workspace.pk])
        )
        self.assertContains(response, "GitLab account connected.")
        self.assertContains(response, "Could not load GitLab repositories.")
        self.assertNotContains(response, "Could not complete the GitLab connection.")

    @http_mock.activate
    def test_registration(self) -> None:
        url = reverse("gitlab-register")
        response = self.client.get(url)
        self.assertContains(response, reverse("gitlab-callback"))
        self.assert_list_markup(response.content, "ol.breadcrumb")
        response = self.client.post(
            url,
            {
                "hostname": "GitLab.com.",
                "client_id": "new",
                "client_secret": "replacement",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.app.refresh_from_db()
        self.assertEqual(self.app.client_id, "new")

    @http_mock.activate
    def test_version(self) -> None:
        url = self.begin("19.0.4")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertNotIn("gitlab_grant", self.client.session)

    @http_mock.activate
    def test_owner_and_state(self) -> None:
        url = self.begin()
        self.assertContains(self.client.get(url), "org")
        self.assertEqual(self.client.get(url).status_code, 403)
        response = self.client.post(
            reverse("gitlab-select"),
            {"namespace": "8", "nonce": self.client.session["gitlab_grant"]},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(GitLabInstallation.objects.exists())

    def connect_group(self, status: int) -> None:
        http_mock.register(
            "GET", f"{HOST}/api/v4/groups/7", json={"id": 7, "full_path": "org"}
        )
        self.assertContains(self.client.get(self.begin()), "org")
        http_mock.register(
            "POST",
            f"{HOST}/api/v4/groups/7/access_tokens",
            status_code=status,
            json={"token": "bot", "id": 11, "user_id": 23, "expires_at": "2035-01-02"},
        )
        http_mock.register(
            "GET",
            f"{HOST}/api/v4/groups/7/projects?archived=false&include_subgroups=true&with_shared=false&page=1&per_page=100",
            json=[PROJECT],
        )
        response = self.client.post(
            reverse("gitlab-select"),
            {"namespace": "7", "nonce": self.client.session["gitlab_grant"]},
        )
        self.assertEqual(response.status_code, 302)

    @http_mock.activate
    def test_group_token(self) -> None:
        self.connect_group(201)
        item = GitLabInstallation.objects.get(workspace=self.workspace)
        request = next(
            call.request
            for call in http_mock.calls
            if call.request.url.path == "/api/v4/groups/7/access_tokens"
        )
        self.assertNotIn("expires_at", json.loads(request.content))
        self.assertEqual(item.repositories, [PROJECT])
        self.assertEqual(item.gitlab_credential.kind, "group_token")
        self.assertEqual(item.gitlab_credential.refresh_token, "")
        response = self.client.get(
            reverse("workspace-integrations", args=[self.workspace.pk])
        )
        picker = reverse(
            "gitlab-workspace-repositories", query={"workspace": self.workspace.pk}
        )
        self.assertContains(response, picker)
        self.assertContains(
            response, f'data-bs-target="#remove-gitlab-account-{item.pk}"'
        )
        self.assertContains(response, 'value="disconnect"')
        self.assertNotContains(response, "org/sub/project")
        response = self.client.get(picker)
        self.assertContains(response, "org/sub/project")
        self.assertContains(response, "Private")
        self.assertContains(response, "No webhook registered")
        self.assertContains(response, 'value="import"')

    def test_concurrent_hook_registration(self) -> None:
        item = self.installation()

        def create_remote_hook(*_args: object, **_kwargs: object) -> httpx2.Response:
            item.gitlab_hooks.create(project_id=42, hook_id=10, signing_token="winner")
            return httpx2.Response(201, json={"id": 11})

        with (
            patch.object(
                GitLabAppCredentials, "request", side_effect=create_remote_hook
            ),
            patch.object(GitLabAppCredentials, "delete_resource") as cleanup,
        ):
            item.create_hook(42, "owner")
        cleanup.assert_called_once_with("/api/v4/projects/42/hooks/11", "owner")
        self.assertEqual(item.gitlab_hooks.get(project_id=42).signing_token, "winner")

    @http_mock.activate
    def test_group_hook_and_disconnect(self) -> None:
        self.connect_group(201)
        item = GitLabInstallation.objects.get(workspace=self.workspace)
        url = reverse("gitlab-manage", args=[item.pk])
        http_mock.register("POST", f"{HOST}/api/v4/projects/42/hooks", json={"id": 13})
        http_mock.register(
            "DELETE", f"{HOST}/api/v4/projects/42/hooks/13", status_code=204
        )
        http_mock.register(
            "DELETE", f"{HOST}/api/v4/groups/7/access_tokens/11", status_code=204
        )
        for action in ("import", "disconnect"):
            response = self.client.post(url, {"action": action, "project": 42})
            state = parse_qs(urlparse(response["Location"]).query)["state"][0]
            callback = self.client.get(
                reverse("gitlab-callback"), {"state": state, "code": "code"}
            )
            self.assertEqual(callback.status_code, 302)
            if action == "import":
                self.assertTrue(item.gitlab_hooks.filter(project_id=42).exists())
        self.assertFalse(GitLabInstallation.objects.exists())

    @http_mock.activate
    def test_no_fallback_on_server_error(self) -> None:
        self.connect_group(500)
        self.assertFalse(GitLabInstallation.objects.exists())

    @http_mock.activate
    def test_fallback_import_disconnect(self) -> None:
        self.connect_group(403)
        item = GitLabInstallation.objects.get(workspace=self.workspace)
        self.assertEqual(item.gitlab_credential.kind, "oauth")
        http_mock.register("POST", f"{HOST}/api/v4/projects/42/hooks", json={"id": 13})
        url = reverse("gitlab-manage", args=[item.pk])
        response = self.client.post(url, {"action": "import", "project": 42})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(item.gitlab_hooks.filter(project_id=42).exists())
        self.assertEqual(self.client.get(response["Location"]).status_code, 200)
        http_mock.register(
            "DELETE", f"{HOST}/api/v4/projects/42/hooks/13", status_code=204
        )
        http_mock.register("POST", f"{HOST}/oauth/revoke", json={})
        self.client.post(url, {"action": "disconnect"})
        self.assertFalse(GitLabInstallation.objects.exists())

    @http_mock.activate
    def test_credentials(self) -> None:
        item = self.installation()
        credential = item.gitlab_credential
        credential.refresh_at = timezone.now()
        credential.save()
        http_mock.register(
            "POST", f"{HOST}/oauth/token", json={**GRANT, "access_token": "renewed"}
        )
        self.assertEqual(item.get_access_token(), "renewed")
        self.component.repo = PROJECT["http_url_to_repo"]
        self.component.push = self.component.push_branch = ""
        self.component.vcs = "gitlab-integration"
        repository = GitLabIntegrationRepository(
            ".", branch="main", component=self.component, local=True
        )
        repository.validate_component(self.component)
        self.assertFalse(repository.should_use_fork())
        self.assertIn("Authorization: Basic", str(repository.get_auth_environment()))
        self.assertEqual(repository.get_credentials()["token"], "renewed")
        credentials = repository.get_credentials()
        mr_url = f"{HOST}/org/sub/project/-/merge_requests/1"
        http_mock.register(
            "POST",
            f"{HOST}/api/v4/projects/org%2Fsub%2Fproject/merge_requests",
            json={"web_url": mr_url},
        )
        with patch.object(
            repository, "get_merge_message", return_value=("Update", "Changes")
        ):
            self.assertEqual(
                repository.create_pull_request(
                    credentials, "main", "origin", "weblate-branch"
                ),
                mr_url,
            )
        self.component.project.workspace = Workspace.objects.create(name="Another")
        with self.assertRaises(ValidationError):
            repository.validate_component(self.component)

    def set_component_repository(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            vcs="gitlab-integration",
            repo=PROJECT["http_url_to_repo"],
            push="",
            push_branch="",
        )
        self.component.refresh_from_db()

    @http_mock.activate
    def test_reused_path_requires_reconnection(self) -> None:
        item = self.installation()
        self.set_component_repository()
        replacement = {**PROJECT, "id": 43}
        for projects in ([replacement], [], [replacement]):
            item.update_projects(iter(projects))
            item.refresh_from_db()
            self.assertTrue(
                self.component.alert_set.filter(name="GitLabAuthorization").exists()
            )
            with self.assertRaises(ValidationError):
                GitLabIntegrationRepository.validate_component(self.component)
        http_mock.register("POST", f"{HOST}/oauth/revoke", json={})
        item.disconnect("access")
        new = self.installation()
        new.repositories = [replacement]
        new.save()
        GitLabIntegrationRepository.validate_component(self.component)

    def test_workspace_move_preserves_project_id(self) -> None:
        self.check_workspace_move(self.project)

    def test_component_move_preserves_project_id(self) -> None:
        self.check_workspace_move(self.component)

    def test_category_move_preserves_project_id(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])
        self.check_workspace_move(category)

    @http_mock.activate
    def check_workspace_move(self, moved: Project | Component | Category) -> None:
        source = self.installation()
        self.set_component_repository()
        source.update_projects(iter([PROJECT]))
        destination = self.installation(Workspace.objects.create(name="Destination"))
        replacement = {**PROJECT, "id": 43}
        destination.update_projects(iter([replacement]))
        if isinstance(moved, Project):
            moved.workspace = destination.workspace
            moved.save(update_fields=["workspace"])
        else:
            moved.project = self.create_project(
                name="Destination", slug="destination", workspace=destination.workspace
            )
            moved.save(update_fields=["project"])
        self.component.refresh_from_db()
        self.assertEqual(self.component.project.workspace, destination.workspace)
        with self.assertRaises(ValidationError):
            GitLabIntegrationRepository.validate_component(self.component)

        # The old workspace can disconnect before the destination refreshes.
        http_mock.register("POST", f"{HOST}/oauth/revoke", json={})
        source.disconnect("access")
        with self.assertRaises(ValidationError):
            GitLabIntegrationRepository.validate_component(self.component)
        destination.update_projects(iter([replacement]))
        self.assertTrue(
            self.component.alert_set.filter(name="GitLabAuthorization").exists()
        )
        with self.assertRaises(ValidationError):
            GitLabIntegrationRepository.validate_component(self.component)
        destination.update_projects(iter([PROJECT]))
        self.assertEqual(
            GitLabIntegrationRepository.resolve(self.component), destination
        )

    @http_mock.activate
    def test_workspace_move_follows_project_rename(self) -> None:
        source = self.installation()
        self.set_component_repository()
        source.update_projects(iter([PROJECT]))
        self.project.workspace = Workspace.objects.create(name="Destination")
        self.project.save(update_fields=["workspace"])
        self.component.refresh_from_db()
        with self.assertRaises(ValidationError):
            GitLabIntegrationRepository.validate_component(self.component)

        http_mock.register("POST", f"{HOST}/oauth/revoke", json={})
        source.disconnect("access")
        destination = self.installation(self.project.workspace)
        # A cached replacement must not match even before the first refresh.
        destination.repositories = [{**PROJECT, "id": 43}]
        destination.save(update_fields=["repositories"])
        with self.assertRaises(ValidationError):
            GitLabIntegrationRepository.validate_component(self.component)
        renamed = {
            **PROJECT,
            "path_with_namespace": "org/renamed",
            "http_url_to_repo": f"{HOST}/org/renamed.git",
        }
        with (
            patch("weblate.trans.tasks.perform_update.delay"),
            patch.object(GitRepository, "configure_remote"),
        ):
            destination.update_projects(iter([renamed]))
        self.component.refresh_from_db()
        self.assertEqual(self.component.repo, renamed["http_url_to_repo"])
        self.assertEqual(
            GitLabIntegrationRepository.resolve(self.component), destination
        )

    @http_mock.activate
    def test_namespace_rename(self) -> None:
        item = self.installation()
        self.set_component_repository()
        url = f"{HOST}/new/sub/project.git"
        renamed = {
            **PROJECT,
            "http_url_to_repo": url,
            "path_with_namespace": "new/sub/project",
        }
        http_mock.register(
            "GET", f"{HOST}/api/v4/groups/7", json={"id": 7, "full_path": "new"}
        )
        http_mock.register(
            "GET",
            f"{HOST}/api/v4/groups/7/projects?archived=false&include_subgroups=true&with_shared=false&page=1&per_page=100",
            json=[renamed],
        )
        with patch(
            "weblate.vcs.gitlab.retarget_integration_component", return_value=False
        ):
            item.refresh_repositories()
        item.refresh_from_db()
        self.assertEqual(item.target_login, "new")
        self.assertEqual(item.repositories, [renamed])
        with (
            patch("weblate.trans.tasks.perform_update.delay"),
            patch.object(GitRepository, "configure_remote"),
        ):
            item.refresh_repositories()
        self.component.refresh_from_db()
        self.assertEqual(self.component.repo, url)
        GitLabIntegrationRepository.validate_component(self.component)

    @http_mock.activate
    def test_rate_limited_refresh_retries(self) -> None:
        item = self.installation()
        item.gitlab_credential.refresh_at = timezone.now()
        item.gitlab_credential.save()
        http_mock.register("POST", f"{HOST}/oauth/token", status_code=429)
        http_mock.register(
            "POST", f"{HOST}/oauth/token", json={**GRANT, "access_token": "renewed"}
        )
        with self.assertRaises(httpx2.HTTPStatusError):
            item.get_access_token()
        item.gitlab_credential.refresh_from_db()
        self.assertEqual(item.gitlab_credential.status, "active")
        self.assertEqual(item.get_access_token(), "renewed")

    @http_mock.activate
    def test_disconnect_missing_group_token(self) -> None:
        self.connect_group(201)
        item = GitLabInstallation.objects.get(workspace=self.workspace)
        url = f"{HOST}/api/v4/groups/7/access_tokens/11"
        http_mock.register("DELETE", url, status_code=403)
        http_mock.register("DELETE", url, status_code=404)
        with self.assertRaises(httpx2.HTTPStatusError):
            item.disconnect("owner")
        item.refresh_from_db()
        item.disconnect("owner")
        self.assertFalse(
            GitLabInstallation.objects.filter(workspace=self.workspace).exists()
        )

    def test_push_revisions_use_merge_request_branch(self) -> None:
        self.installation()
        self.set_component_repository()
        with TemporaryDirectory() as directory:
            GitRepository(directory, local=True).execute(
                ["init", "-b", "main"], remote_op="none", needs_lock=False
            )
            repository = GitLabIntegrationRepository(
                directory, branch="main", component=self.component, local=True
            )
            with repository.lock:
                repository.configure_remote(self.component.repo, "", "main")
                commit = [
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "Test",
                ]
                repository.execute(commit, remote_op="none")
                repository.execute(
                    ["update-ref", "refs/remotes/origin/main", "HEAD"], remote_op="none"
                )
                repository.execute(commit, remote_op="none")
                self.assertTrue(repository.needs_push())
                with (
                    patch.object(GitRepository, "push") as push,
                    patch.object(repository, "create_pull_request"),
                    patch.object(repository, "validate_pull_url"),
                ):
                    repository.push("")
                push.assert_called_once_with(
                    repository.get_fork_branch_name(), force=True
                )
                self.assertFalse(repository.needs_push())
                self.assertFalse(repository.needs_push("main"))
                self.assertTrue(repository.get_tracked_outgoing_revisions())
                repository.execute(commit, remote_op="none")
                self.assertEqual(len(repository.get_push_revisions()), 1)
                self.component.vcs_params = {"create_merge_request": False}
                self.assertEqual(len(repository.get_push_revisions()), 2)

    @http_mock.activate
    def test_refresh_rejected(self) -> None:
        item = self.installation()
        item.gitlab_credential.refresh_at = timezone.now()
        item.gitlab_credential.save()
        http_mock.register(
            "POST",
            f"{HOST}/oauth/token",
            status_code=400,
            json={"error": "invalid_grant"},
        )
        with self.assertRaises(ValueError):
            item.get_access_token()
        item.gitlab_credential.refresh_from_db()
        self.assertEqual(item.gitlab_credential.status, "needs_reauthorization")

    @http_mock.activate
    @patch("weblate.vcs.gitlab.timezone")
    def test_rotate(self, clock: Mock) -> None:
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        item = self.installation()
        credential = item.gitlab_credential
        credential.set_group(
            {"id": 8, "token": "bot", "user_id": 12, "expires_at": "2026-04-01"}
        )
        credential.save()
        self.assertEqual(item.get_access_token(rotate=True), "bot")
        clock.now.return_value = datetime(2026, 3, 5, tzinfo=UTC)
        self.assertEqual(item.get_access_token(), "bot")
        rotation = http_mock.register(
            "POST",
            f"{HOST}/api/v4/groups/7/access_tokens/self/rotate",
            json={
                "id": 9,
                "token": "rotated",
                "user_id": 12,
                "expires_at": "2026-03-12",
            },
        )
        self.assertEqual(item.get_access_token(rotate=True), "rotated")
        self.assertFalse(rotation.calls[0].request.content)
        clock.now.return_value += timedelta(days=1)
        self.assertEqual(item.get_access_token(rotate=True), "rotated")
        self.assertEqual(len(rotation.calls), 1)
        credential.refresh_from_db()
        self.assertEqual(credential.token_id, 9)
        self.assertEqual(credential.expires_at, datetime(2026, 3, 12, tzinfo=UTC))

    @http_mock.activate
    def test_group_token_without_expiry(self) -> None:
        item = self.installation()
        credential = item.gitlab_credential
        credential.set_group(
            {"id": 9, "token": "bot", "user_id": 12, "expires_at": None}
        )
        credential.save()
        self.assertEqual(item.get_access_token(rotate=True), "bot")

    @http_mock.activate
    def test_removal(self) -> None:
        credential = self.installation().gitlab_credential
        remove_user(self.user, None, actor=self.user)
        credential.refresh_from_db()
        self.assertEqual(credential.access_token, "")
        self.assertEqual(credential.refresh_token, "")
        self.assertIsNone(credential.authorized_by_id)

    @http_mock.activate
    def test_webhook(self) -> None:
        item = self.installation()
        self.set_component_repository()
        # A signed delivery from the replacement project must not match the old component.
        item.repositories = [{**PROJECT, "id": 41}]
        item.save(update_fields=["repositories"])
        item.update_projects(iter([PROJECT]))
        item.gitlab_hooks.create(
            project_id=42,
            hook_id=1,
            signing_token="whsec_" + base64.b64encode(b"key").decode(),
        )
        url = reverse("integration-webhook", args=[self.app.webhook_token])
        for project, age, key, event, expected in [
            (42, 0, b"key", "push", 202),
            (42, 0, b"bad", "push", 403),
            (42, 600, b"key", "push", 403),
            (43, 0, b"key", "push", 403),
            (42, 0, b"key", "issue", 201),
        ]:
            timestamp = int(timezone.now().timestamp()) - age
            body = json.dumps(
                {
                    "project": {"id": project},
                    "object_kind": event,
                    "ref": "refs/heads/main",
                }
            ).encode()
            signature = base64.b64encode(
                hmac.digest(key, f"id.{timestamp}.".encode() + body, "sha256")
            ).decode()
            with (
                self.subTest(project=project, age=age, key=key, event=event),
                patch("weblate.trans.views.hooks.perform_update.delay"),
            ):
                response = self.client.post(
                    url,
                    body,
                    content_type="application/json",
                    headers={
                        "webhook-id": "id",
                        "webhook-timestamp": str(timestamp),
                        "webhook-signature": f"v1,{signature}",
                    },
                )
                self.assertEqual(response.status_code, expected)
                if expected == 202:
                    self.assertEqual(
                        response.json()["match_status"]["repository_matches"], 0
                    )


class GitLabRenewalTest(TransactionTestCase):
    def test_concurrent_renewal(self) -> None:
        GitLabAppCredentials.objects.create(
            hostname="gitlab.com", client_id="client", client_secret="secret"
        )
        item = GitLabInstallation.objects.create(
            workspace=Workspace.objects.create(name="Concurrent"),
            hostname="gitlab.com",
            installation_id="7",
            target_type="Group",
            target_login="org",
        )
        credential = GitLabInstallationCredential(installation=item)
        credential.set_oauth(GRANT)
        barrier = Barrier(2, timeout=30)

        def renew() -> str:
            try:
                local = GitLabInstallation.objects.get(pk=item.pk)
                barrier.wait()
                return local.get_access_token(rotate=True)
            finally:
                connection.close()

        for kind in ("oauth", "group_token"):
            credential.kind = kind
            credential.refresh_at = timezone.now()
            credential.expires_at = timezone.now() + timedelta(minutes=1)
            credential.save()
            with (
                self.subTest(kind=kind),
                patch.object(GitLabAppCredentials, "request") as remote,
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                remote.return_value.json.return_value = {
                    **GRANT,
                    "access_token": "new",
                    "token": "new",
                    "id": 13,
                    "user_id": 42,
                    "expires_at": (
                        timezone.now().date() + timedelta(days=90)
                    ).isoformat(),
                }
                workers = [pool.submit(renew) for _ in range(2)]
                self.assertEqual(
                    [worker.result(timeout=60) for worker in workers], ["new", "new"]
                )
                # Sending a second request would invalidate the token family.
                remote.assert_called_once()
