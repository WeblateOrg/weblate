# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for import and export."""

from __future__ import annotations

import csv
import json
import os
import tempfile
from functools import partial
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal, cast
from unittest.mock import ANY, Mock, patch
from zipfile import ZipFile

from django.conf import settings
from django.contrib.messages import ERROR
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.http import StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from lxml import etree
from openpyxl import load_workbook

from weblate.api.serializers import UploadRequestSerializer
from weblate.auth.data import SELECTION_ALL, SELECTION_MANUAL
from weblate.auth.models import Group, Permission, Role, TeamMembership, User
from weblate.auth.results import Denied
from weblate.checks.flags import Flags
from weblate.formats.base import UpdateError
from weblate.formats.helpers import NamedBytesIO, format_csv_id_hash
from weblate.formats.ttkit import CSVFormat, PoFormat, XliffFormat
from weblate.lang.models import Language, Plural
from weblate.trans.actions import ActionEvents
from weblate.trans.exceptions import (
    FailedCommitError,
    FileParseError,
    LanguageMismatchError,
    PluralFormsMismatchError,
)
from weblate.trans.forms import SimpleUploadForm, UploadForm, get_upload_form
from weblate.trans.models import (
    Category,
    Change,
    Component,
    ComponentList,
    PendingUnitChange,
    Project,
    Suggestion,
    Translation,
    Unit,
    WorkflowSetting,
)
from weblate.trans.tests.test_views import ViewTestCase
from weblate.trans.tests.utils import (
    get_optional_path,
    get_test_file,
    store_eager_results,
)
from weblate.trans.util import check_upload_method_permissions, join_plural
from weblate.trans.validators import (
    MAX_NEW_TEXT_LENGTH,
    get_translation_text_max_length,
)
from weblate.trans.views.edit import get_editor_contributors
from weblate.trans.views.files import (
    _get_download_commit_repositories,
    can_download_workspace,
    download_multi,
    get_download_components,
)
from weblate.utils.change_origin import change_origin_context, get_change_origin
from weblate.utils.data import data_dir
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.views import download_translation_file, write_zip_files
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager
    from typing import ClassVar

    from django.http import FileResponse
    from django.test.client import _MonkeyPatchedWSGIResponse as ClientResponse
    from rest_framework.fields import ChoiceField

    from weblate.auth.models import AuthenticatedHttpRequest
    from weblate.formats.base import TranslationFormat

    UploadMethod = Literal[
        "fuzzy", "approve", "translate", "suggest", "add", "replace", "source"
    ]
    UploadConflicts = Literal["", "replace-approved", "replace-translated"]

TEST_PO = get_test_file("cs.po")
TEST_PO_PLURAL = get_test_file("cs-plural.po")
TEST_CSV = get_test_file("cs.csv")
TEST_CSV_QUOTES = get_test_file("cs-quotes.csv")
TEST_CSV_QUOTES_ESCAPED = get_test_file("cs-quotes-escaped.csv")
TEST_PO_BOM = get_test_file("cs-bom.po")
TEST_FUZZY_PO = get_test_file("cs-fuzzy.po")
TEST_BADPLURALS = get_test_file("cs-badplurals.po")
TEST_POT = get_test_file("hello.pot")
TEST_POT_CHARSET = get_test_file("hello-charset.pot")
TEST_MO = get_test_file("cs.mo")
TEST_XLIFF = get_test_file("cs.poxliff")
TEST_RUBY = get_test_file("cs.ryml")
TEST_ANDROID = get_test_file("strings-cs.xml")
TEST_ANDROID_READONLY = get_test_file("strings-with-readonly.xml")
TEST_XLSX = get_test_file("cs.xlsx")
TEST_TBX = get_test_file("terms.tbx")

TRANSLATION_OURS = "Nazdar světe!\n"
TRANSLATION_PO = "Ahoj světe!\n"


class UploadFormTest(SimpleTestCase):
    def test_upload_form_rejects_approved_conflicts_without_review(self) -> None:
        form = UploadForm(
            data={
                "method": "translate",
                "fuzzy": "",
                "conflicts": "replace-approved",
            },
            files={"file": SimpleUploadedFile("test.po", b'msgid ""\n')},
            review_permission=Denied("Translation reviews are turned off."),
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["conflicts"],
            ["Translation reviews are turned off."],
        )


class UploadFormPermissionTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()

    def test_upload_form_hides_approved_conflicts_without_review(self) -> None:
        form = get_upload_form(self.user, self.translation)

        choices = [choice[0] for choice in form.fields["conflicts"].choices]
        self.assertIn("replace-translated", choices)
        self.assertNotIn("replace-approved", choices)

    def test_upload_form_keeps_approved_conflicts_with_review(self) -> None:
        self.project.translation_review = True
        self.project.save()
        self.user.clear_permissions_cache()

        form = get_upload_form(self.user, self.translation)

        choices = [choice[0] for choice in form.fields["conflicts"].choices]
        self.assertIn("replace-approved", choices)


class ReplaceUploadReviewPermissionTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        self.component.create_glossary()
        glossary = Component.objects.get(project=self.project, is_glossary=True)
        self.translation = glossary.translation_set.get(language__code="cs")

    def test_glossary_replace_requires_review(self) -> None:
        self.assertTrue(self.user.has_perm("upload.perform", self.translation))
        self.assertTrue(self.user.has_perm("unit.add", self.translation))
        self.assertTrue(self.user.has_perm("unit.delete", self.translation))
        self.assertTrue(self.user.has_perm("unit.edit", self.translation))
        self.assertFalse(self.user.has_perm("unit.review", self.translation))
        self.assertFalse(
            check_upload_method_permissions(self.user, self.translation, "replace")
        )

        form = get_upload_form(self.user, self.translation)
        self.assertNotIn("replace", dict(form.fields["method"].choices))

        with open(TEST_TBX, "rb") as handle:
            response = self.client.post(
                reverse("upload", kwargs={"path": self.translation.get_url_path()}),
                {"file": handle, "method": "replace"},
                follow=True,
            )
        self.assertContains(response, "Please fix errors in the form.")
        self.assertFalse(
            self.translation.change_set.filter(
                action=ActionEvents.REPLACE_UPLOAD
            ).exists()
        )

    def test_glossary_replace_allowed_for_reviewer(self) -> None:
        self.project.add_user(self.user, "Review")
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("unit.review", self.translation))
        self.assertTrue(
            check_upload_method_permissions(self.user, self.translation, "replace")
        )

    def test_glossary_replace_allowed_without_reviews(self) -> None:
        self.project.translation_review = False
        self.project.save(update_fields=["translation_review"])
        self.translation = Translation.objects.get(pk=self.translation.pk)
        self.assertTrue(
            check_upload_method_permissions(self.user, self.translation, "replace")
        )


class RestrictedDirectEditingUploadTest(ViewTestCase):
    def add_project_role(self, role: Role) -> None:
        group = Group.objects.create(
            name=f"Restricted upload {role.name}",
            language_selection=SELECTION_ALL,
        )
        group.projects.add(self.project)
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

    def restrict_language(self, translation: Translation) -> Translation:
        WorkflowSetting.objects.create(
            project=self.project,
            language=translation.language,
            restrict_direct_editing=True,
        )
        return Translation.objects.get(pk=translation.pk)

    def test_direct_and_suggestion_upload(self) -> None:
        translation = self.restrict_language(self.translation)

        self.assertTrue(self.user.has_perm("upload.perform", translation))
        self.assertFalse(
            check_upload_method_permissions(self.user, translation, "translate")
        )
        self.assertTrue(
            check_upload_method_permissions(self.user, translation, "suggest")
        )

    def test_replace_upload(self) -> None:
        role = Role.objects.create(name="Replace upload")
        role.permissions.add(Permission.objects.get(codename="component.edit"))
        self.add_project_role(role)
        self.assertTrue(
            check_upload_method_permissions(self.user, self.translation, "replace")
        )

        translation = self.restrict_language(self.translation)

        self.assertFalse(
            check_upload_method_permissions(self.user, translation, "replace")
        )

    def test_source_upload(self) -> None:
        self.add_project_role(Role.objects.get(name="Edit source"))
        source = self.get_translation("en")
        self.assertTrue(check_upload_method_permissions(self.user, source, "source"))

        source = self.restrict_language(source)

        self.assertFalse(check_upload_method_permissions(self.user, source, "source"))


class ImportBaseTest(ViewTestCase):
    """Base test of file imports."""

    test_file = TEST_PO

    def setUp(self) -> None:
        super().setUp()
        # We need extra privileges for overwriting
        self.user.is_superuser = True
        self.user.save()

    def do_import(
        self, *, test_file: str | None = None, follow: bool = False, **kwargs
    ) -> ClientResponse:
        """Perform file import."""
        if test_file is None:
            test_file = self.test_file

        with open(test_file, "rb") as handle:
            params = {
                "file": handle,
                "method": "translate",
                "author_name": self.user.full_name,
                "author_email": self.user.email,
            }
            params.update(kwargs)
            with self.captureOnCommitCallbacks(execute=True):
                return self.client.post(
                    reverse("upload", kwargs=self.kw_translation),
                    params,
                    follow=follow,
                )


class PlainXliffRoundTripTest(ImportBaseTest):
    def test_plain_xliff_round_trip(self) -> None:
        translation = self.get_translation()
        source = 'Read <a href="/help">help</a> and <g id="1">tips</g>.'
        initial = 'Viz <a href="/help">tipy</a> &lt;'
        target = 'Viz <a href="/help">nápověda</a> & tipy<br>'
        translation.add_unit(None, "help", source, initial, author=self.user)
        response = self.client.get(
            reverse("download", kwargs=self.kw_translation),
            {"format": "xliff11-plain", "q": "context:help"},
        )
        self.assertEqual(response.status_code, 200)
        root = etree.fromstring(response.content)
        (source_node,) = root.findall(".//{*}source")
        (target_node,) = root.findall(".//{*}target")
        for node, expected in ((source_node, source), (target_node, initial)):
            self.assertEqual(len(node), 0)
            self.assertEqual(node.text, expected)

        target_node.text = target
        response = self.do_import(
            file=SimpleUploadedFile("edited.xlf", etree.tostring(root)),
            conflicts="replace-translated",
        )
        self.assertRedirects(response, self.translation_url)
        self.assertEqual(translation.unit_set.get(source=source).target, target)
        translation.commit_pending("test", self.user)
        stored, _ = translation.load_store().find_unit("help", source)
        self.assertEqual(stored.target, target)


class PlainXliffComponentRoundTripTest(PlainXliffRoundTripTest):
    def create_component(self) -> Component:
        return self.create_xliff(file_format_params={"xliff_placeables": "plain"})


