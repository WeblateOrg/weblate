# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import csv
import json
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from io import BytesIO, StringIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from lxml import etree
from translate.storage.jsonl10n import JsonNestedFile
from translate.storage.properties import stringsfile, stringsutf8file

from weblate.checks.flags import Flags
from weblate.formats.base import EmptyFormat
from weblate.formats.exporters import (
    AndroidResourceExporter,
    CSVExporter,
    JSONExporter,
    JSONNestedExporter,
    MoExporter,
    MultiCSVExporter,
    PoExporter,
    PoXliffExporter,
    StringsExporter,
    TBXExporter,
    XliffExporter,
    XlsxExporter,
)
from weblate.formats.helpers import (
    CSV_PLURAL_FIELDNAMES,
    NamedBytesIO,
    format_csv_id_hash,
)
from weblate.formats.multi import MultiCSVFormat
from weblate.lang.models import Language, Plural
from weblate.trans.models import (
    Comment,
    Component,
    Project,
    Suggestion,
    Translation,
    Unit,
)
from weblate.trans.tests.test_models import BaseTestCase
from weblate.trans.tests.utils import RepoTestMixin
from weblate.utils.state import STATE_EMPTY, STATE_TRANSLATED
from weblate.utils.views import download_translation_file

if TYPE_CHECKING:
    from weblate.formats.exporters import (
        BaseExporter,
    )

    # Expose test-case assertions to type checkers without making the mixin a
    # TestCase at runtime, where pytest would collect its tests separately.
    ExporterTestBase = BaseTestCase
else:
    ExporterTestBase = object


class ExporterTestMixin(ExporterTestBase):
    _class: type[BaseExporter] = PoExporter
    _has_context = True
    _has_comments = True
    _default_context = ""

    def get_exporter(self, lang=None, **kwargs):
        if lang is None:
            lang, created = Language.objects.get_or_create(code="xx")
            if created:
                Plural.objects.create(language=lang)
        return self._class(
            language=lang,
            source_language=Language.objects.get(code="en"),
            project=Project(slug="test", name="TEST"),
            **kwargs,
        )

    def check_export(self, exporter):
        output = exporter.serialize()
        self.assertIsNotNone(output)
        return output

    def check_plurals(self, result) -> None:
        self.assertIn(b"msgid_plural", result)
        self.assertIn(b"msgstr[2]", result)

    def check_unit(
        self,
        nplurals=3,
        template=None,
        source_info=None,
        file_format="xliff",
        file_format_params=None,
        project_flags="",
        component_flags="",
        **kwargs,
    ):
        formula = "n==0 ? 0 : n==1 ? 1 : 2" if nplurals == 3 else "0"
        lang = Language.objects.create(code="zz")
        plural = Plural.objects.create(language=lang, number=nplurals, formula=formula)
        project = Project(slug="test", check_flags=project_flags)
        component = Component(
            slug="comp",
            check_flags=component_flags,
            project=project,
            file_format=file_format,
            file_format_params=file_format_params or {},
            template=template,
            source_language=Language.objects.get(code="en"),
        )
        translation = Translation(language=lang, component=component, plural=plural)
        # Fake file format to avoid need for actual files
        translation.store = EmptyFormat(NamedBytesIO("", b""))
        kwargs.setdefault("context", self._default_context)
        unit = Unit(translation=translation, id_hash=-1, pk=-1, **kwargs)
        if source_info:
            for key, value in source_info.items():
                setattr(unit, key, value)
            # The dashes need special handling in XML based formats
            unit.__dict__["unresolved_comments"] = [
                Comment(comment="Weblate translator comment ---- ")
            ]
            unit.__dict__["suggestions"] = [
                Suggestion(target="Weblate translator suggestion")
            ]
        else:
            unit.__dict__["unresolved_comments"] = []
        unit.source_unit = unit
        exporter = self.get_exporter(lang, translation=translation)
        exporter.add_unit(unit)
        return self.check_export(exporter)

    def test_unit(self) -> None:
        self.check_unit(source="xxx", target="yyy")

    def test_unit_mono(self) -> None:
        self.check_unit(source="xxx", target="yyy", template="template")

    def test_unit_markup(self) -> None:
        self.check_unit(source="<b>foo</b>", target="<b>bar</b>")

    def test_unit_location(self) -> None:
        self.check_unit(source="xxx", target="yyy", location="file.c:333, file.c:444")

    def test_unit_location_custom(self) -> None:
        self.check_unit(
            source="xxx", target="yyy", location="docs/config.md:block 1 (header)"
        )

    @pytest.mark.filterwarnings("ignore:String contains control characters:UserWarning")
    def test_unit_special(self) -> None:
        self.check_unit(source="bar\x1e\x1efoo", target="br\x1eff")

    def test_unit_bom(self) -> None:
        self.check_unit(source="For example ￾￾", target="For example ￾￾")

    def _encode(self, string):
        return string.encode("utf-8")

    def test_unit_plural(self) -> None:
        result = self.check_unit(
            source="xxx\x1e\x1efff",
            target="yyy\x1e\x1efff\x1e\x1ewww",
            state=STATE_TRANSLATED,
        )
        self.check_plurals(result)

    def test_unit_plural_one(self) -> None:
        self.check_unit(
            nplurals=1, source="xxx\x1e\x1efff", target="yyy", state=STATE_TRANSLATED
        )

    def test_unit_not_translated(self) -> None:
        self.check_unit(
            nplurals=1, source="xxx\x1e\x1efff", target="yyy", state=STATE_EMPTY
        )

    def test_context(self) -> None:
        result = self.check_unit(
            source="foo", target="bar", context="context", state=STATE_TRANSLATED
        )
        if self._has_context:
            self.assertIn(self._encode("context"), result)
        elif self._has_context is not None:
            self.assertNotIn(self._encode("context"), result)

    def test_extra_info(self) -> None:
        result = self.check_unit(
            source="foo",
            target="bar",
            context="context",
            state=STATE_TRANSLATED,
            source_info={
                "extra_flags": "max-length:200",
                # The dashes need special handling in XML based formats
                "explanation": "Context in Weblate\n------------------\n",
            },
        )
        if self._has_context:
            self.assertIn(self._encode("context"), result)
        elif self._has_context is not None:
            self.assertNotIn(self._encode("context"), result)
        if self._has_comments:
            self.assertIn(self._encode("Context in Weblate"), result)
            self.assertIn(self._encode("Weblate translator comment"), result)
            self.assertIn(self._encode("Suggested in Weblate"), result)
            self.assertIn(self._encode("Weblate translator suggestion"), result)


