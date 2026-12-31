# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from weblate.auth.models import Group, Role
from weblate.auth.permissions import check_affected_approved_units
from weblate.formats.base import UnitNotFoundError
from weblate.formats.source_edit import edit_identity, find_identity
from weblate.lang.models import Language
from weblate.trans.forms import SourceEditForm
from weblate.trans.models import Comment, Component, Unit, WorkflowSetting
from weblate.trans.models.project import CommitPolicyChoices
from weblate.trans.source_edit import edit_source
from weblate.trans.tests.test_views import ReusableViewTestCase, ViewTestCase
from weblate.trans.tests.utils import create_another_user
from weblate.trans.util import split_plural
from weblate.trans.validators import MAX_NEW_TEXT_LENGTH
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)


class SourceEditTest(ReusableViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_manager()
        self.component.manage_units = True
        self.component.save()

    def source_unit(self) -> Unit:
        return self.get_unit().source_unit

    def test_edit_source(self) -> None:
        source = self.source_unit()
        old = {"source": source.source, "context": source.context}
        units = list(source.unit_set.all())
        translated = {unit.pk: unit.target for unit in units if not unit.is_source}
        updated = edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Updated source"],
        )
        self.assertEqual(updated.pk, source.pk)
        self.assertEqual(
            set(updated.unit_set.values_list("pk", flat=True)),
            {unit.pk for unit in units},
        )
        for pk, target in translated.items():
            unit = Unit.objects.get(pk=pk)
            self.assertEqual(unit.target, target)
            if target:
                self.assertIn(unit.state, FUZZY_STATES)
            self.assertEqual(unit.details["disk_identity"], old)
        self.component.commit_pending("test", self.user)
        for pk, target in translated.items():
            unit = Unit.objects.get(pk=pk)
            self.assertNotIn("disk_identity", unit.details)
            backend = find_identity(
                unit.translation.store,
                {"source": "Updated source", "context": source.context},
            )
            self.assertEqual(backend.target, target)

    def test_repeated_edit_and_sync(self) -> None:
        source = self.source_unit()
        source = edit_source(
            source, self.user, content_hash=source.content_hash, source=["First edit"]
        )
        source.refresh_from_db()
        source = edit_source(
            source, self.user, content_hash=source.content_hash, source=["Second edit"]
        )
        for translation in self.component.translation_set.exclude(
            pk=source.translation_id
        ):
            translation.check_sync(force=True)
        source.refresh_from_db()
        self.assertEqual(source.source, "Second edit")
        self.component.commit_pending("test", self.user)
        for unit in source.unit_set.exclude(pk=source.pk):
            backend = unit.translation.store.find_unit(source.context, source.source)[0]
            self.assertEqual(backend.source, "Second edit")

    def test_source_edit_preserves_dependency_blocking(self) -> None:
        self.component.add_new_language(
            Language.objects.get(code="fr"), None, show_messages=False
        )
        source = self.source_unit()
        for parent_first in (True, False):
            with self.subTest(parent_first=parent_first):
                WorkflowSetting.objects.filter(project=self.project).delete()
                source = Unit.objects.get(pk=source.pk)
                siblings = list(
                    source.unit_set.exclude(pk=source.pk).order_by("pk")[:2]
                )
                parent, child = siblings if parent_first else reversed(siblings)
                parent.translate(
                    self.user, "Parent source", STATE_TRANSLATED, propagate=False
                )
                workflow = WorkflowSetting.objects.create(
                    project=self.project,
                    language=child.translation.language,
                    source_language=parent.translation.language,
                )
                child.refresh_from_db()
                child.translate(
                    self.user, "Child target", STATE_TRANSLATED, propagate=False
                )
                child_target = child.target
                updated = edit_source(
                    source,
                    self.user,
                    content_hash=source.content_hash,
                    source=[f"Updated source {parent_first}"],
                )
                parent.refresh_from_db()
                child.refresh_from_db()
                self.assertEqual(parent.state, STATE_NEEDS_REWRITING)
                self.assertEqual(child.state, STATE_READONLY)
                self.assertEqual(child.original_state, STATE_NEEDS_REWRITING)
                self.assertEqual(child.translation_parent_id, parent.pk)
                self.assertEqual(child.id_hash, updated.id_hash)
                self.assertEqual(parent.id_hash, updated.id_hash)
                self.assertIsNone(child.missing_source_snapshot)
                self.assertTrue(child.details["translation_parent"]["blocked"])
                self.assertFalse(self.user.has_perm("unit.edit", child))
                self.assertEqual(child.target, child_target)
                workflow.delete()

    def test_stale_edit(self) -> None:
        source = self.source_unit()
        with self.assertRaises(ValidationError):
            edit_source(
                source,
                self.user,
                content_hash=source.content_hash + 1,
                source=["Updated"],
            )

    def test_api(self) -> None:
        source = self.source_unit()
        response = self.client.post(
            f"/api/units/{source.pk}/source/",
            {"content_hash": source.content_hash, "source": ["Updated source"]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertEqual(source.source, "Updated source")

    def test_dialog(self) -> None:
        translation = self.change_unit("Existing translation", user=self.anotheruser)
        source = translation.source_unit
        response = self.client.get(source.get_absolute_url())
        self.assertContains(response, "source-edit-modal")
        response = self.client.post(
            reverse("edit-source-unit", kwargs={"unit_id": source.pk}),
            {
                "content_hash": source.content_hash,
                "source_0": "Updated source",
                "context": source.context,
                "explanation": "",
            },
        )
        self.assertEqual(response.status_code, 302, response.content)
        for unit, author in ((source, self.user), (translation, self.anotheruser)):
            unit.refresh_from_db()
            editor = self.client.get(unit.get_absolute_url())
            self.assertEqual(editor.context["last_translator"], author)

    def test_dialog_keeps_oversized_source_with_crlf(self) -> None:
        oversized = "B" * MAX_NEW_TEXT_LENGTH + "\r\nB\r\n"
        translation = (
            self.component.source_translation
            if self.component.has_template()
            else self.get_translation()
        )
        unit = self.get_unit("Hello, world!\n", translation=translation)
        store = translation.store
        backend = find_identity(store, {"source": unit.source, "context": unit.context})
        edit_identity(store, backend, {"source": oversized, "context": unit.context})
        store.save()
        translation.drop_store_cache()
        translation.check_sync(force=True)
        source = translation.unit_set.get(source=oversized).source_unit

        response = self.client.post(
            reverse("edit-source-unit", kwargs={"unit_id": source.pk}),
            {
                "content_hash": source.content_hash,
                "source_0": oversized,
                "context": "updated-context",
                "explanation": "Updated explanation",
            },
        )

        self.assertEqual(response.status_code, 302, response.content)
        source.refresh_from_db()
        self.assertEqual(source.source, oversized.replace("\r\n", "\n"))
        self.assertEqual(source.context, "updated-context")
        self.assertEqual(source.explanation, "Updated explanation")

    def test_disabled(self) -> None:
        self.component.manage_units = False
        self.component.save()
        source = self.source_unit()
        response = self.client.post(
            f"/api/units/{source.pk}/source/",
            {
                "content_hash": source.content_hash,
                "source": split_plural(source.source),
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403, response.content)

    def test_noop(self) -> None:
        source = self.source_unit()
        count = source.change_set.count()
        edit_source(source, self.user, content_hash=source.content_hash)
        self.assertEqual(source.change_set.count(), count)
        self.assertFalse(source.unit_set.filter(pending_changes__isnull=False).exists())

    def test_translation_after_source_edit(self) -> None:
        unit = self.get_unit()
        source = unit.source_unit
        edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Changed source"],
        )
        unit.translate(self.user, "Changed translation", STATE_TRANSLATED)
        unit.refresh_from_db()
        self.assertEqual(unit.source, "Changed source")
        self.component.commit_pending("test", self.user)
        self.assertEqual(
            find_identity(
                unit.translation.store, {"source": unit.source, "context": unit.context}
            ).target,
            "Changed translation",
        )

    def test_commit_policy(self) -> None:
        self.project.commit_policy = CommitPolicyChoices.WITHOUT_NEEDS_EDITING
        self.project.save()
        unit = self.get_unit()
        unit.translate(self.user, "Translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        source = unit.source_unit
        edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Changed source"],
        )
        self.component.commit_pending("test", self.user)
        unit.refresh_from_db()
        self.assertTrue(unit.pending_changes.exists())
        self.assertIn("disk_identity", unit.details)
        unit.translate(self.user, "Reviewed", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        unit.refresh_from_db()
        self.assertFalse(unit.pending_changes.exists())
        self.assertEqual(
            find_identity(
                unit.translation.store, {"source": unit.source, "context": unit.context}
            ).target,
            "Reviewed",
        )

    def test_failed_write_blocks_later_edit(self) -> None:
        source = self.source_unit()
        source = edit_source(
            source, self.user, content_hash=source.content_hash, source=["First"]
        )
        edit_source(
            source, self.user, content_hash=source.content_hash, source=["Second"]
        )
        with patch(
            "weblate.trans.models.translation.edit_identity",
            side_effect=ValueError("Cannot edit"),
        ):
            self.component.commit_pending("test", self.user)
        self.assertTrue(source.unit_set.filter(pending_changes__isnull=False).exists())
        for item in source.unit_set.exclude(translation__filename=""):
            for pending in item.pending_changes.all():
                pending.metadata.pop("last_failed", None)
                pending.save()
        self.component.commit_pending("test", self.user)
        for item in source.unit_set.exclude(translation__filename=""):
            self.assertFalse(item.pending_changes.exists())

    def test_readonly(self) -> None:
        source = self.source_unit()
        source.extra_flags = "read-only"
        source.save()
        response = self.client.post(
            f"/api/units/{source.pk}/source/",
            {"content_hash": source.content_hash, "source": ["Changed"]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_stale_dialog(self) -> None:
        source = self.source_unit()
        response = self.client.post(
            reverse("edit-source-unit", kwargs={"unit_id": source.pk}),
            {
                "content_hash": source.content_hash + 1,
                "source_0": "Changed",
                "context": source.context,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Reload it before editing", status_code=400)

    def test_explanation_only(self) -> None:
        source = self.source_unit()
        states = dict(source.unit_set.values_list("pk", "state"))
        edited = edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            explanation="Definition",
        )
        self.assertEqual(edited.explanation, "Definition")
        self.assertEqual(dict(edited.unit_set.values_list("pk", "state")), states)
        self.component.commit_pending("test", self.user)
        edited.refresh_from_db()
        self.assertEqual(edited.explanation, "Definition")

    def test_explanation_permission(self) -> None:
        source = self.source_unit()
        user = create_another_user("explanation")
        group = Group.objects.create(name="Source edit without explanation")
        group.projects.add(self.project)
        group.roles.add(Role.objects.get(name="Power user"))
        user.groups.add(group)
        self.assertTrue(user.has_perm("meta:unit.edit_source", source))
        self.assertFalse(user.has_perm("source.edit", source.translation))

        form = SourceEditForm(source, user)
        self.assertNotIn("explanation", form.fields)
        with self.assertRaises(PermissionDenied):
            edit_source(
                source,
                user,
                content_hash=source.content_hash,
                explanation="Unauthorized definition",
            )
        source.refresh_from_db()
        self.assertNotEqual(source.explanation, "Unauthorized definition")

        self.client.force_login(user)
        response = self.client.post(
            f"/api/units/{source.pk}/source/",
            {
                "content_hash": source.content_hash,
                "explanation": "Unauthorized definition",
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403, response.content)
        source.refresh_from_db()
        self.assertNotEqual(source.explanation, "Unauthorized definition")

    def test_retry_after_written_file(self) -> None:
        source = self.source_unit()
        edit_source(
            source, self.user, content_hash=source.content_hash, source=["Changed"]
        )
        unit = Unit.objects.get(source_unit=source, translation=self.get_translation())
        change = unit.pending_changes.latest("pk")
        store = unit.translation.store
        unit.translation.update_pending_identity(
            store, unit, change, unit.details["disk_identity"]
        )
        store.save()
        self.component.commit_pending("retry", self.user)
        unit.refresh_from_db()
        self.assertFalse(unit.pending_changes.exists())

    def test_delete_pending_identity(self) -> None:
        self.project.commit_policy = CommitPolicyChoices.WITHOUT_NEEDS_EDITING
        self.project.save()
        unit = self.get_unit()
        unit.translate(self.user, "Translation", STATE_TRANSLATED)
        self.component.commit_pending("test", self.user)
        source = unit.source_unit
        old = {"source": source.source, "context": source.context}
        source = edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Changed source"],
            context="changed-key" if self.component.has_template() else source.context,
        )
        self.component.commit_pending("test", self.user)
        unit.refresh_from_db()
        self.assertTrue(unit.pending_changes.exists())
        translation = unit.translation
        source.translation.delete_unit(None, source)
        translation.drop_store_cache()
        with self.assertRaises(UnitNotFoundError):
            find_identity(translation.store, old)
        translation.check_sync(force=True)
        self.assertFalse(Unit.objects.filter(pk=unit.pk).exists())
        self.assertFalse(translation.unit_set.filter(source=old["source"]).exists())

    def test_retry_after_multiple_written_identities(self) -> None:
        source = self.source_unit()
        for value in ("First", "Second"):
            source = edit_source(
                source,
                self.user,
                content_hash=source.content_hash,
                source=[value],
                context=value if self.component.has_template() else source.context,
            )
        unit = Unit.objects.get(source_unit=source, translation=self.get_translation())
        translation = unit.translation
        changes = list(unit.pending_changes.order_by("pk"))
        self.assertEqual(len(changes), 2)
        with (
            self.assertRaisesMessage(RuntimeError, "Failure after file write"),
            transaction.atomic(),
        ):
            statuses, written = translation.update_units(
                changes, translation.store, self.user.get_author_name()
            )
            self.assertTrue(all(statuses.values()))
            self.assertTrue(written)
            msg = "Failure after file write"
            raise RuntimeError(msg)
        translation.drop_store_cache()
        self.assertEqual(
            find_identity(translation.store, changes[-1].metadata["identity"]).target,
            changes[-1].target,
        )
        self.component.commit_pending("retry", self.user)
        unit.refresh_from_db()
        self.assertFalse(unit.pending_changes.exists())
        self.assertNotIn("disk_identity", unit.details)
        self.assertEqual(
            find_identity(translation.store, changes[-1].metadata["identity"]).target,
            changes[-1].target,
        )

    def test_po_singular_plural_collisions(self) -> None:
        if self.component.file_format != "po":
            self.skipTest("Gettext identity collision rules")
        translation = self.component.source_translation
        for existing_plural, edited_plural in (
            (False, True),
            (True, False),
            (True, True),
        ):
            context = f"collision-{existing_plural}-{edited_plural}"
            other = translation.add_unit(
                None,
                context=context,
                source=["One", "Ones"] if existing_plural else ["One"],
                author=self.user,
            )
            edited = translation.add_unit(
                None,
                context=context,
                source=["Original", "Originals"] if edited_plural else ["Original"],
                author=self.user,
            )
            assert other is not None
            assert edited is not None
            self.component.commit_pending("test", self.user)
            for reserved in (False, True):
                if reserved:
                    for value in ("Intermediate", "Final"):
                        other = edit_source(
                            other,
                            self.user,
                            content_hash=other.content_hash,
                            source=[value, f"{value}s"] if existing_plural else [value],
                        )
                for value in ("One", "Intermediate") if reserved else ("One",):
                    with (
                        self.subTest(context=context, reserved=reserved, value=value),
                        self.assertRaises(ValidationError),
                    ):
                        edit_source(
                            edited,
                            self.user,
                            content_hash=edited.content_hash,
                            source=[value, "Others"] if edited_plural else [value],
                        )
            edited.refresh_from_db()
            self.assertEqual(split_plural(edited.source)[0], "Original")
            self.assertFalse(edited.pending_changes.exists())

    def test_add_reserved_identity(self) -> None:
        source = self.source_unit()
        original = {"source": source.source, "context": source.context}
        source = edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Intermediate source"],
            context="intermediate-key",
        )
        intermediate = {"source": source.source, "context": source.context}
        edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Final source"],
            context="final-key",
        )
        for reserved in (original, intermediate):
            for skip_existing in (False, True):
                with (
                    self.subTest(identity=reserved, skip_existing=skip_existing),
                    self.assertRaises(ValidationError),
                ):
                    source.translation.add_unit(
                        None,
                        context=reserved["context"],
                        source=reserved["source"],
                        author=self.user,
                        skip_existing=skip_existing,
                    )

    def test_retry_after_multiple_authors_write(self) -> None:
        other = create_another_user("source-retry")
        other.is_superuser = True
        other.save()
        source = self.source_unit()
        for value, author in (("First", self.user), ("Second", other)):
            source = edit_source(
                source,
                author,
                content_hash=source.content_hash,
                source=[value],
                context=value if self.component.has_template() else source.context,
            )
        unit = Unit.objects.get(source_unit=source, translation=self.get_translation())
        translation = unit.translation
        destination = unit.pending_changes.latest("pk").metadata["identity"]
        with (
            self.assertRaisesMessage(RuntimeError, "Second commit failed"),
            self.component.repository.lock,
            patch.object(
                translation,
                "git_commit",
                side_effect=[True, RuntimeError("Second commit failed")],
            ),
        ):
            translation._commit_pending("test", self.user)  # ruff: ignore[private-member-access]
        translation.drop_store_cache()
        self.assertEqual(
            find_identity(translation.store, destination).target, unit.target
        )
        self.assertEqual(unit.pending_changes.count(), 2)
        translation.commit_pending("retry", self.user)
        unit.refresh_from_db()
        self.assertFalse(unit.pending_changes.exists())
        self.assertNotIn("disk_identity", unit.details)
        self.assertEqual(
            find_identity(translation.store, destination).target, unit.target
        )

    def test_pending_addition(self) -> None:
        source = self.component.source_translation.add_unit(
            None, context="added", source="Added source", author=self.user
        )
        assert source is not None
        source = edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=["Edited before commit"],
        )
        self.component.commit_pending("test", self.user)
        for unit in source.unit_set.exclude(translation__filename=""):
            if self.component.has_template() and not unit.is_source and not unit.target:
                self.assertFalse(unit.pending_changes.exists())
                continue
            backend = find_identity(
                unit.translation.store,
                {"source": source.source, "context": source.context},
            )
            if unit.is_source or not self.component.has_template():
                self.assertEqual(backend.source, "Edited before commit")
            self.assertFalse(unit.pending_changes.exists())

    def test_plural_source(self) -> None:
        source = next(
            (
                unit
                for unit in self.component.source_translation.unit_set.all()
                if len(split_plural(unit.source)) > 1
            ),
            None,
        )
        if source is None:
            self.skipTest("Fixture has no plurals")
        values = split_plural(source.source)
        values[0] += " updated"
        source = edit_source(
            source, self.user, content_hash=source.content_hash, source=values
        )
        self.component.commit_pending("test", self.user)
        for unit in source.unit_set.exclude(translation__filename=""):
            self.assertFalse(unit.pending_changes.exists())
            self.assertEqual(
                unit.translation.store.find_unit(source.context, source.source)[
                    0
                ].source,
                source.source,
            )

    def test_multiple_authors(self) -> None:
        other = create_another_user("source-edit")
        other.is_superuser = True
        other.save()
        source = self.source_unit()
        source = edit_source(
            source, self.user, content_hash=source.content_hash, source=["First author"]
        )
        source = edit_source(
            source, other, content_hash=source.content_hash, source=["Second author"]
        )
        self.component.commit_pending("test", other)
        for unit in source.unit_set.exclude(translation__filename=""):
            self.assertFalse(unit.pending_changes.exists())
            self.assertEqual(
                unit.translation.store.find_unit(source.context, source.source)[
                    0
                ].source,
                "Second author",
            )


class MonolingualSourceEditTest(SourceEditTest):
    def create_component(self) -> Component:
        return self.create_json_mono()

    def test_approved_source_permission_loads_workflows_in_batch(self) -> None:
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        self.component.add_new_language(
            Language.objects.get(code="fr"), None, show_messages=False
        )
        source = self.source_unit()
        approved = source.unit_set.exclude(pk=source.pk)
        self.assertGreaterEqual(approved.values("translation_id").distinct().count(), 2)
        approved.update(state=STATE_APPROVED)

        with CaptureQueriesContext(connection) as queries:
            self.assertIsNone(check_affected_approved_units(self.user, source))

        workflow_queries = [
            query for query in queries if '"trans_workflowsetting"' in query["sql"]
        ]
        self.assertEqual(len(workflow_queries), 1)

    def test_report_approved_source(self) -> None:
        self.project.source_review = True
        self.project.save(update_fields=["source_review"])
        source = self.source_unit()
        source.translate(self.user, source.target, STATE_APPROVED)
        self.component.commit_pending("approve", self.user)
        request = self.get_request()
        report = Comment.objects.add(request, source, "Review this wording", "report")
        source.refresh_from_db()
        self.assertEqual(source.state, STATE_APPROVED)
        self.assertFalse(source.pending_changes.exists())
        source.translate(self.user, "Changed wording", STATE_APPROVED)
        self.assertTrue(source.check_set.filter(name="source_issue").exists())
        self.component.inherit_enforced_checks = False
        self.component.enforced_checks = ["source_issue"]
        self.component.save(
            update_fields=["inherit_enforced_checks", "enforced_checks"]
        )
        source.refresh_from_db()
        self.assertEqual(source.state, STATE_NEEDS_CHECKING)
        report.resolve(self.user)
        source.refresh_from_db()
        source.translate(self.user, source.target, STATE_APPROVED)
        self.assertEqual(source.state, STATE_APPROVED)
        second = Comment.objects.add(request, source, "Still unclear", "report")
        source.refresh_from_db()
        self.assertEqual(source.state, STATE_NEEDS_CHECKING)
        second.resolve(self.user)
        source.refresh_from_db()
        self.assertEqual(source.state, STATE_NEEDS_CHECKING)
        self.assertFalse(source.check_set.filter(name="source_issue").exists())

    def test_approved_key_rename(self) -> None:
        self.project.source_review = True
        self.project.commit_policy = CommitPolicyChoices.APPROVED_ONLY
        self.project.save()
        source = self.source_unit()
        source.translate(self.user, source.target, STATE_APPROVED)
        self.component.commit_pending("approve", self.user)
        source.refresh_from_db()
        self.assertEqual(source.state, STATE_APPROVED)
        source = edit_source(
            source, self.user, content_hash=source.content_hash, context="approved-key"
        )
        self.assertEqual(source.state, STATE_APPROVED)
        self.assertEqual(source.pending_changes.latest("pk").state, STATE_APPROVED)
        self.component.commit_pending("rename", self.user)
        source.refresh_from_db()
        self.assertFalse(source.pending_changes.exists())
        self.assertNotIn("disk_identity", source.details)
        self.assertEqual(
            find_identity(
                source.translation.store,
                {"source": source.source, "context": "approved-key"},
            ).target,
            source.target,
        )

    def test_nonreviewer_cannot_edit_or_delete_approved_source(self) -> None:
        self.project.source_review = True
        self.project.save(update_fields=["source_review"])
        source = self.source_unit()
        source.translate(self.user, source.target, STATE_APPROVED)
        source.refresh_from_db()
        group = Group.objects.create(name="Power users", defining_project=self.project)
        group.projects.add(self.project)
        group.roles.add(Role.objects.get(name="Power user"))
        self.anotheruser.groups.add(group)
        self.anotheruser.clear_permissions_cache()
        self.client.force_login(self.anotheruser)

        self.assertFalse(self.anotheruser.has_perm("unit.review", source))
        self.assertEqual(
            self.client.post(
                f"/api/units/{source.pk}/source/",
                {"content_hash": source.content_hash, "source": ["Unreviewed"]},
                content_type="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("edit-source-unit", kwargs={"unit_id": source.pk}),
                {"content_hash": source.content_hash, "source_0": "Unreviewed"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"/api/units/{source.pk}/").status_code, 403
        )
        self.assertEqual(
            self.client.post(
                reverse("delete-unit", kwargs={"unit_id": source.pk})
            ).status_code,
            403,
        )
        source.refresh_from_db()
        self.assertNotEqual(source.source, "Unreviewed")
        self.assertTrue(source.approved)
        Unit.objects.filter(pk=source.pk).update(
            state=STATE_READONLY, original_state=STATE_APPROVED
        )
        source.refresh_from_db()
        self.assertEqual(
            self.client.delete(f"/api/units/{source.pk}/").status_code, 403
        )

    def test_approved_source_text_requires_review(self) -> None:
        self.project.source_review = True
        self.project.commit_policy = CommitPolicyChoices.APPROVED_ONLY
        self.project.save()
        source = self.source_unit()
        source.translate(self.user, source.target, STATE_APPROVED)
        self.component.commit_pending("approve", self.user)
        source.refresh_from_db()
        original = source.target
        source = edit_source(
            source, self.user, content_hash=source.content_hash, source=["Unreviewed"]
        )
        self.assertEqual(source.state, STATE_TRANSLATED)
        self.assertEqual(source.pending_changes.latest("pk").state, STATE_TRANSLATED)
        self.component.commit_pending("edit", self.user)
        self.assertTrue(source.pending_changes.exists())
        self.assertEqual(
            find_identity(
                source.translation.store,
                {"source": original, "context": source.context},
            ).target,
            original,
        )
        source.translate(self.user, source.target, STATE_APPROVED)
        self.component.commit_pending("review", self.user)
        self.assertFalse(source.pending_changes.exists())

    def test_rename_key(self) -> None:
        source = self.source_unit()
        targets = {unit.pk: (unit.target, unit.state) for unit in source.unit_set.all()}
        updated = edit_source(
            source, self.user, content_hash=source.content_hash, context="renamed"
        )
        for unit in updated.unit_set.all():
            self.assertEqual((unit.target, unit.state), targets[unit.pk])
        self.component.commit_pending("test", self.user)
        for unit in updated.unit_set.all():
            self.assertEqual(
                find_identity(
                    unit.translation.store,
                    {"context": "renamed", "source": source.source},
                ).target,
                targets[unit.pk][0],
            )

    def test_reserved_key(self) -> None:
        source = self.source_unit()
        source = edit_source(
            source, self.user, content_hash=source.content_hash, context="intermediate"
        )
        edit_source(
            source, self.user, content_hash=source.content_hash, context="final"
        )
        other = self.component.source_translation.unit_set.exclude(pk=source.pk).first()
        with self.assertRaises(ValidationError):
            edit_source(
                other,
                self.user,
                content_hash=other.content_hash,
                context="intermediate",
            )

    def test_collision(self) -> None:
        source = self.source_unit()
        other = self.component.source_translation.unit_set.exclude(pk=source.pk).first()
        original = source.context
        with self.assertRaises(ValidationError):
            edit_source(
                source,
                self.user,
                content_hash=source.content_hash,
                context=other.context,
            )
        source.refresh_from_db()
        self.assertEqual(source.context, original)

    def test_absent_translation_stays_absent(self) -> None:
        unit = self.get_unit()
        source = unit.source_unit
        store = unit.translation.store
        backend = find_identity(
            store, {"source": source.source, "context": source.context}
        )
        store.delete_unit(backend.unit)
        store.save()
        unit.translation.drop_store_cache()
        unit.translation.check_sync(force=True)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "")
        edit_source(
            source, self.user, content_hash=source.content_hash, context="renamed"
        )
        unit.refresh_from_db()
        self.assertFalse(unit.pending_changes.exists())
        self.component.commit_pending("test", self.user)
        with self.assertRaises(UnitNotFoundError):
            find_identity(
                unit.translation.store, {"source": source.source, "context": "renamed"}
            )


class SourceKeyValidationTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_php_mono()

    def setUp(self) -> None:
        super().setUp()
        self.make_manager()
        self.component.manage_units = True
        self.component.save()

    def test_invalid_rename_leaves_files_and_database_unchanged(self) -> None:
        source = self.component.source_translation.unit_set.get(context='$loc["hello"]')
        filename = source.translation.get_filename()
        assert filename is not None
        original = Path(filename).read_bytes()
        old_context = source.context
        changes = source.change_set.count()

        for api in (True, False):
            with self.subTest(api=api):
                data = {
                    "content_hash": source.content_hash,
                    "context": "$old[1 + 2]",
                }
                if api:
                    response = self.client.post(
                        f"/api/units/{source.pk}/source/",
                        data,
                        content_type="application/json",
                    )
                else:
                    data["source_0"] = source.source
                    response = self.client.post(
                        reverse("edit-source-unit", kwargs={"unit_id": source.pk}),
                        data,
                    )
                self.assertContains(response, "cannot be represented", status_code=400)
                source.refresh_from_db()
                self.assertEqual(source.context, old_context)
                self.assertEqual(source.change_set.count(), changes)
                self.assertFalse(
                    source.unit_set.filter(pending_changes__isnull=False).exists()
                )
                self.assertEqual(Path(filename).read_bytes(), original)

    def test_add_unit_validates_before_queueing(self) -> None:
        translation = self.component.source_translation
        count = translation.unit_set.count()
        with self.assertRaisesMessage(ValidationError, "cannot be represented"):
            translation.add_unit(None, "$old[1 + 2]", ["New source"], author=self.user)
        self.assertEqual(translation.unit_set.count(), count)
        self.assertFalse(
            translation.unit_set.filter(pending_changes__isnull=False).exists()
        )

    def test_rename_without_file_still_validates(self) -> None:
        source = self.component.source_translation.unit_set.get(context='$loc["hello"]')
        source.translation.filename = ""
        source.translation.save(update_fields=["filename"])
        with self.assertRaisesMessage(ValidationError, "cannot be represented"):
            edit_source(
                source,
                self.user,
                content_hash=source.content_hash,
                context="$old[1 + 2]",
            )

    def test_api_add_unit_returns_validation_error(self) -> None:
        response = self.client.post(
            reverse(
                "api:translation-units",
                kwargs={
                    "language__code": "en",
                    "component__slug": self.component.slug,
                    "component__project__slug": self.project.slug,
                },
            ),
            {"key": "$old[1 + 2]", "value": ["New source"]},
            content_type="application/json",
        )
        self.assertContains(response, "cannot be represented", status_code=400)
        self.assertFalse(
            self.component.source_translation.unit_set.filter(
                source="New source"
            ).exists()
        )

    def test_new_key_uses_actual_store_encoding(self) -> None:
        translation = self.component.source_translation
        key = '$loc["Ω"]'
        self.component.file_format_cls.validate_context(key)
        with (
            patch.object(translation.store.store, "_encoding", "iso-8859-1"),
            self.assertRaisesMessage(ValidationError, "cannot be represented"),
        ):
            translation.validate_new_unit_data(key, ["New source"])

    def test_valid_rename_is_written_to_source_and_translations(self) -> None:
        source = self.component.source_translation.unit_set.get(context='$loc["hello"]')
        targets = dict(source.unit_set.values_list("pk", "target"))
        key = '$loc["it\'s"]'
        source = edit_source(
            source, self.user, content_hash=source.content_hash, context=key
        )
        self.component.commit_pending("test", self.user)
        for unit in source.unit_set.all():
            unit.translation.drop_store_cache()
            backend = find_identity(
                unit.translation.store, {"source": source.source, "context": key}
            )
            self.assertEqual(backend.target, targets[unit.pk])
            self.assertFalse(unit.pending_changes.exists())


class GlossarySourceEditTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_tbx(is_glossary=True, manage_units=True)

    def test_nonreviewer_cannot_delete_approved_glossary_entry(self) -> None:
        self.make_manager()
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        group = Group.objects.create(name="Power users", defining_project=self.project)
        group.projects.add(self.project)
        group.roles.add(Role.objects.get(name="Power user"))
        self.anotheruser.groups.add(group)
        self.anotheruser.clear_permissions_cache()
        source = self.component.source_translation.unit_set.order_by("pk").first()
        assert source is not None
        target = (
            source.unit_set.exclude(pk=source.pk)
            .exclude(target="")
            .order_by("pk")
            .first()
        )
        assert target is not None
        target.translate(self.user, target.target, STATE_APPROVED)
        target.refresh_from_db()
        self.client.force_login(self.anotheruser)

        self.assertFalse(self.anotheruser.has_perm("unit.review", target))
        self.assertEqual(
            self.client.post(
                f"/api/units/{source.pk}/source/",
                {
                    "content_hash": source.content_hash,
                    "source": [source.source + " changed"],
                },
                content_type="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("edit-source-unit", kwargs={"unit_id": source.pk}),
                {"content_hash": source.content_hash},
            ).status_code,
            403,
        )
        for unit in (target, source):
            with self.subTest(unit=unit.pk):
                self.assertEqual(
                    self.client.delete(f"/api/units/{unit.pk}/").status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(
                        reverse("delete-unit", kwargs={"unit_id": unit.pk})
                    ).status_code,
                    403,
                )
        self.assertTrue(Unit.objects.filter(pk=target.pk).exists())
        Unit.objects.filter(pk=target.pk).update(
            state=STATE_READONLY, original_state=STATE_APPROVED
        )
        target.refresh_from_db()
        self.assertEqual(
            self.client.delete(f"/api/units/{target.pk}/").status_code, 403
        )
        self.assertEqual(
            self.client.delete(f"/api/units/{source.pk}/").status_code, 403
        )

    def test_glossary_source_and_definition(self) -> None:
        self.make_manager()
        source = self.component.source_translation.unit_set.first()
        assert source is not None
        sources = split_plural(source.source)
        sources[0] += " updated"
        targets = dict(
            source.unit_set.exclude(pk=source.pk).values_list("pk", "target")
        )
        source = edit_source(
            source,
            self.user,
            content_hash=source.content_hash,
            source=sources,
            explanation="Definition",
        )
        self.component.commit_pending("test", self.user)
        for pk, target in targets.items():
            unit = Unit.objects.get(pk=pk)
            self.assertFalse(
                unit.pending_changes.exists(),
                list(unit.pending_changes.values("metadata")),
            )
            self.assertIn(
                (source.source, source.context),
                [
                    (entry.source, entry.context)
                    for entry in unit.translation.store.content_units
                ],
            )
            backend = find_identity(
                unit.translation.store,
                {"source": source.source, "context": source.context},
            )
            self.assertEqual(backend.target, target)
            self.assertEqual(backend.source_explanation, "Definition")
        source.refresh_from_db()
        self.assertEqual(source.explanation, "Definition")


class DTDSourceEditValidationTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_dtd()

    def check_source_rejection(self, *, existing: bool) -> None:
        self.make_manager()
        self.component.manage_units = True
        self.component.save()
        source = self.component.source_translation.unit_set.get(context="hello")
        # The fixture's raw printf percent needs escaping before serialization.
        store = source.translation.store
        for unit in store.all_units:
            unit.set_target(unit.target)
        store.save()
        filename = source.translation.get_filename()
        assert filename is not None
        path = Path(filename)
        if existing:
            path.write_bytes(
                path.read_bytes().replace(b"Hello, world!", b"Invalid &#; source")
            )
        original_file = path.read_bytes()
        source.translation.drop_store_cache()
        original_source = source.source
        changes = source.change_set.count()
        with self.assertWarnsRegex(UserWarning, "DTD parse error"):
            response = self.client.post(
                f"/api/units/{source.pk}/source/",
                {
                    "content_hash": source.content_hash,
                    "source": ["Valid source" if existing else "Invalid &#; source"],
                },
                content_type="application/json",
            )
        self.assertContains(response, "does not validate", status_code=400)
        source.refresh_from_db()
        self.assertEqual(source.source, original_source)
        self.assertEqual(source.change_set.count(), changes)
        self.assertFalse(source.unit_set.filter(pending_changes__isnull=False).exists())
        self.assertEqual(path.read_bytes(), original_file)

    def test_invalid_source_returns_error_without_queueing(self) -> None:
        self.check_source_rejection(existing=False)

    def test_existing_invalid_source_returns_error_without_queueing(self) -> None:
        self.check_source_rejection(existing=True)
