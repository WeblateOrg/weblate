# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import threading
import warnings
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from functools import lru_cache
from ipaddress import ip_address
from itertools import chain
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast, overload

import regex
from dateutil.parser import ParserError
from dateutil.parser import parse as dateutil_parse
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.db.utils import DataError
from django.http import Http404
from django.utils import timezone
from django.utils.translation import gettext
from pyparsing import (
    CaselessKeyword,
    OneOrMore,
    OpAssoc,
    Optional,
    ParseException,
    ParserElement,
    ParseResults,
    Regex,
    Word,
    alphanums,
    infix_notation,
    one_of,
)

from weblate.checks.parser import RawQuotedString
from weblate.lang.models import Language
from weblate.trans.models import Category, Component, Label, Project, Translation
from weblate.trans.util import PLURAL_SEPARATOR
from weblate.utils.db import RegexAnalysisLimitError, re_escape, validate_search_regex
from weblate.utils.regex import REGEX_TIMEOUT
from weblate.utils.search_budget import (
    RELATED_SEARCH_SQL_MARKER,
    SearchBudgetExceededError,
    activate_search_budget,
    with_search_budget,
)
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_NAMES,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.utils.views import parse_path

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import Expression, Model, QuerySet

    from weblate.trans.models import Change


class SearchQueryError(Exception):
    """Error in the search expression."""


SearchParser = Literal["unit", "user", "superuser", "screenshot"]


class ContributionScopeExists(Exists):
    """Mark a positive, concrete contribution scope for user discovery."""


class BudgetedRelatedSearchExists(Exists):
    """Mark a related search whose joins could multiply rows."""

    template = f"EXISTS(%(subquery)s) {RELATED_SEARCH_SQL_MARKER}"


# Helper parsing objects
class RegexExpr:
    def __init__(self, tokens) -> None:
        self.expr = tokens[1]
        # Validate before a query reaches PostgreSQLRegexLookup, so search
        # surfaces return their usual query error for excessive expressions.
        try:
            validate_search_regex(self.expr)
        except RegexAnalysisLimitError as error:
            raise SearchQueryError(
                gettext("Regular expression is too complex.")
            ) from error
        activate_search_budget()


class RangeExpr:
    def __init__(self, tokens) -> None:
        self.start = tokens[1]
        self.end = tokens[3]


OPERATOR_MAP = {
    ":": "substring",
    ":=": "exact",
    ":<": "lt",
    ":<=": "lte",
    ":>": "gt",
    ":>=": "gte",
}

MAX_PARSED_QUERY_CLAUSES = 64
MAX_PARSED_QUERY_SIZE = 1024
MAX_SEARCH_QUERY_LENGTH = 2048
MAX_SEARCH_QUERY_TERMS = 128
MAX_SEARCH_NESTING = 10
MAX_SEARCH_GROUPS = 64
MAX_SEARCH_NEGATIONS = 16


@dataclass(slots=True)
class ParsedQueryClause:
    query: Q
    change_query: Q | None = None
    changes: QuerySet[Change] | None = None
    resource_bounded: bool = False
    size: int = 1

    def materialize(self) -> Q:
        if self.change_query is None:
            return self.query

        if self.changes is None:
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.models import Change

            changes: QuerySet[Change] = Change.objects.filter(unit_id=OuterRef("pk"))
        else:
            changes = self.changes
        expression = ContributionScopeExists if self.resource_bounded else Exists
        return self.query & Q(expression(changes.filter(self.change_query)))

    def combine_and(self, other: ParsedQueryClause) -> ParsedQueryClause:
        change_query: Q | None
        if self.change_query is None:
            change_query = other.change_query
        elif other.change_query is None:
            change_query = self.change_query
        else:
            change_query = self.change_query & other.change_query

        return ParsedQueryClause(
            self.query & other.query,
            change_query,
            self.changes if self.changes is not None else other.changes,
            self.resource_bounded or other.resource_bounded,
            self.size + other.size,
        )


@dataclass(slots=True)
class ParsedQuery:
    clauses: list[ParsedQueryClause]

    @classmethod
    def from_query(cls, query: Q, *, size: int = 1) -> ParsedQuery:
        return cls([ParsedQueryClause(query, size=size)])

    @classmethod
    def from_change_query(
        cls,
        change_query: Q,
        changes: QuerySet[Change] | None = None,
        *,
        resource_bounded: bool = False,
    ) -> ParsedQuery:
        return cls([ParsedQueryClause(Q(), change_query, changes, resource_bounded)])

    def materialize(self) -> Q:
        if not self.clauses:
            return Q()

        result = self.clauses[0].materialize()
        for clause in self.clauses[1:]:
            result |= clause.materialize()
        return result

    def has_change_query(self) -> bool:
        return any(clause.change_query is not None for clause in self.clauses)

    @property
    def size(self) -> int:
        return sum(clause.size for clause in self.clauses)

    @staticmethod
    def check_complexity(clause_count: int, size: int) -> None:
        if clause_count > MAX_PARSED_QUERY_CLAUSES or size > MAX_PARSED_QUERY_SIZE:
            msg = gettext("Search query is too complex.")
            raise SearchQueryError(msg)

    def combine_and(self, other: ParsedQuery) -> ParsedQuery:
        if not self.has_change_query() and not other.has_change_query():
            size = self.size + other.size
            self.check_complexity(1, size)
            return ParsedQuery.from_query(
                self.materialize() & other.materialize(), size=size
            )

        new_clause_count = len(self.clauses) * len(other.clauses)
        new_size = self.size * len(other.clauses) + other.size * len(self.clauses)
        self.check_complexity(new_clause_count, new_size)

        return ParsedQuery(
            [
                left.combine_and(right)
                for left in self.clauses
                for right in other.clauses
            ]
        )

    def combine_or(self, other: ParsedQuery) -> ParsedQuery:
        if not self.has_change_query() and not other.has_change_query():
            size = self.size + other.size
            self.check_complexity(1, size)
            return ParsedQuery.from_query(
                self.materialize() | other.materialize(), size=size
            )

        new_clause_count = len(self.clauses) + len(other.clauses)
        self.check_complexity(new_clause_count, self.size + other.size)

        return ParsedQuery([*self.clauses, *other.clauses])

    def negate(self) -> ParsedQuery:
        return ParsedQuery.from_query(~self.materialize(), size=self.size)