class PoExporterTest(ExporterTestMixin, BaseTestCase):
    def test_matching_file_format_params(self) -> None:
        long_text = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 3

        result = self.check_unit(
            nplurals=1,
            source="source",
            target=long_text,
            state=STATE_TRANSLATED,
            file_format_params={"po_line_wrap": -1},
        ).decode()

        self.assertIn(f'msgstr "{long_text}"', result)

    def test_headers_config(
        self, language_team: bool = True, x_generator: bool = True
    ) -> None:
        result = self.check_unit(
            source="xxx",
            target="yyy",
            file_format_params={
                "po_set_language_team": language_team,
                "po_set_x_generator": x_generator,
            },
        ).decode()
        self.assertEqual(language_team, "Language-Team: <http://example.com/" in result)
        self.assertEqual(x_generator, "X-Generator: Weblate " in result)

    def test_headers_config_off(self) -> None:
        self.test_headers_config(language_team=False, x_generator=False)


class PoXliffExporterTest(ExporterTestMixin, BaseTestCase):
    _class = PoXliffExporter
    _has_context = True

    def test_inherited_flags_round_trip(self) -> None:
        project = "placeholders" + ":word" * 600
        component = "replacements" + ":old:new" * 300
        result = self.check_unit(
            source="source",
            target="target",
            project_flags=project,
            component_flags=component,
            flags="c-format",
            extra_flags="ignore-same",
        )
        (element,) = etree.fromstring(result).xpath("//*[@weblate-flags]")
        imported = Flags(element).format_for_storage()
        self.assertEqual(
            Flags(project, component, imported),
            Flags(project, component, "c-format, ignore-same"),
        )

    def test_flags_control_characters(self) -> None:
        result = self.check_unit(
            source="source",
            target="target",
            extra_flags='placeholders:"pří\x00\x1e\ufffe\uffffklad<&>"',
        )
        xml = etree.fromstring(result)
        self.assertEqual(xml.xpath("//@weblate-flags"), ["placeholders:příklad<&>"])

    def check_plurals(self, result) -> None:
        self.assertIn(b"[2]", result)

    def test_xml_nodes(self) -> None:
        xml = """<xliff:g
            xmlns:xliff="urn:oasis:names:tc:xliff:document:1.2"
            example="Launcher3"
            id="app_name">
            %1$s
        </xliff:g>"""
        result = self.check_unit(source=f"x {xml}", target=f"y {xml}").decode()
        self.assertIn("<g", result)

    def test_html(self) -> None:
        result = self.check_unit(
            source="x <b>test</b>", target="y <b>test</b>"
        ).decode()
        self.assertIn("<source>x <b>test</b></source>", result)
        self.assertIn('<target state="translated">y <b>test</b></target>', result)

    def test_php_code(self) -> None:
        text = """<?php
if (!defined("FILENAME")){
define("FILENAME",0);
/*
* @author AUTHOR
*/

class CLASSNAME extends BASECLASS {
  //constructor
  function CLASSNAME(){
   BASECLASS::BASECLASS();
  }
 }
}
?>"""
        result = self.check_unit(source=f"x {text}", target=f"y {text}").decode()
        self.assertIn("&lt;?php", result)


