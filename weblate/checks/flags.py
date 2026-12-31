# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: file-ignore[hardcoded-password-string]

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any, ClassVar, NotRequired, TypedDict

from django.core.exceptions import ValidationError
from django.utils.translation import get_language, gettext, gettext_lazy
from lxml import etree

from weblate.checks.models import CHECKS
from weblate.checks.parser import (
    FLAGS_PARSER,
    FLAGS_PARSER_LOCK,
    MAX_FLAG_SEPARATORS,
    SYNTAXCHARS,
    FlagLimitError,
    check_flag_separators,
    length_validation,
    multi_value_flag,
    single_value_flag,
    validate_float,
)
from weblate.fonts.utils import get_font_weight
from weblate.trans.autofixes import AUTOFIXES
from weblate.trans.defines import VARIANT_KEY_LENGTH
from weblate.utils.html import is_auto_safe_html_source
from weblate.utils.java import iter_java_message_matches
from weblate.utils.regex import compile_builtin_regex

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from django_stubs_ext import StrOrPromise


FlagValue = str | re.Pattern[str]
RawFlagValues = tuple[FlagValue, ...]
FlagTuple = tuple[str, *tuple[FlagValue, ...]]
FlagItem = str | FlagTuple
FlagItems = Iterable[FlagItem]
FlagValueParser = Callable[[tuple[Any, ...]], Any]


@dataclass(frozen=True)
class AutoFlagHandler:
    auto_flag: str
    name: StrOrPromise
    detector: Callable[[str, Flags], bool]
    ignore_flag: str | None = None


AUTO_JAVA_MESSAGEFORMAT_MATCH = re.compile(
    r"""
    {                                   # initial {
        \s*
        \d+                             # variable order
        \s*
        (
        ,\s*[a-z]+                      # format type
        (,\s*\S+)?                      # format style
        )?
        \s*
    }                                   # ending }
    """,
    re.VERBOSE,
)


def is_auto_java_messageformat_source(source: str, flags: Flags) -> bool:
    del flags
    return (
        next(
            iter_java_message_matches(
                source, AUTO_JAVA_MESSAGEFORMAT_MATCH, leading_space=True
            ),
            None,
        )
        is not None
    )


AUTO_FLAG_HANDLERS = {
    "safe-html": AutoFlagHandler(
        auto_flag="auto-safe-html",
        name=gettext_lazy("Conditional safe HTML"),
        detector=is_auto_safe_html_source,
        ignore_flag="ignore-safe-html",
    ),
    "java-format": AutoFlagHandler(
        auto_flag="auto-java-messageformat",
        name=gettext_lazy("Automatically detect Java MessageFormat"),
        detector=is_auto_java_messageformat_source,
        ignore_flag="ignore-java-format",
    ),
}


def discard_flag_validation(name: str) -> None:
    """Raise ValueError when parameter is not a valid flag name."""
    if (
        name not in TYPED_FLAGS
        and name not in PLAIN_FLAGS
        and name not in IGNORE_CHECK_FLAGS
    ):
        msg = f"Does not match flag name: {name}"
        raise ValueError(msg)


PLAIN_FLAGS: dict[str, StrOrPromise] = {
    check.enable_string: check.name
    for check in CHECKS.values()
    if check.default_disabled and not check.param_type
}
TYPED_FLAGS: dict[str, StrOrPromise] = {
    check.enable_string: check.name for check in CHECKS.values() if check.param_type
}
TYPED_FLAGS_ARGS: dict[str, FlagValueParser] = {
    check.enable_string: check.param_type
    for check in CHECKS.values()
    if check.param_type
}

PLAIN_FLAGS["rst-text"] = gettext_lazy("RST text")
PLAIN_FLAGS["md-text"] = gettext_lazy("Markdown text")
PLAIN_FLAGS["xml-text"] = gettext_lazy("XML text")
PLAIN_FLAGS["url"] = gettext_lazy("URL")
PLAIN_FLAGS["read-only"] = gettext_lazy("Read-only")
PLAIN_FLAGS["strict-same"] = gettext_lazy("Strict unchanged check")
PLAIN_FLAGS["strict-format"] = gettext_lazy("Strict format string checks")
PLAIN_FLAGS["forbidden"] = gettext_lazy("Forbidden translation")
PLAIN_FLAGS["terminology"] = gettext_lazy("Terminology")
PLAIN_FLAGS["ignore-all-checks"] = gettext_lazy("Ignore all checks")
PLAIN_FLAGS["case-insensitive"] = gettext_lazy("Use case insensitive placeholders")
PLAIN_FLAGS["font-monospace"] = gettext_lazy("Monospace font")
PLAIN_FLAGS.update(
    {handler.auto_flag: handler.name for handler in AUTO_FLAG_HANDLERS.values()}
)

