# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test automatic discovery of repository branches."""

from __future__ import annotations

from hashlib import sha256
from unittest.mock import patch

from weblate.addons.models import branch_repository_scope
from weblate.billing.models import Billing
from weblate.trans.actions import ActionEvents
from weblate.trans.branch_discovery import (
    project_discovery_sources,
)
from weblate.trans.component_creation import build_branch_component
from weblate.trans.defines import COMPONENT_NAME_LENGTH
from weblate.trans.models import Category, Component, ComponentList, Project
from weblate.trans.tasks import discover_component_branch
from weblate.trans.tests.test_views import ComponentTestCase
from weblate.trans.tests.utils import (
    create_test_addon,
    create_test_billing,
    get_test_actor,
)
from weblate.vcs.github import GitHubInstallation
from weblate.workspaces.models import Workspace


class BranchDiscoveryTest(ComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        # The test repository is a plain Git one, eligibility is tested separately
        self.enterContext(
            patch("weblate.trans.branch_discovery.BRANCH_DISCOVERY_VCS", ["git"])
        )

        self.project.workspace = Workspace.objects.create(name="Discovery")
        self.project.save(update_fields=["workspace"])
        self.installation = GitHubInstallation.objects.create(
            workspace=self.project.workspace,
            installation_id="12345",
            repositories=[{"full_name": "example/repo"}],
        )
        self.enterContext(
            patch(
                "weblate.trans.branch_discovery.get_github_repository_identity",
                return_value=("github.com", "example/repo"),
            )
        )

    def enable_branch_discovery(self, *, exclude: str = "") -> None:
        Project.objects.filter(pk=self.project.pk).update(
            branch_discovery_component=self.component,
            branch_discovery_exclude=exclude,
        )
        self.component.refresh_from_db()

    def create_branch(self, branch: str) -> None:
        with self.component.repository.lock:
            self.component.repository.execute(
                ["--git-dir", self.git_repo_path, "branch", branch, "main"],
                remote_op="none",
            )

    def discover(self, branch: str) -> bool:
        self.component.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            discover_component_branch.run(
                self.component.pk,
                branch,
                self.user.pk,
                scope=branch_repository_scope(self.component),
                connection_id=self.installation.pk,
            )
        return self.project.component_set.filter(branch=branch).exists()

    def test_discover(self) -> None:
        self.enable_branch_discovery()
        create_test_addon(
            component=self.component,
            name="weblate.gettext.linguas",
            acting_user=get_test_actor(self),
        )
        clist = ComponentList.objects.create(name="Discovery", slug="discovery")
        clist.components.add(self.component)
        self.create_branch("feature/new-ui")

        Component.objects.filter(pk=self.component.pk).update(
            push_branch="translations-out"
        )
        self.assertTrue(self.discover("feature/new-ui"))

        component = self.project.component_set.get(branch="feature/new-ui")
        self.assertEqual(component.name, f"{self.component.name} (feature/new-ui)")
        self.assertEqual(component.slug, f"{self.component.slug}-feature-new-ui")
        self.assertEqual(component.repo, self.component.repo)
        self.assertEqual(component.filemask, self.component.filemask)
        self.assertEqual(component.push_branch, "")
        self.assertTrue(component.translation_set.exists())
        self.assertTrue(
            component.addon_set.filter(name="weblate.gettext.linguas").exists()
        )
        self.assertTrue(clist.components.filter(pk=component.pk).exists())
        change = component.change_set.get(action=ActionEvents.CREATE_COMPONENT)
        self.assertEqual(change.user, self.user)
        self.assertEqual(change.details["origin"], "branch-discovery")

        self.assertTrue(self.discover(component.branch))
        self.assertEqual(
            self.project.component_set.get(branch=component.branch).pk, component.pk
        )

    def test_discover_slug_conflict(self) -> None:
        self.enable_branch_discovery()
        self.create_branch("feature/x")
        self.create_branch("feature-x")

        self.assertTrue(self.discover("feature/x"))
        self.assertTrue(self.discover("feature-x"))

        first = self.project.component_set.get(branch="feature/x")
        second = self.project.component_set.get(branch="feature-x")
        self.assertNotEqual(first.slug, second.slug)
        self.assertTrue(second.slug.startswith(f"{self.component.slug}-feature-x-"))

    def test_discover_truncated_names(self) -> None:
        self.enable_branch_discovery()
        # Long source names can hide the entire branch after truncation.
        Component.objects.filter(pk=self.component.pk).update(
            name="N" * COMPONENT_NAME_LENGTH
        )
        self.component.refresh_from_db()
        branches = ["feature/" + "x" * 100 + ending for ending in ("a", "b")]
        for branch in branches:
            self.create_branch(branch)
            self.assertTrue(self.discover(branch))

        components = list(self.project.component_set.filter(branch__in=branches))
        self.assertEqual(len({component.name for component in components}), 2)
        self.assertEqual(len({component.slug for component in components}), 2)
        for component in components:
            self.assertLessEqual(len(component.name), COMPONENT_NAME_LENGTH)
            self.assertLessEqual(len(component.slug), COMPONENT_NAME_LENGTH)

    def test_discover_suffix_conflicts(self) -> None:
        self.enable_branch_discovery()
        branch = "feature/new-ui"
        self.create_branch(branch)
        candidate = build_branch_component(self.component, branch=branch)
        digest = sha256(f"{self.component.pk}:{branch}".encode()).hexdigest()[:8]
        for name, slug in (
            ("First conflict", candidate.slug),
            (f"{candidate.name} {digest}", "second-conflict"),
            ("Third conflict", f"{candidate.slug}-{digest}-1"),
        ):
            Category.objects.create(project=self.project, name=name, slug=slug)

        self.assertTrue(self.discover(branch))
        component = self.project.component_set.get(branch=branch)
        self.assertEqual(component.name, f"{candidate.name} {digest}-2")
        self.assertEqual(component.slug, f"{candidate.slug}-{digest}-2")
        component.clean_unique_together()

    def test_discover_invalid(self) -> None:
        self.enable_branch_discovery()

        # The branch does not exist in the repository
        self.assertFalse(self.discover("feature/missing"))

    def test_discover_disabled(self) -> None:
        self.create_branch("feature/new-ui")
        for discovery_enabled, hooks_enabled in ((False, True), (True, False)):
            with self.subTest(discovery=discovery_enabled, hooks=hooks_enabled):
                Project.objects.filter(pk=self.project.pk).update(
                    branch_discovery_component=(
                        self.component if discovery_enabled else None
                    ),
                    enable_hooks=hooks_enabled,
                )
                self.assertFalse(self.discover("feature/new-ui"))

    def test_discover_billing(self) -> None:
        self.enable_branch_discovery()
        self.create_branch("feature/new-ui")
        billing = create_test_billing(self.user, invoice=False)
        Project.objects.filter(pk=self.project.pk).update(workspace=billing.workspace)

        self.installation.workspace = billing.workspace
        self.installation.save(update_fields=["workspace"])

        # Terminated billing does not allow creating components
        Billing.objects.filter(pk=billing.pk).update(state=Billing.STATE_TERMINATED)
        self.assertFalse(self.discover("feature/new-ui"))

        Billing.objects.filter(pk=billing.pk).update(state=Billing.STATE_ACTIVE)
        self.assertTrue(self.discover("feature/new-ui"))

    def test_should_discover_branch(self) -> None:
        self.enable_branch_discovery(exclude="release/")
        self.component.push_branch = "translations-out"
        Component.objects.filter(pk=self.component.pk).update(
            push_branch="translations-out"
        )

        sources = Component.objects.filter(pk=self.component.pk)
        for branch, eligible in (
            ("feature/new-ui", True),
            ("release/1.0", False),
            ("old-release/1.0", True),
            (self.component.branch, False),
            ("translations-out", False),
            (f"weblate-{self.project.slug}-{self.component.slug}", False),
        ):
            with self.subTest(branch=branch):
                self.assertEqual(
                    bool(
                        project_discovery_sources(sources, self.component.repo, branch)
                    ),
                    eligible,
                )

    def test_project_sources_share_push_destination_lookup(self) -> None:
        self.enable_branch_discovery()
        other_project = self.create_project(name="Other", slug="other")
        other = self.create_po(project=other_project)
        Component.objects.filter(pk=other.pk).update(
            repo=self.component.repo,
            push=self.component.repo,
            branch="outgoing",
            push_branch="",
        )
        Project.objects.filter(pk=other_project.pk).update(
            branch_discovery_component=other
        )
        candidates = Component.objects.filter(repo=self.component.repo)
        with self.assertNumQueries(2):
            self.assertCountEqual(
                project_discovery_sources(candidates, self.component.repo, "feature"),
                [self.component, other],
            )
        with self.assertNumQueries(2):
            self.assertEqual(
                project_discovery_sources(candidates, self.component.repo, "outgoing"),
                [],
            )

        # The App can push directly to its translated branch without a push URL.
        Component.objects.filter(pk=other.pk).update(
            vcs="github-app", push="", vcs_params={"create_merge_request": False}
        )
        self.assertEqual(
            project_discovery_sources(candidates, self.component.repo, "outgoing"), []
        )


class BranchDiscoverySourceTest(ComponentTestCase):
    def set_source(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(
            branch_discovery_component=self.component
        )

    def test_source_cleared_on_move(self) -> None:
        self.set_source()
        other = self.create_project(name="Other", slug="other")
        component = Component.objects.get(pk=self.component.pk)

        with patch("weblate.trans.branch_discovery.BRANCH_DISCOVERY_VCS", ["git"]):
            component.project = other
            component.save()

        self.project.refresh_from_db()
        self.assertIsNone(self.project.branch_discovery_component)
        change = self.project.change_set.get(
            action=ActionEvents.PROJECT_SETTING_CHANGE,
            target="branch_discovery_component",
        )
        self.assertEqual(change.user, self.user)
        self.assertEqual(change.details["old"], self.component.pk)
        self.assertIsNone(change.details["target"])

    def test_source_eligibility_changes(self) -> None:
        self.set_source()

        with patch("weblate.trans.branch_discovery.BRANCH_DISCOVERY_VCS", ["git"]):
            self.component.clear_stale_branch_discovery()

        self.project.refresh_from_db()
        self.assertEqual(self.project.branch_discovery_component, self.component)

        # Without the eligibility override, the plain Git component is ineligible.
        self.component.clear_stale_branch_discovery()

        self.project.refresh_from_db()
        self.assertIsNone(self.project.branch_discovery_component)
