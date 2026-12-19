# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for quality checks."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.test import SimpleTestCase

from weblate.checks.angularjs import AngularJSInterpolationCheck
from weblate.checks.format import (
    AutomatticComponentsCheck,
    BaseFormatCheck,
    CFormatCheck,
    CppFormatCheck,
    CSharpFormatCheck,
    ESTemplateLiteralsCheck,
    I18NextInterpolationCheck,
    JavaFormatCheck,
    JavaMessageFormatCheck,
    JavaScriptFormatCheck,
    LaravelFormatCheck,
    LuaFormatCheck,
    MultipleUnnamedFormatsCheck,
    ObjCFormatCheck,
    ObjectPascalFormatCheck,
    PercentPlaceholdersCheck,
    PerlBraceFormatCheck,
    PerlFormatCheck,
    PHPFormatCheck,
    PythonBraceFormatCheck,
    PythonFormatCheck,
    SchemeFormatCheck,
    VueFormattingCheck,
)
from weblate.checks.models import CHECKS
from weblate.checks.qt import QtFormatCheck, QtPluralCheck
from weblate.checks.ruby import RubyFormatCheck
from weblate.checks.tests.test_checks import CheckTestCase
from weblate.lang.models import Language
from weblate.trans.models import Component, Project, Translation, Unit
from weblate.trans.tests.factories import make_check, make_unit
from weblate.trans.tests.test_views import FixtureComponentTestCase
from weblate.trans.util import join_plural

if TYPE_CHECKING:
    from collections.abc import Iterator

    from weblate.utils.regex import RegexMatch


class FormatEligibilityTest(SimpleTestCase):
    def test_plain_text_skips_extraction_and_highlighting(self) -> None:
        for check in (
            PythonFormatCheck(),
            PHPFormatCheck(),
            CFormatCheck(),
            ObjCFormatCheck(),
            PerlFormatCheck(),
            JavaScriptFormatCheck(),
            LuaFormatCheck(),
            ObjectPascalFormatCheck(),
            SchemeFormatCheck(),
            PerlBraceFormatCheck(),
            PythonBraceFormatCheck(),
            CSharpFormatCheck(),
            CppFormatCheck(),
            LaravelFormatCheck(),
            JavaFormatCheck(),
            JavaMessageFormatCheck(),
            I18NextInterpolationCheck(),
            AngularJSInterpolationCheck(),
            PercentPlaceholdersCheck(),
            VueFormattingCheck(),
            AutomatticComponentsCheck(),
            QtFormatCheck(),
            QtPluralCheck(),
            RubyFormatCheck(),
        ):
            with (
                self.subTest(check=check.check_id),
                patch.object(
                    check,
                    "iter_matches",
                    side_effect=AssertionError("Unexpected extraction"),
                ),
            ):
                unit = make_unit(flags=check.enable_string)
                self.assertEqual(check.extract_matches("Open document"), [])
                self.assertEqual(list(check.check_highlight("Open document", unit)), [])

    def test_default_hook_preserves_custom_patterns(self) -> None:
        class CustomFormatCheck(BaseFormatCheck):
            regexp = re.compile(r"(TOKEN)")

        check = CustomFormatCheck()
        self.assertTrue(check.may_have_matches("TOKEN"))
        self.assertEqual(check.extract_matches("A TOKEN"), ["TOKEN"])

    def test_non_percent_printf_subclasses(self) -> None:
        for check, placeholder in (
            (SchemeFormatCheck(), "~a"),
            (LaravelFormatCheck(), ":name"),
            (AutomatticComponentsCheck(), "{{name}}"),
            (VueFormattingCheck(), "@:message"),
            (I18NextInterpolationCheck(), "$t(message)"),
        ):
            with self.subTest(check=check.check_id):
                self.assertTrue(check.extract_matches(placeholder))
                self.assertTrue(
                    check.check_target_unit(["Plain text"], [placeholder], make_unit())
                )
                self.assertTrue(
                    list(
                        check.check_highlight(
                            placeholder, make_unit(flags=check.enable_string)
                        )
                    )
                )

    def test_validation_without_opening_braces(self) -> None:
        unit = make_unit()
        self.assertEqual(
            PythonBraceFormatCheck().check_format("Plain text", "Stray }", False, unit),
            {"missing": [], "extra": ["}"]},
        )
        self.assertTrue(
            JavaMessageFormatCheck().check_format(
                "Plain text", "Unpaired ' quote", False, unit
            )
        )

    def test_python_escaped_closing_braces(self) -> None:
        check = PythonBraceFormatCheck()
        self.assertEqual(check.extract_matches("Escaped }}"), ["}"])
        self.assertFalse(check.check_format("Text", "Escaped }}", False, make_unit()))

    def test_missing_and_extra_placeholders(self) -> None:
        for check, placeholder in (
            (PythonBraceFormatCheck(), "{name}"),
            (I18NextInterpolationCheck(), "{{name}}"),
            (CFormatCheck(), "%s"),
        ):
            for source, target in (("Text", placeholder), (placeholder, "Text")):
                with self.subTest(check=check.check_id, source=source):
                    self.assertTrue(
                        check.check_target_unit([source], [target], make_unit())
                    )


class FormatMatchingTimeoutTest(SimpleTestCase):
    def test_check_reports_timeout(self) -> None:
        check = RubyFormatCheck()
        unit = make_unit(source="%s", target="%s", flags="ruby-format")
        with patch("weblate.utils.regex.REGEX_TIMEOUT", 0):
            result = check.check_format("%s", "%s", False, unit)
            self.assertIsInstance(result, dict)
            assert isinstance(result, dict)
            self.assertEqual(result["missing"], [])
            self.assertEqual(result["extra"], [])
            self.assertIn("time limit", result["errors"][0])
            self.assertTrue(check.check_target_unit(["%s"], ["%s"], unit))
            self.assertIn(
                "time limit", str(check.get_description(make_check(unit, check)))
            )

    def test_plural_selection_reports_timeout(self) -> None:
        check = RubyFormatCheck()
        unit = make_unit(source=["%s", "%d"], target=["%s", "%d"], flags="ruby-format")
        with patch.object(check, "extract_matches", side_effect=TimeoutError):
            failures = list(check.check_generator(["%s", "%d"], ["%s", "%d"], unit))
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0])
        self.assertIn("time limit", str(failures[0]))

    def test_highlight_discards_partial_matches(self) -> None:
        check = RubyFormatCheck()
        unit = make_unit(flags="ruby-format")

        def partial_matches() -> Iterator[RegexMatch]:
            yield from check.regexp.finditer("%s")
            raise TimeoutError

        with patch(
            "weblate.checks.format.builtin_regex_finditer",
            return_value=partial_matches(),
        ):
            self.assertEqual(list(check.check_highlight("%s", unit)), [])

    def test_timeout_does_not_hide_other_errors(self) -> None:
        check = RubyFormatCheck()
        with (
            patch.object(check, "iter_matches", side_effect=ValueError("broken check")),
            self.assertRaisesMessage(ValueError, "broken check"),
        ):
            check.check_format("%s", "%s", False, make_unit())

    def test_nested_ruby_field_is_preserved(self) -> None:
        self.assertEqual(
            RubyFormatCheck().extract_matches("%{outer%{inner}"), ["{outer%{inner}"]
        )

    def test_unterminated_ruby_fields(self) -> None:
        check = RubyFormatCheck()
        for opener in ("%<", "%{"):
            with self.subTest(opener=opener):
                result = check.check_format(
                    opener * 20_000, "translation", False, make_unit()
                )
                if result is not False:
                    self.assertEqual(result, check.timeout_result())
        self.assertFalse(check.check_format("%s", "%s", False, make_unit()))

    def test_source_format_timeout_is_bounded(self) -> None:
        unit = make_unit(source="%s", flags="c-format")
        with patch("weblate.utils.regex.REGEX_TIMEOUT", 0):
            check = MultipleUnnamedFormatsCheck()
            self.assertTrue(check.check_source_unit(["%s"], unit))
            self.assertIn(
                "time limit", str(check.get_description(make_check(unit, check)))
            )


