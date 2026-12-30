# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""File format specific behavior."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING, ClassVar, cast
from zipfile import ZipFile

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from lxml import etree

from weblate.checks.flags import Flags
from weblate.checks.markup import SafeHTMLCheck
from weblate.formats.convert import (
    AsciiDocFormat,
    DokuWikiFormat,
    HTMLFormat,
    IDMLFormat,
    MarkdownFormat,
    MDXFormat,
    MediaWikiFormat,
    OpenDocumentFormat,
    PlainTextFormat,
    WindowsRCFormat,
    WXLFormat,
)
from weblate.formats.helpers import NamedBytesIO
from weblate.formats.tests.test_formats import BaseFormatTest
from weblate.trans.autofixes.html import BleachHTML
from weblate.trans.tests.factories import make_unit
from weblate.trans.tests.utils import get_test_file
from weblate.utils.state import STATE_FUZZY, STATE_TRANSLATED

if TYPE_CHECKING:
    from translate.storage.pypo import pofile, pounit

    from weblate.formats.base import TranslationFormat
    from weblate.formats.convert import ConvertPoUnit
    from weblate.trans.file_format_params import FileFormatParams
    from weblate.trans.models import Unit

IDML_FILE = get_test_file("en.idml")
HTML_FILE = get_test_file("cs.html")
HTML_FILE_TRANSLATED = get_test_file("cs2.html")
MARKDOWN_FILE = get_test_file("cs.md")
MARKDOWN_FILE_TRANSLATED = get_test_file("cs2.md")
MDX_FILE = get_test_file("cs.mdx")
MDX_FILE_TRANSLATED = get_test_file("cs2.mdx")
ASCIIDOC_FILE = get_test_file("cs.adoc")
OPENDOCUMENT_FILE = get_test_file("cs.odt")
TEST_RC = get_test_file("cs-CZ.rc")
TEST_TXT = get_test_file("cs.txt")
TEST_WXL = get_test_file("cs-cz.wxl")


class ConvertFormatTest(BaseFormatTest):
    NEW_UNIT_MATCH = None
    EXPECTED_FLAGS = ""
    MONOLINGUAL = True

    CONVERT_TEMPLATE = ""
    CONVERT_TRANSLATION = ""
    CONVERT_EXPECTED = ""
    CONVERT_EXISTING: ClassVar[list[Unit]] = []

    def test_convert(self) -> None:
        self.maxDiff = None
        if not self.CONVERT_TEMPLATE:
            self.skipTest(
                f"Test template not provided for {self.format_class.format_id}"
            )
        # Generate test files
        with NamedTemporaryFile(encoding="utf-8", delete=False, mode="w+") as template:
            template.write(self.CONVERT_TEMPLATE)
        self.addCleanup(os.unlink, template.name)
        with NamedTemporaryFile(
            encoding="utf-8", delete=False, mode="w+"
        ) as translation:
            translation.write(self.CONVERT_TRANSLATION)
        self.addCleanup(os.unlink, translation.name)

        # Parse
        storage = self.format_class(
            translation.name,
            template_store=self.format_class(template.name, is_template=True),
            existing_units=self.CONVERT_EXISTING,  # type: ignore[arg-type]
        )

        # Ensure it is parsed correctly
        self.assertEqual(len(storage.content_units), 2)
        unit1, unit2 = storage.content_units
        self.assertEqual(unit1.source, "Hello")
        self.assertEqual(unit1.target, "Ahoj")
        self.assertEqual(unit2.source, "Bye")
        self.assertEqual(unit2.target, "")

        # Translation
        unit2.set_target("Nazdar")
        unit2.set_state(STATE_TRANSLATED)

        # Save
        storage.save()

        # Check translation
        self.assertEqual(
            Path(translation.name).read_text(encoding="utf-8"),
            self.CONVERT_EXPECTED,
        )


class HTMLFormatTest(ConvertFormatTest):
    format_class = HTMLFormat
    FILE = HTML_FILE
    MIME = "text/html"
    EXT = "html"
    COUNT = 5
    MASK = "*/translations.html"
    EXPECTED_PATH = "cs_CZ/translations.html"
    FIND = "Orangutan has five bananas."
    FIND_MATCH = "Orangutan has five bananas."
    MATCH = b"<body>"
    NEW_UNIT_MATCH = None
    BASE = HTML_FILE
    EXPECTED_FLAGS = ""
    EDIT_OFFSET = 1

    CONVERT_TEMPLATE = "<html><body><p>Hello</p><p>Bye</p></body></html>"
    CONVERT_TRANSLATION = "<html><body><p>Ahoj</p><p></p></body></html>"
    CONVERT_EXPECTED = "<html><body><p>Ahoj</p><p>Nazdar</p></body></html>"

    def test_import_existing(self) -> None:
        storage = self.parse_file(HTML_FILE_TRANSLATED, HTML_FILE)
        self.assertEqual(storage.all_units[4].target, "Díky za Weblate.")

    def test_translate_attributes(self) -> None:
        content = (
            '<html><body><p id="label">Label</p>'
            '<button aria-label="Open" aria-labelledby="label" '
            'data-error="Missing" data-translate-attribute="data-error">'
            "OK</button></body></html>"
        )
        template = Path(self.tempdir) / "template.html"
        translation = Path(self.tempdir) / "translation.html"
        template.write_text(content, encoding="utf-8")
        translation.write_text(content, encoding="utf-8")
        storage = self.parse_file(str(translation), str(template))
        units = {unit.source: unit for unit in storage.content_units}
        self.assertEqual(set(units), {"Label", "Open", "Missing", "OK"})
        units["Open"].set_target("Ouvrir")
        units["Missing"].set_target('Erreur "introuvable" & réessayer')

        storage.save()

        self.assertEqual(
            translation.read_text(encoding="utf-8"),
            '<html><body><p id="label">Label</p>'
            '<button aria-label="Ouvrir" aria-labelledby="label" '
            'data-error="Erreur &quot;introuvable&quot; &amp; réessayer" '
            'data-translate-attribute="data-error">OK</button></body></html>',
        )