class XliffExporterTest(PoXliffExporterTest):
    _class = XliffExporter

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        return


class TBXExporterTest(ExporterTestMixin, BaseTestCase):
    _class = TBXExporter
    _has_context = True

    def test_native_flags_round_trip_at_limit(self) -> None:
        explicit = "placeholders" + ":word" * 1024
        result = self.check_unit(
            source="source",
            target="target",
            details={"tbx_flags": {"explicit": explicit, "read_only": False}},
            extra_flags="ignore-same",
        )
        (element,) = etree.fromstring(result).xpath("//*[@weblate-flags]")
        self.assertEqual(Flags(element).format_for_storage(), explicit)

    def test_flags_control_characters(self) -> None:
        result = self.check_unit(
            source="source",
            target="target",
            extra_flags='placeholders:"pří\x00\x1e\ufffe\uffffklad<&>"',
        )
        xml = etree.fromstring(result)
        self.assertEqual(xml.xpath("//@weblate-flags"), ["placeholders:příklad<&>"])

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        return

    def test_source_language_export_uses_single_langset(self) -> None:
        language = Language.objects.get(code="en")
        project = Project(slug="test")
        component = Component(
            slug="comp",
            project=project,
            file_format="tbx",
            source_language=language,
        )
        translation = Translation(
            language=language, component=component, plural=language.plural
        )
        translation.store = EmptyFormat(NamedBytesIO("", b""))
        unit = Unit(
            translation=translation,
            id_hash=-1,
            pk=-1,
            explanation="Source definition",
            source="hello",
            target="hello",
            state=STATE_TRANSLATED,
        )
        unit.__dict__["unresolved_comments"] = []
        unit.__dict__["suggestions"] = []
        unit.source_unit = unit

        exporter = self.get_exporter(language, translation=translation)
        exporter.add_unit(unit)
        result = self.check_export(exporter)

        self.assertEqual(result.count(b'<langSet xml:lang="en">'), 1)


class MoExporterTest(ExporterTestMixin, BaseTestCase):
    _class = MoExporter
    _has_context = True
    _has_comments = False

    def check_plurals(self, result) -> None:
        self.assertIn(b"www", result)

    def test_matching_file_format_params(self) -> None:
        exporter = self.get_exporter(
            translation=Translation(
                language=Language.objects.create(code="zz-mo"),
                component=Component(
                    slug="comp",
                    project=Project(slug="test"),
                    file_format="po",
                    file_format_params={"po_line_wrap": -1},
                    source_language=Language.objects.get(code="en"),
                ),
                plural=Plural.objects.create(
                    language=Language.objects.get(code="zz-mo"),
                    number=1,
                    formula="0",
                ),
            )
        )

        self.assertFalse(hasattr(exporter.storage, "wrapper"))