class PythonFormatCheckTest(CheckTestCase):
    check: BaseFormatCheck = PythonFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "python-format",
            "%sstring%d",
            [(0, 2, "%s"), (8, 10, "%d")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s string", "%s string", False, make_unit())
        )

    def test_space_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%d % string", "%d % other", False, make_unit())
        )

    def test_percent_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%d%% string", "%d%% string", False, make_unit())
        )
        self.assertTrue(
            self.check.check_format("12%% string", "12% string", False, make_unit())
        )
        self.assertTrue(
            self.check.check_format("Save 12%%.", "Save 12%.", False, make_unit())
        )
        self.assertFalse(
            self.check.check_format(
                "Save 12%%.", "Save 12 percent.", False, make_unit()
            )
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%(name)s string", "%(name)s string", False, make_unit()
            )
        )

    def test_percent_in_mapping_key(self) -> None:
        self.assertEqual(self.check.extract_matches("%(rate%)s"), ["(rate%)s"])
        self.assertEqual(
            self.check.check_format("%(rate%)s", "%(total%)s", False, make_unit()),
            {"missing": ["(rate%)s"], "extra": ["(total%)s"]},
        )

    def test_unterminated_mapping_keys(self) -> None:
        malformed = "%(" * 20_000
        self.assertEqual(self.check.extract_matches(malformed), [""] * 20_000)

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%(name)s string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%(name)s string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%c string", False, make_unit())
        )

    def test_reordered_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s %d string", "%d %s string", False, make_unit())
        )

    def test_wrong_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "%(name)s string", "%(jmeno)s string", False, make_unit()
            )
        )

    def test_reordered_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%(name)s %(foo)s string", "%(foo)s %(name)s string", False, make_unit()
            )
        )

    def test_reordered_named_format_long(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%(count)d strings into %(languages)d languages %(percent)d%%",
                "%(languages)d dil içinde %(count)d satır %%%(percent)d",
                False,
                make_unit(),
            )
        )

    def test_feedback(self) -> None:
        self.assertEqual(
            self.check.check_format("%(count)d", "%(languages)d", False, make_unit()),
            {"missing": ["(count)d"], "extra": ["(languages)d"]},
        )
        self.assertEqual(
            self.check.check_format("%(count)d", "count", False, make_unit()),
            {"missing": ["(count)d"], "extra": []},
        )
        self.assertEqual(
            self.check.check_format(
                "%(count)d", "%(count)d %(languages)d", False, make_unit()
            ),
            {"missing": [], "extra": ["(languages)d"]},
        )
        self.assertEqual(
            self.check.check_format("%d", "%s", False, make_unit()),
            {"missing": ["d"], "extra": ["s"]},
        )
        self.assertEqual(
            self.check.check_format("%d", "ds", False, make_unit()),
            {"missing": ["d"], "extra": []},
        )
        self.assertEqual(
            self.check.check_format("%d", "%d %s", False, make_unit()),
            {"missing": [], "extra": ["s"]},
        )
        self.assertEqual(
            self.check.check_format("%d %d", "%d", False, make_unit()),
            {"missing": ["d"], "extra": []},
        )

    def test_description(self) -> None:
        unit = make_unit(
            source="%(count)d",
            target="%(languages)d",
            flags="python-format",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following format strings are missing:
            <span class="hlcheck" data-value="%(count)d">%(count)d</span>
            <br />
            The following format strings are extra:
            <span class="hlcheck" data-value="%(languages)d">%(languages)d</span>
            """,
        )

    def test_description_nolocation(self) -> None:
        unit = make_unit(
            source="%d %s",
            target="%s %d",
            flags="python-format",
        )
        check = make_check(unit, self.check)
        self.assertEqual(
            str(self.check.get_description(check)),
            "The following format strings are in the wrong order: %d, %s",
        )

    def test_duplicated_format(self) -> None:
        self.assertEqual(
            self.check.check_format(
                "%(LANGUAGE)s %(classF)s %(mailto)s %(classS)s %(mail)s",  # codespell:ignore
                "%(classF)s %(LANGUAGE)s %(classF)s %(mailto)s %(classS)s %(mail)s",  # codespell:ignore
                False,
                make_unit(),
            ),
            {"missing": [], "extra": ["(classF)s"]},
        )
        self.assertEqual(
            self.check.check_format(
                "%(test)s%(test)s%(test)s%(test)s",
                "%(test)s%(test)s%(test)s",
                False,
                make_unit(),
            ),
            {"missing": ["(test)s"], "extra": []},
        )


class PHPFormatCheckTest(CheckTestCase):
    check = PHPFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "php-format",
            "%sstring%d",
            [(0, 2, "%s"), (8, 10, "%d")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s string", "%s string", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%1$s string", "%1$s string", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1$s string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%1$s string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%c string", False, make_unit())
        )

    def test_double_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%s%s string", False, make_unit())
        )

    def test_reorder_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%1$s %2$s string", "%2$s %1$s string", False, make_unit()
            )
        )

    def test_wrong_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1$s string", "%s string", False, make_unit())
        )

    def test_wrong_percent_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s%% (0.1%%)", "%s%% (0.1%x)", False, make_unit())
        )

    def test_missing_percent_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s%% %%", "%s%% percent", False, make_unit())
        )

    def test_space_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%d % string", "%d % other", False, make_unit())
        )


class SchemeFormatCheckTest(CheckTestCase):
    check = SchemeFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "scheme-format",
            "~sstring~d",
            [(0, 2, "~s"), (8, 10, "~d")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("~s string", "~s string", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "~0@*~s string", "~0@*~s string", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("~s string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("~1@*~s string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("~1@*~s string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("~s string", "~c string", False, make_unit())
        )

    def test_double_format(self) -> None:
        self.assertTrue(
            self.check.check_format("~s string", "~s~s string", False, make_unit())
        )

    def test_reorder_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "~1@*~s ~2@*~s string", "~2@*~s ~1@*~s string", False, make_unit()
            )
        )

    def test_wrong_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("~1@*~s string", "~s string", False, make_unit())
        )

    def test_wrong_tilde_format(self) -> None:
        self.assertTrue(
            self.check.check_format("~s~~ (0.1~~)", "~s~~ (0.1~x)", False, make_unit())
        )

    def test_missing_tilde_format(self) -> None:
        self.assertFalse(
            self.check.check_format("~s~~ ~~", "~s~~ tilde", False, make_unit())
        )


class CFormatCheckTest(CheckTestCase):
    check: BaseFormatCheck = CFormatCheck()
    flag = "c-format"

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (self.flag, "%sstring%d", [(0, 2, "%s"), (8, 10, "%d")])

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s string", "%s string", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%10s string", "%10s string", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%10s string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%10s string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%c string", False, make_unit())
        )

    def test_wrong_named_format(self) -> None:
        self.assertEqual(
            self.check.check_format("%10s string", "%20s string", False, make_unit()),
            {"missing": ["10s"], "extra": ["20s"]},
        )

    def test_reorder_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%1$s %2$s string", "%2$s %1$s string", False, make_unit()
            )
        )

    def test_locale_delimiter(self) -> None:
        self.assertFalse(
            self.check.check_format("lines: %6.3f", "radky: %'6.3f", False, make_unit())
        )

    def test_ld_format(self) -> None:
        self.assertEqual(
            self.check.check_format(
                "%ld bytes (free %ld bytes, used %ld bytes)",
                "%l octets (%l octets libres, %l octets utilisés)",
                True,
                make_unit(),
            ),
            {"missing": ["ld", "ld", "ld"], "extra": ["l", "l", "l"]},
        )

    def test_lld_format(self) -> None:
        # %lld must be read as one conversion (length ll, type d), not as %ll followed by a literal d.
        self.assertEqual(
            self.check.check_format("%lld bytes", "%d bytes", False, make_unit()),
            {"missing": ["lld"], "extra": ["d"]},
        )

    def test_parenthesis(self) -> None:
        self.assertFalse(
            self.check.check_format("(%.0lf%%)", "(%%%.0lf)", False, make_unit())
        )


class LuaFormatCheckTest(CFormatCheckTest):
    check = LuaFormatCheck()
    flag = "lua-format"


class LaravelFormatCheckTest(CheckTestCase):
    check = LaravelFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "laravel-format",
            "Test :name",
            [(5, 10, ":name")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(self.check.check_format("Test", "Test", False, make_unit()))

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("Test :name", "Test :name", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("Test :name", "Test", False, make_unit())
        )

    def test_extra_format(self) -> None:
        self.assertEqual(
            self.check.check_format("Test", "Test :name", False, make_unit()),
            {"missing": [], "extra": [":name"]},
        )

    def test_multiple_placeholders(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "The :attribute must be :value",
                "The :attribute must be :value",
                False,
                make_unit(),
            )
        )

    def test_reordering(self) -> None:
        self.assertFalse(
            self.check.check_format(
                ":name :value",
                ":value :name",
                False,
                make_unit(),
            )
        )

    def test_wrong_placeholder_names(self) -> None:
        self.assertEqual(
            self.check.check_format(":attribute", ":name", False, make_unit()),
            {"missing": [":attribute"], "extra": [":name"]},
        )

    def test_case_sensitivity(self) -> None:
        self.assertEqual(
            self.check.check_format(":name", ":Name", False, make_unit()),
            {"missing": [":name"], "extra": [":Name"]},
        )

    def test_special_characters(self) -> None:
        self.assertFalse(
            self.check.check_format(
                ":user_id :value2",
                ":user_id :value2",
                False,
                make_unit(),
            )
        )

    def test_edge_positions(self) -> None:
        self.assertFalse(
            self.check.check_format(
                ":start middle :end",
                ":start middle :end",
                False,
                make_unit(),
            )
        )

    def test_description(self) -> None:
        unit = make_unit(
            source=":name",
            target=":value",
            flags="laravel-format",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following format strings are missing:
            <span class="hlcheck" data-value=":name">:name</span>
            <br />
            The following format strings are extra:
            <span class="hlcheck" data-value=":value">:value</span>
            """,
        )


