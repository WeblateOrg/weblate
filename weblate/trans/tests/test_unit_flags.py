# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.db import transaction
from django.urls import reverse
from lxml import html

from weblate.auth.data import SELECTION_ALL, SELECTION_MANUAL
from weblate.auth.models import Group, Role, User
from weblate.checks.flags import Flags
from weblate.checks.models import Check
from weblate.checks.parser import MAX_FLAG_SEPARATORS
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.bulk import bulk_perform
from weblate.trans.forms import UnitFlagsForm
from weblate.trans.models import Translation, Unit
from weblate.trans.tests.test_views import ViewTestCase
from weblate.utils.state import (
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_READONLY,
    STATE_TRANSLATED,
)

if TYPE_CHECKING:
    from django.db.models import Model


class UnitFlagsTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_superuser = True
        self.user.save()
        self.unit = self.get_unit()
        self.source = self.unit.source_unit
        self.url = reverse("edit_context", kwargs={"pk": self.unit.pk})

    def set_flags(self, unit: Unit, flags: str) -> None:
        with transaction.atomic():
            unit.update_extra_flags(flags, self.user)
        unit.refresh_from_db()
        unit.__dict__.pop("all_flags", None)
        unit.store_old_unit(unit)

    def actions(self) -> set[tuple[str, str, str]]:
        unit = Unit.objects.get(pk=self.unit.pk)
        return {
            (action.action, action.flag, action.scope)
            for action in unit.get_flag_actions(self.user)
        }

    def enable_glossary(self) -> None:
        self.component.is_glossary = True
        self.component.manage_units = True
        self.component.save(update_fields=["is_glossary", "manage_units"])

    def test_add_flag_at_limit(self) -> None:
        flags = "placeholders" + ":word" * MAX_FLAG_SEPARATORS
        self.set_flags(self.unit, flags)
        response = self.client.post(
            self.url, {"addflag": "read-only", "scope": "translation"}
        )
        self.assertRedirects(
            response, self.unit.get_absolute_url(), fetch_redirect_response=False
        )
        self.assertIn(
            "unquoted commas and colons",
            " ".join(str(message) for message in get_messages(response.wsgi_request)),
        )
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.extra_flags, flags)

    def test_ignore_check_at_limit(self) -> None:
        flags = "placeholders" + ":word" * MAX_FLAG_SEPARATORS
        self.set_flags(self.source, flags)
        check, _created = Check.objects.get_or_create(
            unit=self.unit, name="python_format"
        )
        response = self.client.post(
            reverse("js-ignore-check-source", kwargs={"check_id": check.pk})
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("unquoted commas and colons", response.json()["error"])
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, flags)

    def test_readonly_action_matrix_and_promotion(self) -> None:
        self.assertEqual(
            self.actions(),
            {
                ("addflag", "read-only", "source"),
                ("addflag", "read-only", "translation"),
            },
        )
        state = self.unit.state
        self.set_flags(self.unit, "read-only, max-length:10, discard:check-glossary")
        self.assertEqual(
            self.actions(),
            {
                ("removeflag", "read-only", "translation"),
                ("promoteflag", "read-only", "source"),
            },
        )
        response = self.client.post(
            self.url, {"promoteflag": "read-only", "scope": "source"}
        )
        self.assertRedirects(response, self.unit.get_absolute_url())
        self.unit.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual(self.unit.extra_flags, "discard:check-glossary, max-length:10")
        self.assertEqual(self.source.extra_flags, "read-only")
        self.assertTrue(self.unit.readonly)
        self.assertEqual(self.actions(), {("removeflag", "read-only", "source")})
        self.assertTrue(
            self.unit.change_set.filter(
                action=ActionEvents.EXTRA_FLAGS, target=self.unit.extra_flags
            ).exists()
        )
        response = self.client.post(
            self.url, {"removeflag": "read-only", "scope": "source"}
        )
        self.assertRedirects(response, self.unit.get_absolute_url())
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.state, state)

    def test_local_readonly_restores_state_and_leaves_source_unchanged(self) -> None:
        state = self.unit.state
        for action, readonly in (("addflag", True), ("removeflag", False)):
            response = self.client.post(
                self.url, {action: "read-only", "scope": "translation"}
            )
            self.assertEqual(response.status_code, 302)
            self.unit.refresh_from_db()
            self.assertEqual(self.unit.readonly, readonly)
            self.source.refresh_from_db()
            self.assertEqual(self.source.extra_flags, "")
        self.assertEqual(self.unit.state, state)

    def test_source_removal_preserves_local_readonly(self) -> None:
        self.set_flags(self.unit, "read-only")
        self.set_flags(self.source, "read-only")
        self.client.post(self.url, {"removeflag": "read-only", "scope": "source"})
        self.unit.refresh_from_db()
        self.assertTrue(self.unit.readonly)
        self.assertEqual(self.unit.extra_flags, "read-only")

    def test_source_readonly_cannot_be_discarded(self) -> None:
        self.set_flags(self.unit, "discard:read-only, max-length:10")
        self.set_flags(self.source, "read-only, max-length:20")
        unit = Unit.objects.get(pk=self.unit.pk)
        self.assertIn("read-only", unit.all_flags)
        self.assertTrue(unit.readonly)
        self.assertEqual(unit.all_flags.get_value("max-length"), 10)
        self.set_flags(self.source, "max-length:30")
        unit = Unit.objects.get(pk=self.unit.pk)
        self.assertFalse(unit.readonly)
        self.assertEqual(unit.all_flags.get_value("max-length"), 10)

    def test_inheritance_priority_and_clearing_local_override(self) -> None:
        self.set_flags(self.source, "max-length:20, priority:60")
        unit = Unit.objects.get(pk=self.unit.pk)
        self.assertEqual(unit.all_flags.get_value("max-length"), 20)
        self.set_flags(unit, "max-length:10, priority:80")
        self.assertEqual(unit.priority, 80)
        self.assertEqual(unit.all_flags.get_value("max-length"), 10)
        sibling = unit.source_unit.unit_set.exclude(
            pk__in=[unit.pk, self.source.pk]
        ).first()
        if sibling is None:
            self.fail("Missing sibling translation")
        self.assertEqual(sibling.all_flags.get_value("max-length"), 20)
        self.set_flags(unit, "")
        self.assertEqual(unit.priority, 60)
        self.assertEqual(unit.all_flags.get_value("max-length"), 20)

    def test_flags_form_updates_both_scopes(self) -> None:
        response = self.client.post(
            self.url,
            {
                "edit_flags": "1",
                "source_flags": "max-length:20",
                "translation_flags": "max-length:10, priority:70",
            },
        )
        self.assertEqual(response.status_code, 302)
        unit = Unit.objects.get(pk=self.unit.pk)
        self.assertEqual(unit.all_flags.get_value("max-length"), 10)
        self.assertEqual(unit.priority, 70)
        self.assertEqual(unit.source_unit.extra_flags, "max-length:20")
        form = UnitFlagsForm(unit=unit.source_unit, user=self.user)
        self.assertNotIn("translation_flags", form.fields)

    def test_invalid_form_is_atomic(self) -> None:
        response = self.client.post(
            self.url,
            {
                "edit_flags": "1",
                "source_flags": "read-only",
                "translation_flags": "max-length:not-a-number",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")

    def test_promotion_requires_both_permissions(self) -> None:
        self.set_flags(self.unit, "read-only")
        original = User.has_perm
        source_id = self.source.translation_id

        def has_perm(user: User, permission: str, obj: Model | None = None) -> bool:
            if permission == "meta:unit.flag":
                return obj is not None and obj.pk != source_id
            return bool(original(user, permission, obj))

        with patch.object(User, "has_perm", has_perm):
            self.assertNotIn(("promoteflag", "read-only", "source"), self.actions())
            response = self.client.post(
                self.url, {"promoteflag": "read-only", "scope": "source"}
            )
        self.assertEqual(response.status_code, 403)
        self.source.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")
        self.assertEqual(self.unit.extra_flags, "read-only")

    def test_forged_action_rejected(self) -> None:
        for data in (
            {"addflag": "read-only", "scope": "unknown"},
            {"addflag": "terminology", "scope": "source"},
            {"promoteflag": "max-length:10", "scope": "source"},
            {"addflag": "read-only", "removeflag": "read-only"},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(self.url, data).status_code, 404)

    def test_bulk_translation_flags_include_empty_and_readonly(self) -> None:
        Unit.objects.filter(pk=self.unit.pk).update(state=STATE_EMPTY, target="")
        units = Unit.objects.filter(pk__in=[self.unit.pk, self.source.pk])
        for add, remove, readonly in (
            ("read-only", "", True),
            ("", "read-only", False),
        ):
            bulk_perform(
                self.user,
                units,
                query="",
                target_state=-1,
                add_flags="",
                remove_flags="",
                add_translation_flags=add,
                remove_translation_flags=remove,
                add_labels=self.project.label_set.none(),
                remove_labels=self.project.label_set.none(),
                project=self.project,
            )
            self.unit.refresh_from_db()
            self.source.refresh_from_db()
            self.assertEqual(self.unit.readonly, readonly)
            self.assertEqual(self.source.extra_flags, "")

    def test_bulk_source_and_translation_flags_across_batches(self) -> None:
        sibling = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=self.unit.id_hash
        )
        units = (self.unit, sibling)
        for add_source, remove_source, add_local, remove_local in (
            ("read-only", "", "", "read-only"),
            ("", "read-only", "read-only", ""),
        ):
            with self.subTest(add_source=add_source):
                self.set_flags(self.source, remove_source)
                for unit in units:
                    self.set_flags(unit, remove_local)
                original_states = {unit.pk: unit.original_state for unit in units}
                # Force sibling source objects into independent prefetch batches.
                with patch("weblate.trans.bulk.BULK_EDIT_PREVIEW_LIMIT", 1):
                    bulk_perform(
                        self.user,
                        Unit.objects.filter(pk__in=[unit.pk for unit in units]),
                        query="",
                        target_state=-1,
                        add_flags=add_source,
                        remove_flags=remove_source,
                        add_translation_flags=add_local,
                        remove_translation_flags=remove_local,
                        add_labels=self.project.label_set.none(),
                        remove_labels=self.project.label_set.none(),
                        project=self.project,
                    )
                self.source.refresh_from_db()
                self.assertEqual(self.source.extra_flags, add_source)
                for unit in units:
                    unit.refresh_from_db()
                    self.assertEqual(unit.extra_flags, add_local)
                    self.assertEqual(unit.state, STATE_READONLY)
                    self.assertEqual(unit.original_state, original_states[unit.pk])
                    self.assertIn("read-only", unit.all_flags)

    def test_bulk_inherited_priority_after_removing_local_override(self) -> None:
        sibling = self.component.translation_set.get(language_code="de").unit_set.get(
            id_hash=self.unit.id_hash
        )
        units = (self.unit, sibling)
        for unit in units:
            self.set_flags(unit, "priority:20")
        with patch("weblate.trans.bulk.BULK_EDIT_PREVIEW_LIMIT", 1):
            bulk_perform(
                self.user,
                Unit.objects.filter(pk__in=[unit.pk for unit in units]),
                query="",
                target_state=-1,
                add_flags="priority:70",
                remove_flags="",
                add_translation_flags="",
                remove_translation_flags="priority",
                add_labels=self.project.label_set.none(),
                remove_labels=self.project.label_set.none(),
                project=self.project,
            )
        for unit in units:
            unit.refresh_from_db()
            self.assertEqual(unit.extra_flags, "")
            self.assertEqual(unit.priority, 70)
            self.assertEqual(unit.all_flags.get_value("priority"), 70)

    def test_source_view_offers_source_scope_only(self) -> None:
        actions = self.source.get_flag_actions(self.user)
        self.assertTrue(actions)
        self.assertTrue(all(action.scope == "source" for action in actions))

    def test_glossary_flags_have_explicit_scope(self) -> None:
        self.enable_glossary()
        actions = self.actions()
        self.assertIn(("addflag", "forbidden", "translation"), actions)
        self.assertIn(("addflag", "terminology", "source"), actions)
        self.client.post(self.url, {"addflag": "forbidden", "scope": "translation"})
        self.unit.refresh_from_db()
        self.source.refresh_from_db()
        self.assertIn("forbidden", Flags(self.unit.extra_flags))
        self.assertNotIn("forbidden", Flags(self.source.extra_flags))

    def editor_badges(self, unit: Unit) -> list[str]:
        response = self.client.get(unit.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        return html.fromstring(response.content).xpath(
            '//form[contains(@class, "translation-form")]'
            '//h4[@class="card-title"]/span[@class="badge text-bg-secondary"]/text()'
        )

    def test_glossary_source_badge_is_independent_of_readonly(self) -> None:
        self.enable_glossary()
        self.assertTrue(self.source.readonly)
        self.assertEqual(self.editor_badges(self.source), ["Source string"])
        self.assertNotIn("Untranslatable term", self.editor_badges(self.unit))

        url = reverse("edit_context", kwargs={"pk": self.source.pk})
        response = self.client.post(url, {"addflag": "read-only", "scope": "source"})
        self.assertRedirects(
            response, self.source.get_absolute_url(), fetch_redirect_response=False
        )
        self.source.refresh_from_db()
        self.assertTrue(self.source.readonly)
        self.assertEqual(
            self.editor_badges(self.source), ["Source string", "Untranslatable term"]
        )
        self.assertEqual(self.editor_badges(self.unit), ["Untranslatable term"])

        response = self.client.post(url, {"removeflag": "read-only", "scope": "source"})
        self.assertRedirects(
            response, self.source.get_absolute_url(), fetch_redirect_response=False
        )
        self.source.refresh_from_db()
        self.assertTrue(self.source.readonly)
        self.assertEqual(self.editor_badges(self.source), ["Source string"])
        self.assertNotIn("Untranslatable term", self.editor_badges(self.unit))

    def test_untranslatable_badge_is_scoped_to_glossary_translation(self) -> None:
        self.set_flags(self.unit, "read-only")
        self.assertEqual(self.editor_badges(self.unit), ["Read-only"])

        self.enable_glossary()
        self.assertEqual(self.editor_badges(self.unit), ["Untranslatable term"])
        self.assertNotIn("Untranslatable term", self.editor_badges(self.source))
        self.assertNotIn(
            "Untranslatable term", self.editor_badges(self.get_unit(language="de"))
        )

    def test_glossary_editor_shows_source_review_with_untranslatable_badge(
        self,
    ) -> None:
        self.enable_glossary()
        self.set_flags(self.unit, "read-only")
        Unit.objects.filter(pk=self.source.pk).update(state=STATE_FUZZY)

        self.assertEqual(
            self.editor_badges(self.unit), ["Source in review", "Untranslatable term"]
        )

    def test_glossary_tools_menu_groups_actions_by_scope(self) -> None:
        self.enable_glossary()
        cases = (
            (
                self.unit,
                ["This translation", "All languages"],
                "Delete this string in this language",
            ),
            (
                self.source,
                ["All languages"],
                "Delete this string in all languages",
            ),
        )
        for unit, headings, delete_label in cases:
            with self.subTest(unit=unit.pk):
                response = self.client.get(unit.get_absolute_url())
                self.assertEqual(response.status_code, 200)
                menu = html.fromstring(response.content).xpath(
                    '//ul[@aria-labelledby="unit_tools_dropdown"]'
                )[0]
                self.assertEqual(menu.xpath("./li/h6/text()"), headings)
                delete_url = reverse("delete-unit", kwargs={"unit_id": unit.pk})
                self.assertEqual(
                    menu.xpath("./li/a[@data-href=$url]/text()", url=delete_url),
                    [delete_label],
                )

        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        viewers = Group.objects.create(
            name="Glossary viewers", language_selection=SELECTION_ALL
        )
        viewers.projects.add(self.project)
        viewers.roles.add(Role.objects.get(name="Add suggestion"))
        self.user.groups.set([viewers])
        response = self.client.get(self.unit.get_absolute_url())
        self.assertNotContains(response, 'id="unit_tools_dropdown"')

    def test_glossary_tools_recheck_local_conflicts_on_post(self) -> None:
        self.enable_glossary()
        for flag, opposing_flag in (
            ("read-only", "forbidden"),
            ("forbidden", "read-only"),
        ):
            with self.subTest(flag=flag):
                self.set_flags(self.unit, "")
                next_url = self.unit.get_absolute_url()
                reason_id = f"unit-tool-reason-translation-{flag}"
                self.assertNotContains(self.client.get(next_url), f'id="{reason_id}"')
                # Simulate submitting an action from a menu opened before this edit.
                self.set_flags(self.unit, opposing_flag)
                history = self.unit.change_set.count()
                response = self.client.post(
                    self.url,
                    {"addflag": flag, "scope": "translation", "next": next_url},
                    follow=True,
                )
                self.assertRedirects(response, next_url)
                self.assertContains(response, f'aria-describedby="{reason_id}"')
                self.assertContains(
                    response,
                    "A glossary entry cannot be both untranslatable and forbidden"
                    " in the same language.",
                )
                self.unit.refresh_from_db()
                self.assertEqual(self.unit.extra_flags, opposing_flag)
                self.assertEqual(self.unit.change_set.count(), history)

    def test_glossary_tools_check_other_languages_before_setting_source_flags(
        self,
    ) -> None:
        self.enable_glossary()
        german = self.get_unit(language="de")
        self.set_flags(german, "forbidden")
        self.set_flags(self.unit, "read-only")
        self.assertContains(
            self.client.get(self.unit.get_absolute_url()),
            'aria-describedby="unit-tool-reason-source-read-only"',
        )
        history = self.source.change_set.count()
        response = self.client.post(
            self.url, {"promoteflag": "read-only", "scope": "source"}
        )
        self.assertRedirects(response, self.unit.get_absolute_url())
        self.source.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")
        self.assertEqual(self.unit.extra_flags, "read-only")
        self.assertEqual(self.source.change_set.count(), history)

        # A source-wide Forbidden flag would conflict with the Czech flag.
        self.assertContains(
            self.client.get(self.source.get_absolute_url()),
            'aria-describedby="unit-tool-reason-source-forbidden"',
        )
        response = self.client.post(
            self.url, {"addflag": "forbidden", "scope": "source"}
        )
        self.assertRedirects(response, self.unit.get_absolute_url())
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")

        # The German flag does not prevent editing the Czech entry.
        self.client.post(self.url, {"removeflag": "read-only", "scope": "translation"})
        self.client.post(self.url, {"addflag": "read-only", "scope": "translation"})
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.extra_flags, "read-only")

    def test_glossary_tools_allow_removing_legacy_conflict_and_adding_terminology(
        self,
    ) -> None:
        self.enable_glossary()
        self.set_flags(self.source, "forbidden, read-only")
        self.assertContains(
            self.client.get(self.source.get_absolute_url()),
            "Unmark as forbidden for all languages",
        )
        self.client.post(self.url, {"removeflag": "forbidden", "scope": "source"})
        self.client.post(self.url, {"addflag": "terminology", "scope": "source"})
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "read-only, terminology")

    def test_glossary_tools_distinguish_untranslatable_from_inherited_readonly(
        self,
    ) -> None:
        self.enable_glossary()
        Translation.objects.filter(pk=self.unit.translation_id).update(
            check_flags="read-only"
        )
        payload = {"addflag": "forbidden", "scope": "translation"}
        response = self.client.post(self.url, payload)
        self.assertRedirects(response, self.unit.get_absolute_url())
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.extra_flags, "forbidden")

        self.client.post(self.url, {"removeflag": "forbidden", "scope": "translation"})
        Unit.objects.filter(pk=self.unit.pk).update(flags="read-only")
        response = self.client.post(self.url, payload, follow=True)
        self.assertContains(
            response, 'aria-describedby="unit-tool-reason-translation-forbidden"'
        )
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.extra_flags, "")

    def test_bulk_flags_use_matches_before_state_change(self) -> None:
        Unit.objects.filter(pk=self.unit.pk).update(state=STATE_FUZZY)
        bulk_perform(
            self.user,
            Unit.objects.filter(pk=self.unit.pk),
            query="state:needs-editing",
            target_state=STATE_TRANSLATED,
            add_flags="",
            remove_flags="",
            add_translation_flags="read-only",
            add_labels=self.project.label_set.none(),
            remove_labels=self.project.label_set.none(),
            project=self.project,
        )
        self.unit.refresh_from_db()
        self.assertTrue(self.unit.readonly)
        self.assertEqual(self.unit.original_state, STATE_TRANSLATED)

    def test_bulk_flags_require_language_permission(self) -> None:
        with patch.object(User, "has_perm", return_value=False):
            updated = bulk_perform(
                self.user,
                Unit.objects.filter(pk=self.unit.pk),
                query="",
                target_state=-1,
                add_flags="",
                remove_flags="",
                add_translation_flags="read-only",
                add_labels=self.project.label_set.none(),
                remove_labels=self.project.label_set.none(),
                project=self.project,
            )
        self.assertEqual(updated, 0)
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.extra_flags, "")

    def test_bulk_source_metadata_requires_source_language(self) -> None:
        editor = User.objects.create_user("limited-source", "limited@example.org")
        group = Group.objects.create(
            name="Limited source editors", language_selection=SELECTION_MANUAL
        )
        group.projects.add(self.project)
        group.roles.set(Role.objects.filter(name__in=["Edit source", "Bulk editing"]))
        editor.groups.add(group)
        group.languages.set([self.unit.translation.language])
        editor.clear_permissions_cache()
        self.assertTrue(editor.has_perm("source.edit", self.component))
        self.assertFalse(editor.has_perm("source.edit", self.source.translation))
        label = self.project.label_set.create(name="Protected label", color="black")
        updated = bulk_perform(
            editor,
            Unit.objects.filter(pk=self.unit.pk),
            query="",
            target_state=-1,
            add_flags="read-only",
            remove_flags="",
            add_labels=self.project.label_set.filter(pk=label.pk),
            remove_labels=self.project.label_set.none(),
            project=self.project,
        )
        self.assertEqual(updated, 0)
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")
        self.assertFalse(self.source.labels.exists())
        check, _created = Check.objects.get_or_create(
            unit=self.unit, name="python_format"
        )
        self.client.force_login(editor)
        response = self.client.post(
            reverse("js-ignore-check-source", kwargs={"check_id": check.pk})
        )
        self.assertEqual(response.status_code, 403)
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")

    def test_disabled_source_field_rejects_forged_edit(self) -> None:
        with patch.object(User, "has_perm", return_value=False):
            form = UnitFlagsForm(
                {"source_flags": "read-only", "translation_flags": ""},
                unit=self.unit,
                user=self.user,
            )
        self.assertFalse(form.is_valid())
        self.source.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")

    def test_editor_exposes_both_flag_scopes(self) -> None:
        response = self.client.get(self.unit.get_absolute_url())
        self.assertContains(response, 'id="id_source_flags"')
        self.assertContains(response, 'id="id_translation_flags"')
        self.assertContains(response, "Source flags — all languages")
        self.assertContains(response, "Mark this translation as read-only")
        self.assertContains(response, "Mark as read-only for all languages")

    def test_malformed_file_flags_do_not_break_actions(self) -> None:
        self.unit.flags = 'max-length:"'
        self.unit.extra_flags = "read-only"
        actions = self.unit.get_flag_actions(self.user)
        self.assertIn(
            ("removeflag", "read-only", "translation"),
            {(action.action, action.flag, action.scope) for action in actions},
        )

    def test_new_monolingual_language_does_not_copy_source_flags(self) -> None:
        component = self.create_po_mono(project=self.project, name="Monolingual")
        template_path = component.get_template_filename()
        self.assertIsNotNone(template_path)
        assert template_path is not None
        template = Path(template_path).read_text(encoding="utf-8")
        flagged = template.replace(
            '#, c-format\nmsgid "hello"\n',
            '#, c-format, max-length:77\nmsgid "hello"\n',
            1,
        )
        self.assertNotEqual(flagged, template)
        Path(template_path).write_text(flagged, encoding="utf-8")
        component.drop_template_store_cache()

        translation = component.add_new_language(
            Language.objects.get(code="fr"), self.get_request()
        )
        self.assertIsNotNone(translation, component.new_lang_error_message)
        assert translation is not None
        unit = translation.unit_set.get(source="Hello, world!\n")
        unit.translate(self.user, "Hallo, Welt!\n", STATE_TRANSLATED)
        translation.commit_pending("test", self.user)

        content = Path(translation.get_filename()).read_text(encoding="utf-8")
        self.assertNotIn("max-length:77", content)
        self.assertIn("max-length:77", Path(template_path).read_text(encoding="utf-8"))

        unit = translation.unit_set.get(source="Hello, world!\n")
        unit.__dict__.pop("all_flags", None)
        self.assertIn("max-length:77", unit.all_flags.format())
