# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for markup quality checks."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

from django.contrib.admindocs.utils import docutils_is_available
from django.test import SimpleTestCase
from docutils.nodes import Text, substitution_reference
from docutils.nodes import target as docutils_target

from weblate.checks.markup import (
    BBCODE_TOKEN,
    MAX_RST_CHECK_LENGTH,
    XML_MATCH,
    AsciiDocMarkupCheck,
    BBCodeCheck,
    MarkdownLinkCheck,
    MarkdownRefLinkCheck,
    MarkdownSyntaxCheck,
    RSTComplexityError,
    RSTReferencesCheck,
    RSTSyntaxCheck,
    SafeHTMLCheck,
    URLCheck,
    XMLCharsAroundTagsCheck,
    XMLTagsCheck,
    XMLValidityCheck,
    extract_asciidoc_markup,
    extract_bbcode_pairs,
    extract_rst_references,
    has_changed_placeholder_attributes,
    parse_rst_explicit_title,
    strip_entities,
    validate_rst_snippet,
)
from weblate.checks.tests.test_checks import CheckTestCase
from weblate.trans.autofixes.chars import PunctuationSpacing
from weblate.trans.tests.factories import make_check, make_unit
from weblate.utils.html import HTMLTag, MarkdownSyntax
from weblate.utils.regex import regex_finditer

if TYPE_CHECKING:
    from collections.abc import Iterator

    import regex


class MarkupEligibilityTest(SimpleTestCase):
    def test_plain_text_skips_bbcode_scan(self) -> None:
        with patch("weblate.checks.markup.BBCODE_TOKEN") as pattern:
            self.assertEqual(extract_bbcode_pairs("Plain text"), [])
            pattern.finditer.assert_not_called()

    def test_plain_source_skips_markdown_link_scan(self) -> None:
        for check, name in (
            (MarkdownLinkCheck(), "MD_LINK"),
            (MarkdownRefLinkCheck(), "MD_REFLINK"),
        ):
            with (
                self.subTest(check=check.check_id),
                patch(f"weblate.checks.markup.{name}") as pattern,
            ):
                self.assertFalse(
                    check.check_single("Plain text", "Translation", make_unit())
                )
                pattern.findall.assert_not_called()


class BBCodeCheckTest(CheckTestCase):
    check = BBCodeCheck()

    def test_unterminated_tags(self) -> None:
        malformed = "[url=" * 5000
        self.assertEqual(list(BBCODE_TOKEN.finditer(malformed)), [])

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = ("[a]string[/a]", "[a]string[/a]", "bbcode-text")
        self.test_failure_1 = ("[a]string[/a]", "[b]string[/b]", "bbcode-text")
        self.test_failure_2 = ("[a]string[/a]", "string", "bbcode-text")
        self.test_ignore_check = ("[a]string[/a]", "[a]string[/a]", "")
        self.test_highlight = (
            "bbcode-text",
            "[a]string[/a]",
            [(0, 3, "[a]"), (9, 13, "[/a]")],
        )

    def test_parameterized_url(self) -> None:
        self.do_test(
            False,
            (
                "[url=https://weblate.org]Weblate[/url]",
                "[url=https://weblate.org]Weblate[/url]",
                "bbcode-text",
            ),
        )
        self.do_test(
            True,
            (
                "[url=https://weblate.org]Weblate[/url]",
                "Weblate",
                "bbcode-text",
            ),
        )

    def test_parameterized_codeblock(self) -> None:
        self.do_test(
            False,
            (
                "[codeblock lang=csharp]print()[/codeblock]",
                "[codeblock lang=csharp]print()[/codeblock]",
                "bbcode-text",
            ),
        )

    def test_multiline_block(self) -> None:
        self.do_test(
            False,
            (
                "[custom]My\nString[/custom]",
                "[custom]My\nString[/custom]",
                "bbcode-text",
            ),
        )
        self.do_test(
            True,
            (
                "[custom]My\nString[/custom]",
                "My\nString",
                "bbcode-text",
            ),
        )

    def test_parameterized_highlight(self) -> None:
        source = "[url=https://weblate.org]Weblate[/url]"
        unit = make_unit(
            None,
            "bbcode-text",
            self.default_lang,
            source=source,
        )
        highlights = list(self.check.check_highlight(source, unit))
        self.assertEqual(
            [
                (highlight.start, highlight.end, highlight.text)
                for highlight in highlights
            ],
            [
                (0, 25, "[url=https://weblate.org]"),
                (32, 38, "[/url]"),
            ],
        )

    def test_nested_parameterized(self) -> None:
        self.do_test(
            False,
            (
                "[url=x][b]bold[/b][/url]",
                "[url=x][b]bold[/b][/url]",
                "bbcode-text",
            ),
        )
        self.do_test(
            True,
            (
                "[url=x][b]bold[/b][/url]",
                "[url=x]bold[/url]",
                "bbcode-text",
            ),
        )

    def test_reordered_nested_tags(self) -> None:
        self.do_test(
            True,
            ("[b][i]text[/i][/b]", "[i][b]text[/b][/i]", "bbcode-text"),
        )
        self.do_test(
            True,
            ("[b][i]text[/i][/b]", "[b][/b][i]text[/i]", "bbcode-text"),
        )

    def test_reordered_sibling_tags(self) -> None:
        self.do_test(
            False,
            ("[b]bold[/b] [i]italic[/i]", "[i]italic[/i] [b]bold[/b]", "bbcode-text"),
        )

    def test_nested_highlight(self) -> None:
        source = "[url=x][b]bold[/b][/url]"
        unit = make_unit(
            None,
            "bbcode-text",
            self.default_lang,
            source=source,
        )
        highlights = list(self.check.check_highlight(source, unit))
        self.assertEqual(
            [
                (highlight.start, highlight.end, highlight.text)
                for highlight in highlights
            ],
            [
                (0, 7, "[url=x]"),
                (18, 24, "[/url]"),
                (7, 10, "[b]"),
                (14, 18, "[/b]"),
            ],
        )

    def test_parameterized_closer_ignored(self) -> None:
        self.do_test(
            True,
            (
                "[url]Weblate[/url]",
                "[url]Weblate[/url=https://weblate.org]",
                "bbcode-text",
            ),
        )

    def test_literal_bracket_before_tag(self) -> None:
        self.do_test(
            True,
            ("[[b]bold[/b]]", "[bold]", "bbcode-text"),
        )

    def test_mismatched_nesting(self) -> None:
        pairs = extract_bbcode_pairs("[a][b][a]text[/b][/a]")
        self.assertEqual(
            [(opener.group(), closer.group()) for opener, closer in pairs],
            [("[a]", "[/a]"), ("[b]", "[/b]")],
        )

    def test_many_unmatched_closers(self) -> None:
        source = "".join(f"[tag{i}]" for i in range(5000))
        source += "".join(f"[/missing{i}]" for i in range(5000))
        self.assertEqual(extract_bbcode_pairs(source), [])


class XMLValidityCheckTest(CheckTestCase):
    check = XMLValidityCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = ("<a>string</a>", "<a>string</a>", "xml-text")
        self.test_good_none = ("string", "string", "")
        self.test_good_ignore = ("<http://weblate.org/>", "<http://weblate.org/>", "")
        self.test_failure_1 = ("<a>string</a>", "<a>string</b>", "xml-text")
        self.test_failure_2 = ("<a>string</a>", "<a>string", "")
        self.test_failure_3 = ("<a>string</a>", "<b>string</a>", "xml-text")

    def test_unicode(self) -> None:
        self.do_test(False, ("<a>zkouška</a>", "<a>zkouška</a>", ""))

    def test_not_well_formed(self) -> None:
        self.do_test(
            True, ("<emphasis>1st</emphasis>", "<emphasis>not</ emphasis>", "")
        )
        self.do_test(
            True, ("<emphasis>2nd</emphasis>", "<emphasis>not< /emphasis>", "")
        )

    def test_safe_html(self) -> None:
        self.do_test(True, ("<br />", "<br>", ""))
        self.do_test(False, ("<br />", "<br>", "safe-html"))

    def test_root(self) -> None:
        self.do_test(
            False,
            (
                '<?xml version="1.0" encoding="UTF-8"?><b>test</b>',
                '<?xml version="1.0" encoding="UTF-8"?><b>test</b>',
                "",
            ),
        )
        self.do_test(
            True,
            (
                '<?xml version="1.0" encoding="UTF-8"?><b>test</b>',
                '<?xml version="1.0" encoding="UTF-8"?><b>test',
                "",
            ),
        )

    def test_html(self) -> None:
        self.do_test(False, ("This is<br>valid HTML", "Toto je<br>platne HTML", ""))

    def test_skip_mixed(self) -> None:
        self.do_test(
            False,
            (
                ["<emphasis>1st</emphasis>", "<invalid>"],
                "<emphasis>not</ emphasis>",
                "",
            ),
        )

    def test_nonxml(self) -> None:
        self.do_test(False, ("Source", "<<target>>", ""))