class ObjectPascalFormatCheckTest(CheckTestCase):
    check = ObjectPascalFormatCheck()
    flag = "object-pascal-format"

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            self.flag,
            "%-9sstring%d",
            [(0, 4, "%-9s"), (10, 12, "%d")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s string", "%s string", False, make_unit())
        )

    def test_width_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%10s string", "%10s string", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "string", False, make_unit())
        )

    def test_added_format(self) -> None:
        self.assertTrue(
            self.check.check_format("string", "%s string", False, make_unit())
        )

    def test_missing_width_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%10s string", "string", False, make_unit())
        )

    def test_missing_width_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%10s string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%d string", False, make_unit())
        )

    def test_invalid_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%d string", "%c string", False, make_unit())
        )

    def test_looks_like_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%c string", "%c string", False, make_unit())
        )

    def test_percent_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%6.2f%% string", "%6.2f%% string", False, make_unit()
            )
        )

    def test_wrong_digits(self) -> None:
        self.assertTrue(
            self.check.check_format("%6.2f string", "%5.3f string", False, make_unit())
        )

    def test_wrong_wildcard(self) -> None:
        self.assertTrue(
            self.check.check_format("%*s string", "%10s string", False, make_unit())
        )

    def test_reorder_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%1:s %2:d string", "%2:d %1:s string", False, make_unit()
            )
        )


class PerlFormatCheckTest(CFormatCheckTest):
    check = PerlFormatCheck()
    flag = "perl-format"