DISCARD_FLAG = "discard"

TYPED_FLAGS["font-family"] = gettext_lazy("Font family")
TYPED_FLAGS_ARGS["font-family"] = single_value_flag(str)
TYPED_FLAGS["font-size"] = gettext_lazy("Font size")
TYPED_FLAGS_ARGS["font-size"] = single_value_flag(int)
TYPED_FLAGS["font-weight"] = gettext_lazy("Font weight")
TYPED_FLAGS_ARGS["font-weight"] = single_value_flag(get_font_weight)
TYPED_FLAGS["font-spacing"] = gettext_lazy("Font spacing")
TYPED_FLAGS_ARGS["font-spacing"] = single_value_flag(float, validate_float)
TYPED_FLAGS["icu-flags"] = gettext_lazy("ICU MessageFormat flags")
TYPED_FLAGS_ARGS["icu-flags"] = multi_value_flag(str)
TYPED_FLAGS["icu-tag-prefix"] = gettext_lazy("ICU MessageFormat tag prefix")
TYPED_FLAGS_ARGS["icu-tag-prefix"] = single_value_flag(str)
TYPED_FLAGS["priority"] = gettext_lazy("Priority")
TYPED_FLAGS_ARGS["priority"] = single_value_flag(int)
TYPED_FLAGS["max-length"] = gettext_lazy("Maximum length of translation")
TYPED_FLAGS_ARGS["max-length"] = single_value_flag(int)
TYPED_FLAGS["replacements"] = gettext_lazy("Replacements while rendering")
TYPED_FLAGS_ARGS["replacements"] = multi_value_flag(str, modulo=2)
TYPED_FLAGS["variant"] = gettext_lazy("String variant")
TYPED_FLAGS_ARGS["variant"] = single_value_flag(
    str, length_validation(VARIANT_KEY_LENGTH)
)
TYPED_FLAGS["fluent-type"] = gettext_lazy("Fluent type")
TYPED_FLAGS_ARGS["fluent-type"] = single_value_flag(str)
TYPED_FLAGS[DISCARD_FLAG] = gettext_lazy("Discard flag")
TYPED_FLAGS_ARGS[DISCARD_FLAG] = single_value_flag(str, discard_flag_validation)
TYPED_FLAGS["max-lines"] = gettext_lazy("Maximum number of lines")
TYPED_FLAGS_ARGS["max-lines"] = single_value_flag(int)


IGNORE_CHECK_FLAGS = {check.ignore_string for check in CHECKS.values()} | set(
    AUTOFIXES.get_ignore_strings()
)

FLAG_ALIASES = {"markdown-text": "md-text"}

# Resolve search aliases only when both spellings enable the same checks.
_PRIMARY_ENABLE_CHECKS: dict[str, set[str]] = {}
_EXTRA_ENABLE_CHECKS: dict[str, set[str]] = {}
_EXTRA_ENABLE_LABELS: dict[str, StrOrPromise] = {}
for configured_check in CHECKS.values():
    if configured_check.default_disabled:
        _PRIMARY_ENABLE_CHECKS.setdefault(configured_check.enable_string, set()).add(
            configured_check.check_id
        )
        for extra in configured_check.extra_enable_strings:
            _EXTRA_ENABLE_CHECKS.setdefault(extra, set()).add(configured_check.check_id)
            _EXTRA_ENABLE_LABELS.setdefault(extra, configured_check.name)