class CSVExporterTest(ExporterTestMixin, BaseTestCase):
    _class = CSVExporter
    _has_context = True

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        pass

    def test_plural_rows(self) -> None:
        output = self.check_unit(
            source="%(count)s file\x1e\x1e%(count)s files",
            target="\x1e\x1e%(count)s soubory\x1e\x1e%(count)s souborů",
            state=STATE_TRANSLATED,
        ).decode()

        self.assertNotIn("multistring", output)
        self.assertNotIn("\x1e", output)

        rows = list(csv.DictReader(StringIO(output)))
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["target_plural_form"] for row in rows], ["0", "1", "2"])
        self.assertEqual(
            [row["target"] for row in rows],
            ["", "'%(count)s soubory'", "'%(count)s souborů'"],
        )
        self.assertEqual(
            [row["id_hash"] for row in rows],
            [format_csv_id_hash(-1)] * 3,
        )

    def test_multivalue_units_are_not_exported_as_plural_rows(self) -> None:
        output = self.check_unit(
            nplurals=1,
            file_format="csv-multi",
            source="Source A\x1e\x1eSource B",
            target="Target A\x1e\x1eTarget B",
            state=STATE_TRANSLATED,
        ).decode()

        rows = list(csv.DictReader(StringIO(output)))
        self.assertEqual(len(rows), 1)
        for field in CSV_PLURAL_FIELDNAMES:
            self.assertNotIn(field, rows[0])
        self.assertIn("Target A", rows[0]["target"])

    def test_non_matching_encoding_params(self) -> None:
        exporter = self.get_exporter(
            translation=Translation(
                language=Language.objects.create(code="zz-csv-other"),
                component=Component(
                    slug="comp",
                    project=Project(slug="test"),
                    file_format="csv",
                    file_format_params={"properties_encoding": "utf-16"},
                    source_language=Language.objects.get(code="en"),
                ),
                plural=Plural.objects.create(
                    language=Language.objects.get(code="zz-csv-other"),
                    number=1,
                    formula="0",
                ),
            )
        )

        self.assertNotEqual(exporter.storage.encoding, "utf-16")

    def test_escaping(self) -> None:
        output = self.check_unit(
            source='=HYPERLINK("https://weblate.org/"&A1, "Weblate")', target="yyy"
        )
        self.assertIn(b"\"'=HYPERLINK", output)

    def test_escaping_hidden_formula_prefixes(self) -> None:
        output = self.check_unit(
            nplurals=1,
            file_format="csv",
            source="\ufeff=1+1",
            target="\u034f=1+1",
            state=STATE_TRANSLATED,
        ).decode()
        row = next(csv.DictReader(StringIO(output)))
        self.assertEqual(row["source"], "'\ufeff=1+1'")
        self.assertEqual(row["target"], "'\u034f=1+1'")

    def test_escaping_location(self) -> None:
        output = self.check_unit(
            nplurals=1,
            file_format="csv",
            source="xxx",
            target="yyy",
            location="file.c:333, =1+1",
            state=STATE_TRANSLATED,
        ).decode()
        row = next(csv.DictReader(StringIO(output)))
        self.assertEqual(row["location"], "'=1+1'")


class XlsxExporterTest(ExporterTestMixin, BaseTestCase):
    _class = XlsxExporter
    _has_context = False
    _has_comments = False

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        pass

    def test_plural_rows(self) -> None:
        from openpyxl import load_workbook  # ruff: ignore[import-outside-top-level]

        output = self.check_unit(
            source="%(count)s file\x1e\x1e%(count)s files",
            target="\x1e\x1e%(count)s soubory\x1e\x1e%(count)s souborů",
            state=STATE_TRANSLATED,
        )

        workbook = load_workbook(BytesIO(output))
        worksheet = workbook.active
        if worksheet is None:
            msg = "Workbook has no active worksheet."
            raise AssertionError(msg)
        rows = list(worksheet.iter_rows(values_only=True))
        headers = rows[0]
        data = [dict(zip(headers, row, strict=True)) for row in rows[1:]]

        self.assertEqual(len(data), 3)
        self.assertEqual([row["target_plural_form"] for row in data], ["0", "1", "2"])
        self.assertEqual(data[0]["target"], None)
        self.assertEqual(
            [row["id_hash"] for row in data],
            [format_csv_id_hash(-1)] * 3,
        )

    def test_multivalue_units_are_not_exported_as_plural_rows(self) -> None:
        from openpyxl import load_workbook  # ruff: ignore[import-outside-top-level]

        output = self.check_unit(
            nplurals=1,
            file_format="csv-multi",
            source="Source A\x1e\x1eSource B",
            target="Target A\x1e\x1eTarget B",
            state=STATE_TRANSLATED,
        )

        workbook = load_workbook(BytesIO(output))
        worksheet = workbook.active
        if worksheet is None:
            msg = "Workbook has no active worksheet."
            raise AssertionError(msg)
        rows = list(worksheet.iter_rows(values_only=True))
        headers = rows[0]
        data = [dict(zip(headers, row, strict=True)) for row in rows[1:]]

        self.assertEqual(len(data), 1)
        for field in CSV_PLURAL_FIELDNAMES:
            self.assertNotIn(field, data[0])
        target = data[0]["target"]
        if not isinstance(target, str):
            msg = f"Unexpected target cell value: {target!r}"
            raise TypeError(msg)
        self.assertIn("Target A", target)


