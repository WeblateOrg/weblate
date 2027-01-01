# Copyright © Michal Čihař <michal@weblate.org>
# Copyright © WofWca <wofwca@protonmail.com>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""File format specific behavior."""

from __future__ import annotations

import csv
import json
import os.path
import shutil
import tempfile
from abc import ABC, abstractmethod
from codecs import BOM_UTF8
from contextlib import contextmanager
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import IO, TYPE_CHECKING, ClassVar, NoReturn, cast
from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from lxml import etree
from openpyxl import Workbook
from translate.storage.base import ParseError
from translate.storage.fluent import FluentContentError
from translate.storage.pypo import pofile

from weblate.checks.flags import Flags
from weblate.formats.auto import AutodetectFormat, detect_filename, try_load
from weblate.formats.base import BilingualUpdateMixin, TranslationFormat, UpdateError
from weblate.formats.convert import HTMLFormat, MDXFormat
from weblate.formats.exporters import XliffExporter
from weblate.formats.external import XlsxFormat
from weblate.formats.helpers import NamedBytesIO, format_csv_id_hash
from weblate.formats.management.commands.list_format_features import (
    FORMAT_DOC_SNIPPETS_MERGES,
)
from weblate.formats.models import FILE_FORMATS
from weblate.formats.multi import MultiCSVFormat, MultiUnit
from weblate.formats.ttkit import (
    AndroidFormat,
    AppleXliffFormat,
    CatkeysFormat,
    CMPFormat,
    ContextIdIndex,
    CSVFormat,
    CSVSimpleFormat,
    DTDFormat,
    FlatXMLFormat,
    FluentFormat,
    FormatJSFormat,
    GoI18JSONFormat,
    GoI18nTOMLFormat,
    GoI18V2JSONFormat,
    GoTextFormat,
    GWTFormat,
    I18NextFormat,
    I18NextV4Format,
    INIFormat,
    InnoSetupINIFormat,
    JoomlaFormat,
    JSONFormat,
    JSONNestedFormat,
    LaravelPhpFormat,
    MOKOFormat,
    NextcloudJSONFormat,
    PhpFormat,
    PoFormat,
    PoMonoFormat,
    PoXliffFormat,
    PropertiesFormat,
    RESJSONFormat,
    ResourceDictionaryFormat,
    RESXFormat,
    RichXliffUnit,
    RubyYAMLFormat,
    StringsdictFormat,
    StringsFormat,
    TBXFormat,
    TOMLFormat,
    TS1Format,
    TS2Format,
    TTKitFormat,
    WebExtensionJSONFormat,
    Xliff2Format,
    XliffFormat,
    XliffUnit,
    XWikiFullPageFormat,
    XWikiPagePropertiesFormat,
    XWikiPropertiesFormat,
    YAMLFormat,
)
from weblate.lang.data import PLURAL_UNKNOWN
from weblate.lang.models import Language, Plural
from weblate.trans.file_format_params import (
    XMLUTF8BOM,
    XMLEncodingCase,
    XMLFinalNewline,
    get_encoding_param,
)
from weblate.trans.models.translation import read_stored_content
from weblate.trans.tests.test_models import BaseTestCase
from weblate.trans.tests.utils import TempDirMixin, get_test_file
from weblate.trans.util import get_string
from weblate.utils.files import REPO_TEMP_DIRNAME
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_FUZZY,
    STATE_TRANSLATED,
)


class XMLSerializationParamsTest(SimpleTestCase):
    def test_supported_xml_formats(self) -> None:
        params: FileFormatParams = {
            "xml_utf8_bom": "include",
            "xml_encoding_case": "uppercase",
            "xml_final_newline": "include",
        }
        for name in XMLUTF8BOM.file_formats:
            with self.subTest(format=name):
                store = FILE_FORMATS[name].get_class()()
                XMLUTF8BOM().setup_store(store, **params)
                XMLEncodingCase().setup_store(store, **params)
                result = TTKitFormat.serialize(store, params)
                self.assertTrue(result.startswith(BOM_UTF8))
                self.assertEqual(result.count(BOM_UTF8), 1)
                self.assertIn(b'encoding="UTF-8"', result)
                self.assertTrue(result.endswith(b"\n"))
        self.assertFalse(XMLFinalNewline.supports_format("json"))

    def test_xliff_serialization(self) -> None:
        for format_class, filename in (
            (XliffFormat, "cs.xliff"),
            (Xliff2Format, "cs.xliff2"),
        ):
            data = Path(get_test_file(filename)).read_bytes()
            for input_bom in (False, True):
                for bom in ("preserve", "include", "omit"):
                    with self.subTest(
                        format=format_class, input_bom=input_bom, bom=bom
                    ):
                        params: FileFormatParams = {
                            "xml_utf8_bom": bom,
                            "xml_encoding_case": "lowercase",
                            "xml_final_newline": "omit",
                        }
                        storage = format_class(
                            BytesIO((BOM_UTF8 if input_bom else b"") + data),
                            file_format_params=params,
                        )
                        outputs = []
                        for _ in range(2):
                            output = BytesIO()
                            storage.save_content(output)
                            outputs.append(output.getvalue())
                        self.assertEqual(outputs[0], outputs[1])
                        result = outputs[0]
                        self.assertEqual(
                            result.count(BOM_UTF8),
                            int(input_bom if bom == "preserve" else bom == "include"),
                        )
                        self.assertIn(b'encoding="utf-8"', result)
                        self.assertFalse(result.endswith((b"\n", b"\r")))
                        restored = format_class(BytesIO(result))
                        self.assertEqual(
                            len(storage.all_units), len(restored.all_units)
                        )
                        self.assertEqual(
                            storage.all_units[0].target, restored.all_units[0].target
                        )
            default = format_class(BytesIO(data))
            self.assertTrue(bytes(default.store).startswith(b"<?xml"))
            self.assertTrue(default.store.XMLuppercaseEncoding)

    def test_newline_after_document(self) -> None:
        data = (
            '<resources><string name="hello">Příliš\n žluťoučký\n</string>'
            "</resources><!-- end --><?end done?>"
        ).encode()
        for format_class in (AndroidFormat, RESXFormat):
            # Both formats have a lowercase declaration by default; RESX
            # converts the entire document to CRLF when serializing.
            source = (
                data
                if format_class is AndroidFormat
                else (
                    '<root><data name="hello"><value>café</value></data>'
                    "</root><!-- end --><?end done?>"
                ).encode()
            )
            for newline in ("include", "omit"):
                with self.subTest(format=format_class, newline=newline):
                    storage = format_class(
                        BytesIO(source),
                        file_format_params={"xml_final_newline": newline},
                    )
                    original = bytes(storage.store)
                    out = BytesIO()
                    storage.save_content(out)
                    result = out.getvalue()
                    ending = b"\r\n" if format_class is RESXFormat else b"\n"
                    self.assertEqual(
                        result,
                        original.rstrip(b"\r\n")
                        + (ending if newline == "include" else b""),
                    )
                    self.assertIn(b'encoding="utf-8"', result)
                    format_class(BytesIO(result))

    def test_non_utf8_output(self) -> None:
        for encoding in ("ISO-8859-1", "UTF-16LE", "UTF-16BE"):
            with self.subTest(encoding=encoding):
                data = (
                    f'<?xml version="1.0" encoding="{encoding}"?>'
                    '<resources><string name="hello">café</string></resources>'
                ).encode(encoding)
                storage = AndroidFormat(
                    BytesIO(data),
                    file_format_params={
                        "xml_utf8_bom": "include",
                        "xml_final_newline": "include",
                    },
                )
                out = BytesIO()
                storage.save_content(out)
                result = out.getvalue()
                self.assertFalse(result.startswith(BOM_UTF8))
                self.assertTrue(result.endswith("\n".encode(encoding)))
                self.assertIn("café".encode(encoding), result)
                AndroidFormat(BytesIO(result))

    def test_export(self) -> None:
        exporter = XliffExporter(
            source_language=SimpleNamespace(code="en"),
            language=SimpleNamespace(code="cs", plural=None),
        )
        exporter.file_format_params = {
            "xml_utf8_bom": "include",
            "xml_encoding_case": "lowercase",
            "xml_final_newline": "omit",
        }
        result = exporter.serialize()
        self.assertTrue(result.startswith(BOM_UTF8 + b"<?xml"))
        self.assertEqual(result.count(BOM_UTF8), 1)
        self.assertIn(b'encoding="utf-8"', result)
        self.assertFalse(result.endswith(b"\n"))
        XliffFormat(BytesIO(result))

    def test_new_file(self) -> None:
        for base in ("", get_test_file("cs.xliff")):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as directory:
                filename = Path(directory) / "new.xlf"
                XliffFormat.create_new_file(
                    str(filename),
                    cast("Language", SimpleNamespace(code="cs")),
                    base,
                    file_format_params={
                        "xml_utf8_bom": "include",
                        "xml_encoding_case": "lowercase",
                        "xml_final_newline": "omit",
                    },
                )
                result = filename.read_bytes()
                self.assertTrue(result.startswith(BOM_UTF8))
                self.assertIn(b'encoding="utf-8"', result)
                self.assertFalse(result.endswith(b"\n"))
                XliffFormat(filename)


if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from lxml.etree import _Element

    from weblate.trans.file_format_params import (
        FileFormatParamKey,
        FileFormatParams,
    )
    from weblate.trans.models import Unit


class BaseValidationErrorReportingTest(SimpleTestCase):
    def test_translate_parse_error_is_not_reported(self) -> None:
        errors: list[Exception] = []

        with (
            patch.object(PoFormat, "__init__", side_effect=ParseError("invalid")),
            patch("weblate.formats.ttkit.report_error") as report_error,
        ):
            self.assertFalse(
                PoFormat.is_valid_base_for_new("messages.po", True, errors)
            )

        self.assertEqual(len(errors), 1)
        report_error.assert_not_called()

    def test_unexpected_error_is_reported(self) -> None:
        errors: list[Exception] = []

        with (
            patch.object(PoFormat, "__init__", side_effect=ValueError("unexpected")),
            patch("weblate.formats.ttkit.report_error") as report_error,
        ):
            self.assertFalse(
                PoFormat.is_valid_base_for_new("messages.po", True, errors)
            )

        self.assertEqual(len(errors), 1)
        report_error.assert_called_once_with("File-parsing error")


class DummyBilingualUpdate(BilingualUpdateMixin):
    @classmethod
    def do_bilingual_update(
        cls,
        # ruff: ignore[unused-class-method-parameter]
        in_file: str,
        # ruff: ignore[unused-class-method-parameter]
        out_file: str,
        # ruff: ignore[unused-class-method-parameter]
        template: str,
        # ruff: ignore[unused-class-method-parameter]
        **kwargs,
    ) -> None:
        return