def build_parser(term_expression: type[BaseTermExpr] | None) -> ParserElement:
    """Build parsing grammar."""
    # The recursive infix grammar can backtrack exponentially without memoization.
    ParserElement.enable_packrat()

    # Booleans
    op_and = CaselessKeyword("AND")
    op_or = Optional(CaselessKeyword("OR"))
    op_not = CaselessKeyword("NOT")

    # Search operator
    operator = one_of(OPERATOR_MAP.keys())

    # Field name, explicitly exclude URL like patterns
    field = Regex(r"""(?!http|ftp|https|mailto)[a-zA-Z_]+""")

    # Match token
    word = Regex(r"""[^ \r\n\(\)]([^ \r\n'"]*[^ \r\n'"\)])?""")
    date = Word(alphanums + ":._-")

    # Date range
    date_range = "[" + date + "to" + date + "]"
    date_range.add_parse_action(RangeExpr)

    # Match value
    regex_string = "r" + RawQuotedString('"')
    regex_string.add_parse_action(RegexExpr)
    string = regex_string | RawQuotedString("'") | RawQuotedString('"') | word

    # Single term, either field specific or not
    term = (field + operator + (date_range | string)) | string
    if term_expression is None:
        # Scan the same tokens without entering the recursive infix grammar.
        # Parentheses inside quoted literals and words belong to their term.
        term.set_parse_action(lambda: "term")
        return Optional(
            OneOrMore(op_not | op_and | CaselessKeyword("OR") | "(" | ")" | term)
        )
    term.add_parse_action(term_expression)

    # Multi term with or without operator
    return Optional(
        infix_notation(
            term,
            [
                (
                    op_not,
                    1,
                    OpAssoc.RIGHT,
                ),
                (
                    op_and,
                    2,
                    OpAssoc.LEFT,
                ),
                (
                    op_or,
                    2,
                    OpAssoc.LEFT,
                ),
            ],
        )
    )


class BaseTermExpr:
    PLAIN_FIELDS: ClassVar[set[str]] = set()
    NONTEXT_FIELDS: ClassVar[dict[str, str]] = {}
    STRING_FIELD_MAP: ClassVar[dict[str, str]] = {}
    EXACT_FIELD_MAP: ClassVar[dict[str, str]] = {}
    enable_fulltext: ClassVar[bool] = True

    def __init__(self, tokens) -> None:
        if len(tokens) == 1:
            self.field = None
            self.operator = ":"
            self.match = tokens[0]
        else:
            self.field, self.operator, self.match = tokens
            self.fixup()

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}: {self.field!r}, {self.operator!r}, {self.match!r}>"

    def fixup(self) -> None:
        # Avoid unwanted lt/gt searches on plain text fields
        if self.field in self.PLAIN_FIELDS and self.operator not in {":", ":="}:
            self.match = f"{self.operator[1:]}{self.match}"
            self.operator = ":"

    def convert_state(self, text: str) -> int | None:
        if text is None:
            return None
        if text.isdigit():
            return int(text)
        try:
            return STATE_NAMES[text]
        except KeyError as exc:
            raise SearchQueryError(
                gettext("Unsupported state: {}").format(text)
            ) from exc

    def convert_bool(self, text: str) -> bool:
        ltext = text.lower()
        if ltext in {"yes", "true", "on", "1"}:
            return True
        if ltext in {"no", "false", "off", "0"}:
            return False
        raise SearchQueryError(
            gettext("Could not parse boolean value: {}").format(text)
        )

    @overload
    def convert_int(self, text: RangeExpr) -> tuple[int, int]: ...
    @overload
    def convert_int(self, text: str) -> int: ...
    def convert_int(self, text):
        if isinstance(text, RangeExpr):
            return (
                self.convert_int(text.start),
                self.convert_int(text.end),
            )
        try:
            return int(text)
        except ValueError as error:
            raise SearchQueryError(
                gettext("Could not parse numeric value: {}").format(text)
            ) from error

    def convert_id(self, text: str) -> int | set[int]:
        if "," in text:
            return {self.convert_int(part) for part in text.split(",")}
        return self.convert_int(text)

    @overload
    def convert_datetime(
        self,
        text: RangeExpr,
    ) -> tuple[datetime, datetime]: ...
    @overload
    def convert_datetime(
        self,
        text: str,
    ) -> datetime: ...
    def convert_datetime(self, text):
        if isinstance(text, RangeExpr):
            return (
                self.date_parse(text.start, hour=0, minute=0, second=0, microsecond=0),
                self.date_parse(
                    text.end, hour=23, minute=59, second=59, microsecond=999999
                ),
            )
        if text.isdigit() and len(text) == 4:
            tzinfo = timezone.get_current_timezone()
            year = int(text)
            return (
                datetime(
                    year=year,
                    month=1,
                    day=1,
                    hour=0,
                    minute=0,
                    second=0,
                    microsecond=0,
                    tzinfo=tzinfo,
                ),
                datetime(
                    year=year,
                    month=12,
                    day=31,
                    hour=23,
                    minute=59,
                    second=59,
                    microsecond=999999,
                    tzinfo=tzinfo,
                ),
            )

        return self.date_parse(text)

    def get_day_range(self, timestamp: datetime) -> tuple[datetime, datetime]:
        return (
            timestamp.replace(hour=0, minute=0, second=0, microsecond=0),
            timestamp.replace(hour=23, minute=59, second=59, microsecond=999999),
        )

    @overload
    def date_parse_human(
        self,
        text: str,
        hour: None = None,
        minute: None = None,
        second: None = None,
        microsecond: None = None,
    ) -> datetime | tuple[datetime, datetime]: ...
    @overload
    def date_parse_human(
        self,
        text: str,
        hour: int,
        minute: int,
        second: int,
        microsecond: int,
    ) -> datetime: ...
    def date_parse_human(
        self,
        text,
        hour=None,
        minute=None,
        second=None,
        microsecond=None,
    ):
        # Lazily import as this can be expensive
        # ruff: ignore[import-outside-top-level]
        from dateparser.date import DateDataParser

        # Custom RELATIVE_BASE allows basing "1 day ago" from midnight instead
        # of the current time
        parser = DateDataParser(
            locales=["en"],
            settings={
                "RELATIVE_BASE": timezone.now().replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            },
        )

        # Attempts to parse the text using dateparser
        # If the text is unparsable it will return None
        data = parser.get_date_data(text)

        date_obj: datetime | None = data.date_obj

        if date_obj is None:
            raise SearchQueryError(
                gettext("Could not parse timestamp: {}").format(text)
            )

        # Always include timezone
        if date_obj.tzinfo is None:
            date_obj = date_obj.replace(tzinfo=timezone.get_current_timezone())

        if data.period == "day":
            if (
                hour is not None
                and minute is not None
                and second is not None
                and microsecond is not None
            ):
                # Replace timestamp when parsing range
                return date_obj.replace(
                    hour=hour,
                    minute=minute,
                    second=second,
                    microsecond=microsecond,
                    tzinfo=timezone.get_current_timezone(),
                )
            # Create one day range from date only
            if (
                date_obj.hour == 0
                and date_obj.minute == 0
                and date_obj.second == 0
                and date_obj.microsecond == 0
            ):
                return self.get_day_range(date_obj)

        return date_obj

    @overload
    def date_parse(
        self,
        text: str,
        hour: None = None,
        minute: None = None,
        second: None = None,
        microsecond: None = None,
    ) -> datetime | tuple[datetime, datetime]: ...
    @overload
    def date_parse(
        self,
        text: str,
        hour: int,
        minute: int,
        second: int,
        microsecond: int,
    ) -> datetime: ...
    def date_parse(
        self,
        text,
        hour=None,
        minute=None,
        second=None,
        microsecond=None,
    ):
        result: datetime | None

        default = timezone.now()
        if hour is None or minute is None or second is None or microsecond is None:
            # Here we inject 5:55:55 time and if that was not changed
            # during parsing, we assume it was not specified while
            # generating the query
            default = default.replace(hour=5, minute=5, second=5, microsecond=5)
        else:
            # Apply real defaults
            default = default.replace(
                hour=hour, minute=minute, second=second, microsecond=microsecond
            )

        try:
            with warnings.catch_warnings():
                # Ignore ambiguous date warning, it is gracefully handled by datetutil
                # or raises exception.
                warnings.filterwarnings(
                    "ignore",
                    "Parsing dates involving a day of month without a year specified",
                    DeprecationWarning,
                )
                result = dateutil_parse(text, default=default)
        except ParserError:
            result = None

        if not result:
            return self.date_parse_human(
                text, hour=hour, minute=minute, second=second, microsecond=microsecond
            )

        if (
            hour is None
            and result.hour == 5
            and result.minute == 5
            and result.second == 5
            and result.microsecond == 5
        ):
            return (
                result.replace(hour=0, minute=0, second=0, microsecond=0),
                result.replace(hour=23, minute=59, second=59, microsecond=999999),
            )

        return result

    def convert_change_action(self, text: str) -> int:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Change

        try:
            return Change.ACTION_NAMES[text]
        except KeyError:
            try:
                return Change.ACTION_STRINGS[text]
            except KeyError:
                raise SearchQueryError(
                    gettext("Unknown change action: {}").format(text)
                ) from None

    def convert_change_time(self, text: str) -> datetime | tuple[datetime, datetime]:
        return self.convert_datetime(text)

    def field_name(self, field: str, suffix: str | None = None) -> str:
        if suffix is None:
            suffix = OPERATOR_MAP[self.operator]

        if field in self.EXACT_FIELD_MAP:
            # Change contains to exact, do not change other (for example regex)
            if suffix == "substring":
                suffix = "iexact"
            return f"{self.EXACT_FIELD_MAP[field]}__{suffix}"

        if not self.enable_fulltext and suffix == "substring":
            suffix = "icontains"

        if field in self.PLAIN_FIELDS:
            return f"{field}__{suffix}"
        if field in self.STRING_FIELD_MAP:
            return f"{self.STRING_FIELD_MAP[field]}__{suffix}"
        if field in self.NONTEXT_FIELDS:
            if suffix not in {"substring", "iexact"}:
                return f"{self.NONTEXT_FIELDS[field]}__{suffix}"
            return self.NONTEXT_FIELDS[field]
        raise SearchQueryError(gettext("Unknown search field: {}").format(field))

    def build_field_query(
        self,
        field: str,
        # ruff: ignore[any-type]
        match: Any,
        field_name: Callable[[str, str | None], str] | None = None,
    ) -> Q:
        if field_name is None:
            field_name = self.field_name

        if isinstance(match, RegexExpr):
            # Regular expression
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.models import Unit

            with transaction.atomic():
                try:
                    Unit.objects.annotate(test=Value("")).filter(
                        test__trgm_regex=match.expr
                    ).exists()
                except DataError as error:
                    raise SearchQueryError(
                        gettext("Invalid regular expression: {}").format(error)
                    ) from error
            return Q(**{field_name(field, "trgm_regex"): match.expr})

        if isinstance(match, tuple):
            start, end = match
            # Ranges
            if self.operator in {":", ":="}:
                return Q(**{field_name(field, "range"): (start, end)})
            if self.operator in {":>", ":>="}:
                return Q(**{field_name(field, "gte"): start})
            return Q(**{field_name(field, "lte"): end})

        if isinstance(match, set):
            return Q(**{field_name(field, "in"): match})

        # Generic query
        return Q(**{field_name(field, None): match})

    def convert_non_field(self, context: dict) -> Q:
        raise NotImplementedError

    def as_query(self, context: dict) -> Q:
        field = self.field
        match = self.match
        # Simple term based search
        if not field:
            return self.convert_non_field(context)

        # Field specific code
        field_method: Callable[[str, dict], Q] | None = cast(
            "Callable[[str, dict], Q] | None",
            getattr(self, f"{field}_field", None),
        )
        if field_method is not None:
            return field_method(match, context)

        # Field conversion
        convert_method = getattr(self, f"convert_{field}", None)
        if convert_method is not None:
            match = convert_method(match)

        return self.field_extra(field, self.build_field_query(field, match), match)

    def as_parsed_query(self, context: dict) -> ParsedQuery:
        return ParsedQuery.from_query(self.as_query(context))

    def get_annotations(self, context: dict) -> dict[str, Expression]:
        return {}

    # ruff: ignore[any-type]
    def field_extra(self, field: str, query: Q, match: Any) -> Q:
        return query

    def is_field(self, text: str, context: dict) -> Q:
        raise SearchQueryError(
            gettext("Unsupported lookup for {field}: {value}").format(
                field="is", value=text
            )
        )

    def has_field(self, text: str, context: dict) -> Q:
        raise SearchQueryError(
            gettext("Unsupported lookup for {field}: {value}").format(
                field="has", value=text
            )
        )