class MarkdownFormatTest(ConvertFormatTest):
    format_class = MarkdownFormat
    FILE = MARKDOWN_FILE
    MIME = "text/markdown"
    EXT = "md"
    COUNT = 5
    MASK = "*/translations.md"
    EXPECTED_PATH = "cs_CZ/translations.md"
    FIND = "Orangutan has five bananas."
    FIND_MATCH = "Orangutan has five bananas."
    MATCH = b"#"
    NEW_UNIT_MATCH = None
    BASE = MARKDOWN_FILE
    EXPECTED_FLAGS = ""
    EDIT_OFFSET = 1

    CONVERT_TEMPLATE = """# Hello

Bye
"""
    CONVERT_TRANSLATION = """# Ahoj
"""
    CONVERT_EXPECTED = """# Ahoj

Nazdar
"""
    CONVERT_EXISTING: ClassVar[list[Unit]] = [make_unit(source="Hello", target="Ahoj")]
    FILE_FORMAT_PARAMS: ClassVar[FileFormatParams] = {
        "line_max_length": 80,
        "md_extract_code_blocks": False,
        "md_extract_frontmatter": True,
        "md_frontmatter_translate_values": False,
        "md_no_placeholders": False,
    }

    def test_existing_units(self) -> None:
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Parse test file
        storage = self.format_class(
            testfile,
            template_store=self.format_class(testfile, is_template=True),
            existing_units=[
                make_unit(
                    source="Orangutan has five bananas.",
                    target="Orangutan má pět banánů.",
                )
            ],
        )

        # Save test file
        storage.save()

        # Read new content
        newdata = Path(testfile).read_text(encoding="utf-8")

        self.assertEqual(
            newdata,
            """# Ahoj světe!

Orangutan má pět banánů.

Try Weblate at [weblate.org](https://demo.weblate.org/)!

*Thank you for using Weblate.*
""",
        )

    def test_import_existing(self) -> None:
        storage = self.parse_file(MARKDOWN_FILE_TRANSLATED, MARKDOWN_FILE)
        self.assertEqual(storage.all_units[4].target, "*Díky za používání Weblate.*")

    def test_default_check_flags(self) -> None:
        self.assertEqual(
            self.format_class.check_flags,
            ("auto-safe-html", "strict-same", "md-text"),
        )

    def test_extraction_with_code_block(self, extract_code_blocks: bool = True) -> None:
        file_content = """```python
print('hello')
```"""
        input_bytes = NamedBytesIO("test.md", file_content.encode("utf-8"))
        with self.temporary_file_format_param(
            "md_extract_code_blocks", extract_code_blocks
        ):
            storage = self.parse_file(input_bytes)
        if extract_code_blocks:
            self.assertEqual(len(storage.content_units), 1)
        else:
            self.assertEqual(len(storage.content_units), 0)

    def test_extraction_with_code_block_off(self) -> None:
        self.test_extraction_with_code_block(extract_code_blocks=False)

    def test_placeholders_extraction(self, ignore_placeholders: bool = False) -> None:
        file_content = """
Message with a [link label](https://example.com)
"""
        input_bytes = NamedBytesIO("test.md", file_content.encode("utf-8"))
        with self.temporary_file_format_param(
            "md_no_placeholders", ignore_placeholders
        ):
            storage = self.parse_file(input_bytes)
        if ignore_placeholders:
            self.assertIn(
                "Message with a [link label](https://example.com)",
                storage.content_units[0].source,
            )
        else:
            self.assertIn(
                "Message with a [link label]{1}", storage.content_units[0].source
            )

    def test_placeholders_extraction_off(self) -> None:
        self.test_placeholders_extraction(ignore_placeholders=True)

    def test_frontmatter_extraction(self, extract_frontmatter: bool = True) -> None:
        file_content = """---
title: Title
---

# Header 1
Content
"""
        input_bytes = NamedBytesIO("test.md", file_content.encode("utf-8"))
        with self.temporary_file_format_param(
            "md_extract_frontmatter", extract_frontmatter
        ):
            storage = self.parse_file(input_bytes)
        if extract_frontmatter:
            self.assertEqual(len(storage.content_units), 3)
        else:
            self.assertEqual(len(storage.content_units), 2)

    def test_frontmatter_extraction_off(self) -> None:
        self.test_frontmatter_extraction(extract_frontmatter=False)

    def test_frontmatter_value_extraction(self) -> None:
        template = Path(self.tempdir) / "template.md"
        translation = Path(self.tempdir) / "translation.md"
        template.write_text(
            """---
title: Title
description: Summary
draft: false
tags:
  - Alpha
  - Beta
---

# Header
Content
""",
            encoding="utf-8",
        )
        translation.write_text(
            """---
title: Titulek
description: Souhrn
draft: false
tags:
  - Alfa
  - Beta
---

# Nadpis
Obsah
""",
            encoding="utf-8",
        )

        params = cast(
            "FileFormatParams",
            {**self.FILE_FORMAT_PARAMS, "md_frontmatter_translate_values": True},
        )
        storage = self.format_class(
            str(translation),
            template_store=self.format_class(
                str(template),
                is_template=True,
                file_format_params=params,
            ),
            file_format_params=params,
        )

        self.assertEqual(
            [unit.source for unit in storage.content_units],
            ["Title", "Summary", "Alpha", "Beta", "Header", "Content"],
        )
        self.assertEqual(
            [unit.target for unit in storage.content_units],
            ["Titulek", "Souhrn", "Alfa", "Beta", "Nadpis", "Obsah"],
        )

        storage.content_units[0].set_target("Nadpisek")
        storage.content_units[0].set_state(STATE_TRANSLATED)
        storage.save()
        self.assertIn(
            "title: Nadpisek",
            translation.read_text(encoding="utf-8"),
        )

    def test_missing_converted_unit_is_untranslated(self) -> None:
        template = Path(self.tempdir) / "template.md"
        translation = Path(self.tempdir) / "translation.md"
        template.write_text(self.CONVERT_TEMPLATE, encoding="utf-8")
        translation.write_text(self.CONVERT_TRANSLATION, encoding="utf-8")

        storage = self.format_class(
            str(translation),
            template_store=self.format_class(str(template), is_template=True),
        )
        storage.store.units.pop()

        unit1, unit2 = storage.content_units
        self.assertEqual(unit1.source, "Hello")
        self.assertEqual(unit2.source, "Bye")
        self.assertTrue(unit1.has_unit())
        self.assertFalse(unit2.has_unit())
        self.assertEqual(unit2.target, "")
        self.assertFalse(unit2.is_translated())