class AtomicNewFileTest(TestCase):
    def test_create_new_file_replacement_failure(self) -> None:
        language = Language.objects.get(code="cs")
        cases = (
            (PoFormat, "cs.po"),
            (XliffFormat, "cs.xliff"),
            (XliffFormat, ""),
            (JSONFormat, ""),
            (TS1Format, "cs-ts1.ts"),
            (HTMLFormat, "cs.html"),
            (XlsxFormat, "cs.xlsx"),
        )
        for format_class, base in cases:
            for existing in (False, True):
                with (
                    self.subTest(
                        format=format_class.format_id, base=base, existing=existing
                    ),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    filename = Path(directory) / "translation"
                    if existing:
                        filename.write_bytes(b"original")
                    callback = Mock()

                    def fail_replace(
                        source, destination, filename=filename, existing=existing
                    ) -> NoReturn:
                        self.assertEqual(Path(destination), filename)
                        self.assertTrue(Path(source).read_bytes())
                        if existing:
                            self.assertEqual(filename.read_bytes(), b"original")
                        else:
                            self.assertFalse(filename.exists())
                        msg = "replacement failed"
                        raise OSError(msg)

                    with (
                        patch(
                            "weblate.formats.base.os.replace", side_effect=fail_replace
                        ),
                        self.assertRaisesMessage(OSError, "replacement failed"),
                    ):
                        format_class.create_new_file(
                            str(filename),
                            language,
                            get_test_file(base) if base else "",
                            callback,
                        )
                    self.assertEqual(
                        set(Path(directory).iterdir()),
                        {filename} if existing else set(),
                    )
                    if base and format_class is not HTMLFormat:
                        callback.assert_called_once()

    def test_serialization_failure(self) -> None:
        language = Language.objects.get(code="cs")
        for format_class, base in (
            (PoFormat, "cs.po"),
            (XliffFormat, "cs.xliff"),
            (XliffFormat, ""),
            (TS1Format, "cs-ts1.ts"),
            (XlsxFormat, "cs.xlsx"),
        ):
            with (
                self.subTest(format=format_class.format_id, base=base),
                tempfile.TemporaryDirectory() as directory,
            ):
                filename = Path(directory) / "translation"
                filename.write_bytes(b"original")

                def fail_serialize(handle) -> NoReturn:
                    handle.write(b"partial")
                    msg = "serialization failed"
                    raise OSError(msg)

                with (
                    patch.object(
                        format_class, "save_content", side_effect=fail_serialize
                    ),
                    self.assertRaisesMessage(OSError, "serialization failed"),
                ):
                    format_class.create_new_file(
                        str(filename), language, get_test_file(base) if base else ""
                    )
                self.assertEqual(filename.read_bytes(), b"original")
                self.assertEqual(list(Path(directory).iterdir()), [filename])

    def test_conversion_copy_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "translation.html"
            filename.write_bytes(b"original")

            def fail_copy(source, destination) -> NoReturn:
                destination.write(b"partial")
                msg = "copy failed"
                raise OSError(msg)

            with (
                patch(
                    "weblate.formats.convert.shutil.copyfileobj", side_effect=fail_copy
                ),
                self.assertRaisesMessage(OSError, "copy failed"),
            ):
                HTMLFormat.create_new_file(
                    str(filename),
                    Language.objects.get(code="cs"),
                    get_test_file("cs.html"),
                )
            self.assertEqual(filename.read_bytes(), b"original")
            self.assertEqual(list(Path(directory).iterdir()), [filename])

    def test_conversion_copy_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.html"
            source.write_bytes(b"<p>Hello</p>")
            source.chmod(0o755)
            filename = Path(directory) / "translation.html"
            HTMLFormat.create_new_file(
                str(filename), Language.objects.get(code="cs"), str(source)
            )
            self.assertEqual(filename.read_bytes(), source.read_bytes())
            self.assertEqual(filename.stat().st_mode, source.stat().st_mode)


class AtomicWriteTempDirTest(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.temp_file = str(Path(tempfile.gettempdir()) / f"{REPO_TEMP_DIRNAME}-file")
        self.context_manager = Mock()
        self.context_manager.__enter__ = Mock(
            return_value=SimpleNamespace(name=self.temp_file, write=Mock())
        )
        self.context_manager.__exit__ = Mock(return_value=False)

    def temp_exists(self, path: str) -> bool:
        if path == self.temp_file:
            return False
        try:
            Path(path).stat()
        except OSError:
            return False
        return True

    @staticmethod
    def write_empty(handle: IO[bytes]) -> None:
        handle.write(b"")

    def test_save_atomic_uses_git_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = Path(tempdir) / "repo"
            filename = repo / "locale" / "cs.po"
            (repo / ".git").mkdir(parents=True)
            filename.parent.mkdir(parents=True)

            with (
                patch(
                    "weblate.formats.base.tempfile.NamedTemporaryFile",
                    return_value=self.context_manager,
                ) as named_temp,
                patch("weblate.formats.base.os.replace"),
                patch(
                    "weblate.formats.base.os.path.exists", side_effect=self.temp_exists
                ),
            ):
                TranslationFormat.save_atomic(
                    str(filename),
                    self.write_empty,
                    repo_temp_dir=repo / ".git" / REPO_TEMP_DIRNAME,
                )

            self.assertEqual(
                Path(named_temp.call_args.kwargs["dir"]),
                repo / ".git" / REPO_TEMP_DIRNAME,
            )

    def test_update_bilingual_uses_git_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            repo = Path(tempdir) / "repo"
            filename = repo / "locale" / "cs.po"
            template = repo / "messages.pot"
            (repo / ".git").mkdir(parents=True)
            filename.parent.mkdir(parents=True)
            filename.write_bytes(b"")
            template.write_bytes(b"")

            with (
                patch(
                    "weblate.formats.base.tempfile.NamedTemporaryFile",
                    return_value=self.context_manager,
                ) as named_temp,
                patch("weblate.formats.base.os.replace"),
                patch("weblate.formats.base.shutil.copymode"),
                patch(
                    "weblate.formats.base.os.path.exists", side_effect=self.temp_exists
                ),
            ):
                DummyBilingualUpdate.update_bilingual(
                    str(filename),
                    str(template),
                    repo_temp_dir=repo / ".git" / REPO_TEMP_DIRNAME,
                )

            self.assertEqual(
                Path(named_temp.call_args.kwargs["dir"]),
                repo / ".git" / REPO_TEMP_DIRNAME,
            )


TEST_PO = get_test_file("cs.po")
TEST_CSV = get_test_file("cs-mono.csv")
TEST_CSV_NOHEAD = get_test_file("cs.csv")
TEST_CSV_SIMPLE_EN = get_test_file("en-simple.csv")
TEST_CSV_SIMPLE_PL = get_test_file("pl-simple.csv")
TEST_CSV_3COL_EN = get_test_file("en-3col.csv")
TEST_CSV_3COL_ZH = get_test_file("zh-3col.csv")
TEST_FLATXML = get_test_file("cs-flat.xml")
TEST_CUSTOM_FLATXML = get_test_file("cs-flat-custom.xml")
TEST_RESOURCEDICTIONARY = get_test_file("cs.xaml")
TEST_JSON = get_test_file("cs.json")
TEST_RESJSON = get_test_file("cs.resjson")
TEST_NEXTJSON = get_test_file("cs.nextjson")
TEST_GO18N_V1_JSON = get_test_file("cs-go18n-v1.json")
TEST_GO18N_V2_JSON = get_test_file("cs-go18n-v2.json")
TEST_NESTED_JSON = get_test_file("cs-nested.json")
TEST_WEBEXT_JSON = get_test_file("cs-webext.json")
TEST_PHP = get_test_file("cs.php")
TEST_LARAVEL = get_test_file("laravel.php")
TEST_JOOMLA = get_test_file("cs.joomla.ini")
TEST_INI = get_test_file("cs.ini")
TEST_PROPERTIES = get_test_file("swing.properties")
TEST_CATKEYS = get_test_file("cs.catkeys")
TEST_GWT = get_test_file("gwt.properties")
TEST_ANDROID = get_test_file("strings.xml")
TEST_XLIFF = get_test_file("cs.xliff")
TEST_XLIFF_APPLE = get_test_file("cs-apple.xliff")
TEST_POXLIFF = get_test_file("cs.poxliff")
TEST_XLIFF_ID = get_test_file("ids.xliff")
TEST_XLIFF2 = get_test_file("cs.xliff2")
TEST_POT = get_test_file("hello.pot")
TEST_POT_UNICODE = get_test_file("unicode.pot")
TEST_RESX = get_test_file("cs.resx")
TEST_TS1 = get_test_file("cs-ts1.ts")
TEST_TS = get_test_file("cs.ts")
TEST_YAML = get_test_file("cs.pyml")
TEST_RUBY_YAML = get_test_file("cs.ryml")
TEST_DTD = get_test_file("cs.dtd")
TEST_TBX = get_test_file("cs.tbx")
TEST_TOML = get_test_file("cs.toml")
TEST_GO_TOML = get_test_file("cs.goi18n.toml")
TEST_HE_CLDR = get_test_file("he-cldr.po")
TEST_HE_CUSTOM = get_test_file("he-custom.po")
TEST_HE_SIMPLE = get_test_file("he-simple.po")
TEST_HE_THREE = get_test_file("he-three.po")
TEST_XWIKI_PROPERTIES = get_test_file("xwiki.properties")
TEST_XWIKI_PROPERTIES_NEW_LANGUAGE = get_test_file("xwiki_new_language.properties")
TEST_XWIKI_PAGE_PROPERTIES = get_test_file("XWikiPageProperties.xml")
TEST_XWIKI_PAGE_PROPERTIES_SOURCE = get_test_file("XWikiPagePropertiesSource.xml")
TEST_XWIKI_FULL_PAGE = get_test_file("XWikiFullPage.xml")
TEST_XWIKI_FULL_PAGE_SOURCE = get_test_file("XWikiFullPageSource.xml")
TEST_STRINGSDICT = get_test_file("cs.stringsdict")
TEST_STRINGS = get_test_file("cs.strings")
TEST_FLUENT = get_test_file("cs.ftl")
TEST_FORMATJS = get_test_file("cs-formatjs.json")
TEST_MDX = get_test_file("cs.mdx")


class HierarchicalContextValidationTest(SimpleTestCase):
    def get_storage(self, format_class: type[TranslationFormat], content: bytes):
        return format_class(BytesIO(content), None)

    def assert_context_conflict(
        self,
        storage: TranslationFormat,
        context: str,
    ) -> None:
        with self.assertRaisesRegex(ValidationError, "conflicts"):
            storage.validate_new_context(context)

    def test_dot_separated_formats_reject_parent_child_conflicts(self) -> None:
        formats = (
            (JSONNestedFormat, b'{"test": {"key": "value"}}', b'{"test": "value"}'),
            (I18NextFormat, b'{"test": {"key": "value"}}', b'{"test": "value"}'),
            (I18NextV4Format, b'{"test": {"key": "value"}}', b'{"test": "value"}'),
            (TOMLFormat, b'[test]\nkey = "value"\n', b'test = "value"\n'),
            (
                GoI18nTOMLFormat,
                b'[test.key]\nother = "value"\n',
                b'[test]\nother = "value"\n',
            ),
        )

        for format_class, child_content, parent_content in formats:
            with self.subTest(format_class=format_class.format_id):
                child_storage = self.get_storage(format_class, child_content)
                parent_storage = self.get_storage(format_class, parent_content)

                self.assert_context_conflict(parent_storage, "test.key")
                self.assert_context_conflict(child_storage, "test")
                self.assert_context_conflict(child_storage, "test[0]")
                child_storage.validate_new_context("test.title")
                child_storage.validate_new_context("apple_negative")
                child_storage.validate_new_context("test.key")

    def test_arrow_separated_formats_reject_parent_child_conflicts(self) -> None:
        formats = (
            (YAMLFormat, b"test:\n  key: value\n", b"test: value\n"),
            (
                RubyYAMLFormat,
                b"cs:\n  test:\n    key: value\n",
                b"cs:\n  test: value\n",
            ),
        )

        for format_class, child_content, parent_content in formats:
            with self.subTest(format_class=format_class.format_id):
                child_storage = self.get_storage(format_class, child_content)
                parent_storage = self.get_storage(format_class, parent_content)

                self.assert_context_conflict(parent_storage, "test->key")
                self.assert_context_conflict(child_storage, "test")
                self.assert_context_conflict(child_storage, "test->[0]")
                child_storage.validate_new_context("test->title")
                child_storage.validate_new_context("apple_negative")
                child_storage.validate_new_context("test->key")

    def test_dot_separated_formats_reject_array_object_conflicts(self) -> None:
        formats = (
            (JSONNestedFormat, b'{"test": ["value"]}'),
            (I18NextFormat, b'{"test": ["value"]}'),
            (I18NextV4Format, b'{"test": ["value"]}'),
            (TOMLFormat, b'test = ["value"]\n'),
            (GoI18nTOMLFormat, b'test = ["value"]\n'),
        )

        for format_class, content in formats:
            with self.subTest(format_class=format_class.format_id):
                storage = self.get_storage(format_class, content)

                self.assert_context_conflict(storage, "test.key")
                storage.validate_new_context("test[0]")
                storage.validate_new_context("other.key")

    def test_arrow_separated_formats_reject_array_object_conflicts(self) -> None:
        formats = (
            (YAMLFormat, b"test:\n  - value\n"),
            (RubyYAMLFormat, b"cs:\n  test:\n    - value\n"),
        )

        for format_class, content in formats:
            with self.subTest(format_class=format_class.format_id):
                storage = self.get_storage(format_class, content)

                self.assert_context_conflict(storage, "test->key")
                storage.validate_new_context("test->[0]")
                storage.validate_new_context("other->key")

    def test_json_nested_uses_parsed_existing_ids(self) -> None:
        literal_storage = self.get_storage(JSONNestedFormat, b'{"foo.bar": "literal"}')
        literal_storage.validate_new_context("foo")
        literal_storage.validate_new_context("foo.bar.baz")

        nested_storage = self.get_storage(
            JSONNestedFormat, b'{"foo": {"bar": "nested"}}'
        )
        self.assert_context_conflict(nested_storage, "foo")
        self.assert_context_conflict(nested_storage, "foo.bar.baz")

    def test_yaml_uses_parsed_existing_ids(self) -> None:
        literal_storage = self.get_storage(YAMLFormat, b"foo->bar: literal\n")
        literal_storage.validate_new_context("foo")
        literal_storage.validate_new_context("foo->bar->baz")

        nested_storage = self.get_storage(YAMLFormat, b"foo:\n  bar: nested\n")
        self.assert_context_conflict(nested_storage, "foo")
        self.assert_context_conflict(nested_storage, "foo->bar->baz")

    def test_toml_uses_parsed_existing_ids(self) -> None:
        literal_storage = self.get_storage(TOMLFormat, b'"foo.bar" = "literal"\n')
        literal_storage.validate_new_context("foo")
        literal_storage.validate_new_context("foo.bar.baz")

        nested_storage = self.get_storage(TOMLFormat, b'[foo]\nbar = "nested"\n')
        self.assert_context_conflict(nested_storage, "foo")
        self.assert_context_conflict(nested_storage, "foo.bar.baz")

    def test_pending_contexts_are_validated(self) -> None:
        storage = self.get_storage(JSONNestedFormat, b"{}\n")

        with self.assertRaisesRegex(ValidationError, "conflicts"):
            storage.validate_new_context("test", pending_contexts=["test.key"])
        with self.assertRaisesRegex(ValidationError, "conflicts"):
            storage.validate_new_context(
                "test.key.title", pending_contexts=["test.key"]
            )
        storage.validate_new_context("test.title", pending_contexts=["test.key"])

    def test_batch_validator(self) -> None:
        storage = self.get_storage(
            JSONNestedFormat, b'{"test": {"key": "value"}, "list": ["value"]}'
        )
        validate = storage.get_new_context_validator(["pending.key", "test.key"])

        for context in ("test.title", "list[1]", "pending.title", "new.key"):
            validate(context)
        for context in (
            # Keys in the file
            "test",
            "test.key.title",
            "test[0]",
            "list.key",
            # Pending additions
            "pending",
            "pending.key.title",
            # Keys validated earlier
            "new",
            "new.key.title",
            "test.title.sub",
        ):
            with (
                self.subTest(context=context),
                self.assertRaisesRegex(ValidationError, "conflicts"),
            ):
                validate(context)
        # Rejected keys are not tracked
        validate("test.key2")
        validate("new.key2")

    def test_batch_validator_uses_parsed_existing_ids(self) -> None:
        storage = self.get_storage(JSONNestedFormat, b'{"foo.bar": "literal"}')
        for context in ("foo", "foo.bar.baz"):
            storage.get_new_context_validator(["foo.bar"])(context)

    def test_batch_validator_keeps_nested_json_limits(self) -> None:
        storage = self.get_storage(JSONNestedFormat, b'{"list": ["value"]}')
        validate = storage.get_new_context_validator()
        validate("list[1]")
        for context in ("list[10003]", "a." * 33 + "key"):
            with self.subTest(context=context), self.assertRaises(ValidationError):
                validate(context)
        # A rejected sparse key must not conflict with a later valid parent.
        validate("other[100]")
        with self.assertRaisesRegex(ValidationError, "empty list entries"):
            validate("rejected[20000]")
        validate("rejected")

        empty = self.get_storage(JSONNestedFormat, b"{}")
        validate = empty.get_new_context_validator()
        validate("first[6000]")
        with self.assertRaisesRegex(ValidationError, "empty list entries"):
            validate("second[6000]")

    def test_batch_validator_flat(self) -> None:
        storage = self.get_storage(JSONFormat, b'{"test": "value"}')
        validate = storage.get_new_context_validator()
        validate("test.key")
        validate("test.key.title")

    def test_context_index_matches_pairwise_validation(self) -> None:
        contexts = [
            "a",
            "a.b",
            "a.b.c",
            "a.c",
            "a[0]",
            "a[0].b",
            "a[1]",
            "b.a",
            "b[0][1]",
            "b[0].a",
            "[0]",
            "c",
        ]
        parts = [
            JSONNestedFormat.parse_new_context_id(context).parts for context in contexts
        ]
        # Pairs of indexed keys cover consistent as well as conflicting content
        for first in parts:
            for second in parts:
                index = ContextIdIndex()
                index.add(first)
                index.add(second)
                for new in parts:
                    self.assertEqual(
                        index.has_conflict(new),
                        any(
                            JSONNestedFormat.is_context_conflict(new, existing)
                            for existing in (first, second)
                        ),
                        (first, second, new),
                    )

    def test_flat_json_keeps_dotted_keys_literal(self) -> None:
        JSONFormat.validate_context("test.key")


class FormatFeatureDocumentationTest(SimpleTestCase):
    DOCUMENTED_FEATURES: ClassVar[tuple[str, ...]] = (
        "monolingual",
        "supports_plural",
        "supports_descriptions",
        "supports_explanation",
        "supports_context",
        "supports_location",
        "supports_line_number",
        "supports_flags",
        "additional_states",
        "supports_read_only",
        "supports_remove_obsolete_units",
        "check_flags",
    )

    def test_documented_support_feature_metadata_is_complete(self) -> None:
        support_attributes = {
            name
            for name, value in vars(TranslationFormat).items()
            if name.startswith("supports_") and isinstance(value, bool)
        }

        self.assertEqual(
            {
                feature
                for feature in self.DOCUMENTED_FEATURES
                if feature.startswith("supports_")
            },
            support_attributes,
        )

    def test_feature_snippet_merges_resolve(self) -> None:
        self.assertLessEqual(set(FORMAT_DOC_SNIPPETS_MERGES), set(FILE_FORMATS))
        self.assertLessEqual(
            {
                format_id
                for format_ids in FORMAT_DOC_SNIPPETS_MERGES.values()
                for format_id in format_ids
            },
            set(FILE_FORMATS),
        )

    def test_feature_snippet_merges_have_same_documented_features(self) -> None:
        for base_format_id, format_ids in FORMAT_DOC_SNIPPETS_MERGES.items():
            base_format = FILE_FORMATS[base_format_id]
            for format_id in format_ids:
                file_format = FILE_FORMATS[format_id]
                with self.subTest(base_format_id=base_format_id, format_id=format_id):
                    self.assertEqual(
                        {
                            feature: getattr(file_format, feature)
                            for feature in self.DOCUMENTED_FEATURES
                        },
                        {
                            feature: getattr(base_format, feature)
                            for feature in self.DOCUMENTED_FEATURES
                        },
                    )

    def test_documented_format_feature_snippet_coverage(self) -> None:
        docs = "\n".join(
            path.read_text(encoding="utf-8")
            for path in Path("docs/formats").glob("*.rst")
        )
        merged_format_ids = {
            format_id
            for format_ids in FORMAT_DOC_SNIPPETS_MERGES.values()
            for format_id in format_ids
        }

        self.assertEqual(
            [
                format_id
                for format_id in FILE_FORMATS
                if format_id not in merged_format_ids
                and f"/snippets/format-features/{format_id}-features.rst" not in docs
            ],
            [],
        )
        self.assertEqual(
            [
                format_id
                for format_id in merged_format_ids
                if f"/snippets/format-features/{format_id}-features.rst" in docs
            ],
            [],
        )


class FormatFeatureBehaviorTest(SimpleTestCase):
    def test_norwegian_language_codes(self) -> None:
        for code in ("nb", "nb_NO"):
            with self.subTest(code=code):
                self.assertEqual(
                    TranslationFormat.get_language_posix_long(code), "nb_NO"
                )
                self.assertEqual(TranslationFormat.get_language_bcp_long(code), "nb-NO")
                self.assertEqual(
                    TranslationFormat.get_language_googleplay(code), "no-NO"
                )

    def test_valencian_android_language_code(self) -> None:
        # Valencian has no ISO 639-1 code and no region code, so a plain
        # Android qualifier would keep the "@" and produce a directory name
        # the resource compiler rejects.
        self.assertEqual(
            AndroidFormat.get_language_android("ca@valencia"), "b+ca+valencia"
        )
        self.assertEqual(
            AndroidFormat.get_language_filename(
                "res/values-*/strings.xml",
                AndroidFormat.get_language_code("ca@valencia"),
            ),
            "res/values-b+ca+valencia/strings.xml",
        )

    CSV_PLURAL_CONTENT: ClassVar[bytes] = (
        b'"source","target","context","source_plural_form",'
        b'"target_plural_form","id_hash"\n'
        b'"%(count)s file","","ctx","0","0","0x7fffffffffffff85"\n'
        b'"%(count)s files","%(count)s soubory","ctx","1","1",'
        b'"0x7fffffffffffff85"\n'
        b'"%(count)s files","%(count)s souboru","ctx","1","2",'
        b'"0x7fffffffffffff85"\n'
    )

    def assert_flags(
        self,
        format_class: type[TranslationFormat],
        name: str,
        content: bytes,
        expected: str,
        file_format_params: FileFormatParams | None = None,
    ) -> None:
        storage = format_class(
            NamedBytesIO(name, content), file_format_params=file_format_params
        )

        self.assertTrue(format_class.supports_flags)
        self.assertEqual(storage.content_units[0].flags, Flags(expected))

    def assert_read_only(
        self,
        format_class: type[TranslationFormat],
        name: str,
        content: bytes,
        file_format_params: FileFormatParams | None = None,
    ) -> None:
        storage = format_class(
            NamedBytesIO(name, content), file_format_params=file_format_params
        )

        self.assertTrue(format_class.supports_read_only)
        self.assertEqual(
            [unit.is_readonly() for unit in storage.content_units], [True, False]
        )

    def assert_file_flags(
        self, format_class: type[TranslationFormat], name: str, expected: str
    ) -> None:
        storage = format_class(get_test_file(name))

        self.assertTrue(format_class.supports_flags)
        self.assertEqual(storage.content_units[0].flags, Flags(expected))

    def assert_csv_plural_metadata(
        self,
        format_class: type[TranslationFormat],
        name: str,
        content: bytes,
    ) -> None:
        storage = format_class(NamedBytesIO(name, content))
        unit = storage.content_units[0]

        self.assertTrue(format_class.supports_plural)
        self.assertEqual(unit.source, "%(count)s file\x1e\x1e%(count)s files")
        self.assertEqual(
            unit.target,
            "\x1e\x1e%(count)s soubory\x1e\x1e%(count)s souboru",
        )
        self.assertEqual(unit.context, "ctx")

    @staticmethod
    def get_xlsx_content(rows: tuple[tuple[str, ...], ...]) -> bytes:
        workbook = Workbook()
        worksheet = workbook.active
        if worksheet is None:
            msg = "Workbook without an active sheet"
            raise AssertionError(msg)
        for row_index, row in enumerate(rows, start=1):
            for column_index, value in enumerate(row, start=1):
                worksheet.cell(row=row_index, column=column_index).value = value

        output = BytesIO()
        workbook.save(output)
        return output.getvalue()

    def test_csv_variant_plural_metadata(self) -> None:
        for format_class in (CSVFormat, CSVSimpleFormat, MultiCSVFormat):
            with self.subTest(format_class=format_class.format_id):
                self.assert_csv_plural_metadata(
                    format_class, "test.csv", self.CSV_PLURAL_CONTENT
                )

        self.assert_csv_plural_metadata(
            XlsxFormat,
            "test.xlsx",
            self.get_xlsx_content(
                (
                    (
                        "source",
                        "target",
                        "context",
                        "source_plural_form",
                        "target_plural_form",
                        "id_hash",
                    ),
                    ("%(count)s file", "", "ctx", "0", "0", "0x7fffffffffffff85"),
                    (
                        "%(count)s files",
                        "%(count)s soubory",
                        "ctx",
                        "1",
                        "1",
                        "0x7fffffffffffff85",
                    ),
                    (
                        "%(count)s files",
                        "%(count)s souboru",
                        "ctx",
                        "1",
                        "2",
                        "0x7fffffffffffff85",
                    ),
                )
            ),
        )

    def test_csv_variant_plural_unit_creation_is_not_supported(self) -> None:
        for format_class in (CSVFormat, CSVSimpleFormat, MultiCSVFormat, XlsxFormat):
            with self.subTest(format_class=format_class.format_id):
                self.assertTrue(format_class.supports_plural)
                self.assertFalse(format_class.supports_adding_plural_units())

        self.assertTrue(PoFormat.supports_adding_plural_units())

    def test_qt_context(self) -> None:
        storage = TS2Format(
            NamedBytesIO(
                "test.ts",
                b'<?xml version="1.0" encoding="utf-8"?>'
                b'<!DOCTYPE TS><TS version="2.0"><context>'
                b"<name>Menu</name><message>"
                b'<location filename="main.cpp" line="7"/>'
                b"<source>Open</source><translation>Otevrit</translation>"
                b"</message></context></TS>",
            )
        )
        unit = storage.content_units[0]

        self.assertTrue(TS2Format.supports_context)
        self.assertEqual(unit.context, "Menu")

    def test_unsupported_location_metadata(self) -> None:
        for format_class, name, content in (
            (
                JoomlaFormat,
                "test.ini",
                b"; main.php:7\n; Note\nHELLO=Hello\n",
            ),
            (
                GoTextFormat,
                "gotext.json",
                (
                    b'{"language":"cs","messages":[{'
                    b'"id":"Hello","message":"Hello","translation":"Ahoj",'
                    b'"translatorComment":"note","position":"main.go:7"}]}'
                ),
            ),
        ):
            with self.subTest(format_class=format_class.format_id):
                storage = format_class(NamedBytesIO(name, content))
                unit = storage.content_units[0]

                self.assertFalse(format_class.supports_location)
                self.assertEqual(unit.locations, "")
                self.assertTrue(unit.notes)

    def test_android_variant_read_only(self) -> None:
        content = (
            b'<resources><string name="locked" translatable="false">'
            b"Locked"
            b'</string><string name="open">Open</string></resources>'
        )

        for format_class in (AndroidFormat, MOKOFormat, CMPFormat):
            with self.subTest(format_class=format_class.format_id):
                self.assert_read_only(format_class, "strings.xml", content)

    def test_xliff1_variant_read_only(self) -> None:
        content = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">'
            b'<file original="app" source-language="en" target-language="cs" '
            b'datatype="plaintext"><body>'
            b'<trans-unit id="locked" translate="no">'
            b"<source>Locked</source><target>Zamceno</target>"
            b"</trans-unit>"
            b'<trans-unit id="open">'
            b"<source>Open</source><target>Otevrit</target>"
            b"</trans-unit>"
            b"</body></file></xliff>"
        )

        for format_class in (
            XliffFormat,
            PoXliffFormat,
            AppleXliffFormat,
        ):
            with self.subTest(format_class=format_class.format_id):
                self.assert_read_only(format_class, "test.xliff", content)
                self.assert_read_only(
                    format_class,
                    "test.xliff",
                    content,
                    file_format_params={"xliff_placeables": "plain"},
                )

    def test_xliff2_variant_read_only(self) -> None:
        content = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<xliff xmlns="urn:oasis:names:tc:xliff:document:2.0" '
            b'version="2.0" srcLang="en" trgLang="cs"><file id="f">'
            b'<unit id="locked" translate="no"><segment>'
            b"<source>Locked</source><target>Zamceno</target>"
            b"</segment></unit>"
            b'<unit id="open"><segment>'
            b"<source>Open</source><target>Otevrit</target>"
            b"</segment></unit>"
            b"</file></xliff>"
        )

        self.assert_read_only(Xliff2Format, "test.xliff", content)
        self.assert_read_only(
            Xliff2Format,
            "test.xliff",
            content,
            file_format_params={"xliff_placeables": "placeables"},
        )

    def test_gettext_flags(self) -> None:
        for format_class in (PoFormat, PoMonoFormat):
            with self.subTest(format_class=format_class.format_id):
                self.assert_file_flags(
                    format_class, "cs.po", "c-format, max-length:100"
                )

    def test_qt_flags(self) -> None:
        self.assert_file_flags(TS2Format, "cs.ts", "c-format, max-length:100")

    def test_xliff1_variant_flags(self) -> None:
        content = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">'
            b'<file original="Localizable.strings" source-language="en" '
            b'target-language="cs" datatype="plaintext"><body>'
            b'<trans-unit id="hello" weblate-flags="c-format">'
            b"<source>Hello</source><target>Ahoj</target>"
            b"</trans-unit></body></file></xliff>"
        )

        for format_class, expected, params in (
            (XliffFormat, "c-format", {"xliff_placeables": "plain"}),
            (XliffFormat, "c-format, xml-text", {"xliff_placeables": "placeables"}),
            (PoXliffFormat, "c-format", {"xliff_placeables": "plain"}),
            (AppleXliffFormat, "c-format", {"xliff_placeables": "plain"}),
        ):
            with self.subTest(format_class=format_class.format_id, params=params):
                self.assert_flags(
                    format_class,
                    "test.xliff",
                    content,
                    expected,
                    file_format_params=cast("FileFormatParams", params),
                )

    def test_xliff2_segment_flags(self) -> None:
        content = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<xliff xmlns="urn:oasis:names:tc:xliff:document:2.0" '
            b'version="2.0" srcLang="en" trgLang="cs">'
            b'<file id="f"><unit id="hello">'
            b'<segment weblate-flags="c-format">'
            b"<source>Hello</source><target>Ahoj</target>"
            b"</segment></unit></file></xliff>"
        )

        self.assert_flags(
            Xliff2Format,
            "test.xliff",
            content,
            "c-format",
            file_format_params={"xliff_placeables": "plain"},
        )
        self.assert_flags(
            Xliff2Format,
            "test.xliff",
            content,
            "c-format, xml-text",
            file_format_params={"xliff_placeables": "placeables"},
        )

    def test_resx_flags(self) -> None:
        self.assert_file_flags(RESXFormat, "cs.resx", "c-format, max-length:100")

    def test_flat_xml_flags(self) -> None:
        self.assert_flags(
            FlatXMLFormat,
            "test.xml",
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<root><str key="hello" weblate-flags="c-format">Hello</str></root>',
            "c-format",
        )

    def test_resource_dictionary_flags(self) -> None:
        self.assert_flags(
            ResourceDictionaryFormat,
            "test.xaml",
            b"<ResourceDictionary "
            b'xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" '
            b'xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml" '
            b'xmlns:system="clr-namespace:System;assembly=mscorlib">'
            b'<system:String x:Key="hello" weblate-flags="c-format">'
            b"Hello"
            b"</system:String>"
            b"</ResourceDictionary>",
            "c-format",
        )

    def test_stringsdict_does_not_support_xml_flags(self) -> None:
        content = (
            Path(TEST_STRINGSDICT)
            .read_bytes()
            .replace(
                b"<string>Hello, world!\n</string>",
                b'<string weblate-flags="c-format">Hello, world!\n</string>',
            )
        )
        storage = StringsdictFormat(NamedBytesIO("test.stringsdict", content))

        self.assertFalse(StringsdictFormat.supports_flags)
        self.assertEqual(storage.content_units[0].flags, Flags(""))

    def test_android_variant_flags(self) -> None:
        content = (
            b'<?xml version="1.0" encoding="utf-8"?>\n'
            b'<resources><string name="hello" weblate-flags="c-format">'
            b"Hello"
            b"</string></resources>"
        )

        for format_class in (AndroidFormat, MOKOFormat, CMPFormat):
            with self.subTest(format_class=format_class.format_id):
                self.assert_flags(format_class, "strings.xml", content, "c-format")

    def test_tbx_flags(self) -> None:
        self.assert_flags(
            TBXFormat,
            "test.tbx",
            b'<?xml version="1.0"?>'
            b'<martif type="TBX"><martifHeader><fileDesc><sourceDesc>'
            b"<p>Weblate</p>"
            b"</sourceDesc></fileDesc></martifHeader><text><body>"
            b'<termEntry weblate-flags="terminology">'
            b'<langSet xml:lang="en"><tig><term>hello</term></tig></langSet>'
            b'<langSet xml:lang="cs"><tig><term>ahoj</term></tig></langSet>'
            b"</termEntry></body></text></martif>",
            "terminology",
        )


