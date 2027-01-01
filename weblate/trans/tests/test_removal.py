# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import Never
from unittest.mock import patch

from django.db import connection, transaction
from django.db.models.signals import post_delete

from weblate.billing.models import Billing
from weblate.checks.base import TargetCheck
from weblate.checks.models import CHECKS
from weblate.screenshots.models import Screenshot
from weblate.trans.alerts.community import MissingScreenshots
from weblate.trans.alerts.registry import update_alerts
from weblate.trans.models import Alert, Category, Component, Project, Unit
from weblate.trans.removal import (
    RemovalBatch,
    get_current_removal_batch,
    removal_batch_context,
)
from weblate.trans.tasks import (
    category_removal,
    component_removal,
    project_removal,
)
from weblate.trans.tests.test_models import RepoTestCase
from weblate.trans.tests.utils import create_test_billing, create_test_user
from weblate.workspaces.models import Workspace


class RemovalAlertTest(RepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = create_test_user()
        self.project = self.create_project()
        self.category = Category.objects.create(
            project=self.project, name="Removal", slug="removal"
        )
        self.component = self.create_po(project=self.project, category=self.category)
        self.survivor = self.create_po(
            project=self.create_project(name="Survivor", slug="survivor")
        )
        self.linked = self.create_link_existing(
            project=self.survivor.project,
            name="Linked",
        )

    def set_propagation(self, *components: Component) -> None:
        # Propagation defaults on (DEFAULT_TRANSLATION_PROPAGATION), so
        # every fixture component propagates unless disabled. Enable it
        # only on the components a test means to exercise; otherwise
        # fixture components in other projects queue rebuilds of their
        # own, or anchor a boundary the test means to reach another way.
        pks = [component.pk for component in components]
        Component.objects.exclude(pk__in=pks).update(
            allow_translation_propagation=False
        )
        Component.objects.filter(pk__in=pks).update(allow_translation_propagation=True)

    def assert_removal_defers_alerts(self, kind: str) -> None:
        Screenshot.objects.bulk_create(
            [
                Screenshot(
                    name=f"Removal {index}",
                    translation=self.component.source_translation,
                )
                for index in range(3)
            ]
        )
        removed_ids = {self.component.pk, self.linked.pk}
        seen_screenshots = []

        def request_alerts(
            sender: type[Screenshot], instance: Screenshot, **kwargs: object
        ) -> None:
            component = instance.translation.component
            batch = get_current_removal_batch()
            if batch is None:
                self.fail("Removal context missing from screenshot deletion")
            self.assertTrue(removed_ids.issubset(batch.removed_component_ids))
            seen_screenshots.append(instance.pk)
            with self.assertNumQueries(0):
                update_alerts(component, {"MissingScreenshots"})
                component.update_alerts()
                component.add_alert("UpdateFailure", error="Removal test")
                component.delete_alert("UpdateFailure")
                update_alerts(self.survivor, {"MissingScreenshots"})
                update_alerts(self.survivor)
                self.survivor.update_alerts()
                batch.collect_linked_component(self.survivor.pk)

        post_delete.connect(request_alerts, sender=Screenshot)
        try:
            with (
                patch.object(MissingScreenshots, "check_component") as check,
                patch.object(Component, "_update_alerts", autospec=True) as refresh,
                self.captureOnCommitCallbacks(execute=True),
            ):
                if kind == "project":
                    project_removal.run(self.project.pk, self.user.pk, backup=False)
                elif kind == "category":
                    category_removal(self.category.pk, self.user.pk)
                else:
                    component_removal(self.component.pk, self.user.pk)
                connection.check_constraints()
                check.assert_not_called()
                refresh.assert_not_called()
            self.assertEqual(len(seen_screenshots), 3)
            self.assertFalse(Component.objects.filter(pk__in=removed_ids).exists())
            self.assertEqual(
                [call.args[0].pk for call in refresh.call_args_list],
                [self.survivor.pk],
            )
            self.assertIsNot(refresh.call_args.args[0], self.survivor)
            self.assertIsNone(get_current_removal_batch())
        finally:
            post_delete.disconnect(request_alerts, sender=Screenshot)

    def test_removal_backup_preserves_actor(self) -> None:
        with (
            patch("weblate.trans.tasks.create_project_backup") as backup,
            patch("weblate.trans.tasks._remove_project"),
        ):
            project_removal.run(self.project.pk, self.user.pk)
        backup.assert_called_once_with(self.project.pk, self.user.pk)

    def test_project_removal_defers_alerts(self) -> None:
        self.assert_removal_defers_alerts("project")

    def test_category_removal_defers_alerts(self) -> None:
        self.assert_removal_defers_alerts("category")

    def test_component_removal_defers_alerts(self) -> None:
        self.assert_removal_defers_alerts("component")

    def test_removal_logs_commit_and_filesystem_deletion(self) -> None:
        component_id = self.component.pk
        with (
            self.assertLogs("weblate", level="INFO") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component_removal(component_id, self.user.pk)
        output = "\n".join(logs.output)
        self.assertIn("removal started", output)
        self.assertIn("removal directory deleted", output)
        self.assertIn("removal committed", output)
        self.assertIn(str(component_id), output)

    def test_removal_logs_failure_without_commit(self) -> None:
        original_delete = Component.delete

        def fail_after_delete(
            component: Component,
            using: str | None = None,
            keep_parents: bool = False,
        ) -> Never:
            original_delete(component, using=using, keep_parents=keep_parents)
            msg = "Failure after directory deletion"
            raise RuntimeError(msg)

        component_id = self.component.pk
        with (
            self.assertLogs("weblate", level="INFO") as logs,
            patch.object(
                Component, "delete", autospec=True, side_effect=fail_after_delete
            ),
            self.assertRaisesMessage(RuntimeError, "Failure after directory deletion"),
        ):
            component_removal(component_id, self.user.pk)
        self.assertTrue(Component.objects.filter(pk=component_id).exists())
        output = "\n".join(logs.output)
        self.assertIn("removal directory deleted", output)
        self.assertIn("failed before commit", output)
        self.assertNotIn("removal committed", output)

    def test_removal_rollback_discards_alert_refreshes(self) -> None:
        Screenshot.objects.create(
            name="Rollback", translation=self.component.source_translation
        )

        def fail_removal(
            sender: type[Screenshot], instance: Screenshot, **kwargs: object
        ) -> None:
            update_alerts(self.survivor)
            self.survivor.update_alerts()
            msg = "Abort removal"
            raise RuntimeError(msg)

        post_delete.connect(fail_removal, sender=Screenshot)
        try:
            with (
                self.captureOnCommitCallbacks(execute=True) as callbacks,
                self.assertRaisesMessage(RuntimeError, "Abort removal"),
            ):
                project_removal.run(self.project.pk, self.user.pk, backup=False)
            self.assertEqual(callbacks, [])
            self.assertTrue(Component.objects.filter(pk=self.component.pk).exists())
            self.assertIsNone(get_current_removal_batch())
        finally:
            post_delete.disconnect(fail_removal, sender=Screenshot)

    def test_alert_mutations_on_survivors_are_preserved(self) -> None:
        batch = RemovalBatch()
        batch.mark_component(self.component.pk)
        with removal_batch_context(batch):
            self.survivor.add_alert("BillingLimit")
            self.assertTrue(
                self.survivor.alert_set.filter(name="BillingLimit").exists()
            )
            self.survivor.delete_alert("BillingLimit")
            self.assertFalse(
                self.survivor.alert_set.filter(name="BillingLimit").exists()
            )

    def test_billing_alert_refresh_is_deferred_and_reloads_state(self) -> None:
        billing = create_test_billing(self.user, invoice=False)
        billing.plan.limit_projects = 0
        billing.plan.save(update_fields=["limit_projects"])
        billing.add_project(self.project)
        billing.add_project(self.survivor.project)
        batch = RemovalBatch()
        batch.mark_component(self.component.pk)
        with (
            patch.object(
                Billing,
                "update_alerts",
                autospec=True,
                side_effect=Billing.update_alerts,
            ) as refresh,
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            with removal_batch_context(batch), self.assertNumQueries(0):
                billing.update_alerts()
                billing.update_alerts()
            Billing.objects.filter(pk=billing.pk).update(in_limits=False)
            self.assertFalse(Alert.objects.filter(name="BillingLimit").exists())
            transaction.on_commit(batch.flush)
        self.assertEqual(refresh.call_count, 3)
        self.assertIsNot(refresh.call_args.args[0], billing)
        self.assertTrue(self.survivor.alert_set.filter(name="BillingLimit").exists())

    def test_component_removal_queues_one_propagation_rebuild(self) -> None:
        # Independent components with their own repositories: unlike linked
        # components, these genuinely survive removing self.component.
        other = self.create_po(name="Other", project=self.project)
        third = self.create_po(name="Third", project=self.project)
        # self.linked lives in the survivor project and is deleted with
        # self.component, so that boundary loses a member too.
        self.set_propagation(self.component, other, third, self.survivor, self.linked)
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component_removal(self.component.pk, self.user.pk)
        self.assertFalse(
            Component.objects.filter(
                pk__in=[self.component.pk, self.linked.pk]
            ).exists()
        )
        self.assertEqual(
            Component.objects.filter(
                pk__in=[other.pk, third.pk, self.survivor.pk]
            ).count(),
            3,
        )
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk in {other.pk, third.pk, self.survivor.pk}
            ],
            [],
        )
        self.assertEqual(
            sorted(call.args[0] for call in schedule.call_args_list),
            sorted([other.pk, self.survivor.pk]),
        )
        for call in schedule.call_args_list:
            self.assertEqual(call.args[1:], ([], ["inconsistent", "reused"]))
            self.assertEqual(
                call.kwargs, {"batch_mode": True, "refresh_source_checks": True}
            )

    def test_category_removal_queues_one_propagation_rebuild(self) -> None:
        second = self.create_po(
            name="Second", project=self.project, category=self.category
        )
        remaining = self.create_po(name="Remaining", project=self.project)
        self.set_propagation(self.component, second, remaining)
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(self.category.pk, self.user.pk)
        self.assertFalse(
            Component.objects.filter(pk__in=[self.component.pk, second.pk]).exists()
        )
        self.assertTrue(Component.objects.filter(pk=remaining.pk).exists())
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk == remaining.pk
            ],
            [],
        )
        schedule.assert_called_once_with(
            remaining.pk,
            [],
            ["inconsistent", "reused"],
            batch_mode=True,
            refresh_source_checks=True,
        )

    def test_category_removal_with_glossary_refreshes_project_checks(self) -> None:
        # check_glossary depends on the removed glossary terms but is
        # neither propagating nor a batch check, so removing a category
        # holding a glossary must queue a full check run for every
        # survivor in its project, including one with propagation
        # disabled. The linked component deleted with self.component
        # belongs to another project the glossary never served, so its
        # boundary only gets the propagation rebuild, not a full run.
        glossary = self.create_po(
            name="Glossary", project=self.project, category=self.category
        )
        Component.objects.filter(pk=glossary.pk).update(is_glossary=True)
        remaining = self.create_po(name="Remaining", project=self.project)
        disabled = self.create_po(name="Disabled", project=self.project)
        self.set_propagation(self.component, remaining, self.survivor, self.linked)
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(self.category.pk, self.user.pk)
        self.assertFalse(
            Component.objects.filter(
                pk__in=[self.component.pk, glossary.pk, self.linked.pk]
            ).exists()
        )
        self.assertEqual(
            Component.objects.filter(
                pk__in=[remaining.pk, disabled.pk, self.survivor.pk]
            ).count(),
            3,
        )
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk in {remaining.pk, disabled.pk, self.survivor.pk}
            ],
            [remaining.pk, disabled.pk],
        )
        schedule.assert_called_once_with(
            self.survivor.pk,
            [],
            ["inconsistent", "reused"],
            batch_mode=True,
            refresh_source_checks=True,
        )

    def test_glossary_removal_refreshes_project_checks(self) -> None:
        # Removing a glossary on its own leaves the same stale
        # check_glossary warnings behind, even though no propagating
        # component is removed with it.
        glossary = self.create_po(name="Glossary", project=self.project)
        Component.objects.filter(pk=glossary.pk).update(is_glossary=True)
        remaining = self.create_po(name="Remaining", project=self.project)
        self.set_propagation(remaining)
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component_removal(glossary.pk, self.user.pk)
        self.assertFalse(Component.objects.filter(pk=glossary.pk).exists())
        self.assertTrue(Component.objects.filter(pk=remaining.pk).exists())
        schedule.assert_not_called()
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk == remaining.pk
            ],
            [remaining.pk],
        )

    def test_category_glossary_component_name_workspace_scope(self) -> None:
        # Under component_name scope the propagation rebuild is narrowed
        # to the removed component's name, but check_glossary is
        # project-wide: differently named survivors in the glossary's
        # project still need the legacy full refresh, once each even
        # when the category holds two glossaries. The same-name peer in
        # the other workspace project only gets the narrow rebuild, and
        # a differently named peer there gets neither.
        workspace = Workspace.objects.create(
            name="Removal glossary", propagation_scope="component_name"
        )
        Project.objects.filter(
            pk__in=[self.project.pk, self.survivor.project.pk]
        ).update(workspace=workspace)
        for name in ("Glossary", "Terms"):
            glossary = self.create_po(
                name=name, project=self.project, category=self.category
            )
            Component.objects.filter(pk=glossary.pk).update(is_glossary=True)
        remaining = self.create_po(name="Remaining", project=self.project)
        disabled = self.create_po(name="Disabled", project=self.project)
        peer = self.create_po(name="Peer", project=self.survivor.project)
        self.assertNotEqual(remaining.name, self.component.name)
        self.assertEqual(self.survivor.name, self.component.name)
        self.set_propagation(self.component, remaining, self.survivor, peer)
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            category_removal(self.category.pk, self.user.pk)
        self.assertFalse(
            Component.objects.filter(
                pk__in=[self.component.pk, self.linked.pk]
            ).exists()
        )
        self.assertEqual(
            Component.objects.filter(
                pk__in=[remaining.pk, disabled.pk, self.survivor.pk, peer.pk]
            ).count(),
            4,
        )
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk
                in {remaining.pk, disabled.pk, self.survivor.pk, peer.pk}
            ],
            [remaining.pk, disabled.pk],
        )
        schedule.assert_called_once_with(
            self.survivor.pk,
            [],
            ["inconsistent", "reused"],
            batch_mode=True,
            refresh_source_checks=True,
        )

    def test_project_removal_rebuilds_workspace_boundary(self) -> None:
        # A workspace-scoped boundary is shared with the surviving project,
        # so deleting this project must still queue one rebuild for it even
        # though no linked component outside the project is removed. The
        # linked component deliberately does not propagate, so it cannot
        # anchor the rebuild itself.
        workspace = Workspace.objects.create(
            name="Removal propagation", propagation_scope="workspace"
        )
        Project.objects.filter(
            pk__in=[self.project.pk, self.survivor.project.pk]
        ).update(workspace=workspace)
        self.set_propagation(self.component, self.survivor)
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            project_removal.run(self.project.pk, self.user.pk, backup=False)
        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())
        self.assertTrue(Component.objects.filter(pk=self.survivor.pk).exists())
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk == self.survivor.pk
            ],
            [],
        )
        schedule.assert_called_once_with(
            self.survivor.pk,
            [],
            ["inconsistent", "reused"],
            batch_mode=True,
            refresh_source_checks=True,
        )

    def test_component_removal_custom_propagating_check_falls_back(self) -> None:
        class CustomCheck(TargetCheck):
            check_id = "custom_propagated"
            propagates = "target"

            def check_target_unit(
                self, sources: list[str], targets: list[str], unit: Unit
            ) -> bool:
                return False

        other = self.create_po(name="Other", project=self.project)
        third = self.create_po(name="Third", project=self.project)
        self.set_propagation(self.component, other, third)
        custom = CustomCheck()
        with (
            patch.dict(CHECKS.data, {custom.check_id: custom}),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as schedule,
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component_removal(self.component.pk, self.user.pk)
        self.assertEqual(
            Component.objects.filter(pk__in=[other.pk, third.pk]).count(), 2
        )
        schedule.assert_not_called()
        self.assertEqual(
            [
                call.args[0].pk
                for call in update_checks.call_args_list
                if call.args[0].pk in {other.pk, third.pk}
            ],
            [other.pk, third.pk],
        )

    def test_screenshot_deletion_outside_removal_recalculates_alerts(self) -> None:
        screenshot = Screenshot.objects.create(
            name="Standalone", translation=self.component.source_translation
        )
        with patch.object(
            MissingScreenshots, "check_component", return_value=False
        ) as check:
            screenshot.delete()
        check.assert_called_once()