class MergePropagatedChecksTest(ImportBaseTest):
    @patch("weblate.checks.tasks.PROPAGATED_CHECK_REFRESH_BATCH_SIZE", 2)
    def test_merge_batches_propagated_refreshes(self) -> None:
        peer = self.create_po(project=self.project, name="Upload-peer")
        peer_translation = peer.translation_set.get(language_code="cs")
        sources = (
            "Hello, world!\n",
            "Try Weblate at <https://demo.weblate.org/>!\n",
            "Thank you for using Weblate.",
        )
        peers = [
            self.get_unit(source=source, translation=peer_translation)
            for source in sources
        ]
        content = "\n\n".join(
            f'msgid {json.dumps(source)}\nmsgstr "Shared"' for source in sources
        )
        with (
            patch("weblate.checks.tasks.refresh_propagated_checks.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self.get_translation().handle_upload(
                self.get_request(),
                NamedBytesIO("upload.po", content.encode()),
                "replace-translated",
                ignore_language=True,
            )
            delay.assert_not_called()

        self.assertEqual(result[2], 3)
        self.assertEqual(delay.call_count, 2)
        batches = []
        for call in delay.call_args_list:
            project_id, groups, unit_ids = call.args
            self.assertEqual(project_id, self.project.pk)
            self.assertEqual(
                len(groups), len({tuple(group.values()) for group in groups})
            )
            batches.append(unit_ids)
        self.assertEqual(list(map(len, batches)), [2, 1])
        self.assertCountEqual(
            [unit_id for batch in batches for unit_id in batch],
            [unit.pk for unit in peers],
        )
        for unit in peers:
            unit.refresh_from_db()
            self.assertEqual(
                unit.target, "Shared\n" if unit.source.endswith("\n") else "Shared"
            )


class UploadRepeatedEntriesTest(ImportBaseTest):
    def upload_entries(
        self,
        entries: Sequence[tuple[str | None, str]],
        *,
        method: Literal["translate", "fuzzy"] = "translate",
        conflicts: Literal["", "replace-translated"] = "",
    ) -> tuple[int, int, int, int]:
        content = (
            'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
        )
        for context, target in entries:
            if context is not None:
                content += f'msgctxt "{context}"\n'
            content += f'msgid "Hello, world!\\n"\nmsgstr "{target}\\n"\n\n'
        return self.get_translation().handle_upload(
            self.get_request(),
            NamedBytesIO("repeated.po", content.encode()),
            conflicts,
            method=method,
        )

    def test_repeated_fallback_updates_once_with_overwrite(self) -> None:
        unit = self.change_unit("Initial\n")
        entries = [(f"invented{i}", f"Value {i}") for i in range(10)]

        self.assertEqual(
            self.upload_entries(entries, conflicts="replace-translated"),
            (0, 9, 1, 10),
        )

        unit.refresh_from_db()
        self.assertEqual(unit.target, "Value 9\n")
        self.assertEqual(unit.change_set.filter(action=ActionEvents.UPLOAD).count(), 1)

    def test_repeated_fallback_updates_once_when_fuzzy(self) -> None:
        unit = self.get_unit()
        Unit.objects.filter(pk=unit.pk).update(target="", state=STATE_EMPTY)
        entries = [(f"invented{i}", f"Value {i}") for i in range(10)]

        self.assertEqual(self.upload_entries(entries, method="fuzzy"), (0, 9, 1, 10))

        unit.refresh_from_db()
        self.assertEqual(unit.target, "Value 0\n")
        self.assertEqual(unit.state, STATE_FUZZY)
        self.assertEqual(unit.change_set.filter(action=ActionEvents.UPLOAD).count(), 1)

    def test_exact_context_wins_over_fallback(self) -> None:
        unit = self.get_unit()
        Unit.objects.filter(pk=unit.pk).update(target="", state=STATE_EMPTY)
        for entries in (
            [(None, "Exact"), ("invented", "Fallback")],
            [("invented", "Fallback"), (None, "Exact")],
        ):
            for conflicts in ("", "replace-translated"):
                with self.subTest(entries=entries, conflicts=conflicts):
                    Unit.objects.filter(pk=unit.pk).update(target="", state=STATE_EMPTY)
                    self.assertEqual(
                        self.upload_entries(entries, conflicts=conflicts),
                        (0, 1, 1, 2),
                    )
                    unit.refresh_from_db()
                    self.assertEqual(unit.target, "Exact\n")


class ImportTest(ImportBaseTest):
    """Testing of file imports."""

    test_file = TEST_PO
    has_plurals = True

    def test_import_normal(self) -> None:
        """Test importing normally."""
        translation = self.get_translation()

        initial_change_count = Change.objects.filter(
            action=ActionEvents.UPLOAD, translation=translation
        ).count()
        initial_pending_count = PendingUnitChange.objects.filter(
            unit__translation=translation
        ).count()

        response = self.do_import()
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

        self.assertGreater(
            Change.objects.filter(
                action=ActionEvents.UPLOAD, translation=translation
            ).count(),
            initial_change_count,
        )
        self.assertGreater(
            PendingUnitChange.objects.filter(unit__translation=translation).count(),
            initial_pending_count,
        )

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, TRANSLATION_PO)
        self.assertTrue(PendingUnitChange.objects.filter(unit=unit).exists())
        change = unit.change_set.filter(action=ActionEvents.UPLOAD).latest("pk")
        self.assertEqual(change.details["change_origin"], {"scope": "ui"})

    @override_settings(TRANSLATION_UPLOAD_MAX_SIZE=1)
    def test_import_too_big(self) -> None:
        response = self.do_import(follow=True)

        self.assertRedirects(response, self.translation_url)
        self.assertContains(response, "Uploaded translation file is too big.")

    @override_settings(TRANSLATION_UPLOAD_MAX_SIZE=1)
    def test_direct_upload_too_big_without_size(self) -> None:
        translation = self.get_translation()
        request = self.get_request()
        handle = NamedBytesIO("test.po", Path(TEST_PO).read_bytes())

        with self.assertRaisesMessage(
            ValidationError, "Uploaded translation file is too big."
        ):
            translation.handle_upload(request, handle, "")

    def test_import_author(self) -> None:
        """Test importing normally."""
        response = self.do_import(
            author_name="Testing User", author_email="john@example.com"
        )
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, TRANSLATION_PO)

    def test_import_author_with_slash_in_email(self) -> None:
        email = "some/body@example.com"
        response = self.do_import(author_name="Testing User", author_email=email)
        self.assertRedirects(response, self.translation_url)

        author = User.objects.get(email=email)
        self.assertTrue(author.username.startswith("import-author-"))
        self.assertNotIn("/", author.username)
        self.assertTrue(
            Change.objects.filter(action=ActionEvents.UPLOAD, author=author).exists()
        )
        self.assertEqual(self.client.get(reverse("api:change-list")).status_code, 200)

    def test_import_author_with_long_email(self) -> None:
        email = "long@" + ".".join(("a" * 50, "b" * 50, "c" * 50, "com"))
        self.assertGreater(len(email), 150)
        response = self.do_import(author_name="Testing User", author_email=email)
        self.assertRedirects(response, self.translation_url)
        author = User.objects.get(email=email)
        self.assertTrue(author.username.startswith("import-author-"))
        self.assertLessEqual(len(author.username), 150)

    def test_import_author_username_collision(self) -> None:
        email = "collision@example.com"
        existing = User.objects.create_user(
            username=email, email="different@example.com", full_name="Existing User"
        )
        response = self.do_import(author_name="Testing User", author_email=email)
        self.assertRedirects(response, self.translation_url)
        author = User.objects.get(email=email)
        self.assertNotEqual(author.pk, existing.pk)
        self.assertTrue(author.username.startswith("import-author-"))

    def test_import_commit_error_is_sanitized(self) -> None:
        with patch.object(
            Translation,
            "handle_upload",
            side_effect=FailedCommitError(
                "Commit failed via "
                "ssh://git@internal.example.net/private/repo.git "
                f"in {self.component.full_path}/secret"
            ),
        ):
            response = self.do_import(follow=True)

        self.assertRedirects(response, self.translation_url)
        messages = [message.message for message in response.context["messages"]]
        self.assertIn("Commit failed", messages[0])
        self.assertNotIn("internal.example.net", messages[0])
        self.assertNotIn("ssh://", messages[0])
        self.assertNotIn(self.component.full_path, messages[0])
        self.assertIn(".../secret", messages[0])

    def test_import_database_error_is_hidden(self) -> None:
        with (
            patch.object(
                Translation,
                "handle_upload",
                side_effect=DatabaseError(
                    "invalid page in block 876338 of relation base/16386/17990"
                ),
            ),
            patch("weblate.trans.uploads.report_error") as mocked_report_error,
        ):
            response = self.do_import(follow=True)

        self.assertRedirects(response, self.translation_url)
        messages = [message.message for message in response.context["messages"]]
        self.assertIn("File upload has failed", messages[0])
        self.assertIn("Please try again later.", messages[0])
        self.assertNotIn("invalid page", messages[0])
        self.assertNotIn("base/16386/17990", messages[0])
        mocked_report_error.assert_called_once_with(
            "Upload error", project=self.component.project
        )

    def test_direct_import_commit_database_error_is_hidden(self) -> None:
        translation = self.get_translation()
        request = self.get_request()
        filename = translation.get_filename()
        assert filename is not None
        handle = NamedBytesIO(filename, Path(filename).read_bytes())

        with (
            patch.object(
                Translation,
                "commit_pending",
                side_effect=DatabaseError(
                    "invalid page in block 876338 of relation base/16386/17990"
                ),
            ),
            self.assertRaises(FailedCommitError) as context,
        ):
            translation.handle_upload(request, handle, "", method="replace")

        message = str(context.exception)
        self.assertIn("Could not commit pending changes", message)
        self.assertIn("Please try again later.", message)
        self.assertNotIn("invalid page", message)
        self.assertNotIn("base/16386/17990", message)

    def test_import_overwrite(self) -> None:
        """Test importing with overwriting."""
        # Translate one unit
        self.change_unit(TRANSLATION_OURS)

        response = self.do_import(conflicts="replace-translated")
        self.assertRedirects(response, self.translation_url)

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, TRANSLATION_PO)

    def test_import_no_overwrite(self) -> None:
        """Test importing without overwriting."""
        # Translate one unit
        self.change_unit(TRANSLATION_OURS)

        response = self.do_import()
        self.assertRedirects(response, self.translation_url)

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, TRANSLATION_OURS)

    def test_import_fuzzy(self) -> None:
        """Test importing as fuzzy."""
        response = self.do_import(method="fuzzy")
        self.assertRedirects(response, self.translation_url)

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, TRANSLATION_PO)
        self.assertTrue(unit.fuzzy)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 1)
        self.assertEqual(translation.stats.all, 4)

    def test_import_suggest(self) -> None:
        """Test importing as suggestion."""
        response = self.do_import(method="suggest")
        self.assertRedirects(response, self.translation_url)

        # Verify unit
        unit = self.get_unit()
        self.assertFalse(unit.translated)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)
        self.assertEqual(translation.stats.suggestions, 1)

    def test_import_xliff(self) -> None:
        response = self.do_import(test_file=TEST_XLIFF, follow=True)
        self.assertContains(response, "updated: 1")
        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 1)


class PluralSuggestionImportTest(ImportBaseTest):
    test_file = get_test_file("cs-suggestions-plural.po")
    source: ClassVar[list[str]] = [
        "Orangutan has %d banana.\n",
        "Orangutan has %d bananas.\n",
    ]
    target: ClassVar[list[str]] = [
        "Orangutan má %d banán.\n",
        "Orangutan má %d banány.\n",
        "Orangutan má %d banánů.\n",
    ]

    def test_import_suggest_plural(self) -> None:
        unit = self.get_translation().unit_set.get(source=join_plural(self.source))
        original_target = unit.target
        original_state = unit.state

        response = self.do_import(method="suggest")
        self.assertRedirects(response, self.translation_url)
        unit.refresh_from_db()
        self.assertEqual(unit.target, original_target)
        self.assertEqual(unit.state, original_state)
        suggestion = unit.suggestion_set.get()
        self.assertEqual(suggestion.target_list, self.target)
        self.assertEqual(suggestion.user, self.user)

        response = self.do_import(method="suggest")
        self.assertRedirects(response, self.translation_url)
        self.assertEqual(unit.suggestion_set.get().pk, suggestion.pk)

        suggestion.accept(self.get_request())
        unit.refresh_from_db()
        self.assertEqual(unit.get_target_plurals(), self.target)
        self.assertTrue(unit.translated)
        self.assertFalse(unit.suggestion_set.exists())

    def test_import_suggest_plural_unchanged(self) -> None:
        unit = self.get_translation().unit_set.get(source=join_plural(self.source))
        unit.translate(self.user, self.target, STATE_TRANSLATED)

        response = self.do_import(method="suggest")
        self.assertRedirects(response, self.translation_url)
        self.assertFalse(unit.suggestion_set.exists())


class AndroidPluralSuggestionImportTest(PluralSuggestionImportTest):
    test_file = get_test_file("strings-cs-suggestions-plural.xml")

    def create_component(self) -> Component:
        return self.create_android()

    def setUp(self) -> None:
        super().setUp()
        self.component.source_translation.add_unit(
            None, "suggestion_plural", self.source, author=self.user
        )
        self.component.commit_pending("test", self.user)


class ImportErrorTest(ImportBaseTest):
    """Testing import of broken files."""

    def test_invalid_toml_is_reported(self) -> None:
        fd, filename = tempfile.mkstemp(suffix=".toml")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(b"=broken")

            response = self.do_import(test_file=filename, follow=True)
        finally:
            os.unlink(filename)

        self.assertRedirects(response, self.translation_url)
        self.assertContains(response, "Could not parse uploaded file")

    def test_mismatched_plurals(self) -> None:
        """
        Test importing a file with different number of plural forms.

        In response to issue #900
        """
        response = self.do_import(test_file=TEST_BADPLURALS, follow=True)
        self.assertRedirects(response, self.translation_url)
        messages = list(response.context["messages"])
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].level, ERROR)
        self.assertIn(
            "Plural forms in the uploaded file do not match", messages[0].message
        )