class AutoLoadTest(SimpleTestCase):
    @staticmethod
    def get_existing_units_probe() -> Iterable[Unit]:
        msg = "existing units should not be loaded"
        raise AssertionError(msg)

    def single_test(self, filename, fileclass) -> None:
        store = try_load(
            filename,
            Path(filename).read_bytes(),
            None,
            None,
            is_template=fileclass.monolingual is None or fileclass.monolingual,
        )
        self.assertIsInstance(store, fileclass)
        self.assertEqual(fileclass, detect_filename(filename))

    def test_existing_units_not_loaded_for_po(self) -> None:
        store = try_load(
            TEST_PO,
            Path(TEST_PO).read_bytes(),
            PoFormat,
            None,
            existing_units=self.get_existing_units_probe,
        )

        self.assertIsInstance(store, PoFormat)

    def test_existing_units_not_loaded_for_csv(self) -> None:
        store = try_load(
            TEST_CSV,
            Path(TEST_CSV).read_bytes(),
            CSVFormat,
            None,
            existing_units=self.get_existing_units_probe,
        )

        self.assertIsInstance(store, CSVFormat)

    def test_detect_android(self) -> None:
        self.assertEqual(AndroidFormat, detect_filename("foo/bar/strings_baz.xml"))

    def test_po(self) -> None:
        self.single_test(TEST_PO, PoFormat)
        self.single_test(TEST_POT, PoFormat)

    def test_json(self) -> None:
        self.single_test(TEST_JSON, JSONFormat)

    def test_mdx(self) -> None:
        self.single_test(TEST_MDX, MDXFormat)

    def test_php(self) -> None:
        self.single_test(TEST_PHP, PhpFormat)

    def test_properties(self) -> None:
        self.single_test(TEST_PROPERTIES, PropertiesFormat)

    def test_joomla(self) -> None:
        self.single_test(TEST_JOOMLA, JoomlaFormat)

    def test_android(self) -> None:
        self.single_test(TEST_ANDROID, AndroidFormat)

    def test_xliff(self) -> None:
        self.single_test(TEST_XLIFF, XliffFormat)

    def do_test_xliff_conversion_upload(self, filename: str):
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<xliff version="1.1">'
            '<file original="file" source-language="en" datatype="plaintext">'
            '<body><trans-unit id="amp">'
            "<source>Source &amp; translation</source>"
            "<target>Zdroj &amp; překlad</target>"
            "</trans-unit></body></file></xliff>"
        ).encode()

        native_store = try_load(filename, content, XliffFormat, None)
        self.assertIsInstance(native_store.content_units[0], RichXliffUnit)
        self.assertEqual(
            native_store.content_units[0].source, "Source &amp; translation"
        )
        conversion_store = try_load(filename, content, JSONFormat, None)
        self.assertIsInstance(conversion_store, XliffFormat)
        return conversion_store

    def test_xliff_conversion_upload_with_plain_placeables(self) -> None:
        conversion_store = self.do_test_xliff_conversion_upload("test.xliff")
        self.assertIsInstance(conversion_store.content_units[0], XliffUnit)
        unit = conversion_store.content_units[0]
        self.assertEqual(unit.source, "Source & translation")
        self.assertNotIn("xml-text", unit.flags)

    def test_xliff_conversion_upload_with_placeables(self) -> None:
        conversion_store = self.do_test_xliff_conversion_upload("test.mxliff")
        self.assertIsInstance(conversion_store.content_units[0], RichXliffUnit)
        unit = conversion_store.content_units[0]
        self.assertEqual(unit.source, "Source &amp; translation")
        self.assertIn("xml-text", unit.flags)

    def test_resx(self) -> None:
        self.single_test(TEST_RESX, RESXFormat)

    def test_yaml(self) -> None:
        self.single_test(TEST_YAML, YAMLFormat)

    def test_ruby_yaml(self) -> None:
        self.single_test(TEST_RUBY_YAML, RubyYAMLFormat)

    def test_content(self) -> None:
        """Test content based guess from ttkit."""
        data = Path(TEST_PO).read_bytes()

        handle = BytesIO(data)
        store: AutodetectFormat = AutodetectFormat(handle)
        self.assertIsInstance(store, AutodetectFormat)
        self.assertIsInstance(store.store, pofile)

    def test_get_class(self) -> None:
        """Test that each format can properly load its store class."""
        for format_class in FILE_FORMATS.values():
            if issubclass(format_class, TTKitFormat):
                format_class.get_class()

    def test_encoding_loader_defaults(self) -> None:
        """Encoding fallback should come from parameter defaults, not loader order."""
        self.assertEqual(get_encoding_param("strings", {}), "utf-8")
        self.assertEqual(get_encoding_param("properties", {}), "iso-8859-1")
        self.assertEqual(get_encoding_param("gwt", {}), "utf-8")
        self.assertEqual(
            get_encoding_param("properties", {"strings_encoding": "utf-16"}),
            "iso-8859-1",
        )
        self.assertIsNone(
            get_encoding_param("xwiki-fullpage", {"strings_encoding": "utf-16"})
        )

    def test_encoding_null_uses_default(self) -> None:
        """Explicit null encoding params should behave like unset values."""
        self.assertEqual(
            get_encoding_param(
                "properties",
                cast("FileFormatParams", {"properties_encoding": None}),
            ),
            "iso-8859-1",
        )
        self.assertEqual(
            get_encoding_param("csv", cast("FileFormatParams", {"csv_encoding": None})),
            "auto",
        )
        self.assertEqual(
            get_encoding_param("properties", {"properties_encoding": "iso-8859-1"}),
            "iso-8859-1",
        )


class FormatTestCase(BaseTestCase, TempDirMixin):
    def setUp(self) -> None:
        super().setUp()
        self.create_temp()

    def tearDown(self) -> None:
        self.remove_temp()
        super().tearDown()


class BaseFormatTest(FormatTestCase, ABC):
    FILE = TEST_PO
    BASE = TEST_POT
    TEMPLATE: str | None = None
    MIME = "text/x-gettext-catalog"
    EXT = "po"
    COUNT = 4
    MATCH: str | bytes | None = "msgid_plural"
    MASK = "po/*.po"
    EXPECTED_PATH = "po/cs_CZ.po"
    FIND = "Hello, world!\n"
    FIND_CONTEXT = ""
    FIND_MATCH = "Ahoj světe!\n"
    NEW_UNIT_MATCH: str | bytes | tuple[bytes, ...] | tuple[str, ...] | None = (
        b'\nmsgctxt "key"\nmsgid "Source string"\n'
    )
    NEW_UNIT_KEY = "key"
    NEW_UNIT_TARGET: str | list[str] | None = None
    SUPPORTS_FLAG = True
    SUPPORTS_NOTES = True
    NOTE_FOR_TEST = "template note for test"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "c-format, max-length:100"
    EDIT_OFFSET = 0
    EDIT_TARGET: ClassVar[str | list[str]] = "Nazdar, svete!\n"
    MONOLINGUAL = False
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {}

    @property
    @abstractmethod
    def format_class(self) -> type[TranslationFormat]:
        raise NotImplementedError

    @contextmanager
    def temporary_file_format_param(
        self, key: FileFormatParamKey, value: str | int | bool
    ) -> Generator[None, None, None]:
        """Temporarily set a file format parameter for the duration of the context."""
        if key in self.FILE_FORMAT_PARAMS:
            previous: str | int | bool = self.FILE_FORMAT_PARAMS[key]
            self.FILE_FORMAT_PARAMS[key] = value
            try:
                yield
            finally:
                self.FILE_FORMAT_PARAMS[key] = previous
        else:
            self.FILE_FORMAT_PARAMS[key] = value
            try:
                yield
            finally:
                self.FILE_FORMAT_PARAMS.pop(key, None)

    def parse_file(self, filename: str | IO[bytes], template: str | None = None):
        if self.MONOLINGUAL:
            return self.format_class(
                filename,
                template_store=self.format_class(
                    template or self.TEMPLATE or filename,
                    is_template=True,
                    file_format_params=self.FILE_FORMAT_PARAMS,
                ),
                file_format_params=self.FILE_FORMAT_PARAMS,
            )
        return self.format_class(filename, file_format_params=self.FILE_FORMAT_PARAMS)

    def test_parse(self) -> None:
        storage = self.parse_file(self.FILE)
        self.assertEqual(len(storage.all_units), self.COUNT)
        self.assertEqual(storage.mimetype(), self.MIME)
        self.assertEqual(storage.extension(), self.EXT)

    def _test_save(self, edit=None):
        # Read test content
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Parse test file
        storage = self.parse_file(testfile)

        if edit:
            units = storage.all_units
            units[self.EDIT_OFFSET].set_target(edit)

        # Save test file
        storage.save()

        # Read new content
        newdata = Path(testfile).read_bytes()

        # Check if content matches
        if edit:
            with self.assertRaises(AssertionError):
                self.assert_same(newdata, testdata)
        else:
            self.assert_same(newdata, testdata)
        return newdata

    def test_save(self) -> None:
        self._test_save()

    def test_edit(self) -> None:
        self._test_save(self.EDIT_TARGET)

    def test_edit_stored_content(self) -> None:
        storage = self.parse_file(self.FILE)
        unit = storage.all_units[self.EDIT_OFFSET]
        original = read_stored_content(unit)
        unit.set_target(self.EDIT_TARGET)
        unit.set_state(STATE_TRANSLATED)
        self.assertEqual(unit.target, get_string(self.EDIT_TARGET))
        self.assertNotEqual(read_stored_content(unit), original)

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        """
        Content aware comparison.

        This can be implemented in subclasses to implement content aware comparing of
        translation files.
        """
        self.maxDiff = None
        self.assertEqual(testdata.decode().strip(), newdata.decode().strip())

    def assert_no_notes(self, unit) -> None:
        """Assert that the underlying unit(s) do not have any notes."""
        if not isinstance(unit, MultiUnit):
            self.assertEqual(unit.unit.getnotes().strip(), "")
        else:
            # Assume this is a multi-unit. Will fail otherwise.
            for subunit in unit.units:
                self.assertEqual(subunit.unit.getnotes(), "")

    def test_find(self) -> None:
        storage = self.parse_file(self.FILE)
        unit, add = storage.find_unit(self.FIND_CONTEXT, self.FIND)
        self.assertFalse(add)
        if self.COUNT == 0:
            self.assertIsNone(unit)
        else:
            self.assertIsNotNone(unit)
            self.assertEqual(unit.target, self.FIND_MATCH)

    def test_add(self) -> None:
        self.assertTrue(
            self.format_class.is_valid_base_for_new(
                self.BASE, True, file_format_params=self.FILE_FORMAT_PARAMS
            )
        )
        out = os.path.join(self.tempdir, f"test.{self.EXT}")
        self.format_class.add_language(
            out,
            Language.objects.get(code="cs"),
            self.BASE,
            file_format_params=self.FILE_FORMAT_PARAMS,
        )
        self.parse_file(out)  # check the parser agrees that the new file is valid.
        if self.MATCH is None:
            self.assertTrue(os.path.isdir(out))
        else:
            mode = "rb" if isinstance(self.MATCH, bytes) else "r"
            with open(out, mode, encoding=None if "b" in mode else "utf-8") as handle:
                data = handle.read()
            self.assertIn(self.MATCH, data)

    def test_get_language_filename(self) -> None:
        self.assertEqual(
            self.format_class.get_language_filename(
                self.MASK, self.format_class.get_language_code("cs_CZ")
            ),
            self.EXPECTED_PATH,
        )

    def test_new_unit(self) -> None:
        if not self.format_class.can_add_unit:
            self.skipTest("Not supported")
        # Read test content
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, f"test.{self.EXT}")

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Parse test file
        storage = self.parse_file(testfile, template=testfile)
        if self.MONOLINGUAL:
            # Add to template for monolingual (it is the same file, just different object)
            storage = storage.template_store

        # Add new unit
        storage.new_unit(self.NEW_UNIT_KEY, "Source string", self.NEW_UNIT_TARGET)
        storage.save()

        # Read new content
        newdata = Path(testfile).read_bytes()

        # Check if content matches
        if isinstance(self.NEW_UNIT_MATCH, tuple):
            for match in self.NEW_UNIT_MATCH:
                self.assertIn(match, newdata)
        else:
            self.assertIn(self.NEW_UNIT_MATCH, newdata)

    def test_flags(self) -> None:
        """
        Check flags on corresponding translatable units.

        If `EXPECTED_FLAGS` is a string instead of a list, check the first units.
        """
        units = self.parse_file(self.FILE).content_units
        if isinstance(self.EXPECTED_FLAGS, list):
            expected_list = self.EXPECTED_FLAGS
        else:
            expected_list = [self.EXPECTED_FLAGS]
        for i, expected_flag in enumerate(expected_list):
            unit = units[i]
            self.assertEqual(unit.flags, Flags(expected_flag))

    def test_add_monolingual(self) -> None:
        """
        Test for adding monolingual based on the template.

        This is used when Weblate is translating string not present in the translation
        in Translation.update_units().
        """
        if not self.MONOLINGUAL or not self.format_class.can_add_unit:
            self.skipTest("Not supported")

        temp_dir = Path(self.tempdir)
        template_file = temp_dir / f"test.tmpl.{self.EXT}"
        main_file = temp_dir / f"test.{self.EXT}"

        # Monolingual formats copy() template units when adding a translation.
        #
        # The use of copy() (instead of deepcopy()) can result in unintended
        # structural sharing for some formats (notably XML based formats that
        # store a DOM tree internally, e.g. AndroidFormat).
        #
        # This structural sharing can lead to mutations leaking back to the
        # template unit. In the context of this test, `removenotes()` leaks back
        # to the template.
        #
        # Unfortunately, we must accept this structural sharing for performance
        # reasons, see:
        # https://github.com/WeblateOrg/weblate/pull/11937#discussion_r1662166224
        # (a probably better alternative would be to fix and use
        # `buildFromUnit` in ttkit).
        #
        # It turns out, that in practice, the modifications from the structural
        # sharing do not actually impact Weblate's observable behavior.
        # This is likely because it round trips through files.
        #
        # We mimic the file round-tripping behavior in this test.

        # Create the template under test with a single string
        shutil.copy(self.FILE, template_file)
        template_storage = self.format_class(
            template_file, is_template=True, file_format_params=self.FILE_FORMAT_PARAMS
        )
        template_unit = template_storage.new_unit(self.NEW_UNIT_KEY, "Source string")
        if self.SUPPORTS_NOTES:
            template_unit.unit.addnote(self.NOTE_FOR_TEST)
        template_storage.save()

        template_content = template_file.read_text()

        # Add a new language and translate the new string.
        self.format_class.add_language(
            main_file,
            Language.objects.get(code="cs"),
            self.BASE,
            file_format_params=self.FILE_FORMAT_PARAMS,
        )
        target_storage = self.parse_file(
            main_file.as_posix(), template=template_file.as_posix()
        )
        target_unit, add = target_storage.find_unit(self.NEW_UNIT_KEY, "Source string")
        self.assertTrue(add)

        # This is what Translation.update_units() does
        target_storage.add_unit(target_unit)
        target_unit.set_target("Translated string (CS)")
        # Note: Explanations are currently ignored by most of the formats
        target_unit.set_explanation("Explanation")
        target_unit.set_source_explanation("Source explanation")
        # The approved state is saved by a few formats
        target_unit.set_state(STATE_APPROVED)
        target_storage.save()

        # Eagerly check that the target unit does not have notes.
        # This is the point where checking that the template unit still has the
        # notes would potentially fail (depending on the exact format).
        self.assert_no_notes(target_unit)

        # Template should not change now
        template_storage.save()
        self.assertEqual(template_file.read_text(), template_content)

        # Reload the storage to check notes were correctly written.
        target_storage = self.parse_file(
            main_file.as_posix(), template=template_file.as_posix()
        )
        target_unit, add = target_storage.find_unit(self.NEW_UNIT_KEY, "Source string")
        self.assertFalse(add)
        self.assertEqual(target_unit.target, "Translated string (CS)")

        if self.SUPPORTS_NOTES:
            # Check we get the aggregated notes through the unit wrapper:
            # We always (additionally) display the template notes to the user
            # (if they are different from the target unit notes).
            self.assertEqual(target_unit.notes.strip(), self.NOTE_FOR_TEST)

        # Check there are no notes on the underlying unit.
        self.assert_no_notes(target_unit)


class XMLMixin(SimpleTestCase):
    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertXMLEqual(newdata.decode(), testdata.decode())


class PoFormatPreviousSourceTest(SimpleTestCase):
    def test_translated_state_clears_cached_previous_metadata(self) -> None:
        storage = PoFormat(
            NamedBytesIO(
                "test.po",
                b"#, fuzzy\n"
                b'#| msgctxt "old context"\n'
                b'#| msgid "old source"\n'
                b'msgctxt "new context"\n'
                b'msgid "new source"\n'
                b'msgstr "target"\n',
            )
        )
        unit = storage.content_units[0]

        self.assertEqual(unit.previous_source, "old source")

        unit.set_state(STATE_TRANSLATED)

        self.assertEqual(unit.previous_source, "")
        self.assertNotIn("#|", str(unit.unit))


class LineNumberTest(SimpleTestCase):
    def test_line_number(self) -> None:
        storage = PoFormat(TEST_PO)
        self.assertEqual(storage.content_units[0].line_number, 16)

    def test_line_number_unsupported_format(self) -> None:
        storage: TranslationFormat = JSONFormat(TEST_JSON)
        self.assertIsNone(storage.content_units[0].line_number)


class LineNumberSupportTest(SimpleTestCase):
    def test_format_support_flag(self) -> None:
        for format_class in (PoFormat, PoMonoFormat, PropertiesFormat, CSVFormat):
            with self.subTest(format_class=format_class):
                self.assertTrue(format_class.supports_line_number)
        self.assertFalse(JSONFormat.supports_line_number)
        self.assertFalse(XlsxFormat.supports_line_number)


class ContributorCommentsTest(SimpleTestCase):
    def test_modes(self) -> None:
        for format_class in (PoFormat, PoMonoFormat):
            for mode in ("none", "gettext", "spdx"):
                with self.subTest(format_class=format_class, mode=mode):
                    store = format_class(
                        BytesIO(b'msgid ""\nmsgstr "MIME-Version: 1.0\\n"\n'),
                        file_format_params={
                            "po_contributor_comments": mode,
                            "po_set_last_translator": False,
                        },
                    )
                    self.assertEqual(
                        store.update_contributor("Jane <jane@example.com>"),
                        mode != "none",
                    )
                    notes = store.store.header().getnotes("translator")
                    self.assertEqual("Jane" in notes, mode != "none")
                    self.assertEqual("SPDX-FileCopyrightText:" in notes, mode == "spdx")
                    self.assertNotIn("Last-Translator", store.store.parseheader())

    def test_disabled_by_default(self) -> None:
        store = PoFormat(BytesIO(b'msgid ""\nmsgstr "MIME-Version: 1.0\\n"\n'))
        self.assertFalse(store.update_contributor("Jane <jane@example.com>"))

    def test_anonymous(self) -> None:
        store = PoFormat(
            BytesIO(b'msgid ""\nmsgstr "MIME-Version: 1.0\\n"\n'),
            file_format_params={"po_contributor_comments": "spdx"},
        )
        before = bytes(store.store)
        self.assertFalse(store.update_contributor("Anonymous <noreply@weblate.org>"))
        self.assertEqual(bytes(store.store), before)


