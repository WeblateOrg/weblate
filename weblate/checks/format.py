# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from collections import Counter, defaultdict
from heapq import merge
from typing import TYPE_CHECKING, ClassVar, Literal

from django.utils.functional import SimpleLazyObject
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, gettext_lazy

from weblate.checks.base import (
    Highlight,
    SourceCheck,
    TargetCheck,
    check_alternatives,
    merge_diagnostics,
)
from weblate.utils.html import format_html_join_comma, list_to_tuples
from weblate.utils.java import iter_java_message_matches
from weblate.utils.regex import builtin_regex_finditer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django_stubs_ext import StrOrPromise

    from weblate.checks.base import MissingExtraDict
    from weblate.trans.models import Unit
    from weblate.utils.regex import RegexMatch

    from .models import Check


PYTHON_PRINTF_MATCH = re.compile(
    r"""
    %(                          # initial %
          (?:\((?P<key>[^)]+)\))?    # Python style variables, like %(var)s
    (?P<fullvar>
        [ +#-]*                 # flags
        (?:\d+)?                # width
        (?:\.\d+)?              # precision
        (hh|h|l|ll)?         # length formatting
        (?P<type>[a-zA-Z%])        # type (%s, %d, etc.)
        |)                      # incomplete format string
    )""",
    re.VERBOSE,
)

PYTHON_PRINTF_BARE_MATCH = re.compile(
    r"""
    %(                          # initial %
        [ +#-]*                 # flags
        (?:\d+)?                # width
        (?:\.\d+)?              # precision
        (hh|h|l|ll)?            # length formatting
        [a-zA-Z%]               # type
        |)                      # incomplete format string
    """,
    re.VERBOSE,
)


def iter_python_printf_matches(string: str) -> Iterable[re.Match[str]]:
    """Avoid searching for a missing mapping-key closer at every percent sign."""
    last_closing = string.rfind(")")
    consumed = 0
    for opener in re.finditer(r"%", string):
        start = opener.start()
        if start < consumed:
            continue
        regexp = (
            PYTHON_PRINTF_BARE_MATCH
            if string.startswith("%(", start) and last_closing <= start + 2
            else PYTHON_PRINTF_MATCH
        )
        match = regexp.match(string, start)
        if match is not None:
            yield match
            consumed = match.end()


SCHEME_PRINTF_MATCH = re.compile(
    r"""
    ~(                          # initial ~
        (?:(?P<ord>\d+)@\*~)?   # variable order, like ~1@*~d
        (?P<fullvar>
          (?:                   # any number of comma-separated parameters
            #([+-]?\d+|\'.|[vV]|#)
            ([+-]?\d+|'.|[vV]|\#)
            (, ([+-]?\d+|'.|[vV]|\#))*
          )?
          :?
          @?
          (?P<type>[a-zA-Z%\$\?&_/|!\[\]\(\)~]) # type (~a, ~s, etc.)
        |)                      # incomplete format string
    )""",
    re.VERBOSE,
)


PHP_PRINTF_MATCH = re.compile(
    r"""
    %(                          # initial %
          (?:(?P<ord>\d+)\$)?   # variable order, like %1$s
    (?P<fullvar>
        [ +#-]*                 # flags
        (?:\d+)?                # width
        (?:\.\d+)?              # precision
        (hh|h|l|ll)?         # length formatting
        (?P<type>[a-zA-Z%])        # type (%s, %d, etc.)
        |)                      # incomplete format string
    )""",
    re.VERBOSE,
)


C_PRINTF_MATCH = re.compile(
    r"""
    %(                          # initial %
          (?:(?P<ord>\d+)\$)?   # variable order, like %1$s
    (?P<fullvar>
        [ +#'-]*                # flags
        (?:\d+)?                # width
        (?:\.\d+)?              # precision
        (hh|ll|h|l)?         # length formatting; longer alternatives first, so %lld is not read as %ll
        (?P<type>[a-zA-Z%])        # type (%s, %d, etc.)
        |)                      # incomplete format string
    )""",
    re.VERBOSE,
)

OBJC_PRINTF_MATCH = re.compile(
    r"""
    %(                          # initial %
          (?:(?P<ord>\d+)\$)?   # variable order, like %1$@
    (?P<fullvar>
        \#@[^@]+@              # Stringsdict token like %#@name@
        |[ +#'-]*              # flags
        (?:\d+)?               # width
        (?:\.\d+)?             # precision
        (hh|ll|h|l|z|t|j|q|L)?  # length formatting
        (?P<type>[a-zA-Z@%])   # type (%s, %d, %@ etc.)
        |)                     # incomplete format string
    )""",
    re.VERBOSE,
)

# index, width and precision can be '*', in which case their value
# will be read from the next element in the Args array
PASCAL_FORMAT_MATCH = re.compile(
    r"""
    %(                          # initial %
        (?:(?P<ord>\*|\d+):)?   # variable index, like %0:s
        (?P<fullvar>
            -?                  # left align
            (?:\*|\d+)?         # width
            (\.(?:\*|\d+))?     # precision
            (?P<type>[defgmnpsuxDEFGMNPSUX%]) # type (%s, %d, etc.)
        |)                      # incomplete format string
    )""",
    re.VERBOSE,
)