class MDXFormatTest(MarkdownFormatTest):
    format_class = MDXFormat
    FILE = MDX_FILE
    MIME = "text/mdx"
    EXT = "mdx"
    COUNT = 6
    MASK = "*/translations.mdx"
    EXPECTED_PATH = "cs_CZ/translations.mdx"
    MATCH = b"LessonCard"
    BASE = MDX_FILE
    EDIT_OFFSET = 2

    CONVERT_TEMPLATE = """import Box from "./Box"

# Hello

<Box value={items.length}>Do not translate this JSX.</Box>

Bye
"""
    CONVERT_TRANSLATION = """import Box from "./Box"

# Ahoj

<Box value={items.length}>Do not translate this JSX.</Box>
"""
    CONVERT_EXPECTED = """import Box from "./Box"

# Ahoj

<Box value={items.length}>Do not translate this JSX.</Box>

Nazdar
"""

    def test_existing_units(self) -> None:
        testdata = Path(self.FILE).read_bytes()
        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))
        Path(testfile).write_bytes(testdata)

        storage = self.format_class(
            testfile,
            template_store=self.format_class(testfile, is_template=True),
            existing_units=cast(
                "list[Unit]",
                [
                    cast(
                        "Unit",
                        make_unit(
                            source="Orangutan has five bananas.",
                            target="Orangutan má pět banánů.",
                        ),
                    )
                ],
            ),
        )

        storage.save()

        self.assertEqual(
            Path(testfile).read_text(encoding="utf-8"),
            """---
title: Ahoj světe!
description: Learn with Weblate
---

import LessonCard from "./LessonCard"
export const metadata = { slug: "intro" }

# Ahoj světe!

<LessonCard title="Keep this code" count={5}>
  Do not translate this JSX body.
</LessonCard>

Orangutan má pět banánů.

Try Weblate at [weblate.org](https://demo.weblate.org/)!

*Thank you for using Weblate.*
""",
        )

    def test_import_existing(self) -> None:
        storage = self.parse_file(MDX_FILE_TRANSLATED, MDX_FILE)
        unit, add = storage.find_unit("", "*Thank you for using Weblate.*")

        self.assertFalse(add)
        self.assertIsNotNone(unit)
        self.assertEqual(unit.target, "*Díky za používání Weblate.*")

    def test_mdx_code_is_preserved_without_extraction(self) -> None:
        storage = self.parse_file(self.FILE)
        sources = [unit.source for unit in storage.content_units]

        self.assertIn("Orangutan has five bananas.", sources)
        self.assertNotIn("Do not translate this JSX body.", sources)
        self.assertIn("LessonCard", Path(self.FILE).read_text(encoding="utf-8"))

    def test_default_check_flags(self) -> None:
        self.assertEqual(
            self.format_class.check_flags,
            ("auto-safe-html", "strict-same", "md-text", "safe-mdx"),
        )

    def test_ignore_safe_mdx_in_code_blocks(self) -> None:
        file_content = """```js
const messages = { hello: "Hello" }
```"""
        with self.temporary_file_format_param("md_extract_code_blocks", True):
            storage = self.parse_file(
                NamedBytesIO("test.mdx", file_content.encode("utf-8"))
            )
            self.assertIn("ignore-safe-mdx", storage.content_units[0].flags)