class UploadStringLengthTest(ImportBaseTest):
    """Oversized strings must be rejected without storing anything."""

    def create_component(self) -> Component:
        return self.create_json_mono()

    def upload(
        self,
        payload: dict[str, str],
        method: UploadMethod,
        conflicts: UploadConflicts = "",
    ):
        return self.get_translation().handle_upload(
            self.get_request(),
            NamedBytesIO("upload.json", json.dumps(payload).encode()),
            conflicts,
            method=method,
            ignore_language=True,
        )

    def assert_rejected(self, payload: dict[str, str], method: UploadMethod) -> None:
        translation = self.get_translation()
        filename = Path(cast("str", translation.get_filename()))
        file_content = filename.read_bytes()
        units = list(
            translation.unit_set.order_by("pk").values_list("target", flat=True)
        )

        with self.assertRaisesMessage(FileParseError, "string that is too long"):
            self.upload(payload, method, "replace-translated")

        self.assertEqual(
            list(translation.unit_set.order_by("pk").values_list("target", flat=True)),
            units,
        )
        self.assertEqual(filename.read_bytes(), file_content)

    def test_merge_uses_unit_limit(self) -> None:
        """Merged translations use the stricter limit of the editor."""
        unit = self.get_unit(source="Hello, world!\n")
        limit = get_translation_text_max_length(unit)
        self.assertLess(limit, MAX_NEW_TEXT_LENGTH)
        merge_methods: tuple[UploadMethod, ...] = ("translate", "fuzzy", "approve")
        for method in merge_methods:
            with self.subTest(method=method):
                self.assert_rejected({unit.context: "B" * (limit + 1)}, method)

        result = self.upload({unit.context: "B" * limit}, "translate")
        self.assertEqual(result[2], 1)
        unit.refresh_from_db()
        # The trailing newline is added by an autofix from the source string
        self.assertEqual(unit.target, "B" * limit + "\n")

    @patch("weblate.checks.tasks.PROPAGATED_CHECK_REFRESH_BATCH_SIZE", 1)
    def test_merge_rolls_back_earlier_units(self) -> None:
        first = self.get_unit(source="Hello, world!\n")
        second = self.get_unit(source="Try Weblate at https://demo.weblate.org/!\n")
        peer = self.create_json_mono(project=self.project, name="Upload-peer")
        peer_unit = peer.translation_set.get(language_code="cs").unit_set.get(
            context=first.context
        )
        peer_target = peer_unit.target
        limit = get_translation_text_max_length(second)
        with (
            patch("weblate.checks.tasks.refresh_propagated_checks.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assert_rejected(
                {first.context: "Valid", second.context: "B" * (limit + 1)}, "translate"
            )
        delay.assert_not_called()
        first.refresh_from_db()
        self.assertEqual(first.target, "")
        peer_unit.refresh_from_db()
        self.assertEqual(peer_unit.target, peer_target)

    def test_merge_ignores_skipped_unit(self) -> None:
        """A string which would not be stored does not fail the upload."""
        unit = self.get_unit(source="Hello, world!\n")
        unit.translate(self.user, "Ahoj", STATE_TRANSLATED)
        limit = get_translation_text_max_length(unit)

        result = self.upload({unit.context: "B" * (limit + 1)}, "translate")

        self.assertEqual(result[1:3], (1, 0))

    def test_template_text_is_not_limited(self) -> None:
        """Text from the template in the repository does not fail an upload."""
        unit = self.get_unit(source="Hello, world!\n")
        translation = self.get_translation()
        component = translation.component
        template = Path(component.full_path) / component.template
        data = json.loads(template.read_text())
        data[unit.context] = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        template.write_text(json.dumps(data))
        component.drop_template_store_cache()

        payload = {unit.context: "Ahoj"}
        self.upload(payload, "replace")
        self.upload(payload, "translate", "replace-translated")

    def test_new_text_limit(self) -> None:
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        context = self.get_unit(source="Hello, world!\n").context
        cases: tuple[tuple[str, dict[str, str], UploadMethod], ...] = (
            ("add target", {"new": oversized}, "add"),
            ("add key", {oversized: "value"}, "add"),
            ("replace target", {context: oversized}, "replace"),
        )
        for name, payload, method in cases:
            with self.subTest(name):
                self.assert_rejected(payload, method)

    def test_new_text_at_limit(self) -> None:
        result = self.upload({"B" * MAX_NEW_TEXT_LENGTH: "value"}, "add")
        self.assertEqual(result[2], 1)

    def test_new_translation_uses_string_limit(self) -> None:
        """Added translations are limited like edits of the added string."""
        with self.assertRaisesMessage(FileParseError, "string that is too long"):
            self.upload({"new": "B" * MAX_NEW_TEXT_LENGTH}, "add")
        self.assertFalse(self.get_translation().unit_set.filter(context="new").exists())

    def test_error_message_is_truncated(self) -> None:
        with self.assertRaises(FileParseError) as context:
            self.upload({"K" * (MAX_NEW_TEXT_LENGTH + 1): "value"}, "add")
        self.assertLess(len(str(context.exception)), 200)


class UploadStringLengthMetadataTest(ImportBaseTest):
    """The limit can not be avoided by using another stored field."""

    def upload(self, content: str, method: UploadMethod):
        return self.get_translation().handle_upload(
            self.get_request(),
            NamedBytesIO("upload.po", content.encode()),
            "replace-translated",
            method=method,
            ignore_language=True,
        )

    def test_oversized_fields(self) -> None:
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        method: UploadMethod
        for name, entry, method in (
            ("source", f'msgid "{oversized}"\nmsgstr "value"\n', "add"),
            (
                "context",
                f'msgctxt "{oversized}"\nmsgid "new"\nmsgstr "value"\n',
                "add",
            ),
            ("note", f'#. {oversized}\nmsgid "new"\nmsgstr "value"\n', "add"),
            ("location", f'#: {oversized}\nmsgid "new"\nmsgstr "value"\n', "add"),
            # Adding does not store the previous source, replacing the file does
            (
                "previous",
                f'#, fuzzy\n#| msgid "{oversized}"\nmsgid "new"\nmsgstr "v"\n',
                "replace",
            ),
        ):
            with self.subTest(name):
                initial_count = self.get_translation().unit_set.count()
                with self.assertRaisesMessage(
                    FileParseError, "string that is too long"
                ):
                    self.upload(entry, method)
                self.assertEqual(self.get_translation().unit_set.count(), initial_count)

    def test_every_upload_method(self) -> None:
        """New upload methods must not skip the length validation."""
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        method_field = cast("ChoiceField", UploadRequestSerializer().fields["method"])
        methods = cast("dict[UploadMethod, str]", method_field.choices)
        self.assertIn("source", methods)
        for method in methods:
            translation = (
                self.component.source_translation
                if method == "source"
                else self.get_translation()
            )
            # Adding skips existing strings, the others merge into them
            msgid = "New string" if method == "add" else "Hello, world!\\n"
            content = f'msgid "{msgid}"\nmsgstr "{oversized}"\n'
            with self.subTest(method=method):
                upload = partial(
                    translation.handle_upload,
                    self.get_request(),
                    NamedBytesIO("upload.po", content.encode()),
                    "replace-translated",
                    method=method,
                    ignore_language=True,
                )
                if method == "suggest":
                    # Suggestions that are too long are skipped
                    self.assertEqual(upload()[1:3], (1, 0))
                    self.assertFalse(Suggestion.objects.exists())
                    continue
                with self.assertRaisesMessage(
                    FileParseError, "string that is too long"
                ):
                    upload()

    def test_merge_ignores_metadata(self) -> None:
        """Merging stores only the translation, other fields are not limited."""
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        content = f'#: {oversized}\nmsgid "Hello, world!\\n"\nmsgstr "Ahoj!\\n"\n'
        result = self.upload(content, "translate")
        self.assertEqual(result[2], 1)

    def test_replace_keeps_stored_text(self) -> None:
        """Text stored from the repository can be uploaded back unchanged."""
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        translation = self.get_translation()
        filename = Path(cast("str", translation.get_filename()))
        filename.write_text(
            f'{filename.read_text(encoding="utf-8")}\nmsgid "{oversized}"\nmsgstr ""\n',
            encoding="utf-8",
        )
        self.component.create_translations_immediate(force=True)
        self.assertTrue(translation.unit_set.filter(source=oversized).exists())
        content = filename.read_text(encoding="utf-8").replace(
            'msgid "Thank you for using Weblate."\nmsgstr ""',
            'msgid "Thank you for using Weblate."\nmsgstr "Děkujeme."',
        )

        result = self.upload(content, "replace")

        self.assertEqual(result[2], translation.unit_set.count())
        self.assertEqual(
            self.get_unit("Thank you for using Weblate.").target, "Děkujeme."
        )

        # Changed text is still validated
        with self.assertRaisesMessage(FileParseError, "string that is too long"):
            self.upload(content.replace(oversized, f"{oversized}C"), "replace")

    def test_replace_keeps_stored_tbx_metadata(self) -> None:
        """Term metadata stored from the repository can be uploaded back."""
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        translation = self.get_translation()
        unit = self.get_unit("Thank you for using Weblate.")
        terms = {"source": [], "target": [{"term": unit.target, "note": oversized}]}
        Unit.objects.filter(pk=unit.pk).update(details={"tbx_terms": terms})
        upload = Mock(
            target=unit.target,
            template=None,
            source=unit.source,
            context=unit.context,
            notes="",
            locations="",
            explanation="",
            source_explanation="",
            previous_source="",
            flags=Flags(),
            tbx_terms=terms,
            id_hash=unit.id_hash,
        )

        translation.validate_upload_text_length(
            cast("TranslationFormat", SimpleNamespace(content_units=[upload]))
        )

        # Changed metadata is still validated
        upload.tbx_terms = {"source": [], "target": [{"note": f"{oversized}C"}]}
        with self.assertRaisesMessage(FileParseError, "string that is too long"):
            translation.validate_upload_text_length(
                cast("TranslationFormat", SimpleNamespace(content_units=[upload]))
            )

    def test_source_upload(self) -> None:
        translation = self.component.source_translation
        content = f'msgid "{"B" * (MAX_NEW_TEXT_LENGTH + 1)}"\nmsgstr ""\n'
        with self.assertRaisesMessage(FileParseError, "string that is too long"):
            translation.handle_source(
                self.get_request(),
                self.user,
                NamedBytesIO("upload.pot", content.encode()),
                ignore_language=True,
            )


class UploadStringLengthMonolingualTest(ImportBaseTest):
    """Text from a monolingual translation file is validated as well."""

    def create_component(self) -> Component:
        return self.create_po_mono()

    def test_replace_rejects_translation_file_metadata(self) -> None:
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        translation = self.get_translation()
        original = Path(cast("str", translation.get_filename())).read_text(
            encoding="utf-8"
        )
        for name, prefix in (
            ("note", f"#. {oversized}\n"),
            ("previous", f'#, fuzzy\n#| msgid "{oversized}"\n'),
        ):
            with self.subTest(name):
                # The previous source is used only for translated strings
                content = original.replace(
                    'msgid "thanks"\nmsgstr ""',
                    f'{prefix}msgid "thanks"\nmsgstr "Díky"',
                )
                self.assertNotEqual(content, original)
                with self.assertRaisesMessage(
                    FileParseError, "string that is too long"
                ):
                    translation.handle_upload(
                        self.get_request(),
                        NamedBytesIO("upload.po", content.encode()),
                        "replace-translated",
                        method="replace",
                        ignore_language=True,
                    )
                self.assertEqual(translation.unit_set.get(context="thanks").target, "")


class LanguageUploadValidationTest(ImportBaseTest):
    def mismatched_file(self) -> SimpleUploadedFile:
        return SimpleUploadedFile(
            "test.po",
            Path(TEST_PO).read_bytes().replace(b"Language: cs", b"Language: de"),
        )

    def test_mismatch_does_not_change_translation(self) -> None:
        translation = self.get_translation()
        path = translation.get_filename()
        assert path is not None
        filename = Path(path)
        content = filename.read_bytes()
        targets = list(translation.unit_set.order_by("pk").values_list("pk", "target"))
        changes = translation.change_set.count()
        for method in ("translate", "approve", "fuzzy", "suggest", "add", "replace"):
            with (
                self.subTest(method=method),
                patch.object(translation, "commit_pending") as commit,
                patch.object(
                    translation.component, "commit_pending"
                ) as component_commit,
                self.assertRaises(LanguageMismatchError),
            ):
                translation.handle_upload(
                    self.get_request(),
                    NamedBytesIO("test.po", self.mismatched_file().read()),
                    "",
                    method=method,
                )
            commit.assert_not_called()
            component_commit.assert_not_called()
            self.assertEqual(filename.read_bytes(), content)
            self.assertEqual(
                list(translation.unit_set.order_by("pk").values_list("pk", "target")),
                targets,
            )
            self.assertEqual(translation.change_set.count(), changes)

    def test_ui_mismatch_and_override(self) -> None:
        for ignore_language in (False, True):
            with self.subTest(ignore_language=ignore_language):
                response = self.client.post(
                    reverse("upload", kwargs=self.kw_translation),
                    {
                        "file": self.mismatched_file(),
                        "method": "translate",
                        "author_name": self.user.full_name,
                        "author_email": self.user.email,
                        "ignore_language": ignore_language,
                    },
                    follow=True,
                )
                messages = list(response.context["messages"])
                if ignore_language:
                    self.assertNotEqual(messages[0].level, ERROR)
                    self.assertEqual(self.get_unit().target, TRANSLATION_PO)
                else:
                    self.assertEqual(messages[0].level, ERROR)
                    self.assertIn("uploaded file language (de)", messages[0].message)
                    self.assertIn("Ignore language mismatch", messages[0].message)

    def test_language_codes(self) -> None:
        translation = self.get_translation()
        for code in ("cs", "CS", "cs-CZ", "ces", "cs_XX", "", "unknown", "de-invalid!"):
            with self.subTest(code=code):
                store = PoFormat(
                    NamedBytesIO(
                        "test.po", f'msgid ""\nmsgstr "Language: {code}\\n"\n'.encode()
                    )
                )
                translation.validate_upload_language(store)

        for expected, actual in (
            ("pt_BR", "pt-PT"),
            ("zh_Hans", "zh-Hant"),
            ("sr_Latn", "sr@cyrillic"),
            ("he", "iw"),
        ):
            with self.subTest(expected=expected, actual=actual):
                translation.language = Language.objects.get(code=expected)
                store = PoFormat(
                    NamedBytesIO(
                        "test.po",
                        f'msgid ""\nmsgstr "Language: {actual}\\n"\n'.encode(),
                    )
                )
                translation.validate_upload_language(store)

    def test_no_declared_language_skips_cache(self) -> None:
        store = PoFormat(NamedBytesIO("test.po", b'msgid ""\nmsgstr ""\n'))

        with patch.object(Language.objects, "build_fuzzy_get_cache") as build_cache:
            self.get_translation().validate_upload_language(store)

        build_cache.assert_not_called()

    def test_xliff_language_mismatch(self) -> None:
        content = b'<xliff version="1.2"><file source-language="en" target-language="de"><body><trans-unit id="hello"><source>Hello, world!\n</source><target>Hallo Welt!\n</target></trans-unit></body></file></xliff>'
        with self.assertRaises(LanguageMismatchError):
            self.get_translation().handle_upload(
                self.get_request(), NamedBytesIO("test.xlf", content), ""
            )

    def test_xliff_language_declarations_limit(self) -> None:
        files = b"".join(
            f'<file target-language="x-{index}"><body/></file>'.encode()
            for index in range(101)
        )
        store = XliffFormat(
            NamedBytesIO("test.xlf", b'<xliff version="1.2">' + files + b"</xliff>")
        )

        with self.assertRaisesMessage(
            FileParseError, "contains too many language declarations"
        ):
            self.get_translation().validate_upload_language(store)

    def test_override_keeps_parse_validation(self) -> None:
        with self.assertRaises(FileParseError):
            self.get_translation().handle_upload(
                self.get_request(),
                NamedBytesIO("test.po", b"not a PO file"),
                "",
                method="replace",
                ignore_language=True,
            )

    def test_override_replace(self) -> None:
        translation = self.get_translation()
        result = translation.handle_upload(
            self.get_request(),
            NamedBytesIO("test.po", self.mismatched_file().read()),
            "",
            method="replace",
            ignore_language=True,
        )
        self.assertGreater(result[2], 0)
        self.assertEqual(self.get_unit().target, TRANSLATION_PO)

    def test_override_suggest(self) -> None:
        translation = self.get_translation()
        result = translation.handle_upload(
            self.get_request(),
            NamedBytesIO("test.po", self.mismatched_file().read()),
            "",
            method="suggest",
            ignore_language=True,
        )
        self.assertEqual(result[2], 1)
        self.assertEqual(self.get_unit().suggestion_set.get().target, TRANSLATION_PO)

    def test_project_language_alias(self) -> None:
        translation = self.get_translation()
        translation.component.project.language_aliases = "de:cs"
        translation.component.project.__dict__.pop("language_aliases_dict", None)
        store = PoFormat(NamedBytesIO("test.po", self.mismatched_file().read()))
        translation.validate_upload_language(store)

    def test_override_keeps_plural_validation(self) -> None:
        with self.assertRaises(PluralFormsMismatchError):
            self.get_translation().handle_upload(
                self.get_request(),
                NamedBytesIO("test.po", Path(TEST_BADPLURALS).read_bytes()),
                "",
                ignore_language=True,
            )

    def test_source_language(self) -> None:
        source = self.component.source_translation
        content = b'<xliff version="1.2"><file source-language="de" target-language="en"><body/></file></xliff>'
        store = XliffFormat(NamedBytesIO("test.xlf", content))
        with self.assertRaises(LanguageMismatchError):
            source.validate_upload_language(store, source=True)
        # A foreign target language does not make a source upload invalid.
        store = XliffFormat(
            NamedBytesIO(
                "test.xlf",
                content.replace(
                    b'source-language="de" target-language="en"',
                    b'source-language="en" target-language="de"',
                ),
            )
        )
        source.validate_upload_language(store, source=True)


class PluralMetadataUploadValidationTest(ImportBaseTest):
    @staticmethod
    def get_csv_id_hash(id_hash: int) -> str:
        return format_csv_id_hash(id_hash)

    @staticmethod
    def get_csv_content(rows: list[dict[str, str]]) -> bytes:
        output = StringIO()
        fieldnames = [
            "source",
            "target",
            "id_hash",
            "source_plural_form",
            "target_plural_form",
        ]
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        return output.getvalue().encode()

    @classmethod
    def get_csv_store(cls, rows: list[dict[str, str]]) -> CSVFormat:
        return CSVFormat(NamedBytesIO("plural.csv", cls.get_csv_content(rows)))

    def test_merge_plural_metadata_out_of_range_is_not_partially_applied(
        self,
    ) -> None:
        translation = self.get_translation()
        request = self.get_request()
        hello_unit = self.get_unit()
        plural_unit = self.get_unit("Orangutan has %d banana.\n")
        original_hello_target = hello_unit.target
        original_plural_target = plural_unit.target
        source_plurals = plural_unit.get_source_plurals()

        store = self.get_csv_store(
            [
                {
                    "source": hello_unit.source,
                    "target": "This should not be imported.\n",
                    "id_hash": str(hello_unit.id_hash),
                    "source_plural_form": "",
                    "target_plural_form": "",
                },
                *(
                    {
                        "source": source_plurals[min(form, len(source_plurals) - 1)],
                        "target": f"Plural form {form}.\n",
                        "id_hash": self.get_csv_id_hash(plural_unit.id_hash),
                        "source_plural_form": str(min(form, len(source_plurals) - 1)),
                        "target_plural_form": str(form),
                    }
                    for form in range(translation.plural.number + 1)
                ),
            ]
        )

        with self.assertRaisesMessage(
            FileParseError,
            f"Plural form {translation.plural.number} in the uploaded file is out of range.",
        ):
            translation.merge_translations(
                request, self.user, store, "", "translate", ""
            )

        hello_unit.refresh_from_db()
        plural_unit.refresh_from_db()
        self.assertEqual(hello_unit.target, original_hello_target)
        self.assertEqual(plural_unit.target, original_plural_target)

    def test_merge_incomplete_plural_metadata_is_not_partially_applied(self) -> None:
        translation = self.get_translation()
        request = self.get_request()
        hello_unit = self.get_unit()
        plural_unit = self.get_unit("Orangutan has %d banana.\n")
        original_hello_target = hello_unit.target
        original_plural_target = plural_unit.target
        self.assertGreater(translation.plural.number, 1)
        missing_form = translation.plural.number - 1
        source_plurals = plural_unit.get_source_plurals()
        plural_rows = [
            {
                "source": source_plurals[min(form, len(source_plurals) - 1)],
                "target": f"Incomplete plural form {form}.\n",
                "id_hash": self.get_csv_id_hash(plural_unit.id_hash),
                "source_plural_form": str(min(form, len(source_plurals) - 1)),
                "target_plural_form": str(form),
            }
            for form in range(missing_form)
        ]
        store = self.get_csv_store(
            [
                {
                    "source": hello_unit.source,
                    "target": "This should not be imported.\n",
                    "id_hash": str(hello_unit.id_hash),
                    "source_plural_form": "",
                    "target_plural_form": "",
                },
                *plural_rows,
            ]
        )

        with self.assertRaisesMessage(
            FileParseError,
            f"Plural form {missing_form} in the uploaded file is missing.",
        ):
            translation.merge_translations(
                request, self.user, store, "", "translate", ""
            )

        hello_unit.refresh_from_db()
        plural_unit.refresh_from_db()
        self.assertEqual(hello_unit.target, original_hello_target)
        self.assertEqual(plural_unit.target, original_plural_target)

    def test_merge_malformed_id_hash_is_not_partially_applied(self) -> None:
        translation = self.get_translation()
        request = self.get_request()
        hello_unit = self.get_unit()
        plural_unit = self.get_unit("Orangutan has %d banana.\n")
        original_target = hello_unit.target

        store = self.get_csv_store(
            [
                {
                    "source": hello_unit.source,
                    "target": "This should not be imported.\n",
                    "id_hash": str(hello_unit.id_hash),
                    "source_plural_form": "",
                    "target_plural_form": "",
                },
                {
                    "source": plural_unit.get_source_plurals()[0],
                    "target": "Invalid id hash.\n",
                    "id_hash": "invalid",
                    "source_plural_form": "0",
                    "target_plural_form": "0",
                },
            ]
        )

        with self.assertRaisesMessage(
            FileParseError, "Invalid id_hash metadata in CSV file: invalid"
        ):
            translation.merge_translations(
                request, self.user, store, "", "translate", ""
            )

        hello_unit.refresh_from_db()
        self.assertEqual(hello_unit.target, original_target)

    def test_merge_non_plural_id_hash_column_is_ignored(self) -> None:
        translation = self.get_translation()
        hello_unit = self.get_unit()
        target = "Imported despite external id_hash.\n"
        store = self.get_csv_store(
            [
                {
                    "source": hello_unit.source,
                    "target": target,
                    "id_hash": "external-id",
                    "source_plural_form": "",
                    "target_plural_form": "",
                },
            ]
        )

        result = translation.merge_translations(
            self.get_request(), self.user, store, "replace-translated", "translate", ""
        )

        self.assertEqual(result, (0, 0, 1, 1))
        hello_unit.refresh_from_db()
        self.assertEqual(hello_unit.target, target)

    def test_upload_plural_metadata_without_id_hash_is_rejected(self) -> None:
        translation = self.get_translation()
        translation.plural = Plural.objects.create(
            language=translation.language, number=1, formula="0"
        )
        translation.save(update_fields=["plural"])

        plural_unit = self.get_unit("Orangutan has %d banana.\n")
        original_target = plural_unit.target

        with self.assertRaisesMessage(
            FileParseError, "Plural form metadata in CSV file requires id_hash."
        ):
            translation.handle_upload(
                self.get_request(),
                NamedBytesIO(
                    "plural.csv",
                    self.get_csv_content(
                        [
                            {
                                "source": plural_unit.get_source_plurals()[1],
                                "target": "Imported one plural form.\n",
                                "id_hash": "",
                                "source_plural_form": "1",
                                "target_plural_form": "0",
                            },
                        ]
                    ),
                ),
                "replace-translated",
                method="translate",
            )

        plural_unit.refresh_from_db()
        self.assertEqual(plural_unit.target, original_target)

    def test_add_plural_metadata_with_id_hash_sparse_source_form_skips_existing(
        self,
    ) -> None:
        translation = self.get_translation()
        translation.plural = Plural.objects.create(
            language=translation.language, number=1, formula="0"
        )
        translation.save(update_fields=["plural"])
        plural_unit = self.get_unit("Orangutan has %d banana.\n")
        translation.add_unit(
            self.get_request(),
            plural_unit.context,
            [
                "Ambiguous singular source.\n",
                plural_unit.get_source_plurals()[1],
            ],
            ["Ambiguous one plural form.\n"],
        )
        initial_count = translation.unit_set.count()

        result = translation.handle_upload(
            self.get_request(),
            NamedBytesIO(
                "plural.csv",
                self.get_csv_content(
                    [
                        {
                            "source": plural_unit.get_source_plurals()[1],
                            "target": "Existing one plural form.\n",
                            "id_hash": self.get_csv_id_hash(plural_unit.id_hash),
                            "source_plural_form": "1",
                            "target_plural_form": "0",
                        },
                    ]
                ),
            ),
            "",
            method="add",
        )

        self.assertEqual(result, (0, 1, 0, 1))
        self.assertEqual(translation.unit_set.count(), initial_count)


class BOMImportTest(ImportTest):
    test_file = TEST_PO_BOM


class XliffImportTest(ImportTest):
    test_file = TEST_XLIFF


class ApprovedUploadAttributionTest(ImportBaseTest):
    def test_reviewed_replacement(self) -> None:
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        peer = self.create_po(project=self.project, name="reviewed-peer")
        other = self.create_po(project=self.project, name="unreviewed-peer")
        unit = self.get_unit()
        peer_unit = self.get_unit(
            translation=peer.translation_set.get(language_code="cs")
        )
        other_unit = self.get_unit(
            translation=other.translation_set.get(language_code="cs")
        )
        for item in (unit, peer_unit):
            item.translate(
                self.user, "Previously approved", STATE_APPROVED, propagate=False
            )

        uploader = self.anotheruser
        editors = Group.objects.create(
            name="Upload editors", language_selection=SELECTION_ALL
        )
        editors.roles.add(Role.objects.get(name="Translate"))
        editors.projects.add(self.project)
        reviewers = Group.objects.create(
            name="Upload reviewers", language_selection=SELECTION_ALL
        )
        reviewers.roles.add(Role.objects.get(name="Review strings"))
        reviewers.components.add(self.component, peer)
        uploader.groups.add(editors, reviewers)
        uploader.clear_permissions_cache()
        self.assertFalse(uploader.has_perm("unit.review", other_unit))

        with open(TEST_PO, "rb") as handle:
            unit.translation.handle_upload(
                self.get_request(uploader),
                handle,
                "replace-approved",
                method="approve",
                author=self.user,
            )

        for item, action, reviewer in (
            (unit, ActionEvents.UPLOAD, uploader),
            (peer_unit, ActionEvents.PROPAGATED_EDIT, uploader),
            (other_unit, ActionEvents.PROPAGATED_EDIT, None),
        ):
            with self.subTest(component=item.translation.component):
                item.refresh_from_db()
                self.assertEqual(item.target, TRANSLATION_PO)
                self.assertEqual(
                    item.state, STATE_APPROVED if reviewer else STATE_TRANSLATED
                )
                change = item.change_set.filter(action=action).latest("pk")
                self.assertEqual(
                    change.details.get("explicit_approval", False), reviewer is not None
                )
                self.assertEqual(
                    get_editor_contributors(item, self.user), (self.user, reviewer)
                )

        # Older approved-to-approved uploads did not record review intent.
        upload = unit.change_set.filter(action=ActionEvents.UPLOAD).latest("pk")
        del upload.details["explicit_approval"]
        upload.save(update_fields=["details"])
        self.assertEqual(get_editor_contributors(unit, self.user), (self.user, None))


class ImportFuzzyTest(ImportBaseTest):
    """Testing of fuzzy file imports."""

    test_file = TEST_FUZZY_PO

    def test_import_normal(self) -> None:
        """Test importing normally."""
        response = self.do_import(fuzzy="")
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

    def test_import_process(self) -> None:
        """Test importing including fuzzy strings."""
        response = self.do_import(fuzzy="process")
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 1)
        self.assertEqual(translation.stats.all, 4)

    def test_import_approve(self) -> None:
        """Test importing ignoring fuzzy flag."""
        response = self.do_import(fuzzy="approve")
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

    def test_approve_upload_preserves_fuzzy_result(self) -> None:
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        response = self.do_import(method="approve", fuzzy="process")
        self.assertRedirects(response, self.translation_url)
        unit = self.get_unit(source="Thank you for using Weblate.")
        self.assertTrue(unit.fuzzy)
        change = unit.change_set.filter(action=ActionEvents.UPLOAD).latest("pk")
        self.assertNotIn("explicit_approval", change.details)
        self.assertEqual(get_editor_contributors(unit, self.user), (self.user, None))

    def test_import_review(self) -> None:
        """Test importing as approved."""
        self.project.translation_review = True
        self.project.save()
        response = self.do_import(method="approve", fuzzy="approve")
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.approved, 1)
        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)