class AndroidResourceExporterTest(ExporterTestMixin, BaseTestCase):
    _class = AndroidResourceExporter
    _has_comments = False
    _default_context = "test_string"

    def export_contexts(self, contexts: list[str], *, individual: bool = False):
        exporter = self.get_exporter()
        component = Component(
            project=Project(slug="test"),
            file_format="json",
            source_language=Language.objects.get(code="en"),
        )
        translation = Translation(
            component=component,
            language=exporter.language,
            plural=exporter.plural,
        )
        translation.store = EmptyFormat(NamedBytesIO("", b""))
        units = []
        for index, context in enumerate(contexts):
            unit = Unit(
                translation=translation,
                source="source",
                target=f"target {index}",
                context=context,
                id_hash=-1,
                state=STATE_TRANSLATED,
            )
            unit.source_unit = unit
            unit.__dict__["unresolved_comments"] = []
            unit.__dict__["suggestions"] = []
            units.append(unit)
        if individual:
            for unit in units:
                exporter.add_unit(unit)
        else:
            exporter.add_units(units)
        self.assertEqual([unit.context for unit in units], contexts)
        return etree.fromstring(exporter.serialize())

    def test_invalid_keys(self) -> None:
        contexts = ["", "with spaces", "1leading_digit", "control\x01character"]
        result = self.export_contexts(contexts)
        self.assertEqual(len(result), len(contexts))
        self.assertEqual(len({item.get("name") for item in result}), len(contexts))
        for index, item in enumerate(result):
            self.assertRegex(item.get("name"), r"^weblate_[a-f0-9]+(?:_[0-9]+)?$")
            self.assertEqual(item.text, f"target {index}")
        self.assertEqual(
            etree.tostring(result), etree.tostring(self.export_contexts(contexts))
        )

    def test_valid_keys(self) -> None:
        contexts = ["hello", "_private", "some.dotted-name"]
        result = self.export_contexts(contexts)
        self.assertEqual([item.get("name") for item in result], contexts)

    def test_generated_key_collision(self) -> None:
        generated = f"weblate_{Unit(id_hash=-1).checksum}"
        for contexts in (["", generated], [generated, ""]):
            with self.subTest(contexts=contexts):
                result = self.export_contexts(contexts)
                expected = [context or f"{generated}_2" for context in contexts]
                self.assertEqual([item.get("name") for item in result], expected)
                self.assertEqual(
                    [item.text for item in result], ["target 0", "target 1"]
                )

    def test_individual_generated_key_collision(self) -> None:
        generated = f"weblate_{Unit(id_hash=-1).checksum}"
        result = self.export_contexts([generated, "", "invalid key"], individual=True)
        self.assertEqual(
            [item.get("name") for item in result],
            [generated, f"{generated}_2", f"{generated}_3"],
        )

    def test_invalid_plural_key(self) -> None:
        result = etree.fromstring(
            self.check_unit(
                nplurals=2,
                context="",
                source="one\x1e\x1eother",
                target="first\x1e\x1esecond",
                state=STATE_TRANSLATED,
            )
        )
        self.assertEqual(result[0].tag, "plurals")
        self.assertRegex(result[0].get("name", ""), r"^weblate_[a-f0-9]+$")
        self.assertEqual([item.text for item in result[0]], ["first", "second"])

    def check_plurals(self, result) -> None:
        self.assertIn(b"<plural", result)


class JSONExporterTest(ExporterTestMixin, BaseTestCase):
    _class = JSONExporter
    _has_comments = False

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        pass


