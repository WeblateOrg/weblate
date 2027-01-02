# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for automatic translation."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test.utils import override_settings
from django.urls import reverse
from django.utils.translation import gettext, override

from weblate.addons.autotranslate import AutoTranslateAddon
from weblate.addons.events import AddonEvent
from weblate.addons.forms import AutoAddonForm
from weblate.addons.models import Addon, AddonActivityLog
from weblate.auth.data import SELECTION_ALL
from weblate.auth.models import Group, Role, TeamMembership, User
from weblate.lang.models import Language, Plural
from weblate.machinery.base import MachineTranslationError
from weblate.machinery.dummy import DummyTranslation
from weblate.machinery.models import MachineryInstallation
from weblate.machinery.openai import OpenAITranslation
from weblate.trans.actions import ActionEvents
from weblate.trans.autotranslate import (
    AutoTranslate,
    BatchAutoTranslate,
    fetch_machinery_matches,
)
from weblate.trans.forms import AutoForm
from weblate.trans.models import (
    Change,
    Component,
    PendingUnitChange,
    Project,
    Translation,
    Unit,
    WorkflowSetting,
)
from weblate.trans.models.component import ComponentQuerySet
from weblate.trans.tasks import auto_translate, auto_translate_component
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.trans.tests.utils import get_test_actor
from weblate.trans.util import join_plural
from weblate.trans.validators import (
    MAX_TRANSLATION_ALTERNATIVES,
    MAX_TRANSLATION_TOTAL_LENGTH,
)
from weblate.utils.celery import get_task_metadata, get_task_metadata_key
from weblate.utils.change_origin import acting_user_context
from weblate.utils.search_budget import (
    SearchBudgetExceededError,
    search_budget_session,
)
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.stats import ProjectLanguage
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from weblate.trans.tests.test_views import ComponentTestCase