_CHECK_FLAG_ALIASES: dict[str, list[str]] = {}
_STANDALONE_EXTRA_FLAGS: set[str] = set()
_PRIMARY_PLAIN_FLAGS = frozenset(PLAIN_FLAGS)
for extra, check_ids in _EXTRA_ENABLE_CHECKS.items():
    if (
        extra in PLAIN_FLAGS
        or extra in TYPED_FLAGS
        or extra in IGNORE_CHECK_FLAGS
        or extra in FLAG_ALIASES
    ):
        continue
    primary_names = {CHECKS[check_id].enable_string for check_id in check_ids}
    PLAIN_FLAGS[extra] = _EXTRA_ENABLE_LABELS[extra]
    if len(primary_names) == 1:
        primary = next(iter(primary_names))
        if (
            primary in _PRIMARY_PLAIN_FLAGS
            and _PRIMARY_ENABLE_CHECKS[primary] == check_ids
        ):
            _CHECK_FLAG_ALIASES.setdefault(primary, []).append(extra)
            continue
    _STANDALONE_EXTRA_FLAGS.add(extra)


def get_auto_flag_names(name: str) -> tuple[str, ...]:
    handler = AUTO_FLAG_HANDLERS.get(name)
    if handler is None:
        return ()
    return (handler.auto_flag,)


MAX_CACHED_FLAGS_LENGTH = 4096


def _parse_flags_text(flags: str) -> Iterator[FlagItem]:
    """Parse comma separated list of flags."""
    state = 0
    name: str
    values: list[FlagValue] = []

    check_flag_separators(flags)
    with FLAGS_PARSER_LOCK:
        tokens = list(FLAGS_PARSER.parse_string(flags, parse_all=True))

    for pos, token in enumerate(tokens):
        if state == 0 and token == ",":
            pass
        elif state == 0:
            # Handle aliases
            name = FLAG_ALIASES.get(token, token)
            values = []
            state = 1
        elif state == 1 and token == ",":
            # End of flag
            state = 0
            yield name
        elif state in {1, 3} and token == ":":
            # Value separator
            state = 2
        elif state == 2 and token == ",":
            # Flag with empty parameter
            state = 0
            values.append("")
            raw_values: RawFlagValues = tuple(values)
            yield (name, *raw_values)
        elif state == 2 and token == ":":
            # Empty param
            values.append("")
        elif state == 2:
            if (
                token == "r"
                and pos + 1 < len(tokens)
                and tokens[pos + 1] not in {",", ":"}
            ):
                # Regex prefix, value follows
                state = 4
            else:
                # Value
                values.append(token)
                state = 3
        elif state == 4:
            # Regex value
            values.append(compile_builtin_regex(token))
            state = 3
        elif state == 3 and token == ",":
            # Last value
            raw_values = tuple(values)
            yield (name, *raw_values)
            state = 0
        else:
            msg = f"Unexpected token: {token}, state={state}"
            raise ValueError(msg)

    # With state 0 there was nothing parsed yet
    if state > 0:
        if state == 2:
            # There was empty value
            values.append("")
        # Is this flag or flag with value
        if values:
            raw_values = tuple(values)
            yield (name, *raw_values)
        else:
            yield name


@lru_cache(maxsize=512)
def _cached_parse_flags_text(flags: str) -> tuple[FlagItem, ...]:
    return tuple(_parse_flags_text(flags))


def parse_flags_text(flags: str) -> tuple[FlagItem, ...]:
    """Avoid retaining large inputs and results, even if validation fails later."""
    if len(flags) <= MAX_CACHED_FLAGS_LENGTH:
        return _cached_parse_flags_text(flags)
    return tuple(_parse_flags_text(flags))


def parse_flags_xml(flags: etree._Element) -> Iterator[FlagItem]:
    """Parse comma separated list of flags."""
    maxwidth = flags.get("maxwidth")
    sizeunit = flags.get("size-unit")
    if maxwidth:
        if sizeunit in {None, "pixel", "point"}:
            yield "max-size", maxwidth
        elif sizeunit in {"byte", "char"}:
            yield "max-length", maxwidth
    font = flags.get("font")
    if font:
        font_parts = font.split(";")
        yield "font-family", font_parts[0].strip().replace(" ", "_")
        if len(font_parts) > 1:
            yield "font-size", font_parts[1].strip()
        if len(font_parts) > 2:
            yield "font-weight", font_parts[2].strip()
    text = flags.get("weblate-flags")
    if text:
        yield from parse_flags_text(text)