class XMLTagsCheckTest(CheckTestCase):
    check = XMLTagsCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = ("<a>string</a>", "<a>string</a>", "")
        self.test_failure_1 = ("<a>string</a>", "<b>string</b>", "")
        self.test_failure_2 = ("<a>string</a>", "string", "")
        self.test_highlight = (
            "",
            '<b><a href="foo&lt;">bar&copy;</a></b>',
            [
                (0, 3, "<b>"),
                (3, 21, '<a href="foo&lt;">'),
                (30, 34, "</a>"),
                (34, 38, "</b>"),
                (24, 30, "&copy;"),
            ],
        )

    def test_unicode(self) -> None:
        self.do_test(False, ("<a>zkouška</a>", "<a>zkouška</a>", ""))

    def test_attributes(self) -> None:
        self.do_test(False, ('<a href="#">a</a>', '<a href="other">z</a>', ""))
        self.do_test(
            True, ('<a href="#">a</a>', '<a href="#" onclick="alert()">z</a>', "")
        )

    def test_root(self) -> None:
        self.do_test(
            False,
            (
                '<?xml version="1.0" encoding="UTF-8"?><b>test</b>',
                '<?xml version="1.0" encoding="UTF-8"?><b>test</b>',
                "",
            ),
        )
        self.do_test(
            True,
            (
                '<?xml version="1.0" encoding="UTF-8"?><b>test</b>',
                '<?xml version="1.0" encoding="UTF-8"?><a>test</a>',
                "",
            ),
        )


class XMLCharsAroundTagsCheckTest(CheckTestCase):
    check = XMLCharsAroundTagsCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = ("<a>string</a>", "<a>string</a>", "")
        self.test_good_none = ("string", "string", "")
        self.test_failure_1 = ("<a>string</a>", "<a> string</a>", "")
        self.test_failure_2 = ("<a> string</a>", "<a>string</a>", "")
        self.test_failure_3 = ("<a>string</a>", "<a>string </a>", "")
        self.test_failure_4 = ("<a>string </a>", "<a>string</a>", "")

    def test_outside_of_tags(self) -> None:
        self.do_test(True, ("b <a>c</a>", "b<a>c</a>", ""))
        self.do_test(True, ("b<a>c</a>", "!<a>c</a>", ""))
        self.do_test(False, ("b<a>c</a>", "<a>c</a>", ""))
        self.do_test(False, ("<a>c</a>b", "<a>c</a>", ""))

    def test_multiple_tags(self) -> None:
        self.do_test(False, ("<a><b>c</b></a>", "<a><b>d</b></a>", ""))
        self.do_test(True, ("c<a>d</a>e<b>f</b>g", "c<a>d</a> <b>f</b>g", ""))

    def test_special_chars(self) -> None:
        self.do_test(False, ("<a> ! </a>", "<a>!</a>", ""))
        self.do_test(False, ('"b <a>c</a>d"', '"<a>c</a>b d"', ""))
        self.do_test(True, ('"b<a>c</a>d"', '"<a>c</a>b d"', ""))

    def test_unicode(self) -> None:
        self.do_test(False, ("š<a>c</a>", "b<a>c</a>", ""))
        self.do_test(True, ("š <a>c</a>", "b<a>c</a>", ""))
        self.do_test(False, ("š<a>š</a>š", "b<a>b</a>b", ""))
        self.do_test(False, ("<a>š</a>", "<a>ü</a>", ""))
        self.do_test(True, ("<a>!</a>", "<a>š</a>", ""))

    def test_flags(self) -> None:
        self.do_test(False, ("<a> b</a>", "<a>b</a>", "safe-html"))
        self.do_test(True, ("<a> b</a>", "<a>b</a>", "xml-text"))

    def test_arabic_waw(self) -> None:
        # Arabic Waw "و" (and) is a conjunction that commonly attaches directly
        # to the adjacent word without a space — should not be flagged
        self.do_test(
            False,
            ("and <a>updates</a>", "و<a>التحديثات</a>", ""),
        )
        # Waw after a closing tag should also not flag
        self.do_test(
            False,
            ("<a>updates</a> and", "<a>التحديثات</a>و", ""),
        )
        # Other Arabic letters adjacent to tags should still flag
        self.do_test(
            True,
            ("text <a>word</a>", "نص<a>كلمة</a>", ""),
        )
        # Punctuation vs Waw should still flag
        self.do_test(
            True,
            (".<a>word</a>", "و<a>كلمة</a>", ""),
        )


class MarkdownRefLinkCheckTest(CheckTestCase):
    check = MarkdownRefLinkCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = ("[a][a1]", "[b][a1]", "md-text")
        self.test_good_none = ("string", "string", "md-text")
        self.test_good_flag = ("[a][a1]", "[b][a2]", "")
        self.test_failure_1 = ("[a][a1]", "[b][a2]", "md-text")


class MarkdownLinkCheckTest(CheckTestCase):
    check = MarkdownLinkCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = (
            "[Use Weblate](https://weblate.org/)",
            "[Použij Weblate](https://weblate.org/)",
            "md-text",
        )
        self.test_good_none = ("string", "string", "md-text")
        self.test_failure_1 = (
            "[Use Weblate](https://weblate.org/)",
            "[Použij Weblate]",
            "md-text",
        )
        self.test_failure_2 = (
            "[Use Weblate](https://weblate.org/)",
            "[Použij Weblate] (https://weblate.org/)",
            "md-text",
        )
        self.test_failure_3 = (
            "[Use Weblate](../demo/)",
            "[Použij Weblate](https://example.com/)",
            "md-text",
        )

    def test_template(self) -> None:
        self.do_test(
            False,
            (
                "[translate]({{ site.baseurl }}/docs/Translation/) here",
                "Die [übersetzen]({{ site.baseurl }}/docs/Translation/)",
                "md-text",
            ),
        )

    def test_nested_image_preserves_outer_relative_link(self) -> None:
        self.do_test(
            True,
            (
                "[![alt](image.png)](./page)",
                "[![alt](image.png)](https://example.com/)",
                "md-text",
            ),
        )

    def test_angle_destination_with_parentheses(self) -> None:
        self.do_test(
            True,
            (
                '[Link](<./a(b)> "Title")',
                '[Link](<https://example.com/> "Title")',
                "md-text",
            ),
        )

    def test_title(self) -> None:
        self.do_test(
            True,
            (
                '[Weblate](https://weblate.org/ "Translation platform")',
                '[Weblate](https://weblate.org/ "Translation platform")',
                "md-text",
            ),
        )
        self.do_test(
            False,
            (
                '[Weblate](https://weblate.org/ "Translation platform")',
                '[Weblate](https://weblate.org/ "Localized platform")',
                "md-text",
            ),
        )

    def test_title_delimiters(self) -> None:
        for opening, closing in (("'", "'"), ('"', '"'), ("(", ")")):
            for target_title, expected in (
                ("Translation platform", True),
                ("Localized platform", False),
            ):
                with self.subTest(opening=opening, target_title=target_title):
                    self.do_test(
                        expected,
                        (
                            f"[Weblate](https://weblate.org/ {opening}Translation platform{closing})",
                            f"[Weblate](https://weblate.org/ {opening}{target_title}{closing})",
                            "md-text",
                        ),
                    )

    def test_title_exemptions(self) -> None:
        for title, flags, lang in (
            ("Linux", "md-text", "de"),
            ("{name}", "md-text", "de"),
            ("Translation platform", "md-text", "en_GB"),
            ("Translation platform", "md-text", "en"),
            ("Translation platform", "md-text", "ia"),
            ("Translation platform", "md-text, ignore-same", "de"),
        ):
            with self.subTest(title=title, flags=flags, lang=lang):
                self.do_test(
                    False,
                    (
                        f'[Link](https://example.com "{title}")',
                        f'[Odkaz](https://example.com "{title}")',
                        flags,
                    ),
                    lang=lang,
                )

    def test_title_presence(self) -> None:
        for source, target in (
            (
                '[Help](https://example.com "Translation platform")',
                "[Hilfe](https://example.com)",
            ),
            (
                "[Help](https://example.com)",
                '[Hilfe](https://example.com "Hilfe öffnen")',
            ),
        ):
            with self.subTest(source=source):
                self.do_test(True, (source, target, "md-text"))

    def test_title_correspondence(self) -> None:
        source = '[Kind](https://example.com/kind "Kind") [Art](https://example.com/art "Art")'
        for target in (
            '[Art](https://example.com/kind "Art") [Kunst](https://example.com/art "Kunst")',
            '[Kunst](https://example.com/art "Kunst") [Art](https://example.com/kind "Art")',
            '[Art](https://example.de/kind "Art") [Kunst](https://example.de/art "Kunst")',
        ):
            with self.subTest(target=target):
                self.do_test(False, (source, target, "md-text"), lang="de")

    def test_title_reordered_links(self) -> None:
        source = '[Help](#help "Translation platform") [Example](#example)'
        for target, expected in (
            ('[Beispiel](#example) [Hilfe](#help "Hilfe öffnen")', False),
            ('[Beispiel](#example) [Hilfe](#help "Translation platform")', True),
            ('[Beispiel](#example "Hilfe öffnen") [Hilfe](#help)', True),
        ):
            with self.subTest(target=target):
                self.do_test(expected, (source, target, "md-text"), lang="de")

    def test_spacing(self) -> None:
        self.do_test(
            True,
            (
                "[My Home Page](http://example.com)",
                "[Moje stránka] (http://example.com)",
                "md-text",
            ),
        )

    def test_fixup(self) -> None:
        unit = make_unit(
            source="[My Home Page](http://example.com)",
            target="[Moje stránka] (http://example.com)",
        )

        self.assertEqual(self.check.get_fixup(unit), [("regex", r"\] +\(", "](", "u")])

        unit = make_unit(
            source="[My Home Page](http://example.com)",
            target="[Moje stránka]",
        )

        self.assertIsNone(self.check.get_fixup(unit))

    def test_multiple_ordered(self) -> None:
        self.do_test(
            False,
            (
                "[Weblate](#weblate) has an [example]({{example}}) for illustrating the usage of [Weblate](#weblate)",
                "Ein [Beispiel]({{example}}) in [Webspät](#weblate) illustriert die Verwendung von [Webspät](#weblate)",  # codespell:ignore
                "md-text",
            ),
        )

        self.do_test(
            True,
            (
                "[Weblate](#weblate) has an [example]({{example}}) for illustrating the usage of [Weblate](#weblate)",
                "Ein [Beispiel]({{example}}) in [Webspät](#weblate) illustriert die Verwendung von [Webspät](#Webspät)",  # codespell:ignore
                "md-text",
            ),
        )
        self.do_test(
            True,
            (
                "[Weblate](#weblate) has an [example]({{example}}) for illustrating the usage of [Weblate](#weblate)",
                "Ein [Beispiel]({{example}}) in [Webspät](#weblate) illustriert die Verwendung von Webspät",  # codespell:ignore
                "md-text",
            ),
        )

    def test_url(self) -> None:
        self.do_test(
            False,
            (
                "See <https://weblate.org/>",
                "Viz <https://weblate.org/>",
                "md-text",
            ),
        )
        self.do_test(
            True,
            (
                "See <https://weblate.org/>",
                "Viz <https:>",
                "md-text",
            ),
        )

    def test_email(self) -> None:
        self.do_test(
            False,
            (
                "See <noreply@weblate.org>",
                "Viz <noreply@weblate.org>",
                "md-text",
            ),
        )
        self.do_test(
            True,
            (
                "See <noreply@weblate.org>",
                "Viz <noreply>",
                "md-text",
            ),
        )


