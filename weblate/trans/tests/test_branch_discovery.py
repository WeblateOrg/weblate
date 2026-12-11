# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test automatic discovery of repository branches."""

from __future__ import annotations

from unittest.mock import patch

from weblate.billing.models import Billing
from weblate.trans.actions import ActionEvents
from weblate.trans.branch_discovery import (
    make_component_names_unique,
    should_discover_branch,
)
from weblate.trans.component_copy import build_component_for_branch
from weblate.trans.defines import COMPONENT_NAME_LENGTH
from weblate.trans.models import Category, Component, ComponentList, Project
from weblate.trans.tasks import discover_component_branch
from weblate.trans.tests.test_views import ComponentTestCase
from weblate.trans.tests.utils import (
    create_test_addon,
    create_test_billing,
    get_test_actor,
)


class BranchDiscoveryTest(ComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        # The test repository is a plain Git one, eligibility is tested separately
        self.enterContext(
            patch("weblate.trans.branch_discovery.BRANCH_DISCOVERY_VCS", ["git"])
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
        discover_component_branch.run(self.component.pk, branch, self.user.pk)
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

        self.assertTrue(self.discover("feature/new-ui"))

        component = self.project.component_set.get(branch="feature/new-ui")
        self.assertEqual(component.name, f"{self.component.name} (feature/new-ui)")
        self.assertEqual(component.slug, f"{self.component.slug}-feature-new-ui")
        self.assertEqual(component.repo, self.component.repo)
        self.assertEqual(component.filemask, self.component.filemask)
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
        candidate = build_component_for_branch(self.component, branch)
        # Occupy the readable slug, then the hashed name, then the first
        # numbered slug. Categories share the component naming namespace.
        for index, field in enumerate(("slug", "name", "slug")):
            Category.objects.create(
                project=self.project,
                name=candidate.name if field == "name" else f"Conflict {index}",
                slug=candidate.slug if field == "slug" else f"conflict-{index}",
            )
            candidate = build_component_for_branch(self.component, branch)
            make_component_names_unique(candidate, self.component)

        self.assertTrue(self.discover(branch))
        component = self.project.component_set.get(branch=branch)
        self.assertEqual(component.name, candidate.name)
        self.assertEqual(component.slug, candidate.slug)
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

        self.assertTrue(should_discover_branch(self.component, "feature/new-ui"))
        # Excluded by the pattern matched from the start
        self.assertFalse(should_discover_branch(self.component, "release/1.0"))
        self.assertTrue(should_discover_branch(self.component, "old-release/1.0"))
        # Existing component
        self.assertFalse(should_discover_branch(self.component, self.component.branch))
        # Branches Weblate pushes to
        self.assertFalse(should_discover_branch(self.component, "translations-out"))
        self.assertFalse(
            should_discover_branch(
                self.component,
                f"weblate-{self.project.slug}-{self.component.slug}",
            )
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