class MDXFormatSaveTest(SimpleTestCase):
    def test_duplicate_headings_preserve_identity_translation(self) -> None:
        content = "### Name {#first}\n\n### Name {#second}\n"
        for translate_values in (False, True):
            with (
                self.subTest(translate_values=translate_values),
                TemporaryDirectory() as tempdir,
            ):
                template = Path(tempdir) / "template.mdx"
                translation = Path(tempdir) / "translation.mdx"
                template.write_text(content, encoding="utf-8")
                translation.write_text(content, encoding="utf-8")

                storage = MDXFormat(
                    str(translation),
                    template_store=MDXFormat(str(template), is_template=True),
                    file_format_params={
                        "merge_duplicates": False,
                        "md_frontmatter_translate_values": translate_values,
                    },
                )
                first, second = storage.content_units
                self.assertEqual((first.source, second.source), ("Name", "Name"))
                first.set_target("Translated")
                first.set_state(STATE_TRANSLATED)
                second.set_target("Name")
                second.set_state(STATE_TRANSLATED)

                storage.save()

                self.assertEqual(
                    translation.read_text(encoding="utf-8"),
                    "### Translated {#first}\n\n### Name {#second}\n",
                )

    def test_duplicate_sources_save_distinct_targets(self) -> None:
        content = """import Box from "./Box"

Repeated

<Box>Do not translate this JSX.</Box>

<Box>
  Repeated
</Box>

Repeated
"""
        with TemporaryDirectory() as tempdir:
            template = Path(tempdir) / "template.mdx"
            translation = Path(tempdir) / "translation.mdx"
            template.write_text(content, encoding="utf-8")
            translation.write_text(content, encoding="utf-8")

            storage = MDXFormat(
                str(translation),
                template_store=MDXFormat(str(template), is_template=True),
                file_format_params={"merge_duplicates": False},
            )
            targets = {
                ":3": "First translation",
                ":8": "Translation inside JSX",
                ":11": "Last translation",
            }
            units = {
                unit.context: unit
                for unit in storage.content_units
                if unit.source == "Repeated"
            }
            self.assertEqual(units.keys(), targets.keys())
            for context, target in targets.items():
                units[context].set_target(target)
                units[context].set_state(STATE_TRANSLATED)

            storage.save()

            self.assertEqual(
                translation.read_text(encoding="utf-8"),
                """import Box from "./Box"

First translation

<Box>Do not translate this JSX.</Box>

<Box>
  Translation inside JSX
</Box>

Last translation
""",
            )