class MarkdownSyntaxCheckTest(CheckTestCase):
    check = MarkdownSyntaxCheck()

    def setUp(self) -> None:
        super().setUp()
        self.test_good_matching = ("**string**", "**string**", "md-text")
        self.test_good_none = ("string", "string", "md-text")
        self.test_good_flag = ("**string**", "string", "")
        self.test_failure_1 = ("**string**", "*string*", "md-text")
        self.test_failure_2 = ("~~string~~", "*string*", "md-text")
        self.test_failure_3 = ("_string_", "*string*", "md-text")
        self.test_highlight = (
            "md-text",
            "**string** ~~strike~~ `code` <https://weblate.org> <noreply@weblate.org>",
            [
                (0, 2, "**"),
                (8, 10, "**"),
                (11, 13, "~~"),
                (19, 21, "~~"),
                (22, 23, "`"),
                (27, 28, "`"),
                (29, 30, "<"),
                (49, 50, ">"),
                (51, 52, "<"),
                (71, 72, ">"),
            ],
        )

    def test_timeout_reports_check_failure(self) -> None:
        for source, target, timed_out in (
            ("**source**", "plain", "**source**"),
            ("plain", "**target**", "**target**"),
        ):
            unit = make_unit(source=source, target=target, flags="md-text")

            def matches(
                pattern: regex.Pattern,
                text: str,
                *,
                concurrent: bool = False,
                timed_out: str = timed_out,
            ) -> Iterator[regex.Match]:
                if text == timed_out:
                    raise TimeoutError
                yield from regex_finditer(pattern, text, concurrent=concurrent)

            with (
                self.subTest(timed_out=timed_out),
                patch("weblate.utils.html.regex_finditer", side_effect=matches),
            ):
                result = self.check.check_single(source, target, unit)
                self.assertIsInstance(result, dict)
                assert isinstance(result, dict)
                self.assertIn("time limit", result["errors"][0])
                self.assertTrue(self.check.check_target_unit([source], [target], unit))
                self.assertIn(
                    "time limit",
                    str(self.check.get_description(make_check(unit, self.check))),
                )

    def test_plural_timeout_description(self) -> None:
        sources = ["**source**", "sources"]
        targets = ["**target**", "targets"]
        unit = make_unit(source=sources, target=targets, flags="md-text")
        with patch("weblate.utils.html.regex_finditer", side_effect=TimeoutError):
            self.assertTrue(self.check.check_target_unit(sources, targets, unit))
            self.assertIn(
                "time limit",
                str(self.check.get_description(make_check(unit, self.check))),
            )

    def test_timeout_discards_highlighting(self) -> None:
        unit = make_unit(flags="md-text")
        with patch("weblate.utils.regex.REGEX_TIMEOUT", 0):
            self.assertEqual(
                list(
                    self.check.check_highlight(
                        "**bold** `code` <https://example.com>", unit
                    )
                ),
                [],
            )

    def test_timeout_discards_partial_highlighting(self) -> None:
        def partial_syntax() -> Iterator[MarkdownSyntax]:
            yield MarkdownSyntax(0, 8, "**")
            raise TimeoutError

        with patch(
            "weblate.checks.markup.iter_markdown_syntax", return_value=partial_syntax()
        ):
            self.assertEqual(
                list(
                    self.check.check_highlight("**bold**", make_unit(flags="md-text"))
                ),
                [],
            )

    def test_unrelated_errors_are_not_hidden(self) -> None:
        unit = make_unit(flags="md-text")
        with patch(
            "weblate.utils.html.regex_finditer", side_effect=ValueError("broken scan")
        ):
            with self.assertRaisesMessage(ValueError, "broken scan"):
                self.check.check_single("**source**", "plain", unit)
            with self.assertRaisesMessage(ValueError, "broken scan"):
                list(self.check.check_highlight("**source**", unit))

    def test_code_span_delimiter(self) -> None:
        self.do_test(True, ("`code`", "``code``", "md-text"))

    def test_code_span_in_autolink(self) -> None:
        self.do_test(
            False,
            (
                "<https://example.com/`path`>",
                "<https://example.com/path>",
                "md-text",
            ),
        )

    def test_partially_escaped_code_span(self) -> None:
        self.do_test(True, (r"\``{danger}`", "{danger}", "md-text"))

    def test_incomplete_code_span(self) -> None:
        for length in (400, 800, 1600, 100_000):
            with self.subTest(length=length):
                self.do_test(False, ("", "`" * length + "X", "md-text"))


class URLCheckTest(CheckTestCase):
    check = URLCheck()

    def setUp(self) -> None:
        super().setUp()
        url = "https://weblate.org/"
        self.test_good_matching = (url, url, "url")
        self.test_good_none = (url, url, "url")
        self.test_good_flag = ("string", "string", "")
        self.test_failure_1 = (url, "https:weblate.org/", "url")
        self.test_failure_2 = (url, "weblate.org/", "url")
        self.test_failure_3 = (url, "weblate", "url")


