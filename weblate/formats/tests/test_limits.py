# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared translation-file size and content-unit acceptance limits."""

from __future__ import annotations

import json
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO, TYPE_CHECKING
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings
from openpyxl import Workbook
from translate.storage.base import ParseError

from weblate.formats.auto import AutodetectFormat, try_load
from weblate.formats.base import UpdateError
from weblate.formats.external import XlsxFormat
from weblate.formats.extraction_limits import MAX_EXTRACTED_UNITS
from weblate.formats.helpers import NamedBytesIO
from weblate.formats.limits import (
    TranslationLimitError,
    check_translation_file_size,
    translation_max_size,
)
from weblate.formats.ttkit import (
    FlatXMLFormat,
    JSONFormat,
    PoFormat,
    check_msgmerge_plural_count,
)
from weblate.formats.txt import TextParser
from weblate.trans.exceptions import FileParseError
from weblate.trans.models.translation import read_translation_upload
from weblate.trans.tests.test_views import ViewTestCase

if TYPE_CHECKING:
    from weblate.formats.base import TranslationFormat
    from weblate.trans.models import Component


class TranslationLimitsTest(SimpleTestCase):
    @override_settings(TRANSLATION_MAX_SIZE=None, TRANSLATION_UPLOAD_MAX_SIZE=8)
    def test_size_default_follows_upload_setting(self) -> None:
        self.assertEqual(translation_max_size(), 8)
        with (
            patch.object(JSONFormat, "load") as parse,
            self.assertRaisesRegex(TranslationLimitError, "8 bytes"),
        ):
            JSONFormat(NamedBytesIO("source.json", b'{"a":"b"}'))
        parse.assert_not_called()

    @override_settings(TRANSLATION_MAX_SIZE=9, TRANSLATION_UPLOAD_MAX_SIZE=8)
    def test_explicit_size_and_independent_upload_limit(self) -> None:
        content = b'{"a":"b"}'
        storage: TranslationFormat = JSONFormat(
            NamedBytesIO("source.json", content), is_template=True
        )
        self.assertEqual(len(storage.content_units), 1)
        with self.assertRaises(ValidationError):
            read_translation_upload(NamedBytesIO("source.json", content))

    @override_settings(TRANSLATION_MAX_SIZE=8, TRANSLATION_UPLOAD_MAX_SIZE=20)
    def test_upload_obeys_smaller_parse_limit(self) -> None:
        with self.assertRaises(ValidationError):
            read_translation_upload(NamedBytesIO("source.json", b'{"a":"b"}'))

    @override_settings(TRANSLATION_MAX_SIZE=4)
    def test_stream_size_preserves_position(self) -> None:
        stream = NamedBytesIO("source.txt", b"12345")
        stream.seek(4)
        with self.assertRaises(TranslationLimitError):
            check_translation_file_size(stream)
        self.assertEqual(stream.tell(), 4)
        check_translation_file_size(NamedBytesIO("source.txt", b"1234"))

    @override_settings(TRANSLATION_MAX_SIZE=4)
    def test_repository_file_rejected_before_parser(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "source.json"
            path.write_bytes(b'{"a":"b"}')
            with (
                patch.object(JSONFormat, "load") as parse,
                self.assertRaises(TranslationLimitError),
            ):
                JSONFormat(path)
            parse.assert_not_called()

    @override_settings(TRANSLATION_MAX_SIZE=4)
    def test_metadata_file_counts_bytes(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "description.txt"
            path.write_text("ééé", encoding="utf-8")
            with self.assertRaises(TranslationLimitError):
                TextParser(path)

    @override_settings(TRANSLATION_MAX_SIZE=4)
    def test_bilingual_update_checks_input_and_template(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            for oversized in (path, template):
                with self.subTest(oversized=oversized.name):
                    path.write_bytes(b"1234")
                    template.write_bytes(b"1234")
                    oversized.write_bytes(b"12345")
                    before = path.read_bytes()
                    with (
                        patch.object(PoFormat, "do_bilingual_update") as parse,
                        self.assertRaises(TranslationLimitError),
                    ):
                        PoFormat.update_bilingual(str(path), str(template))
                    parse.assert_not_called()
                    self.assertEqual(path.read_bytes(), before)

    @override_settings(TRANSLATION_MAX_SIZE=800)
    def test_msgmerge_output_cannot_exceed_translation_limit(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            path.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n'
                '"Plural-Forms: nplurals=30; plural=(n != 1);\\n"\n'
            )
            template.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                + "".join(
                    f'msgid "banana{i}"\nmsgid_plural "bananas{i}"\n'
                    'msgstr[0] ""\nmsgstr[1] ""\n\n'
                    for i in range(3)
                )
            )
            self.assertLess(template.stat().st_size, translation_max_size() // 2)
            before = path.read_bytes()
            with self.assertRaises(UpdateError):
                PoFormat.update_bilingual(str(path), str(template))
            self.assertEqual(path.read_bytes(), before)

    def test_msgmerge_rejects_excessive_plural_count_before_execution(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            template.write_text('msgid ""\nmsgstr ""\n')
            for name, field_name, plural_header, separator in (
                ("ordinary", "Plural-Forms", "nplurals=1000000000", " "),
                ("escaped", "Plural-Forms", "\\156plurals=1000000000", " "),
                (
                    "fully escaped",
                    "Plural-Forms",
                    "\\156\\160\\154\\165\\162\\141\\154\\163=1000000000",
                    " ",
                ),
                ("tab", "plural-forms", "nplurals=1000000000", "\t"),
                ("spaces", "PLURAL-FORMS", "nplurals=1000000000", "   "),
                ("no spaces", "Plural-Forms", "nplurals=1000000000", ""),
                ("blank line", "Plural-Forms", "nplurals=1000000000", " "),
            ):
                with self.subTest(name):
                    msgid_separator = "" if name == "no spaces" else " "
                    blank = "\n" if name == "blank line" else ""
                    path.write_text(
                        f'msgid{msgid_separator}""\n{blank}msgstr{separator}""\n'
                        f'"{field_name}: {plural_header}; plural=(n != 1);\\n"\n'
                    )
                    with (
                        patch("weblate.formats.ttkit.subprocess.run") as run,
                        self.assertRaisesRegex(UpdateError, "plural count"),
                    ):
                        PoFormat.update_bilingual(str(path), str(template))
                    run.assert_not_called()

    def test_msgmerge_plural_guard_ignores_translation_text(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            output = Path(directory) / "output.po"
            path.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
                'msgid "Plural-Forms: nplurals=1000000000"\nmsgstr "Text"\n'
            )
            template.write_text('msgid ""\nmsgstr ""\n')
            with patch.object(PoFormat, "_run_msgmerge") as run:
                PoFormat.do_bilingual_update(str(path), str(output), str(template))
            run.assert_called_once()

    def test_msgmerge_plural_guard_accepts_wrapped_msgid(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            output = Path(directory) / "output.po"
            path.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
                'msgid ""\n"Long source string"\nmsgstr "Translated"\n'
            )
            template.write_text('msgid ""\nmsgstr ""\n')
            with patch.object(PoFormat, "_run_msgmerge") as run:
                PoFormat.do_bilingual_update(str(path), str(output), str(template))
            run.assert_called_once()

    def test_msgmerge_plural_guard_accepts_large_wrapped_msgid(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            output = Path(directory) / "output.po"
            path.write_text('msgid ""\n"' + "x" * 66000 + '"\nmsgstr "Text"\n')
            template.write_text('msgid ""\nmsgstr ""\n')
            with patch.object(PoFormat, "_run_msgmerge") as run:
                PoFormat.do_bilingual_update(str(path), str(output), str(template))
            run.assert_called_once()

    def test_msgmerge_plural_guard_checks_header_after_wrapped_msgid(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            path.write_text(
                'msgid ""\n"Long source string"\nmsgstr "Translated"\n\n'
                'msgid ""\nmsgstr ""\n'
                '"Plural-Forms: nplurals=1000000000; plural=0;\\n"\n'
            )
            with self.assertRaisesRegex(UpdateError, "plural count"):
                check_msgmerge_plural_count(str(path))

    def test_msgmerge_plural_guard_checks_split_header_msgid(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            path.write_text(
                'msgid\n""\nmsgstr ""\n'
                '"Plural-Forms: nplurals=1000000000; plural=0;\\n"\n'
            )
            with self.assertRaisesRegex(UpdateError, "plural count"):
                check_msgmerge_plural_count(str(path))

    def test_msgmerge_plural_guard_accepts_split_header_msgstr(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            path.write_text(
                'msgid ""\nmsgstr\n""\n"Plural-Forms: nplurals=2; plural=0;\\n"\n'
            )
            check_msgmerge_plural_count(str(path))

            path.write_text(
                'msgid ""\nmsgstr\n""\n'
                '"Plural-Forms: nplurals=1000000000; plural=0;\\n"\n'
            )
            with self.assertRaisesRegex(UpdateError, "plural count"):
                check_msgmerge_plural_count(str(path))

    def test_msgmerge_plural_guard_accepts_contextual_empty_msgid(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            output = Path(directory) / "output.po"
            path.write_text(
                'msgctxt "plural context"\nmsgid ""\n'
                'msgid_plural "plural"\nmsgstr[0] "one"\n'
                'msgstr[1] "many"\n'
            )
            template.write_text('msgid ""\nmsgstr ""\n')
            with patch.object(PoFormat, "_run_msgmerge") as run:
                PoFormat.do_bilingual_update(str(path), str(output), str(template))
            run.assert_called_once()

    def test_msgmerge_header_budget_counts_empty_lines(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "translation.po"
            template = Path(directory) / "template.pot"
            output = Path(directory) / "output.po"
            template.write_text('msgid ""\nmsgstr ""\n')
            for name, continuation in (
                ("empty quotes", '""\n' * 25000),
                ("blank lines", "\n" * 70000),
            ):
                with self.subTest(name):
                    path.write_text('msgid ""\nmsgstr ""\n' + continuation)
                    with (
                        patch.object(PoFormat, "_run_msgmerge") as run,
                        self.assertRaisesRegex(UpdateError, "header is too large"),
                    ):
                        PoFormat.do_bilingual_update(
                            str(path), str(output), str(template)
                        )
                    run.assert_not_called()

    def test_msgmerge_timeout_is_reported_as_update_error(self) -> None:
        with (
            patch(
                "weblate.formats.ttkit.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["msgmerge"], 300),
            ) as run,
            patch("weblate.formats.ttkit.report_error"),
            self.assertRaisesRegex(UpdateError, "timed out"),
        ):
            PoFormat._run_msgmerge("in.po", "out.po", "template.pot", [])  # ruff: ignore[private-member-access]
        self.assertEqual(run.call_args.kwargs["timeout"], 300)
        self.assertEqual(run.call_args.kwargs["env"]["OMP_NUM_THREADS"], "1")

    def test_msgmerge_ignores_many_known_harmless_warnings(self) -> None:
        def run_with_warnings(
            command: list[str], *, stderr: IO[bytes], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            stderr.write(
                b"warning: internationalized messages should not contain the"
                b" '\\r' escape sequence\n" * 1000
            )
            return subprocess.CompletedProcess(command, 0)

        with patch(
            "weblate.formats.ttkit.subprocess.run", side_effect=run_with_warnings
        ):
            PoFormat._run_msgmerge("in.po", "out.po", "template.pot", [])  # ruff: ignore[private-member-access]

    @override_settings(TRANSLATION_MAX_SIZE=4)
    def test_autodetection_stops_before_trying_formats(self) -> None:
        with (
            patch("weblate.formats.auto.formats_iter") as formats,
            self.assertRaises(TranslationLimitError),
        ):
            try_load("source.json", b'{"a":"b"}', JSONFormat, None)
        formats.assert_not_called()

    def test_logical_units_are_bounded(self) -> None:
        content = b'{"one":"One","two":"Two","three":"Three"}'
        storage: TranslationFormat = JSONFormat(
            NamedBytesIO("source.json", content), is_template=True
        )
        with override_settings(TRANSLATION_MAX_UNITS=2):
            with self.assertRaisesRegex(TranslationLimitError, "2 strings"):
                _ = storage.content_units
            with self.assertRaises(TranslationLimitError):
                _ = storage.template_units

    @override_settings(TRANSLATION_MAX_UNITS=1)
    def test_toolkit_parsers_use_configured_unit_budget(self) -> None:
        for format_class, filename, content in (
            (JSONFormat, "source.json", b'{"one":"One","two":"Two"}'),
            (
                FlatXMLFormat,
                "source.xml",
                b'<root><str key="one">One</str><str key="two">Two</str></root>',
            ),
        ):
            with (
                self.subTest(format=format_class.format_id),
                self.assertRaisesRegex(TranslationLimitError, "1 strings"),
            ):
                format_class(NamedBytesIO(filename, content), is_template=True)

    @override_settings(TRANSLATION_MAX_UNITS=1)
    def test_autodetected_parser_uses_configured_unit_budget(self) -> None:
        with self.assertRaisesRegex(TranslationLimitError, "1 strings"):
            try_load(
                "source.json",
                b'{"one":"One","two":"Two"}',
                None,
                None,
                is_template=True,
            )

    def test_compressed_autodetection_keeps_extraction_limit_error(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory, "source.json.gz")
            path.write_bytes(b"compressed input")
            for configured_limit in (1, MAX_EXTRACTED_UNITS + 1):
                with (
                    self.subTest(configured_limit=configured_limit),
                    override_settings(TRANSLATION_MAX_UNITS=configured_limit),
                    patch(
                        "weblate.formats.auto.factory.getobject",
                        side_effect=ParseError(
                            "translation file exceeds the unit extraction limit"
                        ),
                    ) as getobject,
                    self.assertRaises(ParseError),
                ):
                    AutodetectFormat(path)
                self.assertEqual(
                    getobject.call_args.kwargs["max_units"],
                    min(configured_limit, MAX_EXTRACTED_UNITS),
                )

    def test_headers_do_not_count_as_content(self) -> None:
        content = b'msgid ""\nmsgstr ""\n\nmsgid "One"\nmsgstr "Uno"\n'
        with override_settings(TRANSLATION_MAX_UNITS=1):
            storage = PoFormat(NamedBytesIO("source.po", content))
            self.assertEqual(len(storage.content_units), 1)

    def test_monolingual_extras_count_toward_file_limit(self) -> None:
        template: TranslationFormat = JSONFormat(
            NamedBytesIO("source.json", b'{"one":"One"}'), is_template=True
        )
        storage: TranslationFormat = JSONFormat(
            NamedBytesIO("target.json", b'{"one":"Uno","two":"Dos","three":"Tres"}'),
            template_store=template,
        )
        with (
            override_settings(TRANSLATION_MAX_UNITS=2),
            self.assertRaises(TranslationLimitError),
        ):
            _ = storage.content_units

    def test_converted_workbook_uses_shared_unit_limit(self) -> None:
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet()
        sheet.append(["source", "target"])
        for index in range(3):
            sheet.append([f"Source {index}", f"Target {index}"])
        stream = NamedBytesIO("test.xlsx", b"")
        workbook.save(stream)
        workbook.close()
        stream.seek(0)
        storage = XlsxFormat(stream)
        with (
            override_settings(TRANSLATION_MAX_UNITS=2),
            self.assertRaises(TranslationLimitError),
        ):
            _ = storage.content_units

    def test_autodetection_does_not_bypass_unit_limit(self) -> None:
        content = b'{"one":"One","two":"Two","three":"Three"}'
        with (
            override_settings(TRANSLATION_MAX_UNITS=2),
            self.assertRaises(TranslationLimitError),
        ):
            try_load("source.json", content, JSONFormat, None, is_template=True)

    def test_full_size_component_at_unit_boundary(self) -> None:
        content = json.dumps(
            {
                str(index): f"String {index}"
                for index in range(settings.TRANSLATION_MAX_UNITS)
            }
        ).encode()
        storage: TranslationFormat = JSONFormat(
            NamedBytesIO("source.json", content), is_template=True
        )
        self.assertEqual(len(storage.content_units), settings.TRANSLATION_MAX_UNITS)


class RepositoryTranslationLimitsTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_json_intermediate()

    def test_sync_rejects_store_before_database_changes(self) -> None:
        translation = self.get_translation()
        before = list(translation.unit_set.order_by("pk").values_list("pk", "target"))
        self.assertGreater(len(before), 1)
        with (
            override_settings(TRANSLATION_MAX_UNITS=1),
            self.assertRaises(FileParseError),
        ):
            translation.update_units_from_store(user=self.user, author=self.user)
        self.assertEqual(
            list(translation.unit_set.order_by("pk").values_list("pk", "target")),
            before,
        )

    def test_source_and_intermediate_size_limits(self) -> None:
        with override_settings(TRANSLATION_MAX_SIZE=1):
            with self.assertRaises(TranslationLimitError):
                self.component.load_template_store()
            with self.assertRaises(TranslationLimitError):
                self.component.load_intermediate_store()

    def test_source_and_intermediate_unit_limits(self) -> None:
        with override_settings(TRANSLATION_MAX_UNITS=1):
            with self.assertRaises(TranslationLimitError):
                self.component.load_template_store()
            with self.assertRaises(TranslationLimitError):
                self.component.load_intermediate_store()