class Flags:
    _apply_discard: ClassVar[bool] = True

    def __init__(self, *args: FlagInput) -> None:
        self._items: dict[str, FlagItem] = {}
        for flags in args:
            self.merge(flags)

    def __repr__(self) -> str:
        return f"<Flags {self.format()}>"

    def get_items(self, flags: FlagInput) -> FlagItems:
        if flags is None:
            return ()
        if isinstance(flags, str):
            return parse_flags_text(flags)
        # ruff: ignore[private-member-access]
        if isinstance(flags, etree._Element):
            return tuple(parse_flags_xml(flags))
        if isinstance(flags, Flags):
            return tuple(flags.items())
        return flags

    def merge(self, flags: FlagInput) -> None:
        for flag in self.get_items(flags):
            if (
                self._apply_discard
                and isinstance(flag, tuple)
                and len(flag) == 2
                and flag[0] == DISCARD_FLAG
            ):
                # Discard the current value if present
                discarded_flag = flag[1]
                if isinstance(discarded_flag, str):
                    self._items.pop(discarded_flag, None)
            elif isinstance(flag, tuple):
                self._items[flag[0]] = flag
            elif flag and flag not in {"fuzzy", "#"}:
                # Ignore some flags
                self._items[flag] = flag

    def remove(self, flags: FlagInput) -> None:
        for flag in self.get_items(flags):
            if isinstance(flag, tuple):
                key = flag[0]
                current = self._items.get(key)
                if current is None:
                    continue
                if isinstance(current, str):
                    continue
                if flag == current:
                    del self._items[key]
            else:
                self._items.pop(flag, None)

    def has_value(self, key: str) -> bool:
        return isinstance(self._items.get(key), tuple)

    def get_value_raw(self, key: str) -> RawFlagValues:
        item = self._items[key]
        if isinstance(item, str):
            msg = f"Flag does not have a value: {key}"
            raise KeyError(msg)
        return item[1:]

    # ruff: ignore[any-type]
    def get_value(self, key: str) -> Any:
        return TYPED_FLAGS_ARGS[key](self.get_value_raw(key))

    # ruff: ignore[any-type]
    def get_value_fallback(self, key: str, fallback: Any) -> Any:
        try:
            value = self.get_value_raw(key)
        except KeyError:
            return fallback
        try:
            return TYPED_FLAGS_ARGS[key](value)
        except KeyError:
            return fallback

    def items(self) -> set[FlagItem]:
        return set(self._items.values())

    def __iter__(self) -> Iterator[str]:
        return self._items.__iter__()

    def __contains__(self, key: str) -> bool:
        return key in self._items

    def __bool__(self) -> bool:
        return bool(self._items)

    def __eq__(self, other: object) -> bool:
        """Check if current flags are equal to other flags."""
        if not isinstance(other, Flags):
            return False
        return self.items() == other.items()

    def __hash__(self) -> int:
        return hash(self.items())

    @staticmethod
    def format_value(value: str | re.Pattern[str]) -> str:
        # Regexp objects
        prefix = ""
        if isinstance(value, re.Pattern):
            value = value.pattern
            prefix = "r"
        if prefix or " " in value or any(c in value for c in SYNTAXCHARS):
            return '{}"{}"'.format(
                prefix,
                value.replace('"', r"\"").replace("\n", "\\n").replace("\r", "\\r"),
            )
        return value

    @classmethod
    def format_flag(cls, flag: Sequence[FlagValue] | str) -> str:
        if isinstance(flag, str):
            return cls.format_value(flag)
        return ":".join(cls.format_value(val) for val in flag)

    def _format_values(self) -> Iterator[str]:
        return (self.format_flag(item) for item in self._items.values())

    def format(self) -> str:
        """Include all effective flags, even when inherited from several lists."""
        return ", ".join(sorted(self._format_values()))

    def fits_single_list(self) -> bool:
        """Count the commas between flags and colons before each parameter."""
        separators = len(self._items) - 1
        separators += sum(
            len(item) - 1 for item in self._items.values() if isinstance(item, tuple)
        )
        return separators <= MAX_FLAG_SEPARATORS

    def format_for_storage(self) -> str:
        """Check that the merged flags fit in a single list before saving."""
        text = self.format()
        check_flag_separators(text)
        return text

    def format_for_edit(self) -> str:
        """Report overflow after merging a submitted edit as a validation error."""
        try:
            return self.format_for_storage()
        except FlagLimitError as error:
            raise ValidationError(FlagLimitError.get_message()) from error

    def validate(self) -> None:
        for item in self._items.values():
            if isinstance(item, tuple):
                name, value = item[0], item[1:]
            else:
                name = item
                value = None

            is_typed = name in TYPED_FLAGS
            is_plain = name in PLAIN_FLAGS or name in IGNORE_CHECK_FLAGS
            if not is_typed and not is_plain:
                raise ValidationError(gettext('Invalid translation flag: "%s"') % name)
            if value is not None:
                if is_plain:
                    raise ValidationError(
                        gettext('The translation flag has no parameters: "%s"') % name
                    )
                try:
                    self.get_value(name)
                except Exception as error:
                    raise ValidationError(
                        gettext('Wrong parameters for translation flag: "%s"') % name
                    ) from error
            elif is_typed:
                raise ValidationError(
                    gettext('Missing parameters for translation flag: "%s"') % name
                )

    def set_value(self, name: str, value: str) -> None:
        self._items[name] = (name, value)

    def set_values(self, name: str, *values: FlagValue) -> None:
        if not values:
            msg = f"Flag requires at least one value: {name}"
            raise ValueError(msg)
        self._items[name] = (name, *values)

    def has_any(self, flags: set[str]) -> bool:
        return bool(flags & set(self._items.keys()))

    def is_active(self, name: str, source: str | None = None) -> bool:
        handler = AUTO_FLAG_HANDLERS.get(name)
        if handler and handler.ignore_flag is not None and handler.ignore_flag in self:
            return False
        if name in self:
            return True
        if handler is None or handler.auto_flag not in self or source is None:
            return False
        return handler.detector(source, self)


