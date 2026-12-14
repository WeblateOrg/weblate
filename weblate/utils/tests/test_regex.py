# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from unittest.mock import patch

import regex
from django.test import SimpleTestCase

from weblate.utils.regex import (
    DEFAULT_LANGUAGE_REGEX,
    RegexCompileLimitError,
    _preflight_compile,
    builtin_regex_finditer,
    compile_builtin_regex,
    compile_generated_regex,
    compile_regex,
    regex_match,
)
from weblate.utils.regex_worker import TEMPLATE_LIMIT
from weblate.utils.validators import validate_re_nonempty


class RegexCompilationTest(SimpleTestCase):
    def test_default_language_filter_needs_no_preflight(self) -> None:
        compile_regex.cache_clear()
        with patch("weblate.utils.regex._check_compile") as preflight:
            validate_re_nonempty(DEFAULT_LANGUAGE_REGEX)
            self.assertIsNotNone(regex_match(DEFAULT_LANGUAGE_REGEX, "pt_BR"))
            self.assertIsNone(regex_match(DEFAULT_LANGUAGE_REGEX, "pt.UTF8"))
            preflight.assert_not_called()

            validate_re_nonempty(r"^test-language-filter$")
            preflight.assert_called_once_with(r"^test-language-filter$", 0)
            compile_regex(DEFAULT_LANGUAGE_REGEX, regex.IGNORECASE)
            preflight.assert_called_with(DEFAULT_LANGUAGE_REGEX, regex.IGNORECASE)

    def test_generated_compiler_preserves_pattern_limit(self) -> None:
        with patch("weblate.utils.regex._check_compile") as preflight:
            self.assertEqual(
                len(compile_generated_regex("z" * TEMPLATE_LIMIT).pattern),
                TEMPLATE_LIMIT,
            )
            with self.assertRaisesMessage(RegexCompileLimitError, "4096 characters"):
                compile_generated_regex("z" * (TEMPLATE_LIMIT + 1))
        preflight.assert_not_called()

    def test_invalid_pattern_preserves_regex_error_handling(self) -> None:
        with self.assertRaises(regex.error):
            regex_match("[", "user@example.com")

    def test_compilation_is_bounded_and_rejections_are_cached(self) -> None:
        self.assertEqual(compile_regex(r"a+").pattern, r"a+")
        self.assertEqual(compile_builtin_regex(r"[a-z]+").pattern, r"[a-z]+")

        pattern = r"a{1000000000}"
        with self.assertRaises(RegexCompileLimitError):
            compile_regex(pattern)
        # Pylint mistakes the cache method for the wrapped function.
        cache_hits = _preflight_compile.cache_info().hits  # pylint: disable=no-value-for-parameter
        with self.assertRaises(RegexCompileLimitError):
            compile_regex(pattern)
        self.assertGreater(
            _preflight_compile.cache_info().hits,  # pylint: disable=no-value-for-parameter
            cache_hits,
        )

    def test_builtin_compiler_rejects_failed_preflight(self) -> None:
        with (
            patch("weblate.utils.regex._preflight_compile", return_value="too costly"),
            patch("weblate.utils.regex.re.compile") as compile_mock,
            self.assertRaises(RegexCompileLimitError),
        ):
            compile_builtin_regex("untrusted-pattern")
        compile_mock.assert_not_called()


class BuiltinRegexTest(SimpleTestCase):
    def test_groups_spans_and_flags(self) -> None:
        for pattern, text, flags in (
            (r"(?P<name>[a-z]+)=(\d+)", "A=12 b=34", re.IGNORECASE),
            (r"^(.+)$", "first\nsecond", re.MULTILINE),
            (r"a(.)b", "a\nb", re.DOTALL),
            (r"a \s+ b # comment", "a  b", re.VERBOSE),
            (r"\w+", "é ascii", re.ASCII),
            (r"[a-z]+", "İſK", re.IGNORECASE),
        ):
            with self.subTest(pattern=pattern, flags=flags):
                compiled = re.compile(pattern, flags)
                expected = [
                    (match.span(), match.groups(), match.groupdict())
                    for match in compiled.finditer(text)
                ]
                self.assertEqual(
                    [
                        (match.span(), match.groups(), match.groupdict())
                        for match in builtin_regex_finditer(compiled, text)
                    ],
                    expected,
                )

    def test_timeout_is_enforced_during_iteration(self) -> None:
        with (
            patch("weblate.utils.regex.REGEX_TIMEOUT", 0),
            self.assertRaises(TimeoutError),
        ):
            list(builtin_regex_finditer(re.compile(r"\w+"), "value"))