class PoFormatTest(BaseFormatTest):
    format_class = PoFormat
    EDIT_OFFSET = 1

    def test_add_encoding(self) -> None:
        out = os.path.join(self.tempdir, "test.po")
        self.format_class.add_language(
            out, Language.objects.get(code="cs"), TEST_POT_UNICODE
        )
        data = Path(out).read_text(encoding="utf-8")
        self.assertIn("Michal Čihař", data)

    def load_plural(self, filename: str) -> Plural:
        with open(filename, "rb") as handle:
            store = self.parse_file(handle)
            return store.get_plural(Language.objects.get(code="he"))

    def test_plurals(self) -> None:
        self.assertEqual(
            self.load_plural(TEST_HE_CLDR).formula,
            "(n == 1) ? 0 : ((n == 2) ? 1 : ((n > 10 && n % 10 == 0) ? 2 : 3))",
        )
        self.assertEqual(
            self.load_plural(TEST_HE_CUSTOM).formula,
            "(n == 1) ? 0 : ((n == 2) ? 1 : ((n == 10) ? 2 : 3))",
        )
        self.assertEqual(self.load_plural(TEST_HE_SIMPLE).formula, "(n != 1)")
        self.assertEqual(
            self.load_plural(TEST_HE_THREE).formula, "n==1 ? 0 : n==2 ? 2 : 1"
        )

    def test_msgmerge(self) -> None:
        test_file = os.path.join(self.tempdir, "test.po")
        Path(test_file).write_text("", encoding="utf-8")

        # Test file content is updated
        self.format_class.update_bilingual(test_file, TEST_POT)
        self.assertEqual(Path(test_file).stat().st_size, 340)

        # Backup flag is not compatible with others
        with self.assertRaises(UpdateError):
            self.format_class.update_bilingual(
                test_file, TEST_POT, args=["--backup=none"]
            )
        self.assertEqual(Path(test_file).stat().st_size, 340)

        # Test warning in output (used Unicode POT file without charset specified)
        with self.assertRaises(UpdateError):
            self.format_class.update_bilingual(test_file, TEST_POT_UNICODE)
        self.assertEqual(Path(test_file).stat().st_size, 340)

    def test_msgmerge_updates_header_after_messages(self) -> None:
        filename = Path(self.tempdir) / "test.po"
        store = self.format_class(TEST_PO).store
        last_translator = store.parseheader()["Last-Translator"]
        header, message = store.units[:2]
        store.units = [message, header]
        filename.write_bytes(bytes(store))

        language_team = "Czech <https://example.com/projects/test/new/cs/>"
        self.format_class.update_bilingual(
            str(filename), TEST_POT, language_team=language_team
        )

        headers = self.format_class(filename).store.parseheader()
        self.assertEqual(headers["Language-Team"], language_team)
        self.assertEqual(headers["Last-Translator"], last_translator)

    def test_obsolete(self) -> None:
        # Test adding unit matching obsolete one
        storage = self.format_class(TEST_PO)
        # Remove duplicate entry
        unit = storage.all_units[0]
        self.assertEqual(unit.source, "Hello, world!\n")
        storage.delete_unit(unit.unit)

        # Verify it is not present
        handle = BytesIO()
        storage.save_content(handle)
        content = handle.getvalue().decode()
        self.assertNotIn('\nmsgid "Hello, world!\\n"', content)

        # Add unit back, it should now overwrite obsolete one
        storage.add_unit(unit)

        # Verify it is properly added
        handle = BytesIO()
        storage.save_content(handle)
        content = handle.getvalue().decode()
        self.assertIn('\nmsgid "Hello, world!\\n"', content)
        self.assertNotIn('\n#~ msgid "Hello, world!\\n"', content)

    def test_remove_obsolete_on_save(self) -> None:
        test_file = os.path.join(self.tempdir, "obsolete.po")
        Path(test_file).write_text(
            Path(TEST_PO).read_text(encoding="utf-8")
            + '\n#~ msgid "Obsolete string"\n#~ msgstr "Zastaraly retezec"\n',
            encoding="utf-8",
        )

        storage = self.format_class(
            test_file, file_format_params={"po_remove_obsolete": True}
        )
        storage.save()

        content = Path(test_file).read_text(encoding="utf-8")
        self.assertNotIn("#~ msgid", content)

    def test_remove_obsolete_units(self) -> None:
        storage = self.format_class(TEST_PO)

        self.assertTrue(self.format_class.supports_remove_obsolete_units)
        self.assertEqual(storage.remove_obsolete_units(), [])
        self.assertIsNone(storage.remove_obsolete_units())

        handle = BytesIO()
        storage.save_content(handle)
        content = handle.getvalue().decode()
        self.assertNotIn("#~ msgid", content)

    def test_new_unit_plural(self) -> None:
        # Read test content
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, f"test.{self.EXT}")

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Parse test file
        storage = self.parse_file(testfile)

        # Add new unit
        storage.new_unit(
            "",
            ["Source singular", "Source plural"],
            ["Překlad 1", "Překlad 2", "Překlad 3"],
        )
        storage.new_unit("OTHER", ["Other singular", "Other plural"], ["", "", ""])
        storage.save()

        # Read new content
        newdata = Path(testfile).read_text(encoding="utf-8")

        # Check if content matches
        self.assertIn(
            """msgid "Source singular"
msgid_plural "Source plural"
msgstr[0] "Překlad 1"
msgstr[1] "Překlad 2"
msgstr[2] "Překlad 3"
""",
            newdata,
        )
        self.assertIn(
            """msgctxt "OTHER"
msgid "Other singular"
msgid_plural "Other plural"
msgstr[0] ""
msgstr[1] ""
msgstr[2] ""
""",
            newdata,
        )


class PoMonoFormatTest(BaseFormatTest):
    format_class = PoMonoFormat
    EDIT_OFFSET = 1
    MONOLINGUAL = True
    NEW_UNIT_MATCH: str | bytes | tuple[bytes, ...] | tuple[str, ...] | None = (
        b'\nmsgid "key"\nmsgstr "Source string"\n'
    )
    FIND = "Hello, world!\n"
    FIND_CONTEXT = "Hello, world!\n"

    def test_new_unit_plural(self) -> None:
        # Read test content
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, f"test.{self.EXT}")

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Parse test file
        storage = self.parse_file(testfile, template=testfile).template_store

        # Add new unit
        storage.new_unit("key", ["Source singular", "Source plural"])
        storage.new_unit("OTHER_SINGULAR", ["Other singular", "Other plural"])
        storage.save()

        # Read new content
        newdata = Path(testfile).read_text(encoding="utf-8")

        # Check if content matches
        self.assertIn(
            """msgid "key"
msgid_plural "key_plural"
msgstr[0] "Source singular"
msgstr[1] "Source plural"
""",
            newdata,
        )
        self.assertIn(
            """msgid "OTHER_SINGULAR"
msgid_plural "OTHER_PLURAL"
msgstr[0] "Other singular"
msgstr[1] "Other plural"
""",
            newdata,
        )


class PropertiesFormatTest(BaseFormatTest):
    format_class: type[TranslationFormat] = PropertiesFormat
    FILE = TEST_PROPERTIES
    MIME = "text/plain"
    COUNT = 12
    EXT = "properties"
    MASK = "java/swing_messages_*.properties"
    EXPECTED_PATH = "java/swing_messages_cs_CZ.properties"
    FIND = "IGNORE"
    FIND_CONTEXT = "IGNORE"
    FIND_MATCH = "Ignore"
    MATCH = "\n"
    NEW_UNIT_MATCH = b"\nkey=Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertEqual(
            (newdata).strip().splitlines(),
            (testdata).strip().splitlines(),
        )


class CatkeysFormatTest(BaseFormatTest):
    format_class = CatkeysFormat
    FILE = TEST_CATKEYS
    BASE = TEST_CATKEYS
    MIME = "text/x-catkeys"
    EXT = "catkeys"
    COUNT = 2
    MATCH = "\tczech\tx-vnd.Haiku-PackageInstaller\t"
    MASK = "*.catkeys"
    EXPECTED_PATH = "cs_CZ.catkeys"
    FIND = "none"
    FIND_CONTEXT = "PackageView"
    FIND_MATCH = "není"
    NEW_UNIT_MATCH = b"Source string\tNewSource\t\tTarget string\n"
    NEW_UNIT_KEY = "NewSource"
    # Untranslated units are omitted by newer translate-toolkit versions.
    NEW_UNIT_TARGET = "Target string"
    SUPPORTS_FLAG = False
    SUPPORTS_NOTES = True
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    EDIT_OFFSET = 0
    EDIT_TARGET: ClassVar[str | list[str]] = "není"
    MONOLINGUAL = False

    def test_get_language_filename(self) -> None:
        self.assertEqual(
            self.format_class.get_language_filename(
                self.MASK, self.format_class.get_language_code("cs_CZ")
            ),
            self.EXPECTED_PATH,
        )

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        # For catkeys, ignore the hash in the header line as it may change
        new_lines = newdata.decode().strip().split("\n")
        test_lines = testdata.decode().strip().split("\n")

        # Compare header lines but ignore the hash (last field)
        if new_lines and test_lines:
            new_header = new_lines[0].split("\t")
            test_header = test_lines[0].split("\t")
            if len(new_header) >= 4 and len(test_header) >= 4:
                # Compare first 3 fields, ignore the hash (4th field)
                self.assertEqual(new_header[:3], test_header[:3])
                # Compare the rest of the lines
                self.assertEqual(new_lines[1:], test_lines[1:])
            else:
                # Fallback to normal comparison
                self.assertEqual(testdata.decode().strip(), newdata.decode().strip())
        else:
            # Fallback to normal comparison
            self.assertEqual(testdata.decode().strip(), newdata.decode().strip())

    def test_comment_as_description(self) -> None:
        storage = self.format_class(
            NamedBytesIO(
                "test.catkeys",
                b"1\tenglish\tapplication\t12345678\n"
                b"source\tcontext\tremarks\ttarget\n",
            )
        )
        unit = storage.content_units[0]

        self.assertTrue(self.format_class.supports_descriptions)
        self.assertTrue(self.format_class.supports_context)
        self.assertFalse(self.format_class.supports_explanation)
        self.assertEqual(unit.context, "context")
        self.assertEqual(unit.notes, "remarks")
        self.assertEqual(unit.explanation, "")


class GWTFormatTest(BaseFormatTest):
    format_class = GWTFormat
    FILE = TEST_GWT
    MIME = "text/plain"
    COUNT = 1
    EXT = "properties"
    MASK = "gwt/gwt_*.properties"
    EXPECTED_PATH = "gwt/gwt_cs_CZ.properties"
    FIND = "cartItems"
    FIND_CONTEXT = "cartItems"
    FIND_MATCH = (
        "There is {0,number} item in your cart.\x1e\x1e"
        "There are {0,number} items in your cart."
    )
    EDIT_TARGET: ClassVar[str | list[str]] = [
        "There is {0,number} good in your cart.",
        "There are {0,number} goods in your cart.",
    ]
    MATCH = "\n"
    NEW_UNIT_MATCH = b"\nkey=Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    BASE = ""
    MONOLINGUAL = True

    # GWTFormat uses a proppluralunit under the hood which does not support
    # `removenotes()`.
    # https://github.com/translate/translate/blob/7ecba141b535572de75616ddb5f78afb41c2b7b2/translate/storage/properties.py#L578
    SUPPORTS_NOTES = False

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertEqual(
            (newdata).strip().splitlines(),
            (testdata).strip().splitlines(),
        )


class JoomlaFormatTest(BaseFormatTest):
    format_class = JoomlaFormat
    FILE = TEST_JOOMLA
    MIME = "text/plain"
    COUNT = 4
    EXT = "ini"
    MASK = "joomla/*.ini"
    EXPECTED_PATH = "joomla/cs_CZ.ini"
    MATCH = "\n"
    FIND = "HELLO"
    FIND_CONTEXT = "HELLO"
    FIND_MATCH = 'Ahoj "světe"!\n'
    NEW_UNIT_MATCH = b'\nkey="Source string"\n'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True


class JSONFormatTest(BaseFormatTest):
    format_class = JSONFormat
    FILE = TEST_JSON
    MIME = "application/json"
    COUNT = 4
    EXT = "json"
    MASK = "json/*.json"
    EXPECTED_PATH = "json/cs_CZ.json"
    MATCH = "{}\n"
    BASE = ""
    NEW_UNIT_MATCH = b'\n    "Source string": ""\n'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertJSONEqual(newdata.decode(), testdata.decode())


class JSONNestedFormatTest(JSONFormatTest):
    format_class = JSONNestedFormat
    FILE = TEST_NESTED_JSON
    COUNT = 4
    MASK = "json-nested/*.json"
    EXPECTED_PATH = "json-nested/cs_CZ.json"
    FIND_CONTEXT = "weblate.hello"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    NEW_UNIT_MATCH = b'\n    "key": "Source string"\n'
    SUPPORTS_NOTES = False


class WebExtensionJSONFormatTest(JSONFormatTest):
    format_class = WebExtensionJSONFormat
    FILE = TEST_WEBEXT_JSON
    COUNT = 4
    MASK = "webextension/_locales/*/messages.json"
    EXPECTED_PATH = "webextension/_locales/cs_CZ/messages.json"
    FIND_CONTEXT = "hello"
    NEW_UNIT_MATCH = b'\n    "key": {\n        "message": "Source string"\n    }\n'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = [
        "placeholders:$URL$,case-insensitive",
        "placeholders:$COUNT$,case-insensitive",
    ]
    MONOLINGUAL = True

    def test_multiple_placeholder_flags(self) -> None:
        testfile = os.path.join(self.tempdir, "test-webext-multiple.json")
        Path(testfile).write_text(
            """{
  "hello": {
    "message": "Hello $URL$ and $COUNT$",
    "description": "Description",
    "placeholders": {
      "url": {
        "content": "$1",
        "example": "https://example.com"
      },
      "count": {
        "content": "$2",
        "example": "2"
      }
    }
  }
}
""",
            encoding="utf-8",
        )

        unit = self.parse_file(testfile).content_units[0]
        self.assertEqual(
            unit.flags, Flags("placeholders:$URL$:$COUNT$,case-insensitive")
        )


class GoI18NV1JSONFormatTest(JSONFormatTest):
    format_class = GoI18JSONFormat
    FILE = TEST_GO18N_V1_JSON
    COUNT = 4
    MASK = "go-i18n-json/*.json"
    EXPECTED_PATH = "go-i18n-json/cs_CZ.json"
    FIND_CONTEXT = "hello"
    MATCH = "[]\n"
    NEW_UNIT_MATCH = (
        b'{\n        "id": "key",\n        "translation": "Source string"\n    }\n'
    )
    MONOLINGUAL = True


class GoI18NV2JSONFormatTest(JSONFormatTest):
    format_class = GoI18V2JSONFormat
    FILE = TEST_GO18N_V2_JSON
    COUNT = 4
    MASK = "go-i18n-json-v2/*.json"
    EXPECTED_PATH = "go-i18n-json-v2/cs_CZ.json"
    FIND_CONTEXT = "hello"
    NEW_UNIT_MATCH = b'\n    "key": "Source string"\n'
    MONOLINGUAL = True


class FormatJSFormatTest(JSONFormatTest):
    format_class = FormatJSFormat
    FILE = TEST_FORMATJS
    COUNT = 4
    MASK = "formatjs/*.json"
    EXPECTED_PATH = "formatjs/cs_CZ.json"
    FIND = "Control Panel"
    FIND_CONTEXT = "hak27d"
    FIND_MATCH = "Control Panel"
    NEW_UNIT_MATCH = (
        b'\n    "key": {\n        "defaultMessage": "Source string"\n    }\n'
    )
    MONOLINGUAL = True

    def test_description(self) -> None:
        unit = self.parse_file(self.FILE).content_units[0]
        self.assertTrue(self.format_class.supports_descriptions)
        self.assertEqual(unit.notes, "title of control panel section")


class PhpFormatTest(BaseFormatTest):
    format_class = PhpFormat
    FILE = TEST_PHP
    MIME = "text/x-php"
    COUNT = 4
    EXT = "php"
    MASK = "php/*/admin.php"
    EXPECTED_PATH = "php/cs_CZ/admin.php"
    MATCH = "<?php\n"
    FIND = "$LANG['foo']"
    FIND_CONTEXT = "$LANG['foo']"
    FIND_MATCH = "bar"
    BASE = ""
    NEW_UNIT_KEY = "$LANG['key']"
    NEW_UNIT_MATCH = b"\n$LANG['key'] = 'Source string';\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    NOTE_FOR_TEST = "// template note for test"


class LaravelPhpFormatTest(PhpFormatTest):
    format_class = LaravelPhpFormat
    FILE = TEST_LARAVEL
    FIND = "apples"
    FIND_CONTEXT = "apples"
    FIND_MATCH = "There is one apple\x1e\x1eThere are many apples"
    NEW_UNIT_KEY = "key"
    NEW_UNIT_MATCH = b"'key' => 'Source string'"
    COUNT = 2


class AndroidFormatTest(XMLMixin, BaseFormatTest):
    format_class = AndroidFormat
    FILE = TEST_ANDROID
    MIME = "application/xml"
    EXT = "xml"
    COUNT = 1
    MATCH = "<resources>\n</resources>"
    MASK = "res/values-*/strings.xml"
    EXPECTED_PATH = "res/values-cs-rCZ/strings.xml"
    FIND = "Hello, world!\n"
    FIND_CONTEXT = "hello"
    FIND_MATCH = "Hello, world!\n"
    BASE = ""
    NEW_UNIT_MATCH = b'<string name="key">Source string</string>'
    MONOLINGUAL = True

    def test_get_language_filename(self) -> None:
        self.assertEqual(
            self.format_class.get_language_filename(
                self.MASK, self.format_class.get_language_code("sr_Latn")
            ),
            "res/values-b+sr+Latn/strings.xml",
        )


class AndroidMarkupFormatTest(TempDirMixin, SimpleTestCase):
    source = (
        "To manage the existing work profile, navigate to the <b>Work</b> tab in "
        "the launcher"
    )
    empty_resources = """<?xml version="1.0" encoding="utf-8"?>
<resources>
</resources>
"""
    template_content = """<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="existing_work_profile_help">To manage the existing work profile, navigate to the &lt;b&gt;Work&lt;/b&gt; tab in the launcher</string>
</resources>
"""

    def setUp(self) -> None:
        super().setUp()
        self.create_temp()

    def tearDown(self) -> None:
        self.remove_temp()
        super().tearDown()

    def create_storage(
        self,
        translated_content: str | None = None,
        *,
        template_content: str | None = None,
    ) -> tuple[AndroidFormat, Path]:
        template_file = Path(self.tempdir) / "template.xml"
        translated_file = Path(self.tempdir) / "translated.xml"
        template_file.write_text(
            self.template_content if template_content is None else template_content,
            encoding="utf-8",
        )
        translated_file.write_text(
            self.empty_resources if translated_content is None else translated_content,
            encoding="utf-8",
        )

        template_storage = AndroidFormat(template_file.as_posix(), is_template=True)
        target_storage = AndroidFormat(
            translated_file.as_posix(), template_store=template_storage
        )
        return target_storage, translated_file

    def test_add_uses_template_target_markup(self) -> None:
        target_storage, translated_file = self.create_storage()
        target = (
            "To manage the active work profile, open the <b>Work</b> tab from the "
            "launcher"
        )

        unit, add = target_storage.find_unit("existing_work_profile_help", self.source)

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_ESCAPED
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_ESCAPED)
        self.assertIn("safe-html", unit.flags)

        target_storage.add_unit(unit)
        unit.set_target(target)
        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("&lt;b&gt;Work&lt;/b&gt;", saved)
        self.assertNotIn("<b>Work</b>", saved)

    def test_edit_reapplies_template_target_markup(self) -> None:
        target_storage, translated_file = self.create_storage(
            """<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="existing_work_profile_help">To manage the active work profile, open the <b>Work</b> tab from the launcher</string>
</resources>
"""
        )
        target = (
            "To manage the active work profile, open the <b>Workspace</b> tab from "
            "the launcher"
        )

        unit, add = target_storage.find_unit("existing_work_profile_help", self.source)

        self.assertFalse(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_ESCAPED
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_XML)
        self.assertIn("safe-html", unit.flags)

        unit.set_target(target)

        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_ESCAPED)

        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("&lt;b&gt;Workspace&lt;/b&gt;", saved)
        self.assertNotIn("<b>Workspace</b>", saved)

    def test_units_with_real_xml_use_xml_text_flag(self) -> None:
        target_storage, _ = self.create_storage(
            template_content=self.template_content.replace(
                "&lt;b&gt;Work&lt;/b&gt;", "<b>Work</b>"
            ),
        )

        unit, add = target_storage.find_unit("existing_work_profile_help", self.source)

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_XML
        )
        self.assertIn("xml-text", unit.flags)
        self.assertNotIn("safe-html", unit.flags)

    def test_discard_safe_html_override_is_honored(self) -> None:
        target_storage, _ = self.create_storage(
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="existing_work_profile_help" weblate-flags="discard:safe-html">To manage the existing work profile, navigate to the &lt;b&gt;Work&lt;/b&gt; tab in the launcher</string>
</resources>
""",
        )

        unit, add = target_storage.find_unit("existing_work_profile_help", self.source)

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_ESCAPED
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_ESCAPED)
        self.assertNotIn("safe-html", unit.flags)

    def test_entity_escaped_plain_text_does_not_imply_html_markup(self) -> None:
        target_storage, translated_file = self.create_storage(
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="pref_summary_http_proxy_missing">&lt;not set&gt;</string>
</resources>
""",
        )

        unit, add = target_storage.find_unit(
            "pref_summary_http_proxy_missing", "<not set>"
        )

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_PLAIN
        )
        self.assertEqual(unit.source, "<not set>")
        self.assertNotIn("safe-html", unit.flags)

        target_storage.add_unit(unit)
        unit.set_target("<not set>")
        target_storage.save()

        self.assertIn("&lt;not set&gt;", translated_file.read_text(encoding="utf-8"))

    def test_cdata_markup_uses_auto_safe_html_flag(self) -> None:
        target_storage, translated_file = self.create_storage(
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="cdata_markup"><![CDATA[<b>%1$s</b> marker]]></string>
</resources>
""",
        )

        unit, add = target_storage.find_unit("cdata_markup", "<b>%1$s</b> marker")

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_CDATA
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_CDATA)
        self.assertIn("auto-safe-html", unit.flags)
        self.assertNotIn("safe-html", unit.flags)
        self.assertNotIn("xml-text", unit.flags)

        target_storage.add_unit(unit)
        unit.set_target("<b>%1$s</b> changed")
        target_storage.save()

        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_CDATA)
        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("<![CDATA[<b>%1$s</b> changed]]>", saved)

    def test_cdata_plain_text_uses_auto_safe_html_flag(self) -> None:
        target_storage, translated_file = self.create_storage(
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="cdata_plain_text"><![CDATA[5 < 7]]></string>
</resources>
""",
        )

        unit, add = target_storage.find_unit("cdata_plain_text", "5 < 7")

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_CDATA
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_CDATA)
        self.assertIn("auto-safe-html", unit.flags)
        self.assertNotIn("safe-html", unit.flags)

        target_storage.add_unit(unit)
        unit.set_target("6 < 8")
        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("<![CDATA[6 < 8]]>", saved)

    def test_plain_entity_input_is_double_escaped(self) -> None:
        target_storage, translated_file = self.create_storage(
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="pref_summary_http_proxy_missing">&lt;not set&gt;</string>
</resources>
""",
        )

        unit, add = target_storage.find_unit(
            "pref_summary_http_proxy_missing", "<not set>"
        )

        self.assertTrue(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_PLAIN
        )

        target_storage.add_unit(unit)
        unit.set_target("&lt;not set&gt;")
        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("&amp;lt;not set&amp;gt;", saved)

    def test_edit_xml_markup_reapplies_template_mode(self) -> None:
        target_storage, translated_file = self.create_storage(
            translated_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="inline_markup_message">&lt;b&gt;%1$s&lt;/b&gt; marker</string>
</resources>
""",
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="inline_markup_message"><b>%1$s</b> marker</string>
</resources>
""",
        )

        unit, add = target_storage.find_unit(
            "inline_markup_message", "<b>%1$s</b> marker"
        )

        self.assertFalse(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_XML
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_ESCAPED)
        self.assertIn("xml-text", unit.flags)
        self.assertNotIn("safe-html", unit.flags)

        unit.set_target("<b>%1$s</b> marker")

        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_XML)

        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("<b>%1$s</b> marker", saved)
        self.assertNotIn("&lt;b&gt;%1$s&lt;/b&gt;", saved)

    def test_edit_plain_markup_reapplies_template_mode(self) -> None:
        target_storage, translated_file = self.create_storage(
            translated_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="pref_summary_http_proxy_missing">Configured elsewhere</string>
</resources>
""",
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string name="pref_summary_http_proxy_missing">&lt;not set&gt;</string>
</resources>
""",
        )

        unit, add = target_storage.find_unit(
            "pref_summary_http_proxy_missing", "<not set>"
        )

        self.assertFalse(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_PLAIN
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_XML)

        unit.set_target("<not set>")

        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_PLAIN)

        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("&lt;not set&gt;", saved)
        self.assertNotIn("&amp;lt;not set&amp;gt;", saved)

    def test_plural_edit_reapplies_template_xml_mode(self) -> None:
        target_storage, translated_file = self.create_storage(
            translated_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <plurals name="item_count">
        <item quantity="one">&lt;b&gt;%1$s&lt;/b&gt; item</item>
        <item quantity="other">&lt;b&gt;%1$s&lt;/b&gt; items</item>
    </plurals>
</resources>
""",
            template_content="""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <plurals name="item_count">
        <item quantity="one"><b>%1$s</b> item</item>
        <item quantity="other"><b>%1$s</b> items</item>
    </plurals>
</resources>
""",
        )

        template_unit = target_storage.all_units[0]
        unit, add = target_storage.find_unit(
            template_unit.context, template_unit.source
        )

        self.assertFalse(add)
        self.assertEqual(
            unit.template.target_markup_mode, unit.template.TARGET_MARKUP_XML
        )
        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_ESCAPED)
        self.assertIn("xml-text", unit.flags)
        self.assertNotIn("safe-html", unit.flags)

        unit.set_target(["<b>%1$s</b> item", "<b>%1$s</b> items"])

        self.assertEqual(unit.unit.target_markup_mode, unit.unit.TARGET_MARKUP_XML)

        target_storage.save()

        saved = translated_file.read_text(encoding="utf-8")
        self.assertIn("<b>%1$s</b> item", saved)
        self.assertIn("<b>%1$s</b> items", saved)
        self.assertNotIn("&lt;b&gt;%1$s&lt;/b&gt;", saved)

    def test_discard_xml_text_override_is_honored(self) -> None:
        target_storage, _ = self.create_storage(
            template_content=self.template_content.replace(
                'name="existing_work_profile_help"',
                'name="existing_work_profile_help" weblate-flags="discard:xml-text"',
            ).replace("&lt;b&gt;Work&lt;/b&gt;", "<b>Work</b>"),
        )

        unit, add = target_storage.find_unit("existing_work_profile_help", self.source)

        self.assertTrue(add)
        self.assertNotIn("xml-text", unit.flags)