class PerlBraceFormatCheckTest(CheckTestCase):
    check = PerlBraceFormatCheck()
    flag = "perl-brace-format"

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            self.flag,
            "{x}string{y}",
            [(0, 3, "{x}"), (9, 12, "{y}")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("string", "string", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{x} string {y}", "{x} string {y}", False, make_unit()
            )
        )

    def test_wrong_position_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{x} string", "{x} string {y}", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{x} string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("{x} string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{x} string", "{y} string", False, make_unit())
        )

    def test_wrong_named_format(self) -> None:
        self.assertEqual(
            self.check.check_format("{x} string", "{y} string", False, make_unit()),
            {"missing": ["{x}"], "extra": ["{y}"]},
        )

    def test_description(self) -> None:
        unit = make_unit(
            source="{foo}",
            target="{bar}",
            flags="es-format",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following format strings are missing:
            <span class="hlcheck" data-value="{foo}">{foo}</span>
            <br />
            The following format strings are extra:
            <span class="hlcheck" data-value="{bar}">{bar}</span>
            """,
        )


class PythonBraceFormatCheckTest(CheckTestCase):
    check = PythonBraceFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "python-brace-format",
            "{0}string{1}",
            [(0, 3, "{0}"), (9, 12, "{1}")],
        )

    def test_unterminated_index_fields(self) -> None:
        malformed = ("{a[" + "a" * 98) * 400
        self.assertEqual(self.check.extract_matches(malformed), [])
        self.assertEqual(self.check.extract_matches("{valid}" + malformed), ["valid"])

    def test_nested_braces_in_index(self) -> None:
        source = "{data[{name}]}"
        self.assertEqual(self.check.extract_matches(source), ["data[{name}]"])
        self.assertFalse(self.check.check_format(source, source, False, make_unit()))
        self.assertEqual(
            [
                (highlight.start, highlight.end)
                for highlight in self.check.check_highlight(
                    source, make_unit(flags="python-brace-format")
                )
            ],
            [(0, len(source))],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_position_format(self) -> None:
        self.assertFalse(
            self.check.check_format("{} string {}", "{} string {}", False, make_unit())
        )

    def test_wrong_position_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{} string", "{} string {}", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{s1} string {s2}", "{s1} string {s2}", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{} string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{s1} string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("{s} string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{s} string", "{c} string", False, make_unit())
        )

    def test_escaping(self) -> None:
        self.assertFalse(
            self.check.check_format("{{ string }}", "string", False, make_unit())
        )
        self.assertFalse(
            self.check.check_format("{{ string }}", "{{ string }}", False, make_unit())
        )

    def test_attribute_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{s.foo} string", "{s.foo} string", False, make_unit()
            )
        )

    def test_wrong_attribute_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "{s.foo} string", "{s.bar} string", False, make_unit()
            )
        )

    def test_extra_close_bracket(self) -> None:
        self.assertTrue(
            self.check.check_format("{s} string", "{s}} string", False, make_unit())
        )

    def test_extra_open_bracket(self) -> None:
        self.assertTrue(
            self.check.check_format("{s} string", "{ {s} string", False, make_unit())
        )

    def test_extra_open_bracket_extra(self) -> None:
        self.assertTrue(
            self.check.check_format("string", "{ {s} string", False, make_unit())
        )

    def test_wrong_order(self) -> None:
        self.assertTrue(
            self.check.check_format("string", "}s{ string", False, make_unit())
        )

    def test_escape_bracket(self) -> None:
        self.assertFalse(
            self.check.check_format("{{ {{ {s} }}", "{{ {{ {s} }}", False, make_unit())
        )

    def test_description(self) -> None:
        unit = make_unit(
            source="{s} {a}",
            target="a a",
            flags="python-brace-format",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following format strings are missing:
            <span class="hlcheck" data-value="{a}">{a}</span>,
            <span class="hlcheck" data-value="{s}">{s}</span>
            """,
        )

    def test_description_braces(self) -> None:
        unit = make_unit(
            source="{s}",
            target="{ {s} }",
            flags="python-brace-format",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            Single <span class="hlcheck" data-value="{">{</span> encountered in the format string.<br>
            Single <span class="hlcheck" data-value="}">}</span> encountered in the format string.
            """,
        )


class CppFormatCheckTest(CheckTestCase):
    check = CppFormatCheck()
    chrono_tail_argument_mismatches = (
        ("{0:%Y}", "{0:%Y{1}}"),
        ("{:%Y}", "{:%Y{}}"),
        ("{0:%Y}", "{0:%Y{1}{1}}"),
        ("{:%Y}", "{:%Y{}{}}"),
        ("{0:%Y{1}}", "{0:%Y{2}}"),
        ("{0:%Y{1}}", "{0:%Y{1}{1}}"),
    )

    def assert_cpp_format_target(
        self,
        sources: list[str],
        targets: list[str],
        flags: str,
        *,
        expected: bool,
    ) -> None:
        check = CHECKS["cpp_format"]
        for precomputed_flags in (False, True):
            with self.subTest(precomputed_flags=precomputed_flags):
                unit = make_unit(flags=flags, code="cs", source=sources, target=targets)
                if precomputed_flags:
                    result = check.check_target_with_flags(
                        sources, targets, unit, unit.all_flags
                    )
                else:
                    result = check.check_target(sources, targets, unit)
                self.assertEqual(result, expected)

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "cpp-format",
            "{0}string{1:>10}",
            [(0, 3, "{0}"), (9, 16, "{1:>10}")],
        )
        self.test_good_flag = ("{} -> {}", "{} -> {}", "c++-format")
        self.test_failure_1 = ("{} -> {}", "{} -} {}", "c++-format")
        self.test_failure_2 = ("{} string", "string", "cpp-format")

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format_spec(self) -> None:
        for string in (
            "{:{}}",
            "{:.{}f}",
            "{0:{1}.{2}f}",
            "{:%Y-%m-%d}",
            "{:?}",
            "{:L}",
            "{:*^10}",
            "{{ {:#x} }}",
        ):
            with self.subTest(string=string):
                self.assertFalse(
                    self.check.check_format(string, string, False, make_unit())
                )

    def test_wrong_order(self) -> None:
        self.assertTrue(
            self.check.check_format("{:>10} {:d}", "{:d} {:>10}", False, make_unit())
        )

    def test_reordered_index(self) -> None:
        self.assertFalse(
            self.check.check_format("{0} {1:>10}", "{1:>10} {0}", False, make_unit())
        )

    def test_automatic_explicit_indices(self) -> None:
        for automatic, explicit in (
            ("{} has {:d} files", "{1:d} files belong to {0}"),
            ("{{}} {} {{}}", "{{}} {0} {{}}"),
        ):
            for source, target in ((automatic, explicit), (explicit, automatic)):
                with self.subTest(source=source, target=target):
                    self.assertFalse(
                        self.check.check_format(source, target, False, make_unit())
                    )

    def test_nested_automatic_explicit_indices(self) -> None:
        for automatic, explicit in (
            ("{:{}} {}", "{2} {0:{1}}"),
            ("{:.{}f} {}", "{2} {0:.{1}f}"),
            ("{:{}.{}f} {}", "{3} {0:{1}.{2}f}"),
        ):
            for source, target in ((automatic, explicit), (explicit, automatic)):
                with self.subTest(source=source, target=target):
                    self.assertFalse(
                        self.check.check_format(source, target, False, make_unit())
                    )

    def test_wrong_argument_bindings(self) -> None:
        for source, target in (
            ("{:d} {:s}", "{1:d} {0:s}"),
            ("{0:d} {1:s}", "{1:d} {0:s}"),
            ("{:{}} {}", "{1} {0:{2}}"),
            ("{:.{}f} {}", "{2} {0:.{2}f}"),
            ("{:{}.{}f} {}", "{3} {0:{2}.{1}f}"),
            ("{0:{1}.{2}f}", "{0:{2}.{1}f}"),
        ):
            for ignore_missing in (False, True):
                with self.subTest(
                    source=source, target=target, ignore_missing=ignore_missing
                ):
                    self.assertTrue(
                        self.check.check_format(
                            source, target, ignore_missing, make_unit()
                        )
                    )

    def test_mixed_indices(self) -> None:
        for mixed, explicit in (
            ("{} {0}", "{0} {0}"),
            ("{0:{}}", "{0:{1}}"),
            ("{:{1}}", "{0:{1}}"),
            ("{0:.{}f}", "{0:.{1}f}"),
            ("{:.{1}f}", "{0:.{1}f}"),
        ):
            for source, target in (
                (mixed, mixed),
                (mixed, explicit),
                (explicit, mixed),
            ):
                for ignore_missing in (False, True):
                    with self.subTest(
                        source=source, target=target, ignore_missing=ignore_missing
                    ):
                        self.assertTrue(
                            self.check.check_format(
                                source, target, ignore_missing, make_unit()
                            )
                        )

    def test_changed_format_spec(self) -> None:
        for source, target in (
            ("{:d}", "{:x}"),
            ("{:>10}", "{:<10}"),
            ("{:10}", "{:11}"),
            ("{:.2f}", "{:.3f}"),
            ("{:L}", "{}"),
        ):
            with self.subTest(source=source, target=target):
                self.assertTrue(
                    self.check.check_format(source, target, False, make_unit())
                )

    def test_chrono_localization(self) -> None:
        for source, target in (
            ("{:%Y-%m-%d}", "{:%d.%m.%Y}"),
            ("{:%Y-%m-%d on}", "{:%d.%m.%Y am}"),
            ("{:%EY-%Om-%Od}", "{:%Od.%Om.%EY}"),
            ("{:>20%Y-%m-%d}", "{:>20%d.%m.%Y}"),
        ):
            with self.subTest(source=source, target=target):
                self.assertFalse(
                    self.check.check_format(source, target, False, make_unit())
                )

    def test_chrono_reordered_indices(self) -> None:
        for source, target in (
            (
                "{0:%Y-%m-%d} has {1:d} files",
                "{1:d} files on {0:%d.%m.%Y}",
            ),
            (
                "{:%Y-%m-%d} has {:d} files",
                "{1:d} files on {0:%d.%m.%Y}",
            ),
            ("{:{}%Y-%m-%d} {}", "{2} {0:{1}%d.%m.%Y}"),
        ):
            with self.subTest(source=source, target=target):
                self.assertFalse(
                    self.check.check_format(source, target, False, make_unit())
                )

    def test_changed_chrono_requirements(self) -> None:
        for source, target in (
            ("{0:%Y-%m-%d}", "{1:%d.%m.%Y}"),
            ("{:%Y-%m-%d}", "{:%H:%M:%S}"),
            ("{:%Y-%m-%d}", "{:%d.%m}"),
            ("{:%Y-%m-%d}", "{:%d.%m.%Y %Y}"),
            ("{:%EY-%Om-%Od}", "{:%Od.%Om.%Y}"),
            ("{:>20%Y-%m-%d}", "{:>21%d.%m.%Y}"),
            ("{:>20%Y-%m-%d}", "{:<20%d.%m.%Y}"),
        ):
            for ignore_missing in (False, True):
                with self.subTest(
                    source=source, target=target, ignore_missing=ignore_missing
                ):
                    self.assertTrue(
                        self.check.check_format(
                            source, target, ignore_missing, make_unit()
                        )
                    )

    def test_changed_chrono_tail_argument_references_are_rejected(self) -> None:
        for source, target in self.chrono_tail_argument_mismatches:
            for ignore_missing in (False, True):
                with self.subTest(
                    source=source, target=target, ignore_missing=ignore_missing
                ):
                    self.assertTrue(
                        self.check.check_format(
                            source, target, ignore_missing, make_unit()
                        )
                    )

    def test_changed_chrono_tail_argument_references_with_cpp_format_flags(
        self,
    ) -> None:
        for source, target in self.chrono_tail_argument_mismatches:
            for flag in ("cpp-format", "c++-format"):
                with self.subTest(source=source, target=target, flag=flag):
                    self.assert_cpp_format_target(
                        [source], [target], flag, expected=True
                    )

    def test_changed_chrono_tail_argument_references_in_czech_plurals(self) -> None:
        for source, target in self.chrono_tail_argument_mismatches:
            for flag in ("cpp-format", "c++-format"):
                for strict in (False, True):
                    with self.subTest(
                        source=source, target=target, flag=flag, strict=strict
                    ):
                        flags = f"{flag}, strict-format" if strict else flag
                        self.assert_cpp_format_target(
                            [source, source],
                            [target, source, source],
                            flags,
                            expected=True,
                        )

    def test_chrono_plural_omission_respects_strict_format(self) -> None:
        source = "{0:%Y} {1:d}"
        target = "{0:%Y}"
        for flag in ("cpp-format", "c++-format"):
            for strict in (False, True):
                with self.subTest(flag=flag, strict=strict):
                    flags = f"{flag}, strict-format" if strict else flag
                    self.assert_cpp_format_target(
                        [source, source],
                        [target, source, source],
                        flags,
                        expected=strict,
                    )

    def test_chrono_prefix_automatic_explicit_indices(self) -> None:
        for automatic, explicit in (
            ("{:{}%Y-%m-%d} {}", "{2} {0:{1}%d.%m.%Y}"),
            ("{:.{}%S} {}", "{2} {0:.{1}%S}"),
            ("{:{}.{}%S} {}", "{3} {0:{1}.{2}%S}"),
        ):
            for source, target in ((automatic, explicit), (explicit, automatic)):
                for ignore_missing in (False, True):
                    with self.subTest(
                        source=source, target=target, ignore_missing=ignore_missing
                    ):
                        self.assertFalse(
                            self.check.check_format(
                                source, target, ignore_missing, make_unit()
                            )
                        )

    def test_changed_chrono_prefix_argument_bindings_are_rejected(self) -> None:
        for source, target in (
            ("{0:{1}%Y}", "{0:{2}%Y}"),
            ("{0:.{1}%S}", "{0:.{2}%S}"),
            ("{0:{1}.{2}%S}", "{0:{2}.{1}%S}"),
        ):
            for ignore_missing in (False, True):
                with self.subTest(
                    source=source, target=target, ignore_missing=ignore_missing
                ):
                    self.assertTrue(
                        self.check.check_format(
                            source, target, ignore_missing, make_unit()
                        )
                    )

    def test_identical_chrono_tail_argument_references(self) -> None:
        source = "{0:%Y{1}}"
        for ignore_missing in (False, True):
            with self.subTest(ignore_missing=ignore_missing):
                self.assertFalse(
                    self.check.check_format(source, source, ignore_missing, make_unit())
                )

    def test_percent_fill(self) -> None:
        for target, expected in (
            ("{0:%>10d}", False),
            ("{:*>10d}", True),
            ("{:%>10x}", True),
            ("{:%>11d}", True),
            ("{:%<10d}", True),
        ):
            with self.subTest(target=target):
                self.assertEqual(
                    bool(
                        self.check.check_format("{:%>10d}", target, False, make_unit())
                    ),
                    expected,
                )

    def test_missing_fields(self) -> None:
        for source, target in (
            ("{} string", "string"),
            ("{0} {1:d}", "{0}"),
            ("{} {:d}", "{0}"),
            ("{0} {0}", "{0}"),
            ("{:{}.{}f} {}", "{0:{1}.{2}f}"),
            ("{0:%Y-%m-%d} {1:d}", "{0:%d.%m.%Y}"),
            ("{0:%Y-%m-%d} {0:%Y-%m-%d}", "{0:%d.%m.%Y}"),
        ):
            for ignore_missing in (False, True):
                with self.subTest(
                    source=source, target=target, ignore_missing=ignore_missing
                ):
                    self.assertEqual(
                        bool(
                            self.check.check_format(
                                source, target, ignore_missing, make_unit()
                            )
                        ),
                        not ignore_missing,
                    )

    def test_duplicate_fields(self) -> None:
        for source, target in (
            ("{0}", "{0} {0}"),
            ("{0:%Y-%m-%d}", "{0:%d.%m.%Y} {0:%d.%m.%Y}"),
        ):
            for ignore_missing in (False, True):
                with self.subTest(
                    source=source, target=target, ignore_missing=ignore_missing
                ):
                    self.assertTrue(
                        self.check.check_format(
                            source, target, ignore_missing, make_unit()
                        )
                    )

    def test_named_field(self) -> None:
        self.assertTrue(
            self.check.check_format("{} string", "{s} string", False, make_unit())
        )

    def test_unterminated_spec(self) -> None:
        malformed = ("{:" + "a" * 98) * 400
        self.assertEqual(self.check.extract_matches(malformed), [])
        self.assertEqual(self.check.extract_matches("{0}" + malformed), ["0"])


class CSharpFormatCheckTest(CheckTestCase):
    check = CSharpFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "c-sharp-format",
            "{0}string{1}",
            [(0, 3, "{0}"), (9, 12, "{1}")],
        )
        self.test_failure_1 = ("{0} string", "0 string", "c-sharp-format")
        self.test_failure_2 = ("{0} string", "0 string", "csharp-format")

    def test_malformed_zero_format(self) -> None:
        malformed = "{0:" + "0" * 20_000 + "!"
        self.assertIsNone(self.check.regexp.fullmatch(malformed))
        self.assertEqual(self.check.extract_matches(malformed), [])
        self.assertEqual(self.check.extract_matches("{1}" + malformed), ["1"])

    def test_zero_format_specifiers(self) -> None:
        self.assertEqual(
            self.check.extract_matches(
                "{0:000} {1:0.00} {2,-10:#,##0.00} {3:D10} {4:00!}"
            ),
            ["0", "1", "2", "3"],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_escaping_no_position(self) -> None:
        self.assertFalse(
            self.check.check_format("{{ string }}", "string", False, make_unit())
        )

    def test_simple_format(self) -> None:
        self.assertFalse(
            self.check.check_format("{0} strins", "{0} string", False, make_unit())
        )

    def test_format_with_width(self) -> None:
        self.assertFalse(
            self.check.check_format("{0,1} strins", "{0,1} string", False, make_unit())
        )

    def test_format_with_flag(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{0:C2} strins", "{0:C2} string", False, make_unit()
            )
        )

    def test_full_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{0,1:N0} strins", "{0,1:N0} string", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0} strins", "string", False, make_unit())
        )

    def test_missing_width_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0,1} strins", "string", False, make_unit())
        )

    def test_missing_flag_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0:C1} strins", "string", False, make_unit())
        )

    def test_missing_full_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0,1:C3} strins", "string", False, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertEqual(
            self.check.check_format("{0} string", "{1} string", False, make_unit()),
            {"missing": ["0"], "extra": ["1"]},
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("{0} string", "string", True, make_unit())
        )

    def test_escaping_with_position(self) -> None:
        self.assertFalse(
            self.check.check_format("{{ 0 }}", "string", False, make_unit())
        )

    def test_reordered_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{0} string {1}", "{1} string {0}", False, make_unit()
            )
        )

    def test_plural_fallback_ignores_escaped_braces(self) -> None:
        for argument in ("0", "count"):
            with self.subTest(argument=argument):
                sources = ["One {{apple}}", f"{{{argument}}} {{{{apples}}}}"]
                targets = [
                    f"{{{argument}}} {{{{pomme}}}}",
                    f"{{{argument}}} {{{{pommes}}}}",
                ]
                unit = make_unit(source=sources, target=targets, code="fr")
                self.assertFalse(self.check.check_target_unit(sources, targets, unit))

    def test_plural_fallback_still_reports_extra_argument(self) -> None:
        sources = ["One {{apple}}", "{0} {{apples}}"]
        targets = ["{1} {{pomme}}", "{0} {{pommes}}"]
        unit = make_unit(source=sources, target=targets, code="fr")
        self.assertEqual(
            next(iter(self.check.check_generator(sources, targets, unit))),
            {"missing": ["0"], "extra": ["1"]},
        )

    def test_plural_fallback_preserves_real_singular_argument(self) -> None:
        sources = ["{name} {{apple}}", "{0} {{apples}}"]
        targets = ["{0} {{pomme}}", "{0} {{pommes}}"]
        unit = make_unit(source=sources, target=targets, code="fr")
        self.assertEqual(
            next(iter(self.check.check_generator(sources, targets, unit))),
            {"missing": ["name"], "extra": ["0"]},
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "There are {count} apples",
                "There are {count} apples",
                False,
                make_unit(),
            )
        )

    def test_named_format_mismatch(self) -> None:
        self.assertEqual(
            self.check.check_format(
                "There are {count} apples",
                "There are {pocet} apples",
                False,
                make_unit(),
            ),
            {"missing": ["count"], "extra": ["pocet"]},
        )

    def test_named_format_with_width_and_flag(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "There are {count,5:D3} apples",
                "There are {count,5:D3} apples",
                False,
                make_unit(),
            )
        )

    def test_named_format_missing(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "There are {count} apples", "There are apples", False, make_unit()
            )
        )

    def test_named_format_member_access(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{user.Name} logged in", "{user.Name} logged in", False, make_unit()
            )
        )

    def test_whitespace_around_alignment(self) -> None:
        for source, target, missing, extra in (
            ("{0 }", "{1 }", "0", "1"),
            ("{0 :N0}", "{1 :N0}", "0", "1"),
            ("{0 ,5}", "{1 ,5}", "0", "1"),
            ("{count }", "{number }", "count", "number"),
            ("{count , -5:D3}", "{number , -5:D3}", "count", "number"),
        ):
            with self.subTest(source=source):
                self.assertEqual(
                    self.check.check_format(source, target, False, make_unit()),
                    {"missing": [missing], "extra": [extra]},
                )

    def test_named_expression_out_of_scope(self) -> None:
        for source, target in (
            ("{count - 1}", "{number - 1}"),
            ("{count ? 1:0}", "{number ? 1:0}"),
            ("{count + 1}", "{number + 1}"),
        ):
            with self.subTest(source=source):
                self.assertFalse(
                    self.check.check_format(source, target, False, make_unit())
                )

    def test_named_negative_alignment(self) -> None:
        self.assertEqual(
            self.check.check_format(
                "{count,-5:D3}", "{number,-5:D3}", False, make_unit()
            ),
            {"missing": ["count"], "extra": ["number"]},
        )

    def test_named_format_indexer_out_of_scope(self) -> None:
        # Indexer/method-call interpolation is not matched: the check stays
        # silent there rather than comparing a guessed placeholder.
        self.assertFalse(
            self.check.check_format(
                "{items[0]} here", "different {items[1]} text", False, make_unit()
            )
        )

    def test_named_format_escaped(self) -> None:
        # Doubled braces are C# escapes for a literal brace, so {{count}}
        # is not a placeholder and must not be compared.
        self.assertFalse(
            self.check.check_format(
                "There are {{count}} apples",
                "There are {{nombre}} apples",
                False,
                make_unit(),
            )
        )

    def test_named_format_escaped_with_real_placeholder(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{{count}} of {count} apples",
                "{{count}} of {count} apples",
                False,
                make_unit(),
            )
        )
        self.assertEqual(
            self.check.check_format(
                "{{count}} of {count} apples",
                "{{count}} of {pocet} apples",
                False,
                make_unit(),
            ),
            {"missing": ["count"], "extra": ["pocet"]},
        )

    def test_positional_format_escaped(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{{{0}}} total",
                "{{{0}}} total",
                False,
                make_unit(),
            )
        )


class JavaFormatCheckTest(CheckTestCase):
    check = JavaFormatCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "java-printf-format",
            "%1s string %2s",
            [(0, 3, "%1s"), (11, 14, "%2s")],
        )

    def test_malformed_zero_flags(self) -> None:
        malformed = "%" + "0" * 20_000 + "!"
        regexp = self.check.regexp
        if regexp is None:
            self.fail("Java format pattern is missing")
        self.assertIsNone(regexp.fullmatch(malformed))
        self.assertEqual(self.check.extract_matches(malformed), [])
        self.assertEqual(self.check.extract_matches("%s" + malformed), ["s"])

    def test_zero_flags_and_width(self) -> None:
        self.assertEqual(
            self.check.extract_matches("%05d %1$-010.3f %.0f %0.5f %(,.2f %00!"),
            ["05d", "1$-010.3f", ".0f", "0.5f", "(,.2f"],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_escaping(self) -> None:
        self.assertFalse(
            self.check.check_format("%% s %%", "string", False, make_unit())
        )

    def test_escaping_translation(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "Something failed", "Something %%s", False, make_unit()
            )
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s string", "%s string", False, make_unit())
        )

    def test_time_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%1$tH strins", "%1$tH string", False, make_unit())
        )

    def test_wrong_position_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%s string %s", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%1s string %2s", "%1s string %2s", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1s string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1$05d string", "string", False, make_unit())
        )

    def test_wrong_argument_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1s string", "%2s string", False, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s strins", "%d string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%1s string", "string", True, make_unit())
        )

    def test_reordered_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "%1s string %2d", "%2d string %1s", False, make_unit()
            )
        )


class JavaMessageFormatCheckTest(CheckTestCase):
    check = JavaMessageFormatCheck()

    def test_unterminated_whitespace(self) -> None:
        malformed = "{0" + " " * 50_000 + "!}"
        self.assertIsNone(self.check.regexp.fullmatch(malformed))
        self.assertEqual(self.check.extract_matches(malformed), [])

    def test_malformed_styles(self) -> None:
        for text in (
            "{1,a," * 20_000,
            "{1,a," * 10_000 + " " + "{1,a," * 10_000 + "}",
            "{1,a," * 20_000 + " broken style}",
        ):
            with self.subTest(ending=text[-20:]):
                unit = make_unit(source="{0}", target=text, flags="java-format")
                self.assertTrue(self.check.check_target(["{0}"], [text], unit))
                list(self.check.check_highlight(text, unit))

    def test_style_match_spans(self) -> None:
        for text, expected in (
            ("x {0,number,integer} y", [(2, 20, "{0,number,integer}")]),
            ("{0,choice,{1}}", [(0, 14, "{0,choice,{1}}")]),
            ("{0,a,x} {1}", [(0, 7, "{0,a,x}"), (8, 11, "{1}")]),
            ("{0,a,x}{1}", [(0, 10, "{0,a,x}{1}")]),
            ("{0,a,x \n }", [(0, 10, "{0,a,x \n }")]),
            ("{0,a,} {1}", [(7, 10, "{1}")]),
            ("{ 0}", []),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    [
                        (m.start(), m.end(), m.group())
                        for m in self.check.iter_matches(text)
                    ],
                    expected,
                )

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "java-format",
            "{0}string{1}",
            [(0, 3, "{0}"), (9, 12, "{1}")],
        )
        self.unit = make_unit(source="source")

    def test_no_format(self) -> None:
        self.assertFalse(self.check.check_format("strins", "string", False, self.unit))

    def test_escaping_no_position(self) -> None:
        self.assertFalse(
            self.check.check_format("{{ string }}", "string", False, self.unit)
        )

    def test_simple_format(self) -> None:
        self.assertFalse(
            self.check.check_format("{0} strins", "{0} string", False, self.unit)
        )

    def test_format_with_width(self) -> None:
        self.assertFalse(
            self.check.check_format("{0,1} strins", "{0,1} string", False, self.unit)
        )

    def test_format_with_flag(self) -> None:
        self.assertFalse(
            self.check.check_format("{0:C2} strins", "{0:C2} string", False, self.unit)
        )

    def test_full_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{0,1:N0} strins", "{0,1:N0} string", False, self.unit
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0} strins", "string", False, self.unit)
        )

    def test_missing_type_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0,number} strins", "string", False, self.unit)
        )

    def test_missing_full_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "{0,number,integer} strins", "string", False, self.unit
            )
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{0} string", "{1} string", False, self.unit)
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("{0} string", "string", True, self.unit)
        )

    def test_escaping_with_position(self) -> None:
        self.assertFalse(self.check.check_format("{{ 0 }}", "string", False, self.unit))

    def test_reordered_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{0} string {1}", "{1} string {0}", False, self.unit
            )
        )

    def test_skip(self) -> None:
        unit = make_unit(source="source")
        self.assertTrue(self.check.should_skip(unit))
        unit = make_unit(source="source", flags="java-format")
        self.assertFalse(self.check.should_skip(unit))
        unit = make_unit(source="source", flags="auto-java-messageformat")
        self.assertTrue(self.check.should_skip(unit))
        unit = make_unit(source="{0}", flags="auto-java-messageformat")
        self.assertFalse(self.check.should_skip(unit))
        unit = make_unit(source="{0,number}", flags="auto-java-messageformat")
        self.assertFalse(self.check.should_skip(unit))
        unit = make_unit(
            source="{0}", flags="auto-java-messageformat,ignore-java-format"
        )
        self.assertTrue(self.check.should_skip(unit))

    def test_quotes(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{0} string {1}",
                "'{1}' strin''g '{0}'",  # codespell:ignore
                False,
                self.unit,
            )
        )
        self.assertTrue(
            self.check.check_format(
                "{0} string {1}",
                "'{1}' strin''g '{0}",  # codespell:ignore
                False,
                self.unit,
            )
        )
        self.assertTrue(
            self.check.check_format(
                "{0} string {1}",
                "'{1}' strin'g '{0}'",  # codespell:ignore
                False,
                self.unit,
            )
        )

    def test_description(self) -> None:
        unit = make_unit(
            source="{0}''s brush is {1} centimeters tall",
            target="{0}'s brush is {1} centimeters tall",
            flags="java-format",
        )
        check = make_check(unit, self.check)
        self.assertEqual(
            str(self.check.get_description(check)),
            "You need to pair up an apostrophe with another one.",
        )


class QtFormatCheckTest(CheckTestCase):
    check = QtFormatCheck()
    flag = "qt-format"

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (self.flag, "%1string%2", [(0, 2, "%1"), (8, 10, "%2")])

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_simple_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%1 strins", "%1 string", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1 strins", "string", False, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%1 string", "%2 string", False, make_unit())
        )

    def test_reordered_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%1 string %2", "%2 string %1", False, make_unit())
        )

    def test_reused_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%1 string %1", "%1 string %1", False, make_unit())
        )


class QtPluralCheckTest(CheckTestCase):
    check = QtPluralCheck()
    flag = "qt-plural-format"

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (self.flag, "%Lnstring", [(0, 3, "%Ln")])

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_plural_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%n string(s)", "%n string", False, make_unit())
        )

    def test_plural_localized_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%Ln string(s)", "%Ln string", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%n string(s)", "string", False, make_unit())
        )


class RubyFormatCheckTest(CheckTestCase):
    check = RubyFormatCheck()
    flag = "ruby-format"

    def test_check_highlight(self) -> None:
        self.test_highlight = (self.flag, "%dstring%s", [(0, 2, "%d"), (8, 10, "%s")])
        super().test_check_highlight()

    def test_check_highlight_named(self) -> None:
        self.test_highlight = (
            self.flag,
            "%<int>dstring%<str>s",
            [(0, 7, "%<int>d"), (13, 20, "%<str>s")],
        )
        super().test_check_highlight()

    def test_check_highlight_named_template(self) -> None:
        self.test_highlight = (
            self.flag,
            "%{int}string%{str}",
            [(0, 6, "%{int}"), (12, 18, "%{str}")],
        )
        super().test_check_highlight()

    def test_check_highlight_complex_named_template(self) -> None:
        self.test_highlight = (
            self.flag,
            "%8.8{foo}string%+08.2<float>fstring",
            [(0, 9, "%8.8{foo}"), (15, 29, "%+08.2<float>f")],
        )
        super().test_check_highlight()

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%s string", "%s string", False, make_unit())
        )

    def test_space_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%d % string", "%d % other", False, make_unit())
        )

    def test_percent_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%d%% string", "%d%% string", False, make_unit())
        )

    def test_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%<name>s string", "%<name>s string", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "string", False, make_unit())
        )

    def test_missing_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%<name>s string", "string", False, make_unit())
        )

    def test_missing_named_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%<name>s string", "string", True, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s string", "%c string", False, make_unit())
        )

    def test_reordered_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%s %d string", "%d %s string", False, make_unit())
        )

    def test_wrong_named_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "%<name>s string", "%<jmeno>s string", False, make_unit()
            )
        )

    def test_reordered_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%<name>s %<foo>s string",
                "%<foo>s %<name>s string",
                False,
                make_unit(),
            )
        )

    def test_reordered_named_format_long(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%<count>d strings into %<languages>d languages %<percent>d%%",
                "%<languages>d dil içinde %<count>d satır %%%<percent>d",
                False,
                make_unit(),
            )
        )

    def test_formatting_named_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%+08.2<foo>f string", "%+08.2<foo>f string", False, make_unit()
            )
        )

    def test_missing_named_template_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%{name} string", "string", False, make_unit())
        )

    def test_missing_named_template_format_ignore(self) -> None:
        self.assertFalse(
            self.check.check_format("%{name} string", "string", True, make_unit())
        )

    def test_wrong_named_template_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "%{name} string", "%{jmeno} string", False, make_unit()
            )
        )

    def test_reordered_named_template_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%{name} %{foo} string", "%{foo} %{name} string", False, make_unit()
            )
        )

    def test_formatting_named_template_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%8.8{foo} string", "%8.8{foo} string", False, make_unit()
            )
        )

    def test_reordered_named_template_format_long(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%{count} strings into %{languages} languages %{percent}%%",
                "%{languages} dil içinde %{count} satır %%%{percent}",
                False,
                make_unit(),
            )
        )


class PluralTest(FixtureComponentTestCase):
    check = PythonFormatCheck()

    def do_check(
        self,
        sources: list[str],
        targets: list[str],
        translation: Translation,
        flags: str = "",
    ) -> bool:
        return self.check.check_target_unit(
            sources,
            targets,
            Unit(
                translation=translation,
                source=join_plural(sources),
                target=join_plural(targets),
                extra_flags=flags,
            ),
        )

    def test_arabic(self) -> None:
        arabic = Language.objects.get(code="ar")
        translation = Translation(
            language=arabic,
            plural=arabic.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        # Singular, correct format string
        self.assertFalse(self.do_check(["hello %s"], ["hell %s"], translation))
        # Singular, missing format string
        self.assertTrue(self.do_check(["hello %s"], ["hell"], translation))
        # Plural, correct format string
        self.assertFalse(self.do_check(["hello %s"] * 2, ["hell %s"] * 6, translation))
        # Plural, missing format string
        self.assertTrue(self.do_check(["hello %s"] * 2, ["hell"] * 6, translation))
        # Plural, correct format string (missing on single value plurals)
        self.assertFalse(
            self.do_check(
                ["hello %s"] * 2, ["hell"] * 3 + ["hello %s"] * 3, translation
            )
        )
        # Plural, missing format string on multi value plural
        self.assertTrue(
            self.do_check(
                ["hello %s"] * 2, ["hell"] * 4 + ["hello %s"] * 2, translation
            )
        )

    def test_arabic_strict(self) -> None:
        arabic = Language.objects.get(code="ar")
        translation = Translation(
            language=arabic,
            plural=arabic.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertTrue(
            self.do_check(
                ["hello %s"] * 2,
                ["hell"] * 3 + ["hello %s"] * 3,
                translation,
                "strict-format",
            )
        )
        self.assertFalse(
            self.do_check(
                ["hello %s"] * 2, ["hell %s"] * 6, translation, "strict-format"
            )
        )

    def test_non_format_singular_fa(self) -> None:
        czech = Language.objects.get(code="fa")
        translation = Translation(
            language=czech,
            plural=czech.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%d apples"],
                ["Jedno jablko", "%d jablka"],
                translation,
            )
        )
        translation = Translation(
            language=czech,
            plural=czech.plural,
            component=Component(
                file_format="aresource",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertTrue(
            self.do_check(
                ["One apple", "%d apples"],
                ["Jedno jablko", "%d jablka"],
                translation,
            )
        )

    def test_non_format_singular(self) -> None:
        czech = Language.objects.get(code="cs")
        translation = Translation(
            language=czech,
            plural=czech.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%d apples"],
                ["%d jablko", "%d jablka", "%d jablek"],
                translation,
            )
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%d apples"],
                ["Jedno jablko", "%d jablka", "%d jablek"],
                translation,
            )
        )
        self.assertTrue(
            self.do_check(
                ["One apple", "%d apples"],
                ["Jedno jablko", "jablka", "%d jablek"],
                translation,
            )
        )

    def test_non_format_singular_named(self) -> None:
        language = Language.objects.get(code="cs")
        translation = Translation(
            language=language,
            plural=language.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["%(count)s jablko", "%(count)s jablka", "%(count)s jablek"],
                translation,
            )
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["Jedno jablko", "%(count)s jablka", "%(count)s jablek"],
                translation,
            )
        )
        self.assertTrue(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["Jedno jablko", "jablka", "%(count)s jablek"],
                translation,
            )
        )

    def test_non_format_singular_named_be(self) -> None:
        language = Language.objects.get(code="be")
        translation = Translation(
            language=language,
            plural=language.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertTrue(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["Jedno jablko", "%(count)s jablka", "%(count)s jablek"],
                translation,
            )
        )

    def test_non_format_singular_named_kab(self) -> None:
        language = Language.objects.get(code="kab")
        translation = Translation(
            language=language,
            plural=language.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["Jedno jablko", "%(count)s jablka", "%(count)s jablek"],
                translation,
            )
        )

    def test_french_singular(self) -> None:
        language = Language.objects.get(code="fr")
        translation = Translation(
            language=language,
            plural=language.plural,
            component=Component(
                file_format="po",
                source_language=Language("en"),
                project=Project(),
            ),
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["Jedno jablko", "%(count)s jablek"],
                translation,
            )
        )
        self.assertFalse(
            self.do_check(
                ["%(count)s apple", "%(count)s apples"],
                ["%(count)s jablko", "%(count)s jablek"],
                translation,
            )
        )
        self.assertFalse(
            self.do_check(
                ["One apple", "%(count)s apples"],
                ["%(count)s jablko", "%(count)s jablek"],
                translation,
            )
        )
        self.assertFalse(
            self.do_check(
                ["%(count)s apple", "%(count)s apples"],
                ["Jedno jablko", "%(count)s jablek"],
                translation,
            )
        )


class I18NextInterpolationCheckTest(CheckTestCase):
    check = I18NextInterpolationCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "i18next-interpolation",
            "{{foo}} string {{bar}}",
            [(0, 7, "{{foo}}"), (15, 22, "{{bar}}")],
        )

    def test_unterminated_interpolations(self) -> None:
        for opener, valid in (("{{", "{{value}}"), ("$t(", "$t(value)")):
            with self.subTest(opener=opener):
                malformed = opener * 12000
                self.assertEqual(self.check.extract_matches(malformed), [])
                self.assertEqual(self.check.extract_matches(valid + malformed), [valid])

    def test_nesting_inside_interpolation(self) -> None:
        source = "{{" + "$t(" * 8000 + "}}\n)"
        self.assertEqual(
            self.check.extract_matches(source), [source.split("\n", maxsplit=1)[0]]
        )

    def test_many_valid_interpolations(self) -> None:
        count = 80_000
        self.assertEqual(self.check.extract_matches("{{x}}" * count), ["{{x}}"] * count)

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{{foo}} string", "{{foo}} string", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "{{ foo }} string", "{{ foo }} string", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "{{ foo }} string", "{{foo}} string", False, make_unit()
            )
        )

    def test_nesting(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "$t(bar) string", "$t(bar) other", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "$t( bar ) string", "$t( bar ) other", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "$t( bar ) string", "$t(bar) other", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{{foo}} string", "string", False, make_unit())
        )

    def test_missing_nesting(self) -> None:
        self.assertTrue(
            self.check.check_format("$t(bar) string", "other", False, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "{{foo}} string", "{{bar}} string", False, make_unit()
            )
        )


class ESTemplateLiteralsCheckTest(CheckTestCase):
    check = ESTemplateLiteralsCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "es-format",
            "${foo} string ${bar}",
            [(0, 6, "${foo}"), (14, 20, "${bar}")],
        )

    def test_unterminated_templates(self) -> None:
        malformed = ("${" + "a" * 98) * 400
        self.assertEqual(self.check.extract_matches(malformed), [])
        self.assertEqual(self.check.extract_matches("${valid}" + malformed), ["valid"])

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "${foo} string", "${foo} string", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "${ foo } string", "${ foo } string", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "${ foo } string", "${foo} string", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("${foo} string", "string", False, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "${foo} string", "${bar} string", False, make_unit()
            )
        )

    def test_description(self) -> None:
        unit = make_unit(
            source="${foo}",
            target="${bar}",
            flags="es-format",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following format strings are missing:
            <span class="hlcheck" data-value="${foo}">${foo}</span>
            <br />
            The following format strings are extra:
            <span class="hlcheck" data-value="${bar}">${bar}</span>
            """,
        )


