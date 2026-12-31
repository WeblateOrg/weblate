# Copyright © Henry Wilkes <henry@torproject.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from itertools import islice
from typing import TYPE_CHECKING

from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext
from fluent.syntax import ast
from translate.storage.fluent import (
    FluentContentError,
    FluentPart,
    FluentUnit,
)

from weblate.checks.base import Highlight
from weblate.utils.fluent import (
    fluent_ast_has_empty_pattern,
    fluent_ast_is_too_complex,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from django.utils.safestring import SafeString
    from translate.storage.fluent import (
        FluentReference,
        FluentSelectorBranch,
    )

    from weblate.checks.models import Check as CheckModel
    from weblate.trans.models.unit import Unit as TransUnitModel

HighlightsType = list[Highlight]

# The variant count grows exponentially with the number of selectors. Three
# selectors with all six plural categories have 216 variants.
MAX_FLUENT_VARIANTS = 256
# Approximates the text to process for all variants: variants * string length.
MAX_FLUENT_VARIANTS_LENGTH = 1_000_000
MAX_FLUENT_DESCRIPTION_ERRORS = 50
# Compiling a regular expression with many alternatives is slow.
MAX_FLUENT_HIGHLIGHT_PATTERNS = 64


class FluentComplexityError(Exception):
    """A Fluent value would take disproportionate resources to analyze."""


# Recursion can still overflow when the call stack is already deep.
FLUENT_COMPLEXITY_ERRORS = (FluentComplexityError, RecursionError)


def fluent_complexity_description() -> str:
    """Return description for a check which could not analyze the string."""
    return gettext("The Fluent value could not be checked because it is too complex.")


def fluent_too_complex_error() -> str:
    """Return the syntax error for a value which is beyond the limits."""
    return gettext("the value is too complex or nested too deeply")


def _count_variants(branch: FluentSelectorBranch) -> int:
    """Count the paths branch_paths() would generate, without enumerating them."""
    count = 1
    for node in branch.child_nodes:
        count *= sum(_count_variants(child) for child in node.child_branches)
        if count > MAX_FLUENT_VARIANTS:
            # Already over the limit, the exact count is not needed.
            return count
    return count


def bounded_branch_paths(
    branch: FluentSelectorBranch, source_length: int
) -> Iterator[list[FluentSelectorBranch]]:
    """
    Return all variants of the branch if they can be processed.

    :raises FluentComplexityError: if there are too many variants
    """
    count = _count_variants(branch)
    if count > MAX_FLUENT_VARIANTS or (
        count > 1 and count * source_length > MAX_FLUENT_VARIANTS_LENGTH
    ):
        raise FluentComplexityError
    return branch.branch_paths()


def translation_from_check(
    check_model: CheckModel,
) -> tuple[TransUnitModel, str, str]:
    """Extract a translation unit, source and target from a Check Model."""
    unit = check_model.unit
    # Do not currently support plurals.
    return (unit, unit.get_effective_source_plurals()[0], unit.get_target_plurals()[0])


def format_html_code(
    format_string: str,
    **kwargs: str,
) -> SafeString:
    """Wrap each keyword argument in a <code> tag."""
    safe_kwargs = {
        key: format_html("<code>{value}</code>", value=value)
        for key, value in kwargs.items()
    }
    if safe_kwargs:
        return format_html(escape(format_string), **safe_kwargs)
    # ruff: ignore[suspicious-mark-safe-usage]
    return mark_safe(escape(format_string))


def format_html_error_list(errors: Iterable[str]) -> SafeString:
    """Return an HTML SafeString with each given error on a new line."""
    return format_html_join(
        mark_safe("<br />"),
        "{}",
        ((err,) for err in islice(errors, MAX_FLUENT_DESCRIPTION_ERRORS)),
    )


def variant_name(branches: list[FluentSelectorBranch]) -> str:
    """Get a variant name for the given branch path."""
    if not branches:
        return ""
    return f"[{']['.join(branch.key for branch in branches)}]"


class FluentPatterns:
    """Patterns from fluent EBNF."""

    BLANK = r"(?: |\n|\r\n)*+"
    # Match string or number literals.
    ESCAPED_CHAR = r'(\\\\|\\"|\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{6})'
    STRING_LITERAL = rf'"({ESCAPED_CHAR}|[^"\\])*"'
    NUMBER_LITERAL = r"-?[0-9]+(\.[0-9]+)?"
    IDENTIFIER = r"[a-zA-Z][a-zA-Z0-9_-]*"
    NAMED_ARGUMENT = f"{IDENTIFIER}{BLANK}:{BLANK}({STRING_LITERAL}|{NUMBER_LITERAL})"
    NAMED_ARGUMENT_LIST = rf"({NAMED_ARGUMENT}{BLANK},{BLANK})*({NAMED_ARGUMENT})?"
    NAMED_ARGUMENTS_CALL = BLANK + r"\(" + BLANK + NAMED_ARGUMENT_LIST + BLANK + r"\)"

    @classmethod
    def placeable(cls, expression: str) -> str:
        """Wrap a fluent expression in placeable."""
        return r"\{" + cls.BLANK + expression + cls.BLANK + r"\}"

    @classmethod
    def reference(cls, ref: FluentReference) -> str:
        """Return a placeable pattern for the given reference."""
        # NOTE: Technically a reference may appear as direct function argument
        # rather than placeables (with the curly braces).  However, we don't
        # expect such references to be common, and they can always include the
        # surrounding braces within the function to achieve the same result.
        # This is most likely to come up for variables. E.g. NUMBER($num).
        # However, it becomes much more difficult to match this expression
        # for highlighting.
        if ref.type_name == "message":
            # Message and message attribute refs do not accept parameters.
            return cls.placeable(re.escape(ref.name))
        if ref.type_name == "term":
            # Term references can accept parameters.
            # NOTE: Technically, positional parameters are allowed by the fluent
            # syntax, which can generally be quite complex expressions. However,
            # a Term would not be able to access this positional information.
            # Instead, we just build the regex to match named arguments, which
            # can only be string or number literals.
            return cls.placeable(
                rf"-{re.escape(ref.name)}({cls.NAMED_ARGUMENTS_CALL})?"
            )
        if ref.type_name == "variable":
            return cls.placeable(r"\$" + re.escape(ref.name))
        return ""

    # Match a completed string or number placeable.
    OPENING_PLACEABLE_REGEX = re.compile(r"(?:\{" + BLANK + r")+")
    LITERAL_PLACEABLE_REGEX = re.compile(
        # One or more "{". This should capture cases where the literal is
        # double-wrapped. E.f. { { "literal" } }
        r"(\{"
        + BLANK
        + r")+"
        + r"((?P<string>"
        + STRING_LITERAL
        + ")|(?P<number>"
        + NUMBER_LITERAL
        + r"))"
        # One of more "}".
        # NOTE: In order to be valid Fluent syntax, this should match
        # the same number of opening brackets. We assume the caller is
        # working on such a source with valid Fluent syntax.
        + r"("
        + BLANK
        + r"\})+"
    )

    ESCAPED_CHAR_REGEX = re.compile(ESCAPED_CHAR)

    @classmethod
    def split_literal_expressions(
        cls, source: str
    ) -> Iterator[tuple[int, str, str | None]]:
        """
        Remove all Fluent literal expressions from the given source.

        Returns the non-literal parts of the source as a list of 3-tuples of the
        part's starting offset in the source, its text, and the literal content
        stripped of any surrounding placeholder brackets. The literal content
        will be None for the final entry.
        """
        pos = 0
        for opening_match in cls.OPENING_PLACEABLE_REGEX.finditer(source):
            if opening_match.start() < pos:
                continue
            # Each opening brace run is checked once. A failed match cannot
            # begin at a later brace in that same run.
            literal_match = cls.LITERAL_PLACEABLE_REGEX.match(
                source, opening_match.start()
            )
            if literal_match is None:
                continue
            string_literal = literal_match.group("string")
            if string_literal is None:
                literal = literal_match.group("number")
            else:
                literal = ""
                for index, chars in enumerate(
                    # Remove outer quotes from string literal.
                    cls.ESCAPED_CHAR_REGEX.split(string_literal[1:-1])
                ):
                    if not index % 2:
                        # Not an escaped character.
                        literal += chars
                    elif chars in {'\\"', "\\\\"}:
                        # Unescape the character by removing the "\".
                        literal += chars[1:]
                    else:
                        # Remove the leading "\u" or "\U" and convert hex
                        # sequence to a number.
                        # ruff: ignore[int-on-sliced-str]
                        unicode_point = int(chars[2:], 16)
                        try:
                            # Try unescape the unicode sequence.
                            literal += (
                                "\ufffd"
                                if 0xD800 <= unicode_point <= 0xDFFF
                                else chr(unicode_point)
                            )
                        except ValueError:
                            # Number was too big (and not a valid unicode
                            # character).
                            # Just include the escaped sequence as it was.
                            literal += chars
            yield (
                pos,
                source[pos : literal_match.start()],
                literal,
            )
            pos = literal_match.end()
        yield (pos, source[pos:], None)

    @classmethod
    def highlight_source(
        cls, source: str, highlight_patterns: Iterable[str]
    ) -> HighlightsType:
        """
        Generate a list of highlights for the given source.

        Highlights all matches for the patterns in highlight_patterns, except
        within a literal expression.
        """
        unique_highlights = list(
            islice(
                dict.fromkeys(p for p in highlight_patterns if p),
                MAX_FLUENT_HIGHLIGHT_PATTERNS,
            )
        )
        if not unique_highlights:
            return []
        regex = re.compile("|".join(unique_highlights), flags=re.MULTILINE)
        highlights: HighlightsType = []
        for start, text, _ in cls.split_literal_expressions(source):
            # NOTE: text may be empty if two literals touch.
            highlights.extend(
                Highlight(
                    start + match.start(),
                    start + match.end(),
                    match.group(),
                    kind="grammar",
                )
                for match in regex.finditer(text)
            )
        return highlights


class FluentUnitConverter:
    """Convert a translation unit into a FluentUnit."""

    def __init__(self, unit: TransUnitModel, source: str) -> None:
        self.unit = unit
        self.source = source

    def fluent_type(self) -> str:
        """Get the fluent type of the given translation unit."""
        flags = self.unit.all_flags
        if flags.has_value("fluent-type"):
            return flags.get_value("fluent-type")
        # Guess based on id.
        if self.unit.context and self.unit.context.startswith("-"):
            return "Term"
        return "Message"

    def to_fluent_unit(self) -> FluentUnit | None:
        """Convert the given translation unit into a FluentUnit."""
        if not self.source:
            return None
        fluent_type = self.fluent_type()
        try:
            return FluentUnit(
                source=self.source, unit_id=self.unit.context, fluent_type=fluent_type
            )
        except ValueError:
            # Unexpected error. E.g. from invalid id.
            # We return a default Message unit instead.
            return FluentUnit(source=self.source)

    def to_fluent_parts(self) -> list[FluentPart] | None:
        """Convert the given translation unit into fluent parts."""
        unit = self.to_fluent_unit()
        if unit is None:
            return None
        if unit.fluent_type not in {"Message", "Term"}:
            return []
        try:
            entry = unit.to_entry()
        except (FluentContentError, RecursionError):
            return None
        if not isinstance(entry, (ast.Message, ast.Term)):
            return []
        # Reported by get_syntax_error. Check before building the selector tree.
        if fluent_ast_is_too_complex(entry) or fluent_ast_has_empty_pattern(entry):
            return None
        parts = [FluentPart("", entry.value)] if entry.value else []
        parts.extend(FluentPart(attr.id.name, attr.value) for attr in entry.attributes)
        return parts

    def get_syntax_error(self) -> str | None:
        """Get the syntax error that would be produced for the unit."""
        unit = self.to_fluent_unit()
        if unit is None:
            return None
        try:
            syntax_error = unit.get_syntax_error()
            if syntax_error:
                return syntax_error
            entry = unit.to_entry()
        except RecursionError:
            return fluent_too_complex_error()
        # Writing such a value to the file would fail.
        if entry is not None and fluent_ast_is_too_complex(entry):
            return fluent_too_complex_error()
        if entry is not None and fluent_ast_has_empty_pattern(entry):
            return gettext("the value contains an empty Fluent pattern")
        return None