class JSONNestedExporterTest(JSONExporterTest):
    _class = JSONNestedExporter

    def export_contexts(self, contexts: list[str]):
        exporter = self.get_exporter()
        translation = Translation(
            component=Component(
                project=Project(slug="test"),
                file_format="json",
                source_language=Language.objects.get(code="en"),
            ),
            language=exporter.language,
            plural=exporter.plural,
        )
        translation.store = EmptyFormat(NamedBytesIO("", b""))
        units = []
        for context in contexts:
            unit = Unit(
                translation=translation,
                source="source",
                target=context,
                context=context,
                id_hash=-1,
                state=STATE_TRANSLATED,
            )
            unit.source_unit = unit
            unit.__dict__["unresolved_comments"] = []
            unit.__dict__["suggestions"] = []
            units.append(unit)
        exporter.add_units(units)
        return json.loads(exporter.serialize())

    def test_nested_keys(self) -> None:
        self.assertEqual(
            self.export_contexts(["key.list[0]", "key.list[2]", "key.other"]),
            {
                "key": {
                    "list": ["key.list[0]", None, "key.list[2]"],
                    "other": "key.other",
                }
            },
        )

    def test_list_index_padding(self) -> None:
        """Keys are stored as paths only while lists stay reasonably filled."""
        limit = JSONNestedExporter.max_list_padding
        huge = "huge[20000000]"
        dense = [f"dense[{index}]" for index in range(limit + 10)]
        sparse = [f"sparse{index}[{limit // 4}]" for index in range(8)]
        result = self.export_contexts([huge, *dense, *sparse])
        # The index is not used to allocate a list
        self.assertEqual(result.pop(huge), huge)
        # Long lists without gaps are not limited
        self.assertEqual(result.pop("dense"), dense)
        # The placeholders are limited for the whole file
        for position, context in enumerate(sparse):
            if position < 4:
                self.assertEqual(
                    result.pop(f"sparse{position}"),
                    [None] * (limit // 4) + [context],
                )
            else:
                self.assertEqual(result.pop(context), context)
        self.assertEqual(result, {})

    def test_nesting_depth(self) -> None:
        limit = JSONNestedExporter.max_depth
        deep = ".".join("a" * (limit + 1))
        shallow = ".".join("b" * limit)
        result = self.export_contexts([deep, shallow])
        self.assertEqual(result.pop(deep), deep)
        for _level in range(limit):
            self.assertEqual(list(result), ["b"])
            result = result["b"]
        self.assertEqual(result, shallow)

        root_list_key = "[0]." + ".".join(["c"] * (limit - 1))
        result = self.export_contexts([root_list_key])[0]
        for _level in range(limit - 1):
            self.assertEqual(list(result), ["c"])
            result = result["c"]
        self.assertEqual(result, root_list_key)

    def test_sparse_root_list_preserves_all_keys(self) -> None:
        self.assertEqual(self.export_contexts(["[0]", "[1]"]), ["[0]", "[1]"])
        self.assertEqual(
            self.export_contexts(["[0]", "[20000000]"]),
            {"[0]": "[0]", "[20000000]": "[20000000]"},
        )

    def test_overdepth_key_skips_nested_parser(self) -> None:
        key = ".".join(["a"] * 1000)
        with patch.object(
            JsonNestedFile.UnitClass.IdClass,
            "from_string",
            side_effect=AssertionError("nested parser called"),
        ):
            self.assertEqual(self.export_contexts([key]), {key: key})

    def test_overdepth_root_list_preserves_flat_keys(self) -> None:
        deep = "[0]." + ".".join(["a"] * 40)
        self.assertEqual(
            self.export_contexts([deep, "[1]"]), {deep: deep, "[1]": "[1]"}
        )


class StringsExporterTest(ExporterTestMixin, BaseTestCase):
    _class = StringsExporter
    _has_comments = False

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        pass

    def test_multiline_key(self) -> None:
        context = "This plugin could not be loaded.\nIt may have been deleted."
        result = self.check_unit(
            nplurals=1,
            context=context,
            source="Source",
            target="Translation",
            state=STATE_TRANSLATED,
        )
        storage = stringsutf8file(BytesIO(result))
        self.assertEqual(len(storage.units), 1)
        self.assertEqual(storage.personality.decode(storage.units[0].getid()), context)
        self.assertEqual(storage.units[0].source, "Translation")

    def test_key_escapes(self) -> None:
        context = 'tab\tnewline\nreturn\r literal \\n quoted \\"value" trailing\\'
        result = self.check_unit(
            nplurals=1,
            file_format="json",
            context=context,
            source="Source",
            target="Translation",
            state=STATE_TRANSLATED,
        )
        storage = stringsutf8file(BytesIO(result))
        self.assertEqual(len(storage.units), 1)
        self.assertEqual(storage.personality.decode(storage.units[0].getid()), context)
        self.assertEqual(storage.units[0].source, "Translation")

    def test_native_key_escapes(self) -> None:
        context = r'newline\n tab\t backslash\\ "quoted" trailing\\'
        result = self.check_unit(
            nplurals=1,
            file_format="strings",
            file_format_params={"strings_encoding": "utf-16"},
            context=context,
            source="Source",
            target="Translation",
            state=STATE_TRANSLATED,
        )
        storage = stringsfile(BytesIO(result))
        self.assertEqual(len(storage.units), 1)
        self.assertEqual(storage.units[0].getid(), context)
        self.assertEqual(storage.units[0].source, "Translation")

    def test_matching_encoding_params(self) -> None:
        exporter = self.get_exporter(
            translation=Translation(
                language=Language.objects.create(code="zz-strings"),
                component=Component(
                    slug="comp",
                    project=Project(slug="test"),
                    file_format="strings",
                    file_format_params={"strings_encoding": "utf-16"},
                    source_language=Language.objects.get(code="en"),
                ),
                plural=Plural.objects.create(
                    language=Language.objects.get(code="zz-strings"),
                    number=1,
                    formula="0",
                ),
            )
        )

        self.assertEqual(exporter.storage.encoding, "utf-16")


class MultiCSVExporterTest(ExporterTestMixin, RepoTestMixin, BaseTestCase):
    _class = MultiCSVExporter
    _has_context = True

    def check_plurals(self, result) -> None:
        # Doesn't support plurals
        pass

    def test_escaping_hidden_formula_prefixes(self) -> None:
        output = self.check_unit(
            nplurals=1,
            file_format="csv-multi",
            source="\u200b=1+1",
            target="\ufeff=1+1",
            state=STATE_TRANSLATED,
        ).decode()
        row = next(csv.DictReader(StringIO(output)))
        self.assertEqual(row["source"], "'\u200b=1+1'")
        self.assertEqual(row["target"], "'\ufeff=1+1'")

    def test_escaping_location(self) -> None:
        output = self.check_unit(
            nplurals=1,
            file_format="csv-multi",
            source="xxx",
            target="yyy",
            location="=2+2, =1+1",
            state=STATE_TRANSLATED,
        ).decode()
        row = next(csv.DictReader(StringIO(output)))
        self.assertEqual(row["location"], "'=1+1'")

    def test_multivalue_units(self) -> None:
        """Test that multivalue units are exported as separate rows."""
        # Create a translation with multiple units having the same id_hash
        lang = Language.objects.create(code="zz")
        plural = Plural.objects.create(language=lang, number=1, formula="0")
        project = Project(slug="test")
        component = Component(
            slug="comp",
            project=project,
            file_format="po",
            source_language=Language.objects.get(code="en"),
        )
        translation = Translation(language=lang, component=component, plural=plural)
        translation.store = EmptyFormat(NamedBytesIO("", b""))

        # Create multiple units with the same id_hash (simulating multivalue)
        unit1 = Unit(
            translation=translation,
            id_hash=12345,
            pk=1,
            source="Hello",
            target="Ahoj",
            state=STATE_TRANSLATED,
        )
        unit1.source_unit = unit1  # Set source_unit to itself
        unit1.__dict__["unresolved_comments"] = []

        unit2 = Unit(
            translation=translation,
            id_hash=12345,  # Same id_hash as unit1
            pk=2,
            source="Hello",
            target="Zdravím",
            state=STATE_TRANSLATED,
        )
        unit2.source_unit = unit2  # Set source_unit to itself
        unit2.__dict__["unresolved_comments"] = []

        # Test the exporter
        exporter = self.get_exporter(lang, translation=translation)

        # Add both units to the exporter
        exporter.add_unit(unit1)
        exporter.add_unit(unit2)

        # Get the export result
        result = self.check_export(exporter)

        # Check that both translations appear in the CSV
        result_str = result.decode("utf-8")
        self.assertIn("Ahoj", result_str)
        self.assertIn("Zdravím", result_str)

        # Check that both appear as separate rows (not combined with pipes)
        lines = result_str.split("\n")
        ahoj_lines = [line for line in lines if "Ahoj" in line]
        zdravim_lines = [line for line in lines if "Zdravím" in line]

        self.assertGreater(len(ahoj_lines), 0, "Ahoj translation not found")
        self.assertGreater(len(zdravim_lines), 0, "Zdravím translation not found")

        # Verify they are separate rows (not combined)
        self.assertNotIn("Ahoj|Zdravím", result_str)
        self.assertNotIn("Zdravím|Ahoj", result_str)

    def test_string_filter(self) -> None:
        """Test that string filtering works correctly."""
        result = self.check_unit(
            source='=HYPERLINK("https://weblate.org/"&A1, "Weblate")', target="yyy"
        )
        # Should escape Excel formulas
        self.assertIn(b"\"'=HYPERLINK", result)

    def test_real_multivalue_data(self) -> None:
        """Test multivalue export with real data from CSV file - integration test."""
        # Create a temporary directory for the git repository
        with tempfile.TemporaryDirectory() as temp_dir:
            git_dir = os.path.join(temp_dir, "git")
            os.makedirs(git_dir)

            # Initialize git repository

            # ruff: ignore[start-process-with-partial-path]
            subprocess.run(["git", "init"], cwd=git_dir, check=True)
            subprocess.run(
                # ruff: ignore[start-process-with-partial-path]
                ["git", "config", "user.name", "Test User"],
                cwd=git_dir,
                check=True,
            )
            subprocess.run(
                # ruff: ignore[start-process-with-partial-path]
                ["git", "config", "user.email", "test@example.com"],
                cwd=git_dir,
                check=True,
            )
            # ruff: ignore[start-process-with-partial-path]
            subprocess.run(["git", "branch", "-M", "main"], cwd=git_dir, check=True)

            # Create the CSV file with real data
            csv_content = '''"source","target","context","developer_comments"
"Radiofrequency destruction of stellate ganglion","Radiofrekvenční destrukce hvězdicového ganglia","231401001","http://snomed.info/id/231401001 - Radiofrequency destruction of stellate ganglion (procedure)"
"231401001","Radiofrekvenční destrukce hvězdicového ganglia ALT","231401001",""
"Incision of maxilla with insertion and adjustment of fixed rapid maxillary expansion appliance","Incize horní čelisti s nasazením a nastavením fixního rychlého čelistního expanzního aparátu","1231171000","http://snomed.info/id/1231171000 - Incision of maxilla with insertion and adjustment of fixed rapid maxillary expansion appliance (procedure)"
"Primary open reduction of fracture and functional bracing","Primární otevřená redukce zlomeniny a funkční ortéza","179054002","http://snomed.info/id/179054002 - Primary open reduction of fracture and functional bracing (procedure)"'''

            csv_file_path = os.path.join(git_dir, "test.csv")
            Path(csv_file_path).write_text(csv_content, encoding="utf-8")

            # Add and commit the file
            # ruff: ignore[start-process-with-partial-path]
            subprocess.run(["git", "add", "test.csv"], cwd=git_dir, check=True)
            subprocess.run(
                # ruff: ignore[start-process-with-partial-path]
                ["git", "commit", "-m", "Initial commit"],
                cwd=git_dir,
                check=True,
            )

            # Create language
            lang = Language.objects.create(code="test-cs")
            plural = Plural.objects.create(language=lang, number=1, formula="0")

            # Create project
            project = Project(slug="test-project")
            project.save()

            # Create component with proper git setup
            component = Component(
                slug="test-component",
                project=project,
                file_format="csv-multi",
                filemask="*.csv",
                template="",
                new_base="",
                vcs="git",
                repo=self.format_test_repo_url(git_dir),
                push="",
                branch="main",
            )
            component.save()

            # Create translation
            translation = Translation(language=lang, component=component, plural=plural)
            translation.save()

            # Create a format instance and load the file
            storage = MultiCSVFormat(
                csv_file_path,
                template_store=MultiCSVFormat(csv_file_path, is_template=True),
            )

            # Import all units from the CSV into the translation
            for unit in storage.all_store_units:
                # Create Unit objects for each unit in the CSV
                weblate_unit = Unit(
                    translation=translation,
                    source=unit.source,
                    target=unit.target,
                    context=unit.context or "",
                    location="",
                    note="",
                    flags="",
                    explanation=getattr(unit, "comment", "") or "",
                    state=STATE_TRANSLATED,
                    position=translation.unit_set.count() + 1,
                    id_hash=hash(f"{unit.source}{unit.context}"),
                )
                weblate_unit.__dict__["unresolved_comments"] = []
                weblate_unit.save()
                weblate_unit.source_unit = weblate_unit
                weblate_unit.save()

            # Test the API download functionality with the new csv-multi format
            request = RequestFactory().get("/")
            request.user = AnonymousUser()

            # Test the download function directly
            response = download_translation_file(
                request,
                translation,
                "csv-multi",
                None,  # query parameter
            )

            # Verify the response
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")

            content = response.content.decode("utf-8")

            # Split into lines and count non-header rows
            lines = content.split("\n")
            data_lines = [
                line
                for line in lines
                if line.strip() and not line.startswith('"source"')
            ]

            # We expect 5 data rows from the original CSV:
            # 1. "Radiofrequency destruction of stellate ganglion" -> "Radiofrekvenční destrukce hvězdicového ganglia"
            # 2. "231401001" -> "Radiofrekvenční destrukce hvězdicového ganglia ALT" (alternative translation)
            # 3. "Incision of maxilla..." -> "Incize horní čelisti..."
            # 4. "Primary open reduction..." -> "Primární otevřená redukce..."
            # 5. Additional row from multivalue processing
            expected_rows = 5

            self.assertEqual(
                len(data_lines),
                expected_rows,
                f"Expected {expected_rows} data rows, got {len(data_lines)}",
            )

            # Verify that all original translations are present
            content_lower = content.lower()
            self.assertIn(
                "radiofrekvenční destrukce hvězdicového ganglia", content_lower
            )
            self.assertIn(
                "radiofrekvenční destrukce hvězdicového ganglia alt", content_lower
            )
            self.assertIn(
                "incize horní čelisti s nasazením a nastavením fixního rychlého čelistního expanzního aparátu",
                content_lower,
            )
            self.assertIn(
                "primární otevřená redukce zlomeniny a funkční ortéza", content_lower
            )

            # Verify that the alternative translation appears as a separate row
            alt_translation_count = content.count(
                "Radiofrekvenční destrukce hvězdicového ganglia ALT"
            )
            self.assertEqual(
                alt_translation_count,
                1,
                f"Alternative translation should appear exactly once, found {alt_translation_count} times",
            )

            # Verify that single translations only appear once
            self.assertEqual(
                content.count(
                    "Incize horní čelisti s nasazením a nastavením fixního rychlého čelistního expanzního aparátu"
                ),
                1,
            )
            self.assertEqual(
                content.count("Primární otevřená redukce zlomeniny a funkční ortéza"), 1
            )