class PercentPlaceholdersCheckTest(CheckTestCase):
    check = PercentPlaceholdersCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "percent-placeholders",
            "%foo% string %bar%",
            [(0, 5, "%foo%"), (13, 18, "%bar%")],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%foo% string", "%foo% string", False, make_unit())
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%foo% string", "string", False, make_unit())
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%foo% string", "%bar% string", False, make_unit())
        )


class VueFormattingCheckTest(CheckTestCase):
    check = VueFormattingCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "vue-format",
            "{foo} string %{bar}",
            [(0, 5, "{foo}"), (13, 19, "%{bar}")],
        )

    def test_unterminated_braces_keep_linked_messages(self) -> None:
        malformed = ("{" + "a" * 98) * 400
        self.assertEqual(self.check.extract_matches(malformed), [])
        self.assertEqual(
            self.check.extract_matches("{valid}" + malformed + " @:linked"),
            ["{valid}", "@:linked"],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%{foo} string", "%{foo} string", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format("{foo} string", "{foo} string", False, make_unit())
        )
        self.assertFalse(
            self.check.check_format(
                "@.lower:message.homeAddress string",
                "@.lower:message.homeAddress string",
                False,
                make_unit(),
            )
        )
        self.assertFalse(
            self.check.check_format(
                "@:message.the_world string",
                "@:message.the_world string",
                False,
                make_unit(),
            )
        )
        self.assertFalse(
            self.check.check_format(
                "@:(message.dio) string", "@:(message.dio) string", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%{foo} string", "string", False, make_unit())
        )
        self.assertTrue(
            self.check.check_format("{foo} string", "string", False, make_unit())
        )
        self.assertTrue(
            self.check.check_format(
                "@.lower:message.homeAddress string", "string", False, make_unit()
            )
        )
        self.assertTrue(
            self.check.check_format(
                "@:message.the_world string", "string", False, make_unit()
            )
        )
        self.assertTrue(
            self.check.check_format(
                "@:(message.dio) string", "string", False, make_unit()
            )
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "%{foo} string", "%{bar} string", False, make_unit()
            )
        )
        self.assertTrue(
            self.check.check_format("{foo} string", "{bar} string", False, make_unit())
        )


