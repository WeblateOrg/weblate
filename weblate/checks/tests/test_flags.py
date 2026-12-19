# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.utils.translation import override
from lxml import etree

from weblate.checks.defaults import DEFAULT_CHECK_LIST
from weblate.checks.flags import (
    MAX_CACHED_FLAGS_LENGTH,
    TYPED_FLAGS,
    TYPED_FLAGS_ARGS,
    Flags,
    FlagsValidator,
    _cached_parse_flags_text,
    get_auto_flag_names,
    get_flag_choices,
    parse_flags_text,
)
from weblate.checks.format import CppFormatCheck
from weblate.checks.parser import MAX_FLAG_SEPARATORS
from weblate.formats.helpers import NamedBytesIO
from weblate.formats.ttkit import PoFormat
from weblate.trans.defines import VARIANT_KEY_LENGTH
from weblate.trans.exceptions import FileParseError
from weblate.trans.models.translation import Translation
from weblate.trans.tests.factories import make_unit
from weblate.trans.validators import validate_check_flags

PO_HEADER = r"""
msgid ""
msgstr ""
"Project-Id-Version: Weblate Hello World 2012\n"
"Report-Msgid-Bugs-To: <noreply@example.net>\n"
"POT-Creation-Date: 2012-03-14 15:54+0100\n"
"PO-Revision-Date: 2013-08-25 15:23+0200\n"
"Last-Translator: testuser <>\n"
"Language-Team: Czech <http://example.com/projects/test/test/cs/>\n"
"Language: cs\n"
"MIME-Version: 1.0\n"
"Content-Type: text/plain; charset=UTF-8\n"
"Content-Transfer-Encoding: 8bit\n"
"Plural-Forms: nplurals=3; plural=(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2;\n"
"X-Generator: Weblate 1.7-dev\n"


"""