class SafeHTMLCheckTest(CheckTestCase):
    def test_unclosed_formatting_is_unsafe(self) -> None:
        target = "".join(f"<b {number}><p>" for number in range(1000))
        self.do_test(True, ("<b>text</b>", target, "safe-html"))
        self.do_test(False, (target, "text", "auto-safe-html"))

    check = SafeHTMLCheck()

    def setUp(self) -> None:
        super().setUp()
        safe = '<a href="https://weblate.org/">link</a>'
        self.test_good_matching = (safe, safe, "safe-html")
        self.test_good_none = ("string", "string", "safe-html")
        self.test_good_flag = ("string", "string", "")
        self.test_failure_1 = (safe, '<a href="javascript:foo()">link</a>', "safe-html")
        self.test_failure_2 = (safe, '<a href="#" onclick="x()">link</a>', "safe-html")
        self.test_failure_3 = (safe, '<iframe src="xxx"></iframe>', "safe-html")

    def test_equivalent_html_character_references(self) -> None:
        source = (
            "Copyright &copy; 2001 - %(current_year)s, "
            "Michal Čihař. All rights reserved. "
        )
        for flag in ("safe-html", "auto-safe-html"):
            for reference in ("&copy;", "&#169;", "&#xA9;", "&#00000000169;", "©"):
                with self.subTest(flag=flag, reference=reference):
                    target = (
                        f"Copyright {reference} 2001 - %(current_year)s, "
                        "Michal Čihař. Všechna práva vyhrazena."
                    )
                    self.do_test(False, (source, target, flag))
                    self.do_test(False, (source.replace("&copy;", "©"), target, flag))

    def test_character_references_preserve_html_checks(self) -> None:
        source = '<a href="%(url)s">link</a>'
        for flag in ("safe-html", "auto-safe-html"):
            for target, expected in (
                ('<a href="%(url)s">&lt;br&gt; &copy; &#65;</a>', False),
                ('<a href="%(url)s">&amp;copy; &copy;</a>', False),
                ('<a href="%(url)s"><b>&copy;</b></a>', True),
                ('<a href="%(url)s" onclick="">&copy;</a>', True),
                ('<a href="„%(url)s“">&copy;</a>', True),
                ("&bogus; &copy;", True),
                ("&copy &copy;", True),
                ("&#13; &copy;", True),
                ("&#x110000; &copy;", True),
            ):
                with self.subTest(flag=flag, target=target):
                    self.do_test(expected, (source, target, flag))

    def test_html_highlight_deadline(self) -> None:
        source = "<br><sup>1</sup>"
        unit = make_unit(flags="safe-html", source=source)
        with patch("weblate.utils.regex.REGEX_TIMEOUT", 0):
            self.assertEqual(list(self.check.check_highlight(source, unit)), [])

    def test_html_highlight_discards_partial_scan(self) -> None:
        def partial_tags() -> Iterator[HTMLTag]:
            yield HTMLTag(0, 4, "br", False, True, ())
            raise TimeoutError

        source = "<br><br>"
        unit = make_unit(flags="safe-html", source=source)
        with patch("weblate.checks.markup.iter_html_tags", return_value=partial_tags()):
            self.assertEqual(list(self.check.check_highlight(source, unit)), [])

    def test_html_tag_highlights(self) -> None:
        for flags, source, expected in (
            (
                "safe-html",
                "<br><br/><sup><b>1</b></sup>",
                ["<br>", "<br/>", "<sup>", "<b>", "</b>", "</sup>"],
            ),
            ("auto-safe-html", "Line<br>break", ["<br>"]),
            ("auto-safe-html", "<Component prop={value}><br>", []),
            ("ignore-safe-html,safe-html", "<br>", []),
            ("", "<br>", []),
            ("safe-html", "&lt;br&gt; <img alt='incomplete>", []),
            ("safe-html,md-text", "Example `<br>` then <br>", ["<br>"]),
            (
                "safe-html",
                '<img\nalt="a > b" src="ok">',
                ['<img\nalt="', '" src="ok">'],
            ),
            (
                "safe-html",
                '<html lang="cs"><a lang="cs">',
                ['<html lang="', '">', '<a lang="cs">'],
            ),
            (
                "safe-html",
                (
                    '<input aria-label="Search" placeholder="Enter text">'
                    '<a placeholder="fixed" download="Guide">'
                ),
                [
                    '<input aria-label="',
                    '" placeholder="',
                    '">',
                    '<a placeholder="fixed" download="',
                    '">',
                ],
            ),
            (
                "safe-html",
                '<meta content="Hello" property=og:title>',
                ['<meta content="', '" property=og:title>'],
            ),
            (
                "safe-html",
                '<meta content=Hello property="og:title">',
                ['<meta content=Hello property="og:title">'],
            ),
            (
                "safe-html",
                "<meta name=charset content=utf-8>",
                ["<meta name=charset content=utf-8>"],
            ),
        ):
            with self.subTest(flags=flags, source=source):
                unit = make_unit(None, flags, self.default_lang, source=source)
                spans = list(self.check.check_highlight(source, unit))
                self.assertEqual([span.text for span in spans], expected)
                for span in spans:
                    self.assertEqual(source[span.start : span.end], span.text)
        source = "<sup><b>1</b></sup>"
        unit = make_unit(None, "safe-html", self.default_lang, source=source)
        outer, inner, close_inner, close_outer = self.check.check_highlight(
            source, unit
        )
        self.assertIsNotNone(outer.group)
        self.assertEqual(outer.group, close_outer.group)
        self.assertEqual(inner.group, close_inner.group)
        self.assertNotEqual(inner.group, outer.group)

    def test_markdown(self) -> None:
        self.do_test(
            False,
            (
                "See <https://weblate.org>",
                "Viz <https://weblate.org>",
                "md-text,safe-html",
            ),
        )
        self.do_test(
            True,
            (
                "See <https://weblate.org>",
                "Viz <https://weblate.org>",
                "safe-html",
            ),
        )
        self.do_test(
            False,
            (
                "See <noreply@weblate.org>",
                "Viz <noreply@weblate.org>",
                "md-text,safe-html",
            ),
        )
        self.do_test(
            True,
            (
                "See <noreply@weblate.org>",
                "Viz <noreply@weblate.org>",
                "safe-html",
            ),
        )

    def test_placeholder_attribute(self) -> None:
        source = '<a href="%(terms_url)s">terms</a>'
        self.do_test(False, (source, source, "safe-html"))
        self.do_test(
            True,
            (source, '<a href="„%(terms_url)s“">terms</a>', "safe-html"),
        )
        self.do_test(
            True,
            (
                '<a href="%(url)s">Organize</a>',
                '<a href="\\&quot;%(url)s\\&quot;">Organize</a>',
                "safe-html",
            ),
        )
        self.do_test(
            True,
            (
                '<a href="%(url)s">Organize</a>',
                '<a href="&quot;%(url)s&quot;">Organize</a>',
                "safe-html",
            ),
        )

    def test_malformed_placeholder_attribute(self) -> None:
        source = '<a href="%s">link</a>'
        for malformed in (
            "%" + "0" * 20_000 + "!",
            "{0:" + "0" * 20_000 + "!}",
            "{0" + " " * 50_000 + "!}",
        ):
            with self.subTest(start=malformed[:3]):
                target = f"<a href=\"'{malformed}'\">link</a>"
                self.do_test(False, (source, target, "safe-html"))

    def test_no_placeholder_attribute_skips_target_normalization(self) -> None:
        target = f'<a title="{"„" * 1000}">link</a>'
        with patch(
            "weblate.checks.markup.get_wrapped_placeholder_attribute"
        ) as wrapped:
            self.assertFalse(
                has_changed_placeholder_attributes('<a title="plain">link</a>', target)
            )
        wrapped.assert_not_called()

    def test_repeated_placeholder_attributes(self) -> None:
        source = '<a href="%(url)s">link</a>' * 1000
        self.do_test(False, (source, source, "safe-html"))
        self.do_test(True, (source, '<a href="„%(url)s“">link</a>', "safe-html"))

    def test_positional_printf_placeholder_attribute(self) -> None:
        source = '<a href="%1$s">terms</a>'
        self.do_test(False, (source, source, "safe-html"))
        self.do_test(True, (source, '<a href="„%1$s“">terms</a>', "safe-html"))

    def test_reordered_placeholder_attributes(self) -> None:
        source = '<a href="%terms%">terms</a> and <a href="%privacy%">privacy</a>'
        self.do_test(
            False,
            (
                source,
                '<a href="%privacy%">privacy</a> and <a href="%terms%">terms</a>',
                "safe-html",
            ),
        )
        self.do_test(
            True,
            (
                source,
                '<a href="„%privacy%“">privacy</a> and <a href="%terms%">terms</a>',
                "safe-html",
            ),
        )

    def test_mixed_placeholder_static_attributes(self) -> None:
        source = '<a href="%terms%">terms</a><a href="/help">help</a>'
        self.do_test(
            False,
            (
                source,
                '<a href="%terms%">terms</a><a href="/support">help</a>',
                "safe-html",
            ),
        )
        self.do_test(
            False,
            (
                source,
                '<a href="/help">help</a><a href="%terms%">terms</a>',
                "safe-html",
            ),
        )
        self.do_test(
            False,
            (
                source,
                '<a href="%terms%">terms</a> help',
                "safe-html",
            ),
        )

    def test_localizable_placeholder_attribute(self) -> None:
        self.do_test(
            False,
            (
                '<a href="/%(terms_url)s">terms</a>',
                '<a href="/cs/%(terms_url)s">terms</a>',
                "safe-html",
            ),
        )

    def test_auto_safe_html_plain_text(self) -> None:
        self.do_test(True, ("Plain text", "<b>Plain text</b>", "auto-safe-html"))

    def test_auto_safe_html_unmatched_tag_text(self) -> None:
        self.do_test(
            False,
            ("Press <b to continue", "<script>alert(1)</script>", "auto-safe-html"),
        )

    def test_auto_safe_html_html(self) -> None:
        self.do_test(
            True,
            (
                '<a href="https://weblate.org/">link</a>',
                '<a href="javascript:foo()">link</a>',
                "auto-safe-html",
            ),
        )

    def test_auto_safe_html_custom_element(self) -> None:
        self.do_test(
            True,
            (
                "<x-demo>link</x-demo>",
                '<x-demo onclick="alert(1)">link</x-demo>',
                "auto-safe-html",
            ),
        )

    def test_auto_safe_html_html_with_quoted_gt(self) -> None:
        self.do_test(
            True,
            (
                '<a title="1 > 0">link</a>',
                '<a title="1 > 0" href="javascript:foo()">link</a>',
                "auto-safe-html",
            ),
        )

    def test_auto_safe_html_html_with_quoted_lt(self) -> None:
        self.do_test(
            True,
            (
                '<a title="a<b">link</a>',
                '<a title="a<b" href="javascript:foo()">link</a>',
                "auto-safe-html",
            ),
        )

    def test_auto_safe_html_normalized_html(self) -> None:
        self.do_test(
            True,
            (
                "Line<br/>break",
                "Line<script>alert(1)</script>break",
                "auto-safe-html",
            ),
        )

    def test_auto_safe_html_inferred_structure(self) -> None:
        self.do_test(
            False,
            (
                "<option selected>",
                "<script>alert(1)</script>",
                "auto-safe-html",
            ),
        )

    def test_auto_safe_html_markdown_component(self) -> None:
        self.do_test(
            False,
            (
                "<TOCInline toc={toc.filter((node)) => node.level === 2)} />",
                "<TOCInline toc={toc.filter((node)) => node.level === 2)} />",
                "auto-safe-html,md-text",
            ),
        )

    def test_auto_safe_html_safe_html_wins(self) -> None:
        self.do_test(
            True,
            (
                "<TOCInline toc={toc.filter((node)) => node.level === 2)} />",
                "<script>alert(1)</script>",
                "auto-safe-html,md-text,safe-html",
            ),
        )