class ImportMoTest(ImportTest):
    """Testing of mo file imports."""

    test_file = TEST_MO


class ImportMoPoTest(ImportTest):
    """Testing of mo file imports."""

    test_file = TEST_MO

    def create_component(self) -> Component:
        return self.create_po()


class ImportJoomlaTest(ImportTest):
    has_plurals = False

    def create_component(self) -> Component:
        return self.create_joomla()


class ImportCSVTest(ImportTest):
    has_plurals = False

    def create_component(self) -> Component:
        return self.create_csv_mono()

    def test_import_source(self) -> None:
        with open(TEST_CSV, "rb") as handle:
            response = self.client.post(
                reverse(
                    "upload",
                    kwargs={"path": self.component.source_translation.get_url_path()},
                ),
                {
                    "file": handle,
                    "method": "replace",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
                follow=True,
            )
        self.assertRedirects(
            response, self.component.source_translation.get_absolute_url()
        )
        messages = list(response.context["messages"])
        self.assertIn("Processed 1 string from the uploaded files", messages[0].message)


class ImportJSONTest(ImportTest):
    has_plurals = False

    def create_component(self) -> Component:
        return self.create_json()


class ImportJSONMonoTest(ImportTest):
    has_plurals = False

    def create_component(self) -> Component:
        return self.create_json_mono()


class ImportPHPMonoTest(ImportTest):
    has_plurals = False

    def create_component(self) -> Component:
        return self.create_php_mono()


class StringsImportTest(ImportTest):
    has_plurals = False

    def create_component(self) -> Component:
        return self.create_iphone()


class RubyPluralImportText(ImportBaseTest):
    test_file = TEST_RUBY

    def create_component(self) -> Component:
        return self.create_ruby_yaml()

    def test_import_plural(self) -> None:
        """Test importing normally."""
        response = self.do_import()
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

        # Verify unit
        unit = self.get_unit("Orangutan has %d banana.\n")
        self.assertEqual(
            unit.get_target_plurals(),
            [
                "Orangutan má %d banán.\n",
                "Orangutan má %d banány.\n",
                "Orangutan má %d banánů.\n",
            ],
        )

    def test_import_pt_br(self) -> None:
        language = Language.objects.get(code="pt_BR")
        with self.captureOnCommitCallbacks(execute=True):
            translation = self.component.add_new_language(language, None)
        assert translation is not None
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("upload", kwargs={"path": translation.get_url_path()}),
                {
                    "file": BytesIO(
                        r"""
pt_br:
  weblate:
    orangutan:
      one: "Orangutan má %d banán.\n"
      many: "Orangutan má %d banány.\n"
      other: "Orangutan má %d banánů.\n"
""".encode()
                    ),
                    "method": "translate",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
                follow=True,
            )
        self.assertRedirects(response, translation.get_absolute_url())

        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

        # Verify unit
        unit = self.get_unit("Orangutan has %d banana.\n", "pt_BR")
        self.assertEqual(
            unit.get_target_plurals(),
            [
                "Orangutan má %d banán.\n",
                "Orangutan má %d banány.\n",
                "Orangutan má %d banánů.\n",
            ],
        )


class AndroidImportTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_android()

    def test_import(self) -> None:
        with open(TEST_ANDROID, "rb") as handle:
            self.client.post(
                reverse("upload", kwargs=self.kw_translation),
                {
                    "file": handle,
                    "method": "translate",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
            )
        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 2)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)

    def test_replace(self) -> None:
        translation = self.get_translation()
        self.assertFalse(
            translation.change_set.filter(action=ActionEvents.REPLACE_UPLOAD).exists()
        )
        self.user.is_superuser = True
        self.user.save()
        with open(TEST_ANDROID, "rb") as handle:
            response = self.client.post(
                reverse(
                    "upload",
                    kwargs={"path": self.component.source_translation.get_url_path()},
                ),
                {
                    "file": handle,
                    "method": "replace",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
                follow=True,
            )
            messages = list(response.context["messages"])
            self.assertIn("updated: 2", messages[0].message)
        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 2)
        self.assertTrue(
            translation.change_set.filter(action=ActionEvents.REPLACE_UPLOAD).exists()
        )

    def test_readonly_upload_download(self) -> None:
        """Test upload and download with a file containing a non-translatable string."""
        project = self.component.project
        component = self.create_android(name="Component", project=project)
        self.user.is_superuser = True
        self.user.save()
        with open(TEST_ANDROID_READONLY, "rb") as handle:
            response = self.client.post(
                reverse(
                    "upload",
                    kwargs={"path": component.source_translation.get_url_path()},
                ),
                {
                    "file": handle,
                    "method": "replace",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
                follow=True,
            )
        messages = list(response.context["messages"])
        self.assertIn("updated: 3", messages[0].message)
        unit = component.source_translation.unit_set.get(context="string_two")
        self.assertEqual(unit.state, STATE_READONLY)

        response = self.client.get(
            reverse(
                "download",
                kwargs={"path": component.source_translation.get_url_path()},
            ),
            follow=True,
        )
        self.assertIn(
            'name="string_two" translatable="false"',
            response.getvalue().decode("utf-8"),
        )


class CSVImportTest(ViewTestCase):
    test_file = TEST_CSV

    def test_import(self) -> None:
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 0)
        with (
            open(self.test_file, "rb") as handle,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(
                reverse("upload", kwargs=self.kw_translation),
                {
                    "file": handle,
                    "method": "translate",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
            )
        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 1)
        self.assertEqual(translation.stats.fuzzy, 0)


class CSVQuotesImportTest(CSVImportTest):
    test_file = TEST_CSV_QUOTES


class CSVQuotesEscapedImportTest(CSVImportTest):
    test_file = TEST_CSV_QUOTES_ESCAPED


class XlsxImportTest(CSVImportTest):
    test_file = TEST_XLSX


class ExportTest(ViewTestCase):
    """Testing of file export."""

    source = "Hello, world!\n"
    target = "Nazdar svete!\n"
    test_match_1: str | bytes = "Weblate Hello World 2016"
    test_match_2: str | bytes = "Nazdar svete!"
    test_header = 'attachment; filename="test-test-cs.po"'
    test_source = "Orangutan has %d banana"
    test_source_plural = "Orangutan has %d bananas"

    def create_component(self) -> Component:
        # Needs to create PO file to have language pack option
        return self.create_po()

    def setUp(self) -> None:
        super().setUp()
        # Add some content so that .mo files is non empty
        self.edit_unit(self.source, self.target)

    def assert_response_contains(self, response, *matches) -> None:
        """
        Assert that response contains matches.

        Replacement of assertContains to work on streamed responses.
        """
        self.assertEqual(
            response.status_code,
            200,
            f"Couldn't retrieve content: Response code was {response.status_code}",
        )

        if response.streaming:
            content = b"".join(response.streaming_content)
        else:
            content = response.content
        for match in matches:
            self.assertIn(
                match.encode() if isinstance(match, str) else match,
                content,
                f"Couldn't find {match!r} in response",
            )

    def test_export(self) -> None:
        response = self.client.get(reverse("download", kwargs=self.kw_translation))
        self.assert_response_contains(response, self.test_match_1, self.test_match_2)
        self.assertEqual(response["Content-Disposition"], self.test_header)

    def test_export_opens_file_with_repository_locked(self) -> None:
        translation = self.get_translation()
        if len(translation.filenames) != 1:
            self.skipTest("single-file download only")
        repository = translation.component.repository
        request = RequestFactory().get(reverse("download", kwargs=self.kw_translation))
        request.user = self.user

        from weblate.utils import views  # ruff: ignore[import-outside-top-level]

        file_response = views.IncrementalFileResponse

        def check_lock(*args, **kwargs) -> FileResponse:
            self.assertTrue(repository.lock.is_read_locked)
            return file_response(*args, **kwargs)

        with (
            patch.object(views, "IncrementalFileResponse", side_effect=check_lock),
        ):
            response = download_translation_file(request, translation)

        self.assert_response_contains(response, self.test_match_1, self.test_match_2)
        response.file_to_stream.close()

    def test_export_snapshots_file_with_repository_locked(self) -> None:
        translation = self.get_translation()
        if len(translation.filenames) != 1:
            self.skipTest("single-file download only")
        filename = translation.filenames[0]
        original = Path(filename).read_bytes()
        request = RequestFactory().get(reverse("download", kwargs=self.kw_translation))
        request.user = self.user

        from weblate.utils import views  # ruff: ignore[import-outside-top-level]

        file_response = views.IncrementalFileResponse
        expected = b""
        response = None

        def rewrite_source(*args, **kwargs) -> FileResponse:
            nonlocal expected
            expected = Path(filename).read_bytes()
            Path(filename).write_bytes(b"rewritten after response construction")
            return file_response(*args, **kwargs)

        try:
            with patch.object(
                views, "IncrementalFileResponse", side_effect=rewrite_source
            ):
                response = download_translation_file(request, translation)
            self.assertEqual(b"".join(response.streaming_content), expected)
        finally:
            if response is not None:
                response.file_to_stream.close()
            Path(filename).write_bytes(original)

    def test_head_export_skips_snapshot(self) -> None:
        translation = self.get_translation()
        if len(translation.filenames) != 1:
            self.skipTest("single-file download only")
        filename = translation.filenames[0]
        request = RequestFactory().head(reverse("download", kwargs=self.kw_translation))
        request.user = self.user

        with patch("weblate.utils.views.snapshot_file_response") as snapshot:
            response = download_translation_file(request, translation)

        snapshot.assert_not_called()
        self.assertTrue(response.streaming)
        self.assertEqual(b"".join(response.streaming_content), b"")
        self.assertEqual(int(response["Content-Length"]), os.path.getsize(filename))
        self.assertEqual(response["Content-Disposition"], self.test_header)

    def test_head_export_preserves_content_negotiation(self) -> None:
        translation = self.get_translation()
        if len(translation.filenames) != 1:
            self.skipTest("single-file download only")
        url = reverse("download", kwargs=self.kw_translation)

        def streaming_response(
            filename: str, content_type: str
        ) -> StreamingHttpResponse:
            response = StreamingHttpResponse((b"content",), content_type=content_type)
            response["Content-Length"] = os.path.getsize(filename)
            return response

        with patch(
            "weblate.utils.views.snapshot_file_response",
            side_effect=streaming_response,
        ):
            for accept_encoding in ("identity", "gzip"):
                with self.subTest(accept_encoding=accept_encoding):
                    get_request = RequestFactory().get(
                        url, headers={"accept-encoding": accept_encoding}
                    )
                    head_request = RequestFactory().head(
                        url, headers={"accept-encoding": accept_encoding}
                    )
                    get_request.user = head_request.user = self.user
                    get_response = download_translation_file(get_request, translation)
                    head_response = download_translation_file(head_request, translation)

                    self.assertTrue(head_response.streaming)
                    for header in (
                        "Content-Type",
                        "Content-Disposition",
                        "Content-Encoding",
                        "Content-Length",
                        "Vary",
                    ):
                        self.assertEqual(
                            head_response.get(header), get_response.get(header), header
                        )

    def test_export_repository_lock_timeout(self) -> None:
        translation = self.get_translation()
        repository = translation.component.repository
        request = RequestFactory().get(reverse("download", kwargs=self.kw_translation))
        request.user = self.user
        error = WeblateLockTimeoutError(
            "repository locked", lock=repository.lock.lock_object
        )

        with (
            patch.object(type(repository.lock), "read", side_effect=error),
            self.assertRaises(WeblateLockTimeoutError),
        ):
            download_translation_file(request, translation)

        with patch(
            "weblate.trans.views.files.download_translation_file", side_effect=error
        ):
            response = self.client.get(reverse("download", kwargs=self.kw_translation))

        self.assertEqual(response.status_code, 423)
        self.assertIn(b"Could not obtain the repository lock", response.content)

    def export_format(self, fmt, **extra):
        extra["format"] = fmt
        return self.client.get(reverse("download", kwargs=self.kw_translation), extra)

    def test_export_po(self) -> None:
        response = self.export_format("po")
        self.assert_response_contains(
            response,
            self.test_source,
            self.test_source_plural,
            "/projects/test/test/cs/",
        )

    def test_export_po_todo(self) -> None:
        response = self.export_format("po", q="state:<translated")
        self.assert_response_contains(
            response,
            self.test_source,
            self.test_source_plural,
            "/projects/test/test/cs/",
        )

    def test_export_tmx(self) -> None:
        response = self.export_format("tmx")
        self.assert_response_contains(response, self.test_source)

    def test_export_xliff(self) -> None:
        response = self.export_format("xliff")
        self.assert_response_contains(
            response, self.test_source, self.test_source_plural
        )

    def test_export_xliff11(self) -> None:
        response = self.export_format("xliff11")
        self.assert_response_contains(
            response, "urn:oasis:names:tc:xliff:document:1.1", self.test_source
        )

    def test_export_xlsx(self) -> None:
        response = self.export_format("xlsx")
        self.assert_excel(response)
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="test-test-cs.xlsx"'
        )

    def test_export_xlsx_empty(self) -> None:
        response = self.export_format("xlsx", q="check:inconsistent")
        self.assert_excel(response)
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="test-test-cs.xlsx"'
        )

    def test_export_invalid(self) -> None:
        response = self.export_format("invalid")
        self.assertEqual(response.status_code, 302)