class UnitTermExpr(BaseTermExpr):
    CHANGE_FIELDS: ClassVar[set[str]] = {
        "changed",
        "changed_by",
        "change_action",
        "change_time",
    }
    CHANGE_CONTENT_FIELDS: ClassVar[set[str]] = {"changed", "changed_by"}
    CHANGE_FIELD_MAP: ClassVar[dict[str, str]] = {
        "changed": "timestamp",
        "changed_by": "author__username",
        "change_action": "action",
        "change_time": "timestamp",
    }
    PLAIN_FIELDS: ClassVar[set[str]] = {
        "source",
        "target",
        "context",
        "note",
        "location",
    }
    NONTEXT_FIELDS: ClassVar[dict[str, str]] = {
        "priority": "priority",
        "id": "id",
        "state": "state",
        "source_state": "source_unit__state",
        "position": "position",
        "pending": "pending_changes__isnull",
        "source_changed": "source_unit__last_updated",
        "last_changed": "last_updated",
        "added": "timestamp",
        "labels_count": "labels_count",
    }
    STRING_FIELD_MAP: ClassVar[dict[str, str]] = {
        "suggestion": "suggestion__target",
        "comment": "comment__comment",
        "resolved_comment": "comment__comment",
        "source_comment": "source_unit__comment__comment",
        "resolved_source_comment": "source_unit__comment__comment",
        "key": "context",
        "explanation": "source_unit__explanation",
    }
    EXACT_FIELD_MAP: ClassVar[dict[str, str]] = {
        "language": "translation__language__code",
        "project": "translation__component__project__slug",
        "suggestion_author": "suggestion__user__username",
        "comment_author": "comment__user__username",
        "source_comment_author": "source_unit__comment__user__username",
    }

    def language_field(self, text: str | RegexExpr | RangeExpr, context: dict) -> Q:
        if isinstance(text, str) and self.operator in {":", ":="}:
            lookup = "code__exact" if self.operator == ":=" else "code__iexact"
            # Materialize IDs so PostgreSQL can use language-frequency statistics
            # on translations instead of estimating through a language-code join.
            language_ids = list(
                Language.objects.filter(**{lookup: text}).values_list("pk", flat=True)
            )
            return Q(translation__language_id__in=language_ids)
        return self.build_field_query("language", text)

    @staticmethod
    def uses_custom_sources(context: dict) -> bool:
        if "custom_sources" in context:
            return context["custom_sources"]
        project = context.get("project")
        return project is None or bool(project.translation_parent_language_ids)

    @staticmethod
    def effective_source_query(canonical: Q, parent: Q, context: dict) -> Q:
        if not UnitTermExpr.uses_custom_sources(context):
            return canonical
        return (
            Q(
                translation_parent__isnull=True,
                details__translation_parent__missing__isnull=True,
            )
            & canonical
        ) | (Q(translation_parent__isnull=False) & parent)

    def source_field(self, text: str | RegexExpr, context: dict) -> Q:
        return self.effective_source_query(
            self.build_field_query("source", text),
            self.build_field_query(
                "target",
                text,
                lambda field, suffix: (
                    "translation_parent__" + self.field_name(field, suffix)
                ),
            ),
            context,
        )

    def source_comments_query(
        self,
        context: dict,
        *,
        text: str | RegexExpr | None = None,
        resolved: bool | None = None,
        author: bool = False,
    ) -> Q:
        relations = ["source_unit"]
        if self.uses_custom_sources(context):
            relations.append("translation_parent")
        result = Q()
        for relation in relations:
            query = Q()
            if text is not None:

                def field_name(
                    field: str, suffix: str | None, relation: str = relation
                ) -> str:
                    return self.field_name(field, suffix).replace(
                        "source_unit__", f"{relation}__"
                    )

                query = self.build_field_query(
                    "source_comment_author" if author else "source_comment",
                    text,
                    field_name,
                )
            if resolved is not None:
                query &= Q(**{f"{relation}__comment__resolved": resolved})
            if author and context.get("enforce_contributor_permissions", True):
                from weblate.auth.models import get_anonymous  # ruff: ignore[import-outside-top-level]
                from weblate.auth.scope import get_permission_scope_query  # ruff: ignore[import-outside-top-level]

                query &= get_permission_scope_query(
                    context.get("user") or get_anonymous(),
                    "contribution.view_author",
                    component_path=f"{relation}__translation__component",
                    language_path=f"{relation}__translation__language_id",
                )
            result |= query
        return result

    def source_comment_field(self, text: str | RegexExpr, context: dict) -> Q:
        return self.source_comments_query(context, text=text, resolved=False)

    def resolved_source_comment_field(self, text: str | RegexExpr, context: dict) -> Q:
        return self.source_comments_query(context, text=text, resolved=True)

    def source_comment_author_field(self, text: str | RegexExpr, context: dict) -> Q:
        return self.source_comments_query(context, text=text, author=True)

    def change_field_name(self, field: str, suffix: str | None = None) -> str:
        if suffix is None:
            suffix = OPERATOR_MAP[self.operator]

        if field == "changed_by":
            if suffix == "substring":
                suffix = "iexact"
            return f"{self.CHANGE_FIELD_MAP[field]}__{suffix}"
        if suffix not in {"substring", "iexact"}:
            return f"{self.CHANGE_FIELD_MAP[field]}__{suffix}"
        return self.CHANGE_FIELD_MAP[field]

    def as_change_query(self, context: dict) -> Q:
        field = cast("str", self.field)
        match = self.match

        if field == "changed_by" and not match and self.operator in {":", ":="}:
            query = Q(author__isnull=True)
        else:
            convert_method = getattr(self, f"convert_{field}", None)
            if convert_method is not None:
                match = convert_method(match)
            query = self.build_field_query(field, match, self.change_field_name)

        if field in self.CHANGE_CONTENT_FIELDS:
            # ruff: ignore[import-outside-top-level]
            from weblate.trans.models import Change

            query &= Q(action__in=Change.ACTIONS_CONTENT)
        return query

    def as_parsed_query(self, context: dict) -> ParsedQuery:
        if self.field in self.CHANGE_FIELDS:
            result = ParsedQuery.from_change_query(self.as_change_query(context))
        else:
            result = super().as_parsed_query(context)
        if context.get("enforce_contributor_permissions", True) and self.field in {
            "changed_by",
            "suggestion_author",
            "comment_author",
            "source_comment_author",
        }:
            from weblate.auth.models import get_anonymous  # ruff: ignore[import-outside-top-level]
            from weblate.auth.scope import get_permission_scope_query  # ruff: ignore[import-outside-top-level]

            viewer = context.get("user") or get_anonymous()
            scope = get_permission_scope_query(
                viewer,
                "contribution.view_author",
                component_path="translation__component",
                language_path="translation__language_id",
            )
            result = result.combine_and(ParsedQuery.from_query(scope))
        return result

    def as_query(self, context: dict) -> Q:
        if self.field in self.CHANGE_FIELDS:
            return self.as_parsed_query(context).materialize()
        return super().as_query(context)

    def is_field(self, text: str, context: dict) -> Q:
        if text in {"read-only", "readonly"}:
            return Q(state=STATE_READONLY)
        if text == "approved":
            return Q(state=STATE_APPROVED)
        if text in {"fuzzy", "needs-editing"}:
            return Q(state__in=FUZZY_STATES)
        if text == "translated":
            return Q(state__gte=STATE_TRANSLATED)
        if text == "untranslated":
            return Q(state__lt=STATE_TRANSLATED)
        if text == "pending":
            return Q(pending_changes__isnull=False)
        if text in {"automatically-translated", "automatically_translated"}:
            return Q(automatically_translated=True)

        return super().is_field(text, context)

    # ruff: ignore[complex-structure]
    def has_field(self, text: str, context: dict) -> Q:
        if text == "plural":
            return self.effective_source_query(
                Q(source__trgm_search=PLURAL_SEPARATOR),
                Q(translation_parent__target__trgm_search=PLURAL_SEPARATOR),
                context,
            )
        if text == "suggestion":
            return Q(suggestion__isnull=False)
        if text == "explanation":
            return ~Q(source_unit__explanation="")
        if text == "location":
            return ~Q(location="")
        if text == "note":
            return ~Q(note="")
        if text == "comment":
            return Q(comment__resolved=False)
        if text in {"resolved-comment", "resolved_comment"}:
            return Q(comment__resolved=True)
        if text in {"source-comment", "source_comment"}:
            return self.source_comments_query(context, resolved=False)
        if text in {"resolved-source-comment", "resolved_source_comment"}:
            return self.source_comments_query(context, resolved=True)
        if text in {"check", "failing-check", "failing_check"}:
            return Q(check__dismissed=False)
        if text in {
            "dismissed-check",
            "dismissed_check",
            "ignored-check",
            "ignored_check",
        }:
            return Q(check__dismissed=True)
        if text == "translation":
            return Q(state__gte=STATE_TRANSLATED)
        if text in {"variant", "shaping"}:
            # Regex variants also link their unmodified base units to the key.
            return Q(defined_variants__isnull=False) | (
                Q(variant__variant_regex__gt="")
                & (~Q(context=F("variant__key")) | Q(variant__regex_matches_key=True))
            )
        if text == "label":
            return Q(source_unit__labels__isnull=False)
        if text == "context":
            return ~Q(context="")
        if text == "screenshot":
            return Q(screenshots__isnull=False) | Q(
                source_unit__screenshots__isnull=False
            )
        if text == "flags":
            return ~Q(source_unit__extra_flags="")
        if text == "glossary":
            return self.glossary_query(context)

        return super().has_field(text, context)

    def glossary_query(self, context: dict) -> Q:
        glossary_scope = context.get("glossary_scope")
        if glossary_scope is not None:
            from weblate.glossary.models import get_scoped_glossary_sources  # ruff: ignore[import-outside-top-level]

            result = Q(pk__in=[])
            for owner_id, terms in get_scoped_glossary_sources(glossary_scope).items():
                result |= Q(
                    translation__component__project_id=owner_id
                ) & self.glossary_terms_query(terms, context)
            return result

        project = context.get("project")
        if project is None:
            return Q(source__isnull=True)
        terms = set(
            chain.from_iterable(
                glossary.glossary_sources for glossary in project.glossaries
            )
        )
        return self.glossary_terms_query(terms, context)

    def glossary_terms_query(self, terms: set[str], context: dict) -> Q:
        if not terms:
            return Q(source__isnull=True)
        # Glossary terms become a PostgreSQL regex just like user-supplied
        # regex searches. Charge that query to the same database budget.
        activate_search_budget()
        template = r"[[:<:]]({})[[:>:]]"
        pattern = template.format("|".join(re_escape(term) for term in terms))
        return self.effective_source_query(
            Q(source__iregex=pattern),
            Q(translation_parent__target__iregex=pattern),
            context,
        )

    def source_state_field(self, text: str, context: dict) -> Q:
        state = self.convert_state(text)
        return self.effective_source_query(
            self.build_field_query("source_state", state),
            self.build_field_query(
                "state",
                state,
                lambda field, suffix: (
                    "translation_parent__" + self.field_name(field, suffix)
                ),
            ),
            context,
        )

    def source_changed_field(self, text: str, context: dict) -> Q:
        changed = self.convert_source_changed(text)
        return self.effective_source_query(
            self.build_field_query("source_changed", changed),
            self.build_field_query(
                "last_changed",
                changed,
                lambda field, suffix: (
                    "translation_parent__" + self.field_name(field, suffix)
                ),
            ),
            context,
        )

    def component_field(self, text: str, context: dict) -> Q:
        if self.operator == ":=":
            return Q(translation__component__slug__iexact=text) | Q(
                translation__component__name__iexact=text
            )
        return Q(translation__component__slug__icontains=text) | Q(
            translation__component__name__icontains=text
        )

    def path_field(self, text: str, context: dict) -> Q:
        try:
            obj = parse_path(
                None,
                text.split("/"),
                (
                    Translation,
                    Component,
                    Project,
                    ProjectLanguage,
                    Category,
                    CategoryLanguage,
                    Language,
                ),
            )
        except Http404:
            return Q(translation=None)

        if isinstance(obj, Translation):
            return Q(translation=obj)
        if isinstance(obj, Component):
            return Q(translation__component=obj)
        if isinstance(obj, Project):
            return Q(translation__component__project=obj)
        if isinstance(obj, ProjectLanguage):
            return Q(translation__component__project=obj.project) & Q(
                translation__language=obj.language
            )
        if isinstance(obj, Category):
            return Q(translation__component_id__in=obj.all_component_ids)
        if isinstance(obj, CategoryLanguage):
            return Q(translation__component_id__in=obj.category.all_component_ids) & Q(
                translation__language=obj.language
            )
        if isinstance(obj, Language):
            return Q(translation__language=obj)
        msg = f"Unsupported path lookup: {obj}"
        raise TypeError(msg)

    def pending_field(self, text: str, context: dict) -> Q:
        boolean_value = self.convert_bool(text)
        return Q(pending_changes__isnull=not boolean_value)

    def label_field(self, text: str, context: dict) -> Q:
        """
        Handle label filtering.

        This is needed because filtering on a reverse ManyToMany relation
        with and using exists ensures each label condition gets its own join.
        """
        lookup = "name__iexact" if self.operator == ":=" else "name__icontains"
        label_filter = {lookup: text}
        label_query = Label.objects.filter(**label_filter)
        project = context.get("project")
        if project:
            label_query = label_query.filter(project=project)

        return Q(Exists(label_query.filter(unit__id=OuterRef("source_unit_id"))))

    def check_field(self, text: str, context: dict) -> Q:
        """
        Handle check filtering.

        This is needed because filtering on a reverse ForeignKey relation
        with AND using exists ensures each check condition gets its own subquery.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.checks.models import Check

        lookup = "name__iexact" if self.operator == ":=" else "name__icontains"
        return Q(
            Exists(
                Check.objects.filter(
                    **{lookup: text}, dismissed=False, unit_id=OuterRef("pk")
                )
            )
        )

    def dismissed_check_field(self, text: str, context: dict) -> Q:
        """
        Handle dismissed check filtering.

        This is needed because filtering on a reverse ForeignKey relation
        with AND using exists ensures each check condition gets its own subquery.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.checks.models import Check

        lookup = "name__iexact" if self.operator == ":=" else "name__icontains"
        return Q(
            Exists(
                Check.objects.filter(
                    **{lookup: text}, dismissed=True, unit_id=OuterRef("pk")
                )
            )
        )

    def screenshot_field(self, text: str, context: dict) -> Q:
        """
        Handle screenshot filtering.

        This is needed because filtering on ManyToMany relations
        with AND using exists ensures each screenshot condition gets its own subquery.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.screenshots.models import Screenshot

        lookup = "name__iexact" if self.operator == ":=" else "name__icontains"
        screenshot_query = Screenshot.objects.filter(**{lookup: text})
        return Q(
            Exists(screenshot_query.filter(units__id=OuterRef("source_unit_id")))
            | Exists(screenshot_query.filter(units__id=OuterRef("pk")))
        )

    def convert_changed(self, text: str) -> datetime | tuple[datetime, datetime]:
        return self.convert_datetime(text)

    def convert_source_changed(self, text: str) -> datetime | tuple[datetime, datetime]:
        return self.convert_datetime(text)

    def convert_last_changed(self, text: str) -> datetime | tuple[datetime, datetime]:
        return self.convert_datetime(text)

    def convert_added(self, text: str) -> datetime | tuple[datetime, datetime]:
        return self.convert_datetime(text)

    def convert_position(self, text: str) -> int:
        return self.convert_int(text)

    def convert_priority(self, text: str) -> int:
        return self.convert_int(text)

    def convert_labels_count(self, text: str) -> int:
        return self.convert_int(text)

    # ruff: ignore[any-type]
    def field_extra(self, field: str, query: Q, match: Any) -> Q:
        if field == "comment":
            return query & Q(comment__resolved=False)
        if field == "resolved_comment":
            return query & Q(comment__resolved=True)

        return super().field_extra(field, query, match)

    def convert_non_field(self, context: dict) -> Q:
        return (
            self.source_field(self.match, context)
            | Q(target__substring=self.match)
            | Q(context__substring=self.match)
        )

    def get_annotations(self, context: dict) -> dict[str, Expression]:
        if self.field == "labels_count":
            labels = (
                Label.objects.filter(unit=OuterRef("source_unit_id"))
                .order_by()
                .values("unit")
                .annotate(count=Count("pk"))
                .values("count")
            )
            return {"labels_count": Coalesce(Subquery(labels), 0)}
        return super().get_annotations(context)


class UserTermExpr(BaseTermExpr):
    CHANGE_FIELDS: ClassVar[set[str]] = {
        "change_action",
        "change_time",
        "contributes",
        "translates",
    }
    CHANGE_FIELD_MAP: ClassVar[dict[str, str]] = {
        "change_action": "action",
        "change_time": "timestamp",
        "translates": "language__code",
    }
    PLAIN_FIELDS: ClassVar[set[str]] = {"username", "full_name"}
    NONTEXT_FIELDS: ClassVar[dict[str, str]] = {
        "joined": "date_joined",
    }
    EXACT_FIELD_MAP: ClassVar[dict[str, str]] = {
        "language": "profile__languages__code",
    }
    enable_fulltext: ClassVar[bool] = False

    def convert_joined(self, text: str) -> datetime | tuple[datetime, datetime]:
        return self.convert_datetime(text)

    def convert_non_field(self, context: dict) -> Q:
        return Q(username__icontains=self.match) | Q(full_name__icontains=self.match)

    def change_field_name(self, field: str, suffix: str | None = None) -> str:
        if suffix is None:
            suffix = OPERATOR_MAP[self.operator]
        if field == "translates" and suffix == "substring":
            suffix = "iexact"
        if field == "translates":
            return f"{self.CHANGE_FIELD_MAP[field]}__{suffix}"
        if suffix in {"substring", "iexact"}:
            return self.CHANGE_FIELD_MAP[field]
        return f"{self.CHANGE_FIELD_MAP[field]}__{suffix}"

    def as_change_query(self, context: dict) -> Q:
        field = cast("str", self.field)
        if field == "contributes":
            return self.contributes_query(self.match)
        match = self.match
        convert_method = getattr(self, f"convert_{field}", None)
        if convert_method is not None:
            match = convert_method(match)
        return self.build_field_query(field, match, self.change_field_name)

    def contributes_query(self, text: str) -> Q:
        if (
            not isinstance(text, str)
            or not text.strip()
            or any(char in text for char in "*?")
            or any(not part for part in text.split("/"))
        ):
            raise SearchQueryError(
                gettext("A concrete project or component is required.")
            )
        if "/" not in text:
            return Q(project__slug__iexact=text)
        return Q(component_id__in=Component.objects.filter_by_path(text).values("pk"))

    def change_queryset(self, context: dict) -> QuerySet[Change]:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Change

        user = context["user"]
        result: QuerySet[Change] = Change.objects.filter_projects(
            user
        ).filter_components(user)
        if not user.is_superuser:
            from weblate.accounts.visibility import filter_contributor_changes  # ruff: ignore[import-outside-top-level]

            result = filter_contributor_changes(result, user)
        return result.filter(user_id=OuterRef("pk"))

    def as_parsed_query(self, context: dict) -> ParsedQuery:
        if self.field in self.CHANGE_FIELDS:
            return ParsedQuery.from_change_query(
                self.as_change_query(context),
                self.change_queryset(context),
                resource_bounded=self.field == "contributes",
            )
        return super().as_parsed_query(context)

    def as_query(self, context: dict) -> Q:
        if self.field in self.CHANGE_FIELDS:
            return self.as_parsed_query(context).materialize()
        return super().as_query(context)


class SuperuserUserTermExpr(UserTermExpr):
    STRING_FIELD_MAP: ClassVar[dict[str, str]] = {
        "email": "email",
    }

    def as_query(self, context: dict) -> Q:
        current = super().as_query(context)
        if (
            self.field not in {"", None, "email", "username"}
            or self.operator not in {":", ":="}
            or not isinstance(self.match, str)
            or not self.match
        ):
            return current
        from weblate.accounts.models import AuditLog  # ruff: ignore[import-outside-top-level]

        former = Q()
        if self.field != "username":
            former |= Q(params__email__iexact=self.match)
        if self.field != "email":
            former |= Q(params__former_username__iexact=self.match)
        matches = AuditLog.objects.removals().filter(former)
        return current | Q(pk__in=matches.values("user_id"))

    def email_field(self, text: str | RegexExpr, context: dict) -> Q:
        return self.build_field_query("email", text) | self.build_field_query(
            "email",
            text,
            lambda field, suffix: (
                "social_auth__verifiedemail__" + self.field_name(field, suffix)
            ),
        )

    def convert_ip(self, text: str) -> str:
        try:
            return str(ip_address(text))
        except ValueError as exc:
            raise SearchQueryError(
                gettext("Could not parse IP address: {}").format(text)
            ) from exc

    def ip_field(self, text: str, context: dict) -> Q:
        if self.operator not in {":", ":="}:
            raise SearchQueryError(
                gettext("Unsupported lookup for {field}: {value}").format(
                    field="ip", value=text
                )
            )
        return Q(auditlog__address=self.convert_ip(text))

    def convert_non_field(self, context: dict) -> Q:
        result = (
            Q(username__icontains=self.match)
            | Q(full_name__icontains=self.match)
            | Q(email__iexact=self.match)
            | Q(social_auth__verifiedemail__email__iexact=self.match)
        )
        try:
            address = self.convert_ip(self.match)
        except SearchQueryError:
            return result
        return result | Q(auditlog__address=address)

    def is_field(self, text: str, context: dict) -> Q:
        if text == "active":
            return Q(is_active=True)
        if text == "bot":
            return Q(is_bot=True)
        if text == "superuser":
            return Q(is_superuser=True)
        if text == "removed":
            from weblate.accounts.models import AuditLog  # ruff: ignore[import-outside-top-level]

            return Q(pk__in=AuditLog.objects.removals().values("user_id"))
        if text == "pending-removal":
            return Q(activity_state__removal_at__isnull=False)

        return super().is_field(text, context)


def screenshot_unit_count() -> Expression:
    """Count assigned units without multiplying the screenshot search join."""
    # ruff: ignore[import-outside-top-level]
    from weblate.screenshots.models import Screenshot

    assigned_units = (
        Screenshot.units.through.objects.filter(screenshot_id=OuterRef("pk"))  # type: ignore[misc]  # The aggregate alias is dynamic.
        .order_by()
        .values("screenshot_id")
        .annotate(count=Count("pk"))
        .values("count")
    )
    return Coalesce(Subquery(assigned_units), 0)


class ScreenshotTermExpr(BaseTermExpr):
    PLAIN_FIELDS: ClassVar[set[str]] = {"name"}
    NONTEXT_FIELDS: ClassVar[dict[str, str]] = {
        "id": "id",
        "strings": "strings",
        "timestamp": "timestamp",
    }
    STRING_FIELD_MAP: ClassVar[dict[str, str]] = {
        "context": "units__context",
        "location": "units__location",
        "path": "repository_filename",
        "repository": "repository_filename",
        "string": "units__source",
    }
    enable_fulltext: ClassVar[bool] = False

    def fixup(self) -> None:
        if self.field in {
            "context",
            "language",
            "location",
            "path",
            "repository",
            "string",
        } and self.operator not in {":", ":="}:
            self.match = f"{self.operator[1:]}{self.match}"
            self.operator = ":"
        super().fixup()

    def convert_non_field(self, context: dict) -> Q:
        return Q(name__icontains=self.match)

    def language_field(self, text: str | RegexExpr, context: dict) -> Q:
        if isinstance(text, RegexExpr):
            return self.build_field_query(
                "language_code",
                text,
                lambda _field, suffix: f"translation__language__code__{suffix}",
            ) | self.build_field_query(
                "language_name",
                text,
                lambda _field, suffix: f"translation__language__name__{suffix}",
            )
        if self.operator == ":=":
            return Q(translation__language__code__iexact=text) | Q(
                translation__language__name__iexact=text
            )
        return Q(translation__language__code__icontains=text) | Q(
            translation__language__name__icontains=text
        )

    def field_name(self, field: str, suffix: str | None = None) -> str:
        if field in self.NONTEXT_FIELDS:
            if suffix is None:
                suffix = OPERATOR_MAP[self.operator]
            if suffix in {"substring", "iexact", "icontains"}:
                return self.NONTEXT_FIELDS[field]
            return f"{self.NONTEXT_FIELDS[field]}__{suffix}"
        return super().field_name(field, suffix)

    def has_field(self, text: str, context: dict) -> Q:
        if text == "string":
            return Q(units__isnull=False)
        if text in {"path", "repository"}:
            return ~Q(repository_filename="")

        return super().has_field(text, context)

    def reject_regex(
        self, text: str | RangeExpr | RegexExpr, field: str
    ) -> str | RangeExpr:
        if isinstance(text, RegexExpr):
            raise SearchQueryError(
                gettext("Regular expression not supported for field {}").format(field)
            )
        return text

    def convert_strings(
        self, text: str | RangeExpr | RegexExpr
    ) -> int | tuple[int, int]:
        text = self.reject_regex(text, "strings")
        return self.convert_int(text)

    def convert_timestamp(
        self, text: str | RangeExpr | RegexExpr
    ) -> datetime | tuple[datetime, datetime]:
        text = self.reject_regex(text, "timestamp")
        return self.convert_datetime(text)

    def convert_id(self, text: str | RangeExpr | RegexExpr) -> int | set[int]:
        text = self.reject_regex(text, "id")
        if isinstance(text, RangeExpr):
            raise SearchQueryError(
                gettext("Range not supported for field {}").format("id")
            )
        return super().convert_id(text)

    def get_annotations(self, context: dict) -> dict[str, Expression]:
        if self.field == "strings":
            return {"strings": screenshot_unit_count()}
        return super().get_annotations(context)


PARSERS: dict[SearchParser, ParserElement] = {
    "unit": build_parser(UnitTermExpr),
    "user": build_parser(UserTermExpr),
    "superuser": build_parser(SuperuserUserTermExpr),
    "screenshot": build_parser(ScreenshotTermExpr),
}
STRUCTURE_PARSER = build_parser(None)
PARSER_LOCK = threading.Lock()


def parser_to_parsed_query(
    obj: ParseResults | BaseTermExpr, context: dict
) -> ParsedQuery:
    # Simple lookups
    if isinstance(obj, BaseTermExpr):
        return obj.as_parsed_query(context)

    # Operators
    operator = ""
    expressions: list[ParsedQuery] = []
    was_operator = False
    for item in obj:
        if isinstance(item, str) and (current := item.upper()) in {"OR", "AND", "NOT"}:
            if operator and current != operator:
                msg = gettext("Mixed operators!")
                raise SearchQueryError(msg)
            operator = current
            was_operator = True
            continue
        if not was_operator and expressions:
            # Implicit AND
            expressions[-1] = expressions[-1].combine_and(
                parser_to_parsed_query(item, context)
            )
        else:
            expressions.append(parser_to_parsed_query(item, context))
        was_operator = False

    if not expressions:
        return ParsedQuery.from_query(Q())

    if operator == "NOT":
        return expressions[0].negate()
    if operator == "AND":
        result = expressions[0]
        for expression in expressions[1:]:
            result = result.combine_and(expression)
        return result

    result = expressions[0]
    for expression in expressions[1:]:
        result = result.combine_or(expression)
    return result


def parser_to_query(obj: ParseResults | BaseTermExpr, context: dict) -> Q:
    return parser_to_parsed_query(obj, context).materialize()


def parser_annotations(
    obj: ParseResults | BaseTermExpr, context: dict
) -> dict[str, Expression]:
    result: dict[str, Expression] = {}
    if isinstance(obj, BaseTermExpr):
        result.update(obj.get_annotations(context))
    else:
        for item in obj:
            if isinstance(item, (BaseTermExpr, ParseResults)):
                result.update(parser_annotations(item, context))
    return result


def check_search_structure(text: str) -> None:
    """Bound recursive work before entering the shared infix parser."""
    depth = groups = negations = 0
    for part in STRUCTURE_PARSER.parse_string(text, parse_all=True):
        if part == "(":
            depth += 1
            groups += 1
        elif part == ")":
            depth = max(0, depth - 1)
        elif part.upper() == "NOT":
            negations += 1
        else:
            negations = 0
        if (
            depth > MAX_SEARCH_NESTING
            or groups > MAX_SEARCH_GROUPS
            or negations > MAX_SEARCH_NEGATIONS
        ):
            raise SearchQueryError(gettext("Search query is too complex."))


def parse_string(text: str, parser: SearchParser) -> ParseResults:
    if len(text) > MAX_SEARCH_QUERY_LENGTH:
        raise SearchQueryError(gettext("Search query is too long."))
    if "\x00" in text:
        raise SearchQueryError(gettext("Invalid character in the query string"))
    with PARSER_LOCK:
        try:
            check_search_structure(text)
            parsed = PARSERS[parser].parse_string(text, parse_all=True)
        except RecursionError as error:
            raise SearchQueryError(gettext("Search query is too complex.")) from error
        except ParseException as error:
            raise SearchQueryError(
                gettext("Failed to parse the query string: {}").format(error)
            ) from error

    remaining = [parsed]
    term_count = 0
    while remaining:
        for item in remaining.pop():
            if isinstance(item, BaseTermExpr):
                term_count += 1
                if term_count > MAX_SEARCH_QUERY_TERMS:
                    raise SearchQueryError(gettext("Search query is too complex."))
            elif isinstance(item, ParseResults):
                remaining.append(item)
    return parsed


type SearchHighlightField = Literal["source", "target", "context"]

HIGHLIGHT_FIELDS: dict[str | None, tuple[SearchHighlightField, ...]] = {
    None: ("source", "target", "context"),
    "source": ("source",),
    "target": ("target",),
    "context": ("context",),
    "key": ("context",),
}


@dataclass(frozen=True, slots=True)
class SearchHighlight:
    """Patterns to highlight, derived from the positive terms of a search query."""

    patterns: dict[SearchHighlightField, tuple[regex.Pattern, ...]]
    user_regexes: frozenset[regex.Pattern] = frozenset()
    disabled: set[regex.Pattern] = dataclass_field(
        default_factory=set, compare=False, repr=False
    )

    def get_patterns(
        self, field: SearchHighlightField | None = None
    ) -> tuple[regex.Pattern, ...]:
        if field is not None:
            patterns = self.patterns.get(field, ())
        else:
            patterns = tuple(dict.fromkeys(chain.from_iterable(self.patterns.values())))
        if self.disabled:
            return tuple(
                pattern for pattern in patterns if pattern not in self.disabled
            )
        return patterns

    def finditer(
        self, value: str, field: SearchHighlightField | None = None
    ) -> list[tuple[int, int]]:
        """Return sorted, non-overlapping spans matching any of the patterns."""
        spans: list[tuple[int, int]] = []
        for pattern in self.get_patterns(field):
            if pattern in self.disabled:
                continue
            try:
                spans.extend(
                    match.span()
                    for match in pattern.finditer(value, timeout=REGEX_TIMEOUT)
                    if match.end() > match.start()
                )
            except TimeoutError:
                self.disabled.update(self.user_regexes)
                self.disabled.add(pattern)
                continue

        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged


def compile_highlight_pattern(term: BaseTermExpr) -> regex.Pattern | None:
    """Convert a search term to a Python pattern following the database lookup."""
    match = term.match
    if isinstance(match, RegexExpr):
        expr = match.expr
        flags = regex.VERSION0 | regex.DOTALL
        if expr.startswith("(?i)"):
            expr = expr.removeprefix("(?i)")
            flags |= regex.IGNORECASE
        try:
            return regex.compile(expr, flags)
        except regex.error:
            return None
    if not isinstance(match, str) or not match:
        return None
    if term.operator == ":=":
        return regex.compile(rf"\A{regex.escape(match)}\Z", regex.VERSION0)
    if term.operator == ":":
        return regex.compile(regex.escape(match), regex.VERSION0 | regex.IGNORECASE)
    return None


def collect_highlight_terms(
    obj: ParseResults | BaseTermExpr,
    patterns: dict[SearchHighlightField, list[regex.Pattern]],
    user_regexes: set[regex.Pattern],
    *,
    negated: bool = False,
) -> None:
    if isinstance(obj, BaseTermExpr):
        if negated or obj.field not in HIGHLIGHT_FIELDS:
            return
        pattern = compile_highlight_pattern(obj)
        if pattern is not None:
            if isinstance(obj.match, RegexExpr):
                user_regexes.add(pattern)
            for field in HIGHLIGHT_FIELDS[obj.field]:
                patterns[field].append(pattern)
        return

    is_not = any(isinstance(item, str) and item.upper() == "NOT" for item in obj)
    for item in obj:
        if isinstance(item, (BaseTermExpr, ParseResults)):
            collect_highlight_terms(
                item, patterns, user_regexes, negated=negated ^ is_not
            )


@lru_cache(maxsize=128)
def parse_highlight(text: str) -> SearchHighlight | None:
    """Build highlighting patterns for a unit search query."""
    if not text:
        return None
    try:
        parsed = parse_string(text, "unit")
    except SearchQueryError:
        return None
    patterns: dict[SearchHighlightField, list[regex.Pattern]] = defaultdict(list)
    user_regexes: set[regex.Pattern] = set()
    collect_highlight_terms(parsed, patterns, user_regexes)
    if not patterns:
        return None
    return SearchHighlight(
        {
            field: tuple(dict.fromkeys(field_patterns))
            for field, field_patterns in patterns.items()
        },
        frozenset(user_regexes),
    )


@lru_cache(maxsize=128)
def unit_lookup_multivalued_path(lookup: str) -> str | None:
    """Identify the first multi-valued relation used by a unit lookup."""
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Unit

    model: type[Model] = Unit
    parts = lookup.split("__")
    for index, part in enumerate(parts):
        try:
            field = model._meta.get_field(part)  # ruff: ignore[private-member-access]
        except FieldDoesNotExist:
            # The remainder is a lookup, transform, or annotation.
            return None
        if field.one_to_many or field.many_to_many:
            return "__".join(parts[: index + 1])
        related_model = field.related_model if field.is_relation else None
        if related_model is None:
            return None
        model = related_model
    return None


def unit_query_related_paths(query: Q) -> set[str]:
    paths: set[str] = set()
    for child in query.children:
        if isinstance(child, Q):
            paths.update(unit_query_related_paths(child))
        elif isinstance(child, tuple) and (
            path := unit_lookup_multivalued_path(child[0])
        ):
            paths.add(path)
    return paths


def has_negated_related_query(query: Q) -> bool:
    if query.negated:
        return bool(unit_query_related_paths(query))
    return any(
        has_negated_related_query(child)
        for child in query.children
        if isinstance(child, Q)
    )


def unit_query_without_duplicates(query: Q, annotations: dict[str, Expression]) -> Q:
    """Avoid multiplying independent relations while preserving shared-row filters."""
    paths = unit_query_related_paths(query)
    if not paths:
        return query

    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Unit

    # An OR can match any branch. Split only here, after the complete predicate
    # is known, so a sibling AND can still constrain the same related row.
    split = len(paths) > 1 and not has_negated_related_query(query)
    if split and query.connector == Q.OR:
        alternatives = Q()
        for child in query.children:
            condition = child if isinstance(child, Q) else Q(child)
            alternatives |= unit_query_without_duplicates(condition, annotations)
        return alternatives

    scalar = Q()
    related = Q()
    groups: dict[str, Q] = defaultdict(Q)
    if query.connector == Q.AND and not query.negated:
        for child in query.children:
            condition = child if isinstance(child, Q) else Q(child)
            condition_paths = unit_query_related_paths(condition)
            if not condition_paths:
                scalar &= condition
                continue
            related &= condition
            if len(condition_paths) == 1:
                groups[next(iter(condition_paths))] &= condition
            else:
                split = False
    else:
        related = query

    candidates = Unit.objects.alias(**annotations)
    if split and groups:
        for condition in groups.values():
            scalar &= Q(Exists(candidates.filter(condition, pk=OuterRef("pk"))))
        return scalar
    matches = candidates.filter(related, pk=OuterRef("pk"))
    if len(paths) > 1:
        # A nested disjunction can share related rows with another term.
        # Activate before iterator() chooses its cursor; execution-time
        # detection still covers lazy querysets evaluated in another session.
        activate_search_budget(related=True)
        return scalar & Q(BudgetedRelatedSearchExists(matches))
    return scalar & Q(Exists(matches))


@with_search_budget
def parse_query(
    text: str, parser: SearchParser = "unit", **context
) -> tuple[Q, dict[str, Expression]]:
    # Returned Q objects are lazy. HTTP and automation callers keep an outer
    # search_budget_session active while evaluating their querysets.
    try:
        parsed = parse_string(text, parser)
        filters = parser_to_query(parsed, context)
        annotations = parser_annotations(parsed, context)
        if parser == "unit":
            filters = unit_query_without_duplicates(filters, annotations)
    except SearchBudgetExceededError as error:
        raise SearchQueryError(error.get_message()) from error
    return filters, annotations