class FlagTest(SimpleTestCase):
    def test_separator_limit(self) -> None:
        limit = MAX_FLAG_SEPARATORS
        self.assertEqual(parse_flags_text("," * limit), ())
        self.assertEqual(Flags("foo" + ":" * limit).get_value_raw("foo"), ("",) * limit)
        with (
            patch("weblate.checks.flags.FLAGS_PARSER_LOCK") as lock,
            patch("weblate.checks.flags.FLAGS_PARSER.parse_string") as parse,
        ):
            for text in (
                "," * (limit + 1),
                "foo" + ":" * (limit + 1),
                "foo:," * (limit // 2) + ",",
                "c-format," * (limit + 1),
                r'foo:"a\\"' + "," * limit,
            ):
                with self.subTest(prefix=text[:10]), self.assertRaises(ValueError):
                    parse_flags_text(text)
            lock.__enter__.assert_not_called()
            parse.assert_not_called()
        with self.assertRaises(ValidationError):
            validate_check_flags("," * (limit + 1))

    def test_quoted_separators(self) -> None:
        value = ",:" * MAX_FLAG_SEPARATORS
        for quote in ("'", '"'):
            text = f"font-family:{quote}a\\{quote}{value}{quote}"
            self.assertEqual(Flags(text).get_value("font-family"), f"a{quote}{value}")
        text = 'regex:r"a{1,2}"' + "," * (MAX_FLAG_SEPARATORS - 1)
        self.assertEqual(Flags(text).get_value("regex").pattern, "a{1,2}")

    def test_merged_separator_limit(self) -> None:
        flags = Flags("foo" + ":" * MAX_FLAG_SEPARATORS, "bar")
        self.assertEqual(flags.format(), "bar, foo" + ":" * MAX_FLAG_SEPARATORS)
        with self.assertRaises(ValueError):
            flags.format_for_storage()

    def test_flag_cache_limit(self) -> None:
        _cached_parse_flags_text.cache_clear()
        self.addCleanup(_cached_parse_flags_text.cache_clear)
        prefix = "font-family:"
        text = prefix + "x" * (MAX_CACHED_FLAGS_LENGTH - len(prefix))
        parse_flags_text(text)
        parse_flags_text(text)
        info = _cached_parse_flags_text.cache_info()
        self.assertEqual(info.hits, 1)
        self.assertEqual(info.currsize, 1)
        validate_check_flags(text + "x")
        value = "x" * 65_536
        self.assertEqual(Flags(prefix + value).get_value("font-family"), value)
        with self.assertRaises(ValidationError):
            validate_check_flags("unknown:" + value)
        self.assertEqual(_cached_parse_flags_text.cache_info(), info)

    def test_source_upload_separator_limit(self) -> None:
        flags = "foo" + ":" * (MAX_FLAG_SEPARATORS + 1)
        content = f'{PO_HEADER}#, {flags}\nmsgid "Hello"\nmsgstr "Ahoj"\n'
        fileformat = PoFormat(NamedBytesIO("", content.encode()))
        unit = next(unit for unit in fileformat.all_units if unit.source == "Hello")
        with self.assertRaises(FileParseError):
            Translation().get_upload_unit_too_long_texts(unit)

    def test_regex_compile_limit_is_validation_error(self) -> None:
        with self.assertRaises(ValidationError):
            validate_check_flags('regex:r"a{1000000000}"')

    def test_auto_java_malformed_styles(self) -> None:
        flags = Flags("auto-java-messageformat")
        for text, expected in (
            ("{1,a," * 20_000, False),
            ("{1,a," * 10_000 + " " + "{1,a," * 10_000 + "}", True),
            ("{1,a," * 20_000 + " broken style}", False),
            ("{ 0,number,integer }", True),
        ):
            with self.subTest(ending=text[-20:]):
                self.assertEqual(flags.is_active("java-format", text), expected)

    def test_parse(self) -> None:
        self.assertEqual(Flags("foo, bar").items(), {"foo", "bar"})

    def test_parse_blank(self) -> None:
        self.assertEqual(Flags("foo, bar, ").items(), {"foo", "bar"})

    def test_parse_alias(self) -> None:
        self.assertEqual(
            Flags("foo, md-text, bar, markdown-text").items(), {"foo", "bar", "md-text"}
        )

    def test_iter(self) -> None:
        self.assertEqual(sorted(Flags("foo, bar")), ["bar", "foo"])

    def test_has_any(self) -> None:
        flags = Flags("foo, bar")
        self.assertFalse(flags.has_any(set()))
        self.assertFalse(flags.has_any({"baz"}))
        self.assertTrue(flags.has_any({"bar", "foo"}))
        self.assertTrue(flags.has_any({"bar", "baz"}))

    def test_is_active(self) -> None:
        flags = Flags("safe-html")
        self.assertTrue(flags.is_active("safe-html", "source"))
        self.assertEqual(get_auto_flag_names("safe-html"), ("auto-safe-html",))

        flags = Flags("java-format")
        self.assertTrue(flags.is_active("java-format", "source"))
        self.assertEqual(
            get_auto_flag_names("java-format"), ("auto-java-messageformat",)
        )

        flags = Flags("auto-safe-html")
        self.assertTrue(flags.is_active("safe-html", "Plain text"))
        self.assertFalse(
            flags.is_active(
                "safe-html",
                "<TOCInline toc={toc.filter((node)) => node.level === 2)} />",
            )
        )

        flags = Flags("auto-safe-html,ignore-safe-html")
        self.assertFalse(flags.is_active("safe-html", "Plain text"))

        flags = Flags("auto-java-messageformat")
        self.assertTrue(flags.is_active("java-format", "{0} strings"))
        self.assertTrue(flags.is_active("java-format", "{0,number} strings"))
        self.assertFalse(flags.is_active("java-format", "Plain text"))
        self.assertFalse(flags.is_active("java-format", "{0 strings"))

        flags = Flags("auto-java-messageformat,ignore-java-format")
        self.assertFalse(flags.is_active("java-format", "{0} strings"))

    def test_parse_empty(self) -> None:
        self.assertEqual(Flags("").items(), set())

    def test_merge(self) -> None:
        self.assertEqual(Flags({"foo"}, {"bar"}).items(), {"foo", "bar"})

    def test_merge_prefix(self) -> None:
        self.assertEqual(Flags({("foo", "1")}, {("foo", "2")}).items(), {("foo", "2")})

    def test_values(self) -> None:
        flags = Flags("placeholders:bar:baz")
        self.assertEqual(flags.get_value("placeholders"), ["bar", "baz"])

    def test_get_value_raw(self) -> None:
        flags = Flags("placeholders:bar:baz")
        self.assertEqual(flags.get_value_raw("placeholders"), ("bar", "baz"))

    def test_get_value_raw_without_value(self) -> None:
        flags = Flags("foo")
        with self.assertRaises(KeyError):
            flags.get_value_raw("foo")

    def test_quoted_values(self) -> None:
        flags = Flags(r"""placeholders:"bar: \"value\"":'baz \'value\''""")
        self.assertEqual(
            flags.get_value("placeholders"), ['bar: "value"', "baz 'value'"]
        )
        self.assertEqual(
            flags.format(), r'''placeholders:"bar: \"value\"":"baz 'value'"'''
        )
        flags = Flags(r'regex:"((?:@:\(|\{)[^\)\}]+(?:\)|\}))"')
        self.assertEqual(flags.format(), r'regex:"((?:@:\(|\{)[^\)\}]+(?:\)|\}))"')

    def test_newline(self) -> None:
        flags = Flags(r"""placeholders:"\n" """)
        self.assertEqual(flags.get_value("placeholders"), ["\n"])

    def test_set_values(self) -> None:
        flags = Flags()
        flags.set_values("placeholders", "$URL$", "$COUNT$")
        self.assertEqual(flags.get_value("placeholders"), ["$URL$", "$COUNT$"])
        self.assertEqual(flags.format(), "placeholders:$URL$:$COUNT$")

    def test_set_values_empty(self) -> None:
        flags = Flags()
        with self.assertRaises(ValueError):
            flags.set_values("placeholders")

    def test_validate_value(self) -> None:
        with self.assertRaises(ValidationError):
            Flags("max-length:x").validate()
        Flags("max-length:30").validate()

    def test_validate_accelerator_value(self) -> None:
        Flags("accelerator:&").validate()
        Flags("accelerator:_").validate()
        Flags("accelerator:~").validate()
        with self.assertRaises(ValidationError):
            Flags("accelerator").validate()
        with self.assertRaises(ValidationError):
            Flags("accelerator:").validate()
        with self.assertRaises(ValidationError):
            Flags("accelerator:&&").validate()
        with self.assertRaises(ValidationError):
            Flags("accelerator:a").validate()

    def test_validate_name(self) -> None:
        with self.assertRaises(ValidationError):
            Flags("invalid-check-name").validate()
        with self.assertRaises(ValidationError):
            Flags("invalid-check-name:1").validate()
        Flags("ignore-max-length").validate()

    def test_validate_cpp_format(self) -> None:
        for flag in ("cpp-format", "c++-format"):
            with self.subTest(flag=flag):
                FlagsValidator(flag).validate()

    def test_validate_invalid_cpp_format(self) -> None:
        for flag in ("cpp-format:1", "c++-format:1", "unknown-cpp-format"):
            with self.subTest(flag=flag), self.assertRaises(ValidationError):
                FlagsValidator(flag).validate()

    def test_cpp_format_alias_activates_check(self) -> None:
        check = CppFormatCheck()
        source = "{} -> {}"
        target = "{} -} {}"
        for flag in ("cpp-format", "c++-format"):
            with self.subTest(flag=flag):
                flags = FlagsValidator(flag)
                flags.validate()
                unit = make_unit(flags=flags, source=source, target=target)
                self.assertFalse(check.should_skip(unit))
                self.assertTrue(check.check_target([source], [target], unit))
        self.assertFalse(
            check.check_target(
                [source], [target], make_unit(source=source, target=target)
            )
        )

    def test_typed(self) -> None:
        self.assertEqual(TYPED_FLAGS.keys(), TYPED_FLAGS_ARGS.keys())

    def test_remove(self) -> None:
        flags = Flags("placeholders:bar:baz, foo:1, bar")
        flags.remove("foo")
        self.assertEqual(flags.items(), {("placeholders", "bar", "baz"), "bar"})
        flags.remove("bar")
        self.assertEqual(flags.items(), {("placeholders", "bar", "baz")})

    def test_empty_value(self) -> None:
        flags = Flags("regex:")
        regex = flags.get_value("regex")
        self.assertEqual(regex.pattern, "")
        flags = Flags("regex:,bar")
        regex = flags.get_value("regex")
        self.assertEqual(regex.pattern, "")

    def test_empty_placeholder_value(self) -> None:
        for value in (
            "placeholders:",
            'placeholders:""',
            'placeholders:r""',
            "placeholders:$URL$:",
        ):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                FlagsValidator(value).validate()

    def test_regex(self) -> None:
        flags = Flags("regex:.*")
        regex = flags.get_value("regex")
        self.assertEqual(regex.pattern, ".*")
        flags = Flags('regex:r".*"')
        regex = flags.get_value("regex")
        self.assertEqual(regex.pattern, ".*")

    def test_regex_value(self) -> None:
        flags = Flags("placeholders:r")
        self.assertEqual(flags.get_value("placeholders"), ["r"])
        flags = Flags("placeholders:r:r")
        self.assertEqual(flags.get_value("placeholders"), ["r", "r"])
        flags = Flags("placeholders:r,r")
        self.assertEqual(flags.get_value("placeholders"), ["r"])
        flags = Flags('placeholders:r".*"')
        values = flags.get_value("placeholders")
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0].pattern, ".*")
        self.assertEqual(flags.format(), 'placeholders:r".*"')

    def test_whitespace(self) -> None:
        self.assertEqual(Flags("  foo    , bar  ").items(), {"foo", "bar"})
        flags = Flags(
            "max-size:120:2,font-family:DIN next pro,font-spacing:1.2, priority:140"
        )
        self.assertEqual(
            flags.items(),
            {
                ("font-family", "DIN next pro"),
                ("priority", "140"),
                ("max-size", "120", "2"),
                ("font-spacing", "1.2"),
            },
        )
        self.assertEqual(
            Flags("font-family: segoeui").items(), {("font-family", "segoeui")}
        )

    def test_unicode(self) -> None:
        self.assertEqual(
            Flags("zkouška, Memóriakártya").items(), {"zkouška", "Memóriakártya"}
        )
        self.assertEqual(
            Flags("placeholder:'zkouška sirén'").items(),
            {("placeholder", "zkouška sirén")},
        )

    def test_replacements(
        self,
        text: str = 'replacements:{COLOR-GREY}:"":{COLOR-GARNET}:"":{VARIABLE-01}:99',
    ) -> None:
        flags = Flags(text)
        self.assertEqual(
            flags.items(),
            {
                (
                    "replacements",
                    "{COLOR-GREY}",
                    "",
                    "{COLOR-GARNET}",
                    "",
                    "{VARIABLE-01}",
                    "99",
                )
            },
        )
        self.assertEqual(
            flags.get_value("replacements"),
            ["{COLOR-GREY}", "", "{COLOR-GARNET}", "", "{VARIABLE-01}", "99"],
        )

    def test_empty_params(self) -> None:
        self.test_replacements(
            "replacements:{COLOR-GREY}::{COLOR-GARNET}::{VARIABLE-01}:99"
        )

    def test_escaped_values(self) -> None:
        flags = Flags(r"""placeholders:"\\":"\"" """)
        self.assertEqual(flags.get_value("placeholders"), ["\\", '"'])

    def test_set(self) -> None:
        flags = Flags()
        flags.set_value("variant", "Long string with \"quotes\" and 'quotes'.")
        self.assertEqual(
            flags.format(), r'''variant:"Long string with \"quotes\" and 'quotes'."'''
        )

    def test_validate_variant(self) -> None:
        name = "x" * VARIANT_KEY_LENGTH
        Flags(f"variant:{name}").validate()
        name = "x" * (VARIANT_KEY_LENGTH + 1)
        with self.assertRaises(ValidationError):
            Flags(f"variant:{name}").validate()

    def test_windows_path(self) -> None:
        flags = Flags(r"Scripts\Tscripts\pages\dist\grplus.js:1046")
        self.assertEqual(
            flags.format(), r'"Scripts\Tscripts\pages\dist\grplus.js":1046'
        )

    def test_discard(self) -> None:
        flags = Flags("foo", "discard:foo")
        self.assertEqual(flags.format(), "")
        flags = Flags("foo", "discard:bar")
        self.assertEqual(flags.format(), "foo")

    def test_discard_validator(self) -> None:
        flags = FlagsValidator("foo", "discard:foo")
        self.assertEqual(flags.format(), "discard:foo, foo")
        flags = FlagsValidator("foo", "discard:bar")
        self.assertEqual(flags.format(), "discard:bar, foo")
        flags = FlagsValidator("discard:bar")
        with self.assertRaises(ValidationError):
            flags.validate()
        flags = FlagsValidator("discard")
        with self.assertRaises(ValidationError):
            flags.validate()
        flags = FlagsValidator("discard:ignore-same")
        flags.validate()

    def test_equals(self) -> None:

        flags = Flags("foo:foo, bar:bar")
        self.assertEqual(flags, Flags("bar:bar, foo:foo"))
        self.assertEqual(flags, Flags(Flags("bar:bar, foo:foo")))
        self.assertEqual(flags, Flags("bar:bar, foo:foo"))

        flags_xml = etree.fromstring(
            """<flags weblate-flags="bar:bar, foo:foo"></flags>"""
        )
        self.assertEqual(flags, Flags(flags_xml))

        flags = Flags(None)
        self.assertEqual(flags, Flags())
        self.assertEqual(flags, Flags(""))
        self.assertEqual(flags, Flags(None))

    def test_automatic_location_flags(self) -> None:
        def check_location_flags(content: str, expected_flags: set[str]) -> None:
            fileformat = PoFormat(NamedBytesIO("", content.encode()))
            # ruff: ignore[unnecessary-iterable-allocation-for-first-element]
            flags = list(fileformat.all_units)[0].flags
            self.assertEqual(set(flags), expected_flags)

        # test rst-text flag
        content = f'{PO_HEADER}#: ../../path/file.rst:24 ../../path/file.rst:52#: ../../path/file.rst:63msgid "Hello, world!"msgstr "Nazdar svete!"'
        check_location_flags(content, {"rst-text"})

        # test md-text flag
        content = f'{PO_HEADER}#: ../../path/file.md:24 ../../path/file.md:52msgid "Hello, world!"msgstr "Nazdar svete!"'
        check_location_flags(content, {"md-text"})

        # test md-text flag for MDX
        content = f'{PO_HEADER}#: ../../path/file.mdx:24 ../../path/file.mdx:52msgid "Hello, world!"msgstr "Nazdar svete!"'
        check_location_flags(content, {"md-text", "safe-mdx"})

    def test_get_flag_choices(self) -> None:
        choices = get_flag_choices()
        # Catalog is non-empty and every entry has the expected keys
        self.assertGreater(len(choices), 0)
        for entry in choices:
            self.assertIn("name", entry)
            self.assertIn("label", entry)
            self.assertIn("category", entry)
            self.assertIn("has_value", entry)
        names = {entry["name"] for entry in choices}
        # A few representative flags from each category are exposed
        self.assertIn("read-only", names)
        self.assertIn("max-length", names)
        self.assertIn("md-text", names)
        # Typed flags are marked as such
        max_length = next(e for e in choices if e["name"] == "max-length")
        self.assertTrue(max_length["has_value"])
        read_only = next(e for e in choices if e["name"] == "read-only")
        self.assertFalse(read_only["has_value"])
        # Names are unique (no duplicates across categories)
        self.assertEqual(len(names), len(choices))

    def test_check_flag_alias(self) -> None:
        alias = "csharp-format"
        flags = FlagsValidator(alias)
        flags.validate()
        self.assertEqual(flags.format(), alias)
        FlagsValidator(f"discard:{alias}").validate()
        self.assertFalse(Flags(alias, f"discard:{alias}"))

        for invalid in (f"{alias}:1", "unknown-check-format"):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                FlagsValidator(invalid).validate()

        choices = {choice["name"]: choice for choice in get_flag_choices()}
        self.assertNotIn(alias, choices)
        self.assertIn(alias, choices["c-sharp-format"]["aliases"])
        for auto_flag in ("auto-safe-html", "auto-java-messageformat"):
            with self.subTest(auto_flag=auto_flag):
                FlagsValidator(auto_flag).validate()
                self.assertFalse(choices[auto_flag]["has_value"])
                self.assertNotIn("aliases", choices[auto_flag])

    def test_get_flag_choices_per_language(self) -> None:
        with override("en"):
            en_choices = get_flag_choices()
        with override("cs"):
            cs_choices = get_flag_choices()
        with override("en"):
            en_choices_again = get_flag_choices()

        self.assertIsNot(en_choices, cs_choices)
        self.assertIs(en_choices, en_choices_again)

    def test_cpp_format_alias_shares_catalog_metadata(self) -> None:
        for check_list in (
            DEFAULT_CHECK_LIST,
            ("weblate.checks.format.CppFormatCheck",),
        ):
            with (
                self.subTest(check_list=check_list),
                self.settings(CHECK_LIST=check_list),
                override("en"),
            ):
                flags_module = run_path(str(Path(__file__).parents[1] / "flags.py"))
                entries = [
                    entry
                    for entry in flags_module["get_flag_choices"]()
                    if entry["name"] in {"cpp-format", "c++-format"}
                ]
                self.assertEqual([entry["name"] for entry in entries], ["cpp-format"])
                entry = entries[0]
                self.assertEqual(entry["aliases"], ["c++-format"])
                self.assertEqual(entry["label"], str(CppFormatCheck.name))
                self.assertFalse(entry["has_value"])
                self.assertEqual(entry["category"], "Format")
                for flag in ("cpp-format", "c++-format"):
                    with self.subTest(flag=flag):
                        flags_module["FlagsValidator"](flag).validate()

    def test_cpp_format_flags_absent_without_cpp_check(self) -> None:
        for check_list in ((), ("weblate.checks.format.PythonBraceFormatCheck",)):
            with (
                self.subTest(check_list=check_list),
                self.settings(CHECK_LIST=check_list),
                override("en"),
            ):
                flags_module = run_path(str(Path(__file__).parents[1] / "flags.py"))
                names = {entry["name"] for entry in flags_module["get_flag_choices"]()}
                for flag in ("cpp-format", "c++-format"):
                    with self.subTest(flag=flag):
                        self.assertNotIn(flag, names)
                        with self.assertRaises(ValidationError):
                            flags_module["FlagsValidator"](flag).validate()