class MarkdownFormatSaveTest(SimpleTestCase):
    def assert_html_cleanup(
        self, part: ConvertPoUnit, target: str, expected: str
    ) -> None:
        for explicit in (False, True):
            with self.subTest(explicit_safe_html=explicit):
                flags = Flags(*part.parent.check_flags, part.flags)
                if explicit:
                    flags.merge("safe-html")
                unit = make_unit(source=part.source, flags=flags)
                changed = target != expected
                self.assertEqual(
                    SafeHTMLCheck().check_single(part.source, target, unit), changed
                )
                self.assertEqual(
                    BleachHTML().fix_target([target], unit), ([expected], changed)
                )

    def test_skip_html_cleanup_in_frontmatter(self) -> None:
        content = b'---\ntitle: "Contact"\n---\n\nBody\n'
        for format_class in (MarkdownFormat, MDXFormat):
            for translate_values in (False, True):
                with self.subTest(
                    format=format_class.format_id, translate_values=translate_values
                ):
                    storage = format_class(
                        NamedBytesIO(f"test.{format_class.extension()}", content),
                        is_template=True,
                        file_format_params={
                            "md_frontmatter_translate_values": translate_values
                        },
                    )
                    frontmatter, body = storage.content_units
                    target = frontmatter.source.replace(
                        "Contact", "Contact & <b>Legal</b>"
                    )
                    self.assert_html_cleanup(frontmatter, target, target)
                    self.assert_html_cleanup(body, "<b>Body</b>", "Body")

    def test_html_cleanup_for_merged_frontmatter_values(self) -> None:
        content = (
            b"---\ntitle: Contact\nsummary: Info\nsubtitle: Info\n---\n\nContact\n"
        )
        for format_class in (MarkdownFormat, MDXFormat):
            with self.subTest(format=format_class.format_id):
                storage = format_class(
                    NamedBytesIO(f"test.{format_class.extension()}", content),
                    is_template=True,
                    file_format_params={
                        "md_frontmatter_translate_values": True,
                        "merge_duplicates": True,
                    },
                )
                self.assertEqual(len(storage.content_units), 2)
                units = {unit.source: unit for unit in storage.content_units}
                self.assert_html_cleanup(units["Contact"], "<b>Contact</b>", "Contact")
                self.assert_html_cleanup(units["Info"], "<b>Info</b>", "<b>Info</b>")

    def test_repeated_frontmatter_values_save_distinct_targets(self) -> None:
        content = "---\ntitle: Repeated\nsummary: Repeated\n---\n\nBody\n"
        params: FileFormatParams = {
            "md_frontmatter_translate_values": True,
            "merge_duplicates": False,
        }
        for format_class in (MarkdownFormat, MDXFormat):
            with (
                self.subTest(format=format_class.format_id),
                TemporaryDirectory() as tempdir,
            ):
                template = Path(tempdir) / f"en.{format_class.extension()}"
                translation = Path(tempdir) / f"cs.{format_class.extension()}"
                template.write_text(content, encoding="utf-8")
                translation.write_text(content, encoding="utf-8")
                storage: TranslationFormat = format_class(
                    str(translation),
                    template_store=format_class(
                        str(template), is_template=True, file_format_params=params
                    ),
                    file_format_params=params,
                )
                targets = {
                    "frontmatter.title": "Translated title",
                    "frontmatter.summary": "Translated summary",
                }
                units = {
                    unit.context: unit
                    for unit in storage.content_units
                    if unit.source == "Repeated"
                }
                self.assertEqual(units.keys(), targets.keys())
                for context, target in targets.items():
                    units[context].set_target(target)
                    units[context].set_state(STATE_TRANSLATED)

                storage.save()

                self.assertEqual(
                    translation.read_text(encoding="utf-8"),
                    "---\ntitle: Translated title\nsummary: Translated summary\n---\n\nBody\n",
                )

    def test_frontmatter_values_save_prefers_current_heading_key(self) -> None:
        content = "---\ntitle: Page title\n---\n\n### Name {#name}\n"
        params: FileFormatParams = {"md_frontmatter_translate_values": True}
        with TemporaryDirectory() as tempdir:
            template = Path(tempdir) / "template.md"
            translation = Path(tempdir) / "translation.md"
            template.write_text(content, encoding="utf-8")
            translation.write_text(content, encoding="utf-8")
            storage: MarkdownFormat[pofile, pounit, ConvertPoUnit] = MarkdownFormat(
                str(translation),
                template_store=MarkdownFormat(
                    str(template), is_template=True, file_format_params=params
                ),
                file_format_params=params,
            )
            frontmatter, heading = storage.content_units
            frontmatter.set_target("Title translation")
            heading.set_target("")
            storage.store.addsourceunit("Name {#name}").target = "Heading translation"

            storage.save()

            self.assertEqual(
                translation.read_text(encoding="utf-8"),
                "---\ntitle: Title translation\n---\n\n### Heading translation {#name}\n",
            )

            heading.set_target("Name")
            storage.save()

            self.assertEqual(
                translation.read_text(encoding="utf-8"),
                "---\ntitle: Title translation\n---\n\n### Name {#name}\n",
            )


class OpenDocumentFormatTest(ConvertFormatTest):
    format_class = OpenDocumentFormat
    FILE = OPENDOCUMENT_FILE
    MIME = "application/vnd.oasis.opendocument.text"
    EXT = "odt"
    COUNT = 4
    MASK = "*/translations.odt"
    EXPECTED_PATH = "cs_CZ/translations.odt"
    FIND_CONTEXT = (
        "odf///office:document-content[0]/office:body[0]/office:text[0]/text:p[1]"
    )
    FIND_MATCH = "Orangutan has five bananas."
    MATCH = b"PK"
    NEW_UNIT_MATCH = None
    BASE = OPENDOCUMENT_FILE
    EXPECTED_FLAGS = ""
    EDIT_OFFSET = 1

    def extract_document(self, content: bytes):
        return bytes(
            self.format_class(NamedBytesIO("test.odt", content)).convertfile(
                NamedBytesIO("test.odt", content), None
            )
        ).decode()

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertEqual(
            self.extract_document(newdata),
            self.extract_document(testdata),
        )