PYTHON_BRACE_MATCH = re.compile(
    r"""
    }(})|                                 # escaped {
    {({)|                                 # escaped }
    {(                                  # initial {
        |                               # blank for position based
        (?P<field>
            [0-9]+|                     # numerical
            [_A-Za-z][_0-9A-Za-z]*      # identifier
        )
        (?P<attr>
            \.[_A-Za-z][_0-9A-Za-z]*    # attribute identifier
            |\[[^]]+\]                  # index identifier

        )*
        (?P<conversion>
            ![rsa]
        )?
        (?P<format_spec>
            :
            .?                          # fill
            [<>=^]?                     # align
            [+ -]?                      # sign
            [#]?                        # alternate
            0?                          # 0 prefix
            (?:[1-9][0-9]*)?            # width
            ,?                          # , separator
            (?:\.[1-9][0-9]*)?          # precision
            [bcdeEfFgGnosxX%]?          # type
        )?
    )}                          # trailing }
    """,
    re.VERBOSE,
)

_PYTHON_BRACE_FIELD = re.compile(r"(?:[0-9]+|[_A-Za-z][_0-9A-Za-z]*)")
_PYTHON_BRACE_ATTRIBUTE = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_PYTHON_BRACE_SPEC = re.compile(
    r":.?[<>=^]?[+ -]?#?0?(?:[1-9][0-9]*)?,?(?:\.[1-9][0-9]*)?"
    r"[bcdeEfFgGnosxX%]?}"
)


def _python_brace_end(string: str, start: int, next_closing: list[int]) -> int:
    position = start + 1
    field = _PYTHON_BRACE_FIELD.match(string, position)
    if field is not None:
        position = field.end()
        while position < len(string):
            if string[position] == ".":
                attribute = _PYTHON_BRACE_ATTRIBUTE.match(string, position + 1)
                if attribute is None:
                    break
                position = attribute.end()
            elif string[position] == "[":
                closing = next_closing[position + 1]
                if closing <= position + 1:
                    break
                position = closing + 1
            else:
                break
    if string[position : position + 2] in {"!r", "!s", "!a"}:
        position += 2
    if position < len(string) and string[position] == ":":
        spec = _PYTHON_BRACE_SPEC.match(string, position)
        return spec.end() if spec is not None else -1
    return position + 1 if position < len(string) and string[position] == "}" else -1


def iter_python_brace_matches(string: str) -> Iterable[re.Match[str]]:
    """Find brace formats without retrying long index contents at every opener."""
    if "{" not in string and "}" not in string:
        return
    next_closing = [-1] * (len(string) + 1)
    closing = -1
    for position in range(len(string) - 1, -1, -1):
        if string[position] == "]":
            closing = position
        next_closing[position] = closing

    consumed = 0
    for opener in re.finditer(r"[{}]", string):
        start = opener.start()
        if start < consumed:
            continue
        if string[start : start + 2] in {"{{", "}}"}:
            end = start + 2
        elif string[start] == "}":
            continue
        else:
            end = _python_brace_end(string, start, next_closing)
        if end == -1:
            continue
        match = PYTHON_BRACE_MATCH.match(string, start)
        if match is not None and match.end() == end:
            yield match
            consumed = end


CPP_FORMAT_MATCH = re.compile(
    r"""
    }(})|                       # escaped }
    {({)|                       # escaped {
    {(                          # initial {
        [0-9]*                  # argument index
        (?::                    # format specification
            (?:[^{}]|{[0-9]*})* # nested width or precision
        )?
    )}                          # trailing }
    """,
    re.VERBOSE,
)

CPP_FORMAT_INDEX = re.compile(r"(^|{)([0-9]*)")
CPP_CHRONO_SPEC = re.compile(
    r"((?:[^{}][<^>]|[<^>])?(?:[1-9][0-9]*|{[0-9]+})?"
    r"(?:\.(?:[0-9]+|{[0-9]+}))?L?)(%[^{}]*)",
    re.DOTALL,
)
CPP_CHRONO_CONVERSION = re.compile(
    r"%(?:[aAbBcCdDeFgGhHIjmMnprRStTuUVwWxXyYzZqQ%]|E[cCxXyYz]|O[deHImMSuUVwWyz])"
)


def normalize_cpp_chrono_spec(spec: str) -> str:
    """Retain the prefix and conversion multiset of a chrono specification."""
    match = CPP_CHRONO_SPEC.fullmatch(spec)
    if match is None:
        return spec
    prefix, chrono = match.groups()
    if "%" in CPP_CHRONO_CONVERSION.sub("", chrono):
        return spec
    return prefix + "".join(sorted(CPP_CHRONO_CONVERSION.findall(chrono)))


PERL_BRACE_MATCH = re.compile(r"({([a-zA-Z0-9_]+)})")