class AutomatticComponentsCheckTest(CheckTestCase):
    check = AutomatticComponentsCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            "automattic-components-format",
            "{{ strong }} hello, world {{/strong}}, {{ languages /}}",
            [
                (0, 12, "{{ strong }}"),
                (26, 37, "{{/strong}}"),
                (39, 55, "{{ languages /}}"),
            ],
        )

    def test_no_format(self) -> None:
        self.assertFalse(
            self.check.check_format("strins", "string", False, make_unit())
        )

    def test_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "{{foo}} string {{/foo}}", "{{foo}} string {{/foo}}", False, make_unit()
            )
        )
        self.assertFalse(
            self.check.check_format(
                "{{foo/}} string", "{{foo/}} string", False, make_unit()
            )
        )

    def test_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("{{foo}} string", "string", False, make_unit())
        )
        self.assertTrue(
            self.check.check_format(
                "{{foo}} string {{/foo}}", "{{foo}} string", False, make_unit()
            )
        )

    def test_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "{{foo}} string {{/foo}}", "{{foo}} string {{/bar}}", False, make_unit()
            )
        )
        self.assertTrue(
            self.check.check_format(
                "{{foo/}} string", "{{baz/}} string", False, make_unit()
            )
        )


class MultipleUnnamedFormatsCheckTestCase(SimpleTestCase):
    check = MultipleUnnamedFormatsCheck()

    def test_none_flag(self) -> None:
        self.assertFalse(self.check.check_source(["text"], make_unit()))

    def test_none_format(self) -> None:
        self.assertFalse(self.check.check_source(["text"], make_unit(flags="c-format")))

    def test_good(self) -> None:
        self.assertFalse(
            self.check.check_source(["%1$s %2$s"], make_unit(flags="c-format"))
        )

    def test_bad_c(self) -> None:
        self.assertTrue(self.check.check_source(["%s %s"], make_unit(flags="c-format")))

    def test_bad_python(self) -> None:
        self.assertTrue(
            self.check.check_source(["{} {}"], make_unit(flags="python-brace-format"))
        )

    def test_bad_cpp(self) -> None:
        for flags in ("cpp-format", "c++-format", "cpp-format,c++-format"):
            for source in ("{} {}", "{:d} {:s}"):
                with self.subTest(flags=flags, source=source):
                    self.assertTrue(
                        self.check.check_source([source], make_unit(flags=flags))
                    )

    def test_good_cpp(self) -> None:
        for flags in ("cpp-format", "c++-format", "cpp-format,c++-format"):
            for source in (
                "{0} {1}",
                "{0:d} {1:s}",
                "{}",
                "{:d}",
                "{{}} {}",
                "{{}} {{}}",
            ):
                with self.subTest(flags=flags, source=source):
                    self.assertFalse(
                        self.check.check_source([source], make_unit(flags=flags))
                    )

    def test_good_multi_format(self) -> None:
        self.assertFalse(
            self.check.check_source(
                ["Test %s"], make_unit(flags="c-format,python-format")
            )
        )

    def test_good_brace_format(self) -> None:
        self.assertFalse(
            self.check.check_source(
                ["Recognition {progress}% ({current_job}/{total_jobs})"],
                make_unit(flags="python-brace-format"),
            )
        )

    def test_bad_brace_format(self) -> None:
        self.assertTrue(
            self.check.check_source(
                ["Recognition {}% ({}/{})"], make_unit(flags="python-brace-format")
            )
        )