class XliffFormatTest(XMLMixin, BaseFormatTest):
    format_class: type[TranslationFormat] = XliffFormat
    FILE = TEST_XLIFF
    BASE = TEST_XLIFF
    MIME = "application/xliff+xml"
    EXT = "xlf"
    COUNT = 4
    MATCH = '<file target-language="cs">'
    FIND_MATCH = ""
    MASK = "loc/*/default.xliff"
    EXPECTED_PATH = "loc/cs-CZ/default.xliff"
    NEW_UNIT_MATCH: tuple[bytes, ...] = (
        b'<trans-unit xml:space="preserve" id="key" approved="no">',
        b"<source>Source string</source>",
    )
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "c-format, max-length:100"
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {"xliff_placeables": "plain"}

    def test_stored_content_includes_state_markup(self) -> None:
        storage = self.parse_file(self.FILE)
        unit = storage.content_units[0]
        unit.set_target("Překlad")
        unit.set_state(STATE_TRANSLATED)
        unit.unit.xmlelement.find(unit.unit.namespaced("target")).set(
            "state", "needs-review-translation"
        )
        unit.invalidate_all_caches()
        content = unit.get_stored_content()
        unit.set_state(STATE_TRANSLATED)
        unit.invalidate_all_caches()
        self.assertNotEqual(unit.get_stored_content(), content)

    def test_unit_class_variants(self) -> None:
        self.assertIs(
            XliffFormat.get_unit_class({"xliff_placeables": "plain"}),
            XliffUnit,
        )
        self.assertIs(
            XliffFormat.get_unit_class({"xliff_placeables": "placeables"}),
            RichXliffUnit,
        )
        self.assertIs(XliffFormat.get_unit_class(), RichXliffUnit)
        self.assertIs(Xliff2Format.get_unit_class(), RichXliffUnit)
        self.assertIs(
            Xliff2Format.get_unit_class({"xliff_placeables": "plain"}),
            XliffUnit,
        )
        self.assertIs(
            Xliff2Format.get_unit_class({"xliff_placeables": "placeables"}),
            RichXliffUnit,
        )

    def test_set_state(self) -> None:
        # Read test content
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, f"test.{self.EXT}")

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Update first unit as translated
        storage = self.parse_file(testfile)
        unit = storage.all_units[0]
        unit.set_target("test")
        unit.set_state(STATE_TRANSLATED)
        storage.save()

        # Verify the state is set
        self.assertIn(
            '<target state="translated">test</target>',
            Path(testfile).read_text(encoding="utf-8"),
        )

        # Update first unit as fuzzy
        storage = self.parse_file(testfile)
        unit = storage.all_units[0]
        unit.set_target("test")
        unit.set_state(STATE_FUZZY)
        storage.save()

        # Verify the state is set
        self.assertIn(
            '<target state="needs-translation">test</target>',
            Path(testfile).read_text(encoding="utf-8"),
        )

    def test_state_qualifier_autotranslated(self) -> None:
        storage = self.parse_file(get_test_file("cs-auto.xliff"))
        units = storage.all_units

        self.assertTrue(
            units[0].is_automatically_translated(),
        )
        self.assertTrue(units[1].is_automatically_translated())
        self.assertFalse(units[2].is_automatically_translated())

    def test_whitespace_preserve_keeps_newlines(self) -> None:
        if self.FILE != TEST_XLIFF:
            self.skipTest("Only supported for cs.xliff")
        storage = self.parse_file(self.FILE)
        self.assertEqual(storage.all_units[0].source, "Hello, world!\n")

    def test_whitespace_preserve_without_attribute(self) -> None:
        """Default preserve policy keeps whitespace even when xml:space is omitted."""
        content = b"""<?xml version='1.0' encoding='UTF-8'?>
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.1">
  <file>
    <body>
      <trans-unit id="hello">
        <source>Hello, world!
</source>
      </trans-unit>
    </body>
  </file>
</xliff>
"""
        testfile = os.path.join(self.tempdir, f"preserve-no-attr.{self.EXT}")
        Path(testfile).write_bytes(content)
        storage = self.parse_file(testfile)
        self.assertEqual(storage.all_units[0].source, "Hello, world!\n")
        storage.save()
        # check no new xml:space attributes were added under preserve.
        saved = Path(testfile).read_bytes()
        self.assertNotIn(b"xml:space", saved)

    def test_whitespace_normalize_collapses_preserved_source(self) -> None:
        if self.FILE != TEST_XLIFF:
            self.skipTest("Only supported for cs.xliff")
        with self.temporary_file_format_param("xml_whitespace_handling", "normalize"):
            storage = self.parse_file(self.FILE)
        self.assertEqual(storage.all_units[0].source, "Hello, world!")

    def test_whitespace_standard_follows_source_attribute(self) -> None:
        if self.FILE != TEST_XLIFF:
            self.skipTest("Only supported for cs.xliff")
        with self.temporary_file_format_param("xml_whitespace_handling", "standard"):
            storage = self.parse_file(self.FILE)
        # First unit has xml:space="preserve" on <source>
        self.assertEqual(storage.all_units[0].source, "Hello, world!\n")
        # Last unit has no xml:space attribute
        self.assertEqual(storage.all_units[3].source, "Thank you for using Weblate.")

    def test_whitespace_standard_collapses_without_attribute(self) -> None:
        content = b"""<?xml version='1.0' encoding='UTF-8'?>
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.1">
  <file>
    <body>
      <trans-unit id="hello">
        <source>Hello, world!
</source>
      </trans-unit>
      <trans-unit id="thanks" xml:space="preserve">
        <source>Thank you!
</source>
      </trans-unit>
    </body>
  </file>
</xliff>
"""
        testfile = os.path.join(self.tempdir, f"standard-space.{self.EXT}")
        Path(testfile).write_bytes(content)
        with self.temporary_file_format_param("xml_whitespace_handling", "standard"):
            storage = self.parse_file(testfile)
        self.assertEqual(storage.all_units[0].source, "Hello, world!")
        self.assertEqual(storage.all_units[1].source, "Thank you!\n")

    def test_new_unit_whitespace_normalize(self) -> None:
        newdata = self.add_unit_and_get_whitespace_variant("normalize")
        self.assertIn(b'xml:space="default"', newdata)
        self.assertNotIn(b'xml:space="preserve" id="key"', newdata)
        self.assertNotIn(b'id="key" xml:space="preserve"', newdata)

    def test_new_unit_whitespace_standard(self) -> None:
        newdata = self.add_unit_and_get_whitespace_variant("standard")
        self.assertNotIn(b'xml:space="preserve" id="key"', newdata)
        self.assertNotIn(b'id="key" xml:space="preserve"', newdata)

    def add_unit_and_get_whitespace_variant(self, policy: str) -> bytes:
        if not self.format_class.can_add_unit:
            self.skipTest("Not supported")
        testdata = Path(self.FILE).read_bytes()
        testfile = os.path.join(self.tempdir, f"test-{policy}.{self.EXT}")
        Path(testfile).write_bytes(testdata)

        with self.temporary_file_format_param("xml_whitespace_handling", policy):
            storage = self.parse_file(testfile, template=testfile)
            if self.MONOLINGUAL:
                storage = storage.template_store
            storage.new_unit(self.NEW_UNIT_KEY, "Source string", self.NEW_UNIT_TARGET)
            storage.save()

        return Path(testfile).read_bytes()

    def do_new_unit_whitespace_test(self, policy: str) -> bytes:
        if not self.format_class.can_add_unit:
            self.skipTest("Not supported")
        testdata = Path(self.FILE).read_bytes()
        testfile = os.path.join(self.tempdir, f"test-{policy}.{self.EXT}")
        Path(testfile).write_bytes(testdata)

        with self.temporary_file_format_param("xml_whitespace_handling", "policy"):
            storage = self.parse_file(testfile, template=testfile)
            if self.MONOLINGUAL:
                storage = storage.template_store
            storage.new_unit(self.NEW_UNIT_KEY, "Source string", self.NEW_UNIT_TARGET)
            storage.save()

        return Path(testfile).read_bytes()

    def test_set_target_normalize_overrides_preserve(self) -> None:
        content = b"""<?xml version='1.0' encoding='UTF-8'?>
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.1">
  <file>
    <body>
      <trans-unit id="hello" xml:space="preserve">
        <source>Hello</source>
        <target>  Ahoj  svete  </target>
      </trans-unit>
    </body>
  </file>
</xliff>
"""
        testfile = os.path.join(self.tempdir, f"normalize-target.{self.EXT}")
        Path(testfile).write_bytes(content)

        with self.temporary_file_format_param("xml_whitespace_handling", "normalize"):
            storage = self.parse_file(testfile)
            unit = storage.all_units[0]
            unit.set_target("  Nazdar   svete  \n")
            storage.save()

        saved = Path(testfile).read_text(encoding="utf-8")
        self.assertIn(">Nazdar svete<", saved)
        self.assertIn('xml:space="default"', saved)
        self.assertNotIn('xml:space="preserve"', saved)

    def test_whitespace_placeable_normalize(self) -> None:
        content = b"""<?xml version='1.0' encoding='UTF-8'?>
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.1">
  <file>
    <body>
      <trans-unit id="hello" xml:space="preserve">
        <source>Hello <x id="name"/> world
</source>
      </trans-unit>
    </body>
  </file>
</xliff>
"""
        testfile = os.path.join(self.tempdir, f"normalize-placeable.{self.EXT}")
        Path(testfile).write_bytes(content)

        with self.temporary_file_format_param("xml_whitespace_handling", "normalize"):
            storage = self.parse_file(testfile)

        source = storage.all_units[0].source
        # Nested preserve must not block normalization under the normalize policy.
        self.assertNotIn("\n", source)
        if self.format_class.get_unit_class(self.FILE_FORMAT_PARAMS) is RichXliffUnit:
            self.assertIn('id="name"', source)
            self.assertTrue(source.startswith("Hello"))
            self.assertTrue(source.rstrip().endswith("world"))
        else:
            self.assertEqual(source, "Hello world")


class AppleXliffFormatTest(XliffFormatTest):
    format_class = AppleXliffFormat
    EXT = "xliff"
    FILE = TEST_XLIFF_APPLE
    BASE = TEST_XLIFF_APPLE
    NEW_UNIT_MATCH = (
        b'<trans-unit xml:space="preserve" id="key"',
        b"<source>Source string</source>",
        b'<target state="needs-review-translation"></target>',
    )
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    FIND_CONTEXT = "Localizable.strings///hello"
    MATCH = 'target-language="cs"'


class XliffWithPlaceablesTest(XliffFormatTest):
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {"xliff_placeables": "placeables"}
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "c-format, max-length:100, xml-text"


class XliffIdFormatTest(XliffWithPlaceablesTest):
    FILE = TEST_XLIFF_ID
    BASE = TEST_XLIFF_ID
    FIND_CONTEXT = "hello"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "xml-text"
    COUNT = 5

    def test_edit_xliff(self) -> None:
        expected = Path(get_test_file("ids-translated.xliff")).read_text(
            encoding="utf-8"
        )
        expected_template = Path(get_test_file("ids-edited.xliff")).read_text(
            encoding="utf-8"
        )
        template_name = os.path.join(self.tempdir, "en.xliff")
        translated_name = os.path.join(self.tempdir, "cs.xliff")
        shutil.copy(self.FILE, template_name)
        shutil.copy(self.FILE, translated_name)
        template = self.format_class(template_name)
        source = self.format_class(template_name, template, is_template=True)
        translation = self.format_class(translated_name, template)

        unit = source.all_units[0]
        self.assertEqual(unit.source, "Hello, world!\n")
        self.assertEqual(unit.target, "Hello, world!\n")
        unit.set_target("Hello, wonderful world!\n")

        source.save()

        unit = translation.all_units[0]
        self.assertEqual(unit.source, "Hello, world!\n")
        self.assertEqual(unit.target, "")
        unit.set_target("Ahoj, svete!\n")

        unit = translation.all_units[1]
        self.assertEqual(
            unit.source, 'Orangutan has <x id="c" equiv-text="{{count}}"/> banana.\n'
        )
        self.assertEqual(unit.target, "")
        unit.set_target('Opicka ma <x id="c" equiv-text="{{count}}"/> banan.\n')

        self.assertEqual(len(translation.all_units), 5)
        self.assertTrue(translation.all_units[0].has_content())
        self.assertFalse(translation.all_units[0].is_readonly())
        self.assertTrue(translation.all_units[1].has_content())
        self.assertFalse(translation.all_units[1].is_readonly())
        self.assertTrue(translation.all_units[2].has_content())
        self.assertFalse(translation.all_units[2].is_readonly())
        self.assertTrue(translation.all_units[3].has_content())
        self.assertFalse(translation.all_units[3].is_readonly())
        self.assertFalse(translation.all_units[4].has_content())
        self.assertFalse(translation.all_units[4].is_readonly())

        translation.save()

        self.maxDiff = None
        self.assertXMLEqual(Path(translated_name).read_text(encoding="utf-8"), expected)

        self.assertXMLEqual(
            Path(template_name).read_text(encoding="utf-8"), expected_template
        )


class PoXliffFormatTest(XMLMixin, BaseFormatTest):
    format_class = PoXliffFormat
    FILE = TEST_XLIFF
    BASE = TEST_XLIFF
    MIME = "application/xliff+xml"
    EXT = "xlf"
    COUNT = 4
    MATCH = '<file target-language="cs">'
    FIND_MATCH = ""
    MASK = "loc/*/default.xliff"
    EXPECTED_PATH = "loc/cs-CZ/default.xliff"
    NEW_UNIT_MATCH = (
        b'<trans-unit xml:space="preserve" id="key" approved="no">',
        b"<source>Source string</source>",
    )
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "c-format, max-length:100"
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {"xliff_placeables": "plain"}

    def test_add_language_updates_plural_header(self) -> None:
        out = Path(self.tempdir) / f"test.{self.EXT}"
        language = Language.objects.get(code="pl")

        self.format_class.add_language(out, language, self.BASE)

        storage = self.parse_file(out.as_posix())
        header = storage.store.parseheader()
        self.assertEqual(header["Plural-Forms"], language.plural.plural_form)
        self.assertIn('target-language="pl"', out.read_text(encoding="utf-8"))

    def test_get_plural_without_header_uses_xliff_preference(self) -> None:
        storage = self.parse_file(TEST_XLIFF)
        plural = storage.get_plural(Language.objects.get(code="he"))

        self.assertEqual(plural.source, Plural.SOURCE_CLDR)
        self.assertEqual(plural.number, 3)

    def test_whitespace_standard_keeps_plural_child_preserve(self) -> None:
        content = b"""<?xml version='1.0' encoding='UTF-8'?>
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.1" version="1.1">
  <file original="cs.po" source-language="en" datatype="plaintext">
    <body>
      <group restype="x-gettext-plurals" id="1">
        <trans-unit xml:space="preserve" id="1[0]">
          <source>one banana
</source>
          <target>singular banana
</target>
        </trans-unit>
        <trans-unit xml:space="preserve" id="1[1]">
          <source>many bananas
</source>
          <target>plural bananas
</target>
        </trans-unit>
      </group>
    </body>
  </file>
</xliff>
"""
        testfile = os.path.join(self.tempdir, "plural-space.xlf")
        Path(testfile).write_bytes(content)

        with self.temporary_file_format_param("xml_whitespace_handling", "standard"):
            storage = self.parse_file(testfile)
            unit = next(u for u in storage.all_units if getattr(u.unit, "units", None))
            unit.set_target(["singular  banana  \n", "plural  bananas  \n"])
            storage.save()

        saved = Path(testfile).read_text(encoding="utf-8")
        self.assertRegex(
            saved,
            r"<trans-unit(?=[^>]*id=\"1\[0\]\")(?=[^>]*xml:space=\"preserve\")",
        )
        self.assertRegex(
            saved,
            r"<trans-unit(?=[^>]*id=\"1\[1\]\")(?=[^>]*xml:space=\"preserve\")",
        )
        self.assertNotRegex(saved, r"<group[^>]*xml:space=")