C_SHARP_MATCH = re.compile(
    r"""
        }(})|                           # escaped }
        {({)|                           # escaped {
        {                               # initial {
        (?P<arg>\d+                     # variable order
            |[a-zA-Z_][a-zA-Z0-9_]*     # or interpolated identifier
            (?:\.[a-zA-Z_][a-zA-Z0-9_]*)*  # with member access
        )
        \s*                             # optional space after argument
        (?P<width>
            ,\s*-?\d+\s*                # comma and signed alignment width
        )?
        (?P<format>
            :                           # ':' identifier
            ((
                [a-zA-Z0#.,\s]*+        # type
                (?:\d+)?                # numerical
            ))?
        )?
    }                                   # Ending }
    """,
    re.VERBOSE,
)

JAVA_MATCH = re.compile(
    r"""
        %((?![\s])                     # initial % (no space after)
          (?:(?P<ord>\d+)\$)?          # variable order, like %1$s
    (?P<fullvar>
        [-.#+0,(]*+                    # flags
        (?:\d+)?                       # width
        (?:\.\d+)?                     # precision
        (?P<type>
            ((?<![tT])[tT][A-Za-z]|[A-Za-z])|%) # type (%s, %d, %td, etc.)
       )
    )
    """,
    re.VERBOSE,
)

JAVA_MESSAGE_MATCH = re.compile(
    r"""
    {                                   # initial {
        (?P<arg>\d+)                    # variable order
        \s*+                            # Do not retry the same spaces in the final group
        (
        ,\s*(?P<format>[a-z]+)          # format type
        (,\s*(?P<style>\S+))?            # format style
        )?
        \s*
    }                                   # Ending }
    """,
    re.VERBOSE,
)

I18NEXT_MATCH = re.compile(
    r"""
    (
    \$t\((.+?)\)      # nesting
    |
    {{(.+?)}}         # interpolation
    )
    """,
    re.VERBOSE,
)
I18NEXT_OPENER_MATCH = re.compile(r"\$t\(|{{")
ES_TEMPLATE_MATCH = re.compile(
    r"""
    \${             # start symbol
        (([^}]++))  # variable name; cleanup removes whitespace
    }               # end symbol
    """,
    re.VERBOSE,
)


PERCENT_MATCH = re.compile(r"(%([a-zA-Z0-9_]+)%)")