class AutoTranslationTest(ReusableViewTestCase):
    use_component_id: bool = False
    _fixture_component2_pk: int

    @classmethod
    def build_fixture(cls, builder: ComponentTestCase) -> None:
        super().build_fixture(builder)
        fixture = cast("AutoTranslationTest", builder)
        # Need extra power
        fixture.user.is_superuser = True
        fixture.user.save()
        fixture.project.translation_review = True
        fixture.project.save()
        cls._fixture_component2_pk = fixture.create_second_component().pk

    def setUp(self) -> None:
        super().setUp()
        self.component2 = Component.objects.get(pk=self._fixture_component2_pk)
        self.enterContext(acting_user_context(self.user))

    def create_limited_auto_user(self, *, review: bool = False) -> User:
        user = User.objects.create_user(
            "limited-autotranslate",
            "limited-autotranslate@example.com",
            "limited-autotranslate",
        )
        user.groups.clear()
        group = Group.objects.create(
            name="Limited automatic translation",
            language_selection=SELECTION_ALL,
        )
        group.projects.add(self.project, self.component2.project)
        roles = [
            Role.objects.get(name="Translate"),
            Role.objects.get(name="Automatic translation"),
        ]
        if review:
            roles.append(Role.objects.get(name="Review strings"))
        group.roles.add(*roles)
        user.groups.add(group)
        user.clear_permissions_cache()
        return user

    def create_second_component(self, project: Project | None = None) -> Component:
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            return Component.objects.create(
                name="Test 2",
                slug="test-2",
                project=self.project if project is None else project,
                repo=self.format_test_repo_url(self.git_repo_path),
                push=self.format_test_repo_url(self.git_repo_path),
                vcs="git",
                filemask="po/*.po",
                template="",
                file_format="po",
                new_base="",
                allow_translation_propagation=False,
            )

    def test_legacy_mt_task_without_origin_uses_addon_actor(self) -> None:
        translation = self.component2.translation_set.get(language_code="cs")
        unit = translation.unit_set.get(source="Hello, world!\n")
        with patch(
            "weblate.trans.autotranslate.fetch_machinery_matches",
            return_value={
                unit.pk: {
                    "translation": ["Legacy automatic translation"],
                    "quality": [100],
                    "origin": [None],
                }
            },
        ):
            result = auto_translate(
                user_id=None,
                mode="translate",
                q="state:<translated",
                auto_source="mt",
                source_component_id=None,
                engines=[],
                threshold=80,
                translation_id=translation.pk,
            )
        self.assertIn("1 string was updated", result["message"])
        changes = unit.change_set.filter(action=ActionEvents.AUTO)
        self.assertEqual(changes.count(), 1)
        change = changes.get()
        if change.user is None:
            self.fail("Automatic translation did not record an actor")
        self.assertEqual(change.user.username, "addon:autotranslate")
        self.assertEqual(change.author, change.user)

    def test_regular_reuse_keeps_indexed_source_lookup(self) -> None:
        source = self.get_unit("Hello, world!\n")
        source.translate(self.user, "Reusable translation", STATE_TRANSLATED)
        translation = self.component2.translation_set.get(language_code="cs")
        target = translation.unit_set.get(id_hash=source.id_hash)
        auto = AutoTranslate(
            translation=translation,
            user=self.user,
            q=f"id:{target.pk}",
            mode="translate",
        )
        with patch.object(
            auto, "collect_other_translations", wraps=auto.collect_other_translations
        ) as collect:
            auto.process_others([self.component.pk])
        sql = str(collect.call_args.args[0].query).upper()
        self.assertNotIn("COALESCE(", sql)
        self.assertNotIn('LEFT OUTER JOIN "TRANS_UNIT"', sql)
        self.assertNotIn("'BLOCKED'", sql)
        self.assertIn('MD5(LOWER("TRANS_UNIT"."SOURCE"))', sql)
        self.assertEqual(auto.updated, 1)

    @override_settings(LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH=False)
    def test_reuse_skips_oversized_alternatives(self) -> None:
        translation = self.component2.translation_set.get(language_code="cs")
        oversized_source = self.get_unit("Hello, world!\n")
        valid_source = self.get_unit("Thank you for using Weblate.")
        valid_target = translation.unit_set.get(id_hash=valid_source.id_hash)
        oversized_target = translation.unit_set.get(id_hash=oversized_source.id_hash)
        for alternatives in (
            ["short"] * (MAX_TRANSLATION_ALTERNATIVES + 1),
            ["x" * 2000] * (MAX_TRANSLATION_TOTAL_LENGTH // 2000 + 1),
        ):
            with self.subTest(alternatives=len(alternatives)):
                # Repository imports can store text above the user-write limits.
                Unit.objects.filter(pk=oversized_source.pk).update(
                    target=join_plural(alternatives), state=STATE_TRANSLATED
                )
                Unit.objects.filter(pk=valid_source.pk).update(
                    target="Reusable translation", state=STATE_TRANSLATED
                )
                Unit.objects.filter(
                    pk__in=[valid_target.pk, oversized_target.pk]
                ).update(target="", state=STATE_EMPTY)
                auto = AutoTranslate(
                    translation=translation,
                    user=self.user,
                    q=f"id:{valid_target.pk} OR id:{oversized_target.pk}",
                    mode="translate",
                )

                with patch.object(Component, "is_multivalue", True):
                    message = auto.perform(
                        auto_source="others",
                        engines=[],
                        threshold=100,
                        source_component_ids=[self.component.pk],
                    )

                self.assertIn("1 string was updated", message)
                self.assertIsNone(auto.failure_message)
                self.assertEqual(auto.updated, 1)
                self.assertEqual(auto.affected_unit_ids, {valid_target.pk})
                self.assertEqual(len(auto.get_warnings()), 1)
                self.assertIn("text length limit", auto.get_warnings()[0])
                self.assertEqual(auto.get_errors(), [])
                valid_target.refresh_from_db()
                oversized_target.refresh_from_db()
                self.assertEqual(valid_target.target, "Reusable translation")
                self.assertEqual(oversized_target.target, "")
                self.assertEqual(oversized_target.state, STATE_EMPTY)

    def test_others_matches_effective_source(self) -> None:
        source = self.get_unit("Hello, world!\n")
        target_translation = self.component2.translation_set.get(language_code="cs")
        target = self.get_unit("Hello, world!\n", translation=target_translation)
        source_parent = source.source_unit.unit_set.get(
            translation__language__code="de"
        )
        target_parent = target.source_unit.unit_set.get(
            translation__language__code="de"
        )
        source_parent.translate(
            self.user, "Unrelated source", STATE_TRANSLATED, propagate=False
        )
        target_parent.translate(
            self.user, "Parent source", STATE_TRANSLATED, propagate=False
        )
        project_ids = {self.project.pk, self.component2.project_id}
        for project_id in project_ids:
            WorkflowSetting.objects.create(
                project_id=project_id,
                language=target_translation.language,
                source_language=source_parent.translation.language,
            )
        source.refresh_from_db()
        source.translate(self.user, "Unrelated translation", STATE_TRANSLATED)
        auto = AutoTranslate(
            translation=target_translation,
            user=self.user,
            q=f"id:{target.pk}",
            mode="translate",
        )
        auto.process_others([self.component.pk])
        self.assertEqual(auto.updated, 0)
        source_parent.translate(
            self.user, "Parent source", STATE_NEEDS_REWRITING, propagate=False
        )
        auto.process_others([self.component.pk])
        self.assertEqual(auto.updated, 0)
        source_parent.translate(
            self.user, "Parent source", STATE_TRANSLATED, propagate=False
        )
        source.refresh_from_db()
        source.translate(self.user, "Matching translation", STATE_TRANSLATED)
        original_plural = source_parent.translation.plural
        other_plural = Plural.objects.create(
            language=original_plural.language,
            number=original_plural.number,
            formula="n > 1",
            type=original_plural.type,
        )
        Translation.objects.filter(pk=source_parent.translation_id).update(
            plural=other_plural
        )
        auto.process_others([self.component.pk])
        self.assertEqual(auto.updated, 0)
        # Separate rows with the same rules are semantically equivalent.
        Plural.objects.filter(pk=other_plural.pk).update(
            formula=original_plural.formula
        )
        auto.process_others([self.component.pk])
        target.refresh_from_db()
        self.assertEqual(target.target, source.target)
        self.assertEqual(auto.updated, 1)

    def prepare_restricted_source(self) -> tuple[Translation, Unit, Unit, Group]:
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        group = Group.objects.create(
            name="Restricted automatic translation",
            language_selection=SELECTION_ALL,
        )
        group.components.add(self.component2)
        group.roles.add(
            Role.objects.get(name="Translate"),
            Role.objects.get(name="Automatic translation"),
        )
        self.user.groups.add(group)
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.user.clear_permissions_cache()

        source_unit = self.get_unit("Hello, world!\n")
        Unit.objects.filter(pk=source_unit.pk).update(
            target="Restricted automatic translation\n", state=STATE_TRANSLATED
        )
        source_unit.refresh_from_db()
        target_translation = self.component2.translation_set.get(language_code="cs")
        target_unit = self.get_unit("Hello, world!\n", translation=target_translation)
        Unit.objects.filter(pk=target_unit.pk).update(target="", state=STATE_EMPTY)
        target_unit.refresh_from_db()
        return target_translation, source_unit, target_unit, group

    def test_restricted_other_component_sources(self) -> None:
        target_translation, source_unit, target_unit, group = (
            self.prepare_restricted_source()
        )
        auto = AutoTranslate(
            translation=target_translation,
            user=self.user,
            q="state:<translated",
            mode="translate",
        )

        with self.assertRaises(Component.DoesNotExist):
            auto.process_others([self.component.pk])

        auto.process_others(None)
        self.assertEqual(auto.updated, 0)
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, "")

        group.components.add(self.component)
        self.user.clear_permissions_cache()
        auto.process_others([self.component.pk])
        self.assertEqual(auto.updated, 1)
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, source_unit.target)

    def test_rechecks_restricted_source_access_during_execution(self) -> None:
        target_translation, _source_unit, target_unit, group = (
            self.prepare_restricted_source()
        )
        group.components.add(self.component)
        self.user.clear_permissions_cache()
        self.assertIn(self.component.pk, self.user.component_permissions)
        auto = AutoTranslate(
            translation=target_translation,
            user=self.user,
            q="state:<translated",
            mode="translate",
        )

        group.components.remove(self.component)
        self.user.clear_permissions_cache()
        message = auto.perform(
            auto_source="others",
            source_component_ids=[self.component.pk],
            engines=[],
            threshold=80,
        )

        self.assertEqual(message, "Automatic translation failed: Component not found.")
        self.assertEqual(auto.failure_message, message)
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, "")

    def test_repeated_execution_clears_failure_diagnostics(self) -> None:
        auto = AutoTranslate(
            translation=self.get_translation(),
            user=self.user,
            q="state:<translated",
            mode="translate",
        )
        with patch.object(
            auto,
            "process_mt",
            side_effect=[MachineTranslationError("Service unavailable"), None],
        ):
            auto.perform(
                auto_source="mt", engines=[], threshold=80, source_component_ids=None
            )
            self.assertEqual(auto.get_errors(), ["Service unavailable"])
            self.assertEqual(len(auto.get_error_details()), 1)
            self.assertIsNotNone(auto.failure_message)
            message = auto.perform(
                auto_source="mt", engines=[], threshold=80, source_component_ids=None
            )
        self.assertIsNone(auto.failure_message)
        self.assertEqual(auto.get_errors(), [])
        self.assertEqual(auto.get_error_details(), [])
        self.assertEqual(
            message, "Automatic translation completed, no strings were updated."
        )

    def test_trusted_restricted_other_component_sources(self) -> None:
        target_translation, source_unit, target_unit, _group = (
            self.prepare_restricted_source()
        )
        for user, enforce_permissions in (
            (get_test_actor(self), False),
            (self.user, False),
        ):
            for source_component_ids in (None, [self.component.pk]):
                source_is_eligible = (
                    source_component_ids is not None
                    or self.component.project_id
                    == target_translation.component.project_id
                )
                with self.subTest(
                    user=user,
                    enforce_permissions=enforce_permissions,
                    source_component_ids=source_component_ids,
                ):
                    Unit.objects.filter(pk=target_unit.pk).update(
                        target="", state=STATE_EMPTY
                    )
                    auto = AutoTranslate(
                        translation=target_translation,
                        user=user,
                        q="state:<translated",
                        mode="translate",
                        enforce_permissions=enforce_permissions,
                    )

                    auto.process_others(source_component_ids)

                    self.assertEqual(auto.updated, int(source_is_eligible))
                    target_unit.refresh_from_db()
                    self.assertEqual(
                        target_unit.target,
                        source_unit.target if source_is_eligible else "",
                    )

    def test_auto_form_filters_restricted_sources(self) -> None:
        _target_translation, _source_unit, _target_unit, _group = (
            self.prepare_restricted_source()
        )
        workspace = Workspace.objects.create(name="Restricted source workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])

        addon = AutoTranslateAddon(Addon(component=self.component2))
        for obj in (self.component2, self.project, workspace):
            with self.subTest(scope=type(obj).__name__):
                form = AutoForm(obj, self.user)
                self.assertNotIn(
                    self.component.pk,
                    {value for value, _label in form.fields["component"].choices},
                )

        addon_form = AutoAddonForm(self.user, addon)
        self.assertIn(
            self.component.pk,
            {value for value, _label in addon_form.fields["component"].choices},
        )

        data = {
            "mode": "translate",
            "q": "state:<translated",
            "auto_source": "others",
            "threshold": "80",
        }
        with patch.object(AutoForm, "COMPONENT_CHOICE_LIMIT", 1):
            for obj, reference in (
                (self.component2, str(self.component.pk)),
                (self.component2, self.component.slug),
                (self.component2, self.component.full_slug),
                (self.project, str(self.component.pk)),
                (self.project, self.component.slug),
                (self.project, self.component.full_slug),
            ):
                with self.subTest(scope=type(obj).__name__, reference=reference):
                    form = AutoForm(obj, self.user, data | {"component": reference})
                    self.assertFalse(form.is_valid())
                    self.assertIn("component", form.errors)

            addon_form = AutoAddonForm(
                self.user,
                addon,
                data=data | {"component": str(self.component.pk)},
            )
            self.assertTrue(addon_form.is_valid(), addon_form.errors)

    def test_auto_translation_view_skips_restricted_sources(self) -> None:
        target_translation, _source_unit, target_unit, _group = (
            self.prepare_restricted_source()
        )
        url = reverse(
            "auto_translation", kwargs={"path": target_translation.get_url_path()}
        )
        data = {
            "mode": "translate",
            "q": "state:<translated",
            "auto_source": "others",
            "threshold": "80",
        }

        response = self.client.post(url, data, follow=True)

        self.assertContains(
            response, "Automatic translation completed, no strings were updated."
        )
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, "")

        response = self.client.post(
            url, data | {"component": str(self.component.pk)}, follow=True
        )

        self.assertContains(response, "Select a valid choice.")
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, "")

    def create_autotranslate_activity_log(
        self, component: Component | None = None
    ) -> AddonActivityLog:
        if component is None:
            component = self.component2
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=component,
            run=False,
            configuration={
                "component": self.component.id,
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 100,
                "mode": "translate",
            },
        )
        return AddonActivityLog.objects.create(
            addon=addon.instance,
            component=component,
            event=AddonEvent.EVENT_COMPONENT_UPDATE,
            status=AddonActivityLog.Status.PENDING,
        )

    def test_none(self) -> None:
        """Test for automatic translation with no content."""
        response = self.client.post(
            reverse("auto_translation", kwargs=self.kw_translation)
        )
        self.assertRedirects(response, self.translation_url)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_task_metadata(self) -> None:
        category = self.create_category(project=self.component2.project)
        self.component2.category = category
        self.component2.save(update_fields=["category"])
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        self.component2.project.workspace = workspace
        self.component2.project.save(update_fields=["workspace"])
        translation = self.component2.translation_set.get(language_code="cs")
        project_language = ProjectLanguage(
            self.component2.project, language=translation.language
        )
        task_id = "01234567-89ab-cdef-0123-456789abcdef"
        task_metadata_key = get_task_metadata_key(task_id)
        self.addCleanup(cache.delete, task_metadata_key)

        targets = (
            (translation, None, translation.id),
            (self.component2, self.component2.id, None),
            (category, None, None),
            (project_language, None, None),
            (workspace, None, None),
        )
        for obj, component_id, translation_id in targets:
            with (
                self.subTest(obj=obj),
                patch("weblate.trans.views.edit.auto_translate.delay") as delay,
            ):
                cache.delete(task_metadata_key)
                delay.return_value.id = task_id
                response = self.client.post(
                    reverse("auto_translation", kwargs={"path": obj.get_url_path()}),
                    {
                        "auto_source": "others",
                        "threshold": "100",
                        "q": "state:<translated",
                        "mode": "translate",
                    },
                )

                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    get_task_metadata(task_id),
                    {
                        "component_id": component_id,
                        "translation_id": translation_id,
                        "user_id": self.user.id,
                    },
                )

    def make_different(self, language: str = "cs") -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n", language=language)

    def set_mismatched_plural(self) -> None:
        source_translation = self.get_translation()
        source_translation.plural = source_translation.language.plural_set.create(
            source=Plural.SOURCE_GETTEXT,
            number=2,
            formula="(n != 1)",
        )
        source_translation.save(update_fields=["plural"])

    def translate_plural_source(self) -> None:
        plural_unit = self.get_unit("Orangutan has %d banana.\n")
        plural_unit.translate(
            self.user,
            [
                "Orangutan ma %d banan.\n",
                "Orangutani maji %d banany.\n",
            ],
            STATE_TRANSLATED,
        )

    def perform_auto(
        self,
        expected=1,
        expected_count=None,
        path_params=None,
        success=True,
        prepare_source=True,
        **kwargs,
    ) -> None:
        if prepare_source:
            self.make_different()
        if path_params is None:
            path_params = {"path": [*self.component2.get_url_path(), "cs"]}
        url = reverse("auto_translation", kwargs=path_params)
        kwargs["auto_source"] = "others"
        kwargs["threshold"] = "100"
        if "q" not in kwargs:
            kwargs["q"] = "state:<translated"
        if "mode" not in kwargs:
            kwargs["mode"] = "translate"
        if self.use_component_id:
            kwargs["component"] = self.component.id
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, kwargs, follow=True)
        if expected == 0:
            expected_string = (
                "Automatic translation completed, no strings were updated."
            )
        elif expected == 1:
            expected_string = "Automatic translation completed, 1 string was updated."
        else:
            expected_string = (
                f"Automatic translation completed, {expected} strings were updated."
            )

        if success:
            self.assertRedirects(response, reverse("show", kwargs=path_params))
            self.assertContains(response, expected_string)

        # Check we've translated something
        component = Component.objects.get(pk=self.component2.pk)
        translation = component.translation_set.get(language_code="cs")
        with self.captureOnCommitCallbacks(execute=True):
            translation.invalidate_cache()
        if expected_count is None:
            expected_count = expected
        if kwargs["mode"] == "suggest":
            self.assertEqual(translation.stats.suggestions, expected_count)
        elif kwargs["mode"] == "fuzzy":
            self.assertEqual(translation.stats.fuzzy, expected_count)
        else:
            self.assertEqual(translation.stats.translated, expected_count)

    def test_different(self) -> None:
        """Test for automatic translation with different content."""
        self.perform_auto()

    def test_context_matches_and_fallback(self) -> None:
        source_units = list(self.translation.unit_set.order_by("pk")[:4])
        for unit, context, target in zip(
            source_units,
            ("verb", "adjective", "", "adjective"),
            ("Otevřít", "Otevřeno", "Prázdný kontext", "Later match"),
            strict=True,
        ):
            Unit.objects.filter(pk=unit.pk).update(
                source="Open", context=context, target=target, state=STATE_TRANSLATED
            )
        translation = self.component2.translation_set.get(language_code="cs")
        target_unit = translation.unit_set.earliest("pk")
        for mode in ("translate", "suggest"):
            for context, expected in (
                ("verb", "Otevřít"),
                ("adjective", "Otevřeno"),
                ("", "Prázdný kontext"),
                ("unknown", "Otevřít"),
                ("Adjective", "Otevřít"),
            ):
                with self.subTest(mode=mode, context=context):
                    target_unit.suggestion_set.all().delete()
                    Unit.objects.filter(pk=target_unit.pk).update(
                        source="Open", context=context, target="", state=STATE_EMPTY
                    )
                    auto = AutoTranslate(
                        translation=translation,
                        user=self.user,
                        q="",
                        mode=mode,
                        unit_ids=[target_unit.pk],
                    )
                    auto.process_others(
                        [self.component.pk] if self.use_component_id else None
                    )
                    self.assertEqual(auto.updated, 1)
                    target_unit.refresh_from_db()
                    if mode == "suggest":
                        self.assertEqual(
                            target_unit.suggestion_set.get().target, expected
                        )
                    else:
                        self.assertEqual(target_unit.target, expected)

    def test_context_precedes_component_priority(self) -> None:
        first = self.get_unit("Hello, world!\n")
        translation = self.component2.translation_set.get(language_code="cs")
        second = translation.unit_set.earliest("pk")
        Unit.objects.filter(pk=first.pk).update(
            source="Open", context="verb", target="Otevřít", state=STATE_TRANSLATED
        )
        Unit.objects.filter(pk=second.pk).update(
            source="Open",
            context="adjective",
            target="Otevřeno",
            state=STATE_TRANSLATED,
        )
        auto = AutoTranslate(
            translation=translation, user=self.user, q="", mode="translate"
        )
        sources = Unit.objects.filter(pk__in=[first.pk, second.pk])
        for component_ids in (
            [self.component.pk, self.component2.pk],
            [self.component2.pk, self.component.pk],
        ):
            with self.subTest(component_ids=component_ids):
                with self.assertNumQueries(1):
                    contexts, fallback = auto.collect_other_translations(
                        sources, component_ids
                    )
                self.assertEqual(contexts["Open", "adjective"], ["Otevřeno"])
                self.assertEqual(
                    fallback["Open"],
                    [
                        "Otevřít"
                        if component_ids[0] == self.component.pk
                        else "Otevřeno"
                    ],
                )
        target_unit = translation.unit_set.exclude(pk=second.pk).earliest("pk")
        Unit.objects.filter(pk=target_unit.pk).update(
            source="Open", context="adjective", target="", state=STATE_EMPTY
        )
        auto.unit_ids = [target_unit.pk]
        auto.process_others([self.component.pk, self.component2.pk])
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, "Otevřeno")

        Unit.objects.filter(pk=first.pk).update(context="adjective")
        contexts, _fallback = auto.collect_other_translations(
            sources, [self.component.pk, self.component2.pk]
        )
        self.assertEqual(contexts["Open", "adjective"], ["Otevřít"])

    def test_context_match_skips_incompatible_plurals(self) -> None:
        self.set_mismatched_plural()
        self.translate_plural_source()
        source_unit = self.get_unit("Orangutan has %d banana.\n")
        translation = self.component2.translation_set.get(language_code="cs")
        compatible_unit = self.get_unit(
            "Orangutan has %d banana.\n", translation=translation
        )
        target = ["Jeden banán\n", "Dva banány\n", "Pět banánů\n"]
        compatible_unit.translate(self.user, target, STATE_TRANSLATED, propagate=False)
        Unit.objects.filter(pk=source_unit.pk).update(context="matching")
        Unit.objects.filter(pk=compatible_unit.pk).update(context="fallback")
        auto = AutoTranslate(
            translation=translation, user=self.user, q="", mode="translate"
        )
        contexts, fallback = auto.collect_other_translations(
            Unit.objects.filter(pk__in=[source_unit.pk, compatible_unit.pk]),
            [self.component.pk, self.component2.pk],
        )
        self.assertNotIn((source_unit.source, "matching"), contexts)
        self.assertEqual(contexts[source_unit.source, "fallback"], target)
        self.assertEqual(fallback[source_unit.source], target)
        self.assertEqual(len(auto.warnings), 1)
        self.assertIn("do not match the target translation", auto.warnings[0])

    def restrict_direct_editing(self) -> Translation:
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        self.user.groups.clear()
        group = Group.objects.create(
            name="Restricted automatic translation",
            language_selection=SELECTION_ALL,
        )
        group.components.add(self.component2)
        group.roles.add(
            Role.objects.get(name="Translate"),
            Role.objects.get(name="Automatic translation"),
        )
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        translation = self.component2.translation_set.get(language_code="cs")
        WorkflowSetting.objects.create(
            project=translation.component.project,
            language=translation.language,
            restrict_direct_editing=True,
        )
        return Translation.objects.get(component=self.component2, language_code="cs")

    def test_restrict_direct_editing_blocks_automatic_translation(self) -> None:
        self.make_different()
        translation = self.restrict_direct_editing()

        self.assertTrue(self.user.has_perm("translation.auto", translation))
        self.perform_auto(expected=0, prepare_source=False)

    def test_restrict_direct_editing_allows_automatic_suggestions(self) -> None:
        self.make_different()
        translation = self.restrict_direct_editing()

        self.assertTrue(self.user.has_perm("translation.auto", translation))
        self.assertTrue(self.user.has_perm("suggestion.add", translation))
        self.perform_auto(mode="suggest", prepare_source=False)

    def test_restrict_direct_editing_in_component_batch(self) -> None:
        self.make_different()
        self.make_different("de")
        translation = self.restrict_direct_editing()
        german = self.component2.translation_set.get(language_code="de")
        initial_german_translated = german.stats.translated

        self.perform_auto(
            expected=1,
            expected_count=0,
            path_params={"path": self.component2.get_url_path()},
            prepare_source=False,
        )

        translation = Translation.objects.get(pk=translation.pk)
        german = Translation.objects.get(pk=german.pk)
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(german.stats.translated, initial_german_translated + 1)

    def test_batch_preloads_workflow_settings(self) -> None:
        translation = self.component2.translation_set.get(language_code="cs")
        setting = WorkflowSetting.objects.create(
            project=translation.component.project,
            language=translation.language,
            restrict_direct_editing=True,
        )

        auto = BatchAutoTranslate(
            self.component2,
            user=self.user,
            q="state:<translated",
            mode="translate",
        )

        self.assertGreater(len(auto.translations), 1)
        with self.assertNumQueries(0):
            workflow_settings = [item.workflow_settings for item in auto.translations]
            restrictions = [item.restrict_direct_editing for item in auto.translations]
        self.assertIn(setting, workflow_settings)
        self.assertIn(True, restrictions)
        self.assertIn(False, restrictions)

    def test_readonly_empty_target_source_candidate(self) -> None:
        """Skip source candidates with empty targets even when read-only."""
        source_unit = self.get_unit("Hello, world!\n")
        Unit.objects.filter(pk=source_unit.pk).update(
            state=STATE_READONLY,
            target="",
        )
        translation = self.component2.translation_set.get(language_code="cs")
        target_unit = self.get_unit("Hello, world!\n", translation=translation)
        initial_pending = PendingUnitChange.objects.filter(unit=target_unit).count()

        result = auto_translate(
            translation_id=translation.id,
            user_id=self.user.id,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.target, "")
        self.assertFalse(target_unit.automatically_translated)
        self.assertEqual(
            PendingUnitChange.objects.filter(unit=target_unit).count(),
            initial_pending,
        )

    def test_plural_mismatch_warning(self) -> None:
        self.set_mismatched_plural()
        self.edit_unit("Thank you for using Weblate.", "Diky za pouzivani Weblate.")
        self.translate_plural_source()
        path_params = {"path": [*self.component2.get_url_path(), "cs"]}

        response = self.client.post(
            reverse("auto_translation", kwargs=path_params),
            {
                "auto_source": "others",
                "component": self.component.id,
                "threshold": "100",
                "q": "state:<translated",
                "mode": "translate",
            },
            follow=True,
        )

        self.assertRedirects(response, reverse("show", kwargs=path_params))
        self.assertContains(
            response,
            "Automatic translation completed, 1 string was updated.",
        )
        self.assertContains(response, "do not match the target translation")

        translation = self.component2.translation_set.get(language_code="cs")
        singular = self.get_unit(
            "Thank you for using Weblate.", translation=translation
        )
        self.assertEqual(singular.target, "Diky za pouzivani Weblate.")
        target_plural = self.get_unit(
            "Orangutan has %d banana.\n", translation=translation
        )
        self.assertEqual(target_plural.get_target_plurals(), ["", "", ""])

    def test_plural_mismatch_task_warning(self) -> None:
        self.set_mismatched_plural()
        self.edit_unit("Thank you for using Weblate.", "Diky za pouzivani Weblate.")
        self.translate_plural_source()
        activity_log = self.create_autotranslate_activity_log()

        result = auto_translate(
            translation_id=self.component2.translation_set.get(language_code="cs").id,
            user_id=self.user.id,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
            activity_log_id=activity_log.id,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, 1 string was updated.",
        )
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(
            result["_warning_details"][0]["component_ids"], [self.component.pk]
        )
        self.assertEqual(
            result["_warning_details"][0]["message"], result["warnings"][0]
        )
        self.assertNotIn(
            str(self.component), result["_warning_details"][0]["public_message"]
        )
        self.assertIn("do not match the target translation", result["warnings"][0])
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.SUCCESS)
        self.assertEqual(
            activity_log.details["result"]["message"],
            "Automatic translation completed, 1 string was updated.",
        )
        self.assertEqual(len(activity_log.details["result"]["warnings"]), 1)
        self.assertIn(
            "do not match the target translation",
            activity_log.details["result"]["warnings"][0],
        )

    def test_ambiguous_saved_engine_records_failure_result(self) -> None:
        project = self.component2.project
        MachineryInstallation.objects.create(project=project, engine="openai")
        activity_log = self.create_autotranslate_activity_log()
        MachineryInstallation.objects.create(project=project, engine="openai")
        translation = self.component2.translation_set.get(language_code="cs")

        result = auto_translate(
            translation_id=translation.pk,
            user_id=self.user.pk,
            mode="translate",
            q="state:<translated",
            auto_source="mt",
            source_component_id=None,
            engines=["openai"],
            threshold=100,
            activity_log_id=activity_log.pk,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed with errors, no strings were updated.",
        )
        self.assertEqual(
            result["errors"], ["Select an available installation using openai:<id>"]
        )
        self.assertTrue(result["_automatic_translation_failed"])
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(activity_log.details["result"], result)

    def test_batch_parse_time_budget_exhaustion_records_result(self) -> None:
        activity_log = self.create_autotranslate_activity_log()
        original_process = AutoTranslate.process_others
        calls = 0

        def process_others(
            auto: AutoTranslate, source_component_ids: list[int] | None
        ) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                with search_budget_session() as budget:
                    budget.expired = True
                raise SearchBudgetExceededError(related=True)
            original_process(auto, source_component_ids)

        with patch.object(AutoTranslate, "process_others", process_others):
            result = auto_translate(
                component_id=self.component2.pk,
                user_id=self.user.pk,
                mode="translate",
                q="(comment:alpha OR suggestion:beta) AND comment_author:alice",
                auto_source="others",
                source_component_id=self.component.pk,
                engines=[],
                threshold=100,
                activity_log_id=activity_log.pk,
            )

        self.assertEqual(calls, 2)
        self.assertTrue(result["_automatic_translation_failed"])
        self.assertEqual(result["errors"], ["Search query is too complex."])
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(activity_log.details["result"]["errors"], result["errors"])

    def test_batch_budget_exhaustion_preserves_prior_errors(self) -> None:
        translation = self.component2.translation_set.get(language_code="cs")
        expected_errors = ["Earlier translation failed", "Search query is too complex."]

        for prior_errors in (
            ("Earlier translation failed",),
            ("Earlier translation failed", "Search query is too complex."),
        ):
            with self.subTest(prior_errors=prior_errors):
                activity_log = self.create_autotranslate_activity_log()

                def fail_after_prior_error(
                    batch: BatchAutoTranslate,
                    *,
                    prior_errors: tuple[str, ...] = prior_errors,
                    **kwargs,
                ) -> None:
                    batch.errors.extend(prior_errors)
                    batch.updated = 1
                    raise SearchBudgetExceededError(related=True)

                with patch.object(
                    BatchAutoTranslate, "perform", fail_after_prior_error
                ):
                    result = auto_translate(
                        translation_id=translation.pk,
                        user_id=self.user.pk,
                        mode="translate",
                        q="state:<translated",
                        auto_source="others",
                        source_component_id=self.component.pk,
                        engines=[],
                        threshold=100,
                        activity_log_id=activity_log.pk,
                    )

                self.assertEqual(
                    result["message"],
                    "Automatic translation completed with errors, 1 string was updated.",
                )
                self.assertEqual(result["errors"], expected_errors)
                activity_log.refresh_from_db()
                self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
                self.assertEqual(
                    activity_log.details["result"]["errors"], result["errors"]
                )

    def test_activity_summary_is_not_localized(self) -> None:
        activity = self.create_autotranslate_activity_log()
        translation = self.component2.translation_set.get(language_code="cs")
        self.user.profile.language = "cs"
        self.user.profile.save(update_fields=["language"])
        result = auto_translate(
            translation_id=translation.pk,
            user_id=self.user.pk,
            mode="translate",
            q="id:0",
            auto_source="others",
            source_component_id=None,
            engines=[],
            threshold=80,
            activity_log_id=activity.pk,
        )
        message = "Automatic translation completed, no strings were updated."
        with override("cs"):
            self.assertEqual(result["message"], gettext(message))
        activity.refresh_from_db()
        self.assertEqual(activity.details["result"]["message"], message)

    def test_autotranslate_missing_target_returns_result_dict(self) -> None:
        activity_log = self.create_autotranslate_activity_log()
        translation = self.component2.translation_set.get(language_code="cs")
        translation_id = translation.id
        translation.delete()

        result = auto_translate(
            translation_id=translation_id,
            user_id=self.user.id,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
            activity_log_id=activity_log.id,
        )

        self.assertEqual(
            result,
            {
                "message": "Automatic translation skipped because the target no longer exists.",
                "warnings": [],
                "errors": [],
            },
        )
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.SKIPPED)
        self.assertEqual(activity_log.details["reason"], "target-missing")

    def test_suggest(self) -> None:
        """Test for automatic suggestion."""
        self.perform_auto(mode="suggest")
        self.perform_auto(0, 1, mode="suggest")

    def test_approved(self) -> None:
        """Test for automatic suggestion."""
        self.perform_auto(mode="approved")
        self.perform_auto(0, 1, mode="approved")

    def test_approved_requires_review_permission(self) -> None:
        limited_user = self.create_limited_auto_user()
        translation = self.component2.translation_set.get(language_code="cs")
        unit = self.get_unit("Hello, world!\n", translation=translation)

        self.assertTrue(limited_user.has_perm("translation.auto", translation))
        self.assertTrue(limited_user.has_perm("unit.edit", unit))
        self.assertFalse(limited_user.has_perm("unit.review", unit))

        self.make_different()
        result = auto_translate(
            translation_id=translation.id,
            user_id=limited_user.id,
            mode="approved",
            q="state:<translated",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        unit.refresh_from_db()
        self.assertNotEqual(unit.state, STATE_APPROVED)

    def test_approved_edit_requires_review_permission(self) -> None:
        limited_user = self.create_limited_auto_user()
        source = self.get_unit("Hello, world!\n")
        source.translate(
            self.user, "Automatic translation\n", STATE_TRANSLATED, propagate=False
        )
        translation = self.component2.translation_set.get(language_code="cs")
        unit = self.get_unit("Hello, world!\n", translation=translation)
        unit.translate(
            self.user, "Approved translation\n", STATE_APPROVED, propagate=False
        )

        self.assertTrue(limited_user.has_perm("translation.auto", translation))
        self.assertFalse(limited_user.has_perm("unit.edit", unit))

        result = auto_translate(
            translation_id=translation.id,
            user_id=limited_user.id,
            mode="translate",
            q="state:approved",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Approved translation\n")
        self.assertEqual(unit.state, STATE_APPROVED)

    def test_reviewer_can_automatically_edit_approved(self) -> None:
        reviewer = self.create_limited_auto_user(review=True)
        source = self.get_unit("Hello, world!\n")
        source.translate(
            self.user, "Automatic translation\n", STATE_TRANSLATED, propagate=False
        )
        translation = self.component2.translation_set.get(language_code="cs")
        unit = self.get_unit("Hello, world!\n", translation=translation)
        unit.translate(
            self.user, "Approved translation\n", STATE_APPROVED, propagate=False
        )

        self.assertTrue(reviewer.has_perm("unit.edit", unit))

        result = auto_translate(
            translation_id=translation.id,
            user_id=reviewer.id,
            mode="translate",
            q="state:approved",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, 1 string was updated.",
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Automatic translation\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)

    def test_glossary_edit_permission_required(self) -> None:
        limited_user = self.create_limited_auto_user()
        self.component2.is_glossary = True
        self.component2.save(update_fields=["is_glossary"])
        source = self.get_unit("Hello, world!\n")
        source.translate(
            self.user, "Automatic translation\n", STATE_TRANSLATED, propagate=False
        )
        translation = self.component2.translation_set.get(language_code="cs")
        unit = self.get_unit("Hello, world!\n", translation=translation)
        Unit.objects.filter(pk=unit.pk).update(target="", state=STATE_EMPTY)
        unit.refresh_from_db()

        self.assertTrue(unit.translation.component.is_glossary)
        self.assertTrue(limited_user.has_perm("translation.auto", translation))
        self.assertFalse(limited_user.has_perm("unit.edit", unit))

        result = auto_translate(
            translation_id=translation.id,
            user_id=limited_user.id,
            mode="translate",
            q=f"id:{unit.pk}",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "")

    def test_trusted_automatic_translation_can_edit_approved(self) -> None:
        limited_user = self.create_limited_auto_user()
        source = self.get_unit("Hello, world!\n")
        source.translate(
            self.user, "Automatic translation\n", STATE_TRANSLATED, propagate=False
        )
        translation = self.component2.translation_set.get(language_code="cs")
        unit = self.get_unit("Hello, world!\n", translation=translation)
        unit.translate(
            self.user, "Approved translation\n", STATE_APPROVED, propagate=False
        )
        auto = AutoTranslate(
            translation=translation,
            user=limited_user,
            q="state:approved",
            mode="translate",
            enforce_permissions=False,
        )

        auto.process_others([self.component.pk])

        self.assertEqual(auto.updated, 1)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Automatic translation\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)

    def test_fuzzy(self) -> None:
        """Test for automatic suggestion in fuzzy mode."""
        self.perform_auto(mode="fuzzy")

    def test_inconsistent(self) -> None:
        self.perform_auto(0, q="check:inconsistent")

    def test_overwrite(self) -> None:
        self.perform_auto(overwrite="1")

    def test_autotranslate_component(self) -> None:
        self.make_different("de")
        de_translation = self.component2.translation_set.get(language_code="de")
        initial_stats = de_translation.stats.translated
        self.perform_auto(
            path_params={"path": self.component2.get_url_path()},
            expected=2,
            expected_count=1,  # we only expect one new translation in 'cs'
        )
        component = Component.objects.get(pk=self.component2.pk)
        de_translation = component.translation_set.get(language_code="de")
        with self.captureOnCommitCallbacks(execute=True):
            de_translation.invalidate_cache()
        self.assertEqual(de_translation.stats.translated, initial_stats + 1)

    def test_autotranslate_category(self) -> None:
        self.component.category = self.create_category(project=self.project)
        category = self.component.category
        if self.component2.project != self.project:
            category = self.create_category(project=self.component2.project)
        self.component2.category = category
        self.component.save()
        self.component2.save()

        self.make_different("de")

        self.perform_auto(
            path_params={"path": category.get_url_path()},
            expected=2,
            expected_count=1,  # we only expect one new translation in 'cs'
        )

    def test_autotranslate_project_language(self) -> None:
        project_language = ProjectLanguage(
            self.component2.project,
            language=Language.objects.get(code="cs"),
        )
        self.make_different("de")

        self.perform_auto(
            path_params={"path": project_language.get_url_path()},
            expected_count=1,
            expected=1,
        )

    def test_autotranslate_project_language_limited_membership(self) -> None:
        czech = Language.objects.get(code="cs")
        project_language = ProjectLanguage(self.component2.project, language=czech)
        group = Group.objects.create(
            name="Czech automatic translation",
            language_selection=SELECTION_ALL,
        )
        group.projects.add(self.component2.project)
        group.roles.add(Role.objects.get(name="Automatic translation"))
        self.user.groups.add(group)
        TeamMembership.objects.get(user=self.user, group=group).limit_languages.add(
            czech
        )
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        self.user.clear_permissions_cache()

        response = self.client.get(
            reverse("show", kwargs={"path": project_language.get_url_path()})
        )
        self.assertContains(response, "Automatic translation")
        self.assertFalse(
            self.user.has_perm("translation.auto", self.component2.project)
        )
        self.assertTrue(self.user.has_perm("translation.auto", project_language))

        self.perform_auto(
            path_params={"path": project_language.get_url_path()},
            expected_count=1,
            expected=1,
        )

    def test_autotranslate_workspace(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        Project.objects.filter(
            pk__in={self.project.pk, self.component2.project_id}
        ).update(workspace=workspace)

        response = self.client.get(workspace.get_absolute_url())
        self.assertContains(response, "Batch automatic translation")

        self.make_different()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("auto_translation", kwargs={"path": workspace.get_url_path()}),
                {
                    "auto_source": "others",
                    "threshold": "100",
                    "q": "state:<translated",
                    "mode": "translate",
                },
                follow=True,
            )
        self.assertRedirects(response, workspace.get_absolute_url())
        self.assertContains(
            response, "Automatic translation completed, 1 string was updated."
        )
        translation = self.component2.translation_set.get(language_code="cs")
        with self.captureOnCommitCallbacks(execute=True):
            translation.invalidate_cache()
        self.assertEqual(translation.stats.translated, 1)

    @override_settings(
        WEBLATE_MACHINERY=(
            *settings.WEBLATE_MACHINERY,
            "weblate.machinery.dummy.DummyTranslation",
        )
    )
    def test_autotranslate_workspace_project_machinery_settings(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        self.project.workspace = workspace
        self.component2.project.workspace = workspace
        identifier = DummyTranslation.get_identifier()
        self.project.save(update_fields=["workspace"])
        installation = MachineryInstallation.objects.create(
            project=self.project, engine=identifier
        )
        self.component2.project.save(update_fields=["workspace"])
        MachineryInstallation.objects.filter(
            engine=identifier, project__isnull=True, workspace__isnull=True
        ).delete()

        response = self.client.get(workspace.get_absolute_url())

        self.assertContains(response, f'value="{installation.selector}"')
        self.assertContains(response, "Dummy")

    @override_settings(
        WEBLATE_MACHINERY=(
            *settings.WEBLATE_MACHINERY,
            "weblate.machinery.dummy.DummyTranslation",
        )
    )
    def test_autotranslate_workspace_machine_translation(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        project = Project.objects.create(
            name="Machine translation project",
            slug="machine-translation-project",
            web="https://nonexisting.weblate.org/",
            workspace=workspace,
        )
        component = self.create_po_new_base(name="Machine component", project=project)
        identifier = DummyTranslation.get_identifier()
        MachineryInstallation.objects.create(project=project, engine=identifier)

        result = auto_translate(
            workspace_id=str(workspace.pk),
            user_id=self.user.id,
            mode="translate",
            q="state:<translated",
            auto_source="mt",
            source_component_id=None,
            engines=[identifier],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, 2 strings were updated.",
        )
        translation = component.translation_set.get(language_code="cs")
        unit = self.get_unit("Hello, world!\n", translation=translation)
        self.assertIn(unit.target, {"Nazdar světe!\n", "Ahoj světe!\n"})

    def test_workspace_continues_after_ambiguous_saved_engine(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        MachineryInstallation.objects.create(project=self.project, engine="openai")
        MachineryInstallation.objects.create(project=self.project, engine="openai")
        project = Project.objects.create(
            name="Unambiguous project",
            slug="unambiguous-project",
            workspace=workspace,
        )
        component = self.create_po_new_base(
            name="Unambiguous component", project=project
        )
        MachineryInstallation.objects.create(project=project, engine="openai")
        auto = BatchAutoTranslate(
            workspace, user=self.user, q="state:<translated", mode="translate"
        )
        # Process the ambiguous project before the project that can translate.
        auto.translations = sorted(
            auto.translations,
            key=lambda translation: translation.component.project_id != self.project.pk,
        )
        with patch(
            "weblate.trans.autotranslate.fetch_machinery_matches", return_value={}
        ) as fetch_matches:
            message = auto.perform(
                auto_source="mt",
                engines=["openai"],
                threshold=100,
                source_component_ids=None,
            )
        self.assertEqual(
            message,
            "Automatic translation completed with errors, no strings were updated.",
        )
        self.assertTrue(auto.errors)
        fetch_matches.assert_called()
        for call in fetch_matches.call_args_list:
            self.assertTrue(call.kwargs["units"])
            self.assertEqual(
                {unit.translation.component_id for unit in call.kwargs["units"]},
                {component.pk},
            )

    def test_autotranslate_workspace_ignores_locked_components(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        Project.objects.filter(
            pk__in={self.project.pk, self.component2.project_id}
        ).update(workspace=workspace)
        locked_component = self.create_po_new_base(
            name="Locked component", project=self.project
        )
        locked_component.locked = True
        locked_component.save(update_fields=["locked"])

        self.make_different()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("auto_translation", kwargs={"path": workspace.get_url_path()}),
                {
                    "auto_source": "others",
                    "threshold": "100",
                    "q": "state:<translated",
                    "mode": "translate",
                },
                follow=True,
            )

        self.assertRedirects(response, workspace.get_absolute_url())
        self.assertContains(
            response, "Automatic translation completed, 1 string was updated."
        )

    def test_autotranslate_workspace_skips_mismatched_selected_source(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        self.project.workspace = workspace
        self.component2.project.workspace = workspace
        self.component.source_language = Language.objects.get(code="de")
        self.project.save(update_fields=["workspace"])
        self.component2.project.save(update_fields=["workspace"])
        self.component.save(update_fields=["source_language"])

        self.make_different()
        result = auto_translate(
            workspace_id=str(workspace.pk),
            user_id=self.user.id,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            source_component_id=self.component.id,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        self.assertEqual(
            result["warnings"],
            [
                (
                    "Automatic translation skipped some translations because selected "
                    "source components use a different source language."
                )
            ],
        )

    def test_autotranslate_workspace_skips_target_as_source(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        self.project.workspace = workspace
        self.component.source_language = Language.objects.get(code="de")
        self.project.save(update_fields=["workspace"])
        self.component.save(update_fields=["source_language"])

        self.make_different()
        result = auto_translate(
            workspace_id=str(workspace.pk),
            user_id=self.user.id,
            mode="fuzzy",
            q="state:translated",
            auto_source="others",
            source_component_id=None,
            engines=[],
            threshold=100,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        self.assertEqual(
            result["warnings"],
            [
                (
                    "Automatic translation skipped some translations because "
                    "no other source components were available."
                )
            ],
        )

    def test_autotranslate_fail(self) -> None:
        # invalid object type
        self.perform_auto(
            expected=0, path_params={"path": self.project.get_url_path()}, success=False
        )

        self.user.is_superuser = False
        self.user.save()

        # test missing autotranslate permission on translation
        self.perform_auto(expected=0, success=False)

        # test missing autotranslate permission on project language
        project_language = ProjectLanguage(
            self.project,
            language=Language.objects.get(code="cs"),
        )
        self.perform_auto(
            expected=0,
            path_params={"path": project_language.get_url_path()},
            success=False,
        )

        # test missing autotranslate permission on category
        category = self.create_category(project=self.project)
        self.component.category = self.component2.category = category
        self.component.save()
        self.perform_auto(
            path_params={"path": category.get_url_path()}, expected=0, success=False
        )
        self.perform_auto(
            path_params={"path": self.component.get_url_path()},
            expected=0,
            success=False,
        )

        # test invalid arguments
        with self.assertRaises(ValueError):
            auto_translate(
                user_id=None,
                mode="suggest",
                q="state:<translated",
                auto_source="others",
                source_component_id=None,
                engines=["weblate"],
                threshold=100,
            )

        with self.assertRaises(ValueError):
            auto_translate(
                user_id=None,
                mode="suggest",
                q="state:<translated",
                auto_source="others",
                source_component_id=None,
                engines=["weblate"],
                threshold=100,
                project_id=1,
            )

    def test_labeling(self) -> None:
        self.perform_auto(overwrite="1")
        translation = self.component2.translation_set.get(language_code="cs")
        self.assertEqual(
            translation.unit_set.filter(automatically_translated=True).count(),
            1,
        )
        self.edit_unit("Thank you for using Weblate.", "Díky za používání Weblate.")
        self.assertEqual(
            translation.unit_set.filter(automatically_translated=True).count(),
            1,
        )
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n", translation=translation)
        self.assertEqual(
            translation.unit_set.filter(automatically_translated=True).count(),
            0,
        )

    def test_automatically_translated_column(self) -> None:
        """Test that automatically_translated column is set correctly."""
        translation = self.component2.translation_set.get(language_code="cs")
        self.assertEqual(
            translation.unit_set.filter(automatically_translated=True).count(),
            0,
        )

        self.perform_auto(overwrite="1")

        auto_unit = translation.unit_set.filter(automatically_translated=True).first()
        self.assertIsNotNone(auto_unit)
        self.assertTrue(auto_unit.automatically_translated)

        auto_unit.translate(
            self.user,
            "Manually edited translation",
            auto_unit.state,
        )

        auto_unit.refresh_from_db()
        self.assertFalse(auto_unit.automatically_translated)

        self.assertEqual(
            translation.unit_set.filter(automatically_translated=True).count(),
            0,
        )

    def test_autotranslate_creates_change_and_pending(self) -> None:
        """Auto-translation creates Change and PendingUnitChange records in bulk."""
        self.make_different()
        translation = self.component2.translation_set.get(language_code="cs")

        initial_change_count = Change.objects.count()
        initial_pending_count = PendingUnitChange.objects.count()

        self.perform_auto()

        self.assertGreater(Change.objects.count(), initial_change_count)
        self.assertTrue(Change.objects.filter(action=ActionEvents.AUTO).exists())
        self.assertGreater(PendingUnitChange.objects.count(), initial_pending_count)
        auto_translated_unit = translation.unit_set.get(automatically_translated=True)
        self.assertTrue(
            PendingUnitChange.objects.filter(unit=auto_translated_unit).exists()
        )

    def test_autotranslate_component_uses_supplied_user(self) -> None:
        self.make_different()
        translation = self.component2.translation_set.get(language_code="cs")

        auto_translate_component(
            self.component2.id,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            engines=[],
            threshold=100,
            source_component_id=self.component.id,
            user_id=self.user.id,
        )

        auto_translated_unit = translation.unit_set.get(automatically_translated=True)
        self.assertEqual(
            auto_translated_unit.change_set.get(action=ActionEvents.AUTO).author,
            self.user,
        )
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit=auto_translated_unit,
                author=self.user,
                automatically_translated=True,
            ).exists()
        )

    def test_autotranslate_component_stores_activity_log_result(self) -> None:
        self.make_different()
        activity_log = self.create_autotranslate_activity_log()

        result = auto_translate_component(
            self.component2.id,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            engines=[],
            threshold=100,
            source_component_id=self.component.id,
            user_id=self.user.id,
            activity_log_id=activity_log.id,
        )

        self.assertEqual(
            result["message"],
            "Automatic translation completed, 1 string was updated.",
        )
        self.assertEqual(result["warnings"], [])
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.SUCCESS)
        self.assertEqual(activity_log.details["result"], result)

    def test_autotranslate_component_failure_updates_activity_log(self) -> None:
        activity_log = self.create_autotranslate_activity_log()

        with patch("weblate.utils.errors.report_error"):
            task_result = auto_translate_component.apply(
                kwargs={
                    "component_id": 0,
                    "mode": "translate",
                    "q": "state:<translated",
                    "auto_source": "others",
                    "engines": [],
                    "threshold": 100,
                    "source_component_id": self.component.id,
                    "user_id": self.user.id,
                    "activity_log_id": activity_log.id,
                },
                throw=False,
            )

        self.assertTrue(task_result.failed())
        self.assertIsInstance(task_result.result, Component.DoesNotExist)
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertIn(
            "Component matching query does not exist", activity_log.details["result"]
        )

    def test_command(self) -> None:
        call_command("auto_translate", "test", "test", "cs")

    def test_command_add_error(self) -> None:
        with self.assertRaises(CommandError):
            call_command("auto_translate", "test", "test", "ia", add=True)

    def test_command_mt(self) -> None:
        MachineryInstallation.objects.get_or_create(
            engine="weblate", project=None, workspace=None
        )
        call_command("auto_translate", "--mt", "weblate", "test", "test", "cs")

    def test_command_mt_installation_selector(self) -> None:
        installation, _ = MachineryInstallation.objects.get_or_create(
            engine="weblate", project=None, workspace=None
        )
        installation.slug = "preferred"
        installation.save(update_fields=["slug"])
        for selector in (installation.selector, "weblate:preferred"):
            with self.subTest(selector=selector):
                call_command("auto_translate", "--mt", selector, "test", "test", "cs")
        with self.assertRaises(CommandError):
            call_command(
                "auto_translate", "--mt", "weblate:missing", "test", "test", "cs"
            )

    def test_command_mt_error(self) -> None:
        with self.assertRaises(CommandError):
            call_command("auto_translate", "--mt", "invalid", "test", "test", "ia")
        with self.assertRaises(CommandError):
            call_command(
                "auto_translate", "--threshold", "invalid", "test", "test", "ia"
            )

    def test_command_add(self) -> None:
        self.component.file_format = "po"
        self.component.new_lang = "add"
        self.component.new_base = "po/cs.po"
        self.component.clean()
        self.component.save()
        call_command("auto_translate", "test", "test", "ia", add=True)
        self.assertTrue(
            self.component.translation_set.filter(language__code="ia").exists()
        )

    def test_command_different(self) -> None:
        self.make_different()
        call_command(
            "auto_translate",
            self.component2.project.slug,
            self.component2.slug,
            "cs",
            source=self.component.full_slug,
        )

    def test_command_errors(self) -> None:
        with self.assertRaises(CommandError):
            call_command("auto_translate", "test", "test", "cs", user="invalid")
        with self.assertRaises(CommandError):
            call_command("auto_translate", "test", "test", "cs", source="invalid")
        with self.assertRaises(CommandError):
            call_command("auto_translate", "test", "test", "cs", source="test/invalid")
        with self.assertRaises(CommandError):
            call_command("auto_translate", "test", "test", "xxx")


class AutoTranslationCrossProjectTest(AutoTranslationTest):
    use_component_id: bool = True

    def test_workspace_matches_effective_source_language(self) -> None:
        workspace = Workspace.objects.create(name="Custom source workspace")
        Project.objects.filter(
            pk__in={self.project.pk, self.component2.project_id}
        ).update(workspace=workspace)
        german = Language.objects.get(code="de")
        self.component.source_language = german
        self.component.save(update_fields=["source_language"])
        source = self.get_unit("Hello, world!\n")
        translation = self.component2.translation_set.get(language_code="cs")
        target = translation.unit_set.get(id_hash=source.id_hash)
        parent = target.source_unit.unit_set.get(translation__language=german)
        parent.translate(self.user, source.source, STATE_TRANSLATED, propagate=False)
        WorkflowSetting.objects.create(
            project=self.component2.project,
            language=translation.language,
            source_language=german,
        )
        # Other units can fall back to English; only the selected unit determines
        # which donor languages are compatible with this batch.
        translation.unit_set.exclude(pk=target.pk).update(translation_parent=None)
        source.translate(self.user, "Matching donor", STATE_TRANSLATED, propagate=False)
        other_project = Project.objects.create(
            name="Unrelated", slug="unrelated", workspace=workspace
        )
        self.create_po_new_base(name="English donor", project=other_project)

        for selected in (None, self.component.pk):
            with self.subTest(selected=selected):
                Unit.objects.filter(pk=target.pk).update(target="", state=STATE_EMPTY)
                result = auto_translate(
                    workspace_id=str(workspace.pk),
                    user_id=self.user.id,
                    mode="translate",
                    q=f"id:{target.pk}",
                    auto_source="others",
                    source_component_id=selected,
                    engines=[],
                    threshold=100,
                )
                self.assertEqual(
                    result["message"],
                    "Automatic translation completed, 1 string was updated.",
                )
                target.refresh_from_db()
                self.assertEqual(target.target, source.target)

    def test_workspace_skips_missing_custom_source_donor(self) -> None:
        workspace = Workspace.objects.create(name="Missing custom source workspace")
        Project.objects.filter(
            pk__in={self.project.pk, self.component2.project_id}
        ).update(workspace=workspace)
        german = Language.objects.get(code="de")
        source = self.get_unit("Hello, world!\n")
        parent = self.component.translation_set.get(language=german)
        WorkflowSetting.objects.create(
            project=self.project,
            language=source.translation.language,
            source_language=german,
        )
        parent.delete()
        self.component2.source_language = german
        self.component2.save(update_fields=["source_language"])
        target = self.component2.translation_set.get(language_code="cs").unit_set.get(
            id_hash=source.id_hash
        )
        original_target = target.target
        result = auto_translate(
            workspace_id=str(workspace.pk),
            user_id=self.user.id,
            mode="translate",
            q=f"id:{target.pk}",
            auto_source="others",
            source_component_id=self.component.pk,
            engines=[],
            threshold=100,
        )
        self.assertEqual(
            result["message"],
            "Automatic translation completed, no strings were updated.",
        )
        target.refresh_from_db()
        self.assertEqual(target.target, original_target)

    def test_regular_target_does_not_reuse_custom_donor_canonical_source(self) -> None:
        source = self.get_unit("Hello, world!\n")
        parent = source.source_unit.unit_set.get(translation__language__code="de")
        parent.translate(
            self.user, "Different effective source", STATE_TRANSLATED, propagate=False
        )
        WorkflowSetting.objects.create(
            project=self.project,
            language=source.translation.language,
            source_language=parent.translation.language,
        )
        source.refresh_from_db()
        source.translate(self.user, "Must not be copied", STATE_TRANSLATED)
        translation = self.component2.translation_set.get(language_code="cs")
        target = translation.unit_set.get(id_hash=source.id_hash)
        original_target = target.target
        self.assertFalse(translation.component.project.translation_parent_language_ids)
        auto = AutoTranslate(
            translation=translation,
            user=self.user,
            q=f"id:{target.pk}",
            mode="translate",
        )
        auto.process_others([self.component.pk])
        target.refresh_from_db()
        self.assertEqual(target.target, original_target)
        self.assertEqual(auto.updated, 0)

    def create_second_component(self, project: Project | None = None) -> Component:
        project = Project.objects.create(
            name="Other", slug="other", translation_review=True
        )
        return super().create_second_component(project=project)


class AutoTranslationMtTest(ReusableViewTestCase):
    _fixture_component3_pk: int

    @classmethod
    def build_fixture(cls, builder: ComponentTestCase) -> None:
        super().build_fixture(builder)
        # Need extra power
        builder.user.is_superuser = True
        builder.user.save()
        with override_settings(CREATE_GLOSSARIES=builder.CREATE_GLOSSARIES):
            cls._fixture_component3_pk = Component.objects.create(
                name="Test 3",
                slug="test-3",
                project=builder.project,
                repo=builder.format_test_repo_url(builder.git_repo_path),
                push=builder.format_test_repo_url(builder.git_repo_path),
                vcs="git",
                filemask="po/*.po",
                template="",
                file_format="po",
                new_base="",
                allow_translation_propagation=False,
            ).pk

    def setUp(self) -> None:
        super().setUp()
        self.component3 = Component.objects.get(pk=self._fixture_component3_pk)
        self.update_fulltext_index()
        self.configure_mt()

    def test_none(self) -> None:
        """Test for automatic translation with no content."""
        url = reverse("auto_translation", kwargs=self.kw_translation)
        response = self.client.post(url)
        self.assertRedirects(response, self.translation_url)

    def make_different(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

    def test_batch_errors_preserve_successful_translations(self) -> None:
        translation = self.component3.translation_set.get(language_code="cs")
        auto = AutoTranslate(
            translation=translation,
            user=self.user,
            q="state:<translated",
            mode="translate",
        )
        batch_translate = DummyTranslation.batch_translate

        def translate(
            service: DummyTranslation,
            units: list[Unit],
            user: User | None,
            *,
            threshold: int,
        ) -> None:
            if units[0].source != "Hello, world!\n":
                msg = "Mismatching assistant reply."
                raise MachineTranslationError(msg)
            return batch_translate(service, units, user, threshold=threshold)

        with (
            patch(
                "weblate.trans.autotranslate.MACHINERY", {"weblate": DummyTranslation}
            ),
            patch.object(DummyTranslation, "batch_size", 1),
            patch.object(
                DummyTranslation,
                "batch_translate",
                autospec=True,
                side_effect=translate,
            ) as provider,
        ):
            message = auto.perform(
                auto_source="mt",
                engines=["weblate"],
                threshold=80,
                source_component_ids=None,
            )

        self.assertEqual(auto.updated, 1)
        self.assertEqual(len(auto.errors), provider.call_count - 1)
        self.assertGreater(len(auto.errors), 0)
        self.assertIn("Mismatching assistant reply.", auto.errors[0])
        self.assertIn("batch", auto.errors[0])
        self.assertEqual(
            message,
            "Automatic translation completed with errors, 1 string was updated.",
        )
        unit = translation.unit_set.get(source="Hello, world!\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)

    def test_incomplete_plural_llm_match_is_not_written(self) -> None:
        translation = self.component3.translation_set.get(language_code="cs")
        plural_unit = translation.unit_set.get(
            source__startswith="Orangutan has %d banana.\n"
        )
        simple_unit = translation.unit_set.get(source="Thank you for using Weblate.")
        existing_target = join_plural(
            ["Existing singular", "Existing few", "Existing many"]
        )
        Unit.objects.filter(pk=plural_unit.pk).update(
            target=existing_target, state=STATE_NEEDS_REWRITING
        )
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        auto = AutoTranslate(
            translation=translation,
            user=self.user,
            q=f"id:{plural_unit.pk} OR id:{simple_unit.pk}",
            mode="approved",
        )
        rejected_plural = False

        def fetch_translations(
            _service: OpenAITranslation,
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            nonlocal rejected_plural
            replies = []
            for index, item in enumerate(json.loads(content)["strings"]):
                source = item["source"]
                placeholders = "".join(re.findall(r"@@PH\d+@@", source))
                if not rejected_plural and "Orangutan" in source:
                    replies.append("Orangutan translation without a placeholder")
                    rejected_plural = True
                else:
                    replies.append(f"Machine translation {index} {placeholders}")
            return json.dumps(replies)

        with (
            patch(
                "weblate.trans.autotranslate.MACHINERY", {"weblate": OpenAITranslation}
            ),
            patch.object(
                OpenAITranslation,
                "fetch_llm_translations",
                autospec=True,
                side_effect=fetch_translations,
            ),
        ):
            auto.perform(
                auto_source="mt",
                engines=["weblate"],
                threshold=80,
                source_component_ids=None,
            )

        self.assertTrue(rejected_plural)
        plural_unit.refresh_from_db()
        simple_unit.refresh_from_db()
        self.assertEqual(plural_unit.target, existing_target)
        self.assertEqual(plural_unit.state, STATE_NEEDS_REWRITING)
        self.assertEqual(simple_unit.state, STATE_APPROVED)
        self.assertEqual(auto.updated, 1)

    def test_fetch_matches_continues_after_failed_engine(self) -> None:
        translation = self.component3.translation_set.get(language_code="cs")
        unit = translation.unit_set.get(source="Hello, world!\n")
        failed = DummyTranslation({})
        working = DummyTranslation({})
        report = Mock()
        with patch.object(
            failed,
            "batch_translate",
            side_effect=MachineTranslationError("Provider unavailable."),
        ):
            matches = fetch_machinery_matches(
                units=[unit],
                user=self.user,
                services=[failed, working],
                threshold=80,
                on_error=report,
            )
        report.assert_called_once_with("Dummy (batch 1): Provider unavailable.")
        self.assertIn(unit.pk, matches)

    def test_empty_selection_does_not_call_provider(self) -> None:
        translation = self.component3.translation_set.get(language_code="cs")
        auto = AutoTranslate(
            translation=translation, user=self.user, q="id:0", mode="translate"
        )
        with (
            patch(
                "weblate.trans.autotranslate.MACHINERY", {"weblate": DummyTranslation}
            ),
            patch.object(DummyTranslation, "batch_translate") as provider,
        ):
            message = auto.perform(
                auto_source="mt",
                engines=["weblate"],
                threshold=80,
                source_component_ids=None,
            )
        provider.assert_not_called()
        self.assertEqual(auto.errors, [])
        self.assertEqual(
            message, "Automatic translation completed, no strings were updated."
        )

    def test_provider_failure_task_result_and_activity(self) -> None:
        translation = self.component3.translation_set.get(language_code="cs")
        addon = AutoTranslateAddon.create(
            acting_user=self.user,
            component=self.component3,
            run=False,
            configuration={
                "auto_source": "mt",
                "engines": ["weblate"],
                "threshold": 80,
                "mode": "translate",
                "q": "state:<translated",
                "component": "",
            },
        )
        activity = AddonActivityLog.objects.create(
            addon=addon.instance,
            component=self.component3,
            event=AddonEvent.EVENT_COMPONENT_UPDATE,
            status=AddonActivityLog.Status.PENDING,
        )
        with (
            patch(
                "weblate.trans.autotranslate.MACHINERY", {"weblate": DummyTranslation}
            ),
            patch.object(
                DummyTranslation,
                "batch_translate",
                side_effect=MachineTranslationError("Provider unavailable."),
            ),
        ):
            result = auto_translate.apply(
                kwargs={
                    "translation_id": translation.pk,
                    "user_id": self.user.pk,
                    "mode": "translate",
                    "q": "state:<translated",
                    "auto_source": "mt",
                    "source_component_id": None,
                    "engines": ["weblate"],
                    "threshold": 80,
                    "activity_log_id": activity.pk,
                    "activity_log_task_count": 2,
                }
            ).get()

        self.assertEqual(
            result["message"],
            "Automatic translation completed with errors, no strings were updated.",
        )
        self.assertEqual(result["errors"], ["Dummy (batch 1): Provider unavailable."])
        self.assertTrue(result["_automatic_translation_failed"])
        activity.refresh_from_db()
        self.assertEqual(activity.status, AddonActivityLog.Status.PENDING)
        success = auto_translate(
            translation_id=translation.pk,
            user_id=self.user.pk,
            mode="translate",
            q="id:0",
            auto_source="mt",
            source_component_id=None,
            engines=["weblate"],
            threshold=80,
            activity_log_id=activity.pk,
            activity_log_task_count=2,
        )
        self.assertEqual(success["errors"], [])
        activity.refresh_from_db()
        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(activity.details["result"]["results"], [result, success])

    def test_eager_ui_displays_provider_errors_as_text(self) -> None:
        url = reverse(
            "auto_translation", kwargs={"path": [*self.component3.get_url_path(), "cs"]}
        )
        with (
            patch(
                "weblate.trans.autotranslate.MACHINERY", {"weblate": DummyTranslation}
            ),
            patch.object(
                DummyTranslation,
                "batch_translate",
                side_effect=MachineTranslationError("<unsafe provider reply>"),
            ),
        ):
            response = self.client.post(
                url,
                {
                    "auto_source": "mt",
                    "engines": ["weblate"],
                    "threshold": 80,
                    "mode": "translate",
                    "q": "state:<translated",
                },
                follow=True,
            )
        self.assertContains(response, "Automatic translation completed with errors")
        self.assertContains(response, "&lt;unsafe provider reply&gt;")
        self.assertNotContains(response, "<unsafe provider reply>")

    def perform_auto(self, expected=1, **kwargs) -> None:
        self.make_different()
        path_params = {"path": [*self.component3.get_url_path(), "cs"]}
        url = reverse("auto_translation", kwargs=path_params)
        kwargs["auto_source"] = "mt"
        if "q" not in kwargs:
            kwargs["q"] = "state:<translated"
        if "mode" not in kwargs:
            kwargs["mode"] = "translate"
        response = self.client.post(url, kwargs, follow=True)
        if expected == 1:
            self.assertContains(
                response, "Automatic translation completed, 1 string was updated."
            )
        else:
            self.assertContains(
                response, "Automatic translation completed, no strings were updated."
            )

        self.assertRedirects(response, reverse("show", kwargs=path_params))
        # Check we've translated something
        translation = self.component3.translation_set.get(language_code="cs")
        translation.invalidate_cache()
        self.assertEqual(translation.stats.translated, expected)

    def test_component_help_matches_scope_and_accepted_inputs(self) -> None:
        workspace = Workspace.objects.create(name="Automatic translation workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        original_values_list = ComponentQuerySet.values_list
        component = self.component3

        for count in (29, 30):
            # Exercise the widget boundary without creating 30 repositories.
            def values_list(
                queryset: ComponentQuerySet,
                *fields: str,
                component_count: int = count,
                flat: bool = False,
                named: bool = False,
            ) -> object:
                if fields == ("id",):
                    return list(range(component_count))
                return original_values_list(queryset, *fields, flat=flat, named=named)

            for obj, addon_form in (
                (component, False),
                (self.project, False),
                (workspace, False),
                (component, True),
                (self.project, True),
                (None, True),
            ):
                with (
                    self.subTest(
                        count=count, scope=type(obj).__name__, addon=addon_form
                    ),
                    patch.object(
                        ComponentQuerySet,
                        "values_list",
                        autospec=True,
                        side_effect=values_list,
                    ),
                ):
                    form: AutoForm
                    if addon_form:
                        addon = AutoTranslateAddon(
                            Addon(
                                component=obj if isinstance(obj, Component) else None,
                                project=obj if isinstance(obj, Project) else None,
                            )
                        )
                        form = AutoAddonForm(self.user, addon)
                    else:
                        form = AutoForm(obj, self.user)
                    field = form.fields["component"]
                    help_text = str(field.help_text)
                    scope_help = (
                        AutoForm.COMPONENT_WORKSPACE_HELP_TEXT
                        if isinstance(obj, Workspace)
                        else AutoForm.COMPONENT_PROJECT_HELP_TEXT
                    )
                    self.assertIn(str(scope_help), help_text)
                    self.assertNotIn("shared translation memory", help_text)
                    has_project = isinstance(obj, (Component, Project))
                    self.assertEqual(
                        "component slug" in help_text, count == 30 and has_project
                    )
                    self.assertEqual("project/component" in help_text, count == 30)
                    if count == 29:
                        self.assertNotIn("Enter", help_text)
                        if obj is None:
                            self.assertIn("each target", dict(field.choices)[""])
                    else:
                        self.assertIn(str(AutoForm.COMPONENT_ID_HELP_TEXT), help_text)

                    for value, accepted in (
                        ("", True),
                        (str(component.pk), True),
                        (component.slug, count == 30 and has_project),
                        (f"{self.project.slug}/{component.slug}", count == 30),
                    ):
                        with self.subTest(value=value):
                            if accepted:
                                form.cleaned_data = {
                                    "auto_source": "others",
                                    "component": field.clean(value),
                                }
                                self.assertEqual(
                                    form.clean_component(),
                                    component.pk if value else None,
                                )
                            else:
                                with self.assertRaises(ValidationError):
                                    form.cleaned_data = {
                                        "auto_source": "others",
                                        "component": field.clean(value),
                                    }
                                    form.clean_component()

    def test_form_filters_approved_mode_by_permission(self) -> None:
        declared_choices = list(AutoForm.base_fields["mode"].choices)
        for can_review in (False, True):
            with self.subTest(can_review=can_review):
                with patch.object(self.user, "has_perm", return_value=can_review):
                    form = AutoForm(self.component3, self.user)
                self.assertEqual(
                    "approved" in dict(form.fields["mode"].choices), can_review
                )
        form = AutoForm(self.component3)
        self.assertNotIn("approved", dict(form.fields["mode"].choices))
        self.assertEqual(list(AutoForm.base_fields["mode"].choices), declared_choices)
        self.assertIn("approved", dict(declared_choices))

    def test_form_uses_list_initial_for_default_engine(self) -> None:
        form = AutoForm(self.component3, self.user)

        self.assertEqual(form.fields["engines"].initial, ["weblate"])

    def test_form_orders_engines_case_insensitively(self) -> None:
        MachineryInstallation.objects.create(engine="etranslation")
        MachineryInstallation.objects.create(engine="glosbe")

        form = AutoForm(self.component3, self.user)

        choices = list(form.fields["engines"].choices)
        selectors = [choice[0] for choice in choices]
        self.assertLess(selectors.index("etranslation"), selectors.index("glosbe"))

    def test_form_accepts_installation_slug(self) -> None:
        installation = MachineryInstallation.objects.get(
            engine="weblate", project__isnull=True, workspace__isnull=True
        )
        installation.slug = "preferred-memory"
        installation.save(update_fields=["slug"])
        form = AutoForm(
            self.component3,
            self.user,
            {
                "auto_source": "mt",
                "engines": ["weblate:preferred-memory"],
                "threshold": "80",
                "q": "state:empty",
                "mode": "fuzzy",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["engines"], ["weblate:preferred-memory"])

    def test_form_ignores_component_in_machine_translation_mode(self) -> None:
        form = AutoForm(
            self.component3,
            self.user,
            {
                "auto_source": "mt",
                "component": "missing-component",
                "engines": ["weblate"],
                "threshold": "80",
                "q": "state:empty",
                "mode": "fuzzy",
            },
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["component"])

    def test_invalid_form_shows_field_errors(self) -> None:
        path_params = {"path": [*self.component3.get_url_path(), "cs"]}
        response = self.client.post(
            reverse("auto_translation", kwargs=path_params),
            {
                "auto_source": "mt",
                "engines": ["invalid"],
                "threshold": "80",
                "q": "state:empty",
                "mode": "fuzzy",
            },
            follow=True,
        )

        self.assertRedirects(response, reverse("show", kwargs=path_params))
        self.assertContains(response, "Error in parameter engines")
        self.assertNotContains(response, "Could not process form!")

    def test_locked_target_shows_specific_error(self) -> None:
        self.component3.locked = True
        self.component3.save(update_fields=["locked"])
        path_params = {"path": [*self.component3.get_url_path(), "cs"]}
        response = self.client.post(
            reverse("auto_translation", kwargs=path_params),
            {
                "auto_source": "mt",
                "engines": ["weblate"],
                "threshold": "80",
                "q": "state:empty",
                "mode": "fuzzy",
            },
            follow=True,
        )

        self.assertRedirects(response, reverse("show", kwargs=path_params))
        self.assertContains(response, "This translation is currently locked.")
        self.assertNotContains(response, "Could not process form!")

    def test_different(self) -> None:
        """Test for automatic translation with different content."""
        self.perform_auto(engines=["weblate"], threshold=80)

    def test_mt_origin_uses_mt_user(self) -> None:
        self.perform_auto(engines=["weblate"], threshold=80)

        translation = self.component3.translation_set.get(language_code="cs")
        auto_translated_unit = translation.unit_set.get(automatically_translated=True)
        author = auto_translated_unit.change_set.get(action=ActionEvents.AUTO).author

        self.assertIsNotNone(author)
        self.assertEqual(getattr(author, "username", None), "mt:weblate")
        self.assertTrue(getattr(author, "is_bot", False))

    def test_multi(self) -> None:
        """Test for automatic translation with more providers."""
        self.perform_auto(
            engines=["weblate", "weblate-translation-memory"], threshold=80
        )

    def test_inconsistent(self) -> None:
        self.perform_auto(0, q="check:inconsistent", engines=["weblate"], threshold=80)

    def test_overwrite(self) -> None:
        self.perform_auto(overwrite="1", engines=["weblate"], threshold=80)