class PoXliffPoHeaderFormatTest(PoXliffFormatTest):
    FILE = TEST_POXLIFF
    BASE = TEST_POXLIFF
    EXPECTED_FLAGS: ClassVar[str | list[str]] = (
        "c-format, font-family:ubuntu, font-size:22, font-weight:bold, max-size:100"
    )
    FIND_CONTEXT = "cs.po///2"
    COUNT = 4
    MATCH = '<file original="cs.po"'
    FIND_MATCH = "Ahoj světe!\n"

    def test_get_plural_uses_header(self) -> None:
        plural_forms = (
            "nplurals=4; plural=(n == 1) ? 0 : ((n == 2) ? 1 : ((n == 10) ? 2 : 3));"
        )
        plural_formula = "(n == 1) ? 0 : ((n == 2) ? 1 : ((n == 10) ? 2 : 3))"
        source_plural_forms = (
            "Plural-Forms: nplurals=3; plural=(n==1) ? 0 : "
            "(n&gt;=2 &amp;&amp; n&lt;=4) ? 1 : 2;"
        )
        testfile = Path(self.tempdir) / "custom.poxliff"
        testfile.write_text(
            Path(self.FILE)
            .read_text(encoding="utf-8")
            .replace("Language: cs", "Language: he")
            .replace(source_plural_forms, f"Plural-Forms: {plural_forms}"),
            encoding="utf-8",
        )

        storage = self.parse_file(testfile.as_posix())
        plural = storage.get_plural(Language.objects.get(code="he"))

        self.assertEqual(plural.number, 4)
        self.assertEqual(plural.formula, plural_formula)

    def test_get_plural_rejects_excessive_header(self) -> None:
        source_plural_forms = (
            "Plural-Forms: nplurals=3; plural=(n==1) ? 0 : "
            "(n&gt;=2 &amp;&amp; n&lt;=4) ? 1 : 2;"
        )
        testfile = Path(self.tempdir) / "excessive.poxliff"
        testfile.write_text(
            Path(self.FILE)
            .read_text(encoding="utf-8")
            .replace("Language: cs", "Language: he")
            .replace(source_plural_forms, "Plural-Forms: nplurals=32767; plural=0;"),
            encoding="utf-8",
        )
        language = Language.objects.get(code="he")
        gettext_count = language.plural_set.filter(source=Plural.SOURCE_GETTEXT).count()

        storage = self.parse_file(testfile.as_posix())
        plural = storage.get_plural(language)

        self.assertEqual(plural.source, Plural.SOURCE_CLDR)
        self.assertEqual(plural.number, 3)
        self.assertEqual(
            language.plural_set.filter(source=Plural.SOURCE_GETTEXT).count(),
            gettext_count,
        )


class RESXFormatTest(XMLMixin, BaseFormatTest):
    format_class = RESXFormat
    FILE = TEST_RESX
    MIME = "text/microsoft-resx"
    EXT = "resx"
    COUNT = 4
    MASK = "resx/*.resx"
    EXPECTED_PATH = "resx/cs-CZ.resx"
    FIND = "Hello"
    FIND_CONTEXT = "Hello"
    FIND_MATCH = "Hello, world!"
    MATCH = "text/microsoft-resx"
    BASE = ""
    NEW_UNIT_MATCH = (
        b'<data name="key" xml:space="preserve">',
        b"<value>Source string</value>",
    )
    MONOLINGUAL = True


class YAMLFormatTest(BaseFormatTest):
    format_class = YAMLFormat
    FILE = TEST_YAML
    BASE = TEST_YAML
    MIME = "text/yaml"
    EXT = "yml"
    COUNT = 4
    MASK = "yaml/*.yml"
    EXPECTED_PATH = "yaml/cs_CZ.yml"
    FIND_CONTEXT = "weblate->hello"
    FIND_MATCH = ""
    MATCH = "weblate:"
    NEW_UNIT_MATCH = b"\nkey: Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    SUPPORTS_NOTES = False

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        # Fixup quotes as different translate toolkit versions behave
        # differently
        self.assertEqual(
            newdata.decode().replace("'", '"').strip().splitlines(),
            testdata.decode().strip().splitlines(),
        )


class RubyYAMLFormatTest(YAMLFormatTest):
    format_class = RubyYAMLFormat
    FILE = TEST_RUBY_YAML
    BASE = TEST_RUBY_YAML
    NEW_UNIT_MATCH = b"\n  key: Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True


class TS1FormatTest(XMLMixin, BaseFormatTest):
    format_class = TS1Format
    FILE = TEST_TS1
    BASE = TEST_TS1
    MIME = "application/x-linguist"
    EXT = "ts"
    COUNT = 4
    MASK = "ts1/*.ts"
    EXPECTED_PATH = "ts1/cs_CZ.ts"
    MATCH = '<TS version="1.1">'
    FIND = "Hello, world!"
    FIND_CONTEXT = "First\nbutton"
    FIND_MATCH = "Ahoj světe!"
    NEW_UNIT_MATCH = (
        b"<name>key</name>",
        b"<source>Source string</source>",
    )
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    SUPPORTS_NOTES = False

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        newdata = newdata.replace(b"<!DOCTYPE TS>", b"")
        testdata = testdata.replace(b"<!DOCTYPE TS>", b"")
        super().assert_same(newdata, testdata)

    def test_states(self) -> None:
        units = self.parse_file(self.FILE).all_units

        self.assertTrue(units[0].is_translated())
        self.assertFalse(units[0].is_fuzzy())
        self.assertEqual(units[1].target, "Use source as fallback")
        self.assertTrue(units[1].is_translated())
        self.assertFalse(units[2].is_translated())
        self.assertFalse(units[2].is_fuzzy())
        self.assertTrue(units[3].is_translated())
        self.assertTrue(units[3].is_fuzzy())

    def test_new_template_unit_disambiguation(self) -> None:
        storage = self.format_class(self.FILE, is_template=True)
        storage.new_unit("Dialog\nverb", "Open")

        content = storage.store.serialize()
        self.assertIn(b"<name>Dialog</name>", content)
        self.assertIn(b"<comment>verb</comment>", content)
        self.assertIn(b"<source>Open</source>", content)
        self.assertNotIn(b"<source>Dialog\nverb</source>", content)

    def test_monolingual_template(self) -> None:
        template = self.format_class(self.FILE, is_template=True)
        storage = self.format_class(
            NamedBytesIO("target.ts", b"<TS version='1.1'></TS>"),
            template_store=template,
        )
        missing_unit = storage.content_units[0]

        self.assertEqual(missing_unit.source, "Ahoj světe!")
        self.assertEqual(missing_unit.target, "")

        unit, add = storage.find_unit(missing_unit.context, missing_unit.source)
        self.assertTrue(add)
        storage.add_unit(unit)
        unit.set_target("Nazdar světe!")

        content = storage.store.serialize()
        self.assertIn(b"<source>Hello, world!</source>", content)
        self.assertIn("<translation>Nazdar světe!</translation>".encode(), content)

    def test_delete_unit(self) -> None:
        storage = self.format_class(self.FILE)
        storage.delete_unit(storage.all_units[0].unit)

        content = storage.store.serialize()
        self.assertNotIn(b"Hello, world!", content)
        self.assertIn(b"<userdata>preserved</userdata>", content)

    def test_registry(self) -> None:
        self.assertIs(FILE_FORMATS["ts1"], TS1Format)
        self.assertIs(FILE_FORMATS["ts"], TS2Format)


class TS2FormatTest(XMLMixin, BaseFormatTest):
    format_class = TS2Format
    FILE = TEST_TS
    BASE = TEST_TS
    MIME = "application/x-linguist"
    EXT = "ts"
    COUNT = 4
    MASK = "ts/*.ts"
    EXPECTED_PATH = "ts/cs_CZ.ts"
    MATCH = '<TS version="2.0" language="cs">'
    FIND_MATCH = "Ahoj svete!\n"
    NEW_UNIT_MATCH = b"<source>Source string</source>"

    def test_autodetection_prefers_version_2(self) -> None:
        self.assertIs(detect_filename("test.ts"), TS2Format)

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        # Comparing of XML with doctype fails...
        newdata = newdata.replace(b"<!DOCTYPE TS>", b"")
        testdata = testdata.replace(b"<!DOCTYPE TS>", b"")
        super().assert_same(newdata, testdata)

    def test_default_self_closing_tag(self) -> None:
        """Test that location tag is self-closed by default."""
        storage = self.parse_file(self.FILE)
        unit = storage.all_units[0]
        unit.mainunit.addlocation("main.c:11")
        serialized = self.format_class.serialize(storage.store)
        self.assertIn(b'<location filename="main.c" line="11"/>', serialized)
        self.assertNotIn(rb"</location>", serialized)


class DTDFormatTest(BaseFormatTest):
    format_class = DTDFormat
    FILE = TEST_DTD
    BASE = TEST_DTD
    MIME = "application/xml-dtd"
    EXT = "dtd"
    COUNT = 4
    MASK = "dtd/*.dtd"
    EXPECTED_PATH = "dtd/cs_CZ.dtd"
    MATCH = "<!ENTITY"
    FIND_CONTEXT = "hello"
    FIND_MATCH = ""
    NEW_UNIT_MATCH = b'<!ENTITY key "Source string">'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    SUPPORTS_NOTES = False

    def test_invalid_target_preserves_file(self) -> None:
        filename = Path(self.tempdir) / "test.dtd"
        original = Path(self.FILE).read_bytes()
        for target in ("&#;", "&#xZZ;", "&#0;", "&#xD800;", "&1;", "&;"):
            with self.subTest(target=target):
                filename.write_bytes(original)
                storage = self.parse_file(str(filename))
                storage.find_unit("hello", "")[0].set_target(target)
                with (
                    self.assertWarnsRegex(UserWarning, "DTD parse error"),
                    self.assertRaisesRegex(ValueError, "does not validate"),
                ):
                    storage.save()
                self.assertEqual(filename.read_bytes(), original)

    def test_invalid_repository_dtd_preserves_file(self) -> None:
        filename = Path(self.tempdir) / "test.dtd"
        original = b'<!ENTITY hello "Hello &#; world">\n<!ENTITY thanks "">\n'
        filename.write_bytes(original)
        storage = self.parse_file(str(filename))
        storage.find_unit("thanks", "")[0].set_target("Thanks")
        with (
            self.assertWarnsRegex(UserWarning, "DTD parse error"),
            self.assertRaisesRegex(ValueError, "does not validate"),
        ):
            storage.save()
        self.assertEqual(filename.read_bytes(), original)

    def test_valid_entity_references_roundtrip(self) -> None:
        filename = Path(self.tempdir) / "test.dtd"
        shutil.copy(self.FILE, filename)
        storage = self.parse_file(str(filename))
        target = 'Hello &brandShortName; & 50% "world"'
        storage.find_unit("hello", "")[0].set_target(target)
        storage.save()
        reloaded = self.parse_file(str(filename))
        self.assertEqual(reloaded.find_unit("hello", "")[0].target, target)