class IDMLFormatTest(ConvertFormatTest):
    format_class = IDMLFormat
    FILE = IDML_FILE
    MIME = "application/octet-stream"
    EXT = "idml"
    COUNT = 6
    MASK = "*/translations.idml"
    EXPECTED_PATH = "cs_CZ/translations.idml"
    FIND = """<g id="0"><g id="1">THE HEADLINE HERE</g></g>"""
    FIND_MATCH = """<g id="0"><g id="1">THE HEADLINE HERE</g></g>"""
    MATCH = b"PK"
    NEW_UNIT_MATCH = None
    BASE = IDML_FILE
    EXPECTED_FLAGS = ""
    EDIT_OFFSET = 1
    EDIT_TARGET = '<g id="0"><g id="1">TITULEK</g></g>'

    def test_edit(self) -> None:
        original = self.parse_file(self.FILE).all_units[self.EDIT_OFFSET]
        self.assertEqual(original.source, self.FIND)
        locations = original.unit.getlocations()
        content = self._test_save(self.EDIT_TARGET)
        reloaded = self.format_class(NamedBytesIO("test.idml", content))
        self.assertEqual(
            [
                unit.source
                for unit in reloaded.content_units
                if unit.unit.getlocations() == locations
            ],
            [self.EDIT_TARGET],
        )

    def test_write_target_text(self) -> None:
        testfile = Path(self.tempdir) / "target.idml"
        original = Path(self.FILE).read_bytes()
        for target, expected_text in (
            (
                '<g id="0"><g id="1">Trade &amp; sales < 10 & rising</g></g>',
                "Trade & sales < 10 & rising",
            ),
            ("   ", "THE HEADLINE HERE"),
            ('<g id="0"><g id="1"></g></g>', ""),
        ):
            with self.subTest(target=target):
                testfile.write_bytes(original)
                storage = self.parse_file(str(testfile), self.FILE)
                unit = storage.all_units[self.EDIT_OFFSET]
                _, story = unit.unit.getlocations()
                storage.validate_pending_target(unit.source, target)
                unit.set_target(target)
                storage.save()

                with ZipFile(testfile) as archive:
                    root = etree.fromstring(archive.read(story))
                self.assertEqual(
                    root.findtext(
                        "./Story/XMLElement/ParagraphStyleRange/CharacterStyleRange/Content"
                    ),
                    expected_text,
                )

    def extract_document(self, content: bytes) -> str:
        document: pofile = cast(
            "pofile",
            self.format_class(NamedBytesIO("test.idml", content)).convertfile(
                NamedBytesIO("test.idml", content), None
            ),
        )
        # Avoid (changing) timestamp in the PO header
        document.updateheader(pot_creation_date="")
        return bytes(document).decode()

    def assert_same(self, newdata: bytes, testdata: bytes) -> None:
        self.assertEqual(
            self.extract_document(newdata),
            self.extract_document(testdata),
        )


class WindowsRCFormatTest(ConvertFormatTest):
    format_class = WindowsRCFormat
    FILE = TEST_RC
    BASE = TEST_RC
    MIME = "text/plain"
    EXT = "rc"
    COUNT = 5
    MASK = "rc/*.rc"
    EXPECTED_PATH = "rc/cs-CZ.rc"
    MATCH = "STRINGTABLE"
    FIND = "Hello, world!\n"
    FIND_MATCH = "Hello, world!\n"
    EDIT_OFFSET = 1

    CONVERT_TEMPLATE = """LANGUAGE LANG_ENGLISH, SUBLANG_DEFAULT

STRINGTABLE
BEGIN
    IDS_MSG1                "Hello"
    IDS_MSG2                "Bye"
END
"""
    CONVERT_TRANSLATION = """LANGUAGE LANG_CZECH, SUBLANG_DEFAULT

STRINGTABLE
BEGIN
    IDS_MSG1                "Ahoj"
END
"""
    CONVERT_EXPECTED = """LANGUAGE LANG_CZECH, SUBLANG_DEFAULT

STRINGTABLE
BEGIN
    IDS_MSG1                "Ahoj"
    IDS_MSG2                "Nazdar"
END
"""


class ConverterTemplatePathTest(SimpleTestCase):
    def test_save_revalidates_template_filename(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory, "en.txt")
            target = Path(directory, "cs.txt")
            outside = Path(directory, "secret.txt")
            source.write_text("Hello\n\nBye", encoding="utf-8")
            target.write_text("Ahoj\n\n", encoding="utf-8")
            outside.write_text("private data", encoding="utf-8")

            def validate(filename: str) -> str:
                if Path(filename).is_symlink():
                    msg = "Invalid symbolic link in a repository."
                    raise ValidationError(msg)
                return filename

            template: TranslationFormat = PlainTextFormat(
                str(source), is_template=True, file_validator=validate
            )
            translated: TranslationFormat = PlainTextFormat(
                str(target), template_store=template, file_validator=validate
            )
            source.unlink()
            source.symlink_to(outside)

            with self.assertRaises(ValidationError):
                translated.save()
            self.assertEqual(target.read_text(encoding="utf-8"), "Ahoj\n\n")


