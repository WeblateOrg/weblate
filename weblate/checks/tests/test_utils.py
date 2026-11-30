# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from time import monotonic

from typing import TYPE_CHECKING
from unittest.mock import patch

from django.test import SimpleTestCase

from weblate.checks.base import Highlight
from weblate.checks.utils import (
    _get_markup_tag,
    MAX_RST_HIGHLIGHT_LENGTH,
    highlight_pygments,
    highlight_string,
    replace_highlighted,
)
from weblate.trans.tests.factories import make_unit, set_unit_flags

REPLACEMENT_CALLS: list[int] = []


def marker_replacement(start: int) -> str:
    REPLACEMENT_CALLS.append(start)
    return f"marker-{start}"


def highlight_spans(highlights: list[Highlight]) -> list[tuple[int, int, str]]:
    return [
        (highlight.start, highlight.end, highlight.text) for highlight in highlights
    ]


class HighlightTestCase(SimpleTestCase):
    def test_markup_tag_pairing_bounded_on_newline(self) -> None:
        for delimiters in (("<", ">"), ("[", "]")):
            opening, closing = delimiters
            text = f'{opening}{"a" * 20_000} b="\n"{closing}'
            highlight = Highlight(0, len(text), text, kind="markup")
            start = monotonic()
            self.assertIsNone(_get_markup_tag(highlight))
            self.assertLess(monotonic() - start, 2)

    def test_rst_syntax_skips_costly_lexer_inputs(self) -> None:
        unit = make_unit(source="RST", flags="rst-text")
        self.assertEqual(list(highlight_pygments(":" + "\\" * 100, unit)), [])
        self.assertEqual(
            list(highlight_pygments("`<" * MAX_RST_HIGHLIGHT_LENGTH, unit)), []
        )
        with patch("pygments.lexers.markup.RstLexer") as lexer:
            self.assertEqual(
                list(highlight_pygments(":" + ("\\" * 15 + "x") * 20, unit)),
                [],
            )
        lexer.assert_not_called()

    def test_simple(self) -> None:
        unit = make_unit(
            source="simple {format} string",
            flags="python-brace-format",
        )
        self.assertEqual(
            highlight_spans(highlight_string(unit.source, unit)),
            [(7, 15, "{format}")],
        )

    def test_multi(self) -> None:
        unit = make_unit(
            source="simple {format} %d string",
            flags="python-brace-format, python-format",
        )
        self.assertEqual(
            highlight_spans(highlight_string(unit.source, unit)),
            [(7, 15, "{format}"), (16, 18, "%d")],
        )

    def test_overlap(self) -> None:
        unit = make_unit(
            source='nested <a href="{format}">string</a>',
            flags="python-brace-format",
        )
        self.assertEqual(
            highlight_spans(highlight_string(unit.source, unit)),
            [(7, 26, '<a href="{format}">'), (32, 36, "</a>")],
        )

    def test_overlap_non_nested(self) -> None:
        # The 2 flags match partially overlapping spans
        # 'python-brace-format' matches {user.name}.
        # "placeholders:r"\$\{\w+" matches ${user.
        unit = make_unit(
            source="nested ${user.name} non-overlapping",
            flags=r'python-brace-format, placeholders:r"\$\{\w+"',
        )
        highlights = highlight_string(unit.source, unit)
        self.assertEqual(
            highlight_spans(highlights),
            [(7, 19, "${user.name}")],
        )
        self.assertEqual(highlights[0].kind, "grammar")

    def test_syntax(self) -> None:
        unit = make_unit(
            source="Text with a `link <https://www.sphinx-doc.org>`_.",
            flags="rst-text",
        )
        self.assertEqual(
            highlight_spans(highlight_string(unit.source, unit, highlight_syntax=True)),
            [(12, 13, "`"), (18, 46, "<https://www.sphinx-doc.org>"), (46, 48, "`_")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(
                    "Hello `world <https://weblate.org>`_",
                    unit,
                    highlight_syntax=True,
                )
            ),
            [(6, 7, "`"), (13, 34, "<https://weblate.org>"), (34, 36, "`_")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string("Hello **world**", unit, highlight_syntax=True)
            ),
            [(6, 8, "**"), (13, 15, "**")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string("Hello *world*", unit, highlight_syntax=True)
            ),
            [(6, 7, "*"), (12, 13, "*")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(":guilabel:`Hello`", unit, highlight_syntax=True)
            ),
            [(0, 11, ":guilabel:`"), (16, 17, "`")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(":Code:`printf()`", unit, highlight_syntax=True)
            ),
            [(0, 7, ":Code:`"), (15, 16, "`")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string("`printf()`:Code:", unit, highlight_syntax=True)
            ),
            [(0, 1, "`"), (9, 16, "`:Code:")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(
                    ":file:`/tmp/example.txt`", unit, highlight_syntax=True
                )
            ),
            [(0, 7, ":file:`"), (23, 24, "`")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(":code:`printf()`", unit, highlight_syntax=True)
            ),
            [(0, 7, ":code:`"), (15, 16, "`")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(":math:`x + y`", unit, highlight_syntax=True)
            ),
            [(0, 7, ":math:`"), (12, 13, "`")],
        )
        self.assertEqual(
            highlight_spans(highlight_string(":sub:`2`", unit, highlight_syntax=True)),
            [(0, 6, ":sub:`"), (7, 8, "`")],
        )
        self.assertEqual(
            highlight_spans(highlight_string(":sup:`2`", unit, highlight_syntax=True)),
            [(0, 6, ":sup:`"), (7, 8, "`")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(
                    ":ref:`review workflow <reviews>`",
                    unit,
                    highlight_syntax=True,
                )
            ),
            [(0, 6, ":ref:`"), (21, 32, " <reviews>`")],
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(
                    "`review workflow <reviews>`:ref:",
                    unit,
                    highlight_syntax=True,
                )
            ),
            [(0, 1, "`"), (16, 32, " <reviews>`:ref:")],
        )

    def test_semantic_metadata(self) -> None:
        unit = make_unit(
            source="Use :guilabel:`Save` and %d.",
            flags="rst-text, python-format",
        )
        highlights = highlight_string(unit.source, unit, highlight_syntax=True)
        self.assertEqual(highlights[0].kind, "markup")
        self.assertEqual(highlights[0].group, highlights[1].group)
        self.assertEqual(highlights[0].role, "guilabel")
        self.assertTrue(highlights[0].translatable)
        self.assertEqual(highlights[2].kind, "grammar")

    def test_rst_explicit_target_metadata(self) -> None:
        unit = make_unit(
            source="See :ref:`review workflow <reviews>`.",
            flags="rst-text",
        )
        highlights = highlight_string(unit.source, unit, highlight_syntax=True)
        self.assertEqual(highlights[0].kind, "markup")
        self.assertEqual(highlights[0].group, highlights[1].group)
        self.assertEqual(highlights[0].role, "ref")
        self.assertTrue(highlights[0].translatable)
        self.assertEqual(highlights[0].forbidden_text, ("`", "<", ">"))

    def test_markdown_autolink_metadata(self) -> None:
        unit = make_unit(
            source="Use **Weblate** at <https://example.com> or <noreply@example.com>.",
            flags="md-text",
        )
        highlights = highlight_string(unit.source, unit)
        self.assertEqual(
            highlight_spans(highlights),
            [
                (4, 6, "**"),
                (13, 15, "**"),
                (19, 20, "<"),
                (39, 40, ">"),
                (44, 45, "<"),
                (64, 65, ">"),
            ],
        )
        self.assertTrue(highlights[0].translatable)
        self.assertEqual(highlights[0].group, highlights[1].group)
        self.assertEqual(highlights[0].forbidden_text, ("*",))
        self.assertFalse(highlights[2].translatable)
        self.assertEqual(highlights[2].group, highlights[3].group)
        self.assertFalse(highlights[4].translatable)
        self.assertEqual(highlights[4].group, highlights[5].group)

    def test_escaped_markup_metadata(self) -> None:
        unit = make_unit(
            source="&lt;strong&gt;Save&lt;/strong&gt;",
            flags='placeholders:r"&lt;[a-z/]+&gt;", xml-text',
        )
        highlights = highlight_string(unit.source, unit, highlight_syntax=True)
        self.assertEqual(
            highlight_spans(highlights),
            [(0, 14, "&lt;strong&gt;"), (18, 33, "&lt;/strong&gt;")],
        )
        self.assertEqual(highlights[0].kind, "markup")
        self.assertEqual(highlights[0].group, highlights[1].group)
        self.assertTrue(highlights[0].translatable)
        self.assertEqual(highlights[0].forbidden_text, ("&lt;", "&gt;", "<", ">"))

    def test_bbcode_markup_metadata(self) -> None:
        unit = make_unit(
            source="[b]Save[/b]",
            flags="bbcode-text",
        )
        highlights = highlight_string(unit.source, unit, highlight_syntax=True)
        self.assertEqual(highlight_spans(highlights), [(0, 3, "[b]"), (7, 11, "[/b]")])
        self.assertEqual(highlights[0].kind, "markup")
        self.assertEqual(highlights[0].group, highlights[1].group)
        self.assertTrue(highlights[0].translatable)
        self.assertEqual(highlights[0].forbidden_text, ("[", "]"))

    def test_rst_duplicate_fragment(self) -> None:
        unit = make_unit(
            source="Use ``:ref:`foo``` syntax, then see :ref:`foo`.",
            flags="rst-text",
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(
                    "Use ``:ref:`foo``` syntax, then see :ref:`foo`.",
                    unit,
                )
            ),
            [(36, 46, ":ref:`foo`")],
        )

    def test_rst_escaped_role_example(self) -> None:
        unit = make_unit(
            source=r"Use \:ref:`foo` literally, then see :ref:`foo`.",
            flags="rst-text",
        )
        self.assertEqual(
            highlight_spans(
                highlight_string(
                    r"Use \:ref:`foo` literally, then see :ref:`foo`.",
                    unit,
                )
            ),
            [(36, 46, ":ref:`foo`")],
        )

    def test_escaped_markup(self) -> None:
        unit = make_unit(
            source="&lt;strong&gt;Not limit the amount of videos&lt;/strong&gt; new users can upload",
            flags='icu-message-format, placeholders:r"&lt;[a-z/]+&gt;", xml-text',
        )
        self.assertEqual(
            highlight_spans(highlight_string(unit.source, unit, highlight_syntax=True)),
            [
                (0, 14, "&lt;strong&gt;"),
                (44, 59, "&lt;/strong&gt;"),
            ],
        )

    def test_replace_highlighted(self) -> None:
        unit = make_unit(
            source="simple {format} %d string",
            flags="python-brace-format, python-format",
        )
        self.assertEqual(
            replace_highlighted(unit.source, unit),
            "simple   string",
        )
        self.assertEqual(
            replace_highlighted(
                unit.source,
                unit,
                lambda start: f"x-weblate-{start}",
            ),
            "simple x-weblate-7 x-weblate-16 string",
        )

    def test_replace_highlighted_callable_not_cached(self) -> None:
        unit = make_unit(
            source="simple {format} string",
            flags="python-brace-format",
        )
        calls = []

        def replace_first(start: int) -> str:
            calls.append(("first", start))
            return "first"

        def replace_second(start: int) -> str:
            calls.append(("second", start))
            return "second"

        self.assertEqual(
            replace_highlighted(unit.source, unit, replace_first),
            "simple first string",
        )
        self.assertNotIn("_replace_highlighted_cache", unit.__dict__)
        self.assertEqual(
            replace_highlighted(unit.source, unit, replace_second),
            "simple second string",
        )
        self.assertEqual(calls, [("first", 7), ("second", 7)])

    def test_replace_highlighted_module_function_cached(self) -> None:
        unit = make_unit(
            source="simple {format} string",
            flags="python-brace-format",
        )
        REPLACEMENT_CALLS.clear()

        self.assertEqual(
            replace_highlighted(unit.source, unit, marker_replacement),
            "simple marker-7 string",
        )
        self.assertEqual(
            replace_highlighted(unit.source, unit, marker_replacement),
            "simple marker-7 string",
        )
        self.assertEqual(REPLACEMENT_CALLS, [7])

    def test_replace_highlighted_cache_uses_current_flags(self) -> None:
        unit = make_unit(source="simple {format} string", flags="")

        self.assertEqual(
            replace_highlighted(unit.source, unit),
            "simple {format} string",
        )
        set_unit_flags(unit, "python-brace-format")
        self.assertEqual(
            replace_highlighted(unit.source, unit),
            "simple  string",
        )

    def test_replace_highlighted_rst_without_syntax(self) -> None:
        """Without highlight_syntax, RST inline literals are not stripped."""
        unit = make_unit(source="``release``", flags="rst-text")
        # highlight_string with default highlight_syntax=False finds no highlights
        # for RST markup, so the source is returned unchanged.
        self.assertEqual(
            replace_highlighted(unit.source, unit),
            "``release``",
        )

    def test_replace_highlighted_rst_with_syntax(self) -> None:
        """
        With highlight_syntax=True, RST inline literal content is stripped.

        highlight_pygments yields the inner text and surrounding backtick tokens
        as separate spans, so the translatable word inside is removed.  The
        surviving characters (the second `` ` `` of the opening marker) are
        punctuation-only and not meaningful to SameCheck.
        """
        unit = make_unit(source="``release``", flags="rst-text")
        result = replace_highlighted(unit.source, unit, highlight_syntax=True)
        # The inner word must be gone - only punctuation may remain.
        self.assertNotIn("release", result)

    def test_replace_highlighted_rst_role_with_syntax(self) -> None:
        """With highlight_syntax=True, RST :role:`...` spans are stripped."""
        unit = make_unit(source=":ref:`index`", flags="rst-text")
        self.assertEqual(
            replace_highlighted(unit.source, unit, highlight_syntax=True),
            "",
        )