class CSVFormatTest(BaseFormatTest):
    format_class = CSVFormat
    FILE = TEST_CSV
    MIME = "text/csv"
    COUNT = 4
    EXT = "csv"
    MASK = "csv/*.csv"
    EXPECTED_PATH = "csv/cs_CZ.csv"
    MATCH = "HELLO"
    BASE = TEST_CSV
    FIND = "HELLO"
    FIND_MATCH = "Hello, world!\r\n"
    NEW_UNIT_MATCH = b'"Source string",""\r\n'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""

    def test_formula_escaping_param(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV formula escaping is tested here")

        filename = Path(self.tempdir) / "formula.csv"
        for target in ("=1+1", "\ufeff=1+1", "\u034f=1+1", "\u200b=1+1", "\uff1d1+1"):
            with self.subTest(target=target):
                filename.write_text('"source","target"\n"Hello",""\n', encoding="utf-8")
                storage = self.format_class(
                    str(filename),
                    file_format_params={
                        "csv_escape_formulas": True,
                        "csv_encoding": "utf-8",
                    },
                )
                storage.content_units[0].set_target(target)
                storage.save()

                row = next(
                    csv.DictReader(StringIO(filename.read_text(encoding="utf-8")))
                )
                self.assertEqual(row["target"], f"'{target}")

                storage = self.format_class(
                    str(filename),
                    file_format_params={
                        "csv_escape_formulas": True,
                        "csv_encoding": "utf-8",
                    },
                )
                self.assertEqual(storage.content_units[0].target, target)

    def test_download_csv_formula_escaping_round_trip(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV formula escaping is tested here")

        filename = Path(self.tempdir) / "download.csv"
        filename.write_text(
            '"source","target"\n"Hello","\'\ufeff=1+1\'"\n', encoding="utf-8"
        )
        storage = self.format_class(str(filename))
        self.assertEqual(storage.content_units[0].target, "\ufeff=1+1")

    def test_plural_metadata_rows(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","context","source_plural_form",'
                b'"target_plural_form","id_hash"\n'
                b'"%(count)s file","","ctx","0","0","0x7fffffffffffff85"\n'
                b'"%(count)s files","%(count)s soubory","ctx","1","1",'
                b'"0x7fffffffffffff85"\n'
                b'"%(count)s files","%(count)s souboru","ctx","1","2",'
                b'"0x7fffffffffffff85"\n',
            )
        )

        units = storage.content_units
        self.assertEqual(len(units), 1)
        self.assertEqual(
            units[0].source,
            "%(count)s file\x1e\x1e%(count)s files",
        )
        self.assertEqual(
            units[0].target,
            "\x1e\x1e%(count)s soubory\x1e\x1e%(count)s souboru",
        )
        self.assertEqual(units[0].context, "ctx")
        self.assertEqual(units[0].import_id_hash, -123)
        self.assertEqual(units[0].target_plural_forms, (0, 1, 2))
        # Header is line 1, so the first physical plural row is line 2.
        self.assertEqual(units[0].line_number, 2)
        self.assertEqual(units[0].unit.plural_rows[0].line_number, 2)

        units[0].set_target(["jeden soubor", "%(count)s soubory", "%(count)s souboru"])
        units[0].set_state(STATE_FUZZY)
        self.assertEqual(
            [row.target for row in storage.store.units],
            ["jeden soubor", "%(count)s soubory", "%(count)s souboru"],
        )
        self.assertTrue(all(row.isfuzzy() for row in storage.store.units))

        storage.delete_unit(units[0].unit)
        self.assertEqual(storage.store.units, [])

    def test_plural_metadata_rows_with_template_store(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        template_store = self.format_class(
            NamedBytesIO(
                "template.csv",
                b'"source","target","context"\n'
                b'"","%(count)s file\x1e\x1e%(count)s files","ctx"\n',
            ),
            is_template=True,
        )
        import_id_hash = template_store.template_units[0].id_hash
        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                (
                    '"source","target","context","source_plural_form",'
                    '"target_plural_form","id_hash"\n'
                    f'"%(count)s file","","ctx","0","0",'
                    f'"{format_csv_id_hash(import_id_hash)}"\n'
                    f'"%(count)s files","%(count)s soubory","ctx","1","1",'
                    f'"{format_csv_id_hash(import_id_hash)}"\n'
                    f'"%(count)s files","%(count)s souboru","ctx","1","2",'
                    f'"{format_csv_id_hash(import_id_hash)}"\n'
                ).encode(),
            ),
            template_store=template_store,
        )

        units = storage.content_units
        self.assertEqual(len(units), 1)
        self.assertEqual(
            units[0].source,
            "%(count)s file\x1e\x1e%(count)s files",
        )
        self.assertEqual(
            units[0].target,
            "\x1e\x1e%(count)s soubory\x1e\x1e%(count)s souboru",
        )
        self.assertEqual(units[0].context, "ctx")
        self.assertEqual(units[0].import_id_hash, import_id_hash)
        self.assertEqual(units[0].target_plural_forms, (0, 1, 2))

        units[0].set_target(["jeden soubor", "%(count)s soubory", "%(count)s souboru"])
        units[0].set_state(STATE_FUZZY)
        self.assertEqual(
            [row.target for row in storage.store.units],
            ["jeden soubor", "%(count)s soubory", "%(count)s souboru"],
        )
        self.assertTrue(all(row.isfuzzy() for row in storage.store.units))
        self.assertIsNone(storage.remove_duplicate_units())
        self.assertEqual(len(storage.store.units), 3)
        self.assertEqual(
            [row.target_plural_form for row in storage.store.units],
            ["0", "1", "2"],
        )

    def test_plural_metadata_missing_template_rows_are_materialized(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        source = "%(count)s file\x1e\x1e%(count)s files"
        import_id_hash = self.format_class.get_unit_class(
            self.FILE_FORMAT_PARAMS
        ).calculate_id_hash(True, source, "ctx")
        template_store = self.format_class(
            NamedBytesIO(
                "template.csv",
                (
                    '"source","target","context","source_plural_form",'
                    '"target_plural_form","id_hash"\n'
                    f'"%(count)s file","%(count)s file","ctx","0","0",'
                    f'"{format_csv_id_hash(import_id_hash)}"\n'
                    f'"%(count)s files","%(count)s files","ctx","1","1",'
                    f'"{format_csv_id_hash(import_id_hash)}"\n'
                    f'"%(count)s files","%(count)s files","ctx","1","2",'
                    f'"{format_csv_id_hash(import_id_hash)}"\n'
                ).encode(),
            ),
            is_template=True,
        )
        storage = self.format_class(
            NamedBytesIO(
                "target.csv",
                b'"source","target","context","source_plural_form",'
                b'"target_plural_form","id_hash"\n',
            ),
            template_store=template_store,
        )

        unit, add = storage.find_unit("ctx", source)
        self.assertTrue(add)
        storage.add_unit(unit)
        unit.set_target(["jeden soubor", "%(count)s soubory", "%(count)s souboru"])

        self.assertEqual(len(storage.store.units), 3)
        self.assertEqual(
            [row.target for row in storage.store.units],
            ["jeden soubor", "%(count)s soubory", "%(count)s souboru"],
        )
        self.assertEqual(
            [row.target_plural_form for row in storage.store.units],
            ["0", "1", "2"],
        )
        self.assertEqual(
            [row.id_hash for row in storage.store.units],
            [format_csv_id_hash(import_id_hash)] * 3,
        )
        self.assertTrue(
            all(
                any(stored is row for stored in storage.store.units)
                for row in unit.unit.plural_rows
            )
        )

    def test_plural_metadata_rows_without_id_hash_is_rejected(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","context","source_plural_form",'
                b'"target_plural_form","id_hash"\n'
                b'"%(count)s file","","ctx","0","0",""\n'
                b'"%(count)s files","%(count)s soubory","ctx","1","1",""\n'
                b'"%(count)s files","%(count)s souboru","ctx","1","2",""\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "requires id_hash"):
            _ = storage.content_units

    def test_plural_metadata_decimal_id_hash_is_rejected(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","source_plural_form","target_plural_form",'
                b'"id_hash"\n'
                b'"%(count)s file","%(count)s soubor","0","0","-123"\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "Invalid id_hash metadata"):
            _ = storage.content_units

    def test_check_valid_validates_plural_metadata(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","source_plural_form","target_plural_form",'
                b'"id_hash"\n'
                b'"%(count)s file","%(count)s soubor","0","0",""\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "requires id_hash"):
            storage.check_valid()

    def test_non_plural_id_hash_column_is_not_metadata(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "id-hash.csv",
                b'"source","target","id_hash"\n'
                b'"External source","Imported target","external-id"\n',
            )
        )

        units = storage.content_units
        self.assertEqual(len(units), 1)
        self.assertIsNone(units[0].import_id_hash)

    def test_blank_plural_metadata_target_is_untranslated(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","source_plural_form","target_plural_form",'
                b'"id_hash"\n'
                b'"%(count)s file","","0","0","0x7fffffffffffff85"\n'
                b'"%(count)s files","","1","1","0x7fffffffffffff85"\n',
            )
        )

        units = storage.content_units
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0].target, "")
        self.assertFalse(units[0].is_translated())

    def test_plural_metadata_missing_target_form_is_rejected(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","source_plural_form","target_plural_form",'
                b'"id_hash"\n'
                b'"%(count)s files","%(count)s soubory","1","1",'
                b'"0x7fffffffffffff85"\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "missing form 0"):
            _ = storage.content_units

    def test_source_plural_metadata_requires_target_form(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","source_plural_form","id_hash"\n'
                b'"%(count)s files","%(count)s soubor","1","0x7fffffffffffff85"\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "requires target_plural_form"):
            _ = storage.content_units

    def test_target_plural_metadata_requires_source_form(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","target_plural_form","id_hash"\n'
                b'"%(count)s files","%(count)s soubor","0","0x7fffffffffffff85"\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "requires source_plural_form"):
            _ = storage.content_units

    def test_plural_metadata_conflicting_source_form(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        storage = self.format_class(
            NamedBytesIO(
                "plural.csv",
                b'"source","target","context","source_plural_form",'
                b'"target_plural_form","id_hash"\n'
                b'"%(count)s file","%(count)s soubor","ctx","0","0",'
                b'"0x7fffffffffffff85"\n'
                b'"%(count)s files","%(count)s soubory","ctx","0","1",'
                b'"0x7fffffffffffff85"\n',
            )
        )

        with self.assertRaisesRegex(ValueError, "Conflicting source plural form"):
            _ = storage.content_units

    def test_plural_metadata_index_limit(self) -> None:
        if self.format_class is not CSVFormat:
            self.skipTest("Only full CSV preserves plural metadata fields")

        for field, metadata in (
            (
                b"source_plural_form",
                (
                    b'"source","target","source_plural_form","target_plural_form",'
                    b'"id_hash"\n'
                    b'"%(count)s files","%(count)s soubory","1000000","0",'
                    b'"0x7fffffffffffff85"\n'
                ),
            ),
            (
                b"target_plural_form",
                (
                    b'"source","target","target_plural_form","id_hash"\n'
                    b'"%(count)s files","%(count)s soubory","1000000",'
                    b'"0x7fffffffffffff85"\n'
                ),
            ),
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "out of range"),
            ):
                storage = self.format_class(NamedBytesIO("plural.csv", metadata))
                _ = storage.content_units


class CSVFormatNoHeadTest(CSVFormatTest):
    FILE = TEST_CSV_NOHEAD
    COUNT = 1
    FIND = "Thank you for using Weblate."
    FIND_MATCH = "Děkujeme za použití Weblate."
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    NEW_UNIT_MATCH = b'"Source string",""\r\n'

    def _test_save(self, edit=False) -> NoReturn:
        self.skipTest("Saving currently adds field headers")


class CSVSimpleFormatNoHeadTest(CSVFormatNoHeadTest):
    format_class = CSVSimpleFormat
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""


class CSVUtf8SimpleFormatMonolingualTest(CSVFormatTest):
    """Test for CSV Simple UTF-8 format with monolingual base file."""

    format_class = CSVSimpleFormat
    FILE = TEST_CSV_SIMPLE_PL
    BASE = TEST_CSV_SIMPLE_EN
    TEMPLATE = TEST_CSV_SIMPLE_EN
    MONOLINGUAL = True
    COUNT = 5
    MATCH = "objectAccessDenied"
    FIND = "You do not have a permission to create a new object in '%s'"
    FIND_CONTEXT = "createObjectInParentAccessDenied"
    FIND_MATCH = "Nie masz uprawnien do tworzenia nowego obiektu w '%s'"
    NEW_UNIT_MATCH = b'"key";"Source string"\r\n'
    EDIT_TARGET: ClassVar[str | list[str]] = "Przetłumaczone"
    # Edit unit at offset 2 (createObjectInParentAccessDenied) which is translated
    # in pl-simple.csv and therefore has unit.unit not None
    EDIT_OFFSET = 2
    SUPPORTS_NOTES = False
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {"csv_simple_encoding": "utf-8"}

    def test_save_preserves_source_field(self) -> None:
        """
        Regression test for https://github.com/WeblateOrg/weblate/issues/16835.

        Verify that the source/key column is preserved after translating units
        that were not yet present in the translation file.
        """
        translation_file = os.path.join(self.tempdir, "pl.csv")
        Path(translation_file).write_bytes(Path(TEST_CSV_SIMPLE_PL).read_bytes())

        template_store = CSVSimpleFormat(
            TEST_CSV_SIMPLE_EN,
            is_template=True,
            file_format_params={"csv_simple_encoding": "utf-8"},
        )
        store = CSVSimpleFormat(
            translation_file,
            template_store=template_store,
            language_code="pl",
            file_format_params={"csv_simple_encoding": "utf-8"},
        )

        units = list(store.content_units)
        self.assertEqual(len(units), 5)

        for unit in units:
            if unit.context == "objectAccessDenied":
                pounit, add = store.find_unit(unit.context, unit.source)
                self.assertTrue(add)
                store.add_unit(pounit)
                pounit.set_target("Nie masz uprawnien do modyfikowania obiektu '%s'")
            elif unit.context == "propAccessDenied":
                pounit, add = store.find_unit(unit.context, unit.source)
                self.assertTrue(add)
                store.add_unit(pounit)
                pounit.set_target(
                    "Nie masz uprawnien do modyfikowania wlasciwosci: %s (tytul obiektu: %s)"
                )
            elif unit.context == "noReadPermission":
                pounit, add = store.find_unit(unit.context, unit.source)
                self.assertTrue(add)
                store.add_unit(pounit)
                pounit.set_target("Nie masz uprawnien do odczytu obiektu '%s'")

        store.save()

        with open(translation_file, encoding="utf-8") as handle:
            reader = csv.reader(handle, delimiter=";", quotechar='"')
            for row in reader:
                self.assertEqual(len(row), 2)
                self.assertNotEqual(
                    row[0],
                    "",
                    f"Source field is empty for target: {row[1]}",
                )


class CSVThreeColumnMonolingualTest(CSVFormatTest):
    """
    Test CSV format with three columns in monolingual mode.

    The CSV columns: source, target, translator_comments

    Regression test for https://github.com/WeblateOrg/weblate/issues/18157
    where the "source" column becomes empty after translating a unit.

    The en-3col.csv template has "source" as the key column and "target" as the
    source text.  The zh-3col.csv translation starts with empty "target" columns.
    """

    FILE = TEST_CSV_3COL_ZH
    BASE = TEST_CSV_3COL_EN
    TEMPLATE = TEST_CSV_3COL_EN
    COUNT = 3
    MONOLINGUAL = True
    MATCH = "test003_1"
    FIND = "q123"
    FIND_CONTEXT = "test003_1"
    FIND_MATCH = ""
    NEW_UNIT_MATCH = b'"key","Source string",""\r\n'
    EDIT_TARGET: ClassVar[str | list[str]] = "中文翻译"
    EDIT_OFFSET = 0
    SUPPORTS_NOTES = False

    def test_set_target_preserves_source_column(self) -> None:
        """
        Regression test for https://github.com/WeblateOrg/weblate/issues/18157.

        Verify that the source column is preserved after set_target.  When the
        CSV has a "source" column (no explicit "context"/"id"), the key value
        must not be cleared when a translation is saved.
        """
        testdata = Path(self.FILE).read_bytes()
        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))
        Path(testfile).write_bytes(testdata)

        storage = self.parse_file(testfile)
        # Edit the first unit (test003_1)
        storage.all_units[0].set_target("中文翻译")
        storage.save()

        with open(testfile, encoding="utf-8") as handle:
            reader = csv.reader(handle)
            next(reader)  # skip header
            keys = [row[0] for row in reader]

        # Ensure the key/source column values are preserved exactly
        self.assertEqual(
            ["test003_1", "test003_2", "test003_3"],
            keys,
        )


class FlatXMLFormatTest(BaseFormatTest):
    format_class = FlatXMLFormat
    FILE = TEST_FLATXML
    MIME = "text/xml"
    COUNT = 2
    EXT = "xml"
    MASK = "xml/*.xml"
    BASE = TEST_FLATXML
    EXPECTED_PATH = "xml/cs_CZ.xml"
    MATCH = "hello"
    FIND = "Hello World!"
    FIND_CONTEXT = "hello_world"
    FIND_MATCH = "Hello World!"
    NEW_UNIT_MATCH = b'<str key="key">Source string</str>\n'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    SUPPORTS_NOTES = False

    def test_add_without_base(self) -> None:
        out = Path(self.tempdir) / "empty.xml"
        self.format_class.add_language(
            out,
            Language.objects.get(code="cs"),
            "",
            file_format_params=self.FILE_FORMAT_PARAMS,
        )
        storage = self.format_class(
            out, is_template=True, file_format_params=self.FILE_FORMAT_PARAMS
        )
        self.assertEqual(len(storage.all_units), 0)
        self.assertEqual(
            storage.store.root.tag,
            self.FILE_FORMAT_PARAMS.get("flatxml_root_name", "root").strip(),
        )
        storage.new_unit("key", "Source string")
        storage.save()
        self.assertIn(self.NEW_UNIT_MATCH, out.read_bytes())
        storage = self.parse_file(str(out))
        self.assertEqual(len(storage.all_units), 1)
        self.assertEqual(storage.content_units[0].context, "key")
        self.assertEqual(storage.content_units[0].target, "Source string")


class CustomFlatXMLFormatTest(FlatXMLFormatTest):
    FILE = TEST_CUSTOM_FLATXML
    BASE = TEST_CUSTOM_FLATXML
    NEW_UNIT_MATCH = b'<entry name="key">Source string</entry>\n'
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {
        "flatxml_root_name": "dictionary",
        "flatxml_value_name": "entry",
        "flatxml_key_name": "name",
    }

    def test_add_without_base_custom_root(self) -> None:
        for root in ("data", " dictionary "):
            with (
                self.subTest(root=root),
                self.temporary_file_format_param("flatxml_root_name", root),
                self.temporary_file_format_param("flatxml_value_name", " entry "),
                self.temporary_file_format_param("flatxml_key_name", " name "),
            ):
                self.test_add_without_base()

    def test_parameter_whitespace_is_normalized(self) -> None:
        with (
            self.temporary_file_format_param("flatxml_root_name", " dictionary "),
            self.temporary_file_format_param("flatxml_value_name", " entry "),
            self.temporary_file_format_param("flatxml_key_name", " name "),
        ):
            storage = self.parse_file(self.FILE)

        self.assertEqual(len(storage.all_units), self.COUNT)


class ResourceDictionaryFormatTest(BaseFormatTest):
    format_class = ResourceDictionaryFormat
    FILE = TEST_RESOURCEDICTIONARY
    MIME = "application/xaml+xml"
    COUNT = 2
    EXT = "xaml"
    MASK = "Languages/*.xaml"
    BASE = TEST_RESOURCEDICTIONARY
    EXPECTED_PATH = "Languages/cs-CZ.xaml"
    MATCH = "hello"
    FIND = "Hello World!"
    FIND_CONTEXT = "hello_world"
    FIND_MATCH = "Hello World!"
    NEW_UNIT_MATCH = b'<system:String x:Key="key">Source string</system:String>\n'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    SUPPORTS_NOTES = False

    def test_add_without_base(self) -> None:
        out = Path(self.tempdir) / "empty.xaml"
        self.format_class.add_language(out, Language.objects.get(code="cs"), "")
        storage = self.format_class(out, is_template=True)
        self.assertEqual(len(storage.all_units), 0)
        self.assertEqual(
            storage.store.root.nsmap,
            {
                None: "http://schemas.microsoft.com/winfx/2006/xaml/presentation",
                "x": "http://schemas.microsoft.com/winfx/2006/xaml",
                "system": "clr-namespace:System;assembly=mscorlib",
            },
        )
        storage.new_unit("key", "Source string")
        storage.save()
        self.assertIn(self.NEW_UNIT_MATCH, out.read_bytes())
        storage = self.parse_file(str(out))
        self.assertEqual(len(storage.all_units), 1)
        self.assertEqual(storage.content_units[0].context, "key")
        self.assertEqual(storage.content_units[0].target, "Source string")


class INIFormatTest(BaseFormatTest):
    format_class = INIFormat
    FILE = TEST_INI
    MIME = "text/plain"
    COUNT = 4
    BASE = ""
    EXT = "ini"
    MASK = "ini/*.ini"
    EXPECTED_PATH = "ini/cs_CZ.ini"
    MATCH = "\n"
    FIND = 'Ahoj "světe"!\\n'
    FIND_CONTEXT = "[weblate]hello"
    FIND_MATCH = 'Ahoj "světe"!\\n'
    NEW_UNIT_MATCH = b"\nkey = Source string"
    NEW_UNIT_KEY = "[test]key"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    SUPPORTS_NOTES = False


class InnoSetupINIFormatTest(INIFormatTest):
    format_class = InnoSetupINIFormat
    EXT = "islu"


class XWikiPropertiesFormatTest(PropertiesFormatTest):
    format_class = XWikiPropertiesFormat
    FILE = TEST_XWIKI_PROPERTIES
    BASE = FILE
    MIME = "text/plain"
    COUNT = 10
    COUNT_CONTENT = 8
    EXT = "properties"
    MASK = "java/xwiki_*.properties"
    EXPECTED_PATH = "java/xwiki_cs_CZ.properties"
    FIND = "job.question.button.confirm"
    FIND_CONTEXT = "job.question.button.confirm"
    FIND_MATCH = "Confirm the operation {0}"
    MATCH = "\n"
    NEW_UNIT_MATCH = b"\nkey=Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    EDIT_TARGET: ClassVar[str | list[str]] = "[{0}] تىپتىكى خىزمەتنى باشلاش"
    EDIT_OFFSET = 3

    def test_descriptions(self) -> None:
        self.assertTrue(self.format_class.supports_descriptions)
        self.assertTrue(self.parse_file(self.FILE).content_units[0].notes)

    def test_new_language(self) -> None:
        self.maxDiff = None
        out = os.path.join(self.tempdir, f"test_new_language.{self.EXT}")
        language = Language.objects.get(code="cs")
        self.format_class.add_language(out, language, self.BASE)
        template_storage = self.parse_file(self.FILE)
        new_language = self.format_class(out, template_storage, language.code)
        unit, add = new_language.find_unit("job.status.success", "")
        self.assertFalse(add)
        unit.set_target("Fait")
        new_language.add_unit(unit)
        new_language.save()

        # Read new content
        newdata = Path(out).read_text(encoding="utf-8")

        expected = Path(TEST_XWIKI_PROPERTIES_NEW_LANGUAGE).read_text(encoding="utf-8")

        self.assertEqual(f"{expected}\n", newdata)


class XWikiPagePropertiesFormatTest(XMLMixin, PropertiesFormatTest):
    format_class = XWikiPagePropertiesFormat
    FILE = TEST_XWIKI_PAGE_PROPERTIES
    SOURCE_FILE = TEST_XWIKI_PAGE_PROPERTIES_SOURCE
    BASE = SOURCE_FILE
    MIME = "text/plain"
    COUNT = 6
    COUNT_CONTENT = 4
    EXT = "xml"
    MASK = "xml/XWikiSource.*.xml"
    EXPECTED_PATH = "xml/XWikiSource.cs.xml"
    FIND = "administration.section.users.disableUser.failed"
    FIND_CONTEXT = "administration.section.users.disableUser.failed"
    FIND_MATCH = "Erreur lors de la désactivation du compte."
    MATCH = "\n"
    NEW_UNIT_MATCH = b"\nkey=Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    # Edit a translated unit: the first one is a "### Missing:" placeholder,
    # which is not translated anymore (see test_missing_unit_is_untranslated).
    EDIT_OFFSET = 1

    def test_get_language_filename(self) -> None:
        self.assertEqual(
            self.format_class.get_language_filename(
                self.MASK, self.format_class.get_language_code("cs")
            ),
            self.EXPECTED_PATH,
        )

    def test_missing_unit_is_untranslated(self) -> None:
        storage = self.parse_file(self.FILE)
        # The unit is only present as a "### Missing:" comment in the
        # translation file, so it must not be treated as translated even
        # though the comment carries the source value.
        unit, add = storage.find_unit(
            "administration.section.users.disableUser.done",
            "User account disabled",
        )
        self.assertFalse(add)
        self.assertIsNotNone(unit)
        self.assertEqual(unit.target, "")
        self.assertFalse(unit.is_translated())

        # Translating the unit clears the missing marker.
        unit.set_target("Compte utilisateur désactivé")
        self.assertEqual(unit.target, "Compte utilisateur désactivé")
        self.assertTrue(unit.is_translated())

    def _test_save(self, edit=False) -> None:
        self.maxDiff = None
        super()._test_save(edit)

        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))

        # Read new content
        newdata = Path(testfile).read_bytes()

        # Preserve the original XML declaration, copyright comment, and whitespace.
        original = Path(self.FILE).read_bytes()
        self.assertEqual(
            newdata.partition(b"<xwikidoc")[0],
            original.partition(b"<xwikidoc")[0],
        )
        xml_data = etree.XML(newdata)
        self.assertEqual("1", cast("_Element", xml_data.find("translation")).text)
        self.assertIs(None, xml_data.find("attachment"))
        self.assertIs(None, xml_data.find("object"))

    def translate_unit(self, units, translation_data, index, target) -> None:
        unit_to_translate, create = translation_data.find_unit(
            units[index].context, units[index].source
        )
        self.assertFalse(create)
        translation_data.add_unit(unit_to_translate)
        # ruff: ignore[private-member-access]
        translation_data.all_units[index]._unit = unit_to_translate.unit
        unit_to_translate.set_target(target)

    def test_translate_file(self) -> None:
        self.maxDiff = None
        # Parse test file
        storage = self.parse_file(self.SOURCE_FILE)
        units = storage.all_units

        # # Create appropriate target file
        translation_file = os.path.join(
            self.tempdir, os.path.basename(self.EXPECTED_PATH)
        )
        self.format_class.add_language(
            translation_file, Language.objects.get(code="fr"), self.BASE
        )
        translation_data = self.format_class(
            storefile=translation_file,
            template_store=storage.template_store,
            language_code="fr",
        )
        translation_units = translation_data.all_units
        self.assertEqual(self.COUNT, len(translation_units))

        self.translate_unit(
            units, translation_data, 1, "Erreur lors de la désactivation du compte."
        )
        expected_translation = (
            "L'utilisateur que vous êtes sur le point de "  # codespell:ignore
            "supprimer est le dernier auteur de "
            "{0}{1,choice,1#1 page|1<{1} pages}{2}."
        )
        self.translate_unit(units, translation_data, 2, expected_translation)

        self.translate_unit(units, translation_data, 4, 'Si rempli à "Oui"...')

        # Save test file
        translation_data.save()

        # Read new content
        newdata = Path(translation_file).read_bytes()

        # Read source file content
        testdata = Path(self.FILE).read_bytes()

        # Check if content matches
        self.assert_same(newdata, testdata)


class XWikiFullPageFormatTest(XMLMixin, BaseFormatTest):
    format_class = XWikiFullPageFormat
    FILE = TEST_XWIKI_FULL_PAGE
    SOURCE_FILE = TEST_XWIKI_FULL_PAGE_SOURCE
    BASE = SOURCE_FILE
    MIME = "text/plain"
    COUNT = 2
    EXT = "xml"
    MASK = "xml/XWikiFullPage.*.xml"
    EXPECTED_PATH = "xml/XWikiFullPage.cs.xml"
    FIND = "title"
    FIND_CONTEXT = "title"
    FIND_MATCH = "Bac à sable"
    MATCH = "\n"
    NEW_UNIT_MATCH = b"\nkey=Source string\n"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True
    EDIT_TARGET: ClassVar[str | list[str]] = """= Titre=\n"
                "\n"
                "* [[Bac à sable>>Sandbox.TestPage1]]\n"
                "{{info}}\n"
                "Ne vous inquiétez pas d'écraser\n"
                "{{/info}}"
                [{0}] تىپتىكى خىزمەتنى باشلاش"""

    def test_get_language_filename(self) -> None:
        self.assertEqual(
            self.format_class.get_language_filename(
                self.MASK, self.format_class.get_language_code("cs")
            ),
            self.EXPECTED_PATH,
        )

    def test_new_unit(self) -> None:
        # This test does not make sense in this context, since we're not supposed
        # to be able to add new units.
        pass

    def test_descriptions(self) -> None:
        storage = self.parse_file(self.FILE)

        self.assertFalse(self.format_class.supports_descriptions)
        self.assertEqual([unit.notes for unit in storage.content_units], ["", ""])

    def _test_save(self, edit=False) -> None:
        self.maxDiff = None
        super()._test_save(edit)

        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))

        # Read new content
        newdata = Path(testfile).read_bytes()

        # Preserve the original XML declaration, copyright comment, and whitespace.
        original = Path(self.FILE).read_bytes()
        self.assertEqual(
            newdata.partition(b"<xwikidoc")[0],
            original.partition(b"<xwikidoc")[0],
        )
        xml_data = etree.XML(newdata)
        self.assertEqual("1", cast("_Element", xml_data.find("translation")).text)
        self.assertIs(None, xml_data.find("attachment"))
        self.assertIs(None, xml_data.find("object"))

    def translate_unit(self, units, translation_data, index, target) -> None:
        unit_to_translate, create = translation_data.find_unit(
            units[index].context, units[index].source
        )
        self.assertTrue(create)
        translation_data.add_unit(unit_to_translate)
        # ruff: ignore[private-member-access]
        translation_data.all_units[index]._unit = unit_to_translate.unit
        unit_to_translate.set_target(target)

    def test_translate_file(self) -> None:
        self.maxDiff = None
        # Parse test file
        storage = self.parse_file(self.SOURCE_FILE)
        units = storage.all_units

        # # Create appropriate target file
        translation_file = os.path.join(
            self.tempdir, os.path.basename(self.EXPECTED_PATH)
        )
        self.format_class.add_language(
            translation_file, Language.objects.get(code="it"), self.BASE
        )
        translation_data = self.format_class(
            storefile=translation_file,
            template_store=storage.template_store,
            language_code="it",
        )
        translation_units = translation_data.all_units
        self.assertEqual(self.COUNT, len(translation_units))

        expected_translation = (
            "L'area test o sandbox è una parte del wiki che si "
            "può modificare liberamente.\n\n{{info}}Non "
            "preoccupatevi >{{/info}}"
        )
        self.translate_unit(units, translation_data, 0, expected_translation)
        self.translate_unit(units, translation_data, 1, "Bac à sable")

        # Save test file
        translation_data.save()

        # Read new content
        newdata = Path(translation_file).read_bytes()

        # Read source file content
        testdata = Path(self.FILE).read_bytes()

        # Check if content matches
        self.assert_same(newdata, testdata)

    def test_save_partially_translated_file(self) -> None:
        # Parse test file
        storage = self.parse_file(self.SOURCE_FILE)
        units = storage.all_units

        # Create appropriate target file
        translation_file = os.path.join(
            self.tempdir, os.path.basename(self.EXPECTED_PATH)
        )
        self.format_class.add_language(
            translation_file, Language.objects.get(code="it"), self.BASE
        )
        translation_data = self.format_class(
            storefile=translation_file,
            template_store=storage.template_store,
            language_code="it",
        )

        # Only materialize one translated unit so untouched content units still
        # go through the XWiki save path.
        self.translate_unit(
            units,
            translation_data,
            0,
            "L'area test o sandbox e una parte del wiki che si puo modificare.",
        )

        translation_data.save()

        reloaded = self.format_class(
            storefile=translation_file,
            template_store=storage.template_store,
            language_code="it",
        )
        reloaded_units = reloaded.all_units

        self.assertEqual(self.COUNT, len(reloaded_units))
        self.assertEqual(
            "L'area test o sandbox e una parte del wiki che si puo modificare.",
            reloaded_units[0].target,
        )
        self.assertEqual(units[1].source, reloaded_units[1].source)