class RSTReferencesCheckTest(CheckTestCase):
    check = RSTReferencesCheck()

    def test_parser_recursion_returns_error_and_skips_highlight(self) -> None:
        unit = make_unit(source="Source", target="Target", flags="rst-text")
        with patch(
            "weblate.checks.markup.extract_rst_references", side_effect=RecursionError
        ):
            result = self.check.check_single(unit.source, unit.target, unit)
            if not isinstance(result, dict):
                self.fail(f"Expected check details, got {result!r}")
            self.assertIn("too complex", result["errors"][0])
            self.assertEqual(list(self.check.check_highlight(unit.source, unit)), [])

    def test_long_rst_is_not_parsed_or_autofixed(self) -> None:
        target = "-" * (MAX_RST_CHECK_LENGTH + 1)
        unit = make_unit(source="Short RST", target=target, flags="rst-text", code="fr")
        with patch("weblate.checks.markup.Inliner.parse") as parse:
            with self.assertRaises(RSTComplexityError):
                extract_rst_references(target)
            self.assertEqual(list(self.check.check_highlight(target, unit)), [])
        parse.assert_not_called()
        result = self.check.check_single(unit.source, target, unit)
        if not isinstance(result, dict):
            self.fail(f"Expected check details, got {result!r}")
        self.assertIn("too long", result["errors"][0])
        self.assertEqual(
            PunctuationSpacing().fix_single_target(target, unit.source, unit),
            (target, False),
        )

    def test_rst_at_limit_still_parses(self) -> None:
        text = "a" * MAX_RST_CHECK_LENGTH
        self.assertEqual(extract_rst_references(text)[1], {})

    def test_unterminated_explicit_title(self) -> None:
        malformed = "a" * 10000 + "<" * 10000 + "a" * 10000
        self.assertIsNone(parse_rst_explicit_title(malformed))
        self.assertEqual(
            parse_rst_explicit_title("title <target>"), ("title", "target")
        )
        self.assertEqual(
            parse_rst_explicit_title("title <target>\n"), ("title", "target")
        )

    def test_unterminated_cdata_and_xml_tags(self) -> None:
        malformed = "<![CDATA[" * 3000
        self.assertEqual(strip_entities(malformed), malformed)
        self.assertEqual(strip_entities("<![CDATA[text]]>"), "text")
        self.assertEqual(list(XML_MATCH.finditer("<" * 10000)), [])

    def setUp(self) -> None:
        super().setUp()
        base = ":ref:`foo`"
        self.test_good_matching = (base, base, "rst-text")
        self.test_good_none = (base, base, "")
        self.test_good_flag = ("string", "string", "rst-text")
        self.test_failure_1 = (base, ":ref:`bar`", "rst-text")
        self.test_failure_2 = (base, ":doc:`foo`", "rst-text")
        self.test_failure_3 = (base, ":ref:`foo <bar>`", "rst-text")
        self.test_highlight = (
            "rst-text",
            ":ref:`bar` is :doc:`foo <baz>`",
            [(0, 10, ":ref:`bar`"), (14, 20, ":doc:`"), (23, 30, " <baz>`")],
        )

    def test_description(self) -> None:
        unit = make_unit(
            source=":ref:`bar` `baz`_",
            target=":ref:`bar <baz>` `baz`",
            flags="rst-text",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following reStructuredText markup is missing:
            <span class="hlcheck" data-value=":ref:`bar`">:ref:`bar`</span>,
            <span class="hlcheck" data-value="`baz`_">`baz`_</span>
            <br />
            The following reStructuredText markup is extra:
            <span class="hlcheck" data-value=":ref:`bar &lt;baz&gt;`">:ref:`bar &lt;baz&gt;`</span>
            """,
        )

    def test_missing_ref_caption(self) -> None:
        source_ref = ":ref:`site-wide user management <site-wide-user-management>`"
        target_ref = ":ref:`site-wide-user-management`"
        unit = make_unit(
            source=f"See :ref:`site-wide-team-management` and {source_ref} for details.",
            target=f"Consultez :ref:`site-wide-team-management` et {target_ref}.",
            flags="rst-text",
        )
        self.assertEqual(
            self.check.check_single(unit.source, unit.target, unit),
            {"missing": [source_ref], "extra": [target_ref], "errors": []},
        )

    def test_ref_captions(self) -> None:
        explicit = ":ref:`Title <foo>`"
        translated = ":ref:`Titre <foo>`"
        implicit = ":ref:`foo`"
        for source, target, fails in (
            (explicit, translated, False),
            (implicit, translated, False),
            (explicit, ":ref:`Titre <bar>`", True),
            ("`Title <foo>`:ref:", "`foo`:ref:", True),
            (":doc:`Title <foo>`", ":doc:`foo`", False),
            (f"{explicit} {implicit}", f"{implicit} {translated}", False),
            (f"{explicit} {implicit}", f"{translated} {translated}", False),
            (f"{explicit} {explicit}", f"{implicit} {translated}", True),
            (f"{explicit} :ref:`bar`", f"{implicit} :ref:`Titre <bar>`", True),
        ):
            with self.subTest(source=source, target=target):
                self.do_test(fails, (source, target, "rst-text"))

    def test_roles(self) -> None:
        self.do_test(
            False,
            (
                ":guilabel:`Help`",
                ":guilabel:`Pomoc`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                ":index:`bilingual <pair: translation; bilingual>`",
                ":index:`vícejazyčný <pair: překlad; vícejazyčný>`",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":index:`bilingual <pair: translation; bilingual>`",
                ":ndex:`vícejazyčný <pair: překlad; vícejazyčný>`",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":ref:`acl`",
                ":tag:`acl`",
                "rst-text",
            ),
        )

    def test_targets_advance_offset(self) -> None:
        text = "Before _`|foo|`|foo|"

        with patch(
            "weblate.checks.markup.Inliner.parse",
            return_value=(
                [
                    Text("Before "),
                    docutils_target(rawsource="_`|foo|`"),
                    substitution_reference(rawsource="|foo|"),
                ],
                [],
            ),
        ):
            extract_rst_references.cache_clear()
            self.addCleanup(extract_rst_references.cache_clear)
            _references, _counter, highlights = extract_rst_references(text)

        self.assertEqual(
            tuple(
                (highlight.start, highlight.end, highlight.text)
                for highlight in highlights
            ),
            ((15, 20, "|foo|"),),
        )

    def test_repeated_explicit_link_targets_keep_offset(self) -> None:
        text = (
            "Installing Ubuntu Touch is easy, and a lot of work has gone in to "
            "making the installation process less intimidating to the average "
            "user. The UBports Installer is a nice graphical tool that you can "
            "use to install Ubuntu Touch on a `supported device "
            "<https://devices.ubuntu-touch.io/>`_ from your `Linux "
            "<https://snapcraft.io/ubports-installer>`_, `Mac "
            "<https://devices.ubuntu-touch.io/installer/?package=dmg>`_ or "
            "`Windows "
            "<https://devices.ubuntu-touch.io/installer/?package=exe>`_ "
            "computer. For more experienced users, we also have manual "
            "installation instructions for every device `on the devices page "
            "<https://devices.ubuntu-touch.io/>`_."
        )

        _references, counter, highlights = extract_rst_references(text)

        expected_targets = (
            "<https://devices.ubuntu-touch.io/>",
            "<https://snapcraft.io/ubports-installer>",
            "<https://devices.ubuntu-touch.io/installer/?package=dmg>",
            "<https://devices.ubuntu-touch.io/installer/?package=exe>",
            "<https://devices.ubuntu-touch.io/>",
        )
        expected_highlights = []
        offset = 0
        for target in expected_targets:
            start = text.index(target, offset)
            expected_highlights.append((start, start + len(target), target))
            offset = start + len(target)

        self.assertEqual(counter["`... <...>`_"], len(expected_targets))
        self.assertEqual(
            tuple(
                (highlight.start, highlight.end, highlight.text)
                for highlight in highlights
            ),
            tuple(expected_highlights),
        )

    def test_option_space(self) -> None:
        self.do_test(
            True,
            (
                ":option:`wlc push`",
                ":option:`wlc pull`",
                "rst-text",
            ),
        )

    def test_ref_space(self) -> None:
        self.do_test(
            True,
            (
                "Add it to :setting:`django:INSTALLED_APPS`:",
                "把它添加到:setting:`django:INSTALLED_APPS`:",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "Add it to :setting:`django:INSTALLED_APPS`:",
                "把它添加到 :setting:`django:INSTALLED_APPS`:",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":ref:`Searching` now supports",
                ":ref:`Searching`agora suporta",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":ref:`data volume <docker-volume>`",
                ":ref:` toirt sonraí <docker-volume>`",
                "rst-text",
            ),
        )

        self.do_test(
            True,
            (
                ":setting:`ENABLE_HTTPS` is now required for WebAuthn support. If you cannot use HTTPS, please silence related check as described in :setting:`ENABLE_HTTPS` documentation.",
                ":setting:Tá `ENABLE_HTTPS` ag teastáil anois le haghaidh tacaíochta WebAuthn. Mura bhfuil tú in ann HTTPS a úsáid, cuir an seiceáil a bhaineann le do thost mar a thuairiscítear i :setting:`ENABLE_HTTPS` doiciméadú.",
                "rst-text",
            ),
        )

    def test_ref_widechar(self) -> None:
        self.do_test(
            True,
            (
                ":file:`/app/data/python/customize` (see :ref:`docker-volume`)",
                ":file:`/app/data/python/customize`（见：:ref:`docker-volume`）",
                "rst-text",
            ),
        )

    def test_translatable(self) -> None:
        self.do_test(
            True,
            (
                ":kbd:`Ctrl+Home`",
                ": kbd:`Ctrl+Home`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                ":kbd:`Ctrl+Home`",
                ":kbd:`Ctrl+Home`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                ":kbd:`Ctrl+Home`",
                ":kbd:`Ctrl+Inicio`",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":kbd:`Ctrl+Home`",
                ":kbd:`Ctrl+Inicio `",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                ":code:`Save`",
                ":code:`Ulozit`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                ":Code:`Save`",
                ":Code:`Ulozit`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`Save`:guilabel:",
                "`Ulozit`:guilabel:",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`review workflow <reviews>`:ref:",
                "`pracovni postup kontroly <reviews>`:ref:",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`review workflow <reviews>`:ref:",
                "`pracovni postup kontroly <other-reviews>`:ref:",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":code:`Save`",
                "``Ulozit``",
                "rst-text",
            ),
        )

    def test_footnotes(self) -> None:
        self.do_test(
            True,
            (
                "Context [#c]_",
                "Kontext",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "Context [#c]_",
                "Kontext [#c]_",
                "rst-text",
            ),
        )

    def test_links(self) -> None:
        self.do_test(
            True,
            (
                "Context `c`_",
                "Kontext",
                "rst-text",
            ),
        )
        # Missing underscore
        self.do_test(
            True,
            (
                "Context `c`_",
                "Kontext `c`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "Context `c`_",
                "Kontext `c`_",
                "rst-text",
            ),
        )

    def test_broken_literals(self) -> None:
        self.do_test(
            False,
            (
                "including both components in it: ``foo/bar`` and ``foo/baz``.",
                "包括它的兩個元件：``foo / bar`` 和 ``foo / baz``。",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "including both components in it: ``foo/bar`` and ``foo/baz``.",
                "包括它的兩個元件：``fee / ber`` 和 ``fee / bez``。",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "including both components in it: ``foo/bar`` and ``foo/baz``.",
                "包括它的兩個元件：``foo / bar``和``foo / baz``。",
                "rst-text",
            ),
        )

    def test_broken_emphasis(self) -> None:
        self.do_test(
            False,
            (
                "statuses: *active* and *pending*",
                "状态：*活跃* 和 *待定*",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "statuses: **active** and **pending**",
                "状态：*活跃*和*待定*",
                "rst-text",
            ),
        )

    def test_broken_strong(self) -> None:
        self.do_test(
            False,
            (
                "statuses: **active** and **pending**",
                "状态：**活跃** 和 **待定**",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "statuses: **active** and **pending**",
                "状态：**活跃**和**待定**",
                "rst-text",
            ),
        )

    def test_broken_links(self) -> None:
        self.do_test(
            False,
            (
                "`Webhooks in Gitea manual <https://docs.gitea.io/en-us/webhooks/>`_",
                "`Webhooks în manualul Gitea <https://docs.gitea.io/en-us/webhooks/>`_",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`Webhooks in Gitea manual <https://docs.gitea.io/en-us/webhooks/>`_",
                "`Webhooks în manualul Gitea <https://docs.gitea.io/de-de/webhooks/>`_",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`Webhooks in Gitea manual <https://docs.gitea.io/en-us/webhooks/>`_",
                "`Webhooks în manualul Gitea<https://docs.gitea.io/en-us/webhooks/>`_",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`backup service at weblate.org <https://weblate.org/support/#backup>`_",
                "`weblate.org <https://weblate.org/support/#backup> üzerinden yedekleme hizmeti`_",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`GWT Internationalization Tutorial <https://www.gwtproject.org/doc/latest/tutorial/i18n.html>`_",
                "`Руководство по интернационализации GWT <https://www.gwtproject.org/doc/latest/tutorial/i18n.html >`_",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`Setup Authentication.`_",
                "`Авторизация <Setup Authentication.>`_",
                "rst-text",
            ),
        )

    def test_broken_explicit_link_start(self) -> None:
        source = "`Cloudron <https://www.cloudron.io/>`_"
        target = "Cloudron <https://www.cloudron.io/>`_"

        result = self.do_test(True, (source, target, "rst-text"))

        self.assertEqual(
            result,
            {
                "errors": [],
                "extra": ["https://www.cloudron.io/"],
                "missing": [source],
            },
        )

    def test_automatic_links(self) -> None:
        self.do_test(
            False,
            (
                "See https://www.example.com/ for details.",
                "Podrobnosti nájdete na https://www.example.sk/.",
                "rst-text",
            ),
        )

    def test_extra_backtick(self) -> None:
        self.do_test(
            True,
            (
                "see :ref:`check-object-pascal-format`.",
                "zobacz :ref:`check-object-pascal-format``.",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`Amazon Translate Documentation <https://docs.aws.amazon.com/translate/>`_",
                "`Amazon Translate Documentație <https://docs.aws.amazon.com/translate/>``_",
                "rst-text",
            ),
        )

    def test_ref_translated(self) -> None:
        self.do_test(
            False,
            (
                "Available only if :ref:`review workflow <reviews>` is on.",
                "Kun tilgængelig, hvis :ref:`gennemgå arbejdsgang <reviews>` er slået til.",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "Available only if :ref:`review workflow <reviews>` is on.",
                "Kun tilgængelig, hvis :ref:`gennemgå arbejdsgang <gennemga>` er slået til.",
                "rst-text",
            ),
        )

    def test_extra_angle_bracket_after_role(self) -> None:
        source = (
            "Updates use the :ref:`generic webhook endpoint "
            "<code-hosting-github-notifications>`."
        )
        target_role = (
            ":ref:`algemene webhook eindpunt <code-hosting-github-notifications>`"
        )

        result = self.do_test(
            True,
            (source, f"Updates gebruiken het {target_role}>`.", "rst-text"),
        )

        self.assertEqual(
            result,
            {"errors": [], "extra": [f"{target_role}>`"], "missing": []},
        )

    def test_rephrased_angle_brackets_around_role(self) -> None:
        self.do_test(
            False,
            (
                "Compare <:ref:`first <one>`> with :ref:`second <two>`.",
                "Vergelijk :ref:`eerste <one>` met :ref:`tweede <two>`.",
                "rst-text",
            ),
        )

    def test_references_space(self) -> None:
        result = self.do_test(
            True,
            (
                "If the team specifies any :guilabel:`Component list`, all the permissions given to members of that team are granted for all the components in the component lists attached to the team, and an access with no additional permissions is granted for all the projects these components are in. :guilabel:`Components` and :guilabel:`Projects` are ignored.",
                "Als het team een :guilabel:`Onderdelenlijst`specificeert , worden alle rechten, die aan leden van dat team zijn toegekend, voor alle componenten in de onderdelen lijsten gekoppeld aan het team, en toegang zonder aanvullende rechten wordt toegewezen voor alle projecten waar deze onderdelen in staan. :guilabel:`Onderdelen ` en :guilabel:`Projecten` worden genegeerd.",  # codespell:ignore
                "rst-text",
            ),
        )
        self.assertEqual(
            result, {"errors": [], "extra": [], "missing": [":guilabel:", ":guilabel:"]}
        )

    def test_references_short(self) -> None:
        self.do_test(
            False,
            (
                "The code should follow :pep:`8` coding guidelines and should be formatted using :program:`ruff` code formatter.",
                "Kód by měl následovat :pep:`8` a být zformátovan programem :program:`ruff`.",  # codespell:ignore
                "rst-text",
            ),
        )

    def test_substitution(self) -> None:
        self.do_test(
            False,
            (
                "|regular| Small",
                "|regular| Small",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "|regular| Small",
                "|other| Small",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "|regular| Small",
                "Small",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "Small",
                "|regular| Small",
                "rst-text",
            ),
        )


class RSTSyntaxCheckTest(CheckTestCase):
    check = RSTSyntaxCheck()

    def test_short_nested_list_returns_error(self) -> None:
        target = "- " * 300
        self.assertLess(len(target), MAX_RST_CHECK_LENGTH)
        unit = make_unit(source="Source", target=target, flags="rst-text")

        result = self.check.check_single(unit.source, target, unit)

        if not isinstance(result, dict):
            self.fail(f"Expected check details, got {result!r}")
        self.assertIn("too complex", result["errors"][0])
        self.assertFalse(self.check.check_single("Source", "Normal text", unit))

    def test_long_rst_returns_check_error(self) -> None:
        target = "-" * (MAX_RST_CHECK_LENGTH + 1)
        unit = make_unit(source="Short RST", target=target, flags="rst-text")
        with self.assertRaises(RSTComplexityError):
            validate_rst_snippet(target)
        result = self.check.check_single(unit.source, target, unit)
        if not isinstance(result, dict):
            self.fail(f"Expected check details, got {result!r}")
        self.assertIn("too long", result["errors"][0])

    def setUp(self) -> None:
        super().setUp()
        base = "``foo``"
        self.test_good_matching = (base, base, "rst-text")
        self.test_good_none = (base, base, "")
        self.test_good_flag = ("string", "string", "rst-text")
        self.test_failure_1 = (base, "``foo`", "rst-text")
        self.test_failure_2 = (base, ":ref:`foo`bar", "rst-text")
        self.test_failure_3 = (base, ":ref:`foo bar` `", "rst-text")

    def test_roles(self) -> None:
        self.do_test(
            False,
            (
                ":abcde:`Ctrl+Home`",
                ":abcde:`Ctrl+Home`",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                ":abcde:`Ctrl+Home`",
                ":defgh:`Ctrl+Home`",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "`Webhooks in Gitea manual <https://docs.gitea.io/en-us/webhooks/>`_",
                "`Webhooks în manualul Gitea <https://docs.gitea.io/en-us/webhooks/>``_",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`Webhooks in Gitea manual <https://docs.gitea.io/en-us/webhooks/>`_",
                "`Webhooks in Gitea manual <https://docs.gitea.io/en-us/webhooks/>`_",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`Webhooks in Gitea manual`_",
                "`Webhooks in Gitea manual`_",
                "rst-text",
            ),
        )

    def test_wrapped_role(self) -> None:
        self.do_test(
            True,
            (
                "set :setting:`LEGAL_DOCUMENT_CSS_CLASS` to an empty string",
                "setzen Sie ` :setting:`LEGAL_DOCUMENT_CSS_CLASS` ` auf eine leere Zeichenkette",  # codespell:ignore
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "set `LEGAL_DOCUMENT_CSS_CLASS`:setting: to an empty string",
                "setzen Sie ` `LEGAL_DOCUMENT_CSS_CLASS`:setting: ` auf eine leere Zeichenkette",  # codespell:ignore
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`Users` :ref:`default team <default-teams>` `Teams`",
                "`Benutzer` :ref:`Standardteam <default-teams>` `Teams`",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "`Users` `default-teams`:ref: `Teams`",
                "`Benutzer` `default-teams`:ref: `Teams`",
                "rst-text",
            ),
        )

    def test_literal_block_marker(self) -> None:
        # Sphinx extracts the paragraph without the literal block that follows
        self.do_test(
            False,
            (
                "The manifest looks like this::",
                "Le manifeste est le suivant ::",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "The manifest looks like this::",
                "Le ``manifeste est le suivant ::",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "The manifest looks like this:",
                "Le manifeste est le suivant ::",
                "rst-text",
            ),
        )

    def test_admindocs_tags(self) -> None:
        # admindocs registers own parsers which fail without specific settings
        self.assertTrue(docutils_is_available)
        self.do_test(
            False,
            (
                ":tag:`acl`",
                ":tag:`acl`",
                "rst-text",
            ),
        )

    def test_description(self) -> None:
        unit = make_unit(
            source=":ref:`bar`",
            target=":ref:`bar",
            flags="rst-text",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following errors were found:<br>
            Inline interpreted text or phrase reference start-string without end-string.
            """,
        )

    def test_substitution(self) -> None:
        self.do_test(
            False,
            (
                "|regular| Small",
                "|regular| Small",
                "rst-text",
            ),
        )

    def test_list(self) -> None:
        self.do_test(
            False,
            (
                "Text",
                "Text",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "Text",
                "* Text",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "Text",
                "- Text",
                "rst-text",
            ),
        )
        self.do_test(
            True,
            (
                "Text",
                "+ Text",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "- Text",
                "- Text",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "- Text",
                "* Text",
                "rst-text",
            ),
        )
        self.do_test(
            False,
            (
                "- Text",
                "+ Text",
                "rst-text",
            ),
        )

    def test_include_parser(self) -> None:
        # Docutils would import the module named by the parser option
        with patch("docutils.parsers.get_parser_class") as mocked:
            self.do_test(
                True,
                (
                    "Text",
                    "Text\n\n.. include:: missing.rst\n   :parser: rst",
                    "rst-text",
                ),
            )
        mocked.assert_not_called()