class FlagsValidator(Flags):
    _apply_discard: ClassVar[bool] = False


# ruff: ignore[private-member-access]
FlagInput = str | etree._Element | Flags | FlagItems | None


# Categories used by the UI flag editor
FLAG_CATEGORY_FORMAT: StrOrPromise = gettext_lazy("Format")
FLAG_CATEGORY_BEHAVIOR: StrOrPromise = gettext_lazy("Translation behavior")
FLAG_CATEGORY_VALIDATION: StrOrPromise = gettext_lazy("Validation")
FLAG_CATEGORY_RENDERING: StrOrPromise = gettext_lazy("Rendering")
FLAG_CATEGORY_ICU: StrOrPromise = gettext_lazy("ICU MessageFormat")
FLAG_CATEGORY_DISABLE: StrOrPromise = gettext_lazy("Disabled check")
FLAG_CATEGORY_AUTO: StrOrPromise = gettext_lazy("Automatic detection")
FLAG_CATEGORY_OTHER: StrOrPromise = gettext_lazy("Other")

# Explicit overrides for flags whose name doesn't make the category obvious.
_FLAG_CATEGORIES: dict[str, StrOrPromise] = {
    "rst-text": FLAG_CATEGORY_FORMAT,
    "md-text": FLAG_CATEGORY_FORMAT,
    "xml-text": FLAG_CATEGORY_FORMAT,
    "url": FLAG_CATEGORY_FORMAT,
    "read-only": FLAG_CATEGORY_BEHAVIOR,
    "forbidden": FLAG_CATEGORY_BEHAVIOR,
    "terminology": FLAG_CATEGORY_BEHAVIOR,
    "case-insensitive": FLAG_CATEGORY_BEHAVIOR,
    "font-monospace": FLAG_CATEGORY_BEHAVIOR,
    "strict-same": FLAG_CATEGORY_BEHAVIOR,
    "strict-format": FLAG_CATEGORY_BEHAVIOR,
    "ignore-all-checks": FLAG_CATEGORY_BEHAVIOR,
    "priority": FLAG_CATEGORY_BEHAVIOR,
    "replacements": FLAG_CATEGORY_BEHAVIOR,
    "variant": FLAG_CATEGORY_BEHAVIOR,
    "fluent-type": FLAG_CATEGORY_BEHAVIOR,
    "max-length": FLAG_CATEGORY_VALIDATION,
    "max-size": FLAG_CATEGORY_VALIDATION,
    "check-glossary": FLAG_CATEGORY_VALIDATION,
    "font-family": FLAG_CATEGORY_RENDERING,
    "font-size": FLAG_CATEGORY_RENDERING,
    "font-weight": FLAG_CATEGORY_RENDERING,
    "font-spacing": FLAG_CATEGORY_RENDERING,
    "icu-flags": FLAG_CATEGORY_ICU,
    "icu-tag-prefix": FLAG_CATEGORY_ICU,
    DISCARD_FLAG: FLAG_CATEGORY_OTHER,
}