class TBXFormatTest(XMLMixin, BaseFormatTest):
    format_class = TBXFormat
    FILE = TEST_TBX
    BASE = ""
    MIME = "application/x-tbx"
    EXT = "tbx"
    COUNT = 5
    MASK = "tbx/*.tbx"
    EXPECTED_PATH = "tbx/cs_CZ.tbx"
    MATCH = "<martif"
    FIND = "address bar"
    FIND_MATCH = "adresní řádek"
    NEW_UNIT_MATCH = b"<term>Source string</term>"
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""

    def test_extended_metadata(self) -> None:
        storage = self.parse_file(get_test_file("fr-extended-metadata.tbx"))
        self.assertEqual(len(storage.all_units), 3)
        self.assertEqual(storage.mimetype(), self.MIME)
        self.assertEqual(storage.extension(), self.EXT)

        unit, _ = storage.find_unit("e001", "data bus")
        self.assertEqual(unit.notes, "Avoid using this term in any documentation.")
        self.assertEqual(
            unit.source_explanation, "Superseded but still found in older manuals."
        )
        self.assertEqual(unit.flags, Flags("forbidden"))
        self.assertEqual(unit.is_readonly(), False)

        unit, _ = storage.find_unit("e002", "SYS_ERR_406")
        self.assertEqual(unit.notes, "Do not translate error codes.")
        self.assertEqual(
            unit.source_explanation, "An internal code identifier not to be localized."
        )
        self.assertEqual(unit.flags, Flags("read-only"))
        self.assertEqual(unit.is_readonly(), True)

        unit, _ = storage.find_unit("e003", "combo box")
        self.assertEqual(unit.notes, "")
        self.assertEqual(unit.source_explanation, "")
        self.assertEqual(unit.flags, Flags())
        self.assertEqual(unit.is_readonly(), False)


class StringsFormatTest(BaseFormatTest):
    format_class = StringsFormat
    FILE = TEST_STRINGS
    MIME = "text/plain"
    COUNT = 3
    EXT = "strings"
    MASK = "Resources/*.lproj/Localizable.strings"
    EXPECTED_PATH = "Resources/cs-CZ.lproj/Localizable.strings"
    FIND = "hello"
    FIND_CONTEXT = "hello"
    FIND_MATCH = "Ahoj světe!"
    MATCH = "\n"
    NEW_UNIT_MATCH = b'"key" = "Source string";'
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    MONOLINGUAL = True

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertEqual(
            (newdata).strip().splitlines(),
            (testdata).strip().splitlines(),
        )


class StringsdictFormatTest(XMLMixin, BaseFormatTest):
    format_class = StringsdictFormat
    FILE = TEST_STRINGSDICT
    MIME = "application/xml"
    EXT = "stringsdict"
    COUNT = 1
    MATCH = '<plist version="1.0">'
    MASK = "Resources/*.lproj/Localizable.stringsdict"
    EXPECTED_PATH = "Resources/cs_CZ.lproj/Localizable.stringsdict"
    FIND = "Hello, world!\n"
    FIND_CONTEXT = "hello"
    FIND_MATCH = "Hello, world!\n"
    BASE = ""
    NEW_UNIT_MATCH = b"<string>Source string</string>"
    MONOLINGUAL = True
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    SUPPORTS_NOTES = False

    def test_get_plural(self) -> None:
        # Use up-to-date languages database and not the one from fixture
        Language.objects.all().delete()
        Language.objects.setup(update=False)

        # Create a storage class
        storage = self.parse_file(self.FILE)

        # Try getting plural with zero for all languages
        for language in Language.objects.iterator():
            plural = storage.get_plural(language)
            self.assertIsInstance(plural, Plural)
            self.assertNotEqual(
                plural.type,
                PLURAL_UNKNOWN,
                f"Invalid plural type for {language.code}: {plural.formula}",
            )
            self.assertEqual(
                plural.get_plural_name(0),
                "Zero",
                f"Invalid plural name for {language.code}: {plural.formula}",
            )


class FluentFormatTest(BaseFormatTest):
    format_class = FluentFormat
    FILE = TEST_FLUENT
    MIME = "text/x-fluent"
    EXT = "ftl"
    COUNT = 4
    MATCH = ""
    MASK = "locales/*/messages.ftl"
    EXPECTED_PATH = "locales/cs-CZ/messages.ftl"
    BASE = ""
    FIND = 'Ahoj "světe"!\\n'
    FIND_CONTEXT = "hello"
    FIND_MATCH = 'Ahoj "světe"!\\n'
    NEW_UNIT_MATCH = b"\nkey = Source string"
    MONOLINGUAL = True
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "fluent-type:Message"

    def test_too_complex_target_rejected(self) -> None:
        storage = self.parse_file(self.FILE)
        unit = storage.find_unit(self.FIND_CONTEXT, "")[0]
        original = unit.target
        # Below and above the recursion limit of the parser.
        for depth in (40, 300):
            payload = "{" * depth + '"x"' + "}" * depth
            with self.assertRaises(FluentContentError):
                unit.set_target(payload)
            self.assertEqual(unit.target, original)
        unit.set_target("Ahoj { $name }")
        self.assertEqual(unit.target, "Ahoj { $name }")

    def test_empty_fluent_patterns_rejected(self) -> None:
        storage = self.parse_file(self.FILE)
        unit = storage.find_unit(self.FIND_CONTEXT, "")[0]
        original = unit.target
        for value in ("\r", "x { $x ->\n   *[o] \r\r\n} y"):
            with self.subTest(value=value), self.assertRaises(FluentContentError):
                unit.set_target(value)
            self.assertEqual(unit.target, original)


class Xliff2FormatTestCase(BaseFormatTest):
    format_class = Xliff2Format
    FILE = TEST_XLIFF2
    MIME = "application/xliff+xml"
    EXT = "xliff"
    MATCH = 'trgLang="cs"'
    NEW_UNIT_MATCH = (b'<unit id="key">', b"<source>Source string</source>")
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    FIND_CONTEXT = "hello"
    BASE = TEST_XLIFF2
    NEW_UNIT_KEY = "key"
    MASK = "loc/*/default.xliff"
    EXPECTED_PATH = "loc/cs-CZ/default.xliff"
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {"xliff_placeables": "plain"}

    def test_whitespace_normalize_collapses_preserved_source(self) -> None:
        with self.temporary_file_format_param("xml_whitespace_handling", "normalize"):
            storage = self.parse_file(self.FILE)
        self.assertEqual(storage.all_units[0].source, "Hello, world!")

    def test_new_unit_whitespace_normalize(self) -> None:
        testdata = Path(self.FILE).read_bytes()
        testfile = os.path.join(self.tempdir, f"test-normalize.{self.EXT}")
        Path(testfile).write_bytes(testdata)

        with self.temporary_file_format_param("xml_whitespace_handling", "normalize"):
            storage = self.parse_file(testfile)
            storage.new_unit(self.NEW_UNIT_KEY, "Source string")
            storage.save()

        newdata = Path(testfile).read_bytes()
        self.assertIn(b'xml:space="default"', newdata)


class Xliff2WithPlaceablesTestCase(Xliff2FormatTestCase):
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {"xliff_placeables": "placeables"}
    EXPECTED_FLAGS: ClassVar[str | list[str]] = "xml-text"


class TOMLFormatTestCase(BaseFormatTest):
    format_class = TOMLFormat
    FILE = TEST_TOML
    BASE = ""
    MIME = "application/toml"
    EXT = "toml"
    FIND_CONTEXT = "hello"
    MONOLINGUAL = True
    EXPECTED_FLAGS: ClassVar[str | list[str]] = ""
    NEW_UNIT_MATCH = b'key = "Source string"'
    MATCH = "\n"
    SUPPORTS_NOTES = False


class GoI18nTOMLFormatTestCase(TOMLFormatTestCase):
    format_class = GoI18nTOMLFormat
    FILE = TEST_GO_TOML
    NEW_UNIT_MATCH = b'[key]\nother = "Source string"'


class RESJSONFormatTestCase(JSONFormatTest):
    format_class = RESJSONFormat
    FILE = TEST_RESJSON
    BASE = TEST_RESJSON
    FIND_CONTEXT = "hello"
    NEW_UNIT_MATCH = b'"_key.source": "Source string"'
    MATCH = '"_hello.source":'


class NextcloudJSONFormatTestCase(JSONFormatTest):
    format_class = NextcloudJSONFormat
    FILE = TEST_NEXTJSON
    BASE = TEST_NEXTJSON
    NEW_UNIT_MATCH = b'"Source string":'
    NEW_UNIT_TARGET = "Cílový řetězec"
    MATCH = '"translations":'

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        expected = json.loads(testdata)
        # Nextcloud omits untranslated strings when saving.
        expected["translations"] = {
            source: target
            for source, target in expected["translations"].items()
            if target
        }
        self.assertEqual(json.loads(newdata), expected)

    def test_new_untranslated_unit(self) -> None:
        testfile = Path(self.tempdir) / "new.nextjson"
        testfile.write_bytes(Path(self.FILE).read_bytes())
        storage = self.parse_file(testfile.as_posix())
        unit = storage.new_unit(self.NEW_UNIT_KEY, "Source string")
        storage.save()
        self.assertNotIn(
            "Source string", json.loads(testfile.read_bytes())["translations"]
        )

        unit.set_target(self.NEW_UNIT_TARGET)
        storage.save()
        self.assertEqual(
            json.loads(testfile.read_bytes())["translations"]["Source string"],
            self.NEW_UNIT_TARGET,
        )


class KeyValuePersistenceTest(SimpleTestCase):
    def test_target_readback_and_roundtrip(self) -> None:
        for test_class in (
            PhpFormatTest,
            LaravelPhpFormatTest,
            XWikiPropertiesFormatTest,
            XWikiPagePropertiesFormatTest,
            XWikiFullPageFormatTest,
        ):
            for target in ("Quote ' and é {0} \\path\nNext line", ""):
                with (
                    self.subTest(
                        format=test_class.format_class.format_id, target=target
                    ),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    test = test_class("test_edit")
                    filename = Path(directory, Path(test.FILE).name)
                    filename.write_bytes(Path(test.FILE).read_bytes())
                    storage = test.parse_file(str(filename), test.FILE)
                    unit = storage.all_units[test.EDIT_OFFSET]
                    original = read_stored_content(unit)
                    unit.set_target(unit.target)
                    self.assertEqual(read_stored_content(unit), original)
                    unit.set_target(target)
                    self.assertEqual(unit.target, target)
                    self.assertNotEqual(read_stored_content(unit), original)
                    storage.save()
                    reloaded = test.parse_file(str(filename), test.FILE)
                    reloaded_unit = reloaded.all_units[test.EDIT_OFFSET]
                    if not target and test.format_class is XWikiFullPageFormat:
                        # Full pages fall back to the source content.
                        self.assertEqual(reloaded_unit.target, original[0])
                    elif not target and issubclass(
                        test.format_class, XWikiPropertiesFormat
                    ):
                        # XWiki represents untranslated values with commented
                        # source placeholders, which must remain marked missing.
                        self.assertTrue(reloaded_unit.unit.missing)
                        self.assertFalse(reloaded_unit.unit.target)
                    else:
                        self.assertEqual(reloaded_unit.target, target)

    def test_laravel_plural_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory, "cs.php")
            filename.write_bytes(Path(TEST_LARAVEL).read_bytes())
            template = LaravelPhpFormat(TEST_LARAVEL, is_template=True)
            storage = LaravelPhpFormat(filename, template_store=template)
            unit, add = storage.find_unit("apples", "")
            self.assertFalse(add)
            original = read_stored_content(unit)
            target = ["One translated apple", "Many translated apples"]
            unit.set_target(target)
            self.assertEqual(unit.target, get_string(target))
            self.assertNotEqual(read_stored_content(unit), original)
            storage.save()
            reloaded = LaravelPhpFormat(filename, template_store=template)
            self.assertEqual(
                reloaded.find_unit("apples", "")[0].target, get_string(target)
            )


class MonolingualCopiedFlagsTest(FormatTestCase):
    FLAG = "max-length:77"

    def test_po_mono_clone_does_not_copy_source_flags(self) -> None:
        template = Path(self.tempdir, "en.po")
        translation = Path(self.tempdir, "cs.po")
        template.write_text(
            'msgid ""\n'
            'msgstr "Content-Type: text/plain; charset=UTF-8\\n"\n'
            "\n"
            f"#, {self.FLAG}\n"
            'msgid "hello"\n'
            'msgstr "Hello"\n',
            encoding="utf-8",
        )
        PoMonoFormat.add_language(translation, Language.objects.get(code="cs"), "")
        store = PoMonoFormat(
            translation,
            template_store=PoMonoFormat(template, is_template=True),
        )
        unit, created = store.find_unit("hello", "Hello")
        self.assertTrue(created)
        unit.set_target("Ahoj")
        store.add_unit(unit)
        store.save()

        content = translation.read_text(encoding="utf-8")
        self.assertNotIn(self.FLAG, content)
        self.assertIn(self.FLAG, template.read_text(encoding="utf-8"))

        reparsed = PoMonoFormat(
            translation,
            template_store=PoMonoFormat(template, is_template=True),
        )
        unit, created = reparsed.find_unit("hello", "Hello")
        self.assertFalse(created)
        self.assertIn(self.FLAG, unit.flags.format())
        template_unit = PoMonoFormat(template, is_template=True).find_unit(
            "hello", "Hello"
        )[0]
        self.assertIn(self.FLAG, template_unit.flags.format())

    def test_po_mono_new_language_from_base_does_not_copy_source_flags(self) -> None:
        base = Path(self.tempdir, "en.po")
        translation = Path(self.tempdir, "cs.po")
        base.write_text(
            'msgid ""\n'
            'msgstr "Content-Type: text/plain; charset=UTF-8\\n"\n'
            "\n"
            f"#, {self.FLAG}\n"
            'msgid "hello"\n'
            'msgstr "Hello"\n',
            encoding="utf-8",
        )
        PoMonoFormat.add_language(
            translation, Language.objects.get(code="cs"), base.as_posix()
        )
        content = translation.read_text(encoding="utf-8")
        self.assertNotIn(self.FLAG, content)
        self.assertIn(self.FLAG, base.read_text(encoding="utf-8"))

        store = PoMonoFormat(
            translation,
            template_store=PoMonoFormat(base, is_template=True),
        )
        unit = store.find_unit("hello", "Hello")[0]
        self.assertIn(self.FLAG, unit.flags.format())

    def test_android_clone_does_not_copy_source_flags(self) -> None:
        template = Path(self.tempdir, "strings.xml")
        translation = Path(self.tempdir, "strings-cs.xml")
        template.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<resources>\n"
            f'    <string name="hello" weblate-flags="{self.FLAG}">Hello</string>\n'
            "</resources>\n",
            encoding="utf-8",
        )
        AndroidFormat.add_language(translation, Language.objects.get(code="cs"), "")
        store = AndroidFormat(
            translation,
            template_store=AndroidFormat(template, is_template=True),
        )
        unit, created = store.find_unit("hello", "Hello")
        self.assertTrue(created)
        unit.set_target("Ahoj")
        store.add_unit(unit)
        store.save()

        content = translation.read_text(encoding="utf-8")
        self.assertNotIn(self.FLAG, content)
        self.assertIn(self.FLAG, template.read_text(encoding="utf-8"))

        reparsed = AndroidFormat(
            translation,
            template_store=AndroidFormat(template, is_template=True),
        )
        unit, created = reparsed.find_unit("hello", "Hello")
        self.assertFalse(created)
        self.assertIn(self.FLAG, unit.flags.format())

    def test_xliff_clone_does_not_copy_source_flags(self) -> None:
        template = Path(self.tempdir, "en.xlf")
        translation = Path(self.tempdir, "cs.xlf")
        template.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" datatype="plaintext">\n'
            "    <body>\n"
            f'      <trans-unit id="hello" weblate-flags="{self.FLAG}">\n'
            "        <source>Hello</source>\n"
            "        <target>Hello</target>\n"
            "      </trans-unit>\n"
            "    </body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        translation.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" target-language="cs" datatype="plaintext">\n'
            "    <body>\n"
            "    </body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        store = XliffFormat(
            translation,
            template_store=XliffFormat(template, is_template=True),
        )
        unit, created = store.find_unit("messages///hello", "Hello")
        self.assertTrue(created)
        unit.set_target("Ahoj")
        store.add_unit(unit)
        store.save()

        content = translation.read_text(encoding="utf-8")
        self.assertNotIn(self.FLAG, content)
        self.assertIn(self.FLAG, template.read_text(encoding="utf-8"))

        reparsed = XliffFormat(
            translation,
            template_store=XliffFormat(template, is_template=True),
        )
        unit, created = reparsed.find_unit("messages///hello", "Hello")
        self.assertFalse(created)
        self.assertIn(self.FLAG, unit.flags.format())

    def test_plural_clone_keeps_template_flags(self) -> None:
        template = Path(self.tempdir, "en.poxliff")
        translation = Path(self.tempdir, "cs.poxliff")
        template.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" datatype="plaintext">\n'
            "    <body>\n"
            '      <group restype="x-gettext-plurals" id="hello">\n'
            f'        <trans-unit id="hello[0]" weblate-flags="{self.FLAG}">\n'
            "          <source>one</source>\n"
            "          <target>one</target>\n"
            "        </trans-unit>\n"
            '        <trans-unit id="hello[1]" weblate-flags="max-length:40">\n'
            "          <source>many</source>\n"
            "          <target>many</target>\n"
            "        </trans-unit>\n"
            "      </group>\n"
            "    </body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        translation.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" target-language="cs" datatype="plaintext">\n'
            "    <body></body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        template_store = PoXliffFormat(template, is_template=True)
        store = PoXliffFormat(translation, template_store=template_store)
        unit = store.all_units[0]
        unit.clone_template()
        template_store.save()

        saved_template = template.read_text(encoding="utf-8")
        self.assertIn(self.FLAG, saved_template)
        self.assertIn("max-length:40", saved_template)
        self.assertEqual(
            [nested.xmlelement.get("weblate-flags") for nested in unit.unit.units],
            [None, None],
        )

    def test_plural_clone_edit_save_writes_target(self) -> None:
        template = Path(self.tempdir, "en.poxliff")
        translation = Path(self.tempdir, "cs.poxliff")
        template.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" datatype="plaintext">\n'
            "    <body>\n"
            '      <group restype="x-gettext-plurals" id="hello">\n'
            f'        <trans-unit id="hello[0]" weblate-flags="{self.FLAG}">\n'
            "          <source>one</source>\n"
            "          <target>one</target>\n"
            "        </trans-unit>\n"
            '        <trans-unit id="hello[1]" weblate-flags="max-length:40">\n'
            "          <source>many</source>\n"
            "          <target>many</target>\n"
            "        </trans-unit>\n"
            "      </group>\n"
            "    </body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        translation.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" target-language="cs" datatype="plaintext">\n'
            "    <body></body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        template_store = PoXliffFormat(template, is_template=True)
        store = PoXliffFormat(translation, template_store=template_store)
        unit = store.all_units[0]
        unit.clone_template()
        unit.set_target(["jedna", "mnoho"])
        unit.set_state(STATE_TRANSLATED)
        store.add_unit(unit)
        store.save()
        template_store.save()

        saved = translation.read_text(encoding="utf-8")
        self.assertIn("jedna", saved)
        self.assertIn("mnoho", saved)
        self.assertNotIn("<target>one</target>", saved)
        self.assertNotIn("<target>many</target>", saved)
        self.assertIn('state="translated"', saved)
        saved_template = template.read_text(encoding="utf-8")
        self.assertIn(self.FLAG, saved_template)
        self.assertIn("max-length:40", saved_template)

        reparsed = PoXliffFormat(
            translation,
            template_store=PoXliffFormat(template, is_template=True),
        )
        self.assertEqual(reparsed.all_units[0].target, "jedna\x1e\x1emnoho")

    def test_xliff_edit_keeps_extension_namespace(self) -> None:
        extension_ns = "urn:example:xliff-extension"
        translation = Path(self.tempdir, "cs.poxliff")
        translation.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">\n'
            '  <file original="messages" source-language="en" target-language="cs" datatype="plaintext">\n'
            "    <body>\n"
            '      <trans-unit id="hello">\n'
            "        <source>Hello</source>\n"
            "        <target>Hello</target>\n"
            f'        <ext:meta xmlns:ext="{extension_ns}">keep-me</ext:meta>\n'
            "      </trans-unit>\n"
            "    </body>\n"
            "  </file>\n"
            "</xliff>\n",
            encoding="utf-8",
        )
        store = PoXliffFormat(translation)
        unit = store.all_units[0]
        unit.set_target("Ahoj")
        store.save()

        saved = etree.parse(translation.as_posix())
        meta = saved.xpath("//*[local-name()='meta']")[0]
        self.assertEqual(etree.QName(meta).namespace, extension_ns)
        self.assertEqual(meta.text, "keep-me")

        reparsed = PoXliffFormat(translation)
        self.assertEqual(reparsed.all_units[0].target, "Ahoj")

    def test_xml_clone_without_flags_keeps_shared_element(self) -> None:
        template = Path(self.tempdir, "strings.xml")
        translation = Path(self.tempdir, "strings-cs.xml")
        template.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<resources>\n"
            '    <string name="hello">Hello</string>\n'
            "</resources>\n",
            encoding="utf-8",
        )
        AndroidFormat.add_language(translation, Language.objects.get(code="cs"), "")
        store = AndroidFormat(
            translation,
            template_store=AndroidFormat(template, is_template=True),
        )
        unit, created = store.find_unit("hello", "Hello")
        self.assertTrue(created)
        unit.clone_template()
        self.assertIs(unit.unit.xmlelement, unit.template.xmlelement)

    def test_bilingual_new_language_keeps_flags(self) -> None:
        base = Path(self.tempdir, "messages.po")
        translation = Path(self.tempdir, "cs.po")
        base.write_text(
            'msgid ""\n'
            'msgstr "Content-Type: text/plain; charset=UTF-8\\n"\n'
            "\n"
            f"#, {self.FLAG}\n"
            'msgid "Hello"\n'
            'msgstr ""\n',
            encoding="utf-8",
        )
        PoFormat.add_language(
            translation, Language.objects.get(code="cs"), base.as_posix()
        )
        self.assertIn(self.FLAG, translation.read_text(encoding="utf-8"))