class AsciiDocMarkupCheckTest(CheckTestCase):
    check = AsciiDocMarkupCheck()

    def test_repeated_macro_candidates(self) -> None:
        for text in (
            "a:" * 40_000 + "[",
            "a::" * 30_000 + "[",
            "a:" * 40_000 + r"[\]",
            "a:" * 40_000 + " missing[]",
        ):
            with self.subTest(ending=text[-20:]):
                unit = make_unit(source=text, target=text, flags="asciidoc-text")
                self.assertFalse(self.check.check_target([text], [text], unit))
                self.assertEqual(list(self.check.check_highlight(text, unit)), [])

    def test_long_valid_macro(self) -> None:
        text = "link:" + "a:" * 40_000 + "[Label]"
        unit = make_unit(source=text, target=text, flags="asciidoc-text")
        self.assertEqual(extract_asciidoc_markup(text), {text[:-7] + "[]": 1})
        highlights = list(self.check.check_highlight(text, unit))
        self.assertEqual(
            [(item.start, item.end, item.text) for item in highlights],
            [(0, len(text), text)],
        )

    def test_repeated_unterminated_candidates(self) -> None:
        for text in (
            "`+a" * 40_000,
            "`+a" * 40_000 + "$$",
            "<<a" * 40_000,
            "<<a" * 40_000 + ">x>>",
            "<<a," * 30_000 + ">x>>",
            "[[a" * 40_000,
            "[[a" * 40_000 + "]x]]",
            "[[a," * 30_000 + "]x]]",
        ):
            with self.subTest(start=text[:4], ending=text[-4:]):
                unit = make_unit(source=text, target=text, flags="asciidoc-text")
                self.assertFalse(self.check.check_target([text], [text], unit))
                self.assertEqual(list(self.check.check_highlight(text, unit)), [])

    def test_long_valid_passthrough(self) -> None:
        text = "`+a" * 40_000 + "+`"
        unit = make_unit(source=text, target=text, flags="asciidoc-text")
        self.assertEqual(extract_asciidoc_markup(text), {text: 1})
        highlights = list(self.check.check_highlight(text, unit))
        self.assertEqual(
            [(item.start, item.end, item.text) for item in highlights],
            [(0, len(text), text)],
        )

    def test_markup_after_unterminated_candidate(self) -> None:
        for text, expected in (
            ("<<,<<intro>>", ["<<intro>>"]),
            ("<<a>x<<intro,Intro>>", ["<<intro>>"]),
            ("<<a,b>x<<intro>>", ["<<intro>>"]),
            ("[[,[[install]]", ["[[install]]"]),
            ("[[a]x[[install,Install]]", ["[[install]]"]),
            ("+++a $$b$$", ["$$b$$"]),
            ("`+a $$b$$ ++c", ["$$b$$"]),
            ("+++a++ b++", ["+++a++"]),
            ("+++++", ["+++++"]),
            ("++a+++b++ c++", ["++a++", "++ c++"]),
            ("$$a `+b$$c+`", ["$$a `+b$$"]),
            ("++++", []),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    sorted(extract_asciidoc_markup(text).elements()), sorted(expected)
                )

    def setUp(self) -> None:
        super().setUp()
        base = "See link:https://example.com[Example]."
        self.test_good_matching = (base, base, "asciidoc-text")
        self.test_good_none = (base, base, "")
        self.test_good_flag = ("string", "string", "asciidoc-text")
        self.test_failure_1 = (
            base,
            "See link:https://other.example[Example].",
            "asciidoc-text",
        )
        self.test_failure_2 = (base, "See Example.", "asciidoc-text")
        self.test_failure_3 = (
            "image:photo.png[Photo]",
            "image::photo.png[Photo]",
            "asciidoc-text",
        )
        self.test_highlight = (
            "asciidoc-text",
            "See link:https://example.com[Example] and <<intro>>.",
            [
                (4, 37, "link:https://example.com[Example]"),
                (42, 51, "<<intro>>"),
            ],
        )

    def test_translated_link_text(self) -> None:
        self.do_test(
            False,
            (
                "See link:https://example.com[Example].",
                "Viz link:https://example.com[Příklad].",
                "asciidoc-text",
            ),
        )

    def test_translated_xref_text(self) -> None:
        self.do_test(
            False,
            (
                "link <<intro,Introduction>>.",
                "translated <<intro,Translated>>.",
                "asciidoc-text",
            ),
        )

    def test_xref_id_mismatch(self) -> None:
        self.do_test(
            True,
            (
                "Go to <<intro>>.",
                "Go to <<outro>>.",
                "asciidoc-text",
            ),
        )

    def test_block_macro_matching(self) -> None:
        self.do_test(
            False,
            (
                "image::diagram.png[Diagram]",
                "image::diagram.png[Translated]",
                "asciidoc-text",
            ),
        )

    def test_block_macro_target_mismatch(self) -> None:
        self.do_test(
            True,
            (
                "include::chapter.adoc[]",
                "include:chapter.adoc[]",
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                "include::chapter.adoc[]",
                "include::other.adoc[]",
                "asciidoc-text",
            ),
        )

    def test_passthrough_matching(self) -> None:
        self.do_test(
            False,
            (
                "Use +++<b>bold</b>+++ here.",
                "Translated +++<b>bold</b>+++.",
                "asciidoc-text",
            ),
        )

    def test_passthrough_mismatch(self) -> None:
        self.do_test(
            True,
            (
                "Use +++<b>bold</b>+++ here.",
                "Translated +++<i>bold</i>+++ here.",
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                "Use +++<b>bold</b>+++ here.",
                "Translated ++<i>bold</i>++ here.",
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                "Use +++<b>bold</b>+++ here.",
                "Translated +<i>bold</i>+++ here.",
                "asciidoc-text",
            ),
        )

    def test_other_passthrough(self) -> None:
        self.do_test(
            False,
            (
                "Formula $$a+b$$.",
                "Translated $$a+b$$.",
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                "Formula $$a+b$$.",
                "Translated $$a-b$$.",
                "asciidoc-text",
            ),
        )
        self.do_test(
            False,
            (
                "Keep `+*not bold*+` text.",
                "Translated `+*not bold*+` text.",
                "asciidoc-text",
            ),
        )

    def test_pass_macro(self) -> None:
        self.do_test(
            False,
            (
                "Use pass:[<u>underline</u>] here.",
                "Translated pass:[<u>underline</u>].",
                "asciidoc-text",
            ),
        )

    def test_pass_macro_content_mismatch(self) -> None:
        self.do_test(
            True,
            (
                'pass:[<span class="source">Text</span>]',
                'pass:[<span class="translated">Text</span>]',
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                "Keep pass:[AT&T]",
                "Keep pass:[AT+T]",
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                "pass:q[<b>bold</b>]",
                "pass:q[<i>bold</i>]",
                "asciidoc-text",
            ),
        )

    def test_inline_anchor_matching(self) -> None:
        self.do_test(
            False,
            (
                "[[install]]Install",
                "[[install]]Instalace",
                "asciidoc-text",
            ),
        )

    def test_inline_anchor_id_mismatch(self) -> None:
        self.do_test(
            True,
            (
                "[[install]]Install",
                "[[install-cs]]Instalace",
                "asciidoc-text",
            ),
        )

    def test_inline_anchor_translated_label(self) -> None:
        self.do_test(
            False,
            (
                "[[install,Installation]]",
                "[[install,Instalace]]",
                "asciidoc-text",
            ),
        )

    def test_escaped_markups(self) -> None:
        """
        Test that escaped markups are ignored.

        A preceding backslash character renders the markup as literal text.
        """
        # escaped macro is ignore
        self.do_test(
            False,
            (
                r"\link:old[old]",
                r"\link:new[new]",
                "asciidoc-text",
            ),
        )

        # escaped xref is ignored
        self.do_test(
            False,
            (
                r"Use \<<intro>> syntax.",
                r"Use \<<outro>> syntax.",
                "asciidoc-text",
            ),
        )

        # escaped passthrough is ignored
        self.do_test(
            False,
            (
                r"Show \+++literal+++ example.",
                r"Show \+++translated+++ example.",
                "asciidoc-text",
            ),
        )

        # escaped inline anchor is ignored
        self.do_test(
            False,
            (
                r"\[[install]]Install",
                r"\[[install-cs]]Instalace",
                "asciidoc-text",
            ),
        )

        # double backslash is still checked
        self.do_test(
            True,
            (
                r"\\link:old[old]",
                r"\\link:new[new]",
                "asciidoc-text",
            ),
        )

        # escaped macro is not highlighted
        source = r"\link:old[old]"
        unit = make_unit(None, "asciidoc-text", self.default_lang, source=source)
        highlights = list(self.check.check_highlight(source, unit))
        self.assertEqual(highlights, [])

    def test_escaped_bracket_attr(self) -> None:
        self.do_test(
            False,
            (
                r"kbd:[Ctrl+\]]",
                r"kbd:[Ctrl+\]]",
                "asciidoc-text",
            ),
        )
        self.do_test(
            True,
            (
                r"kbd:[Ctrl+\]]",
                "Ctrl+]",
                "asciidoc-text",
            ),
        )
        source = r"kbd:[Ctrl+\]]"
        unit = make_unit(None, "asciidoc-text", self.default_lang, source=source)
        highlights = list(self.check.check_highlight(source, unit))
        self.assertEqual(
            [
                (highlight.start, highlight.end, highlight.text)
                for highlight in highlights
            ],
            [(0, 13, r"kbd:[Ctrl+\]]")],
        )

    def test_incomplete_markup(self) -> None:
        for text in ("a" * 100_000, "<" * 100_000, "[" * 100_000):
            self.assertEqual(extract_asciidoc_markup(text), {})

    def test_description(self) -> None:
        unit = make_unit(
            source="See link:https://example.com[Example] and <<intro>>.",
            target="Viz <<outro>>.",
            flags="asciidoc-text",
        )
        check = make_check(unit, self.check)
        self.assertHTMLEqual(
            str(self.check.get_description(check)),
            """
            The following AsciiDoc markup is missing:
            <span class="hlcheck" data-value="&lt;&lt;intro&gt;&gt;">&lt;&lt;intro&gt;&gt;</span>,
            <span class="hlcheck" data-value="link:https://example.com[]">link:https://example.com[]</span>
            <br />
            The following AsciiDoc markup is extra:
            <span class="hlcheck" data-value="&lt;&lt;outro&gt;&gt;">&lt;&lt;outro&gt;&gt;</span>
            """,
        )