def _category_for_check_flag(name: str, *, has_value: bool) -> StrOrPromise:
    """Pick a sensible category for a flag derived from a check."""
    if has_value:
        return FLAG_CATEGORY_VALIDATION
    if name.endswith(("-format", "-text", "-interpolation", "-placeholders")):
        return FLAG_CATEGORY_FORMAT
    if name in {"url", "safe-html", "bbcode-text"} or name.startswith("fluent-"):
        return FLAG_CATEGORY_FORMAT
    return FLAG_CATEGORY_OTHER


class FlagChoice(TypedDict):
    name: str
    label: str
    category: str
    has_value: bool
    aliases: NotRequired[list[str]]


def _flag_choice(
    name: str,
    label: StrOrPromise,
    *,
    category: StrOrPromise,
    has_value: bool,
) -> FlagChoice:
    return {
        "name": name,
        "label": str(label),
        "category": str(category),
        "has_value": has_value,
    }


@lru_cache(maxsize=16)
def _get_flag_choices_for_language(
    language: str | None,
) -> tuple[FlagChoice, ...]:
    """Build the flag catalog with labels resolved in the current language."""
    choices: list[FlagChoice] = []
    seen: set[str] = set()
    enable_strings = {check.enable_string for check in CHECKS.values()}

    def add(
        name: str, label: StrOrPromise, category: StrOrPromise, has_value: bool
    ) -> None:
        if name in seen:
            return
        seen.add(name)
        choice = _flag_choice(name, label, category=category, has_value=has_value)
        if name in _CHECK_FLAG_ALIASES:
            choice["aliases"] = sorted(_CHECK_FLAG_ALIASES[name])
        choices.append(choice)

    aliases = {alias for names in _CHECK_FLAG_ALIASES.values() for alias in names}
    for name, label in PLAIN_FLAGS.items():
        if name in aliases:
            continue
        if name in _FLAG_CATEGORIES:
            category: StrOrPromise = _FLAG_CATEGORIES[name]
        elif name in enable_strings or name in _STANDALONE_EXTRA_FLAGS:
            category = _category_for_check_flag(name, has_value=False)
        else:
            category = FLAG_CATEGORY_AUTO
        add(name, label, category, has_value=False)

    for name, label in TYPED_FLAGS.items():
        if name in _FLAG_CATEGORIES:
            category = _FLAG_CATEGORIES[name]
        elif name in enable_strings:
            category = _category_for_check_flag(name, has_value=True)
        else:
            category = FLAG_CATEGORY_OTHER
        add(name, label, category, has_value=True)

    for check in CHECKS.values():
        add(check.ignore_string, check.name, FLAG_CATEGORY_DISABLE, has_value=False)
    for ignore_string in AUTOFIXES.get_ignore_strings():
        add(ignore_string, ignore_string, FLAG_CATEGORY_DISABLE, has_value=False)

    return tuple(choices)


def get_flag_choices() -> tuple[FlagChoice, ...]:
    """
    Return catalog of all known flags for the UI flag editor.

    The result is cached per active language so that ``gettext_lazy`` labels
    and category names are resolved against the caller's locale rather than
    whichever language happened to be active on the first call.

    Each entry contains:
    - ``name``: the actual flag identifier as used in the flag string
    - ``label``: human-readable description
    - ``category``: localized category for grouping in the UI
    - ``aliases``: optional alternative spellings for autocomplete search
    - ``has_value``: ``True`` when the flag requires a colon-separated value
    """
    return _get_flag_choices_for_language(get_language())
