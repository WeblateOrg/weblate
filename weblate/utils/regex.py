# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from functools import lru_cache
from typing import TYPE_CHECKING

import regex
from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from weblate.utils.regex_worker import TEMPLATE_LIMIT

if TYPE_CHECKING:
    from collections.abc import Iterator

REGEX_TIMEOUT = 0.3
MAX_BUILTIN_FLAG_PATTERN_LENGTH = 1024
DEFAULT_LANGUAGE_REGEX = r"^[^.]+$"
_DEFAULT_LANGUAGE_PATTERN = regex.compile(DEFAULT_LANGUAGE_REGEX)
type RegexMatch = re.Match[str] | regex.Match


class RegexCompileLimitError(regex.error, ValueError):
    """Pattern compilation failed validation or exceeded its limits."""


@lru_cache(maxsize=512)
def _preflight_compile(
    pattern: str, flags: int, *, builtin: bool = False
) -> str | None:
    # Import lazily because the bulk worker uses this module's matching helpers.
    from weblate.utils.bulk_regex import RegexSession  # ruff: ignore[import-outside-top-level]

    session = RegexSession()
    try:
        operation = "compile_builtin" if builtin else "compile"
        session.exchange(
            {
                "operation": operation,
                "search": pattern,
                "replacement": "",
                "flags": flags,
            }
        )
    except ValidationError as error:
        return "; ".join(error.messages)
    finally:
        session.close()
    return None


def _check_compile(pattern: str, flags: int = 0, *, builtin: bool = False) -> None:
    if error := _preflight_compile(pattern, flags, builtin=builtin):
        raise RegexCompileLimitError(error)


@lru_cache(maxsize=512)
def compile_builtin_regex(pattern: str) -> re.Pattern[str]:
    """Compile a flag pattern after bounded standard-library preflight."""
    if len(pattern) > MAX_BUILTIN_FLAG_PATTERN_LENGTH:
        msg = "Regular expression flag is too long."
        raise RegexCompileLimitError(msg)
    _check_compile(pattern, builtin=True)
    return re.compile(pattern)


@lru_cache(maxsize=128)
def _compile_builtin_regex(pattern: re.Pattern[str]) -> regex.Pattern:
    """Translate standard-library flags to the bounded matching engine."""
    flags = regex.VERSION0
    for name in ("ASCII", "IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE"):
        if pattern.flags & getattr(re, name):
            flags |= getattr(regex, name)
    return regex.compile(pattern.pattern, flags)


def builtin_regex_finditer(
    pattern: re.Pattern[str], value: str
) -> Iterator[regex.Match]:
    """Bound a complete iteration of a built-in pattern, including failed scans."""
    yield from _compile_builtin_regex(pattern).finditer(value, timeout=REGEX_TIMEOUT)


def builtin_regex_match(
    pattern: re.Pattern[str], value: str, pos: int = 0
) -> regex.Match | None:
    """Bound an anchored match of a built-in pattern at the given offset."""
    return _compile_builtin_regex(pattern).match(value, pos, timeout=REGEX_TIMEOUT)


@lru_cache(maxsize=512)
def compile_generated_regex(pattern: str, flags: int = 0) -> regex.Pattern:
    """Compile an expression built from escaped literals and fixed regex syntax."""
    if len(pattern) > TEMPLATE_LIMIT:
        message = gettext(
            "Regular expression processing failed or exceeded its resource limit."
        )
        detail = gettext("Pattern and replacement must not exceed 4096 characters.")
        msg = f"{message} {detail}"
        raise RegexCompileLimitError(msg)
    return regex.compile(pattern, flags)


@lru_cache(maxsize=512)
def compile_regex(pattern: str, flags: int = 0) -> regex.Pattern:
    """Compile a configurable pattern with isolated preflight."""
    if flags == 0 and pattern == DEFAULT_LANGUAGE_REGEX:
        return _DEFAULT_LANGUAGE_PATTERN
    _check_compile(pattern, flags)
    return regex.compile(pattern, flags)


def regex_match(
    pattern: str | regex.Pattern, value: str, *, timeout: float = REGEX_TIMEOUT
) -> regex.Match | None:
    compiled = compile_regex(pattern) if isinstance(pattern, str) else pattern
    return compiled.match(value, timeout=timeout)


def regex_findall(pattern: str | regex.Pattern, value: str) -> list[object]:
    compiled = compile_regex(pattern) if isinstance(pattern, str) else pattern
    return compiled.findall(value, timeout=REGEX_TIMEOUT)


def regex_finditer(
    pattern: str | regex.Pattern, value: str, *, concurrent: bool = False
) -> Iterator[regex.Match]:
    compiled = compile_regex(pattern) if isinstance(pattern, str) else pattern
    yield from compiled.finditer(value, concurrent=concurrent, timeout=REGEX_TIMEOUT)


def regex_sub(pattern: str | regex.Pattern, replacement: str, value: str) -> str:
    compiled = compile_regex(pattern) if isinstance(pattern, str) else pattern
    return compiled.sub(replacement, value, timeout=REGEX_TIMEOUT)