class ExportMultifileTest(ExportTest):
    source = "Weblate - continuous localization"
    target = "Weblate - průběžná lokalizace"
    test_match_1 = b"PK\001\002"
    test_match_2 = b"PK\005\006"
    test_header = 'attachment; filename="test-test-cs.zip"'
    test_source = "https://www.youtube.com/watch?v=IVlXt6QdgdA"
    test_source_plural = "https://www.youtube.com/watch?v=IVlXt6QdgdA"

    def create_component(self) -> Component:
        return self.create_appstore()


class FormTest(SimpleTestCase):
    def test_remove(self) -> None:
        form = SimpleUploadForm()
        form.remove_translation_choice("suggest")
        self.assertEqual(
            [x[0] for x in form.fields["method"].choices],
            ["translate", "approve", "fuzzy", "replace", "source", "add"],
        )


class LinkedSourceUploadOriginTest(ImportBaseTest):
    test_file = TEST_POT_CHARSET
    upload_method = "source"

    def assert_linked_upload_origin(self, scope: str) -> None:
        linked = self.create_link_existing(
            file_format=self.component.file_format,
            filemask=self.component.filemask,
            template=self.component.template,
        )
        previous_changes = set(linked.change_set.values_list("pk", flat=True))
        content = (
            Path(self.test_file).read_bytes()
            + b'\nmsgid "Linked upload origin"\nmsgstr ""\n'
        )
        with self.captureOnCommitCallbacks(execute=True):
            with change_origin_context({"scope": scope}):
                self.component.source_translation.handle_upload(
                    self.get_request(),
                    NamedBytesIO(self.test_file, content),
                    "",
                    method=self.upload_method,
                )
            self.assertEqual(get_change_origin(), {"scope": "system"})
        changes = linked.change_set.exclude(pk__in=previous_changes)
        self.assertTrue(changes.filter(unit__isnull=False).exists())
        for change in changes:
            self.assertEqual(change.details["change_origin"], {"scope": scope})

    def test_upload_ui_origin(self) -> None:
        self.assert_linked_upload_origin("ui")

    def test_upload_api_origin(self) -> None:
        self.assert_linked_upload_origin("api")