class PlainTextFormatTest(ConvertFormatTest):
    format_class = PlainTextFormat
    FILE = TEST_TXT
    BASE = TEST_TXT
    MIME = "text/plain"
    EXT = "txt"
    COUNT = 5
    MASK = "txt/*.txt"
    EXPECTED_PATH = "txt/cs_CZ.txt"
    MATCH = "Hello"
    FIND = "Hello, world!"
    FIND_MATCH = "Hello, world!"
    EDIT_OFFSET = 1

    CONVERT_TEMPLATE = "Hello\n\nBye"
    CONVERT_TRANSLATION = "Ahoj\n\n"
    CONVERT_EXPECTED = "Ahoj\n\nNazdar"


class AsciiDocFormatTest(ConvertFormatTest):
    format_class = AsciiDocFormat
    FILE = ASCIIDOC_FILE
    MIME = "text/x-asciidoc"
    EXT = "adoc"
    COUNT = 5
    MASK = "*/translations.adoc"
    EXPECTED_PATH = "cs_CZ/translations.adoc"
    FIND = "Orangutan has five bananas."
    FIND_MATCH = "Orangutan has five bananas."
    MATCH = b"=="
    NEW_UNIT_MATCH = None
    BASE = ASCIIDOC_FILE
    EXPECTED_FLAGS = ""
    EDIT_OFFSET = 1

    CONVERT_TEMPLATE = """== Hello

Bye
"""
    CONVERT_TRANSLATION = """== Ahoj
"""
    CONVERT_EXPECTED = """== Ahoj

Nazdar
"""
    CONVERT_EXISTING: ClassVar[list[Unit]] = [make_unit(source="Hello", target="Ahoj")]

    def test_existing_units(self) -> None:
        testdata = Path(self.FILE).read_bytes()

        # Create test file
        testfile = os.path.join(self.tempdir, os.path.basename(self.FILE))

        # Write test data to file
        Path(testfile).write_bytes(testdata)

        # Parse test file
        storage = self.format_class(
            testfile,
            template_store=self.format_class(testfile, is_template=True),
            existing_units=[
                make_unit(
                    source="Orangutan has five bananas.",
                    target="Orangutan má pět banánů.",
                )
            ],
        )

        # Save test file
        storage.save()

        # Read new content
        newdata = Path(testfile).read_text(encoding="utf-8")

        self.assertEqual(
            newdata,
            """== Ahoj světe!

Orangutan má pět banánů.

Try Weblate at https://demo.weblate.org/[weblate.org]!

_Thank you for using Weblate._
""",
        )


class WXLFormatTest(ConvertFormatTest):
    format_class = WXLFormat
    FILE = TEST_WXL
    BASE = TEST_WXL
    MIME = "application/xml"
    EXT = "wxl"
    COUNT = 4
    MASK = "wxl/*.wxl"
    EXPECTED_PATH = "wxl/cs-cz.wxl"
    MATCH = "<WixLocalization"
    FIND = "Next page"
    FIND_MATCH = "Next page"
    EDIT_OFFSET = 1

    CONVERT_TEMPLATE = """<?xml version='1.0' encoding='utf-8'?>
<WixLocalization xmlns="http://wixtoolset.org/schemas/v4/wxl" Culture="de-de" Codepage="65001">
  <String Id="WixUIBack" Overridable="yes" Value="Hello"/>
  <UI Id="WixUI_Mondo"/>
  <String Id="WixUINext" Overridable="yes" Value="Bye"/>
</WixLocalization>
"""
    CONVERT_TRANSLATION = """<?xml version='1.0' encoding='utf-8'?>
<WixLocalization xmlns="http://wixtoolset.org/schemas/v4/wxl" Culture="de-de" Codepage="65001">
  <String Id="WixUIBack" Overridable="yes" Value="Ahoj"/>
</WixLocalization>
"""
    CONVERT_EXPECTED = """<?xml version='1.0' encoding='utf-8'?>
<WixLocalization xmlns="http://wixtoolset.org/schemas/v4/wxl" Culture="de-de" Codepage="65001">
  <String Id="WixUIBack" Overridable="yes" Value="Ahoj"/>
  <UI Id="WixUI_Mondo"/>
  <String Id="WixUINext" Overridable="yes" Value="Nazdar"/>
</WixLocalization>
"""