VUE_MATCH = re.compile(
    r"""
    (
    %?{([^}]++)}
    |
# See https://github.com/kazupon/vue-i18n/blob/44ff0b9/src/index.js#L30
# but without case
    (?:@(?:\.[a-z]+)?:(?:[\w\-_|./]+|\([\w\-_:|./]+\)))
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)
VUE_LINK_MATCH = re.compile(
    r"(@(?:\.[a-z]+)?:(?:[\w\-|./]+|\([\w\-_:|./]+\)))",
    re.IGNORECASE,
)
VUE_BRACE_MATCH = re.compile(r"(%?{([^}]++)})")

WHITESPACE = re.compile(r"\s+")

# See https://github.com/Automattic/wp-calypso/blob/899d4cba090893f5a62012a08a6d0a4e8d028d98/packages/interpolate-components/src/tokenize.js#L30
AUTOMATTIC_COMPONENTS_MATCH = re.compile(r"(\{\{/?\s*\w+\s*/?}})")
LARAVEL_MATCH = re.compile(r"(:[A-Za-z][A-Za-z0-9_]*)")


def c_format_is_position_based(string: str) -> bool:
    return "$" not in string and string != "%"


def objc_format_is_position_based(string: str) -> bool:
    # Stringsdict tokens like %#@name@ are named references, not positional
    if string.startswith("#@"):
        return False
    return "$" not in string and string != "%"


def pascal_format_is_position_based(string: str) -> bool:
    return ":" not in string and string != "%"


def scheme_format_is_position_based(string: str) -> bool:
    return "@*" not in string and string != "~"


def python_format_is_position_based(string: str) -> bool:
    return "(" not in string and string not in {"{", "}"}


def cpp_format_is_position_based(string: str) -> bool:
    return not string or string.startswith(":")


# ruff: ignore[reimplemented-operator]
def name_format_is_position_based(string: str) -> bool:
    return not string


def format_not_position_based(string: str) -> bool:
    return False


def extract_string_simple(match: RegexMatch) -> str:
    return match.group(1)


def extract_string_python_brace(match: RegexMatch) -> str:
    # 1 and 2 are escaped braces and 3 is the actual match of format string
    return match.group(1) or match.group(2) or match.group(3)


def extract_string_c_sharp(match: RegexMatch) -> str:
    # 1 and 2 are escaped braces, arg is the actual match of format string
    return match.group(1) or match.group(2) or match.group("arg")


FLAG_RULES: dict[
    str,
    tuple[
        re.Pattern,
        Callable[[str], bool],
        Callable[[RegexMatch], str],
    ],
] = {
    "python-format": (
        PYTHON_PRINTF_MATCH,
        python_format_is_position_based,
        extract_string_simple,
    ),
    "php-format": (
        PHP_PRINTF_MATCH,
        c_format_is_position_based,
        extract_string_simple,
    ),
    "c-format": (
        C_PRINTF_MATCH,
        c_format_is_position_based,
        extract_string_simple,
    ),
    "object-pascal-format": (
        PASCAL_FORMAT_MATCH,
        pascal_format_is_position_based,
        extract_string_simple,
    ),
    "perl-format": (C_PRINTF_MATCH, c_format_is_position_based, extract_string_simple),
    "perl-brace-format": (
        PERL_BRACE_MATCH,
        name_format_is_position_based,
        extract_string_simple,
    ),
    "javascript-format": (
        C_PRINTF_MATCH,
        c_format_is_position_based,
        extract_string_simple,
    ),
    "lua-format": (
        C_PRINTF_MATCH,
        c_format_is_position_based,
        extract_string_simple,
    ),
    "python-brace-format": (
        PYTHON_BRACE_MATCH,
        name_format_is_position_based,
        extract_string_python_brace,
    ),
    "cpp-format": (
        CPP_FORMAT_MATCH,
        cpp_format_is_position_based,
        extract_string_python_brace,
    ),
    "c++-format": (
        CPP_FORMAT_MATCH,
        cpp_format_is_position_based,
        extract_string_python_brace,
    ),
    "scheme-format": (
        SCHEME_PRINTF_MATCH,
        scheme_format_is_position_based,
        extract_string_simple,
    ),
    "c-sharp-format": (
        C_SHARP_MATCH,
        name_format_is_position_based,
        extract_string_c_sharp,
    ),
    "java-printf-format": (
        JAVA_MATCH,
        c_format_is_position_based,
        extract_string_simple,
    ),
    "automattic-components-format": (
        AUTOMATTIC_COMPONENTS_MATCH,
        format_not_position_based,
        extract_string_simple,
    ),
    "laravel-format": (
        LARAVEL_MATCH,
        name_format_is_position_based,
        extract_string_simple,
    ),
    "objc-format": (
        OBJC_PRINTF_MATCH,
        objc_format_is_position_based,
        extract_string_simple,
    ),
}


class BaseFormatCheck(TargetCheck):
    """Base class for format string checks."""

    regexp: re.Pattern[str] | None = None
    plural_parameter_regexp: re.Pattern[str] | None = None
    default_disabled = True
    normalize_remove: ClassVar[set[str]] = set()

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        """Check single unit, handling plurals."""
        return any(self.check_generator(sources, targets, unit))

    @staticmethod
    def timeout_result() -> MissingExtraDict:
        return {
            "missing": [],
            "extra": [],
            "errors": [gettext("Format matching exceeded its time limit.")],
        }

    def check_generator(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> Iterable[Literal[False] | MissingExtraDict]:
        try:
            yield from self._check_generator(sources, targets, unit)
        except TimeoutError:
            yield self.timeout_result()

    def _check_generator(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> Iterable[Literal[False] | MissingExtraDict]:
        if unit.has_multiple_values(sources, targets):
            for failures in check_alternatives(
                sources,
                targets,
                lambda source, target: self.check_format(source, target, False, unit),
            ):
                if failures:
                    yield merge_diagnostics(failure for failure in failures if failure)
                else:
                    yield False
            return

        # Special case languages with single plural form
        if len(sources) > 1 and len(targets) == 1:
            yield self.check_format(sources[1], targets[0], False, unit)
            return

        # Use plural as source in case singular misses format string and plural has it
        if (
            len(sources) > 1
            and not self.extract_matches(sources[0])
            and self.extract_matches(sources[1])
        ):
            source = sources[1]
        else:
            source = sources[0]

        # Fetch plural examples
        plural_examples = SimpleLazyObject(lambda: unit.translation.plural.examples)

        # Check singular
        yield self.check_format(
            source,
            targets[0],
            # Allow to skip format string in case there is single plural or in special
            # case of 0, 1 plural. It is technically wrong, but in many cases there
            # won't be 0 so don't trigger too many false positives.
            # Some formats do strict linting here, so be strict on those as well.
            len(sources) > 1
            and "strict-format" not in unit.all_flags
            and (
                len(plural_examples[0]) == 1
                or (
                    plural_examples[0] == ["0", "1"]
                    and not unit.translation.component.file_format_cls.strict_format_plurals
                )
            ),
            unit,
        )

        # Do we have more to check?
        if len(sources) == 1:
            return

        # Check plurals against plural from source
        for i, target in enumerate(targets[1:]):
            yield self.check_format(
                sources[1], target, len(plural_examples[i + 1]) == 1, unit
            )

    def cleanup_string(self, text: str) -> str:
        return text

    def normalize(self, matches: list[str]) -> list[str]:
        if not self.normalize_remove:
            return matches
        return [m for m in matches if m not in self.normalize_remove]

    def extract_string(self, match: RegexMatch) -> str:
        return extract_string_simple(match)

    def iter_matches(self, string: str) -> Iterable[RegexMatch]:
        if self.regexp is None:
            return ()
        return builtin_regex_finditer(self.regexp, string)

    def may_have_matches(self, text: str) -> bool:
        """Return False only when text cannot contain any format matches."""
        return True

    def extract_matches(self, string: str) -> list[str]:
        if not self.may_have_matches(string):
            return []
        return [
            self.cleanup_string(self.extract_string(match))
            for match in self.iter_matches(string)
        ]

    def check_format(
        self, source: str, target: str, ignore_missing: bool, unit: Unit
    ) -> Literal[False] | MissingExtraDict:
        try:
            return self._check_format(source, target, ignore_missing, unit)
        except TimeoutError:
            return self.timeout_result()

    def _check_format(
        self, source: str, target: str, ignore_missing: bool, unit: Unit
    ) -> Literal[False] | MissingExtraDict:
        """Check for format strings."""
        if not target or not source:
            return False

        uses_position = True

        # Calculate value and ignore mismatch in percent position
        src_matches = self.normalize(self.extract_matches(source))
        if src_matches:
            uses_position = any(self.is_position_based(x) for x in src_matches)

        tgt_matches = self.normalize(self.extract_matches(target))

        missing: list[str] = []
        extra: list[str] = []
        if not uses_position:
            src_counter = Counter(src_matches)
            tgt_counter = Counter(tgt_matches)

            if src_counter != tgt_counter:
                missing = sorted(src_counter - tgt_counter)
                extra = sorted(tgt_counter - src_counter)
        elif src_matches != tgt_matches:
            for i in range(min(len(src_matches), len(tgt_matches))):
                if src_matches[i] != tgt_matches[i]:
                    missing.append(src_matches[i])
                    extra.append(tgt_matches[i])
            missing.extend(src_matches[len(tgt_matches) :])
            extra.extend(tgt_matches[len(src_matches) :])

        # We can ignore missing format strings for first of plurals
        if ignore_missing and missing and not extra:
            return False
        if missing or extra:
            return {"missing": missing, "extra": extra}
        return False

    def is_position_based(self, string: str) -> bool:
        return False

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False

    def check_highlight(self, source: str, unit: Unit) -> Iterable[Highlight]:
        if self.should_skip(unit) or not self.may_have_matches(source):
            return
        try:
            matches = list(self.iter_matches(source))
        except TimeoutError:
            return
        for match in matches:
            yield Highlight(match.start(), match.end(), match.group(), kind="grammar")

    def format_result(self, result: MissingExtraDict) -> Iterable[StrOrPromise]:
        if (
            result["missing"]
            and all(self.is_position_based(flag) for flag in result["missing"])
            and set(result["missing"]) == set(result["extra"])
        ):
            yield format_html(
                "{} {}",
                gettext("The following format strings are in the wrong order:"),
                format_html_join_comma(
                    "{}",
                    list_to_tuples(
                        self.format_string(x) for x in sorted(set(result["missing"]))
                    ),
                ),
            )
        else:
            yield from super().format_result(result)

    def get_description(self, check_obj: Check) -> StrOrPromise:
        unit = check_obj.unit
        checks = self.check_generator(
            unit.get_effective_source_plurals(), unit.get_target_plurals(), unit
        )
        errors: list[StrOrPromise] = []

        # Merge plurals
        results = defaultdict(list)
        for result in checks:
            if result:
                for key, value in result.items():
                    results[key].extend(value)
        if any(results.values()):
            errors.extend(self.format_result(results))
        if errors:
            return format_html_join(
                mark_safe("<br />"),
                "{}",
                ((error,) for error in errors),
            )
        return super().get_description(check_obj)

    def interpolate_number(self, text: str, number: int) -> str:
        """
        Interpolates a count in the format strings.

        Attempt to find, in `text`, the placeholder for the number that controls
        which plural form is used, and replace it with `number`.

        Returns an empty string if the interpolation fails for any reason.
        """
        if not self.plural_parameter_regexp:
            # Interpolation isn't available for this format.
            msg = "Unsupported interpolation!"
            raise ValueError(msg)
        it = self.plural_parameter_regexp.finditer(text)
        match = next(it, None)
        if not match:
            return text
        if next(it, None):
            # We've found two matching placeholders. We have no way to
            # determine which one we should replace, so we give up.
            return text
        return text[: match.start()] + str(number) + text[match.end() :]


class BasePrintfCheck(BaseFormatCheck):
    """Base class for printf based format checks."""

    normalize_remove: ClassVar[set[str]] = {"%"}

    def may_have_matches(self, text: str) -> bool:
        return "%" in text

    def __init__(self) -> None:
        super().__init__()
        self.regexp, self._is_position_based, self._extract_string = FLAG_RULES[
            self.enable_string
        ]

    def is_position_based(self, string: str) -> bool:
        return self._is_position_based(string)

    def extract_string(self, match: RegexMatch) -> str:
        return self._extract_string(match)

    def format_string(self, string: str) -> str:
        return f"%{string}"

    def cleanup_string(self, text: str) -> str:
        """Remove locale-specific code from format string."""
        if "'" in text:
            return text.replace("'", "")
        return text


class PythonFormatCheck(BasePrintfCheck):
    """Check for Python format string."""

    check_id = "python_format"
    name = gettext_lazy("Python format")
    description = gettext_lazy("Python format string does not match source.")
    plural_parameter_regexp = re.compile(r"%\((?:count|number|num|n)\)[a-zA-Z]")

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        return iter_python_printf_matches(string)


class PHPFormatCheck(BasePrintfCheck):
    """Check for PHP format string."""

    check_id = "php_format"
    name = gettext_lazy("PHP format")
    description = gettext_lazy("PHP format string does not match source.")


class CFormatCheck(BasePrintfCheck):
    """Check for C format string."""

    check_id = "c_format"
    name = gettext_lazy("C format")
    description = gettext_lazy("C format string does not match source.")


class ObjCFormatCheck(BasePrintfCheck):
    """Check for Objective-C format string."""

    check_id = "objc_format"
    name = gettext_lazy("Objective-C format")
    description = gettext_lazy("Objective-C format string does not match source.")
    version_added = "5.17"


class PerlBraceFormatCheck(BaseFormatCheck):
    """Check for Perl brace format string."""

    check_id = "perl_brace_format"
    name = gettext_lazy("Perl brace format")
    description = gettext_lazy("Perl brace format string does not match source.")
    regexp = PERL_BRACE_MATCH
    plural_parameter_regexp = re.compile(r"\{(?:count|number|num|n)\}")

    def may_have_matches(self, text: str) -> bool:
        return "{" in text

    def is_position_based(self, string: str) -> bool:
        return name_format_is_position_based(string)


class PerlFormatCheck(CFormatCheck):
    """Check for Perl format string."""

    check_id = "perl_format"
    name = gettext_lazy("Perl format")
    description = gettext_lazy("Perl format string does not match source.")


class JavaScriptFormatCheck(CFormatCheck):
    """Check for JavaScript format string."""

    check_id = "javascript_format"
    name = gettext_lazy("JavaScript format")
    description = gettext_lazy("JavaScript format string does not match source.")


class LuaFormatCheck(BasePrintfCheck):
    """Check for Lua format string."""

    check_id = "lua_format"
    name = gettext_lazy("Lua format")
    description = gettext_lazy("Lua format string does not match source.")


class ObjectPascalFormatCheck(BasePrintfCheck):
    """Check for Object Pascal format string."""

    check_id = "object_pascal_format"
    name = gettext_lazy("Object Pascal format")
    description = gettext_lazy("Object Pascal format string does not match source.")
    regexp = PASCAL_FORMAT_MATCH


class SchemeFormatCheck(BasePrintfCheck):
    """Check for Scheme format string."""

    check_id = "scheme_format"
    name = gettext_lazy("Scheme format")
    description = gettext_lazy("Scheme format string does not match source.")
    normalize_remove: ClassVar[set[str]] = {"~"}

    def may_have_matches(self, text: str) -> bool:
        return "~" in text

    def format_string(self, string: str) -> str:
        return f"~{string}"


class PythonBraceFormatCheck(BaseFormatCheck):
    """Check for Python format string."""

    check_id = "python_brace_format"
    name = gettext_lazy("Python brace format")
    description = gettext_lazy("Python brace format string does not match source.")
    regexp = PYTHON_BRACE_MATCH
    plural_parameter_regexp: re.Pattern[str] | None = re.compile(
        r"\{(?:count|number|num|n)\}"
    )
    normalize_remove: ClassVar[set[str]] = {"{", "}"}

    def may_have_matches(self, text: str) -> bool:
        return "{" in text or "}" in text

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        return iter_python_brace_matches(string)

    def extract_string(self, match: RegexMatch) -> str:
        return extract_string_python_brace(match)

    def is_position_based(self, string: str) -> bool:
        return name_format_is_position_based(string)

    def format_string(self, string: str) -> str:
        return f"{{{string}}}"

    def format_result(self, result: MissingExtraDict) -> Iterable[StrOrPromise]:
        for char in ("{", "}"):
            if char in result["extra"]:
                result["extra"].remove(char)
                yield format_html(
                    gettext("Single {} encountered in the format string."),
                    self.format_value(char),
                )
        yield from super().format_result(result)

    def check_format(
        self, source: str, target: str, ignore_missing: bool, unit: Unit
    ) -> Literal[False] | MissingExtraDict:
        result = super().check_format(source, target, ignore_missing, unit)

        matches = self.iter_matches(target)
        parts = []
        position = 0
        for match in matches:
            parts.append(target[position : match.start()])
            position = match.end()
        parts.append(target[position:])
        noformat = "".join(parts)

        add_extra: list[str] = [char for char in ("{", "}") if char in noformat]

        if add_extra:
            if isinstance(result, dict):
                result["extra"].extend(add_extra)
            else:
                result = {"missing": [], "extra": add_extra}

        return result


class CppFormatCheck(PythonBraceFormatCheck):
    """Check for C++ std::format string."""

    check_id = "cpp_format"
    name = gettext_lazy("C++ format")
    description = gettext_lazy("C++ format string does not match source.")
    regexp = CPP_FORMAT_MATCH
    plural_parameter_regexp = None
    extra_enable_strings = ("c++-format",)
    version_added = "2027.1"

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        return CPP_FORMAT_MATCH.finditer(string)

    def normalize(self, matches: list[str]) -> list[str]:
        """Assign effective indices in outer-field then nested-field order."""
        next_index = 0
        indexing: set[bool] = set()

        def normalize_index(match: re.Match[str]) -> str:
            nonlocal next_index
            index = match[2]
            indexing.add(bool(index))
            if index:
                return match[0]
            result = f"{match[1]}{next_index}"
            next_index += 1
            return result

        normalized = []
        for field in super().normalize(matches):
            field = CPP_FORMAT_INDEX.sub(normalize_index, field)
            index, separator, spec = field.partition(":")
            normalized.append(index + separator + normalize_cpp_chrono_spec(spec))
        if len(indexing) > 1:
            msg = "Cannot mix automatic and explicit C++ argument indices."
            raise ValueError(msg)
        return normalized

    def _check_format(
        self, source: str, target: str, ignore_missing: bool, unit: Unit
    ) -> Literal[False] | MissingExtraDict:
        try:
            return super()._check_format(source, target, ignore_missing, unit)
        except ValueError:
            return {
                "missing": [],
                "extra": [],
                "errors": [
                    gettext("Cannot mix automatic and explicit C++ argument indices.")
                ],
            }

    def is_position_based(self, string: str) -> bool:
        return cpp_format_is_position_based(string)


class CSharpFormatCheck(BaseFormatCheck):
    """Check for C# format string."""

    check_id = "c_sharp_format"
    name = gettext_lazy("C# format")
    description = gettext_lazy("C# format string does not match source.")
    regexp = C_SHARP_MATCH
    extra_enable_strings = ("csharp-format",)
    normalize_remove: ClassVar[set[str]] = {"{", "}"}

    def extract_string(self, match: RegexMatch) -> str:
        return extract_string_c_sharp(match)

    def extract_matches(self, string: str) -> list[str]:
        # Escapes are not arguments, including when selecting a plural source.
        return self.normalize(super().extract_matches(string))

    def may_have_matches(self, text: str) -> bool:
        return "{" in text

    def is_position_based(self, string: str) -> bool:
        return name_format_is_position_based(string)

    def format_string(self, string: str) -> str:
        return f"{{{string}}}"


class LaravelFormatCheck(BasePrintfCheck):
    """Check for Laravel format string."""

    check_id = "laravel_format"
    name = gettext_lazy("Laravel format")
    description = gettext_lazy("Laravel format string does not match source.")

    def may_have_matches(self, text: str) -> bool:
        return ":" in text

    def format_string(self, string: str) -> str:
        return string


class JavaFormatCheck(BasePrintfCheck):
    """Check for Java format string."""

    check_id = "java_printf_format"
    name = gettext_lazy("Java format")
    description = gettext_lazy("Java format string does not match source.")


class JavaMessageFormatCheck(BaseFormatCheck):
    """Check for Java MessageFormat string."""

    check_id = "java_format"
    name = gettext_lazy("Java MessageFormat")
    description = gettext_lazy("Java MessageFormat string does not match source.")
    regexp = JAVA_MESSAGE_MATCH
    extra_enable_strings = ("auto-java-messageformat",)

    def may_have_matches(self, text: str) -> bool:
        return "{" in text

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        return iter_java_message_matches(string, JAVA_MESSAGE_MATCH)

    def format_string(self, string: str) -> str:
        return f"{{{string}}}"

    def should_skip(self, unit: Unit) -> bool:
        all_flags = unit.all_flags
        if self.is_ignored(all_flags):
            return True

        return not all_flags.is_active("java-format", unit.effective_source)

    def check_format(
        self, source: str, target: str, ignore_missing: bool, unit: Unit
    ) -> Literal[False] | MissingExtraDict:
        """Check for format strings."""
        if not target or not source:
            return False

        result = super().check_format(source, target, ignore_missing, unit)

        # Even number of quotes, unless in GWT which enforces this
        if (
            unit.translation.component.file_format != "gwt"
            and target.count("'") % 2 != 0
        ):
            if not result:
                result = {"missing": [], "extra": []}
            result["missing"].append("'")

        return result

    def format_result(self, result: MissingExtraDict) -> Iterable[StrOrPromise]:
        if "'" in result["missing"]:
            result["missing"].remove("'")
            yield gettext("You need to pair up an apostrophe with another one.")
        yield from super().format_result(result)


class I18NextInterpolationCheck(BaseFormatCheck):
    check_id = "i18next_interpolation"
    name = gettext_lazy("i18next interpolation")
    description = gettext_lazy("The i18next interpolation does not match source.")
    regexp = I18NEXT_MATCH
    # https://www.i18next.com/translation-function/plurals
    plural_parameter_regexp = re.compile(r"{{count}}")
    version_added = "4.0"

    def may_have_matches(self, text: str) -> bool:
        return "{{" in text or "$t(" in text

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        if not self.may_have_matches(string):
            return
        # Dot cannot cross a newline. Cache usable closers on each line so a
        # failed opener never scans the rest of the line again.
        next_paren = [-1] * (len(string) + 1)
        next_braces = [-1] * (len(string) + 1)
        paren = braces = -1
        for position in range(len(string) - 1, -1, -1):
            if string[position] == "\n":
                paren = braces = -1
            else:
                if string[position] == ")":
                    paren = position
                if string.startswith("}}", position):
                    braces = position
            next_paren[position] = paren
            next_braces[position] = braces

        position = 0
        while position < len(string):
            opener = I18NEXT_OPENER_MATCH.search(string, position)
            if opener is None:
                break
            start = opener.start()
            if opener.group() == "{{":
                closer = next_braces[start + 3] if start + 3 <= len(string) else -1
            else:
                closer = next_paren[start + 4] if start + 4 <= len(string) else -1
            if closer != -1:
                match = I18NEXT_MATCH.match(string, start)
                if match is not None:
                    yield match
                    position = match.end()
                    continue
            position = start + 1

    def cleanup_string(self, text: str) -> str:
        return WHITESPACE.sub("", text)


class ESTemplateLiteralsCheck(BaseFormatCheck):
    """Check for ES template literals."""

    check_id = "es_format"
    name = gettext_lazy("ECMAScript template literals")
    description = gettext_lazy("ECMAScript template literals do not match source.")
    regexp = ES_TEMPLATE_MATCH
    plural_parameter_regexp = re.compile(r"\$\{(?:count|number|num|n)\}")

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        closing = string.rfind("}")
        if closing == -1:
            return ()
        return ES_TEMPLATE_MATCH.finditer(string, 0, closing + 1)

    def cleanup_string(self, text: str) -> str:
        return WHITESPACE.sub("", text)

    def format_string(self, string: str) -> str:
        return f"${{{string}}}"


class PercentPlaceholdersCheck(BaseFormatCheck):
    check_id = "percent_placeholders"
    name = gettext_lazy("Percent placeholders")
    description = gettext_lazy("The percent placeholders do not match source.")
    regexp = PERCENT_MATCH
    plural_parameter_regexp = re.compile(r"%(?:count|number|num|n)%")
    version_added = "4.0"

    def may_have_matches(self, text: str) -> bool:
        return "%" in text


class VueFormattingCheck(BaseFormatCheck):
    check_id = "vue_format"
    name = gettext_lazy("Vue I18n formatting")
    description = gettext_lazy("The Vue I18n formatting does not match source.")
    regexp = VUE_MATCH
    # https://kazupon.github.io/vue-i18n/guide/pluralization.html
    plural_parameter_regexp = re.compile(r"%?\{(?:count|n)\}")

    def may_have_matches(self, text: str) -> bool:
        return "{" in text or "@" in text

    def iter_matches(self, string: str) -> Iterable[re.Match[str]]:
        closing = string.rfind("}")
        braces = (
            VUE_BRACE_MATCH.finditer(string, 0, closing + 1) if closing != -1 else ()
        )
        end = 0
        for match in merge(
            braces, VUE_LINK_MATCH.finditer(string), key=lambda item: item.start()
        ):
            if match.start() >= end:
                yield match
                end = match.end()


class AutomatticComponentsCheck(BaseFormatCheck):
    check_id = "automattic_components_format"
    name = gettext_lazy("Automattic components formatting")
    description = gettext_lazy(
        "The Automattic components' placeholders do not match the source."
    )

    def may_have_matches(self, text: str) -> bool:
        return "{{" in text

    def __init__(self) -> None:
        super().__init__()
        self.regexp, self._is_position_based, self._extract_string = FLAG_RULES[
            self.enable_string
        ]

    def is_position_based(self, string: str) -> bool:
        return self._is_position_based(string)

    def extract_string(self, match: RegexMatch) -> str:
        return self._extract_string(match)


class MultipleUnnamedFormatsCheck(SourceCheck):
    check_id = "unnamed_format"
    name = gettext_lazy("Multiple unnamed variables")
    description = gettext_lazy(
        "There are multiple unnamed variables in the string, "
        "making it impossible for translators to reorder them."
    )
    version_added = "4.1"

    def get_description(self, check_obj: Check) -> StrOrPromise:
        unit = check_obj.unit
        try:
            self._check_source_formats(unit.get_effective_source_plurals(), unit)
        except TimeoutError:
            return gettext("Format matching exceeded its time limit.")
        return super().get_description(check_obj)

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        try:
            return self._check_source_formats(sources, unit)
        except TimeoutError:
            return True

    def _check_source_formats(self, sources: list[str], unit: Unit) -> bool:
        """Check source string."""
        rules = [FLAG_RULES[flag] for flag in unit.all_flags if flag in FLAG_RULES]
        if not rules:
            return False
        found = set()
        matches: Iterable[RegexMatch]
        for regexp, is_position_based, extract_string in rules:
            if regexp is PYTHON_BRACE_MATCH:
                matches = iter_python_brace_matches(sources[0])
            elif regexp is PYTHON_PRINTF_MATCH:
                matches = iter_python_printf_matches(sources[0])
            else:
                matches = builtin_regex_finditer(regexp, sources[0])
            for match in matches:
                if is_position_based(extract_string(match)):
                    found.add((match.start(0), match.end(0)))
                    if len(found) >= 2:
                        return True
        return False