class LinkedReplacementUploadOriginTest(LinkedSourceUploadOriginTest):
    upload_method = "replace"

    def create_component(self) -> Component:
        return self.create_po_mono()


class ImportReplaceTest(ImportBaseTest):
    """Testing of file imports."""

    test_file = TEST_BADPLURALS

    def test_import(self) -> None:
        """Test importing normally."""
        response = self.do_import(method="replace")
        self.assertRedirects(response, self.translation_url)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 2)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 2)

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, TRANSLATION_PO)

    def test_import_wrong(self) -> None:
        """Test importing normally."""
        response = self.do_import(method="replace", test_file=TEST_TBX, follow=True)
        self.assertRedirects(response, self.translation_url)
        self.assertContains(response, "Could not parse uploaded file")

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)


class ImportSourceTest(ImportBaseTest):
    """Testing of source strings update imports."""

    test_file = TEST_POT_CHARSET
    expected = "Processed 3 strings from the uploaded files"
    expected_count = 3
    expected_uploads = 1

    def setUp(self) -> None:
        super().setUp()
        self.translation = self.component.source_translation

    def test_import(self) -> None:
        """Test importing normally."""
        translation = self.get_translation()
        self.assertFalse(
            translation.change_set.filter(action=ActionEvents.SOURCE_UPLOAD).exists()
        )

        response = self.do_import(method="source", follow=True)
        self.assertRedirects(response, self.translation.get_absolute_url())
        messages = list(response.context["messages"])
        self.assertIn(self.expected, messages[0].message)

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, self.expected_count)

        # Verify unit
        unit = self.get_unit()
        self.assertEqual(unit.target, "")

        self.assertEqual(
            translation.change_set.filter(action=ActionEvents.SOURCE_UPLOAD).count(),
            self.expected_uploads,
        )

    def test_import_removes_obsolete(self) -> None:
        self.component.file_format_params = {
            **self.component.file_format_params,
            "po_remove_obsolete": True,
        }
        self.component.save(update_fields=["file_format_params"])
        translation = self.component.translation_set.get(language__code="cs")
        translation_file = get_optional_path(translation.get_filename())
        translation_file.write_text(
            translation_file.read_text(encoding="utf-8").replace(
                'msgid "Thank you for using Weblate."\nmsgstr ""',
                'msgid "Thank you for using Weblate."\nmsgstr "Dekuji"',
            ),
            encoding="utf-8",
        )
        content = Path(TEST_POT).read_text(encoding="utf-8")
        for line in ("14", "15"):
            content = content.replace(
                f"\n#: main.c:{line}\n"
                'msgid "Thank you for using Weblate."\n'
                'msgstr ""\n',
                "\n",
            )
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".pot", delete=False
        ) as handle:
            handle.write(content)
            test_file = handle.name

        try:
            response = self.do_import(method="source", test_file=test_file, follow=True)
        finally:
            os.unlink(test_file)

        self.assertRedirects(response, self.translation.get_absolute_url())
        self.assertNotIn(
            "#~ msgid",
            get_optional_path(translation.get_filename()).read_text(encoding="utf-8"),
        )