class ObjCFormatCheckTest(CFormatCheckTest):
    check: BaseFormatCheck = ObjCFormatCheck()
    flag = "objc-format"

    def setUp(self) -> None:
        super().setUp()
        self.test_highlight = (
            self.flag,
            "%@string%d",
            [(0, 2, "%@"), (8, 10, "%d")],
        )

    def test_objc_at_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%@ string", "%@ string", False, make_unit())
        )

    def test_objc_positional_at_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%1$@ %2$d string", "%1$@ %2$d string", False, make_unit()
            )
        )

    def test_objc_reorder_at_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%1$@ %2$@ string", "%2$@ %1$@ string", False, make_unit()
            )
        )

    def test_objc_missing_at_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%@ string", "string", False, make_unit())
        )

    def test_objc_added_at_format(self) -> None:
        self.assertTrue(
            self.check.check_format("string", "%@ string", False, make_unit())
        )

    def test_objc_wrong_at_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%@ string", "%d string", False, make_unit())
        )

    def test_objc_stringsdict_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%#@count@ string", "%#@count@ string", False, make_unit()
            )
        )

    def test_objc_stringsdict_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format(
                "%#@count@ string", "%#@total@ string", False, make_unit()
            )
        )

    def test_objc_stringsdict_missing_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%#@count@ string", "string", False, make_unit())
        )

    def test_objc_stringsdict_reorder_format(self) -> None:
        self.assertFalse(
            self.check.check_format(
                "%#@apples@ and %#@oranges@",
                "%#@oranges@ and %#@apples@",
                False,
                make_unit(),
            )
        )

    def test_objc_zd_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%zd items", "%zd items", False, make_unit())
        )

    def test_objc_zd_wrong_format(self) -> None:
        self.assertTrue(
            self.check.check_format("%zd items", "%d items", False, make_unit())
        )

    def test_objc_tu_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%tu items", "%tu items", False, make_unit())
        )

    def test_objc_lf_format(self) -> None:
        self.assertFalse(
            self.check.check_format("%Lf value", "%Lf value", False, make_unit())
        )
