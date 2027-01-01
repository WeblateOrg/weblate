# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import gc
import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import DatabaseError, close_old_connections, connection, transaction
from django.db.models.deletion import ProtectedError
from django.db.models.signals import post_save, pre_save
from django.template.loader import render_to_string
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from weblate.addons.cleanup import RemoveBlankAddon
from weblate.addons.events import AddonEvent
from weblate.addons.models import Addon, AddonCache
from weblate.api.serializers import UnitSerializer
from weblate.auth.bots import InternalBot
from weblate.auth.models import User, get_anonymous
from weblate.checks.ai import evaluation_fingerprint
from weblate.checks.base import TargetCheck
from weblate.checks.chars import BeginSpaceCheck, EndSpaceCheck
from weblate.checks.consistency import ConsistencyCheck, ReusedCheck
from weblate.checks.format import JavaMessageFormatCheck
from weblate.checks.models import CHECKS, Check
from weblate.checks.tasks import (
    finalize_component_checks,
    schedule_component_check_batch,
    schedule_propagated_checks,
)
from weblate.formats.base import UnitNotFoundError
from weblate.glossary.forms import TermForm
from weblate.glossary.models import iter_glossary_alternatives
from weblate.lang.data import PLURAL_ONE_FEW_OTHER
from weblate.lang.models import Language, Plural
from weblate.machinery.deepl import DeepLTranslation
from weblate.machinery.llm import BaseLLMTranslation
from weblate.machinery.microsoft import MicrosoftCognitiveTranslation
from weblate.machinery.models import MachineryInstallation
from weblate.machinery.types import SourceLanguageChoices
from weblate.machinery.views import handle_machinery
from weblate.machinery.weblatetm import WeblateTranslation
from weblate.memory.models import Memory
from weblate.memory.tasks import (
    get_memory_status,
    get_unit_memory_update,
    import_memory,
)
from weblate.trans.actions import ActionEvents
from weblate.trans.autotranslate import AutoTranslate
from weblate.trans.bulk import bulk_perform
from weblate.trans.change_display import ShowChangeContent, ShowChangeSource
from weblate.trans.formatting import format_unit_source, get_source_changes
from weblate.trans.forms import MergeForm, TranslationForm, WorkflowSettingForm
from weblate.trans.models import (
    Category,
    Change,
    Comment,
    Component,
    PendingUnitChange,
    Project,
    Suggestion,
    Translation,
    Unit,
    WorkflowSetting,
)
from weblate.trans.models.pending import PendingChangeQuerySet
from weblate.trans.models.project import CommitPolicyChoices
from weblate.trans.models.source import (
    DependencyWork,
    ReconciliationEffects,
    reconcile_component_parents,
    reconcile_project_parents,
    request_reconciliation,
    source_operation,
    source_project_gate,
)
from weblate.trans.models.unit import UnitQuerySet
from weblate.trans.tests.test_views import (
    FixtureComponentTestCase,
    ReusableViewTestCase,
    ViewTestCase,
)
from weblate.trans.tests.utils import RepoTestMixin, clear_users_cache
from weblate.trans.util import join_plural
from weblate.trans.views.edit import (
    get_addable_glossaries,
    get_other_units,
    perform_translation,
)
from weblate.utils.change_origin import acting_user_context
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from django import forms
    from django.db.backends.utils import CursorWrapper

    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.machinery.base import SettingsDict, UnitMemoryResultDict
    from weblate.memory.tasks import MemoryUpdatePayload