class DatabaseBackedFormatTest(SimpleTestCase):
    def test_save_duplicate_text_sources(self) -> None:
        for format_class, pattern in (
            (AsciiDocFormat, "== {first}\n\n{second}\n"),
            (PlainTextFormat, "{first}\n\n{second}"),
            (DokuWikiFormat, "== {first} ==\n\n{second}"),
            (MediaWikiFormat, "== {first} ==\n\n{second}"),
        ):
            for merge_duplicates in (False, True):
                with (
                    self.subTest(
                        format=format_class.format_id, merge_duplicates=merge_duplicates
                    ),
                    TemporaryDirectory() as directory,
                ):
                    source = Path(directory, "en")
                    target = Path(directory, "cs")
                    content = pattern.format(first="Repeated", second="Repeated")
                    source.write_text(content, encoding="utf-8")
                    target.write_text(content, encoding="utf-8")
                    params: FileFormatParams = {"merge_duplicates": merge_duplicates}
                    template: TranslationFormat = format_class(
                        source, is_template=True, file_format_params=params
                    )
                    storage: TranslationFormat = format_class(
                        target, template_store=template, file_format_params=params
                    )
                    expected_targets = (
                        ["Shared translation"]
                        if merge_duplicates
                        else ["First translation", "Second translation"]
                    )
                    self.assertEqual(
                        [unit.source for unit in storage.content_units],
                        ["Repeated"] * len(expected_targets),
                    )
                    for unit, translation in zip(
                        storage.content_units, expected_targets, strict=True
                    ):
                        unit.set_target(translation)
                        unit.set_state(STATE_TRANSLATED)

                    storage.save()

                    self.assertEqual(
                        target.read_text(encoding="utf-8"),
                        pattern.format(
                            first=expected_targets[0], second=expected_targets[-1]
                        ),
                    )

    def test_pending_database_target_is_written(self) -> None:
        for test_class, format_class in (
            (HTMLFormatTest, HTMLFormat),
            (MarkdownFormatTest, MarkdownFormat),
            (MDXFormatTest, MDXFormat),
            (AsciiDocFormatTest, AsciiDocFormat),
            (PlainTextFormatTest, PlainTextFormat),
            (PlainTextFormatTest, DokuWikiFormat),
            (PlainTextFormatTest, MediaWikiFormat),
            (WXLFormatTest, WXLFormat),
        ):
            with (
                self.subTest(format=format_class.format_id),
                TemporaryDirectory() as directory,
            ):
                source = Path(directory, "en")
                target = Path(directory, "cs")
                source.write_text(test_class.CONVERT_TEMPLATE, encoding="utf-8")
                target.write_text(test_class.CONVERT_TRANSLATION, encoding="utf-8")
                template: TranslationFormat = format_class(source, is_template=True)
                excluded = make_unit(source="Bye", target="Excluded translation")
                excluded.details["disk_state"] = {
                    **excluded.get_comparison_state(),
                    "target": "",
                }
                storage: TranslationFormat = format_class(
                    target,
                    template_store=template,
                    existing_units=[
                        make_unit(source="Hello", target="Updated translation"),
                        excluded,
                    ],
                )
                unit = storage.content_units[0]
                self.assertEqual(unit.target, "Updated translation")
                self.assertEqual(storage.content_units[1].target, "")
                self.assertFalse(storage.can_compare_stored_content)
                unit.set_target("Updated translation")
                unit.set_state(STATE_TRANSLATED)
                storage.save()
                self.assertNotIn(b"Excluded translation", target.read_bytes())
                reloaded: TranslationFormat = format_class(
                    target, template_store=template
                )
                self.assertTrue(reloaded.can_compare_stored_content)
                self.assertEqual(
                    reloaded.content_units[0].target, "Updated translation"
                )

    def test_duplicate_sources_use_context_disk_snapshots(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory, "en.txt")
            target = Path(directory, "cs.txt")
            source.write_text("Hello\n\nHello", encoding="utf-8")
            target.write_text("First old target\n\nSecond old target", encoding="utf-8")
            template: TranslationFormat = PlainTextFormat(source, is_template=True)
            existing: list[Unit] = []
            for index, unit in enumerate(template.content_units):
                existing_unit = make_unit(
                    source=unit.source,
                    context=unit.context,
                    target=f"Pending {index}",
                )
                existing_unit.details["disk_state"] = {
                    **existing_unit.get_comparison_state(),
                    "target": f"Stored {index}",
                }
                existing.append(existing_unit)
            storage: TranslationFormat = PlainTextFormat(
                target, template_store=template, existing_units=existing
            )
            self.assertEqual(
                [unit.target for unit in storage.content_units],
                ["Stored 0", "Stored 1"],
            )

    def test_fuzzy_commit_and_cleanup_output_match(self) -> None:
        for format_class in (
            PlainTextFormat,
            DokuWikiFormat,
            MediaWikiFormat,
            WXLFormat,
        ):
            test_class = (
                WXLFormatTest if format_class is WXLFormat else PlainTextFormatTest
            )
            with (
                self.subTest(format=format_class.format_id),
                TemporaryDirectory() as directory,
            ):
                source = Path(directory, "en")
                target = Path(directory, "cs")
                source.write_text(test_class.CONVERT_TEMPLATE, encoding="utf-8")
                target.write_text(test_class.CONVERT_TRANSLATION, encoding="utf-8")
                template: TranslationFormat = format_class(source, is_template=True)
                existing = [
                    make_unit(
                        source="Hello", target="Updated translation", state=STATE_FUZZY
                    )
                ]
                storage: TranslationFormat = format_class(
                    target, template_store=template, existing_units=existing
                )
                unit = storage.content_units[0]
                unit.set_state(STATE_FUZZY)
                storage.save()
                committed = target.read_bytes()
                self.assertIn(b"Updated translation", committed)
                storage = format_class(
                    target, template_store=template, existing_units=existing
                )
                storage.cleanup_unused()
                self.assertEqual(target.read_bytes(), committed)