class ImportSourceCountTest(ImportBaseTest):
    test_file = TEST_POT_CHARSET

    def test_source_upload_cannot_remove_approved_string(self) -> None:
        self.project.source_review = True
        self.project.save(update_fields=["source_review"])
        source = self.component.source_translation
        unit = self.get_unit().source_unit
        source.unit_set.filter(pk=unit.pk).update(state=STATE_APPROVED)
        self.assertFalse(self.anotheruser.has_perm("unit.review", source))
        content = (
            Path(self.test_file)
            .read_bytes()
            .replace(b"Hello, world!", b"Changed source")
        )
        with self.assertRaisesMessage(FileParseError, "Only reviewers"):
            source.handle_source(
                self.get_request(self.anotheruser),
                self.user,
                NamedBytesIO("update.pot", content),
            )
        unit.refresh_from_db()
        self.assertEqual(unit.state, STATE_APPROVED)
        self.assertFalse(
            source.change_set.filter(action=ActionEvents.SOURCE_UPLOAD).exists()
        )

    def test_source_upload_protects_approved_target(self) -> None:
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        unit = self.get_unit()
        unit.translate(self.user, "Approved", STATE_APPROVED, propagate=False)
        source = self.component.source_translation
        content = (
            Path(self.test_file)
            .read_bytes()
            .replace(b"Hello, world!", b"Changed source")
        )
        with self.assertRaisesMessage(FileParseError, "Only reviewers"):
            source.handle_source(
                self.get_request(self.anotheruser),
                self.user,
                NamedBytesIO("update.pot", content),
            )
        unit.refresh_from_db()
        self.assertEqual(unit.state, STATE_APPROVED)
        self.assertEqual(unit.target, "Approved\n")

    def test_source_upload_updates_translation_after_merge(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")
        filename = translation.get_filename()
        assert filename is not None
        translation_file = Path(filename)
        before = translation_file.read_bytes()
        with open(self.test_file, "rb") as handle:
            self.component.source_translation.handle_source(
                self.get_request(), self.user, handle
            )
        self.assertNotEqual(translation_file.read_bytes(), before)

    def test_failed_msgmerge_keeps_source_template(self) -> None:
        self.component.new_base = "po/hello.pot"
        self.component.save(update_fields=["new_base"])
        filename = self.component.get_new_base_filename()
        assert filename is not None
        before = Path(filename).read_bytes()

        with (
            patch.object(
                PoFormat,
                "update_bilingual",
                side_effect=UpdateError("msgmerge", "timed out"),
            ),
            self.assertRaises(UpdateError),
            open(self.test_file, "rb") as handle,
        ):
            self.component.source_translation.handle_source(
                self.get_request(), self.user, handle
            )

        self.assertEqual(Path(filename).read_bytes(), before)

    def test_failed_msgmerge_keeps_translation_file(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")
        filename = translation.get_filename()
        assert filename is not None
        translation_file = Path(filename)
        before = translation_file.read_bytes()

        def partial_merge(filename: str, _template: str, **_kwargs: object) -> None:
            Path(filename).write_bytes(b"partial merge")
            msg = "msgmerge"
            raise UpdateError(msg, "failed")

        with (
            patch.object(PoFormat, "update_bilingual", side_effect=partial_merge),
            self.assertRaises(UpdateError),
            open(self.test_file, "rb") as handle,
        ):
            self.component.source_translation.handle_source(
                self.get_request(), self.user, handle
            )

        self.assertEqual(translation_file.read_bytes(), before)

    def test_source_upload_deadline_stops_before_merge(self) -> None:
        self.component.new_base = "po/hello.pot"
        self.component.save(update_fields=["new_base"])
        filename = self.component.get_new_base_filename()
        assert filename is not None
        before = Path(filename).read_bytes()

        with (
            patch("weblate.trans.models.translation.monotonic", side_effect=[0, 301]),
            patch.object(PoFormat, "update_bilingual") as update,
            self.assertRaisesRegex(UpdateError, "timed out"),
            open(self.test_file, "rb") as handle,
        ):
            self.component.source_translation.handle_source(
                self.get_request(), self.user, handle
            )

        update.assert_not_called()
        self.assertEqual(Path(filename).read_bytes(), before)

    def assert_import_commits_only_updated_files(self) -> None:
        repository = self.component.repository
        unrelated = Path(self.component.full_path) / "unrelated.txt"
        unrelated.write_text("Unrelated change", encoding="utf-8")
        previous_revision = repository.last_revision

        with (
            open(self.test_file, "rb") as handle,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.component.source_translation.handle_upload(
                self.get_request(), handle, "", method="source"
            )

        self.assertNotEqual(repository.last_revision, previous_revision)
        self.assertTrue(repository.needs_commit([str(unrelated)]))
        for translation in self.component.translation_set.exclude(
            language=self.component.source_language
        ):
            self.assertFalse(repository.needs_commit(translation.filenames))
            self.assertEqual(translation.unit_set.count(), 3)
        self.assertEqual(self.component.source_translation.unit_set.count(), 3)

    def test_import_commits_only_updated_files(self) -> None:
        self.assert_import_commits_only_updated_files()

    def test_import_commits_new_base(self) -> None:
        self.component.new_base = "po/hello.pot"
        self.component.save(update_fields=["new_base"])

        self.assert_import_commits_only_updated_files()

        filename = self.component.get_new_base_filename()
        assert filename is not None
        self.assertFalse(self.component.repository.needs_commit([filename]))
        self.assertEqual(Path(filename).read_bytes(), Path(self.test_file).read_bytes())

    def test_import_count_before_cleanup(self) -> None:
        source = self.component.source_translation
        self.assertEqual(source.unit_set.count(), 4)

        with (
            open(self.test_file, "rb") as handle,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = source.handle_upload(
                self.get_request(), handle, "", method="source"
            )
            self.assertEqual(result, (0, 0, 3, 3))
            self.assertEqual(source.unit_set.count(), 4)
            self.assertEqual(
                source.change_set.get(action=ActionEvents.FILE_UPLOAD).details,
                {
                    "method": "source",
                    "change_origin": {"scope": "system"},
                    "not_found": 0,
                    "skipped": 0,
                    "accepted": 3,
                    "total": 3,
                },
            )

        self.assertEqual(source.unit_set.count(), 3)

    def test_import_ignore_language(self) -> None:
        source = self.component.source_translation
        with (
            open(self.test_file, "rb") as handle,
            self.captureOnCommitCallbacks(execute=True),
            patch.object(source, "validate_upload_language") as validate_language,
        ):
            result = source.handle_upload(
                self.get_request(), handle, "", method="source", ignore_language=True
            )

        self.assertEqual(result, (0, 0, 3, 3))
        validate_language.assert_not_called()
        self.assertEqual(source.unit_set.count(), 3)

    def test_import_ignore_language_keeps_parse_validation(self) -> None:
        with self.assertRaises(FileParseError):
            self.component.source_translation.handle_upload(
                self.get_request(),
                NamedBytesIO("test.pot", b"not a PO file"),
                "",
                method="source",
                ignore_language=True,
            )


class ImportAddTest(ImportBaseTest):
    """Testing of source strings update imports."""

    test_file = TEST_TBX

    def test_add_upload_holds_component_lock(self) -> None:
        translation = self.get_translation()
        request = self.get_request()
        store = object()

        def handle_add_upload(*args, **kwargs) -> tuple[int, int, int, int]:
            self.assertTrue(translation.component.lock.is_locked)
            return (0, 0, 0, 0)

        with (
            patch.object(translation, "load_uploaded_file", return_value=store),
            patch.object(
                translation, "handle_add_upload", side_effect=handle_add_upload
            ) as add_upload,
        ):
            translation.handle_upload(
                request,
                NamedBytesIO("upload.tbx", b""),
                "",
                method="add",
            )

        add_upload.assert_called_once()

    def test_import(self) -> None:
        """Test importing normally."""
        response = self.do_import(method="add", follow=True)
        self.assertRedirects(response, self.translation_url)
        messages = [message.message for message in response.context["messages"]]
        self.assertIn(
            (
                "Error in parameter method: Select a valid choice. "
                "add is not one of the available choices."
            ),
            messages,
        )

        self.component.manage_units = True
        self.component.save(update_fields=["manage_units"])
        response = self.do_import(method="add", follow=True)
        self.assertRedirects(response, self.translation_url)
        messages = [message.message for message in response.context["messages"]]
        self.assertIn(
            (
                "Processed 164 strings from the uploaded files "
                "(skipped: 0, not found: 0, updated: 164)."
            ),
            messages,
        )

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 164)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 168)

    def test_add_plural(self) -> None:
        self.component.manage_units = True
        self.component.save(update_fields=["manage_units"])
        response = self.do_import(method="add", follow=True, test_file=TEST_PO_PLURAL)
        self.assertRedirects(response, self.translation_url)
        messages = [message.message for message in response.context["messages"]]
        self.assertIn(
            (
                "Processed 1 string from the uploaded files (skipped: 1, not found: 0, updated: 0)."
            ),
            messages,
        )

        # Verify stats
        translation = self.get_translation()
        self.assertEqual(translation.stats.translated, 0)
        self.assertEqual(translation.stats.fuzzy, 0)
        self.assertEqual(translation.stats.all, 4)


class ImportAddHierarchicalTest(ImportBaseTest):
    """Keys added by an upload are validated by the file format."""

    def create_component(self) -> Component:
        return self._create_component(
            "json-nested", "json-mono/*.json", "json-mono/en.json", manage_units=True
        )

    def upload(self, content: dict) -> tuple[int, int, int, int]:
        return self.component.source_translation.handle_upload(
            self.get_request(),
            NamedBytesIO("en.json", json.dumps(content).encode()),
            "",
            method="add",
        )

    def test_add(self) -> None:
        translation = self.component.source_translation
        content = {"hello": "Skipped", "added": {"title": "Title"}, "top": "Top"}
        self.assertEqual(self.upload(content), (0, 1, 2, 3))
        added = translation.unit_set.filter(context__in=["added.title", "top"])
        self.assertEqual(added.count(), 2)
        # Sibling of a string added by the previous upload
        self.assertEqual(self.upload({"added": {"other": "Other"}})[2], 1)

    def test_add_conflicting_key(self) -> None:
        translation = self.component.source_translation
        count = translation.unit_set.count()
        for content in (
            # Child of an existing string
            {"valid": "Valid", "hello": {"title": "Title"}},
            # Parent of a string added earlier in the same upload
            {"added": {"title": "Title"}, "added.title": {"sub": "Subtitle"}},
        ):
            with (
                self.subTest(content=content),
                self.assertRaisesMessage(
                    FileParseError,
                    "This key conflicts with an existing hierarchical key.",
                ),
            ):
                self.upload(content)
            # Strings added before the conflicting one are discarded
            self.assertEqual(translation.unit_set.count(), count)

    def test_add_conflicting_added_key(self) -> None:
        translation = self.component.source_translation
        self.upload({"added": {"title": "Title"}})
        with self.assertRaisesMessage(
            FileParseError, "The uploaded file contains an invalid key added: "
        ):
            self.upload({"added": "Parent"})
        self.assertFalse(translation.unit_set.filter(context="added").exists())

    def test_add_conflicting_key_view(self) -> None:
        translation = self.component.source_translation
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("upload", kwargs={"path": translation.get_url_path()}),
                {
                    "file": SimpleUploadedFile(
                        "en.json", b'{"hello": {"title": "Title"}}'
                    ),
                    "method": "add",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
                follow=True,
            )
        self.assertIn(
            "The uploaded file contains an invalid key hello.title: "
            "This key conflicts with an existing hierarchical key.",
            [message.message for message in response.context["messages"]],
        )
        self.assertFalse(translation.unit_set.filter(context="hello.title").exists())

    @store_eager_results()
    def test_add_conflicting_key_api(self) -> None:
        translation = self.component.source_translation
        response = self.client.post(
            reverse(
                "api:translation-file",
                kwargs={
                    "component__project__slug": self.component.project.slug,
                    "component__slug": self.component.slug,
                    "language__code": translation.language.code,
                },
            ),
            {
                "file": SimpleUploadedFile("en.json", b'{"hello": {"title": "Title"}}'),
                "method": "add",
            },
        )
        self.assertEqual(response.status_code, 202)
        task = self.client.get(response.json()["task_url"])
        self.assertEqual(task.status_code, 200)
        self.assertTrue(task.json()["completed"])
        self.assertIn("invalid key hello.title", task.json()["result"]["detail"])
        self.assertFalse(translation.unit_set.filter(context="hello.title").exists())


class ImportSourceBrokenTest(ImportSourceTest):
    test_file = TEST_POT
    expected = 'Charset "CHARSET" is not a portable encoding name.'
    expected_count = 4
    expected_uploads = 0


class DownloadMultiTest(ViewTestCase):
    def test_commit_repositories_are_sorted_and_deduplicated(self) -> None:
        other = self.create_po(project=self.project, name="Other")
        linked = self.create_link_existing()
        second_link = self.create_link_existing(name="Third", slug="third")
        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/download"))
        request.user = self.user

        for fmt in (None, "zip:csv"):
            for include_owner in (False, True):
                with self.subTest(fmt=fmt, include_owner=include_owner):
                    components = [other, second_link, linked, other]
                    if include_owner:
                        components.append(self.component)
                    with patch.object(
                        Component, "commit_pending", autospec=True
                    ) as commit:
                        response = download_multi(
                            request, [], iter(components), fmt=fmt
                        )

                    assert response.file_to_stream is not None
                    self.addCleanup(response.file_to_stream.close)
                    self.assertEqual(
                        [call.args[0].pk for call in commit.call_args_list],
                        [self.component.pk, other.pk],
                    )
                    for call in commit.call_args_list:
                        self.assertEqual(call.args[1], "download")
                    self.assert_zip(response)

    def test_commit_repository_failure_is_not_retried_through_links(self) -> None:
        other = self.create_po(project=self.project, name="Other")
        project = Project.objects.create(
            name="Linked downloads", slug="linked-downloads"
        )
        linked = self.create_link_existing(project=project)
        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/download"))
        request.user = self.user
        error = WeblateLockTimeoutError(
            "repository locked", lock=self.component.repository.lock.lock_object
        )

        with (
            patch.object(
                Component, "commit_pending", autospec=True, side_effect=[error, True]
            ) as commit,
            patch("weblate.trans.views.files.report_error") as report,
        ):
            response = download_multi(request, [], [other, linked, self.component])

        assert response.file_to_stream is not None
        self.addCleanup(response.file_to_stream.close)
        self.assertEqual(
            [call.args[0].pk for call in commit.call_args_list],
            [self.component.pk, other.pk],
        )
        report.assert_called_once_with("Download commit", project=self.project)
        self.assert_zip(response)

    def test_linked_download_commits_owner_without_expanding_archive(self) -> None:
        project = Project.objects.create(
            name="Linked downloads", slug="linked-downloads"
        )
        linked = self.create_link_existing(project=project)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.user.clear_permissions_cache()

        with patch.object(Component, "commit_pending", autospec=True) as commit:
            response = self.client.get(
                reverse("download", kwargs={"path": project.get_url_path()})
            )

        self.addCleanup(list, response)
        commit.assert_called_once_with(self.component, "download", ANY)
        self.assertEqual(response.status_code, 200)
        root = data_dir("vcs")
        expected = {
            os.path.relpath(filename, root)
            for translation in linked.translation_set.all()
            for filename in translation.filenames
        }
        self.assertTrue(expected)
        with ZipFile(BytesIO(b"".join(response))) as archive:
            self.assertEqual(set(archive.namelist()), expected)

    def test_commit_repository_loading_has_constant_query_count(self) -> None:
        project = Project.objects.create(
            name="Linked downloads", slug="linked-downloads"
        )
        linked = self.create_link_existing(project=project)
        second_link = self.create_link_existing(name="Third", slug="third")

        for components in ([linked], [self.component, linked, second_link]):
            with self.subTest(components=[component.pk for component in components]):
                translations = Translation.objects.filter(component__in=components)
                with self.assertNumQueries(1):
                    repositories = _get_download_commit_repositories(
                        get_download_components(translations)
                    )
                    projects = [repository.project for repository in repositories]

                self.assertEqual(repositories, [self.component])
                self.assertEqual(projects, [self.project])

    def grant_language_download(self, *, membership_limit: bool = False) -> Group:
        self.user.groups.clear()
        group = Group.objects.create(
            name="Scoped component downloads",
            language_selection=SELECTION_ALL if membership_limit else SELECTION_MANUAL,
        )
        group.projects.add(self.project)
        language = Language.objects.get(code="cs")
        if not membership_limit:
            group.languages.add(language)
        role = Role.objects.create(name="Scoped download role")
        role.permissions.add(
            *Permission.objects.filter(
                codename__in={"translation.download", "contribution.view_author"}
            )
        )
        group.roles.add(role)
        self.user.groups.add(group)
        if membership_limit:
            TeamMembership.objects.get(user=self.user, group=group).limit_languages.add(
                language
            )
        self.user.clear_permissions_cache()
        return group

    def assert_scoped_component_archive(self, fmt: str) -> None:
        response = self.client.get(
            reverse("download", kwargs=self.kw_component), {"format": fmt}
        )
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(b"".join(response))) as archive:
            names = archive.namelist()
        suffix = ".csv" if fmt == "zip:csv" else ".po"
        self.assertTrue(any(name.endswith(f"cs{suffix}") for name in names))
        self.assertFalse(any(name.endswith(f"de{suffix}") for name in names))

    def test_component_download_team_language_scope(self) -> None:
        group = self.grant_language_download()

        self.assertTrue(self.user.has_perm("translation.download", self.component))
        response = self.client.get(
            reverse("download", kwargs={"path": (*self.kw_component["path"], "de")})
        )
        self.assertEqual(response.status_code, 403)
        for fmt in ("zip", "zip:csv"):
            with self.subTest(fmt=fmt):
                self.assert_scoped_component_archive(fmt)

        group.languages.clear()
        self.user.clear_permissions_cache()
        response = self.client.get(reverse("download", kwargs=self.kw_component))
        self.assertEqual(response.status_code, 403)

    def test_component_download_membership_language_scope(self) -> None:
        group = self.grant_language_download(membership_limit=True)

        self.assertFalse(self.user.has_perm("translation.download", self.component))
        self.assert_scoped_component_archive("zip")

        unavailable = Language.objects.get(code="ja")
        self.assertFalse(
            self.component.translation_set.filter(language=unavailable).exists()
        )
        membership = TeamMembership.objects.get(user=self.user, group=group)
        membership.limit_languages.set([unavailable])
        self.user.clear_permissions_cache()
        response = self.client.get(reverse("download", kwargs=self.kw_component))
        self.assertEqual(response.status_code, 403)

    def test_component(self) -> None:
        response = self.client.get(reverse("download", kwargs=self.kw_component))
        self.assert_zip(response, "test/test/po/cs.po")

    def test_component_holds_repository_lock_while_archiving(self) -> None:
        translation = self.get_translation()
        repository = translation.component.repository
        translation.component.new_base = translation.filename
        translation_path = translation.get_filename()
        realpath = os.path.realpath
        permission_resolutions = []

        def check_resolution(path: str, *args, **kwargs) -> str:
            if path == translation_path:
                self.assertTrue(repository.lock.is_read_locked)
                permission_resolutions.append(path)
            return realpath(path, *args, **kwargs)

        def check_lock(*args, **kwargs) -> None:
            self.assertTrue(repository.lock.is_read_locked)
            return write_zip_files(*args, **kwargs)

        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/download"))
        request.user = self.user
        with (
            patch(
                "weblate.trans.views.files.os.path.realpath",
                side_effect=check_resolution,
            ),
            patch("weblate.trans.views.files.write_zip_files", side_effect=check_lock),
        ):
            response = download_multi(
                request,
                [translation],
                [translation.component],
            )

        self.assertGreaterEqual(len(permission_resolutions), 2)
        assert response.file_to_stream is not None
        self.addCleanup(response.file_to_stream.close)
        self.assertTrue(response.streaming)
        self.assertFalse(repository.lock.is_read_locked)
        self.assert_zip(response, "test/test/po/cs.po")

    def test_component_repository_lock_timeout(self) -> None:
        translation = self.get_translation()
        repository = translation.component.repository
        error = WeblateLockTimeoutError(
            "repository locked", lock=repository.lock.lock_object
        )

        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/download"))
        request.user = self.user
        with (
            patch(
                "weblate.trans.views.files._write_repository_download_files",
                side_effect=error,
            ),
            self.assertRaises(WeblateLockTimeoutError),
        ):
            download_multi(
                request,
                [translation],
                [translation.component],
            )

        with patch(
            "weblate.trans.views.files._write_repository_download_files",
            side_effect=error,
        ):
            response = self.client.get(reverse("download", kwargs=self.kw_component))

        self.assertEqual(response.status_code, 423)
        self.assertIn(b"Could not obtain the repository lock", response.content)

    def test_later_repository_timeout_releases_archive_and_locks(self) -> None:
        other = self.create_po(project=self.project, name="Other download repository")
        translation = self.get_translation()
        other_translation = other.translation_set.get(language__code="cs")
        repository = translation.component.repository
        other_repository = other.repository
        error = WeblateLockTimeoutError(
            "repository locked", lock=other_repository.lock.lock_object
        )
        lock_class = type(repository.lock)
        read_lock = lock_class.read

        def read(lock) -> AbstractContextManager[None]:
            if lock.name == other_repository.lock.name:
                self.assertFalse(repository.lock.is_read_locked)
                raise error
            return read_lock(lock)

        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/download"))
        request.user = self.user
        with (
            tempfile.TemporaryFile() as snapshot,
            patch("weblate.utils.views.tempfile.TemporaryFile", return_value=snapshot),
            patch.object(lock_class, "read", autospec=True, side_effect=read),
        ):
            with self.assertRaises(WeblateLockTimeoutError):
                download_multi(request, [translation, other_translation], [])

            self.assertTrue(snapshot.closed)
            self.assertFalse(repository.lock.is_read_locked)
            self.assertFalse(other_repository.lock.is_read_locked)

    def test_project(self) -> None:
        response = self.client.get(
            reverse("download", kwargs={"path": self.project.get_url_path()})
        )
        self.assert_zip(response, "test/test/po/de.po")

    def test_workspace(self) -> None:
        workspace = Workspace.objects.create(name="Download workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])

        response = self.client.get(
            reverse("download", kwargs={"path": workspace.get_url_path()})
        )

        self.assert_zip(response, "test/test/po/de.po")
        self.assertIn(f"workspace-{workspace.pk}.zip", response["Content-Disposition"])

    def test_workspace_commits_only_downloadable_components(self) -> None:
        workspace = Workspace.objects.create(name="Download workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        self.create_po(
            project=self.project,
            name="Restricted",
            restricted=True,
        )
        self.user.clear_permissions_cache()

        with (
            patch.object(
                Component, "commit_pending", autospec=True
            ) as component_commit,
            patch.object(Project, "commit_pending") as project_commit,
        ):
            response = self.client.get(
                reverse("download", kwargs={"path": workspace.get_url_path()})
            )

        self.assertEqual(response.status_code, 200)
        self.addCleanup(list, response)
        component_commit.assert_called_once_with(self.component, "download", ANY)
        commit_user = component_commit.call_args.args[2]
        self.assertEqual(commit_user.username, "weblate:commit")
        self.assertTrue(commit_user.is_bot)
        project_commit.assert_not_called()

    def test_workspace_download_check_uses_permission_scope(self) -> None:
        workspace = Workspace.objects.create(name="Download workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        self.create_po(project=self.project, name="Second")

        with patch.object(
            self.user,
            "has_perm",
            side_effect=AssertionError("Used object permission checks"),
        ) as has_perm:
            self.assertTrue(can_download_workspace(self.user, workspace))

        has_perm.assert_not_called()

    def test_workspace_ownership_does_not_bypass_project_access(self) -> None:
        workspace = Workspace.objects.create(name="Private download workspace")
        workspace.add_owner(self.user)
        self.project.workspace = workspace
        self.project.access_control = self.project.ACCESS_PRIVATE
        self.project.save(update_fields=["workspace", "access_control"])
        self.user.clear_permissions_cache()

        response = self.client.get(
            reverse("download", kwargs={"path": workspace.get_url_path()})
        )

        self.assertEqual(response.status_code, 403)

    def test_workspace_download_excludes_restricted_components(self) -> None:
        workspace = Workspace.objects.create(name="Restricted download workspace")
        workspace.add_owner(self.user)
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.user.clear_permissions_cache()

        response = self.client.get(
            reverse("download", kwargs={"path": workspace.get_url_path()})
        )

        self.assertEqual(response.status_code, 403)

    def test_project_lang(self) -> None:
        response = self.client.get(
            reverse("download", kwargs={"path": (self.project.slug, "-", "cs")})
        )
        self.assert_zip(response, "test/test/po/cs.po")

    def test_component_list(self) -> None:
        clist = ComponentList.objects.create(name="TestCL", slug="testcl")
        clist.components.add(self.component)
        response = self.client.get(
            reverse("download_component_list", kwargs={"name": "testcl"})
        )
        self.assert_zip(response, "test/test/po/cs.po")

    def test_aggregate_downloads_filter_restricted_component(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Download category", slug="download-category"
        )
        self.component.category = category
        self.component.restricted = True
        self.component.save(update_fields=["category", "restricted"])
        regular = self.create_po(
            project=self.project,
            category=category,
            name="Download regular",
            slug="download-regular",
        )
        component_list = ComponentList.objects.create(
            name="Download components", slug="download-components"
        )
        component_list.components.add(self.component, regular)

        role = Role.objects.get(name="Add suggestion")
        group = Group.objects.create(name="Restricted component suggestions")
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        self.assertFalse(self.user.has_perm("translation.download", self.component))
        regular_filename = regular.translation_set.get(
            language__code="cs"
        ).get_filename()
        assert regular_filename is not None
        regular_archive_name = os.path.relpath(regular_filename, data_dir("vcs"))
        restricted_archive_root = (
            f"{os.path.relpath(self.component.full_path, data_dir('vcs'))}/"
        )
        paths = (
            self.project.get_url_path(),
            (*self.project.get_url_path(), "-", "cs"),
            category.get_url_path(),
            (*category.get_url_path(), "-", "cs"),
        )
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(reverse("download", kwargs={"path": path}))
                self.assertEqual(response.status_code, 200)
                with ZipFile(BytesIO(b"".join(response))) as archive:
                    names = archive.namelist()
                self.assertIn(regular_archive_name, names)
                self.assertFalse(
                    any(name.startswith(restricted_archive_root) for name in names)
                )

        response = self.client.get(
            reverse(
                "download_component_list",
                kwargs={"name": component_list.slug},
            )
        )
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(b"".join(response))) as archive:
            names = archive.namelist()
        self.assertIn(regular_archive_name, names)
        self.assertFalse(
            any(name.startswith(restricted_archive_root) for name in names)
        )

    def test_empty_component_list_denied(self) -> None:
        ComponentList.objects.create(name="TestCL", slug="testcl")

        response = self.client.get(
            reverse("download_component_list", kwargs={"name": "testcl"})
        )

        self.assertEqual(response.status_code, 404)

    def test_component_csv(self) -> None:
        response = self.client.get(
            reverse("download", kwargs=self.kw_component), {"format": "zip:csv"}
        )
        self.assert_zip(response, "test-test-cs.csv")

    def test_component_plain_xliff(self) -> None:
        response = self.client.get(
            reverse("download", kwargs=self.kw_component),
            {"format": "zip:xliff11-plain"},
        )
        self.assert_zip(response, "test-test-cs.xlf")

    def test_project_mo_skips_incompatible_translations(self) -> None:
        self.create_appstore(project=self.project, name="Metadata")

        response = self.client.get(
            reverse("download", kwargs={"path": self.project.get_url_path()}),
            {"format": "zip:mo"},
        )

        with ZipFile(BytesIO(b"".join(response))) as archive:
            self.assertEqual(response.status_code, 200)
            self.assertIn("test-test-cs.mo", archive.namelist())
            self.assertEqual(
                archive.read("test-metadata-cs.mo.skipped"),
                b"File format is not compatible with this translation",
            )

    def test_component_with_exporter_disabled(self) -> None:
        # omit CSV exporter
        exporters = tuple(
            path
            for path in settings.WEBLATE_EXPORTERS
            if path != "weblate.formats.exporters.CSVExporter"
        )
        with override_settings(WEBLATE_EXPORTERS=exporters):
            response = self.client.get(self.project.get_absolute_url())
            self.assertNotContains(
                response, "Download translations as CSV in a ZIP file"
            )
            self.assertContains(response, "format=zip:xlsx")

            response = self.client.get(
                reverse("download", kwargs=self.kw_component), {"format": "zip:csv"}
            )
        self.assertEqual(response.status_code, 404)

    def test_component_xlsx(self) -> None:
        response = self.client.get(
            reverse("download", kwargs=self.kw_component), {"format": "zip:xlsx"}
        )
        content = self.assert_zip(response, "test-test-cs.xlsx")
        load_workbook(BytesIO(content))

    def test_component_skips_symlinked_template(self) -> None:
        self.component.template = "template.pot"
        self.component.save(update_fields=["template"])

        template_path = os.path.join(self.component.full_path, self.component.template)
        Path(template_path).write_bytes(Path(TEST_POT).read_bytes())

        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b"outside repository")
        self.addCleanup(os.unlink, handle.name)

        os.unlink(template_path)
        os.symlink(handle.name, template_path)

        response = self.client.get(reverse("download", kwargs=self.kw_component))
        self.assertEqual(response.status_code, 200)

        with ZipFile(BytesIO(b"".join(response)), "r") as zipfile:
            zip_names = set(zipfile.namelist())

        root = data_dir("vcs")
        translation_filename = self.get_translation().get_filename()
        assert translation_filename is not None
        translation_rel = os.path.relpath(translation_filename, root)
        template_rel = os.path.relpath(template_path, root)

        self.assertIn(translation_rel, zip_names)
        self.assertNotIn(template_rel, zip_names)


EXPECTED_CSV = """location,source,target,id,fuzzy,context,translator_comments,developer_comments\r
,"Hello, world!
",,,False,hello,,\r
,"Orangutan has %d banana.
",,,False,orangutan,,\r
,"Try Weblate at https://demo.weblate.org/!
",,,False,try,,\r
,Thank you for using Weblate.,,,False,thanks,,\r
"""

UPLOAD_CSV = """
"location","source","target","id","fuzzy","context","translator_comments","developer_comments"
"","Hello, world!
","Nazdar, světe!
","","False","hello","",""
"""


class ImportExportAddTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_json_mono()

    def test_notchanged(self) -> None:
        response = self.client.get(
            reverse("download", kwargs=self.kw_translation),
            {"format": "csv"},
        )
        self.assertEqual(response.content.decode(), EXPECTED_CSV)

        handle = NamedBytesIO("test.csv", UPLOAD_CSV.encode())
        params = {
            "file": handle,
            "method": "translate",
            "author_name": self.user.full_name,
            "author_email": self.user.email,
        }
        response = self.client.post(
            reverse("upload", kwargs=self.kw_translation),
            params,
            follow=True,
        )
        self.assertContains(response, "(skipped: 0, not found: 0, updated: 1)")

    def test_changed(self) -> None:
        self.edit_unit("Hello, world!\n", "Hi, World!\n", "en")
        response = self.client.get(
            reverse("download", kwargs=self.kw_translation),
            {"format": "csv"},
        )
        self.assertEqual(
            response.content.decode(), EXPECTED_CSV.replace("Hello, world", "Hi, World")
        )

        handle = NamedBytesIO(
            "test.csv", UPLOAD_CSV.replace("Hello, world", "Hi, World").encode()
        )
        params = {
            "file": handle,
            "method": "translate",
            "author_name": self.user.full_name,
            "author_email": self.user.email,
        }
        response = self.client.post(
            reverse("upload", kwargs=self.kw_translation),
            params,
            follow=True,
        )
        self.assertContains(response, "(skipped: 0, not found: 0, updated: 1)")

    def test_xliff(self) -> None:
        self.component.source_translation.add_unit(
            None, "amp", "Source & translation", author=self.user
        )
        response = self.client.get(
            reverse("download", kwargs=self.kw_translation),
            {"format": "xliff11"},
        )
        content = response.text
        placeholder = """<source>Source &amp; translation</source>
        <target></target>"""
        translation = """<source>Source &amp; translation</source>
        <target>Zdroj &amp; překlad</target>"""

        self.assertIn(placeholder, content)

        handle = NamedBytesIO(
            "test.xliff", content.replace(placeholder, translation).encode()
        )
        params = {
            "file": handle,
            "method": "translate",
            "author_name": self.user.full_name,
            "author_email": self.user.email,
        }
        response = self.client.post(
            reverse("upload", kwargs=self.kw_translation),
            params,
            follow=True,
        )
        self.assertContains(response, "(skipped: 0, not found: 0, updated: 1)")