class SourceLanguageTest(FixtureComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.child = self.get_unit("Hello, world!\n", "cs")
        self.parent = self.get_unit("Hello, world!\n", "de")
        self.grandchild = self.get_unit("Hello, world!\n", "it")

    def configure(
        self, child: Unit | None = None, parent: Unit | None = None
    ) -> WorkflowSetting:
        return WorkflowSetting.objects.create(
            project=self.project,
            language=(child or self.child).translation.language,
            source_language=(parent or self.parent).translation.language,
        )

    def set_target(
        self, unit: Unit, target: str, state: int = STATE_TRANSLATED
    ) -> None:
        unit.refresh_from_db()
        unit.target = target
        unit.state = unit.original_state = state
        unit.save()

    def test_last_content_author_selection(self) -> None:
        author = User.objects.create(username="content-author")
        timestamp = timezone.now()
        Change.objects.create(
            unit=self.child,
            user=self.user,
            author=self.user,
            action=ActionEvents.CHANGE,
            timestamp=timestamp,
        )
        latest = Change.objects.create(
            unit=self.child,
            user=self.user,
            author=author,
            action=ActionEvents.CHANGE,
            timestamp=timestamp,
        )
        Change.objects.create(
            unit=self.child,
            user=self.user,
            author=self.user,
            action=ActionEvents.COMMENT,
        )
        selected = Unit.objects.with_last_content_author().get(pk=self.child.pk)
        self.assertEqual(selected.last_content_author_id, author.pk)
        self.assertEqual(selected.get_last_content_change(), (author, latest.timestamp))
        # A missing latest author is anonymous, rather than an older known author.
        Change.objects.filter(pk=latest.pk).update(author=None)
        selected = Unit.objects.with_last_content_author().get(pk=self.child.pk)
        self.assertIsNone(selected.last_content_author_id)
        self.assertEqual(selected.get_last_content_change()[0], get_anonymous())

    def test_last_content_author_selection_without_history(self) -> None:
        self.child.change_set.all().delete()
        selected = Unit.objects.with_last_content_author().get(pk=self.child.pk)
        self.assertIsNone(selected.last_content_author_id)
        self.assertEqual(selected.get_last_content_change()[0], get_anonymous())

    def test_pending_change_accepts_author_id_without_lookup(self) -> None:
        author = User.objects.create(username="content-author")
        unit = Unit.objects.prefetch().prefetch_source().get(pk=self.child.pk)
        with self.assertNumQueries(0):
            pending = PendingUnitChange.store_unit_change(
                unit,
                author_id=author.pk,
                user=self.user,
                store_disk_state=False,
                save=False,
            )
        self.assertEqual(pending.author_id, author.pk)
        self.assertEqual(pending.metadata["actor_id"], self.user.pk)
        pending = PendingUnitChange.store_unit_change(
            unit,
            author=self.user,
            author_id=author.pk,
            store_disk_state=False,
            save=False,
        )
        self.assertEqual(pending.author_id, self.user.pk)

    def test_workflow_credits_initiator_instead_of_content_authors(self) -> None:
        author = User.objects.create(username="content-author")
        self.set_target(self.parent, "German source")
        self.set_target(self.child, "Existing translation")
        self.set_target(self.grandchild, "Translation without history")
        Change.objects.create(
            unit=self.child, user=self.user, author=author, action=ActionEvents.CHANGE
        )
        self.grandchild.change_set.all().delete()
        with patch.object(
            Unit,
            "get_last_content_change",
            side_effect=AssertionError("Per-unit author lookup"),
        ):
            self.configure()
            self.configure(self.grandchild, self.parent)
        for unit in (self.child, self.grandchild):
            pending = unit.pending_changes.order_by("-timestamp", "-pk").first()
            assert pending is not None
            self.assertEqual(pending.author_id, self.user.pk)
            self.assertEqual(pending.get_actor(), self.user)

    def test_reconciliation_with_explicit_author_does_not_select_authors(self) -> None:
        self.set_target(self.parent, "German source")
        self.configure()
        with patch(
            "weblate.trans.models.unit.UnitQuerySet.with_last_content_author",
            side_effect=AssertionError("Unneeded author query"),
        ):
            self.parent.translate(
                self.user, "Changed German source", STATE_TRANSLATED, propagate=False
            )

    def test_workflow_author_selection_is_bounded(self) -> None:
        # Isolate author selection from the historical-content quality check.
        with (
            patch.object(CHECKS["translated"], "check_component", return_value=[]),
            CaptureQueriesContext(connection) as queries,
        ):
            self.configure()
        author_queries = [
            query["sql"]
            for query in queries
            if query["sql"].startswith("SELECT")
            and 'FROM "trans_change"' in query["sql"]
        ]
        self.assertEqual(len(author_queries), 0, author_queries)
        self.assertGreater(self.child.translation.unit_set.count(), 1)

    def test_workflow_pending_changes_are_batched(self) -> None:
        count = 501 - self.child.translation.unit_set.count()
        sources = Unit.objects.bulk_create(
            [
                Unit(
                    translation=self.component.source_translation,
                    id_hash=1000000 + index,
                    position=100 + index,
                    source=f"Batch source {index}",
                    target=f"Batch source {index}",
                    state=STATE_READONLY,
                    original_state=STATE_TRANSLATED,
                )
                for index in range(count)
            ]
        )
        for unit in sources:
            unit.source_unit = unit
        Unit.objects.bulk_update(sources, ["source_unit"])
        Unit.objects.bulk_create(
            [
                Unit(
                    translation=translation,
                    source_unit=unit,
                    id_hash=unit.id_hash,
                    position=unit.position,
                    source=unit.source,
                    target="Parent"
                    if translation == self.parent.translation
                    else "Child",
                    state=STATE_TRANSLATED,
                    original_state=STATE_TRANSLATED,
                )
                for unit in sources
                for translation in (self.parent.translation, self.child.translation)
            ]
        )
        self.child.translation.unit_set.update(
            target="Child", state=STATE_TRANSLATED, original_state=STATE_TRANSLATED
        )
        expected = self.child.translation.unit_set.count()
        before = dict(self.child.translation.unit_set.values_list("pk", "details"))
        bulk_create = PendingChangeQuerySet.bulk_create
        batches: list[int] = []

        def insert_or_fail(
            queryset: PendingChangeQuerySet,
            objs: list[PendingUnitChange],
            *,
            batch_size: int | None = None,
        ) -> list[PendingUnitChange]:
            batches.append(len(objs))
            if len(batches) == 2:
                self.assertEqual(PendingUnitChange.objects.count(), 500)
                msg = "Pending insert failed"
                raise ValueError(msg)
            return bulk_create(queryset, objs, batch_size=batch_size)

        with (
            patch.object(
                PendingChangeQuerySet,
                "bulk_create",
                autospec=True,
                side_effect=insert_or_fail,
            ),
            patch.object(ReconciliationEffects, "flush") as flush,
            self.assertRaisesMessage(ValueError, "Pending insert failed"),
        ):
            self.configure()
        self.assertEqual(batches, [500, 1])
        flush.assert_not_called()
        self.assertFalse(self.project.workflowsetting_set.exists())
        self.assertEqual(PendingUnitChange.objects.count(), 0)
        self.assertEqual(
            dict(self.child.translation.unit_set.values_list("pk", "details")),
            before,
        )
        self.assertFalse(
            self.child.translation.unit_set.filter(
                translation_parent__isnull=False
            ).exists()
        )

        update_units = UnitQuerySet.bulk_update_source_units

        def fail_partial_batch(queryset: UnitQuerySet, units: list[Unit]) -> None:
            if len(units) < 500:
                self.assertEqual(
                    self.child.translation.unit_set.filter(
                        translation_parent__isnull=False
                    ).count(),
                    500,
                )
                msg = "Unit update failed"
                raise DatabaseError(msg)
            update_units(queryset, units)

        with (
            patch.object(
                UnitQuerySet,
                "bulk_update_source_units",
                autospec=True,
                side_effect=fail_partial_batch,
            ),
            self.assertRaisesMessage(DatabaseError, "Unit update failed"),
        ):
            self.configure()
        self.assertFalse(self.project.workflowsetting_set.exists())
        self.assertEqual(PendingUnitChange.objects.count(), 0)
        self.assertEqual(
            dict(self.child.translation.unit_set.values_list("pk", "details")), before
        )

        def check_pending_before_effects(
            effects: ReconciliationEffects, *, using: str
        ) -> None:
            self.assertEqual(
                PendingUnitChange.objects.using(using)
                .filter(unit__translation=self.child.translation)
                .count(),
                expected,
            )

        with (
            patch.object(ReconciliationEffects, "flush", check_pending_before_effects),
            CaptureQueriesContext(connection) as queries,
        ):
            self.configure()
        inserts = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('INSERT INTO "trans_pendingunitchange"')
        ]
        self.assertEqual(len(inserts), 2)
        updates = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('UPDATE "trans_unit"')
        ]
        self.assertEqual(len(updates), 2)
        self.assertEqual(
            self.child.translation.unit_set.filter(
                details__has_key="disk_state"
            ).count(),
            expected,
        )

    def test_disk_state_can_be_prepared_without_saving(self) -> None:
        unit = self.child
        unit.details["tbx_terms"] = {"old": "term"}
        unit.store_old_unit(unit)
        saved_parent_values = unit._saved_parent_values  # ruff: ignore[private-member-access]
        expected = unit.get_disk_state(
            target=unit.target,
            state=unit.state,
            explanation=unit.explanation,
            automatically_translated=unit.automatically_translated,
            tbx_terms=unit.details["tbx_terms"],
        )
        unit.target = "Unsaved target"
        unit.state = STATE_NEEDS_REWRITING
        unit.explanation = "Unsaved explanation"
        with self.assertNumQueries(0):
            unit.store_disk_state(save=False)
        self.assertEqual(unit.details["disk_state"], expected)
        self.assertEqual(unit._saved_parent_values, saved_parent_values)  # ruff: ignore[private-member-access]
        unit.store_old_unit(unit)
        with self.assertNumQueries(0):
            unit.store_disk_state(save=False)
        self.assertEqual(unit.details["disk_state"], expected)
        unit.refresh_from_db()
        self.assertNotIn("disk_state", unit.details)

    def test_disk_state_saves_by_default_without_accepting_pending_content(
        self,
    ) -> None:
        unit = self.child
        old_target = unit.target
        old_state = unit.state
        saved_parent_values = unit._saved_parent_values  # ruff: ignore[private-member-access]
        unit.target = "Unsaved target"
        unit.state = STATE_NEEDS_REWRITING
        with CaptureQueriesContext(connection) as queries:
            unit.store_disk_state()
        updates = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('UPDATE "trans_unit"')
        ]
        self.assertEqual(len(updates), 1)
        self.assertEqual(unit._saved_parent_values, saved_parent_values)  # ruff: ignore[private-member-access]
        unit.refresh_from_db()
        self.assertEqual(unit.target, old_target)
        self.assertEqual(unit.state, old_state)
        self.assertEqual(unit.details["disk_state"]["target"], old_target)
        self.assertEqual(unit.details["disk_state"]["state"], old_state)

    def test_workflow_saves_disk_state_with_the_unit(self) -> None:
        self.set_target(self.parent, "German source")
        self.child.translation.unit_set.update(
            target="Child", state=STATE_TRANSLATED, original_state=STATE_TRANSLATED
        )
        before = {
            unit.pk: (unit.target, unit.state)
            for unit in self.child.translation.unit_set.all()
        }
        saved: list[int] = []

        def observe_save(
            sender: type[Unit], instance: Unit, created: bool, **kwargs: object
        ) -> None:
            if instance.translation_id != self.child.translation_id:
                return
            self.assertFalse(created)
            snapshot = instance.details["disk_state"]
            self.assertEqual(
                (snapshot["target"], snapshot["state"]), before[instance.pk]
            )
            self.assertEqual(
                Unit.objects.get(pk=instance.pk).details["disk_state"], snapshot
            )
            self.assertEqual(instance._saved_parent_values[:2], before[instance.pk])  # ruff: ignore[private-member-access]
            self.assertEqual(
                self.child.translation.unit_set.filter(
                    translation_parent__isnull=False
                ).count(),
                len(before),
            )
            saved.append(instance.pk)

        post_save.connect(observe_save, sender=Unit)
        self.addCleanup(post_save.disconnect, observe_save, sender=Unit)
        with (
            patch.object(Unit, "_run_checks_unlocked"),
            CaptureQueriesContext(connection) as queries,
        ):
            self.configure()
        updates = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('UPDATE "trans_unit"')
        ]
        self.assertEqual(len(updates), 1)
        self.assertCountEqual(saved, before)

    def test_workflow_pre_save_listener_retains_individual_saves(self) -> None:
        seen: list[int] = []

        def before_save(sender: type[Unit], instance: Unit, **kwargs: object) -> None:
            self.assertEqual(
                self.child.translation.unit_set.filter(
                    translation_parent__isnull=False
                ).count(),
                len(seen),
            )
            seen.append(instance.pk)

        pre_save.connect(before_save, sender=Unit)
        self.addCleanup(pre_save.disconnect, before_save, sender=Unit)
        with patch.object(
            UnitQuerySet,
            "bulk_update_source_units",
            side_effect=AssertionError("Unexpected bulk save"),
        ):
            self.configure()
        self.assertEqual(len(seen), self.child.translation.unit_set.count())

    def test_workflow_unit_save_addon_retains_individual_saves(self) -> None:
        addon = Addon(component=self.component, name="test.unit-save")
        get_event = AddonCache.get_event
        seen: list[int] = []

        def events(addon_cache: AddonCache, event: int) -> list[Addon]:
            if event == AddonEvent.EVENT_UNIT_POST_SAVE:
                return [addon]
            return get_event(addon_cache, event)

        def observe_addon(event: int, method: str, args: tuple, unit: Unit) -> None:
            self.assertEqual(event, AddonEvent.EVENT_UNIT_POST_SAVE)
            self.assertEqual(
                self.child.translation.unit_set.filter(
                    translation_parent__isnull=False
                ).count(),
                len(seen) + 1,
            )
            seen.append(unit.pk)

        with (
            patch.object(AddonCache, "get_event", autospec=True, side_effect=events),
            patch(
                "weblate.addons.models.handle_unit_addon_event",
                side_effect=observe_addon,
            ),
            patch.object(
                UnitQuerySet,
                "bulk_update_source_units",
                side_effect=AssertionError("Unexpected bulk save"),
            ),
        ):
            self.configure()
        self.assertEqual(len(seen), self.child.translation.unit_set.count())

    def test_workflow_flushes_parent_depth_before_preparing_children(self) -> None:
        self.set_target(self.parent, "Parent")
        self.set_target(self.child, "Child")
        save_unit = ReconciliationEffects.save_unit
        seen: list[int] = []

        def observe_child(effects: ReconciliationEffects, unit: Unit) -> None:
            if unit.translation_id == self.grandchild.translation_id:
                parent = unit.translation_parent
                assert parent is not None
                self.assertEqual(Unit.objects.get(pk=parent.pk).state, parent.state)
                self.assertTrue(unit.translation_parent_blocked)
                seen.append(unit.pk)
            save_unit(effects, unit)

        with (
            patch.object(ReconciliationEffects, "save_unit", observe_child),
            source_project_gate([self.project.pk], exclusive=True),
            source_operation(self.component),
        ):
            self.configure()
            self.configure(self.grandchild, self.child)
        self.assertEqual(len(seen), self.grandchild.translation.unit_set.count())

    def test_workflow_pending_batch_preserves_existing_disk_state_and_identity(
        self,
    ) -> None:
        self.set_target(self.parent, "German source")
        self.set_target(self.child, "Pending translation")
        self.child.details["disk_state"] = {
            "target": "Original disk target",
            "state": STATE_TRANSLATED,
            "explanation": "Original explanation",
            "automatically_translated": False,
        }
        self.child.details["disk_identity"] = True
        self.child.explanation = "Pending explanation"
        self.child.automatically_translated = True
        self.child.save(only_save=True)
        expected = self.child.details["disk_state"].copy()
        self.configure()
        self.child.refresh_from_db()
        pending = self.child.pending_changes.latest("pk")
        self.assertEqual(self.child.details["disk_state"], expected)
        self.assertEqual(pending.target, self.child.target)
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(pending.state, STATE_NEEDS_REWRITING)
        self.assertEqual(pending.explanation, self.child.explanation)
        self.assertTrue(pending.automatically_translated)
        self.assertEqual(pending.get_actor(), self.user)
        self.assertEqual(
            pending.metadata["identity"],
            {"source": self.child.source, "context": self.child.context},
        )

    def test_regular_operations_use_one_gate_with_cold_instances(self) -> None:
        unit = Unit.objects.prefetch().get(pk=self.child.pk)
        with CaptureQueriesContext(connection) as queries:
            unit.save(same_content=True, run_checks=False, sync_terminology=False)
        data_queries = [
            query["sql"]
            for query in queries
            if not query["sql"].startswith(("SAVEPOINT", "RELEASE", "BEGIN", "COMMIT"))
        ]
        self.assertEqual(len(data_queries), 3, data_queries)
        self.assertEqual(
            sum("weblate_source_workflow_gate" in sql for sql in data_queries), 1
        )
        self.assertFalse(any('"trans_workflowsetting"' in sql for sql in data_queries))
        self.assertNotIn("translation_parent", unit.details)

    def test_source_operation_coalesces_parent_edits(self) -> None:
        self.set_target(self.parent, "Original")
        self.configure()
        self.set_target(self.child, "Child")
        changes = self.child.change_set.filter(
            action=ActionEvents.SOURCE_CHANGE
        ).count()
        with source_operation(self.component):
            self.set_target(self.parent, "Intermediate")
            self.set_target(self.parent, "Final")
        self.child.refresh_from_db()
        self.assertEqual(
            self.child.details["translation_parent"]["applied"]["text"], "Final"
        )
        self.assertEqual(
            self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).count(),
            changes + 1,
        )
        self.assertFalse(self.child.change_set.filter(target="Intermediate").exists())

    def test_configuration_batches_change_notifications(self) -> None:
        with patch(
            "weblate.accounts.notifications.dispatch_changes_notifications"
        ) as notify:
            self.configure()
        batches = [
            changes
            for call in notify.call_args_list
            if (changes := list(call.args[0]))
            and changes[0].action == ActionEvents.SOURCE_CHANGE
        ]
        self.assertEqual(len(batches), 1)
        self.assertGreater(len(batches[0]), 1)
        self.assertTrue(all(change.pk is not None for change in batches[0]))

    def test_workflow_reconciles_only_affected_languages(self) -> None:
        from weblate.trans.models.source import update_parent  # ruff: ignore[import-outside-top-level]

        with patch(
            "weblate.trans.models.source.update_parent", wraps=update_parent
        ) as update:
            workflow = self.configure()
        self.assertEqual(
            {call.args[0].translation_id for call in update.call_args_list},
            {self.child.translation_id},
        )
        self.child.refresh_from_db()
        self.assertEqual(self.child.translation_parent_id, self.parent.pk)
        update.reset_mock()
        with patch("weblate.trans.models.source.update_parent", update):
            workflow.restrict_direct_editing = True
            workflow.save()
        update.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batches_peer_checks_after_commit(self) -> None:
        self.set_target(self.parent, "Parent")
        self.set_target(self.child, "Child ")
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
            patch(
                "weblate.trans.models.source.previous_source_peers",
                side_effect=AssertionError("Per-unit peer search"),
            ),
            patch(
                "weblate.trans.models.unit.UnitQuerySet.same",
                side_effect=AssertionError("Per-unit consistency search"),
            ),
            patch(
                "weblate.checks.tasks.schedule_propagated_checks",
                side_effect=AssertionError("Duplicate propagated check job"),
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.configure()
                publish.assert_not_called()
                self.child.refresh_from_db()
                self.assertEqual(self.child.translation_parent_id, self.parent.pk)
                self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
                self.assertTrue(
                    Check.objects.filter(unit=self.child, name="end_space").exists()
                )
            publish.assert_called_once()
            component, _sources, checks = publish.call_args.args
            self.assertEqual(component, self.component.pk)
            self.assertIn("inconsistent", checks)
            self.assertIn("reused", checks)
            self.assertTrue(publish.call_args.kwargs["batch_mode"])

    def test_workflow_batches_do_not_change_ordinary_parent_edits(self) -> None:
        self.set_target(self.parent, "Parent")
        self.configure()
        with patch("weblate.checks.tasks.schedule_component_check_batch") as batch:
            self.set_target(self.parent, "Changed parent")
        batch.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_coalesces_project_check_batches(self) -> None:
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            other = self.create_po(name="Other", project=self.project)
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.configure()
        self.assertEqual(
            {call.args[0] for call in publish.call_args_list},
            {self.component.pk, other.pk},
        )
        for check in ("inconsistent", "reused"):
            self.assertEqual(
                sum(check in call.args[2] for call in publish.call_args_list), 1
            )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_rollback_discards_check_batches(self) -> None:
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaisesMessage(ValueError, "Discarded"),
            source_project_gate([self.project.pk], exclusive=True),
        ):
            self.configure()
            msg = "Discarded"
            raise ValueError(msg)
        publish.assert_not_called()
        self.assertFalse(self.project.workflowsetting_set.exists())

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batch_repairs_old_workspace_peers(self) -> None:
        workspace = Workspace.objects.create(
            name="Source checks", propagation_scope="workspace"
        )
        Project.objects.filter(pk=self.project.pk).update(workspace=workspace)
        self.project.workspace = workspace
        project = RepoTestMixin.create_project(
            self, name="Other", slug="other", workspace=workspace
        )
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            component = self.create_po(project=project)
        peer = component.translation_set.get(
            language=self.child.translation.language
        ).unit_set.get(id_hash=self.child.id_hash)
        Check.objects.bulk_create(
            [Check(unit=peer, name="inconsistent"), Check(unit=peer, name="reused")]
        )
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.configure()
            self.assertTrue(
                Check.objects.filter(
                    unit=peer, name__in=("inconsistent", "reused")
                ).exists()
            )
            for call in publish.call_args_list:
                finalize_component_checks(*call.args, **call.kwargs)
            self.assertFalse(
                Check.objects.filter(
                    unit=peer, name__in=("inconsistent", "reused")
                ).exists()
            )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batch_creates_failures_and_preserves_dismissals_on_retry(
        self,
    ) -> None:
        workspace = Workspace.objects.create(
            name="Source checks", propagation_scope="workspace"
        )
        Project.objects.filter(pk=self.project.pk).update(workspace=workspace)
        self.project.workspace = workspace
        project = RepoTestMixin.create_project(
            self, name="Other", slug="other", workspace=workspace
        )
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            component = self.create_po(project=project)
        peer = component.translation_set.get(
            language=self.child.translation.language
        ).unit_set.get(id_hash=self.child.id_hash)
        parent = component.translation_set.get(
            language=self.parent.translation.language
        ).unit_set.get(id_hash=self.parent.id_hash)
        self.set_target(self.parent, "Shared German source")
        self.set_target(parent, "Shared German source")
        self.set_target(self.child, "First target")
        WorkflowSetting.objects.create(
            project=project,
            language=peer.translation.language,
            source_language=parent.translation.language,
        )
        self.set_target(peer, "Second target")
        dismissed, _ = Check.objects.update_or_create(
            unit=peer, name="inconsistent", defaults={"dismissed": True}
        )
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.configure()
            for _attempt in range(2):
                for call in publish.call_args_list:
                    finalize_component_checks(*call.args, **call.kwargs)
                self.assertTrue(
                    Check.objects.filter(
                        unit=self.child, name="inconsistent", dismissed=False
                    ).exists()
                )
                dismissed.refresh_from_db()
                self.assertTrue(dismissed.dismissed)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batch_refreshes_derived_source_warnings(self) -> None:
        canonical = self.child.source_unit
        Check.objects.bulk_create(
            [
                Check(unit=self.child, name="inconsistent"),
                Check(unit=self.grandchild, name="inconsistent"),
                Check(unit=canonical, name="multiple_failures"),
            ]
        )
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.configure()
            self.assertTrue(
                Check.objects.filter(unit=canonical, name="multiple_failures").exists()
            )
            for call in publish.call_args_list:
                finalize_component_checks(*call.args, **call.kwargs)
            self.assertFalse(
                Check.objects.filter(unit=canonical, name="multiple_failures").exists()
            )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batches_use_latest_workflow(self) -> None:
        self.set_target(self.parent, "Parent")
        self.set_target(self.grandchild, "Latest source")
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ),
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                workflow = self.configure()
                workflow.source_language = self.grandchild.translation.language
                workflow.save()
            for call in publish.call_args_list:
                finalize_component_checks(*call.args, **call.kwargs)
            self.child.refresh_from_db()
            self.assertEqual(self.child.translation_parent_id, self.grandchild.pk)
            self.assertEqual(self.child.effective_source, "Latest source")

    def test_check_batch_ignores_deleted_component_and_disabled_check(self) -> None:
        finalize_component_checks(-1, [], ["inconsistent"], batch_mode=True)
        with patch("weblate.checks.tasks._run_component_checks") as run:
            finalize_component_checks(
                self.component.pk, [], ["disabled-custom-check"], batch_mode=True
            )
        run.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batch_propagation_scopes(self) -> None:
        workspace = Workspace.objects.create(name="Check scopes")
        Project.objects.filter(pk=self.project.pk).update(workspace=workspace)
        project = RepoTestMixin.create_project(
            self, name="Other", slug="other", workspace=workspace
        )
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            same_name = self.create_po(project=project)
            other_name = self.create_po(project=project, name="Other")
        for scope, expected in (
            ("project", 2),
            ("workspace", 1),
            ("component_name", 2),
        ):
            with self.subTest(scope=scope):
                Workspace.objects.filter(pk=workspace.pk).update(
                    propagation_scope=scope
                )
                with (
                    patch(
                        "weblate.checks.tasks.finalize_component_checks.delay"
                    ) as publish,
                    self.captureOnCommitCallbacks(execute=True),
                    source_project_gate([self.project.pk, project.pk], exclusive=True),
                ):
                    for component in (self.component, same_name, other_name):
                        schedule_component_check_batch(
                            component,
                            set(),
                            {"inconsistent", "translated"},
                            using="default",
                        )
                self.assertEqual(
                    sum(
                        "inconsistent" in call.args[2]
                        for call in publish.call_args_list
                    ),
                    expected,
                )
                self.assertEqual(
                    sum(
                        "translated" in call.args[2] for call in publish.call_args_list
                    ),
                    3,
                )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batch_nested_rollback_keeps_successful_sibling(self) -> None:
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            other = self.create_po(project=self.project, name="Other")
        with (
            patch("weblate.checks.tasks.finalize_component_checks.delay") as publish,
            self.captureOnCommitCallbacks(execute=True),
            source_project_gate([self.project.pk], exclusive=True),
        ):
            schedule_component_check_batch(
                self.component, set(), {"translated"}, using="default"
            )
            with (
                self.assertRaisesMessage(ValueError, "Discarded"),
                source_project_gate([self.project.pk], exclusive=True),
            ):
                schedule_component_check_batch(
                    other, set(), {"inconsistent"}, using="default"
                )
                msg = "Discarded"
                raise ValueError(msg)
        publish.assert_called_once_with(
            self.component.pk,
            [],
            ["translated"],
            batch_mode=True,
            refresh_source_checks=True,
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_workflow_batch_retains_actor_after_scope_exits(self) -> None:
        with (
            patch(
                "celery.app.task.Task.apply_async",
                return_value=SimpleNamespace(id="batch-test"),
            ) as publish,
            acting_user_context(None),
            self.captureOnCommitCallbacks(execute=True),
            acting_user_context(self.user),
        ):
            self.configure()
        self.assertTrue(publish.called)
        self.assertTrue(
            all(
                call.kwargs["headers"]["weblate_acting_user_id"] == self.user.pk
                for call in publish.call_args_list
            )
        )

    def test_workflow_does_not_load_unrelated_units(self) -> None:
        with patch.object(Unit, "from_db", wraps=Unit.from_db) as load:
            self.configure()
        loaded_translations = {
            call.args[2][call.args[1].index("translation_id")]
            for call in load.call_args_list
            if "translation_id" in call.args[1]
        }
        self.assertIn(self.child.translation_id, loaded_translations)
        self.assertIn(self.parent.translation_id, loaded_translations)
        self.assertNotIn(self.grandchild.translation_id, loaded_translations)

    def test_workflow_reconciliation_skips_unaffected_components(self) -> None:
        from weblate.trans.models.source import _reconcile  # ruff: ignore[import-outside-top-level]

        other = self.create_po(name="Other", project=self.project)
        other.translation_set.get(language=self.child.translation.language).delete()
        with patch(
            "weblate.trans.models.source._reconcile", wraps=_reconcile
        ) as reconcile:
            self.configure()
        self.assertEqual(
            [call.args[0].pk for call in reconcile.call_args_list], [self.component.pk]
        )

    def test_workflow_language_change_reconciles_old_and_new_languages(self) -> None:
        workflow = self.configure()
        workflow.language = self.grandchild.translation.language
        workflow.save()
        self.child.refresh_from_db()
        self.grandchild.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertNotIn("translation_parent", self.child.details)
        self.assertEqual(self.grandchild.translation_parent_id, self.parent.pk)

    def test_workflow_project_move_reconciles_both_projects(self) -> None:
        project = RepoTestMixin.create_project(self, name="Other", slug="other")
        component = self.create_po(project=project)
        child = component.translation_set.get(
            language=self.child.translation.language
        ).unit_set.get(id_hash=self.child.id_hash)
        workflow = self.configure()
        workflow.project = project
        workflow.save()
        self.child.refresh_from_db()
        child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertNotIn("translation_parent", self.child.details)
        assert child.translation_parent is not None
        self.assertEqual(
            child.translation_parent.translation.language_id,
            self.parent.translation.language_id,
        )

    def test_workflow_removal_reconciles_dependants(self) -> None:
        self.set_target(self.parent, "Parent")
        self.set_target(self.child, "Child")
        workflow = self.configure()
        self.configure(self.grandchild, self.child)
        self.grandchild.refresh_from_db()
        self.assertTrue(self.grandchild.translation_parent_blocked)
        self.set_target(self.child, "Child")
        self.grandchild.refresh_from_db()
        self.assertFalse(self.grandchild.translation_parent_blocked)
        workflow.delete()
        self.child.refresh_from_db()
        self.grandchild.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        self.assertTrue(self.grandchild.translation_parent_blocked)

    def test_targeted_reconciliation_merges_and_rolls_back(self) -> None:
        from weblate.trans.models.source import _reconcile  # ruff: ignore[import-outside-top-level]

        czech = self.child.translation.language_id
        italian = self.grandchild.translation.language_id
        with (
            patch(
                "weblate.trans.models.source._reconcile", wraps=_reconcile
            ) as reconcile,
            source_operation(self.component),
        ):
            reconcile_component_parents(self.component, language_ids={czech})
            with (
                self.assertRaisesMessage(ValueError, "Discarded"),
                source_operation(self.component),
            ):
                reconcile_component_parents(self.component, language_ids={italian})
                msg = "Discarded"
                raise ValueError(msg)
            reconcile_component_parents(self.component, language_ids={czech})
        reconcile.assert_called_once()
        self.assertEqual(reconcile.call_args.args[1].languages, {czech})
        self.assertFalse(reconcile.call_args.args[1].full)

    def test_previous_source_peer_groups_are_deduplicated(self) -> None:
        effects = ReconciliationEffects()
        other = self.child.translation.unit_set.exclude(pk=self.child.pk).get(
            source="Thank you for using Weblate."
        )
        other.context = self.child.context
        other.target = self.child.target
        language = self.component.source_language.pk
        effects.add_peers(self.child, "Previous", language)
        effects.add_peers(other, "Previous", language)
        with patch(
            "weblate.trans.models.source.previous_source_peers",
            return_value=Unit.objects.none(),
        ) as peers:
            effects.flush(using="default")
        peers.assert_called_once_with(self.child, "Previous", language)
        self.assertEqual(next(iter(effects.peer_groups.values())).excluded, set())

    def test_reconciliation_checks_each_unit_once(self) -> None:
        effects = ReconciliationEffects(units={self.child.pk: self.child})
        effects.add_peers(
            self.child, self.child.source, self.component.source_language.pk
        )
        with (
            patch(
                "weblate.trans.models.source.previous_source_peers",
                return_value=Unit.objects.filter(
                    pk__in=[self.child.pk, self.parent.pk]
                ),
            ),
            patch.object(Unit, "run_checks", autospec=True) as checks,
        ):
            # A different initiating unit permits this unit in the peer union.
            next(iter(effects.peer_groups.values())).excluded.clear()
            effects.flush(using="default")
        self.assertEqual(
            {call.args[0].pk for call in checks.call_args_list},
            {self.child.pk, self.parent.pk},
        )
        self.assertEqual(checks.call_count, 2)
        self.assertFalse(checks.call_args_list[0].kwargs["skip_propagate"])
        self.assertTrue(checks.call_args_list[1].kwargs["skip_propagate"])

    def test_configuration_batches_memory_after_commit(self) -> None:
        other = self.child.translation.unit_set.get(
            source="Thank you for using Weblate."
        )
        parent = self.parent.translation.unit_set.get(id_hash=other.id_hash)
        self.set_target(self.parent, "Parent")
        self.set_target(parent, "Other parent")
        self.set_target(self.child, "Child")
        self.set_target(other, "Other child")
        with (
            patch("weblate.memory.tasks.MEMORY_UPDATE_BATCH_SIZE", 1),
            patch("weblate.memory.tasks.update_memory_bulk.delay") as bulk,
            patch("weblate.trans.models.unit.schedule_memory_update") as single,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.configure()
            bulk.assert_not_called()
            single.assert_not_called()
        payloads = [payload for call in bulk.call_args_list for payload in call.args[0]]
        self.assertEqual(
            {payload["target"] for payload in payloads}, {"Child", "Other child"}
        )
        self.assertTrue(all(len(call.args[0]) == 1 for call in bulk.call_args_list))
        self.assertTrue(
            all(
                payload["source_language_id"] == self.parent.translation.language_id
                and payload["unit_state"] == STATE_NEEDS_REWRITING
                for payload in payloads
            )
        )

    def test_configuration_rollback_discards_memory_and_checks(self) -> None:
        self.set_target(self.parent, "Parent")
        self.set_target(self.child, "Child")
        with (
            patch("weblate.memory.tasks.update_memory_bulk.delay") as memory,
            patch("weblate.checks.tasks.refresh_propagated_checks.delay") as checks,
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaisesMessage(ValueError, "Discarded"),
            transaction.atomic(),
        ):
            self.configure()
            msg = "Discarded"
            raise ValueError(msg)
        memory.assert_not_called()
        checks.assert_not_called()
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.state, STATE_TRANSLATED)

    def test_reconciliation_is_idempotent(self) -> None:
        self.set_target(self.parent, "Parent")
        self.configure()
        self.set_target(self.child, "Child")
        with CaptureQueriesContext(connection) as queries:
            reconcile_component_parents(self.component)
            reconcile_component_parents(self.component)
        writes = [
            query["sql"]
            for query in queries
            if query["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
        ]
        self.assertEqual(writes, [])

    def test_repeated_parent_changes_preserve_original_source(self) -> None:
        self.set_target(self.parent, "Original")
        self.configure()
        self.set_target(self.child, "Child")
        self.set_target(self.parent, "Second")
        self.set_target(self.parent, "Third")
        self.child.refresh_from_db()
        metadata = self.child.details["translation_parent"]
        self.assertEqual(metadata["previous"]["text"], "Original")
        self.assertEqual(metadata["applied"]["text"], "Third")
        self.set_target(self.parent, "Original")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_TRANSLATED)
        self.assertNotIn("previous", self.child.details["translation_parent"])
        self.assertEqual(
            self.child.details["translation_parent"]["applied"]["text"], "Original"
        )

    def test_fuzzy_parent_history_preserves_review_state(self) -> None:
        self.set_target(self.parent, "Original")
        self.configure()
        for state in FUZZY_STATES:
            for canonical_previous in ("", "Old English source"):
                with self.subTest(state=state, previous=canonical_previous):
                    self.set_target(self.child, "Child")
                    self.set_target(self.child, "Child", state)
                    Unit.objects.filter(pk=self.child.pk).update(
                        previous_source=canonical_previous
                    )
                    self.set_target(self.parent, "Second")
                    self.set_target(self.parent, "Third")
                    self.child.refresh_from_db()
                    metadata = self.child.details["translation_parent"]
                    self.assertEqual(metadata["previous"]["text"], "Original")
                    self.assertEqual(metadata["previous_state"], state)
                    self.assertEqual(metadata["applied"]["text"], "Third")
                    self.assertEqual(self.child.effective_previous_source, "Original")
                    self.assertEqual(self.child.state, state)
                    self.assertEqual(self.child.original_state, state)

                    self.set_target(self.parent, "Original")
                    self.child.refresh_from_db()
                    metadata = self.child.details["translation_parent"]
                    self.assertNotIn("previous", metadata)
                    self.assertNotIn("previous_state", metadata)
                    self.assertEqual(self.child.effective_previous_source, "")
                    self.assertEqual(self.child.previous_source, canonical_previous)
                    self.assertEqual(self.child.state, state)
                    self.assertEqual(self.child.original_state, state)

                    self.set_target(self.parent, "Second")
                    self.set_target(self.child, "Accepted child")
                    self.assertEqual(
                        set(self.child.details["translation_parent"]), {"applied"}
                    )
                    self.set_target(self.parent, "Original")

    def test_fuzzy_workflow_transition_preserves_source_metadata(self) -> None:
        self.set_target(self.parent, "German source")
        self.set_target(self.child, "Child", STATE_FUZZY)
        workflow = self.configure()
        self.child.refresh_from_db()
        changes = get_source_changes(self.child)
        self.assertEqual(len(changes), 2)
        previous, current = changes[0], changes[1]
        self.assertEqual(previous["value"], self.child.source)
        self.assertEqual(previous["language"], self.component.source_language)
        self.assertEqual(current["value"], "German source")
        self.assertEqual(current["language"], self.parent.translation.language)
        self.assertEqual(self.child.state, STATE_FUZZY)

        workflow.source_language = self.grandchild.translation.language
        self.set_target(self.grandchild, "Italian source")
        workflow.save()
        self.child.refresh_from_db()
        self.assertEqual(get_source_changes(self.child)[0], previous)
        self.assertEqual(self.child.effective_source, "Italian source")

        workflow.delete()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_FUZZY)
        self.assertEqual(self.child.effective_previous_source, "")
        self.assertNotIn("translation_parent", self.child.details)

    def test_legacy_previous_snapshot_reverts(self) -> None:
        self.set_target(self.parent, "Original")
        self.configure()
        self.set_target(self.child, "Child", STATE_APPROVED)
        self.set_target(self.parent, "Second")
        self.child.refresh_from_db()
        self.child.details["translation_parent"].pop("previous_state")
        self.child.save(only_save=True, update_fields=["details"])
        self.set_target(self.parent, "Original")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_TRANSLATED)
        self.assertNotIn("previous", self.child.details["translation_parent"])

    def test_fuzzy_canonical_change_prevents_parent_revert(self) -> None:
        self.set_target(self.parent, "Original")
        self.configure()
        self.set_target(self.child, "Child", STATE_FUZZY)
        self.set_target(self.parent, "Second")
        self.child.refresh_from_db()
        self.child.source = "Changed canonical source"
        self.child.save()
        self.set_target(self.parent, "Original")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_FUZZY)
        self.assertIn("previous", self.child.details["translation_parent"])

    def test_custom_source_without_history_hides_canonical_previous(self) -> None:
        self.set_target(self.parent, "German source")
        self.configure()
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    self.parent.delete()
                # Empty targets must not acquire pending history.
                self.child.refresh_from_db()
                self.assertNotIn("previous", self.child.details["translation_parent"])
                self.child.previous_source = "Old English source"
                self.child.save(only_save=True, update_fields=["previous_source"])
                self.assertEqual(self.child.effective_previous_source, "")
                data = UnitSerializer(
                    self.child, context={"request": RequestFactory().get("/")}
                ).data
                self.assertEqual(data["effective_previous_source"], [""])
                self.assertEqual(data["previous_source"], "Old English source")

    def test_canonical_previous_source_is_preserved(self) -> None:
        self.child.previous_source = "Old English source"
        self.assertEqual(self.child.effective_previous_source, "Old English source")
        self.assertEqual(
            get_source_changes(self.child)[0]["diff"], "Old English source"
        )

    def test_source_operation_batches_deletion(self) -> None:
        self.set_target(self.parent, "Parent")
        self.configure()
        self.set_target(self.child, "Child")
        with source_operation(self.component):
            self.parent.delete()
            self.child.refresh_from_db()
            self.assertEqual(self.child.state, STATE_TRANSLATED)
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.effective_previous_source, "Parent")

    def test_source_operation_rollbacks(self) -> None:
        self.set_target(self.parent, "Original")
        self.configure()
        self.set_target(self.child, "Child")
        with source_operation(self.component):
            self.set_target(self.parent, "Final")
            with (
                self.assertRaisesMessage(ValueError, "Rollback"),
                source_operation(self.component),
            ):
                self.set_target(self.parent, "Discarded")
                request_reconciliation(self.component, DependencyWork(full=True))
                msg = "Rollback"
                raise ValueError(msg)
            self.child.refresh_from_db()
            self.assertEqual(self.child.state, STATE_TRANSLATED)
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(
            self.child.details["translation_parent"]["applied"]["text"], "Final"
        )
        self.assertFalse(self.child.change_set.filter(target="Discarded").exists())
        changes = self.child.change_set.count()
        with (
            self.assertRaisesMessage(ValueError, "Rollback"),
            source_operation(self.component),
        ):
            self.set_target(self.parent, "Discarded again")
            msg = "Rollback"
            raise ValueError(msg)
        self.assertEqual(self.child.change_set.count(), changes)
        self.set_target(self.parent, "Original")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_TRANSLATED)

    def test_plural_snapshot_survives_in_place_change(self) -> None:
        self.set_target(self.parent, "Parent")
        self.configure()
        self.set_target(self.child, "Child")
        old_formula = self.parent.translation.plural.formula
        Plural.objects.filter(pk=self.parent.translation.plural_id).update(
            formula="n > 1"
        )
        reconcile_component_parents(self.component)
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        metadata = self.child.details["translation_parent"]
        self.assertEqual(metadata["previous"]["formula"], old_formula)
        self.assertEqual(metadata["applied"]["formula"], "n > 1")
        change = self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest(
            "pk"
        )
        with patch(
            "weblate.trans.change_display.format_unit_source", wraps=format_unit_source
        ) as render:
            ShowChangeSource(change).get_change_details_fields()
        self.assertEqual(len(render.call_args_list), 2)
        self.assertEqual(render.call_args_list[0].kwargs["plural"].formula, old_formula)
        self.assertEqual(render.call_args_list[1].kwargs["plural"].formula, "n > 1")

    def test_plural_type_correction_reconciles_children(self) -> None:
        self.set_target(self.parent, "Parent")
        plural = self.parent.translation.plural
        correct_type = plural.type
        Plural.objects.filter(pk=plural.pk).update(type=PLURAL_ONE_FEW_OTHER)
        plural.refresh_from_db()
        self.configure()
        self.set_target(self.child, "Child")
        Language.objects._fixup_plural_types(  # ruff: ignore[private-member-access]
            lambda _message: None,
            {plural.language.code: {plural.source: [plural]}},
        )
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        metadata = self.child.details["translation_parent"]
        self.assertEqual(metadata["previous"]["plural_type"], PLURAL_ONE_FEW_OTHER)
        self.assertEqual(metadata["applied"]["plural_type"], correct_type)
        change = self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest(
            "pk"
        )
        self.assertEqual(change.details["source_snapshot"]["plural_type"], correct_type)
        self.assertEqual(
            change.details["previous_source_snapshot"]["plural_type"],
            PLURAL_ONE_FEW_OTHER,
        )

    def test_deletion_dependency_lookups_are_batched(self) -> None:
        units = Unit.objects.bulk_create(
            [
                Unit(
                    translation=self.child.translation,
                    source_unit=self.child.source_unit,
                    id_hash=1000000 + index,
                    position=index,
                    source=f"Bulk {index}",
                    target="",
                )
                for index in range(20)
            ]
        )
        queryset = Unit.objects.filter(pk__in=[unit.pk for unit in units])
        with CaptureQueriesContext(connection) as queries:
            queryset.delete()
        dependency_queries = [
            query["sql"]
            for query in queries
            if query["sql"].startswith("SELECT")
            and 'FROM "trans_unit"' in query["sql"]
            and "translation_parent_id" in query["sql"]
        ]
        self.assertLessEqual(len(dependency_queries), 3, dependency_queries)
        self.assertNotIn("_translation_children_delete_cache", queryset.__dict__)

    def test_source_ordering_uses_parent_text(self) -> None:
        regular = self.child.translation.unit_set.order_by_request(
            {"sort_by": "source"}, self.child.translation
        )
        self.assertNotIn("COALESCE", str(regular.query).upper())
        self.assertNotIn('JOIN "trans_unit"', str(regular.query))
        other = self.child.translation.unit_set.exclude(pk=self.child.pk).first()
        assert other is not None
        other_parent = self.parent.translation.unit_set.get(id_hash=other.id_hash)
        self.set_target(self.parent, "Zulu")
        self.set_target(other_parent, "Alpha")
        self.configure()
        units = Unit.objects.filter(pk__in=[self.child.pk, other.pk])
        for scope in (self.project, self.component, self.child.translation, None):
            for sort_by, expected in (
                ("source", [other.pk, self.child.pk]),
                ("-source", [self.child.pk, other.pk]),
            ):
                with self.subTest(scope=scope, sort_by=sort_by):
                    ordered = units.order_by_request({"sort_by": sort_by}, scope)
                    self.assertEqual(
                        list(ordered.values_list("pk", flat=True)), expected
                    )

    def test_disable_workflow_without_source_field(self) -> None:
        self.set_target(self.parent, "Parent source")
        workflow = self.configure()
        self.assertTrue(self.project.translation_parent_language_ids)
        form = WorkflowSettingForm(
            {"workflow-enable": "", "workflow-suggestion_autoaccept": "0"},
            instance=workflow,
            project=self.project,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.instance.source_language_id)
        form.save()
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.effective_source, self.child.source)
        self.assertFalse(self.project.translation_parent_language_ids)

    def test_memory_accepts_nonempty_effective_source(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        self.set_target(self.child, "Child translation")
        self.child.source = ""
        with patch("weblate.trans.models.unit.schedule_memory_update") as schedule:
            self.child.update_translation_memory(self.user, needs_user_check=False)
        payload = schedule.call_args.args[0]
        self.assertEqual(payload["source"], "Parent source")
        self.assertEqual(
            payload["source_language_id"], self.parent.translation.language_id
        )

    def test_parent_plural_invalidates_ai_fingerprint(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        self.set_target(self.child, "Child translation")
        fingerprint = evaluation_fingerprint(self.child)
        self.child.check_set.create(
            name="ai_accuracy",
            metadata={
                "fingerprint": fingerprint,
                "issues": [{"severity": "minor", "explanation": "Old plural issue"}],
            },
        )
        plural = Plural.objects.create(
            language=self.parent.translation.language,
            source=Plural.SOURCE_GETTEXT,
            number=2,
            formula="n > 1",
        )
        Translation.objects.filter(pk=self.parent.translation_id).update(plural=plural)
        self.child = Unit.objects.get(pk=self.child.pk)
        self.assertNotEqual(evaluation_fingerprint(self.child), fingerprint)
        self.child.invalidate_checks_cache()
        self.child.run_checks()
        self.assertFalse(self.child.check_set.filter(name="ai_accuracy").exists())

    def test_identical_text_parent_language_change_invalidates_child(self) -> None:
        self.set_target(self.parent, "Gift")
        self.set_target(self.grandchild, "Gift")
        workflow = self.configure()
        self.set_target(self.child, "Translation", STATE_APPROVED)
        workflow.source_language = self.grandchild.translation.language
        workflow.save()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(self.child.effective_previous_source, "Gift")
        change = self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest(
            "pk"
        )
        self.assertEqual(
            change.details["previous_source_snapshot"]["language_id"],
            self.parent.translation.language_id,
        )
        workflow.source_language = self.parent.translation.language
        workflow.save()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_TRANSLATED)

    def test_source_comment_author_branch_permissions(self) -> None:
        from weblate.auth.data import SELECTION_ALL  # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import Group, Permission, Role, TeamMembership  # ruff: ignore[import-outside-top-level]

        self.set_target(self.parent, "Parent source")
        self.configure()
        author = User.objects.create_user("parent-comment-author", "parent@example.org")
        Comment.objects.create(unit=self.parent, user=author, comment="Parent comment")
        Comment.objects.create(
            unit=self.child.source_unit, user=self.user, comment="Canonical comment"
        )
        permission = Permission.objects.get(codename="contribution.view_author")
        for role in Role.objects.filter(permissions=permission):
            role.permissions.remove(permission)
        role = Role.objects.create(name="Source comment identity scope")
        role.permissions.add(permission)
        group = Group.objects.create(
            name="Source comment identity scope", language_selection=SELECTION_ALL
        )
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        membership = TeamMembership.objects.get(user=self.user, group=group)
        units = Unit.objects.filter(pk=self.child.pk)
        for canonical, parent in (
            (False, True),
            (True, False),
            (True, True),
            (False, False),
        ):
            languages = [self.child.translation.language]
            if canonical:
                languages.append(self.child.source_unit.translation.language)
            if parent:
                languages.append(self.parent.translation.language)
            membership.limit_languages.set(languages)
            self.user.clear_permissions_cache()
            for contributor, visible in ((self.user, canonical), (author, parent)):
                query = f"source_comment_author:{contributor.username}"
                with self.subTest(
                    canonical=canonical, parent=parent, author=contributor.username
                ):
                    self.assertEqual(
                        units.search(
                            query, project=self.project, user=self.user
                        ).exists(),
                        visible,
                    )
                    self.assertEqual(
                        units.search(
                            f"NOT {query}", project=self.project, user=self.user
                        ).exists(),
                        not visible,
                    )
                    self.assertTrue(
                        units.search(
                            query,
                            project=self.project,
                            enforce_contributor_permissions=False,
                        ).exists()
                    )

    def test_source_comment_search_includes_parent(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        comment = Comment.objects.create(
            unit=self.parent, user=self.user, comment="Parent issue"
        )
        units = Unit.objects.filter(pk=self.child.pk)
        for resolved in (False, True):
            comment.resolved = resolved
            comment.save()
            prefix = "resolved_" if resolved else ""
            for query in (
                f"{prefix}source_comment:issue",
                f"has:{prefix}source_comment",
                f"source_comment_author:{self.user.username}",
            ):
                with self.subTest(query=query):
                    self.assertTrue(units.search(query, project=self.project).exists())
            opposite = "" if resolved else "resolved_"
            self.assertFalse(
                units.search(
                    f"{opposite}source_comment:issue", project=self.project
                ).exists()
            )
        Comment.objects.create(
            unit=self.child.source_unit, user=self.user, comment="Canonical issue"
        )
        self.assertTrue(
            units.search("source_comment:Canonical", project=self.project).exists()
        )

    def test_glossary_search_matches_parent(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        with patch.object(
            Project,
            "glossaries",
            PropertyMock(return_value=[Mock(glossary_sources={"Hallo"})]),
        ):
            self.assertTrue(
                Unit.objects.filter(pk=self.child.pk)
                .search("has:glossary", project=self.project)
                .exists()
            )
            self.assertFalse(
                Unit.objects.filter(pk=self.child.pk)
                .search("NOT has:glossary", project=self.project)
                .exists()
            )

    def test_glossary_search_excludes_missing_parent(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.parent.delete()
        self.child.refresh_from_db()
        self.assertIsNotNone(self.child.missing_source_snapshot)
        with patch.object(
            Project,
            "glossaries",
            PropertyMock(return_value=[Mock(glossary_sources={"Hello"})]),
        ):
            units = Unit.objects.filter(pk=self.child.pk)
            self.assertFalse(
                units.search("has:glossary", project=self.project).exists()
            )
            self.assertTrue(
                units.search("NOT has:glossary", project=self.project).exists()
            )

    def test_report_preserves_blocked_parent_invalidation(self) -> None:
        self.component.inherit_enforced_checks = False
        self.component.enforced_checks = ["source_issue"]
        self.component.save(
            update_fields=["inherit_enforced_checks", "enforced_checks"]
        )
        self.set_target(self.parent, "Parent")
        self.configure()
        self.set_target(self.child, "Child")
        self.configure(self.grandchild, self.child)
        self.set_target(self.grandchild, "Grandchild")
        self.set_target(self.parent, "Parent", STATE_NEEDS_REWRITING)
        self.grandchild.refresh_from_db()
        Comment.objects.add(
            cast("AuthenticatedHttpRequest", RequestFactory().post("/")),
            self.grandchild,
            "Reported middle source",
            "report",
            user=self.user,
        )
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.original_state, STATE_NEEDS_REWRITING)
        self.set_target(self.parent, "Parent", STATE_TRANSLATED)
        self.child.refresh_from_db()
        self.grandchild.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(self.grandchild.state, STATE_READONLY)

    def test_regular_project_uses_canonical_lookup_queries(self) -> None:
        self.child.target = "Translation"
        for queryset in (
            Unit.objects.same(self.child),
            Unit.objects.same_target(self.child),
        ):
            sql = str(queryset.query).upper()
            self.assertNotIn("COALESCE(", sql)
            self.assertNotIn('LEFT OUTER JOIN "TRANS_UNIT"', sql)
            self.assertNotIn("'BLOCKED'", sql)
        search_units = self.child.translation.unit_set.search(
            "source:hello", project=self.project
        )
        self.assertNotIn(
            'LEFT OUTER JOIN "TRANS_UNIT"', str(search_units.query).upper()
        )
        with CaptureQueriesContext(connection) as queries:
            get_other_units(self.user, self.child)
        lookup_sql = next(
            query["sql"].upper()
            for query in queries
            if 'FROM "TRANS_UNIT"' in query["sql"].upper()
            and "CASE WHEN" in query["sql"].upper()
        )
        self.assertNotIn("COALESCE(", lookup_sql)
        self.assertNotIn('LEFT OUTER JOIN "TRANS_UNIT"', lookup_sql)
        self.assertIn('MD5(LOWER("TRANS_UNIT"."SOURCE"))', lookup_sql)
        with CaptureQueriesContext(connection) as queries:
            list(ReusedCheck().check_component(self.component))
        for query in queries:
            self.assertNotIn("COALESCE(", query["sql"].upper())
            self.assertNotIn("'blocked'", query["sql"])

    def test_workflow_changes_invalidate_live_project_source_cache(self) -> None:
        other = Project.objects.get(pk=self.project.pk)
        self.assertEqual(other.translation_parent_language_ids, set())
        workflow = self.configure()
        self.assertEqual(
            other.translation_parent_language_ids, {self.parent.translation.language_id}
        )
        with self.assertNumQueries(0):
            self.assertEqual(
                other.translation_parent_language_ids,
                {self.parent.translation.language_id},
            )
        workflow.delete()
        self.assertEqual(other.translation_parent_language_ids, set())

    def test_canonical_unit_keeps_custom_project_lookup(self) -> None:
        self.configure()
        self.parent.refresh_from_db()
        self.assertIsNone(self.parent.translation_parent_id)
        self.assertIn(
            'LEFT OUTER JOIN "TRANS_UNIT"',
            str(Unit.objects.same(self.parent).query).upper(),
        )

    def test_failed_parent_save_blocks_descendants(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        self.set_target(self.child, "Child source")
        self.configure(self.grandchild, self.child)
        for missing in (False, True):
            with self.subTest(missing=missing):
                self.set_target(self.parent, "Parent source")
                PendingUnitChange.store_unit_change(
                    unit=self.parent, author=None, user=self.user
                )
                pending = PendingUnitChange.objects.filter(unit=self.parent).latest(
                    "pk"
                )
                # A queued older edit must not replace the current effective source.
                pending.target = "Earlier parent source"
                if missing:
                    store = Mock()
                    store.find_unit.side_effect = UnitNotFoundError
                    self.parent.translation.update_units([pending], store, "Test")
                else:
                    self.parent.translation._store_failed_unit_update(  # ruff: ignore[private-member-access]
                        self.parent, pending, ValueError("Cannot save")
                    )
                for unit in (self.child, self.grandchild):
                    unit.refresh_from_db()
                    self.assertEqual(unit.state, STATE_READONLY)
                    self.assertTrue(unit.translation_parent_blocked)
                self.assertEqual(self.child.effective_source, "Parent source")

    def test_bulk_parent_state_blocks_descendants(self) -> None:
        self.set_target(self.parent, "Parent")
        self.set_target(self.child, "Child")
        self.set_target(self.grandchild, "Grandchild")
        self.configure()
        self.configure(self.grandchild, self.child)
        self.set_target(self.child, "Child")
        self.set_target(self.grandchild, "Grandchild")
        for state in (STATE_NEEDS_REWRITING, STATE_TRANSLATED):
            with self.subTest(state=state):
                bulk_perform(
                    self.user,
                    Unit.objects.filter(pk=self.parent.pk),
                    query="",
                    target_state=state,
                    add_flags="",
                    remove_flags="",
                    add_labels=self.project.label_set.none(),
                    remove_labels=self.project.label_set.none(),
                    project=self.project,
                    enforce_permissions=False,
                )
                for unit in (self.child, self.grandchild):
                    unit.refresh_from_db()
                    self.assertEqual(
                        unit.translation_parent_blocked, state == STATE_NEEDS_REWRITING
                    )
                    self.assertEqual(
                        unit.state,
                        STATE_READONLY
                        if state == STATE_NEEDS_REWRITING
                        else STATE_TRANSLATED,
                    )

    def test_internal_machinery_matches_parent(self) -> None:
        self.set_target(self.parent, "Long German source")
        self.configure()
        self.set_target(self.child, "Czech translation")
        machine = WeblateTranslation({})
        for text in (
            "Long German source",
            "app",
            join_plural(["Long German source", "app"]),
        ):
            if "app" in text:
                self.component.file_format = "csv-multi"
                Component.objects.filter(pk=self.component.pk).update(
                    file_format="csv-multi"
                )
            self.set_target(self.parent, text)
            self.child.refresh_from_db()
            self.set_target(self.child, "Czech translation")
            for threshold in (100, 75):
                with self.subTest(text=text, threshold=threshold):
                    results = list(
                        machine.download_translations(
                            self.parent.translation.language,
                            self.child.translation.language,
                            "app" if "app" in text else text,
                            None,
                            self.user,
                            threshold,
                        )
                    )
                    self.assertIn(
                        "Czech translation", {result["text"] for result in results}
                    )
        self.set_target(self.parent, "app", STATE_NEEDS_REWRITING)
        self.assertEqual(
            list(
                machine.download_translations(
                    self.parent.translation.language,
                    self.child.translation.language,
                    "app",
                    None,
                    self.user,
                    100,
                )
            ),
            [],
        )

    def test_internal_machinery_merges_sources_and_batches_candidates(self) -> None:
        self.set_target(self.parent, "Long German source")
        self.configure()
        self.set_target(self.child, "Custom-source translation")
        # The other component supplies an ordinary German source alongside the
        # workflow's German parent source. Both must be ranked together.
        other = self.create_po_new_base(
            name="German source", source_language=self.parent.translation.language
        )
        translation = other.translation_set.get(language_code="cs")
        ordinary = translation.unit_set.get(source="Hello, world!\n")
        Unit.objects.filter(pk=ordinary.pk).update(
            source="Long German source",
            target="Ordinary translation",
            state=STATE_TRANSLATED,
        )
        machine = WeblateTranslation({})
        machine.candidate_limit = 1
        for text, threshold in (
            ("Long German source", 100),
            ("Long German source", 75),
            ("id", 100),
            ("id", 75),
        ):
            with self.subTest(text=text, threshold=threshold):
                self.set_target(self.parent, text)
                self.child.refresh_from_db()
                self.set_target(self.child, "Custom-source translation")
                Unit.objects.filter(pk=ordinary.pk).update(source=text)
                base, _translations = machine.get_search_querysets(
                    self.user, self.parent.translation.language, translation.language
                )
                with CaptureQueriesContext(connection) as queries:
                    matches = list(machine.get_matching_units(base, text, threshold))
                candidate_sql = next(
                    query["sql"] for query in queries if "UNION ALL" in query["sql"]
                )
                self.assertNotIn("COALESCE", candidate_sql)
                self.assertNotIn('"lang_plural"', candidate_sql)
                self.assertEqual(candidate_sql.count("LIMIT 1"), 3)
                self.assertEqual(
                    [unit.pk for unit in matches],
                    sorted([self.child.pk, ordinary.pk]),
                )
                # Reject the first candidate and ensure the next batch still
                # supplies a result instead of stopping at the first SQL page.
                Unit.objects.filter(pk=matches[0].pk).update(flags="forbidden")
                results = list(
                    machine.download_translations(
                        self.parent.translation.language,
                        translation.language,
                        text,
                        None,
                        self.user,
                        threshold,
                    )
                )
                self.assertEqual(
                    [result["text"] for result in results], [matches[1].target]
                )
                Unit.objects.filter(pk=matches[0].pk).update(flags="")

    def test_internal_machinery_excludes_missing_parent_from_canonical_query(
        self,
    ) -> None:
        machine = WeblateTranslation({})
        source_language = self.component.source_language
        target_language = self.child.translation.language
        for state in (STATE_TRANSLATED, STATE_READONLY):
            with self.subTest(state=state):
                self.set_target(self.child, "Czech translation", state)
                self.assertTrue(
                    machine.get_search_querysets(
                        self.user, source_language, target_language
                    )[0]
                    .filter(pk=self.child.pk)
                    .exists()
                )
        self.set_target(self.child, "Czech translation")
        self.set_target(self.parent, "German source")
        self.configure()
        self.parent.delete()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertIsNotNone(self.child.missing_source_snapshot)
        self.assertFalse(
            machine.get_search_querysets(self.user, source_language, target_language)[0]
            .filter(pk=self.child.pk)
            .exists()
        )

    def test_effective_source_alternatives_preserve_unit(self) -> None:
        self.set_target(self.child, join_plural(["One", "Few", "Many"]))
        self.configure(self.grandchild, self.child)
        self.set_target(self.grandchild, join_plural(["Uno", "Molti"]))
        unit = Unit.objects.get(pk=self.grandchild.pk)
        source = unit.source
        alternatives = list(iter_glossary_alternatives([unit], effective_source=True))
        pairs = [(item.source, item.target) for item in alternatives]
        self.assertEqual(pairs, [("One", "Uno"), ("Many", "Molti")])
        entries = [
            BaseLLMTranslation._get_glossary_entry(item)  # ruff: ignore[private-member-access]
            for item in alternatives
        ]
        self.assertEqual(
            entries,
            [{"source": "One", "target": "Uno"}, {"source": "Many", "target": "Molti"}],
        )
        self.assertEqual(unit.source, source)
        Component.objects.filter(pk=self.component.pk).update(file_format="csv-multi")
        machine = WeblateTranslation({})
        for form in ("One", "Few", "Many"):
            with self.subTest(form=form):
                results = list(
                    machine.download_translations(
                        self.child.translation.language,
                        self.grandchild.translation.language,
                        form,
                        None,
                        self.user,
                        100,
                    )
                )
                self.assertEqual(
                    {result["text"] for result in results}, {"Uno", "Molti"}
                )
                self.assertEqual({result["source"] for result in results}, {form})

    def test_tm_candidates_preload_complete_source(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        self.set_target(self.child, "Child translation")
        machine = WeblateTranslation({})
        units = list(machine.prepare_queryset(Unit.objects.filter(pk=self.child.pk)))
        with self.assertNumQueries(0):
            for unit in units:
                self.assertEqual(unit.source_snapshot.text, "Parent source")
                self.assertEqual(unit.source_snapshot.language_code, "de")
                self.assertEqual(unit.source_snapshot.number, 2)

    def test_effective_source_text_does_not_load_metadata(self) -> None:
        unit = Unit.objects.get(pk=self.child.pk)
        with self.assertNumQueries(0):
            self.assertEqual(unit.effective_source_string, unit.source_string)
            self.assertEqual(
                unit.get_effective_source_plurals(), unit.get_source_plurals()
            )
            self.assertEqual(unit.edit_content_hash, unit.content_hash)
        self.set_target(self.parent, "Parent source")
        self.configure()
        unit = Unit.objects.select_related("translation_parent").get(pk=self.child.pk)
        with self.assertNumQueries(0):
            self.assertEqual(unit.effective_source_string, "Parent source")
            self.assertEqual(unit.get_effective_source_plurals(), ["Parent source"])

    def test_microsoft_glossary_matches_parent_alternatives(self) -> None:
        self.component.file_format = "csv-multi"
        Component.objects.filter(pk=self.component.pk).update(file_format="csv-multi")
        self.set_target(self.parent, join_plural(["Another alias", self.child.source]))
        self.configure()
        self.child.refresh_from_db()
        term = Mock(
            source=self.child.source.strip(),
            target="Term translation",
            all_flags=set(),
            glossary_positions=((14, 27),),
        )
        machine = MicrosoftCognitiveTranslation(
            {"key": "test", "region": "", "endpoint_url": "api.cognitive.microsoft.com"}
        )
        with (
            patch("weblate.machinery.microsoft.get_glossary_terms", return_value=[]),
            patch(
                "weblate.machinery.microsoft.iter_glossary_alternatives",
                return_value=[term],
            ),
        ):
            highlights = list(machine.get_highlights(self.child.source, self.child))
        self.assertIn((0, len(term.source), term.source, term), highlights)
        assert self.child.translation_parent is not None
        self.child.translation_parent.translation.language = Language.objects.get(
            code="zh_Hans"
        )
        self.child.translation_parent.target = join_plural(
            ["Another alias", "application"]
        )
        term.source = "app"
        with (
            patch("weblate.machinery.microsoft.get_glossary_terms", return_value=[]),
            patch(
                "weblate.machinery.microsoft.iter_glossary_alternatives",
                return_value=[term],
            ),
        ):
            highlights = list(machine.get_highlights("application", self.child))
        self.assertIn((0, 3, "app", term), highlights)

    def test_workload_follows_parent(self) -> None:
        canonical_words = self.child.num_words
        self.set_target(self.parent, "A much longer source with seven words")
        workflow = self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.num_words, 7)
        data = UnitSerializer(
            self.child, context={"request": RequestFactory().get("/")}
        ).data
        self.assertEqual(data["num_words"], 7)
        self.child.translation.stats.update_stats()
        words = self.child.translation.stats.all_words
        chars = self.child.translation.stats.all_chars
        self.assertEqual(
            chars,
            sum(
                len(unit.effective_source)
                for unit in self.child.translation.unit_set.all()
            ),
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.set_target(self.parent, "Kurz")
        self.child.refresh_from_db()
        self.assertEqual(self.child.translation.stats.all_words, words - 6)
        self.assertEqual(
            self.child.translation.stats.all_chars,
            chars - len("A much longer source with seven words") + 4,
        )
        self.assertEqual(
            self.child.translation.stats.capture_unit_snapshot(
                Unit.objects.prefetch().prefetch_full().get(pk=self.child.pk)
            )["num_chars"],
            4,
        )
        self.set_target(self.parent, "Kurz")
        self.child.refresh_from_db()
        self.assertEqual(self.child.num_words, 1)
        self.child.save()
        self.child.refresh_from_db()
        self.assertEqual(self.child.num_words, 1)
        workflow.delete()
        self.child.refresh_from_db()
        self.assertEqual(self.child.num_words, canonical_words)

    def test_cross_unit_checks_use_effective_source(self) -> None:
        other = self.child.translation.unit_set.exclude(pk=self.child.pk).first()
        assert other is not None
        parent = self.parent.translation.unit_set.get(id_hash=other.id_hash)
        self.set_target(self.parent, "Gemeinsamer Ausgangstext")
        self.set_target(parent, self.parent.target)
        self.configure()
        self.set_target(self.child, "Shared translation")
        self.set_target(other, "Shared translation")
        other.context = self.child.context
        other.save()
        reused = ReusedCheck()
        inconsistent = ConsistencyCheck()
        self.assertFalse(Unit.objects.same_target(self.child).exists())
        self.assertNotIn(self.child, list(reused.check_component(self.component)))
        self.assertIn(other, self.child.propagated_units)
        self.set_target(other, "Another translation")
        self.assertIn(self.child, list(inconsistent.check_component(self.component)))
        self.set_target(parent, "Anderer Ausgangstext")
        self.set_target(other, "Shared translation")
        self.assertIn(other, Unit.objects.same_target(self.child))
        self.assertIn(self.child, list(reused.check_component(self.component)))
        # Canonical text equality must not hide different effective sources.
        other.source = self.child.source
        other.save()
        self.assertIn(other, Unit.objects.same_target(self.child))
        self.assertIn(self.child, list(reused.check_component(self.component)))
        self.assertNotIn(self.child, list(inconsistent.check_component(self.component)))
        self.child.invalidate_checks_cache()
        self.child.run_checks()
        self.assertTrue(self.child.check_set.filter(name="reused").exists())
        self.set_target(parent, self.parent.target)
        self.assertFalse(self.child.check_set.filter(name="reused").exists())
        # Identical text in another source language does not establish equivalence.
        self.set_target(self.grandchild, self.parent.target)
        other.translation_parent = self.grandchild
        other.save(only_save=True)
        self.assertNotIn(other, Unit.objects.same(self.child))
        self.assertNotIn(other, Unit.objects.same_target(self.child))
        self.assertNotIn(self.child, list(reused.check_component(self.component)))

    def test_propagated_checks_use_effective_sources(self) -> None:
        other = self.child.translation.unit_set.exclude(pk=self.child.pk).first()
        assert other is not None
        parent = self.parent.translation.unit_set.get(id_hash=other.id_hash)
        self.set_target(self.parent, "Shared source")
        self.set_target(parent, "Shared source")
        self.configure()
        self.set_target(self.child, "Shared translation")
        self.set_target(other, "Shared translation")
        other.context = self.child.context
        other.save()
        units = [self.child, other]
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            schedule_propagated_checks(self.child, {"reused"})
        self.assertFalse(Check.objects.filter(unit__in=units, name="reused").exists())

        self.set_target(other, "Different translation")
        Check.objects.filter(unit__in=units, name="inconsistent").delete()
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            schedule_propagated_checks(self.child, {"inconsistent"})
        self.assertEqual(
            Check.objects.filter(unit__in=units, name="inconsistent").count(), 2
        )

        self.set_target(parent, "Different source")
        self.set_target(other, "Shared translation")
        Unit.objects.filter(pk=other.pk).update(source=self.child.source)
        Check.objects.filter(unit__in=units, name="reused").delete()
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            schedule_propagated_checks(self.child, {"reused"})
        self.assertEqual(Check.objects.filter(unit__in=units, name="reused").count(), 2)

    def test_parent_edit_refreshes_new_consistency_group(self) -> None:
        old_peer, new_peer = list(
            self.child.translation.unit_set.exclude(pk=self.child.pk).order_by("pk")[:2]
        )
        old_parent = self.parent.translation.unit_set.get(id_hash=old_peer.id_hash)
        new_parent = self.parent.translation.unit_set.get(id_hash=new_peer.id_hash)
        self.set_target(self.parent, "Group A")
        self.set_target(old_parent, "Group A")
        self.set_target(new_parent, "Group B")
        self.configure()
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            for unit, target in (
                (self.child, "First target"),
                (old_peer, "Other target"),
                (new_peer, "Other target"),
            ):
                # Keep the moving unit's state unchanged by the parent edit.
                self.set_target(
                    unit,
                    target,
                    STATE_NEEDS_REWRITING
                    if unit.pk == self.child.pk
                    else STATE_TRANSLATED,
                )
        self.assertTrue(self.child.check_set.filter(name="inconsistent").exists())
        self.assertTrue(old_peer.check_set.filter(name="inconsistent").exists())
        self.assertFalse(new_peer.check_set.filter(name="inconsistent").exists())

        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            self.set_target(self.parent, "Group B")
        self.assertTrue(self.child.check_set.filter(name="inconsistent").exists())
        self.assertFalse(old_peer.check_set.filter(name="inconsistent").exists())
        self.assertTrue(new_peer.check_set.filter(name="inconsistent").exists())

    def test_custom_source_consistency_global_limit(self) -> None:
        self.set_target(self.parent, "Effective source")
        self.configure()
        self.configure(self.grandchild, self.parent)
        translations = (self.child.translation, self.grandchild.translation)
        units: list[Unit] = []
        for index in range(101):
            for translation in translations:
                for variant, target in enumerate(("First", "Second")):
                    units.append(
                        Unit(
                            translation=translation,
                            source_unit=self.child.source_unit,
                            translation_parent=self.parent,
                            id_hash=-1000 - len(units),
                            position=1000 + len(units),
                            source=f"Canonical source {index}/{variant}",
                            context=f"Group {index:03d}",
                            target=target,
                            state=STATE_TRANSLATED,
                        )
                    )
        Unit.objects.bulk_create(units)
        expected: dict[tuple[str, int], set[int]] = defaultdict(set)
        for unit in units:
            expected[unit.context, unit.translation.plural_id].add(unit.pk)
        expected_ids = set().union(*(expected[key] for key in sorted(expected)[:100]))
        cursors: list[CursorWrapper] = []
        chunked_cursor = connection.chunked_cursor

        def track_cursor() -> CursorWrapper:
            cursor = chunked_cursor()
            cursors.append(cursor)
            return cursor

        # Cursor cleanup must complete before the caller can roll back, without
        # relying on a later garbage collection to finalize abandoned iterators.
        gc_enabled = gc.isenabled()
        gc.disable()
        try:
            with patch.object(connection, "chunked_cursor", side_effect=track_cursor):
                found = ConsistencyCheck().check_component(self.component)
            self.assertEqual(
                [cursor.name for cursor in cursors if not cursor.closed], []
            )
        finally:
            if gc_enabled:
                gc.enable()
        self.assertSetEqual(
            {unit.pk for unit in found},
            expected_ids,
        )

    def test_blocked_units_do_not_affect_cross_unit_checks(self) -> None:
        other = self.child.translation.unit_set.exclude(pk=self.child.pk).first()
        assert other is not None
        other_parent = self.parent.translation.unit_set.get(id_hash=other.id_hash)
        self.set_target(self.parent, "Parent source")
        self.set_target(other_parent, "Parent source")
        self.configure()
        self.set_target(self.child, "Shared target")
        self.set_target(other, "Another target")
        other.context = self.child.context
        other.save(only_save=True)
        self.assertIn(self.child, Unit.objects.same(other))
        self.assertIn(other, list(ConsistencyCheck().check_component(self.component)))
        self.set_target(self.parent, self.parent.target, STATE_NEEDS_REWRITING)
        other.refresh_from_db()
        self.assertNotIn(self.child, Unit.objects.same(other))
        self.assertNotIn(
            other, list(ConsistencyCheck().check_component(self.component))
        )
        self.set_target(other_parent, "Different source")
        self.set_target(other, "Shared target")
        self.assertNotIn(self.child, Unit.objects.same_target(other))
        self.assertNotIn(other, list(ReusedCheck().check_component(self.component)))

    def test_multivalue_parent_is_excluded_from_memory(self) -> None:
        self.set_target(self.parent, join_plural(["First", "Second"]))
        self.configure()
        self.set_target(self.child, "Translation")
        with patch.object(
            Component, "is_multivalue", new_callable=PropertyMock, return_value=True
        ):
            self.assertTrue(self.child.is_multivalue)
            self.assertIsNone(get_unit_memory_update(self.child))

    def test_java_format_detection_uses_parent(self) -> None:
        self.child.extra_flags = "auto-java-messageformat"
        self.child.save(update_fields=["extra_flags"])
        self.set_target(self.parent, "Hello {0}")
        self.configure()
        self.set_target(self.child, "Hello")
        check = JavaMessageFormatCheck()
        self.assertFalse(check.should_skip(self.child))
        self.assertTrue(
            check.check_target_unit(
                [self.parent.target], [self.child.target], self.child
            )
        )
        self.set_target(self.parent, "Hello")
        self.child.refresh_from_db()
        self.child.source = "Canonical {0}"
        self.child.invalidate_checks_cache()
        self.assertTrue(check.should_skip(self.child))

    def test_parent_switch_preserves_both_plural_rules_in_history(self) -> None:
        self.set_target(self.parent, join_plural(["German one", "German many"]))
        self.set_target(
            self.child, join_plural(["Czech one", "Czech few", "Czech many"])
        )
        workflow = self.configure(self.grandchild, self.parent)
        workflow.source_language = self.child.translation.language
        workflow.save()
        change = self.grandchild.change_set.filter(
            action=ActionEvents.SOURCE_CHANGE
        ).latest("pk")
        with patch(
            "weblate.trans.change_display.format_unit_source", wraps=format_unit_source
        ) as render:
            ShowChangeSource(change).get_change_details_fields()
        self.assertEqual(len(render.call_args_list), 2)
        previous, current = (call.kwargs for call in render.call_args_list)
        self.assertEqual(previous["value"], self.parent.target)
        self.assertEqual(previous["language"], self.parent.translation.language)
        self.assertEqual(previous["plural"], self.parent.translation.plural)
        self.assertEqual(current["value"], self.child.target)
        self.assertEqual(current["language"], self.child.translation.language)
        self.assertEqual(current["plural"], self.child.translation.plural)
        self.assertIsNone(current["diff"])

    def test_editor_preserves_previous_plural_metadata(self) -> None:
        self.set_target(
            self.child, join_plural(["Czech one", "Czech few", "Czech many"])
        )
        self.set_target(self.parent, join_plural(["German one", "German many"]))
        workflow = self.configure(self.grandchild, self.child)
        self.set_target(self.grandchild, "Italian translation")
        workflow.source_language = self.parent.translation.language
        workflow.save()
        self.grandchild.refresh_from_db()
        changes = get_source_changes(self.grandchild)
        self.assertEqual(len(changes), 2)
        previous, current = changes[0], changes[1]
        self.assertEqual(previous["language"], self.child.translation.language)
        self.assertEqual(previous["plural"], self.child.translation.plural)
        self.assertEqual(previous["value"], self.child.target)
        self.assertEqual(current["language"], self.parent.translation.language)
        self.assertEqual(current["plural"], self.parent.translation.plural)
        self.assertIsNone(current["diff"])
        rendered = format_unit_source(
            self.grandchild,
            **{key: value for key, value in previous.items() if key != "label"},
        )
        self.assertIn("Czech many", str(rendered))
        # Another parent edit must retain metadata belonging to the original diff.
        self.set_target(self.parent, "Updated German source")
        self.grandchild.refresh_from_db()
        self.assertEqual(get_source_changes(self.grandchild)[0], previous)

    def test_editor_merges_match_effective_sources(self) -> None:
        other = self.child.translation.unit_set.exclude(pk=self.child.pk).first()
        assert other is not None
        parent = self.parent.translation.unit_set.get(id_hash=other.id_hash)
        self.set_target(self.parent, "Shared source")
        self.set_target(parent, "Shared source")
        self.configure()
        self.set_target(self.child, "Translation")
        self.set_target(other, "Different translation")
        other.context = self.child.context
        other.save(only_save=True)
        candidates = get_other_units(self.user, self.child)
        self.assertIn(other, candidates["matching"])
        form = MergeForm(self.user, self.child, {"merge": other.pk})
        self.assertTrue(form.is_valid(), form.errors)
        self.set_target(parent, parent.target, STATE_NEEDS_REWRITING)
        self.assertFalse(
            MergeForm(self.user, self.child, {"merge": other.pk}).is_valid()
        )

        self.set_target(parent, parent.target)
        self.set_target(parent, "Changed source")
        self.set_target(other, "Different translation")
        other.source = self.child.source
        other.save(only_save=True)
        self.assertNotIn(other, get_other_units(self.user, self.child)["matching"])
        self.assertFalse(
            MergeForm(self.user, self.child, {"merge": other.pk}).is_valid()
        )

        self.set_target(self.grandchild, self.parent.target)
        other.translation_parent = self.grandchild
        other.save(only_save=True)
        self.assertNotIn(other, get_other_units(self.user, self.child)["matching"])
        self.assertFalse(
            MergeForm(self.user, self.child, {"merge": other.pk}).is_valid()
        )

    def test_unit_listing_labels_effective_source_language(self) -> None:
        self.set_target(self.parent, "German source")
        self.configure()
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    self.parent.translation.delete()
                self.child.refresh_from_db()
                rendered = render_to_string(
                    "snippets/embed-units.html",
                    {
                        "translation": self.child.translation,
                        "units": [self.child],
                        "search_query": "",
                    },
                )
                header = rendered.split("</thead>", 1)[0]
                self.assertIn("German", header)
                self.assertNotIn("English", header)

    def test_add_term_requires_effective_source_language(self) -> None:
        self.set_target(self.parent, "German source")
        self.configure()
        self.child.refresh_from_db()
        Component.objects.filter(pk=self.component.pk).update(manage_units=True)
        glossaries = Translation.objects.filter(pk=self.child.translation_id)
        data = {
            "translation": self.child.translation_id,
            "source": "German",
            "target": "Czech",
        }
        with patch.object(Translation, "get_glossaries", return_value=glossaries):
            self.assertEqual(get_addable_glossaries(self.child, self.user), ([], []))
        form = TermForm(
            self.child, self.user, data, glossaries=glossaries, filter_permissions=False
        )
        self.assertFalse(form.is_valid())
        self.assertIn("translation", form.errors)
        Component.objects.filter(pk=self.component.pk).update(
            source_language=self.parent.translation.language
        )
        with patch.object(Translation, "get_glossaries", return_value=glossaries):
            choices, _ = get_addable_glossaries(self.child, self.user)
            self.assertEqual(
                [choice.pk for choice in choices], [self.child.translation_id]
            )
        form = TermForm(
            self.child, self.user, glossaries=glossaries, filter_permissions=False
        )
        self.assertEqual(list(form.glossaries), [self.child.translation])

    def test_bulk_workflow_deletion_reconciles_once(self) -> None:
        self.configure()
        self.configure(self.grandchild, self.parent)
        with patch(
            "weblate.trans.models.source.reconcile_project_parents",
            wraps=reconcile_project_parents,
        ) as reconcile:
            WorkflowSetting.objects.filter(project=self.project).delete()
        reconcile.assert_called_once_with(
            self.project.pk,
            language_ids={
                self.child.translation.language_id,
                self.grandchild.translation.language_id,
            },
            using="default",
            batch_checks=True,
        )
        for unit in (self.child, self.grandchild):
            unit.refresh_from_db()
            self.assertIsNone(unit.translation_parent_id)
            self.assertNotEqual(unit.state, STATE_READONLY)
            self.assertNotIn("translation_parent", unit.details)

    def test_missing_source_reconciliation_loads_language_once(self) -> None:
        self.configure()
        language_id = self.parent.translation.language_id
        with patch.object(Language.objects, "get", wraps=Language.objects.get) as get:
            self.parent.translation.delete()
        lookups = [
            call for call in get.call_args_list if call.kwargs.get("pk") == language_id
        ]
        self.assertEqual(len(lookups), 1)
        units = list(self.child.translation.unit_set.all())
        self.assertGreater(len(units), 1)
        self.assertTrue(all(unit.missing_source_snapshot for unit in units))

    def test_missing_source_word_counts_do_not_query_languages(self) -> None:
        self.configure()
        self.parent.translation.delete()
        units = list(self.child.translation.unit_set.all())
        self.assertTrue(all(unit.missing_source_snapshot for unit in units))
        with self.assertNumQueries(0):
            self.assertEqual(
                [unit.effective_source_num_words for unit in units], [0] * len(units)
            )

    def test_disabling_missing_parent_workflow_clears_snapshot(self) -> None:
        workflow = self.configure()
        self.parent.translation.delete()
        self.child = Unit.objects.get(pk=self.child.pk)
        self.assertIn("applied", self.child.details["translation_parent"])
        workflow.delete()
        self.child.refresh_from_db()
        self.assertNotIn("translation_parent", self.child.details)

    def test_missing_source_uses_current_language_metadata(self) -> None:
        self.configure()
        language = self.parent.translation.language
        self.parent.translation.delete()
        self.child.refresh_from_db()
        snapshot = self.child.source_snapshot
        language.code = "de_custom"
        language.name = "Renamed source"
        language.direction = "rtl"
        language.save()

        current = self.child.effective_source_language
        self.assertEqual(current.code, language.code)
        self.assertEqual(current.name, language.name)
        self.assertEqual(current.direction, "rtl")
        data = UnitSerializer(
            self.child, context={"request": RequestFactory().get("/")}
        ).data
        self.assertEqual(data["effective_source_language"], language.code)
        self.assertEqual(self.child.source_snapshot, snapshot)
        self.assertEqual(snapshot.language.code, "de")
        self.assertEqual(snapshot.language.direction, "ltr")

    def test_cannot_delete_configured_source_language(self) -> None:
        workflow = self.configure()
        language = self.parent.translation.language
        self.parent.translation.delete()
        for bulk in (False, True):
            with self.subTest(bulk=bulk), self.assertRaises(ProtectedError):
                if bulk:
                    Language.objects.filter(pk=language.pk).delete()
                else:
                    language.delete()
        workflow.refresh_from_db()
        self.assertEqual(workflow.source_language_id, language.pk)
        workflow.source_language = None
        workflow.save()
        self.child.refresh_from_db()
        self.assertNotIn("translation_parent", self.child.details)
        self.assertNotEqual(self.child.state, STATE_READONLY)
        language.delete()

    def test_move_canonical_language_with_missing_parent(self) -> None:
        workflow = self.configure()
        self.parent.translation.delete()
        old_language = self.component.source_language
        target = Language.objects.get(code="fr")
        Language.objects.move_language(old_language, target)
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.effective_source, "")
        self.assertEqual(
            self.child.effective_source_language, self.parent.translation.language
        )
        workflow.refresh_from_db()
        self.assertEqual(
            workflow.source_language_id, self.parent.translation.language_id
        )

    def check_move_child_language(self, *, configured: bool) -> None:
        self.set_target(self.child, "Child translation")
        self.set_target(self.parent, "", STATE_EMPTY)
        self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        target = Language.objects.auto_get_or_create("cs_CUSTOM")
        if configured:
            self.set_target(self.grandchild, "New source")
            WorkflowSetting.objects.create(
                project=self.project,
                language=target,
                source_language=self.grandchild.translation.language,
            )
        Language.objects.move_language(self.child.translation.language, target)
        child = Unit.objects.get(pk=self.child.pk)
        self.assertEqual(
            child.translation.language_id,
            self.child.translation.language_id if configured else target.pk,
        )
        self.assertEqual(child.translation_parent_id, self.parent.pk)
        self.assertTrue(child.translation_parent_blocked)
        self.assertEqual(child.state, STATE_READONLY)
        self.assertEqual(child.original_state, STATE_NEEDS_REWRITING)
        self.assertEqual(child.effective_source, "")
        workflow = WorkflowSetting.objects.get(
            project=self.project, language=child.translation.language
        )
        self.assertEqual(
            workflow.source_language_id, self.parent.translation.language_id
        )

    def test_move_child_language_to_missing_parent(self) -> None:
        self.set_target(self.child, "Child translation")
        workflow = self.configure()
        target = self.parent.translation.language
        self.parent.translation.delete()
        Language.objects.move_language(self.child.translation.language, target)
        workflow.refresh_from_db()
        self.child.refresh_from_db()
        self.assertEqual(workflow.language_id, target.pk)
        self.assertIsNone(workflow.source_language_id)
        self.assertEqual(self.child.translation.language_id, target.pk)
        self.assertIsNone(self.child.translation_parent_id)
        self.assertFalse(self.child.translation_parent_blocked)
        self.assertNotEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.effective_source, self.child.source)

    def test_move_child_language_preserves_workflow(self) -> None:
        self.check_move_child_language(configured=False)

    def test_move_child_language_with_conflicting_workflow_is_skipped(self) -> None:
        self.check_move_child_language(configured=True)

    def test_move_parent_language(self) -> None:
        self.set_target(self.parent, "Parent source")
        workflow = self.configure()
        target = Language.objects.get(code="fr")
        Language.objects.move_language(self.parent.translation.language, target)
        workflow.refresh_from_db()
        self.child.refresh_from_db()
        self.assertEqual(workflow.source_language_id, target.pk)
        self.assertEqual(self.child.effective_source_language, target)
        self.assertEqual(self.child.effective_source, "Parent source")

    def test_move_parent_language_to_existing_translation(self) -> None:
        self.set_target(self.parent, "German source")
        self.set_target(self.grandchild, "Italian source")
        workflow = self.configure()
        Language.objects.move_language(
            self.parent.translation.language, self.grandchild.translation.language
        )
        workflow.refresh_from_db()
        self.child.refresh_from_db()
        self.assertEqual(
            workflow.source_language_id, self.parent.translation.language_id
        )
        self.assertEqual(self.child.translation_parent_id, self.parent.pk)
        self.assertEqual(self.child.effective_source, "German source")

    def test_move_parent_language_to_child_is_skipped(self) -> None:
        self.set_target(self.parent, "Parent source")
        workflow = self.configure()
        Language.objects.move_language(
            self.parent.translation.language, self.child.translation.language
        )
        workflow.refresh_from_db()
        self.child.refresh_from_db()
        self.assertEqual(
            workflow.source_language_id, self.parent.translation.language_id
        )
        self.assertEqual(self.child.translation_parent_id, self.parent.pk)
        self.assertEqual(self.child.effective_source, "Parent source")

    def test_move_parent_language_rejects_cycle(self) -> None:
        self.configure()
        self.configure(self.grandchild, self.child)
        target = self.grandchild.translation.language
        self.grandchild.translation.delete()
        with self.assertRaises(ValidationError):
            Language.objects.move_language(self.parent.translation.language, target)
        self.parent.translation.refresh_from_db()
        self.assertEqual(self.parent.translation.language.code, "de")

    def test_automatic_translation_preloads_parents(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        translator = AutoTranslate(
            translation=self.child.translation,
            user=self.user,
            q="",
            mode="translate",
            enforce_permissions=False,
        )
        with patch("weblate.trans.autotranslate.fetch_machinery_matches") as fetch:
            translator.fetch_mt([], 80)
        units = fetch.call_args.kwargs["units"]
        self.assertTrue(units)
        with self.assertNumQueries(0):
            for unit in units:
                self.assertEqual(unit.effective_source_language.code, "de")
                unit.get_effective_source_plurals()
                self.assertEqual(unit.effective_source_plural.number, 2)

    def check_automatic_translation_source_change(self, change: str) -> None:
        self.set_target(self.parent, "Parent source")
        self.set_target(self.grandchild, "Parent source")
        workflow = None if change == "enable" else self.configure()
        self.set_target(self.child, "Existing target")
        translator = AutoTranslate(
            translation=self.child.translation,
            user=self.user,
            enforce_permissions=False,
            q="",
            mode="translate",
            unit_ids=[self.child.pk],
        )

        def fetch(
            *, units: list[Unit], **kwargs: object
        ) -> dict[int, UnitMemoryResultDict]:
            self.assertEqual(len(units), 1)
            if change == "text":
                self.set_target(self.parent, "Changed source")
            elif change == "language":
                assert workflow is not None
                workflow.source_language = self.grandchild.translation.language
                workflow.save()
            elif change == "enable":
                self.configure()
            elif change == "blocked":
                self.set_target(self.parent, "Parent source", STATE_FUZZY)
            elif change == "plural":
                Plural.objects.filter(pk=self.parent.translation.plural_id).update(
                    formula="n > 1"
                )
            return {
                self.child.pk: {
                    "translation": ["Provider response"],
                    "quality": [100],
                    "origin": [None],
                }
            }

        with patch(
            "weblate.trans.autotranslate.fetch_machinery_matches", side_effect=fetch
        ):
            translator.process_mt([], 80)
        self.child.refresh_from_db()
        self.assertEqual(
            self.child.target,
            "Provider response" if change == "unchanged" else "Existing target",
        )
        self.assertEqual(translator.updated, int(change == "unchanged"))

    def test_automatic_translation_discards_changed_source(self) -> None:
        self.check_automatic_translation_source_change("text")

    def test_automatic_translation_discards_changed_source_language(self) -> None:
        self.check_automatic_translation_source_change("language")

    def test_automatic_translation_discards_new_workflow(self) -> None:
        self.check_automatic_translation_source_change("enable")

    def test_automatic_translation_discards_blocked_source(self) -> None:
        self.check_automatic_translation_source_change("blocked")

    def test_automatic_translation_discards_changed_plural_rules(self) -> None:
        self.check_automatic_translation_source_change("plural")

    def test_automatic_translation_applies_unchanged_source(self) -> None:
        self.check_automatic_translation_source_change("unchanged")

    def test_edit_conflict_detects_effective_source_changes(self) -> None:
        self.assertEqual(self.child.edit_content_hash, self.child.content_hash)
        self.set_target(self.parent, "Parent source")
        workflow = self.configure()
        self.set_target(self.child, "Child translation")
        canonical_hash = self.child.content_hash
        for change in ("text", "plural", "language", "detach"):
            with self.subTest(change=change):
                form = TranslationForm(self.user, self.child)
                data = {
                    "checksum": form.initial["checksum"],
                    "contentsum": form.initial["contentsum"],
                    "translationsum": form.initial["translationsum"],
                    "initial_state": form.initial["initial_state"],
                    "target_0": "Stale translation",
                    "review": str(STATE_TRANSLATED),
                }
                self.assertTrue(TranslationForm(self.user, self.child, data).is_valid())
                if change == "text":
                    self.set_target(self.parent, "Updated parent")
                elif change == "plural":
                    plural = self.parent.translation.plural
                    plural.formula = "n > 1"
                    plural.save()
                elif change == "language":
                    self.set_target(self.grandchild, self.parent.target)
                    workflow.source_language = self.grandchild.translation.language
                    workflow.save()
                else:
                    workflow.delete()
                self.child.refresh_from_db()
                self.assertEqual(self.child.content_hash, canonical_hash)
                form = TranslationForm(self.user, self.child, data)
                self.assertFalse(form.is_valid())
                self.assertIn(
                    "The source string has changed meanwhile.",
                    str(form.non_field_errors()),
                )

    def test_api_previous_effective_source(self) -> None:
        self.set_target(self.parent, "Old parent")
        self.configure()
        self.set_target(self.child, "Child translation")
        self.set_target(self.parent, "New parent")
        self.child.refresh_from_db()
        serializer = UnitSerializer(
            self.child, context={"request": RequestFactory().get("/")}
        )
        self.assertEqual(serializer.data["effective_previous_source"], ["Old parent"])
        self.assertEqual(serializer.data["effective_source"], ["New parent"])
        self.assertEqual(serializer.data["previous_source"], "")

    def test_canonical_source_and_api(self) -> None:
        source_id, source, identity = (
            self.child.source_unit_id,
            self.child.source,
            self.child.id_hash,
        )
        self.set_target(self.parent, "Hallo, Welt!")
        self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.source_unit_id, source_id)
        self.assertEqual(self.child.source, source)
        self.assertEqual(self.child.id_hash, identity)
        self.assertEqual(self.child.translation_parent_id, self.parent.pk)
        self.assertEqual(self.child.effective_source, self.parent.target)
        self.assertEqual(self.child.effective_source_language.code, "de")
        data = UnitSerializer(
            self.child, context={"request": RequestFactory().get("/")}
        ).data
        self.assertEqual(data["source"], [source])
        self.assertEqual(data["effective_source"], [self.parent.target])
        self.assertEqual(data["effective_source_language"], "de")
        self.assertTrue(data["source_unit"].endswith(f"/{source_id}/"))
        self.assertTrue(data["translation_parent"].endswith(f"/{self.parent.pk}/"))

    def test_parent_readiness(self) -> None:
        self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.original_state, STATE_EMPTY)
        self.set_target(self.parent, "Hallo")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_EMPTY)
        self.set_target(self.parent, "Hallo", STATE_NEEDS_REWRITING)
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.set_target(self.parent, "Hallo", STATE_APPROVED)
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_EMPTY)

    def test_text_invalidation_and_revert(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        self.set_target(self.parent, "Guten Tag")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(self.child.target, "Ahoj")
        self.assertEqual(self.child.effective_previous_source, "Hallo")
        self.assertEqual(self.child.previous_source, "")
        self.set_target(self.parent, "Hallo")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_TRANSLATED)

    def test_descendant_readiness_without_text_change(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        self.configure(self.grandchild, self.child)
        self.set_target(self.grandchild, "Ciao")
        self.set_target(self.parent, "Guten Tag")
        self.grandchild.refresh_from_db()
        self.assertEqual(self.grandchild.state, STATE_READONLY)
        self.assertEqual(self.grandchild.effective_source, "Ahoj")
        self.assertEqual(self.grandchild.original_state, STATE_TRANSLATED)
        self.set_target(self.child, "Dobrý den")
        self.grandchild.refresh_from_db()
        self.assertEqual(self.grandchild.state, STATE_NEEDS_REWRITING)
        self.assertEqual(self.grandchild.effective_source, "Dobrý den")

    def test_parent_removal_preserves_children(self) -> None:
        self.set_target(self.parent, "Hallo")
        setting = self.configure()
        self.set_target(self.child, "Ahoj")
        Unit.objects.filter(pk=self.parent.pk).delete()
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.effective_source, "")
        self.assertEqual(self.child.target, "Ahoj")
        self.assertEqual(self.child.state, STATE_READONLY)
        setting.refresh_from_db()
        self.assertIsNotNone(setting.source_language_id)

    def test_missing_unit_and_later_creation(self) -> None:
        identity = self.parent.id_hash
        translation = self.parent.translation
        self.parent.delete()
        self.configure()
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        parent = Unit.objects.create(
            translation=translation,
            id_hash=identity,
            source_unit=self.child.source_unit,
            source=self.child.source,
            target="Hallo",
            state=STATE_TRANSLATED,
            original_state=STATE_TRANSLATED,
            position=1,
        )
        self.child.refresh_from_db()
        self.assertEqual(self.child.translation_parent_id, parent.pk)

    def test_remove_workflow(self) -> None:
        setting = self.configure()
        WorkflowSetting.objects.filter(pk=setting.pk).delete()
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.state, STATE_EMPTY)

    def test_duplicate_source_workflow_rejected(self) -> None:
        self.configure()
        for source in (None, self.parent.translation.language):
            with self.subTest(source=source), self.assertRaises(ValidationError):
                WorkflowSetting.objects.create(
                    project=self.project,
                    language=self.child.translation.language,
                    source_language=source,
                )
        self.assertEqual(self.project.workflowsetting_set.count(), 1)

    def test_custom_source_rejects_legacy_duplicates(self) -> None:
        workflows = [
            WorkflowSetting.objects.create(
                project=self.project, language=self.child.translation.language
            )
            for _ in range(2)
        ]
        workflows[0].source_language = self.parent.translation.language
        with self.assertRaises(ValidationError):
            workflows[0].save()
        self.assertEqual(self.project.workflowsetting_set.count(), 2)
        self.assertFalse(
            self.project.workflowsetting_set.filter(
                source_language__isnull=False
            ).exists()
        )

    def test_component_source_language_reconciles_workflow(self) -> None:
        self.set_target(self.parent, "Parent")
        self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.translation_parent_id, self.parent.pk)
        self.component.source_language = self.parent.translation.language
        self.component.save(update_fields=["source_language"])
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.effective_source, self.child.source)
        self.assertEqual(
            self.child.effective_source_language, self.component.source_language
        )

    def test_parent_terminology_metadata_invalidates_snapshot(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(file_format="csv-multi")
        self.component.file_format = "csv-multi"
        self.set_target(self.parent, "Parent")
        self.configure()
        self.set_target(self.child, "Child")
        self.parent.refresh_from_db()
        self.parent.details["tbx_terms"] = {
            "target": [
                {
                    "text": "Parent",
                    "id": None,
                    "administrative_status": "preferred",
                    "notes": [],
                }
            ]
        }
        self.parent.save()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)
        applied = self.child.details["translation_parent"]["applied"]
        self.assertEqual(applied["terms"][0]["administrative_status"], "preferred")
        snapshot = self.child.source_snapshot
        self.parent.details["tbx_terms"]["target"][0]["administrative_status"] = (
            "forbidden"
        )
        self.assertEqual(snapshot.terms[0]["administrative_status"], "preferred")

    def test_validation(self) -> None:
        self.configure()
        for language, source, project in (
            (
                self.parent.translation.language,
                self.child.translation.language,
                self.project,
            ),
            (
                self.child.translation.language,
                self.child.translation.language,
                self.project,
            ),
            (
                self.child.translation.language,
                Language.objects.get(code="fr"),
                self.project,
            ),
            (self.child.translation.language, self.parent.translation.language, None),
        ):
            with (
                self.subTest(language=language, source=source, project=project),
                self.assertRaises(ValidationError),
            ):
                WorkflowSetting(
                    language=language, source_language=source, project=project
                ).clean()

    def test_three_language_cycle(self) -> None:
        self.configure()
        self.configure(self.parent, self.grandchild)
        with self.assertRaises(ValidationError):
            self.configure(self.grandchild, self.child)

    def test_global_form(self) -> None:
        self.assertNotIn("source_language", WorkflowSettingForm().fields)
        form = WorkflowSettingForm(
            project=self.project, language=self.child.translation.language
        )
        choices = cast(
            "forms.ModelChoiceField", form.fields["source_language"]
        ).queryset
        assert choices is not None
        self.assertIn(self.parent.translation.language, choices)
        self.assertNotIn(self.child.translation.language, choices)

    def test_form_validates_new_instance(self) -> None:
        form = WorkflowSettingForm(
            {
                "workflow-enable": "1",
                "workflow-source_language": self.parent.translation.language_id,
                "workflow-suggestion_autoaccept": "0",
            },
            project=self.project,
            language=self.child.translation.language,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.child.refresh_from_db()
        self.assertEqual(self.child.translation_parent_id, self.parent.pk)

    def test_plural_parent(self) -> None:
        parent = self.parent.translation.unit_set.get(source__startswith="Orangutan")
        child = self.child.translation.unit_set.get(id_hash=parent.id_hash)
        self.set_target(parent, "Affe\x1e\x1eAffen")
        self.configure(child, parent)
        child.refresh_from_db()
        self.assertEqual(child.get_effective_source_plurals(), ["Affe", "Affen"])
        self.assertEqual(child.effective_source_plural, parent.translation.plural)
        self.assertEqual(child.get_source_plurals(), parent.get_source_plurals())

    def test_missing_plurals_with_single_form_parent(self) -> None:
        japanese = Language.objects.get(code="ja")
        Translation.objects.filter(pk=self.parent.translation_id).update(
            language=japanese, plural=japanese.plural
        )
        parent = Unit.objects.get(
            translation_id=self.parent.translation_id, source__startswith="Orangutan"
        )
        child = self.child.translation.unit_set.get(id_hash=parent.id_hash)
        self.set_target(parent, "オランウータン")
        self.configure(child, parent)
        self.set_target(child, "Orangutan")
        child = Unit.objects.get(pk=child.pk)
        self.assertEqual(child.get_effective_source_plurals(), ["オランウータン"])
        self.assertEqual(child.get_target_plurals(), ["Orangutan", "", ""])
        self.assertTrue(child.check_set.filter(name="plurals").exists())

        self.set_target(child, join_plural(["Orangutan", "Orangutani", "Orangutanů"]))
        self.assertFalse(child.check_set.filter(name="plurals").exists())

    def test_parent_change_invalidates_ai_diagnostics(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        self.child.refresh_from_db()
        self.child.check_set.create(
            name="ai_accuracy",
            metadata={
                "fingerprint": evaluation_fingerprint(self.child),
                "issues": [{"severity": "minor", "explanation": "Old source issue"}],
            },
        )
        self.child.invalidate_checks_cache()
        self.child.run_checks()
        self.assertTrue(self.child.check_set.filter(name="ai_accuracy").exists())
        self.set_target(self.parent, "Guten Tag")
        self.assertFalse(self.child.check_set.filter(name="ai_accuracy").exists())

    def test_parent_language_invalidates_ai_fingerprint(self) -> None:
        self.set_target(self.parent, "Identical source")
        self.set_target(self.grandchild, "Identical source")
        workflow = self.configure()
        self.set_target(self.child, "Ahoj")
        self.child.refresh_from_db()
        fingerprint = evaluation_fingerprint(self.child)
        workflow.source_language = self.grandchild.translation.language
        workflow.save()
        self.child.refresh_from_db()
        self.assertEqual(self.child.effective_source, "Identical source")
        self.assertNotEqual(evaluation_fingerprint(self.child), fingerprint)

    def test_space_fixups_use_parent(self) -> None:
        self.configure()
        for check in (BeginSpaceCheck(), EndSpaceCheck()):
            for source, target in (("  Hallo  ", "Ahoj"), ("Hallo", "  Ahoj  ")):
                with self.subTest(check=check.check_id, source=source):
                    self.set_target(self.parent, source)
                    self.set_target(self.child, target)
                    self.child.refresh_from_db()
                    self.assertTrue(check.check_single(source, target, self.child))
                    fixups = check.get_fixup(self.child)
                    assert fixups is not None
                    for item in fixups:
                        assert item[0] == "regex"
                        _kind, pattern, replacement, _flags = item
                        target = re.sub(pattern, replacement, target)
                    self.assertFalse(check.check_single(source, target, self.child))

    @override_settings(LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH=True)
    def test_length_limit_uses_parent(self) -> None:
        self.set_target(self.parent, "Langer deutscher Ausgangstext " * 10)
        self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.get_max_length(), len(self.parent.target) * 10)
        self.child.extra_flags = "max-length:50"
        self.child.save(update_fields=["extra_flags"])
        child = Unit.objects.get(pk=self.child.pk)
        self.assertEqual(child.get_max_length(), 50)

    def test_search_plural_uses_effective_source(self) -> None:
        self.configure()
        self.set_target(self.parent, join_plural(["One", "Many"]))
        units = self.child.translation.unit_set
        self.assertTrue(units.search("has:plural").filter(pk=self.child.pk).exists())
        Unit.objects.filter(pk=self.child.pk).update(
            source=join_plural(["Canonical one", "Canonical many"])
        )
        self.set_target(self.parent, "Single parent")
        self.assertFalse(units.search("has:plural").filter(pk=self.child.pk).exists())

    def test_plain_search_keeps_canonical_fast_path(self) -> None:
        for query in (
            "Hello",
            "source:Hello",
            "has:plural",
            "NOT Hello OR source:world",
        ):
            with self.subTest(query=query):
                queryset = Unit.objects.filter(
                    translation__component=self.component
                ).search(query, project=self.project)
                sql = str(queryset.query)
                self.assertNotIn(
                    "translation_parent", sql.rsplit(" WHERE ", maxsplit=1)[-1]
                )
                self.assertNotIn('JOIN "trans_unit"', sql)

    def test_search_uses_effective_source_state(self) -> None:
        assert self.child.source_unit_id is not None
        Unit.objects.filter(pk=self.child.source_unit_id).update(state=STATE_TRANSLATED)
        self.set_target(self.parent, "Parent source", STATE_FUZZY)
        workflow = self.configure()
        units = Unit.objects.filter(pk=self.child.pk)
        for project in (None, self.project):
            with self.subTest(project=project):
                self.assertTrue(
                    units.search("source_state:needs-editing", project=project).exists()
                )
                self.assertFalse(
                    units.search("source_state:translated", project=project).exists()
                )
                self.assertTrue(
                    units.search("source_state:<translated", project=project).exists()
                )
        self.parent.translation.delete()
        self.assertFalse(units.search("source_state:needs-editing").exists())
        self.assertFalse(units.search("source_state:translated").exists())
        workflow.delete()
        self.assertTrue(units.search("source_state:translated").exists())

    def test_source_state_search_keeps_canonical_fast_path(self) -> None:
        queryset = Unit.objects.search("source_state:translated", project=self.project)
        self.assertNotIn(
            "translation_parent", str(queryset.query).rsplit(" WHERE ", maxsplit=1)[-1]
        )

    def test_source_changed_search_uses_parent_date(self) -> None:
        self.set_target(self.parent, "Parent source")
        workflow = self.configure()
        assert self.child.source_unit is not None
        old = datetime(2020, 1, 1, tzinfo=UTC)
        recent = datetime(2026, 1, 1, tzinfo=UTC)
        units = Unit.objects.filter(pk=self.child.pk)
        for project in (None, self.project):
            with self.subTest(project=project):
                Unit.objects.filter(pk=self.child.source_unit.pk).update(
                    last_updated=old
                )
                Unit.objects.filter(pk=self.parent.pk).update(last_updated=recent)
                self.assertTrue(
                    units.search("source_changed:>2025-01-01", project=project).exists()
                )
                Unit.objects.filter(pk=self.child.source_unit.pk).update(
                    last_updated=recent
                )
                Unit.objects.filter(pk=self.parent.pk).update(last_updated=old)
                self.assertFalse(
                    units.search("source_changed:>2025-01-01", project=project).exists()
                )
                self.assertTrue(
                    units.search("source_changed:2020", project=project).exists()
                )
        self.parent.translation.delete()
        self.assertFalse(units.search("source_changed:2020").exists())
        workflow.delete()
        self.assertTrue(units.search("source_changed:>2025-01-01").exists())

    def test_source_changed_search_keeps_canonical_fast_path(self) -> None:
        queryset = Unit.objects.search("source_changed:2020", project=self.project)
        self.assertNotIn(
            "translation_parent", str(queryset.query).rsplit(" WHERE ", maxsplit=1)[-1]
        )

    def test_custom_propagated_check_receives_effective_source(self) -> None:
        class CustomCheck(TargetCheck):
            check_id = "custom_source_check"
            propagates = "source"

            def check_target_unit(
                self, sources: list[str], targets: list[str], unit: Unit
            ) -> bool:
                return sources == ["Parent source"]

        self.set_target(self.parent, "Parent source")
        self.configure()
        self.set_target(self.child, "Child target")
        custom = CustomCheck()
        with (
            patch.dict(CHECKS.data, {custom.check_id: custom}),
            patch.dict(CHECKS.target, {custom.check_id: custom}),
        ):
            self.child.run_checks()
            self.assertTrue(self.child.check_set.filter(name=custom.check_id).exists())
            self.child.check_set.filter(name=custom.check_id).delete()
            with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
                schedule_propagated_checks(self.child, {custom.check_id})
            self.assertTrue(self.child.check_set.filter(name=custom.check_id).exists())

    def test_readonly_parent_underlying_state_change_propagates(self) -> None:
        self.set_target(self.parent, "Parent", STATE_READONLY)
        self.configure()
        self.parent.original_state = STATE_FUZZY
        self.parent.save(update_fields=["original_state"])
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertTrue(self.child.translation_parent_blocked)
        self.parent.original_state = STATE_TRANSLATED
        self.parent.save(update_fields=["original_state"])
        self.child.refresh_from_db()
        self.assertFalse(self.child.translation_parent_blocked)
        self.assertNotEqual(self.child.state, STATE_READONLY)

    def test_failed_write_preserves_dependency_blocking(self) -> None:
        self.set_target(self.parent, "Parent")
        self.configure()
        self.set_target(self.child, "Child")
        self.configure(self.grandchild, self.child)
        self.set_target(self.parent, "", STATE_EMPTY)
        child = Unit.objects.get(pk=self.child.pk)
        child.translation._mark_failed_unit(child)  # ruff: ignore[private-member-access]
        child.refresh_from_db()
        self.grandchild.refresh_from_db()
        self.assertEqual(child.state, STATE_READONLY)
        self.assertEqual(child.original_state, STATE_FUZZY)
        self.assertTrue(child.translation_parent_blocked)
        self.assertTrue(self.grandchild.translation_parent_blocked)

    def test_search_uses_effective_source(self) -> None:
        self.set_target(self.parent, "Elterntext")
        self.configure()
        units = self.child.translation.unit_set
        for query in (
            "Elterntext",
            "source:Elterntext",
            "source:=Elterntext",
            'source:r"^Eltern"',
        ):
            with self.subTest(query=query):
                self.assertIn(self.child, units.search(query, parser="unit"))
        self.assertNotIn(self.child, units.search("source:Hello", parser="unit"))
        self.assertNotIn(
            self.child, units.search("NOT source:Elterntext", parser="unit")
        )
        self.assertIn(
            self.grandchild,
            self.grandchild.translation.unit_set.search("source:Hello", parser="unit"),
        )

    def test_suggestion_checks_use_parent(self) -> None:
        self.child.extra_flags = "python-format"
        self.child.save(update_fields=["extra_flags"])
        self.set_target(self.parent, "Hallo %(parent)s")
        self.configure()
        self.child.refresh_from_db()
        suggestion = Suggestion(unit=self.child, target="Ahoj", user=self.user)
        self.assertIn(
            "python_format", [check.name for check in suggestion.get_checks()]
        )
        suggestion.target = "Ahoj %(parent)s"
        self.assertNotIn(
            "python_format", [check.name for check in suggestion.get_checks()]
        )

    def test_blocked_memory_stays_pending(self) -> None:
        self.project.translation_review = False
        self.project.save(update_fields=["translation_review"])
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        for text in ("Hallo", "Geänderter Text"):
            with self.subTest(text=text):
                self.set_target(self.parent, text, STATE_NEEDS_REWRITING)
                self.child.refresh_from_db()
                self.assertEqual(self.child.state, STATE_READONLY)
                payload = get_unit_memory_update(self.child)
                assert payload is not None
                self.assertEqual(
                    get_memory_status(self.project, payload["unit_state"]),
                    Memory.STATUS_PENDING,
                )
                self.set_target(self.parent, text)
        self.set_target(self.child, "Aktualizováno")
        payload = get_unit_memory_update(self.child)
        assert payload is not None
        self.assertEqual(
            get_memory_status(self.project, payload["unit_state"]), Memory.STATUS_ACTIVE
        )

    def test_historical_source_uses_canonical_metadata(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.child.refresh_from_db()
        with patch(
            "weblate.trans.formatting.format_translation", return_value=""
        ) as render:
            format_unit_source(self.child, value=self.child.source)
        self.assertEqual(
            render.call_args.kwargs["language"], self.component.source_language
        )
        self.assertEqual(
            render.call_args.kwargs["plural"], self.child.source_unit.translation.plural
        )

    def test_source_history_preserves_empty_parent(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        self.set_target(self.parent, "", STATE_EMPTY)
        change = self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest(
            "pk"
        )
        with patch(
            "weblate.trans.change_display.format_unit_source", wraps=format_unit_source
        ) as render:
            fields = ShowChangeSource(change).get_change_details_fields()
        self.assertEqual(render.call_args.kwargs["value"], "")
        self.assertNotIn(self.child.source.strip(), fields[0]["content"])
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)

    def test_parent_history_retains_source_language(self) -> None:
        self.set_target(self.parent, "Hallo")
        workflow = self.configure()
        self.set_target(self.parent, "Guten Tag")
        change = self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest(
            "pk"
        )
        workflow.delete()
        change.refresh_from_db()
        with patch(
            "weblate.trans.change_display.format_unit_source", wraps=format_unit_source
        ) as render:
            ShowChangeSource(change).get_change_details_fields()
        self.assertEqual(
            render.call_args.kwargs["language"], self.parent.translation.language
        )
        self.assertEqual(
            render.call_args.kwargs["plural"], self.parent.translation.plural
        )

    def test_snapshots_preserve_rtl_source_rendering(self) -> None:
        arabic = Language.objects.get(code="ar")
        Translation.objects.filter(pk=self.parent.translation_id).update(
            language=arabic, plural=arabic.plural
        )
        self.parent = Unit.objects.get(pk=self.parent.pk)
        self.set_target(self.parent, "مصدر 123!")
        workflow = self.configure()
        self.set_target(self.child, "Child translation")
        target_change = self.child.generate_change(
            self.user, self.user, ActionEvents.CHANGE, check_new=False
        )
        self.set_target(self.grandchild, "Italian source")
        workflow.source_language = self.grandchild.translation.language
        workflow.save()
        self.child.refresh_from_db()

        sources = get_source_changes(self.child)
        self.assertEqual(len(sources), 2)
        previous, current = sources[0], sources[1]
        self.assertEqual(previous["language"].direction, "rtl")
        self.assertEqual(current["language"].direction, "ltr")
        source_change = self.child.change_set.filter(
            action=ActionEvents.SOURCE_CHANGE
        ).latest("pk")
        fields = ShowChangeSource(source_change).get_change_details_fields()
        self.assertIn('dir="rtl"', fields[0]["content"])
        self.assertIn('dir="ltr"', fields[1]["content"])
        target_change.refresh_from_db()
        fields = ShowChangeContent(target_change).get_change_details_fields()
        self.assertIn('dir="rtl"', fields[0]["content"])

    def test_format_description_uses_parent(self) -> None:
        self.child.extra_flags = "python-format"
        self.child.save(update_fields=["extra_flags"])
        self.set_target(self.parent, "Hallo %(parent)s")
        self.configure()
        self.set_target(self.child, "Ahoj %(target)s")
        check = self.child.check_set.get(name="python_format")
        description = str(check.get_description())
        self.assertIn("%(parent)s", description)
        self.assertIn("%(target)s", description)

    def test_duplicate_description_uses_parent(self) -> None:
        self.set_target(self.parent, "parent parent")
        self.configure()
        self.set_target(self.child, "parent parent target target")
        check = self.child.check_set.get(name="duplicate")
        description = str(check.get_description())
        self.assertIn("<code>target</code>", description)
        self.assertNotIn("<code>parent</code>", description)

    def test_llm_project_example_uses_parent(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        self.child.refresh_from_db()
        self.assertEqual(
            BaseLLMTranslation._get_project_example_source_plurals(  # ruff: ignore[private-member-access]
                self.child, "de"
            ),
            ["Hallo"],
        )
        self.assertEqual(
            BaseLLMTranslation._get_project_example_source_plurals(  # ruff: ignore[private-member-access]
                self.child, "en"
            ),
            self.child.get_source_plurals(),
        )

    def test_deepl_glossary_uses_parent_language(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.child.refresh_from_db()
        machine = DeepLTranslation({"key": "test", "url": "https://api.deepl.com/"})
        glossary_name = machine.glossary_name_format.format(
            project=self.project.pk,
            source_language="DE",
            target_language="CS",
            checksum=machine.tsv_checksum("Hallo\tAhoj"),
        )
        with (
            patch.object(machine, "is_glossary_supported", return_value=True),
            patch.object(
                machine,
                "get_glossaries",
                side_effect=[{}, {glossary_name: "new-glossary"}],
            ),
            patch.object(machine, "create_glossary") as create,
            patch(
                "weblate.glossary.models.get_glossary_tsv", return_value="Hallo\tAhoj"
            ) as tsv,
        ):
            machine.get_glossary_id("DE", "CS", self.child)
        tsv.assert_called_once_with(
            self.child.translation, source_language=self.parent.translation.language
        )
        self.assertEqual(create.call_args.args[:2], ("DE", "CS"))
        self.assertEqual(create.call_args.args[3], "Hallo\tAhoj")

    def test_machinery_source_selection_survives_provider_code_mapping(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        unit = Unit.objects.get(pk=self.child.pk)
        secondary = self.grandchild.translation.language
        unit.translation.component.secondary_language = secondary
        machine = DeepLTranslation({"key": "test", "url": "https://api.deepl.com/"})
        for selection, language, kwargs in (
            (
                SourceLanguageChoices.AUTO,
                unit.effective_source_language,
                {"source_language": unit.effective_source_language},
            ),
            (
                SourceLanguageChoices.SOURCE,
                unit.translation.component.source_language,
                {},
            ),
            (SourceLanguageChoices.SECONDARY, secondary, {}),
        ):
            with (
                self.subTest(selection=selection),
                patch.object(machine, "map_language_code", return_value="DE"),
                patch(
                    "weblate.glossary.models.get_glossary_tsv", return_value="a\tb"
                ) as tsv,
            ):
                machine.settings["source_language"] = selection
                self.assertEqual(machine.get_unit_source_language(unit), language)
                machine.get_glossary_tsv("DE", unit)
                tsv.assert_called_once_with(unit.translation, **kwargs)
                tsv.reset_mock()
                machine.get_glossary_cache_part(unit)
                tsv.assert_called_once_with(unit.translation, **kwargs)

    def test_machinery_search_honors_source_selection(self) -> None:
        self.set_target(self.parent, "Parent source")
        self.configure()
        self.child.refresh_from_db()
        secondary = self.grandchild.translation.language
        self.child.translation.component.secondary_language = secondary
        machine = DeepLTranslation({"key": "test", "url": "https://api.deepl.com/"})
        for selection, language in (
            (SourceLanguageChoices.AUTO, self.parent.translation.language),
            (SourceLanguageChoices.SOURCE, self.component.source_language),
            (SourceLanguageChoices.SECONDARY, secondary),
        ):
            machine.settings["source_language"] = selection
            for asynchronous in (False, True):
                with (
                    self.subTest(selection=selection, asynchronous=asynchronous),
                    patch.object(
                        machine,
                        "get_languages",
                        return_value=(language.code.upper(), "CS"),
                    ) as languages,
                    patch.object(machine, "account_usage"),
                    patch.object(
                        machine, "_translate_sources", return_value=[[]]
                    ) as translate,
                    patch.object(
                        machine,
                        "_atranslate_sources",
                        new_callable=AsyncMock,
                        return_value=[[]],
                    ) as atranslate,
                ):
                    if asynchronous:
                        result = async_to_sync(machine.asearch)(
                            self.child, "Query", self.user
                        )
                        atranslate.assert_awaited_once_with(
                            language.code.upper(),
                            "CS",
                            [("Query", self.child)],
                            self.user,
                            threshold=10,
                        )
                    else:
                        result = machine.search(self.child, "Query", self.user)
                        translate.assert_called_once_with(
                            language.code.upper(),
                            "CS",
                            [("Query", self.child)],
                            self.user,
                            threshold=10,
                        )
                    self.assertEqual(result, [])
                    languages.assert_called_once_with(
                        language, self.child.translation.language
                    )

    def test_machinery_explicit_sources_work_with_missing_parent(self) -> None:
        self.client.force_login(self.user)
        self.set_target(self.grandchild, "Secondary source")
        self.configure()
        self.parent.translation.delete()
        self.child.refresh_from_db()
        self.child.translation.component.secondary_language = (
            self.grandchild.translation.language
        )
        self.child.translation.component.save(update_fields=["secondary_language"])
        for selection, language, source in (
            (
                SourceLanguageChoices.SOURCE,
                self.component.source_language,
                self.child.source,
            ),
            (
                SourceLanguageChoices.SECONDARY,
                self.grandchild.translation.language,
                "Secondary source",
            ),
        ):
            config: SettingsDict = {
                "key": "test",
                "url": "https://api.deepl.com/",
                "source_language": selection,
            }
            machine = DeepLTranslation(config)
            with (
                self.subTest(selection=selection),
                patch.object(
                    machine, "get_languages", return_value=(language.code, "cs")
                ) as languages,
                patch.object(machine, "account_usage"),
            ):
                prepared = machine._prepare_translate(self.child)  # ruff: ignore[private-member-access]
                self.assertIsNotNone(prepared)
                self.assertEqual(prepared[2], [(source, self.child)])
                languages.assert_called_once_with(
                    language, self.child.translation.language
                )
            with (
                self.subTest(selection=selection, path="views"),
                patch(
                    "weblate.machinery.views.MACHINERY",
                    {"test-source": DeepLTranslation},
                ),
                patch.object(
                    DeepLTranslation, "translate", return_value=[[]]
                ) as sync_translate,
                patch.object(
                    DeepLTranslation,
                    "atranslate",
                    new_callable=AsyncMock,
                    return_value=[[]],
                ) as async_translate,
            ):
                MachineryInstallation.objects.update_or_create(
                    engine="test-source",
                    project=self.child.translation.component.project,
                    defaults={"configuration": config},
                )
                request = cast("AuthenticatedHttpRequest", RequestFactory().post("/"))
                request.user = self.user
                response = handle_machinery(request, "test-source", self.child)
                self.assertEqual(response.status_code, 200)
                sync_translate.assert_called_once()
                response = self.client.post(
                    reverse(
                        "js-translate",
                        kwargs={"unit_id": self.child.pk, "service": "test-source"},
                    )
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["responseStatus"], 200)
                async_translate.assert_awaited_once()
        machine.settings["source_language"] = SourceLanguageChoices.AUTO
        self.assertIsNone(machine._prepare_translate(self.child))  # ruff: ignore[private-member-access]

    def test_machinery_excludes_blocked_secondary_source(self) -> None:
        self.set_target(self.parent, "Ready source")
        self.configure(self.grandchild, self.parent)
        self.set_target(self.grandchild, "Secondary source", STATE_READONLY)
        unit = self.child
        secondary = self.grandchild.translation.language
        unit.translation.component.secondary_language = secondary
        machine = DeepLTranslation({"key": "test", "url": "https://api.deepl.com/"})
        machine.settings["source_language"] = SourceLanguageChoices.SECONDARY

        for blocked in (False, True):
            if blocked:
                self.parent.translation.delete()
            with (
                self.subTest(blocked=blocked),
                patch.object(machine, "get_languages", return_value=("IT", "CS")),
                patch.object(machine, "account_usage"),
                patch.object(
                    machine, "_translate_sources", return_value=[[]]
                ) as translate,
            ):
                expected = [] if blocked else [("Secondary source", unit)]
                prepared = machine._prepare_translate(unit)  # ruff: ignore[private-member-access]
                self.assertIsNotNone(prepared)
                self.assertEqual(prepared[2], expected)
                unit.machinery = {}
                machine.batch_translate([unit])
                self.assertEqual(translate.call_args.args[2], expected)

    def test_parent_glossary_cache_is_invalidated(self) -> None:
        self.configure()
        key = self.project.get_glossary_tsv_cache_key(
            self.parent.translation.language, self.child.translation.language
        )
        cache.set(key, "stale glossary", 3600)
        self.project.invalidate_glossary_cache()
        self.assertNotEqual(
            key,
            self.project.get_glossary_tsv_cache_key(
                self.parent.translation.language, self.child.translation.language
            ),
        )
        self.assertIsNone(cache.get(key))

    def test_parent_changes_schedule_memory_update(self) -> None:
        self.set_target(self.parent, self.child.source)
        self.set_target(self.child, "Ahoj")
        with patch("weblate.memory.tasks.schedule_memory_updates") as schedule:
            self.configure()
            payload = next(
                payload
                for call in schedule.call_args_list
                for payload in call.args[0]
                if payload["target"] == "Ahoj"
            )
            self.assertEqual(
                payload["source_language_id"], self.parent.translation.language_id
            )
            self.assertEqual(payload["source"], self.child.source)
            self.assertEqual(payload["unit_state"], STATE_NEEDS_REWRITING)
            self.set_target(self.child, "Ahoj")
            schedule.reset_mock()
            self.set_target(self.parent, "Hallo")
            payload = next(
                payload
                for call in schedule.call_args_list
                for payload in call.args[0]
                if payload["target"] == "Ahoj"
            )
            self.assertEqual(payload["source"], "Hallo")
            self.assertEqual(payload["unit_state"], STATE_NEEDS_REWRITING)

    def test_memory_rebuild_prefetches_parent(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        updates = []

        def payload(
            unit: Unit, user: User | None, component: Component, project: Project
        ) -> MemoryUpdatePayload | None:
            if unit.translation_parent_id:
                with self.assertNumQueries(0):
                    source = unit.effective_source
                    self.assertEqual(unit.effective_source_language.code, "de")
                if unit.pk == self.child.pk:
                    self.assertEqual(source, "Hallo")
                updates.append(unit.pk)
            return get_unit_memory_update(unit, user, component, project)

        with (
            patch("weblate.memory.tasks.get_unit_memory_update", side_effect=payload),
            patch("weblate.memory.tasks.schedule_memory_updates"),
        ):
            import_memory(self.project.pk, self.component.pk)
        self.assertIn(self.child.pk, updates)

    def test_secondary_languages_are_not_mutated(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.child.refresh_from_db()
        language_id = self.parent.translation.language_id
        self.user.profile.__dict__["secondary_language_ids"] = {language_id}
        self.assertEqual(self.child.get_secondary_units(self.user), [])
        self.assertEqual(self.user.profile.secondary_language_ids, {language_id})
        self.assertIn(self.parent, self.grandchild.get_secondary_units(self.user))

    def test_source_badges_preload_languages(self) -> None:
        self.configure()
        self.configure(self.grandchild, self.parent)
        self.project.project_languages.preload_workflow_settings()
        with self.assertNumQueries(0):
            for language in (
                self.child.translation.language,
                self.grandchild.translation.language,
            ):
                workflow = self.project.project_languages[language].workflow_settings
                self.assertEqual(workflow.source_language.code, "de")

    def test_source_badges_cache_missing_translations(self) -> None:
        workflow = self.configure()
        self.configure(self.grandchild, self.parent)
        self.parent.translation.delete()
        self.client.force_login(self.user)
        response = self.client.get(self.component.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        translations = [
            translation
            for translation in response.context["translations"]
            if translation.pk
            in {self.child.translation_id, self.grandchild.translation_id}
        ]
        self.assertEqual(len(translations), 2)
        with self.assertNumQueries(0):
            for translation in translations:
                self.assertIsNone(translation.effective_source_translation)
                self.assertEqual(translation.effective_source_language.code, "de")
        workflow.delete()
        child = next(t for t in translations if t.pk == self.child.translation_id)
        with source_operation(child.component):
            self.assertEqual(
                child.effective_source_translation, self.component.source_translation
            )

    def test_memory_uses_parent_language(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        self.child.refresh_from_db()
        update = get_unit_memory_update(self.child, self.user)
        assert update is not None
        self.assertEqual(update["source"], "Hallo")
        self.assertEqual(
            update["source_language_id"], self.parent.translation.language_id
        )

    def test_independent_readonly(self) -> None:
        self.child.extra_flags = "read-only"
        self.child.state = STATE_READONLY
        self.child.save()
        self.configure()
        self.set_target(self.parent, "Hallo")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)

    def test_format_readonly_survives_parent_changes(self) -> None:
        self.set_target(self.child, "Protected", STATE_READONLY)
        self.configure()
        self.set_target(self.parent, "Hallo")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.original_state, STATE_READONLY)

    def test_canonical_change_prevents_parent_revert(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        self.set_target(self.parent, "Guten Tag")
        self.child.refresh_from_db()
        self.child.source = "Changed canonical source"
        self.child.save()
        self.set_target(self.parent, "Hallo")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_NEEDS_REWRITING)

    def test_translation_removal_and_recreation(self) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        language = self.parent.translation.language
        Translation.objects.filter(pk=self.parent.translation_id).delete()
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.effective_source_language, language)
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertIsNone(self.child.effective_source_unit)
        self.assertIsNone(get_unit_memory_update(self.child))
        self.assertTrue(Unit.objects.filter(pk=self.grandchild.pk).exists())
        self.assertEqual(
            WorkflowSetting.objects.get(
                language=self.child.translation.language
            ).source_language_id,
            language.pk,
        )
        setting = WorkflowSetting.objects.get(
            project=self.project, language=self.child.translation.language
        )
        setting.full_clean()
        form = WorkflowSettingForm(instance=setting, project=self.project)
        choices = cast(
            "forms.ModelChoiceField", form.fields["source_language"]
        ).queryset
        assert choices is not None
        self.assertIn(language, choices)

    def test_component_category_move_preserves_parent_without_reconciliation(
        self,
    ) -> None:
        self.set_target(self.parent, "Hallo")
        self.configure()
        self.set_target(self.child, "Ahoj")
        categories = [
            Category.objects.create(project=self.project, name=name, slug=name)
            for name in ("old", "new")
        ]
        with patch(
            "weblate.trans.models.source.reconcile_component_parents",
            wraps=reconcile_component_parents,
        ) as reconcile:
            for category in (*categories, None):
                with self.subTest(category=category):
                    self.component.category = category
                    self.component.save(update_fields=["category"])
                    self.child.refresh_from_db()
                    self.assertEqual(self.child.translation_parent_id, self.parent.pk)
                    self.assertEqual(self.child.state, STATE_TRANSLATED)
                    self.assertEqual(
                        self.child.get_effective_source_plurals(), ["Hallo"]
                    )
            reconcile.assert_not_called()

    def test_component_move_reconciles_parent(self) -> None:
        self.configure()
        destination = Project.objects.create(
            name="Destination", slug="destination", web="https://example.com/"
        )
        self.component.project = destination
        self.component.save(update_fields=["project"])
        self.child.refresh_from_db()
        self.assertIsNone(self.child.translation_parent_id)
        self.assertEqual(self.child.state, STATE_EMPTY)

    def test_api_prefetched_sources_do_not_query_per_unit(self) -> None:
        self.configure()
        units = list(self.child.translation.unit_set.prefetch_api())
        with self.assertNumQueries(0):
            for unit in units:
                self.assertEqual(unit.effective_source_language.code, "de")
                unit.get_effective_source_plurals()
                self.assertEqual(unit.effective_source_plural.number, 2)

    def test_cleanup_preserves_workflow_source_language(self) -> None:
        language = Language.objects.auto_get_or_create("de_CUSTOM")
        unused = Language.objects.auto_get_or_create("de_UNUSED")
        self.assertTrue(language.show_language_code)
        self.assertTrue(unused.show_language_code)
        Translation.objects.filter(pk=self.parent.translation_id).update(
            language=language
        )
        parent = Unit.objects.get(pk=self.parent.pk)
        workflow = self.configure(parent=parent)
        parent.translation.delete()
        self.assertFalse(language.translation_set.exists())
        call_command("cleanup_languages", delete=True, stdout=StringIO())
        workflow.refresh_from_db()
        self.assertEqual(workflow.source_language_id, language.pk)
        self.assertTrue(Language.objects.filter(pk=language.pk).exists())
        self.assertFalse(Language.objects.filter(pk=unused.pk).exists())

    def test_llm_uses_translation_source_plural(self) -> None:
        plural = Plural.objects.create(
            language=self.parent.translation.language,
            number=2,
            formula="n > 1",
            source=Plural.SOURCE_GETTEXT,
        )
        Translation.objects.filter(pk=self.parent.translation_id).update(plural=plural)
        self.configure()
        child = Unit.objects.get(pk=self.child.pk)
        self.assertNotEqual(plural, child.effective_source_language.plural)
        for language_code in (None, "de"):
            with self.subTest(language_code=language_code):
                self.assertEqual(
                    BaseLLMTranslation._get_source_plural(  # ruff: ignore[private-member-access]
                        child, language_code
                    ),
                    plural,
                )

    def test_prefetched_sources_do_not_query_per_unit(self) -> None:
        self.configure()
        units = list(
            self.component.translation_set.get(language_code="cs")
            .unit_set.prefetch()
            .prefetch_source()
        )
        with self.assertNumQueries(0):
            for unit in units:
                self.assertEqual(unit.effective_source_language.code, "de")
                unit.get_effective_source_plurals()
                self.assertEqual(unit.effective_source_plural.number, 2)

    def test_reconciliation_batches_workflows(self) -> None:
        self.configure()
        with CaptureQueriesContext(connection) as queries:
            reconcile_component_parents(self.component)
        workflow_queries = [
            query for query in queries if "weblate_source_workflow_gate" in query["sql"]
        ]
        self.assertEqual(len(workflow_queries), 1)

    def test_machine_translation_uses_parent(self) -> None:
        from weblate.machinery.base import MachineTranslation  # ruff: ignore[import-outside-top-level]

        self.set_target(self.parent, "Hallo")
        self.configure()
        self.child.refresh_from_db()
        machine = MachineTranslation({})
        with (
            patch.object(
                machine, "get_languages", return_value=("de", "cs")
            ) as languages,
            patch.object(
                machine, "download_multiple_translations", return_value={"Hallo": []}
            ) as download,
        ):
            machine.translate(self.child, self.user)
        languages.assert_called_once_with(
            self.parent.translation.language, self.child.translation.language
        )
        self.assertEqual(
            download.call_args.args[:3], ("de", "cs", [("Hallo", self.child)])
        )


class SourceUnitWriterTest(FixtureComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.child = self.get_unit("Hello, world!\n", "cs")
        self.parent = self.get_unit("Hello, world!\n", "de")
        self.grandchild = self.get_unit("Hello, world!\n", "it")

    def test_individual_and_batched_save_preparation_match(self) -> None:
        original = Unit.objects.filter(pk=self.child.pk).values().get()
        self.parent.target = "Drei deutsche Wörter"

        def prepared_unit(state: int) -> Unit:
            unit = Unit.objects.prefetch().prefetch_source().get(pk=self.child.pk)
            unit.translation_parent = self.parent
            unit.state = state
            unit.original_state = STATE_NEEDS_REWRITING
            unit.num_words = 0
            unit.details = {
                "translation_parent": {
                    "applied": self.parent.source_snapshot.as_dict()
                },
                "tbx_terms": {"term": "value"},
            }
            return unit

        for state in (STATE_TRANSLATED, STATE_READONLY):
            with self.subTest(state=state):
                Unit.objects.filter(pk=self.child.pk).update(**original)
                individual = prepared_unit(state)
                individual.save(
                    only_save=True,
                    update_fields=[
                        "translation_parent",
                        "details",
                        "state",
                        "original_state",
                    ],
                )
                expected = dict(Unit.objects.filter(pk=self.child.pk).values().get())
                expected.pop("last_updated")
                Unit.objects.filter(pk=self.child.pk).update(**original)
                batched = prepared_unit(state)
                effects = ReconciliationEffects(batch_unit_updates=True)
                effects.save_unit(batched)
                effects.flush_unit_updates(using=connection.alias)
                actual = dict(Unit.objects.filter(pk=self.child.pk).values().get())
                actual.pop("last_updated")
                self.assertEqual(actual, expected)
                self.assertEqual(
                    batched._saved_parent_values,  # ruff: ignore[private-member-access]
                    individual._saved_parent_values,  # ruff: ignore[private-member-access]
                )

    def test_source_unit_writer_preserves_bound_values(self) -> None:
        units = list(
            Unit.objects.filter(pk__in=[self.child.pk, self.grandchild.pk]).order_by(
                "pk"
            )
        )
        targets = {unit.pk: unit.target for unit in units}
        timestamp = timezone.now()
        for index, unit in enumerate(units):
            unit.translation_parent = self.parent if index == 0 else None
            unit.details = {
                "quoted": "český 'text'; DROP TABLE trans_unit; --",
                "nested": [None, True],
            }
            unit.state = STATE_READONLY
            unit.original_state = STATE_NEEDS_REWRITING
            unit.num_words = 42 + index
            unit.last_updated = timestamp
            unit.target = "Must not overwrite content"
        with self.assertNumQueries(1):
            Unit.objects.using(connection.alias).bulk_update_source_units(units)
        for index, unit in enumerate(units):
            stored = Unit.objects.get(pk=unit.pk)
            self.assertEqual(stored.details, unit.details)
            self.assertEqual(stored.translation_parent_id, unit.translation_parent_id)
            self.assertEqual(stored.state, STATE_READONLY)
            self.assertEqual(stored.original_state, STATE_NEEDS_REWRITING)
            self.assertEqual(stored.num_words, 42 + index)
            self.assertEqual(stored.last_updated, timestamp)
            self.assertEqual(stored.target, targets[unit.pk])

    def test_source_unit_writer_rejects_unsaved_and_duplicate_units(self) -> None:
        unsaved = Unit(pk=-1)
        for units in ([unsaved], [self.child, self.child]):
            with (
                self.subTest(units=units),
                self.assertNumQueries(0),
                self.assertRaises(ValueError),
            ):
                Unit.objects.using(connection.alias).bulk_update_source_units(units)
        with self.assertNumQueries(0):
            Unit.objects.using(connection.alias).bulk_update_source_units([])

    def test_source_unit_writer_row_mismatch_rolls_back(self) -> None:
        previous = self.child.details.copy()
        stale = Unit.objects.get(pk=self.child.pk)
        stale.pk = -1
        self.child.details = {"must": "roll back"}
        with self.assertRaises(DatabaseError), transaction.atomic():
            Unit.objects.using(connection.alias).bulk_update_source_units(
                [self.child, stale]
            )
        self.child.refresh_from_db()
        self.assertEqual(self.child.details, previous)


class SourceLanguageReconciliationTest(FixtureComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.child = self.get_unit("Hello, world!\n", "cs")
        self.parent = self.get_unit("Hello, world!\n", "de")
        self.grandchild = self.get_unit("Hello, world!\n", "it")

    def configure(
        self, child: Unit | None = None, parent: Unit | None = None
    ) -> WorkflowSetting:
        return WorkflowSetting.objects.create(
            project=self.project,
            language=(child or self.child).translation.language,
            source_language=(parent or self.parent).translation.language,
        )

    def set_target(
        self, unit: Unit, target: str, state: int = STATE_TRANSLATED
    ) -> None:
        unit.refresh_from_db()
        unit.target = target
        unit.state = unit.original_state = state
        unit.save()

    def test_workflow_source_only_changes_do_not_queue_writes(self) -> None:
        self.set_target(self.child, "", STATE_EMPTY)
        self.set_target(self.parent, "German source")
        self.set_target(self.grandchild, "Italian source")
        workflow = self.configure()
        workflow.source_language = self.grandchild.translation.language
        workflow.save()
        workflow.delete()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_EMPTY)
        self.assertEqual(self.child.effective_source, self.child.source)
        self.assertFalse(self.child.pending_changes.exists())
        self.assertNotIn("disk_state", self.child.details)
        self.assertEqual(
            self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).count(), 3
        )

    def test_dependency_blocking_does_not_queue_editor_state(self) -> None:
        self.set_target(self.child, "", STATE_EMPTY)
        self.set_target(self.parent, "", STATE_EMPTY)
        self.configure()
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_READONLY)
        self.assertEqual(self.child.file_state, STATE_EMPTY)
        self.assertFalse(self.child.pending_changes.exists())
        self.set_target(self.parent, "German source")
        self.child.refresh_from_db()
        self.assertEqual(self.child.state, STATE_EMPTY)
        self.assertFalse(self.child.pending_changes.exists())
        self.assertNotIn("disk_state", self.child.details)

    def test_reconciliation_retains_initiator_after_scope_exits(self) -> None:
        actor = User.objects.create(username="workflow-actor")
        self.set_target(self.child, "Child translation")
        self.set_target(self.parent, "German source")
        with (
            source_project_gate([self.project.pk], exclusive=True),
            source_operation(self.component),
            acting_user_context(actor),
        ):
            self.configure()
        pending = self.child.pending_changes.get()
        self.assertEqual(pending.author, actor)
        self.assertEqual(pending.get_actor(), actor)
        change = self.child.change_set.get(action=ActionEvents.SOURCE_CHANGE)
        self.assertEqual(change.user, actor)
        self.assertEqual(change.author, actor)

    def test_automated_reconciliation_uses_update_bot(self) -> None:
        self.set_target(self.child, "Child translation")
        self.set_target(self.parent, "German source")
        with acting_user_context(None):
            self.configure()
        pending = self.child.pending_changes.get()
        self.assertEqual(pending.author, InternalBot.UPDATE.get_user())
        self.assertEqual(pending.get_actor(), pending.author)

    def test_reconciliation_keeps_explicit_author_separate_from_actor(self) -> None:
        author = User.objects.create(username="source-author")
        actor = User.objects.create(username="source-actor")
        self.set_target(self.parent, "Original source")
        self.configure()
        self.set_target(self.child, "Child translation")
        self.child.pending_changes.all().delete()
        with source_operation(self.component):
            self.set_target(self.parent, "Updated source")
            request_reconciliation(
                self.component,
                DependencyWork(roots={self.parent.pk}, author=author, actor=actor),
            )
        pending = self.child.pending_changes.get()
        self.assertEqual(pending.author, author)
        self.assertEqual(pending.get_actor(), actor)
        change = self.child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest(
            "pk"
        )
        self.assertEqual(change.user, actor)
        self.assertEqual(change.author, author)

    def test_workflow_removal_credits_initiator(self) -> None:
        self.set_target(self.parent, "German source")
        self.set_target(self.child, "Child translation")
        workflow = self.configure()
        self.child.pending_changes.all().delete()
        actor = User.objects.create(username="workflow-removal-actor")
        with acting_user_context(actor):
            workflow.delete()
        pending = self.child.pending_changes.get()
        self.assertEqual(pending.state, STATE_TRANSLATED)
        self.assertEqual(pending.author, actor)
        self.assertEqual(pending.get_actor(), actor)


class SourceLanguageFileTest(ReusableViewTestCase):
    def test_workflow_commit_credits_initiator(self) -> None:
        child = self.translation.unit_set.get(source="Hello, world!\n")
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        author = User.objects.create(
            username="original-translator",
            full_name="Original translator",
            email="original@example.com",
        )
        actor = User.objects.create(
            username="workflow-actor",
            full_name="Workflow actor",
            email="actor@example.com",
        )
        parent.translate(self.user, "German source", STATE_TRANSLATED, propagate=False)
        child.translate(author, "Child translation", STATE_TRANSLATED, propagate=False)
        self.component.commit_pending("before workflow", self.user)
        with acting_user_context(actor):
            WorkflowSetting.objects.create(
                project=self.project,
                language=child.translation.language,
                source_language=parent.translation.language,
            )
        pending = child.pending_changes.get()
        self.assertEqual(pending.author, actor)
        self.assertEqual(pending.get_actor(), actor)
        self.translation.commit_pending("workflow", self.user)
        repository = self.component.repository
        self.assertEqual(
            repository.get_revision_info(repository.last_revision)["author"],
            actor.get_author_name(),
        )
        self.translation.drop_store_cache()
        stored, added = self.translation.store.find_unit(child.context, child.source)
        self.assertFalse(added)
        child.refresh_from_db()
        self.assertEqual(stored.target, child.target)
        self.assertTrue(stored.is_fuzzy())

    def test_workflow_preserves_existing_pending_authorship(self) -> None:
        child = self.translation.unit_set.get(source="Hello, world!\n")
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        author = User.objects.create(username="pending-translator")
        parent.translate(self.user, "German source", STATE_TRANSLATED, propagate=False)
        child.translate(author, "Pending child", STATE_TRANSLATED, propagate=False)
        pending = child.pending_changes.get()
        original_metadata = pending.metadata.copy()
        child.refresh_from_db()
        original_disk_state = child.details["disk_state"].copy()
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        pending.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(pending.author, author)
        self.assertEqual(pending.metadata, original_metadata)
        self.assertEqual(child.details["disk_state"], original_disk_state)
        workflow_pending = child.pending_changes.exclude(pk=pending.pk).get()
        self.assertEqual(workflow_pending.author, self.user)
        self.assertEqual(workflow_pending.get_actor(), self.user)

    def test_imported_canonical_previous_is_not_custom_source_history(self) -> None:
        child = self.get_unit("Hello, world!\n", translation=self.translation)
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Original German source", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        self.translation.drop_store_cache()
        disk_unit, _ = self.translation.store.find_unit(child.context, child.source)
        disk_unit.set_state(STATE_FUZZY)
        disk_unit.unit.prev_source = "Previous English source"
        self.translation.store.save()
        self.translation.drop_store_cache()
        self.translation.check_sync(force=True)
        child.refresh_from_db()
        self.assertEqual(child.previous_source, "Previous English source")
        self.assertEqual(child.state, STATE_FUZZY)
        self.assertEqual(child.effective_previous_source, "")

        self.client.force_login(self.user)
        urls: tuple[tuple[str, dict[str, str]], ...] = (
            (child.get_absolute_url(), {}),
            (reverse("zen", kwargs=self.kw_translation), {"q": f"id:{child.pk}"}),
        )
        for url, query in urls:
            with self.subTest(view=url, changed=False):
                response = self.client.get(url, query)
                self.assertContains(response, "Original German source")
                self.assertNotContains(response, "Previous English source")
                self.assertNotContains(response, "Source change")

        previous = child.effective_source
        parent.translate(self.user, "Updated German source", STATE_TRANSLATED)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_FUZZY)
        self.assertEqual(child.effective_previous_source, previous)
        self.assertEqual(child.previous_source, "Previous English source")
        for url, query in urls:
            with self.subTest(view=url, changed=True):
                response = self.client.get(url, query)
                self.assertContains(response, "Source change")
                self.assertNotContains(response, "Previous English source")

    def test_editor_keeps_submission_when_source_changes_after_validation(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Old parent", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Accepted target", STATE_TRANSLATED)
        form = TranslationForm(self.user, child)

        def change_source(
            unit: Unit, form: TranslationForm, request: AuthenticatedHttpRequest
        ) -> bool:
            parent.translate(self.user, "New parent", STATE_TRANSLATED)
            return perform_translation(unit, form, request)

        with patch(
            "weblate.trans.views.edit.perform_translation", side_effect=change_source
        ):
            response = self.client.post(
                child.get_absolute_url(),
                {
                    "checksum": form.initial["checksum"],
                    "contentsum": form.initial["contentsum"],
                    "translationsum": form.initial["translationsum"],
                    "initial_state": form.initial["initial_state"],
                    "target_0": "Submitted target",
                    "review": str(STATE_TRANSLATED),
                },
            )
        self.assertContains(response, "The source string has changed meanwhile.")
        self.assertContains(response, "Submitted target")
        self.assertEqual(response.context["unit"].state, STATE_NEEDS_REWRITING)
        child.refresh_from_db()
        self.assertEqual(child.target.rstrip(), "Accepted target")
        self.assertEqual(child.state, STATE_NEEDS_REWRITING)

    def test_cross_unit_checks_distinguish_source_plural_rules(self) -> None:
        create = (
            self.create_po_mono
            if self.component.file_format == "po-mono"
            else self.create_po_new_base
        )
        other_component = create(name="Other", project=self.project)
        child = self.translation.unit_set.order_by("pk")[0]
        other = other_component.translation_set.get(
            language=self.translation.language
        ).unit_set.get(id_hash=child.id_hash)
        parents = [
            component.translation_set.get(language_code="de").unit_set.get(
                id_hash=child.id_hash
            )
            for component in (self.component, other_component)
        ]
        for parent in parents:
            parent.target = "Shared source"
            parent.state = STATE_TRANSLATED
            parent.save()
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parents[0].translation.language,
        )
        original_plural = parents[0].translation.plural
        plural = Plural.objects.create(
            language=parents[1].translation.language,
            number=original_plural.number,
            formula="n > 1",
            type=original_plural.type,
        )
        Translation.objects.filter(pk=parents[1].translation_id).update(plural=plural)
        for unit, target in (
            (child, "Child translation"),
            (other, "Different translation"),
        ):
            unit.refresh_from_db()
            unit.target = target
            unit.state = STATE_TRANSLATED
            unit.context = child.context
            unit.save()
        self.assertNotIn(other, Unit.objects.same(child))
        self.assertFalse(MergeForm(self.user, child, {"merge": other.pk}).is_valid())
        candidates = get_other_units(self.user, child)
        self.assertNotIn(other, candidates["matching"])
        candidate = next(item for item in candidates["context"] if item.pk == other.pk)
        self.assertFalse(candidate.allow_merge)
        self.assertFalse(candidate.is_propagated)
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            schedule_propagated_checks(child, {"inconsistent"})
        self.assertFalse(child.check_set.filter(name="inconsistent").exists())
        self.assertNotIn(
            child, list(ConsistencyCheck().check_component(self.component))
        )
        Plural.objects.filter(pk=plural.pk).update(formula=original_plural.formula)
        self.assertIn(other, Unit.objects.same(child))
        form = MergeForm(self.user, child, {"merge": other.pk})
        self.assertTrue(form.is_valid(), form.errors)
        candidates = get_other_units(self.user, child)
        candidate = next(item for item in candidates["matching"] if item.pk == other.pk)
        self.assertTrue(candidate.allow_merge)
        self.assertTrue(candidate.is_propagated)
        self.assertIn(child, list(ConsistencyCheck().check_component(self.component)))
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            schedule_propagated_checks(child, {"inconsistent"})
        self.assertTrue(child.check_set.filter(name="inconsistent").exists())

    def test_machinery_batch_keeps_components_separate(self) -> None:
        create = (
            self.create_po_mono
            if self.component.file_format == "po-mono"
            else self.create_po_new_base
        )
        other = create(name="Other component", project=self.project)
        children = []
        expected = []
        for component, text in (
            (self.component, "First parent"),
            (other, "Second parent"),
        ):
            child = component.translation_set.get(language_code="cs").unit_set.order_by(
                "pk"
            )[0]
            parent = component.translation_set.get(language_code="de").unit_set.get(
                id_hash=child.id_hash
            )
            parent.translate(self.user, text, STATE_TRANSLATED, propagate=False)
            children.append(child)
            expected.append(parent.target)
        WorkflowSetting.objects.create(
            project=self.project,
            language=children[0].translation.language,
            source_language=Language.objects.get(code="de"),
        )
        children = [Unit.objects.get(pk=child.pk) for child in children]
        machine = WeblateTranslation({})
        with patch.object(
            machine,
            "_translate_sources",
            side_effect=lambda _source, _target, sources, *_args: [
                [{"text": text, "quality": 100}] for text, _unit in sources
            ],
        ):
            machine.batch_translate(children)
        self.assertEqual(
            [child.machinery["translation"][0] for child in children], expected
        )

    def test_terminology_sync_resolves_parents_after_batch(self) -> None:
        self.component.manage_units = True
        self.component.save(update_fields=["manage_units"])
        source_translation = self.component.source_translation
        source = source_translation.unit_set.order_by("pk")[0]
        targets = list(self.component.translation_set.exclude(pk=source_translation.pk))
        child_translation, parent_translation = targets[0], targets[1]
        WorkflowSetting.objects.create(
            project=self.project,
            language=child_translation.language,
            source_language=parent_translation.language,
        )
        source.extra_flags = "terminology"
        source.save(sync_terminology=False)
        source.unit_set.exclude(pk=source.pk).delete()
        self.component.unload_sources()
        source_translation.sync_terminology()
        child = child_translation.unit_set.get(id_hash=source.id_hash)
        parent = parent_translation.unit_set.get(id_hash=source.id_hash)
        self.assertEqual(child.translation_parent_id, parent.pk)
        self.assertEqual(child.state, STATE_READONLY)
        self.assertTrue(child.translation_parent_blocked)

    def test_plural_form_edit_reconciles_children(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Parent", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child", STATE_TRANSLATED)
        plural = parent.translation.plural
        previous_formula = plural.formula
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("edit-plural", kwargs={"pk": plural.pk}),
            {"number": "2", "formula": "n > 1"},
        )
        self.assertEqual(response.status_code, 302)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(
            child.details["translation_parent"]["previous"]["formula"], previous_formula
        )
        self.assertEqual(
            child.details["translation_parent"]["applied"]["formula"], "n > 1"
        )
        self.assertTrue(
            child.change_set.filter(
                action=ActionEvents.SOURCE_CHANGE,
                details__source_snapshot__formula="n > 1",
            ).exists()
        )

    def test_listings_show_custom_source_language(self) -> None:
        urls = (self.project.get_absolute_url(), self.component.get_absolute_url())
        for url in urls:
            with self.subTest(url=url, custom_source=False):
                response = self.client.get(url)
                self.assertNotContains(response, "Source: ")

        parent = self.component.translation_set.get(language_code="de")
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            source_language=parent.language,
        )

        for url in urls:
            with self.subTest(url=url, custom_source=True):
                response = self.client.get(url)
                self.assertContains(response, "Source: German", count=1)

    def test_listing_batches_source_languages(self) -> None:
        parent = self.component.translation_set.get(language_code="de")
        for code in ("cs", "it"):
            WorkflowSetting.objects.create(
                project=self.project,
                language=Language.objects.get(code=code),
                source_language=parent.language,
            )
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Source: German")
        translations = response.context["translations"]
        with self.assertNumQueries(0):
            for translation in translations:
                if translation.language.code in {"cs", "it"}:
                    self.assertEqual(
                        translation.effective_source_language, parent.language
                    )

    def test_target_history_preserves_effective_source(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Historical parent", STATE_TRANSLATED)
        historical_source = parent.target
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        change = child.change_set.filter(
            action__in=[ActionEvents.NEW, ActionEvents.CHANGE]
        ).latest("pk")
        parent.translate(self.user, "Updated parent", STATE_TRANSLATED)
        change.refresh_from_db()
        self.assertEqual(change.get_source(), historical_source)
        with patch(
            "weblate.trans.change_display.format_unit_source", wraps=format_unit_source
        ) as render:
            ShowChangeContent(change).get_change_details_fields()
        self.assertEqual(render.call_args.kwargs["value"], historical_source)
        self.assertEqual(
            render.call_args.kwargs["language"], parent.translation.language
        )
        self.assertEqual(render.call_args.kwargs["plural"], parent.translation.plural)

    def test_parent_plural_import_invalidates_child(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent_translation = self.component.translation_set.get(language_code="de")
        parent = parent_translation.unit_set.get(id_hash=child.id_hash)
        parent.translate(self.user, "Parent translation", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent_translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        old_plural = parent_translation.plural
        plural = Plural.objects.create(
            language=parent_translation.language,
            source=Plural.SOURCE_GETTEXT,
            number=2,
            formula="n > 1",
        )
        parent_translation.drop_store_cache()
        with (
            source_operation(self.component),
            patch.object(
                type(parent_translation.store), "get_plural", return_value=plural
            ),
        ):
            parent_translation.check_sync(force=True)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(
            child.details["translation_parent"]["previous"]["plural_id"], old_plural.pk
        )
        self.assertNotIn("previous_translation_parent_plural", child.details)
        change = child.change_set.filter(action=ActionEvents.SOURCE_CHANGE).latest("pk")
        self.assertEqual(
            change.details["previous_source_snapshot"]["plural_id"], old_plural.pk
        )
        self.assertEqual(change.details["source_snapshot"]["plural_id"], plural.pk)

    def test_editor_warns_for_blocked_readonly_parent(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        ancestor_translation = self.component.translation_set.get(language_code="it")
        ancestor = ancestor_translation.unit_set.get(id_hash=child.id_hash)
        ancestor.translate(self.user, "Ready ancestor", STATE_TRANSLATED)
        parent.translate(self.user, "Ready parent", STATE_TRANSLATED)
        for target, source in ((parent, ancestor), (child, parent)):
            WorkflowSetting.objects.create(
                project=self.project,
                language=target.translation.language,
                source_language=source.translation.language,
            )
        ancestor.translate(self.user, "Unready ancestor", STATE_NEEDS_REWRITING)
        child.refresh_from_db()
        assert child.translation_parent is not None
        self.assertTrue(child.translation_parent.translated)
        self.assertTrue(child.translation_parent_blocked)
        response = self.client.get(child.get_absolute_url())
        self.assertContains(response, "The source string needs review.")

    def test_missing_source_editor_disables_source_actions(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        parent.delete()
        child.refresh_from_db()
        self.assertIsNotNone(child.missing_source_snapshot)
        self.client.force_login(self.user)
        response = self.client.get(child.get_absolute_url())
        self.assertIsNotNone(
            response.context["unit"].missing_source_snapshot,
            response.context["unit"].details,
        )
        self.assertContains(response, "The configured source string is missing.")
        self.assertNotContains(response, 'id="toggle-machinery"')
        self.assertIsNone(response.context["unit"].effective_source_unit)

    def test_listing_retains_missing_source_language(self) -> None:
        self.create_po_new_base(name="Other component", project=self.project)
        parent_language = self.component.translation_set.get(
            language_code="de"
        ).language
        self.component.translation_set.filter(language=parent_language).delete()
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            source_language=parent_language,
        )
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Source: German")

    def test_editor_shows_all_previous_plural_forms(self) -> None:
        previous = self.translation.unit_set.order_by("pk")[0]
        child = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=previous.id_hash
        )
        current = self.component.translation_set.get(language_code="it").unit_set.get(
            id_hash=previous.id_hash
        )
        previous.translate(
            self.user,
            join_plural(["Czech one", "Czech few", "Czech many"]),
            STATE_TRANSLATED,
        )
        current.translate(
            self.user, join_plural(["Italian one", "Italian many"]), STATE_TRANSLATED
        )
        workflow = WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=previous.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "German translation", STATE_TRANSLATED)
        workflow.source_language = current.translation.language
        workflow.save()
        response = self.client.get(child.get_absolute_url())
        for text in (
            "Previous source",
            "Czech one",
            "Czech few",
            "Czech many",
            "Italian one",
            "Italian many",
        ):
            self.assertContains(response, text)
        response = self.client.get(
            reverse("zen", kwargs={"path": child.translation.get_url_path()}),
            {"q": f"id:{child.pk}"},
        )
        self.assertContains(response, "Czech many")
        self.assertContains(response, "Previous source")

    def test_blocked_child_persists_underlying_state(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Original parent", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        parent.translate(self.user, "Changed parent", STATE_NEEDS_REWRITING)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_READONLY)
        self.assertEqual(child.original_state, STATE_NEEDS_REWRITING)
        pending = PendingUnitChange.objects.filter(unit=child).latest("pk")
        self.assertEqual(pending.state, STATE_NEEDS_REWRITING)
        self.project.commit_policy = CommitPolicyChoices.WITHOUT_NEEDS_EDITING
        self.project.save(update_fields=["commit_policy"])
        translation = Translation.objects.get(pk=child.translation_id)
        self.assertFalse(
            PendingUnitChange.objects.for_translation(translation).exists()
        )
        self.project.commit_policy = CommitPolicyChoices.ALL
        self.project.save(update_fields=["commit_policy"])
        self.component.commit_pending("test", self.user)
        self.translation.drop_store_cache()
        stored, _ = self.translation.store.find_unit(child.context, child.source)
        self.assertTrue(stored.is_fuzzy())
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_READONLY)

    def test_upload_propagates_across_canonical_languages(self) -> None:
        create = (
            self.create_po_mono
            if self.component.file_format == "po-mono"
            else self.create_po_new_base
        )
        other = create(
            name="Other source",
            project=self.project,
            source_language=Language.objects.get(code="fr"),
        )
        child = self.translation.unit_set.order_by("pk")[0]
        other_child = other.translation_set.get(
            language=self.translation.language
        ).unit_set.get(source=child.source)
        self.assertNotEqual(self.component.source_language_id, other.source_language_id)
        for component, unit in ((self.component, child), (other, other_child)):
            parent = component.translation_set.get(language_code="de").unit_set.get(
                id_hash=unit.id_hash
            )
            parent.translate(
                self.user, "Shared German source", STATE_TRANSLATED, propagate=False
            )
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            source_language=Language.objects.get(code="de"),
        )
        self.user.is_superuser = True
        self.user.save()
        request = cast("AuthenticatedHttpRequest", RequestFactory().post("/"))
        request.user = self.user
        uploaded = SimpleNamespace(
            source=child.source,
            context=child.context,
            target="Uploaded translation\n",
            import_id_hash=child.id_hash,
            target_plural_forms=(),
        )
        store = Mock(content_units=[uploaded])
        store.iterate_merge.return_value = [(False, uploaded)]
        self.translation.merge_translations(
            request, self.user, store, "replace-translated", "translate", ""
        )
        child.refresh_from_db()
        other_child.refresh_from_db()
        self.assertEqual(child.target, uploaded.target)
        self.assertEqual(other_child.target, child.target)

    def test_propagated_parent_invalidates_child(self) -> None:
        create_component = (
            self.create_po_mono
            if self.component.file_format == "po-mono"
            else self.create_po_new_base
        )
        other = create_component(name="Other component", project=self.project)
        child = other.translation_set.get(language_code="cs").unit_set.get(
            source="Hello, world!\n"
        )
        parent = other.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        source_parent = self.component.translation_set.get(
            language_code="de"
        ).unit_set.get(source=child.source)
        parent.translate(
            self.user, "Previous parent", STATE_TRANSLATED, propagate=False
        )
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(
            self.user, "Child translation", STATE_TRANSLATED, propagate=False
        )
        previous = parent.target
        source_parent.translate(self.user, "Updated parent", STATE_TRANSLATED)
        parent.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(child.effective_source, parent.target)
        self.assertIn("Updated parent", parent.target)
        self.assertEqual(child.state, STATE_NEEDS_REWRITING)
        self.assertEqual(child.effective_previous_source, previous)

    def test_import_preloads_new_unit_parents(self) -> None:
        parent_translation = self.component.translation_set.get(language_code="de")
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            source_language=parent_translation.language,
        )
        self.translation.unit_set.all().delete()
        resolve = Unit.resolve_translation_parent
        resolved = []

        def check_resolution(unit: Unit) -> None:
            with CaptureQueriesContext(connection) as queries:
                resolve(unit)
            parent_lookups = [
                query["sql"]
                for query in queries
                if 'FROM "trans_translation"' in query["sql"]
                or (
                    'FROM "trans_unit"' in query["sql"]
                    and '"id_hash" =' in query["sql"]
                )
            ]
            self.assertEqual(parent_lookups, [])
            self.assertIsNotNone(unit.translation_parent)
            resolved.append(unit.id_hash)

        with patch.object(Unit, "resolve_translation_parent", check_resolution):
            self.translation.check_sync(force=True)
        self.assertGreater(len(resolved), 1)
        self.assertFalse(
            self.translation.unit_set.filter(translation_parent=None).exists()
        )

    def test_import_restores_missing_parent(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent_translation = self.component.translation_set.get(language_code="de")
        parent = parent_translation.unit_set.get(id_hash=child.id_hash)
        parent.delete()
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent_translation.language,
        )
        child.refresh_from_db()
        self.assertIsNone(child.translation_parent_id)
        parent_translation.check_sync(force=True)
        child.refresh_from_db()
        self.assertIsNotNone(child.translation_parent_id)
        assert child.translation_parent is not None
        self.assertEqual(child.translation_parent.translation_id, parent_translation.pk)

    def test_parent_import_invalidates_child(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent_translation = self.component.translation_set.get(language_code="de")
        parent = parent_translation.unit_set.get(id_hash=child.id_hash)
        parent.translate(self.user, "Parent translation", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent_translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        parent_translation.drop_store_cache()
        disk_unit, _ = parent_translation.store.find_unit(parent.context, parent.source)
        disk_unit.set_target("Updated parent")
        parent_translation.store.save()
        parent_translation.drop_store_cache()
        parent_translation.check_sync(force=True)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_NEEDS_REWRITING)
        self.assertIn("Updated parent", child.effective_source)
        self.assertIn("Child translation", child.target)

    def test_editor_uses_parent_source(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Parent translation", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        self.client.force_login(self.user)
        response = self.client.get(child.get_absolute_url())
        self.assertContains(response, "Parent translation")
        self.assertContains(response, parent.get_absolute_url())
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Source: German")

    def test_zen_uses_effective_source(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Old parent", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        parent.translate(self.user, "New parent", STATE_TRANSLATED)
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("zen", kwargs=self.kw_translation), {"q": f"id:{child.pk}"}
        )
        self.assertContains(response, parent.get_absolute_url())
        self.assertContains(response, "German")
        self.assertContains(response, "Source change")
        self.assertContains(response, "New")
        self.assertContains(response, "Old")

    def test_report_targets_parent(self) -> None:
        self.project.source_review = True
        self.project.save(update_fields=["source_review"])
        child = self.translation.unit_set.order_by("pk")[0]
        parent = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=child.id_hash
        )
        parent.translate(self.user, "Parent source", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        canonical = child.source_unit
        canonical_state = canonical.state
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("comment", kwargs={"pk": child.pk}),
            {"scope": "report", "comment": "Problem in parent"},
        )
        self.assertEqual(response.status_code, 302)
        parent.refresh_from_db()
        canonical.refresh_from_db()
        self.assertEqual(parent.state, STATE_TRANSLATED)
        self.assertTrue(parent.check_set.filter(name="source_issue").exists())
        self.assertTrue(parent.comment_set.filter(comment="Problem in parent").exists())
        self.assertFalse(
            canonical.comment_set.filter(comment="Problem in parent").exists()
        )
        self.assertEqual(canonical.state, canonical_state)
        child.refresh_from_db()
        self.assertEqual(
            child.all_comments.filter(comment="Problem in parent").count(), 1
        )
        self.assertContains(
            self.client.get(child.get_absolute_url()), "Problem in parent"
        )

    def test_settings_source_language(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.client.force_login(self.user)
        language = self.translation.language
        parent = self.component.translation_set.get(language_code="de")
        child = self.translation.unit_set.get(source="Hello, world!\n")
        parent.unit_set.get(id_hash=child.id_hash).translate(
            self.user, "German source", STATE_TRANSLATED, propagate=False
        )
        child.translate(
            self.user, "Child translation", STATE_TRANSLATED, propagate=False
        )
        self.component.commit_pending("before workflow", self.user)
        url = reverse(
            "settings",
            kwargs={"path": self.project.project_languages[language].get_url_path()},
        )
        response = self.client.post(
            url,
            {
                "workflow-enable": "1",
                "workflow-source_language": parent.language_id,
                "workflow-suggestion_autoaccept": "0",
            },
            follow=True,
        )
        self.assertContains(response, "Settings saved")
        self.assertEqual(
            WorkflowSetting.objects.get(
                project=self.project, language=language
            ).source_language_id,
            parent.language_id,
        )
        pending = child.pending_changes.get()
        self.assertEqual(pending.author, self.user)
        self.assertEqual(pending.get_actor(), self.user)

    def test_round_trip(self) -> None:
        child = self.translation.unit_set.order_by("pk")[0]
        parent_translation = self.component.translation_set.get(language_code="de")
        parent = parent_translation.unit_set.get(id_hash=child.id_hash)
        parent.translate(self.user, "Parent translation", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        canonical_source, identity = child.source, child.id_hash
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        for translation in self.component.translation_set.exclude(filename=""):
            translation.check_sync(force=True)
        child.refresh_from_db()
        parent.refresh_from_db()
        self.assertEqual(child.source, canonical_source)
        self.assertEqual(child.id_hash, identity)
        self.assertEqual(child.translation_parent_id, parent.pk)
        self.assertIn("Child translation", child.target)
        self.assertIn("Parent translation", parent.target)
        self.assertEqual(child.state, STATE_TRANSLATED)
        self.assertEqual(child.source_unit_id, parent.source_unit_id)


class SourceLanguageMonoFileTest(SourceLanguageFileTest):
    def test_sparse_workflow_preserves_file(self) -> None:
        self.check_sparse_workflow_preserves_file(remove_blank=False)

    def test_sparse_workflow_with_blank_addon_preserves_file(self) -> None:
        self.check_sparse_workflow_preserves_file(remove_blank=True)

    def check_sparse_workflow_preserves_file(self, *, remove_blank: bool) -> None:
        for unit in self.translation.unit_set.all():
            unit.translate(self.user, "", STATE_EMPTY, propagate=False)
        self.component.commit_pending("empty translation", self.user)
        if remove_blank:
            RemoveBlankAddon.create(acting_user=self.user, component=self.component)
        else:
            self.translation.store.cleanup_blank()
            self.translation.git_commit(self.user, self.user.get_author_name())
        self.translation.drop_store_cache()
        self.translation.check_sync(force=True)
        filename_string = self.translation.get_filename()
        assert filename_string is not None
        filename = Path(filename_string)
        original = filename.read_bytes()
        revision = self.component.repository.last_revision
        workflow = WorkflowSetting(
            project=self.project,
            language=self.translation.language,
            source_language=self.component.translation_set.get(
                language_code="de"
            ).language,
        )
        for operation in ("enable", "switch", "remove"):
            with self.subTest(operation=operation):
                if operation == "switch":
                    workflow.source_language = self.component.source_language
                if operation == "remove":
                    workflow.delete()
                else:
                    workflow.save()
                self.assertFalse(
                    PendingUnitChange.objects.filter(
                        unit__translation=self.translation
                    ).exists()
                )
                self.translation.commit_pending("workflow", self.user)
                self.assertEqual(filename.read_bytes(), original)
                self.assertEqual(self.component.repository.last_revision, revision)
                self.assertFalse(
                    self.translation.unit_set.filter(
                        details__has_key="disk_state"
                    ).exists()
                )

    def test_canonical_edit_preserves_dependency_blocking(self) -> None:
        source = self.component.source_translation.unit_set.order_by("pk")[0]
        # Unit PK order processes this parent before its child in the batch.
        targets = list(source.unit_set.exclude(pk=source.pk).order_by("pk"))
        parent, child = targets[0], targets[1]
        parent.translate(self.user, "Parent source", STATE_TRANSLATED, propagate=False)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child.translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child target", STATE_TRANSLATED, propagate=False)
        source.translate(self.user, "Changed canonical source", STATE_TRANSLATED)
        parent.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(parent.state, STATE_NEEDS_REWRITING)
        self.assertEqual(child.state, STATE_READONLY)
        self.assertTrue(child.translation_parent_blocked)
        self.assertTrue(child.details["translation_parent"]["blocked"])
        self.assertFalse(self.user.has_perm("unit.edit", child))

    def create_component(self) -> Component:
        return self.create_po_mono()


class SourceLanguageIntermediateTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_json_intermediate()

    def test_new_intermediate_unit(self) -> None:
        self.check_new_intermediate_unit(review=False)

    def test_new_intermediate_unit_with_review(self) -> None:
        self.check_new_intermediate_unit(review=True)

    def check_new_intermediate_unit(self, *, review: bool) -> None:
        self.project.source_review = review
        self.project.translation_review = review
        self.project.save()
        child_translation = self.component.add_new_language(
            Language.objects.get(code="it"), None, show_messages=False
        )
        assert child_translation is not None
        WorkflowSetting.objects.create(
            project=self.project,
            language=child_translation.language,
            source_language=self.translation.language,
        )
        filename = self.component.get_intermediate_filename()
        assert filename is not None
        path = Path(filename)
        content = json.loads(path.read_text(encoding="utf-8"))
        content["new-key"] = "New source string"
        path.write_text(json.dumps(content), encoding="utf-8")
        self.component.do_file_scan()

        source = self.component.source_translation.unit_set.get(context="new-key")
        parent = self.translation.unit_set.get(id_hash=source.id_hash)
        child = child_translation.unit_set.get(id_hash=source.id_hash)
        self.assertEqual(child.state, STATE_READONLY)
        self.assertEqual(child.original_state, STATE_EMPTY)
        self.assertEqual(child.translation_parent_id, parent.pk)

        state = STATE_APPROVED if review else STATE_TRANSLATED
        source.translate(self.user, "New source", state)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_READONLY)
        self.assertFalse(self.user.has_perm("unit.edit", child))
        parent.refresh_from_db()
        parent.translate(self.user, "New parent", state)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_EMPTY)
        self.assertFalse(child.translation_parent_blocked)
        self.assertTrue(self.user.has_perm("unit.edit", child))
        child.translate(self.user, "New child", state)
        self.component.commit_pending("test", self.user)
        self.component.do_file_scan()
        child.refresh_from_db()
        self.assertEqual(child.target, "New child")
        self.assertEqual(child.state, state)

    def test_intermediate_source_blocks_custom_children(self) -> None:
        source = self.component.source_translation.unit_set.get(source="Hello world!\n")
        parent = source.unit_set.get(translation=self.translation)
        child_translation = self.component.add_new_language(
            Language.objects.get(code="it"), None, show_messages=False
        )
        assert child_translation is not None
        child = child_translation.unit_set.get(id_hash=parent.id_hash)
        parent.translate(self.user, "Parent", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child_translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child", STATE_TRANSLATED)
        source.translate(self.user, source.target, STATE_NEEDS_REWRITING)
        parent.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(parent.state, STATE_READONLY)
        self.assertEqual(parent.original_state, STATE_TRANSLATED)
        self.assertTrue(child.translation_parent_blocked)
        self.assertEqual(child.state, STATE_READONLY)
        self.assertFalse(self.user.has_perm("unit.edit", child))
        source.translate(self.user, source.target, STATE_TRANSLATED)
        child.refresh_from_db()
        self.assertFalse(child.translation_parent_blocked)
        self.assertEqual(child.state, STATE_TRANSLATED)

    def test_intermediate_parent_state(self) -> None:
        source = self.component.source_translation.unit_set.get(source="Hello world!\n")
        parent = source.unit_set.get(translation=self.translation)
        child_translation = self.component.add_new_language(
            Language.objects.get(code="it"), None, show_messages=False
        )
        assert child_translation is not None
        child = child_translation.unit_set.get(id_hash=parent.id_hash)
        parent.translate(self.user, "Parent translation", STATE_TRANSLATED)
        WorkflowSetting.objects.create(
            project=self.project,
            language=child_translation.language,
            source_language=parent.translation.language,
        )
        child.refresh_from_db()
        child.translate(self.user, "Child translation", STATE_TRANSLATED)
        parent.translate(self.user, parent.target, STATE_NEEDS_REWRITING)
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_READONLY)
        parent.translate(self.user, parent.target, STATE_TRANSLATED)
        for unit in (parent, child):
            pending = PendingUnitChange.objects.filter(unit=unit).latest(
                "timestamp", "pk"
            )
            self.assertEqual(pending.get_actor(), self.user)
        self.component.commit_pending("test", self.user)
        self.component.do_file_scan()
        child.refresh_from_db()
        self.assertEqual(child.state, STATE_TRANSLATED)
        self.assertEqual(child.translation_parent_id, parent.pk)
        self.assertEqual(child.source_unit_id, parent.source_unit_id)


class SourceLanguageConcurrencyTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        Language.objects.flush_object_cache()
        self.addCleanup(Language.objects.flush_object_cache)
        clear_users_cache()
        self.addCleanup(clear_users_cache)
        self.clone_test_repos()
        super().setUp()

    def test_concurrent_cycle_is_rejected(self) -> None:
        component = self.create_component()
        czech = component.translation_set.get(language_code="cs").language_id
        german = component.translation_set.get(language_code="de").language_id
        ready = Barrier(2)

        def configure(language_id: int, source_id: int) -> bool:
            close_old_connections()
            try:
                ready.wait(timeout=10)
                try:
                    WorkflowSetting.objects.create(
                        project_id=component.project_id,
                        language_id=language_id,
                        source_language_id=source_id,
                    )
                except ValidationError:
                    return False
                return True
            finally:
                connection.close()

        with (
            patch("weblate.trans.models.source.reconcile_project_parents"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(configure, czech, german)
            second = executor.submit(configure, german, czech)
            self.assertCountEqual(
                [first.result(timeout=15), second.result(timeout=15)], [True, False]
            )
        self.assertEqual(
            WorkflowSetting.objects.filter(project=component.project).count(), 1
        )
