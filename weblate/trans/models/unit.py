# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, cast

from django.conf import settings
from django.contrib.postgres import indexes as postgres_indexes
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connections, models, transaction
from django.db import Error as DjangoDatabaseError
from django.db.models import (
    Count,
    Exists,
    F,
    ManyToManyField,
    Max,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.expressions import CombinedExpression
from django.db.models.functions import MD5, Cast, Coalesce, Length, Lower
from django.db.transaction import TransactionManagementError
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy, ngettext
from pyparsing import ParseException

from weblate.auth.results import PermissionResult
from weblate.auth.scope import get_permission_scope_query
from weblate.checks.flags import Flags, FlagsValidator
from weblate.checks.models import CHECKS, Check
from weblate.checks.parser import FlagLimitError
from weblate.formats.helpers import CONTROLCHARS, CONTROLCHARS_TRANS
from weblate.memory.tasks import (
    get_unit_memory_update,
    schedule_memory_update,
)
from weblate.memory.utils import is_valid_memory_entry
from weblate.trans.actions import ActionEvents
from weblate.trans.autofixes import fix_target
from weblate.trans.file_format_params import DOSLineEndings
from weblate.trans.mixins import LoggerMixin
from weblate.trans.models.category import Category
from weblate.trans.models.change import Change
from weblate.trans.models.comment import Comment
from weblate.trans.models.pending import PendingUnitChange
from weblate.trans.models.project import CommitPolicyChoices, Project
from weblate.trans.models.source import (
    propagate_parent_change,
    source_operation_method,
    source_project_gate,
)
from weblate.trans.models.suggestion import Suggestion
from weblate.trans.models.variant import Variant
from weblate.trans.propagation import (
    propagation_filter,
    propagation_uses_custom_sources,
)
from weblate.trans.signals import unit_post_sync, unit_pre_create
from weblate.trans.source_snapshot import MissingSourceCache, SourceSnapshot
from weblate.trans.util import (
    count_words,
    is_plural,
    is_unused_string,
    join_plural,
    split_plural,
)
from weblate.trans.validators import (
    TranslationTextTooLongError,
    is_autofixed_text_too_long,
    is_translation_text_change_too_long,
    validate_check_flags,
    validate_translation_text_change,
)
from weblate.utils import messages
from weblate.utils.db import verify_in_transaction
from weblate.utils.errors import report_error
from weblate.utils.hash import calculate_hash, hash_to_checksum
from weblate.utils.regex import regex_findall
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
    StringState,
    get_state_label,
)
from weblate.utils.tracing import start_span

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable
    from datetime import datetime

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.formats.base import TranslationUnit
    from weblate.lang.models import Language, Plural
    from weblate.machinery.base import UnitMemoryResultDict
    from weblate.memory.tasks import MemoryUpdatePayload
    from weblate.trans.models.label import Label
    from weblate.trans.models.translation import Translation
    from weblate.utils.stats import StatItem, TranslationStats
    from weblate.utils.terminology import TermRecord


NEWLINES = re.compile(r"\r\n|\r|\n")
LOCKED_COMPONENT_ORDER_FIELD = "translation__component__locked"
COMPONENT_ORDER_FIELDS = [
    # Order by priority for custom ordering
    "translation__component__priority",
    # Show glossaries at the end
    "translation__component__is_glossary",
    "translation__component__name",
]
UNIT_METADATA_UPDATE_FIELDS = (
    "details",
    "source",
    "target",
    "location",
    "note",
    "position",
    "automatically_translated",
    "flags",
    "last_updated",
    "line_number",
)
UNIT_SOURCE_UPDATE_FIELDS = (
    "translation_parent",
    "details",
    "state",
    "original_state",
    "num_words",
    "last_updated",
)


class UnitFlagAction(NamedTuple):
    action: str
    flag: str
    label: str
    scope: str
    disabled_reason: str = ""


def orders_units_by_component(obj: object) -> bool:
    """Return whether the object scope spans component-ordered units."""
    if isinstance(obj, (Project, Category)):
        return True

    from weblate.utils.stats import (  # ruff: ignore[import-outside-top-level]
        CategoryLanguage,
        ProjectLanguage,
        WorkspaceLanguage,
    )

    return isinstance(obj, (ProjectLanguage, CategoryLanguage, WorkspaceLanguage))


def get_component_order_fields(sign: str = "") -> list[str]:
    return [
        # Show locked components at the end, regardless of sort direction
        LOCKED_COMPONENT_ORDER_FIELD,
        *(f"{sign}{field}" for field in COMPONENT_ORDER_FIELDS),
    ]


def fill_in_source_translation(units: Iterable[Unit]) -> None:
    """
    Inject source translation into component from the source unit.

    This materializes the query.

    This assumes prefetch_source() was called before on the query.
    """
    for unit in units:
        unit.translation.component.source_translation = unit.source_unit.translation


class UnitQuerySet(models.QuerySet["Unit", "Unit"]):
    def bulk_update_source_units(self, units: list[Unit]) -> None:
        """
        Persist a prepared reconciliation batch without invoking model save hooks.

        Only existing, distinct units are supported. The caller prepares save
        bookkeeping and dispatches notifications after the rows are persisted.
        """
        self._bulk_update_values(units, UNIT_SOURCE_UPDATE_FIELDS)

    def _bulk_update_values(
        self, units: list[Unit], field_names: tuple[str, ...]
    ) -> None:
        """
        Persist prepared field values for an existing-unit batch by ID.

        This internal writer uses the database alias, but not queryset filters.
        Call it only on unfiltered querysets with explicit concrete field names.
        It does not prepare model saves, evaluate expressions, or send signals.
        """
        if not units:
            return
        if len(units) > 500:
            msg = "Unit update batches must contain at most 500 units."
            raise ValueError(msg)
        if any(unit.pk is None or unit._state.adding for unit in units):  # ruff: ignore[private-member-access]
            msg = "Batch updates require saved units."
            raise ValueError(msg)
        if len({unit.pk for unit in units}) != len(units):
            msg = "Batch updates require distinct units."
            raise ValueError(msg)

        database = connections[self.db]
        model_meta = Unit._meta  # ruff: ignore[private-member-access]
        concrete_fields = {
            model_field.name: model_field for model_field in model_meta.concrete_fields
        }
        fields = [
            model_meta.pk,
            *(concrete_fields[name] for name in field_names),
        ]
        quote = database.ops.quote_name
        columns = [quote(cast("str", model_field.column)) for model_field in fields]
        row_sql = (
            "("
            + ", ".join(
                f"%s::{model_field.db_type(database)}" for model_field in fields
            )
            + ")"
        )
        assignments = ", ".join(
            f"{column} = incoming.{column}" for column in columns[1:]
        )
        # Only model identifiers and database types enter the statement. All
        # unit content, including JSON, is passed through field preparation and
        # query parameters.
        sql = (
            f"UPDATE {quote(model_meta.db_table)} AS existing SET {assignments} "  # ruff: ignore[suspicious-sql-string-construction]
            "FROM (VALUES "
            + ", ".join([row_sql] * len(units))
            + f") AS incoming ({', '.join(columns)}) "
            + f"WHERE existing.{columns[0]} = incoming.{columns[0]}"
        )
        params = [
            model_field.get_db_prep_save(
                getattr(unit, model_field.attname), connection=database
            )
            for unit in units
            for model_field in fields
        ]
        with (
            transaction.atomic(using=self.db, savepoint=False),
            database.cursor() as cursor,
        ):
            cursor.execute(sql, params)
            if cursor.rowcount != len(units):
                msg = "Batch update did not update every unit."
                raise DatabaseError(msg)

    def with_last_content_author(self) -> UnitQuerySet:
        """
        Annotate the latest content author's ID, or None without a known author.

        A null author on the latest change does not select an older author.
        Callers needing a concrete account should fall back to anonymous.
        """
        latest = (
            Change.objects.content()
            .filter(unit_id=OuterRef("pk"))
            .order_by("-timestamp", "-pk")
            .values("author_id")[:1]
        )
        return self.annotate(last_content_author_id=Subquery(latest))

    def delete(self):
        project_ids = self.values_list(
            "translation__component__project_id", flat=True
        ).distinct()
        with source_project_gate(project_ids, using=self.db):
            return super().delete()

    def prefetch(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.component import (
            Component,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import (
            Workspace,
        )

        return self.prefetch_related(
            "translation",
            "translation__language",
            "translation__plural",
            models.Prefetch(
                "translation__component", queryset=Component.objects.defer_huge()
            ),
            models.Prefetch(
                "translation__component__category",
                queryset=Category.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__category__project",
                queryset=Project.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__category__category",
                queryset=Category.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__category__category__project",
                queryset=Project.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__category__category__category",
                queryset=Category.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__category__category__category__project",
                queryset=Project.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__project",
                queryset=Project.objects.defer_huge(),
            ),
            models.Prefetch(
                "translation__component__project__workspace",
                queryset=Workspace.objects.defer_huge().with_display_names(),
            ),
            "translation__component__source_language",
            "translation__component__category__project__workspace",
            "translation__component__category__category__project__workspace",
            "translation__component__category__category__category__project__workspace",
        )

    def prefetch_translation_parent(self):
        """Load the complete effective source, including its language and rules."""
        return self.prefetch_related(
            "translation_parent__translation__language",
            "translation_parent__translation__plural",
        )

    def prefetch_source(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.component import (
            Component,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import (
            Workspace,
        )

        return self.prefetch_translation_parent().prefetch_related(
            "source_unit",
            "source_unit__translation",
            "source_unit__translation__language",
            "source_unit__translation__plural",
            models.Prefetch(
                "source_unit__translation__component",
                queryset=Component.objects.defer_huge(),
            ),
            "source_unit__translation__component__source_language",
            models.Prefetch(
                "source_unit__translation__component__project",
                queryset=Project.objects.defer_huge(),
            ),
            models.Prefetch(
                "source_unit__translation__component__project__workspace",
                queryset=Workspace.objects.defer_huge(),
            ),
        )

    def fill_in_source_translation(self):
        """
        Inject source translation into component from the source unit.

        This materializes the query.

        This assumes prefetch_source() was called before on the query.
        """
        fill_in_source_translation(self)
        return self

    def with_source_issues(self) -> UnitQuerySet:
        return self.annotate(
            _has_source_issue=Exists(
                Comment.objects.open_source_issues().filter(unit_id=OuterRef("pk"))
            )
        )

    def prefetch_all_checks(self):
        return self.prefetch_related(
            "source_unit",
            "source_unit__translation",
            models.Prefetch(
                "source_unit__check_set",
                queryset=Check.objects.order(),
                to_attr="all_checks",
            ),
            models.Prefetch(
                "check_set",
                queryset=Check.objects.order(),
                to_attr="all_checks",
            ),
        ).with_source_issues()

    def count_screenshots(self):
        return self.annotate(Count("screenshots"))

    def prefetch_full(self, *, suggestion_details: bool = False):
        suggestions = Suggestion.objects.order()
        if suggestion_details:
            suggestions = suggestions.select_related("user").load_votes()
        return (
            self.prefetch_all_checks()
            .prefetch_source()
            .prefetch_related(
                "labels",
                "source_unit__labels",
                models.Prefetch(
                    "suggestion_set",
                    queryset=suggestions,
                    to_attr="suggestions",
                ),
                models.Prefetch(
                    "comment_set",
                    queryset=Comment.objects.filter(resolved=False),
                    to_attr="unresolved_comments",
                ),
            )
        )

    def prefetch_api(self):
        """Prefetch relations used by the unit API serializer."""
        return self.select_related(
            "translation_parent__translation__language",
            "translation_parent__translation__plural",
            "translation__component__source_language",
        ).prefetch_related(
            "labels",
            models.Prefetch(
                "check_set",
                queryset=Check.objects.filter(dismissed=False).only("unit_id"),
                to_attr="api_failing_checks",
            ),
            models.Prefetch(
                "suggestion_set",
                queryset=Suggestion.objects.only("unit_id"),
                to_attr="api_suggestions",
            ),
            models.Prefetch(
                "comment_set",
                queryset=Comment.objects.filter(resolved=False).only("unit_id"),
                to_attr="api_comments",
            ),
            models.Prefetch(
                "pending_changes",
                queryset=PendingUnitChange.objects.only("unit_id"),
                to_attr="api_pending_changes",
            ),
        )

    def prefetch_embed(self):
        """Prefetch relations needed by snippets/embed-units.html."""
        return (
            self.prefetch_all_checks()
            .prefetch_source()
            .prefetch_related(
                models.Prefetch(
                    "suggestion_set",
                    queryset=Suggestion.objects.order(),
                    to_attr="suggestions",
                ),
                models.Prefetch(
                    "comment_set",
                    queryset=Comment.objects.filter(resolved=False),
                    to_attr="unresolved_comments",
                ),
            )
        )

    def prefetch_bulk(self):
        """Prefetch useful for bulk editing."""
        return self.prefetch_full().prefetch_related("defined_variants")

    def search(self, query, **context) -> UnitQuerySet:
        """High level wrapper for searching."""
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.search import (
            parse_query,
        )

        filters, annotations = parse_query(query, **context)
        return self.annotate(**annotations).filter(filters)

    def exclude_blocked(self, *, custom_sources: bool = True) -> UnitQuerySet:
        """Exclude targets whose translation parent is not ready."""
        if not custom_sources:
            return self
        return self.filter(
            Q(details__translation_parent__blocked__isnull=True)
            | Q(details__translation_parent__blocked=False)
        )

    @staticmethod
    def effective_source_expression(
        *, custom_sources: bool = True
    ) -> models.F | models.Case:
        if custom_sources:
            return models.Case(
                models.When(
                    details__translation_parent__has_key="missing", then=Value("")
                ),
                default=Coalesce("translation_parent__target", "source"),
                output_field=models.TextField(),
            )
        return models.F("source")

    @staticmethod
    def effective_source_language_expression(
        *, custom_sources: bool = True
    ) -> models.F | models.Case:
        if custom_sources:
            return models.Case(
                models.When(
                    details__translation_parent__has_key="missing",
                    then=Cast(
                        "details__translation_parent__missing__language_id",
                        models.BigIntegerField(),
                    ),
                ),
                default=Coalesce(
                    "translation_parent__translation__language_id",
                    "translation__component__source_language_id",
                ),
                output_field=models.BigIntegerField(),
            )
        return models.F("translation__component__source_language_id")

    def with_effective_source(
        self, *, custom_sources: bool = True, select: bool = True
    ):
        """Expose effective source text and language for cross-unit comparisons."""
        annotate = self.annotate if select else self.alias
        rules = (
            {
                f"check_source_{field}": Coalesce(
                    f"translation_parent__translation__plural__{field}",
                    f"source_unit__translation__plural__{field}",
                    f"translation__plural__{field}",
                )
                for field in ("number", "formula", "type")
            }
            if custom_sources
            else {}
        )
        return annotate(
            **rules,
            check_source=self.effective_source_expression(
                custom_sources=custom_sources
            ),
            check_source_language=self.effective_source_language_expression(
                custom_sources=custom_sources
            ),
        )

    def same(self, unit: Unit, exclude: bool = True) -> UnitQuerySet:
        """Get units with the same source within the propagation group."""
        translation = unit.translation
        component = translation.component
        custom_sources = propagation_uses_custom_sources(component.project)
        result = (
            self.exclude_blocked(custom_sources=custom_sources)
            .filter(
                propagation_filter(
                    component.project, "translation__component__", component.name
                ),
                translation__language_id=translation.language_id,
            )
            .with_effective_source(custom_sources=custom_sources, select=False)
        )
        if custom_sources:
            result = result.filter(
                Q(
                    translation_parent__isnull=True,
                    source__lower__md5=MD5(Lower(Value(unit.effective_source))),
                    source=unit.effective_source,
                    translation__component__source_language_id=unit.effective_source_language.pk,
                )
                | Q(
                    translation_parent__target__lower__md5=MD5(
                        Lower(Value(unit.effective_source))
                    ),
                    translation_parent__target=unit.effective_source,
                    translation_parent__translation__language_id=unit.effective_source_language.pk,
                )
            )
        else:
            result = result.filter(
                source__lower__md5=MD5(Lower(Value(unit.source))),
                source=unit.source,
                translation__component__source_language_id=component.source_language_id,
            )
        result = result.filter(
            context__lower__md5=MD5(Lower(Value(unit.context))),
            context=unit.context,
        )
        if custom_sources:
            plural = unit.effective_source_plural
            result = result.filter(
                check_source_number=plural.number,
                check_source_formula=plural.formula,
                check_source_type=plural.type,
            )
        if exclude:
            result = result.exclude(pk=unit.id)
        return result

    def filter_restricted_peers(self, unit: Unit) -> UnitQuerySet:
        """Limit cross-component check peers to a stable visibility boundary."""
        component = unit.translation.component
        public = (component.project.ACCESS_PUBLIC, component.project.ACCESS_PROTECTED)
        project_peers = Q(translation__component__project_id=component.project_id)
        if component.project.access_control in public:
            project_peers |= Q(
                translation__component__project__access_control__in=public
            )
        return self.filter(project_peers).filter(
            Q(translation__component__restricted=False)
            | Q(translation__component_id=component.pk)
        )

    def same_target(self, unit: Unit, target: str | None = None) -> UnitQuerySet:
        """
        Get units with same target but different source.

        This is skipped for languages with a single plural form as that causes too
        many false positives, see https://github.com/WeblateOrg/weblate/issues/9450
        """
        if target is None:
            target = unit.target
        if not target or not any(split_plural(target)):
            return self.none()
        translation = unit.translation
        component = translation.component
        custom_sources = propagation_uses_custom_sources(component.project)
        result = (
            self.exclude_blocked(custom_sources=custom_sources)
            .filter(
                propagation_filter(
                    component.project, "translation__component__", component.name
                ),
                state__gte=STATE_TRANSLATED,
                target__lower__md5=MD5(Lower(Value(target))),
                target=target,
                translation__component__allow_translation_propagation=True,
                translation__plural_id=translation.plural_id,
                translation__plural__number__gt=1,
            )
            .filter_restricted_peers(unit)
            .with_effective_source(custom_sources=custom_sources, select=False)
            .filter(check_source_language=unit.effective_source_language.pk)
            .exclude(check_source=unit.effective_source)
        )
        if custom_sources:
            plural = unit.effective_source_plural
            result = result.filter(
                check_source_number=plural.number,
                check_source_formula=plural.formula,
                check_source_type=plural.type,
            )
        if not unit.translation.language.is_case_sensitive():
            result = result.exclude(
                check_source__lower__md5=MD5(Lower(Value(unit.effective_source)))
            )
        return result

    def order_by_request(
        self, form_data, obj, *, custom_sources: bool | None = None
    ) -> UnitQuerySet:
        sort_list_request = form_data.get("sort_by", "").split(",")
        available_sort_choices = [
            "priority",
            "position",
            "context",
            "num_words",
            "labels",
            "timestamp",
            "last_updated",
            "source",
            "target",
            "location",
            "component",
        ]
        countable_sort_choices: dict[str, dict[str, Any]] = {
            # Match the counts shown in the unit list
            "num_comments": {
                "order_by": "comment__count",
                "filter": Q(comment__resolved=False),
            },
            "num_failing_checks": {
                "order_by": "check__count",
                "filter": Q(check__dismissed=False),
            },
        }
        sort_list = []
        component_sort = False
        for choice in sort_list_request:
            unsigned_choice = choice.replace("-", "")
            if unsigned_choice in countable_sort_choices:
                return self.order_by_count(
                    choice.replace(
                        unsigned_choice,
                        countable_sort_choices[unsigned_choice]["order_by"],
                    ),
                    countable_sort_choices[unsigned_choice]["filter"],
                )
            if unsigned_choice in available_sort_choices:
                if unsigned_choice == "component":
                    component_sort = True
                    sign = "-" if choice[0] == "-" else ""
                    sort_list.extend(get_component_order_fields(sign))
                    continue

                if unsigned_choice == "labels":
                    choice = choice.replace("labels", "max_labels_name")
                sort_list.append(choice)
        if (
            component_sort
            and orders_units_by_component(obj)
            and "position" not in sort_list
        ):
            sort_list.append("position")
        if not sort_list:
            if hasattr(obj, "component") and obj.component.is_glossary:
                sort_list = ["source"]
            elif orders_units_by_component(obj):
                sort_list = [*get_component_order_fields(), "-priority", "position"]
            else:
                sort_list = ["-priority", "position"]
        queryset = self
        if "source" in sort_list or "-source" in sort_list:
            queryset = self.with_source_ordering(obj, custom_sources=custom_sources)
            sort_list = [
                choice.replace("source", "sort_source")
                if choice in {"source", "-source"}
                else choice
                for choice in sort_list
            ]
        if "max_labels_name" in sort_list or "-max_labels_name" in sort_list:
            return queryset.annotate(max_labels_name=Max("labels__name")).order_by(
                *sort_list
            )
        return queryset.order_by(*sort_list)

    def with_source_ordering(self, obj, *, custom_sources: bool | None = None):
        if custom_sources is None:
            project = obj if isinstance(obj, Project) else getattr(obj, "project", None)
            if project is None and hasattr(obj, "component"):
                project = obj.component.project
            custom_sources = project is None or bool(
                project.translation_parent_language_ids
            )
        return self.alias(
            sort_source=self.effective_source_expression(custom_sources=custom_sources)
        )

    def order_by_count(self, choice: str, count_filter) -> UnitQuerySet:
        model = choice.split("__", 1)[0].replace("-", "")
        annotation_name = choice.replace("-", "")
        return self.annotate(
            **{annotation_name: Count(model, filter=count_filter)}
        ).order_by(choice)

    @cached_property
    def source_context_lookup(self):
        return {(unit.context, unit.source): unit for unit in self}

    @cached_property
    def source_lookup(self) -> dict[str, Unit]:
        return {unit.source: unit for unit in self}

    @cached_property
    def id_hash_lookup(self) -> dict[int, Unit]:
        return {unit.id_hash: unit for unit in self}

    def get_unit(self, ttunit: TranslationUnit) -> Unit:
        """
        Find unit matching translate-toolkit unit.

        This is used for import, so kind of fuzzy matching is expected.
        """
        import_id_hash = getattr(ttunit, "import_id_hash", None)
        if import_id_hash is not None:
            try:
                return self.id_hash_lookup[import_id_hash]
            except KeyError:
                pass

        source = ttunit.source
        context = ttunit.context

        contexts = [context]
        # Special case for XLIFF, strip file
        if "///" in context:
            contexts.append(context.split("///", 1)[1])

        # Try with empty context if exact context is not found, useful for importing
        # monolingual to bilingual
        if context:
            contexts.append("")

        # Lookups based on context
        for match in contexts:
            try:
                return self.source_context_lookup[match, source]
            except KeyError:
                continue

        # Fallback to source string only lookup
        try:
            return self.source_lookup[source]
        except KeyError:
            msg = "No matching unit found!"
            raise Unit.DoesNotExist(msg) from None

    def order(self):
        return self.order_by("-priority", "position")

    def filter_access(self, user: User):
        """Filter units by visibility, not by an action permission."""
        result = self
        if user.needs_project_filter:
            result = result.filter(
                user.get_project_access_query("translation__component__project")
            )
        if user.needs_component_restrictions_filter:
            result = result.filter(
                user.get_component_access_query("translation__component")
            )
        return result

    def filter_editable_scope(self, user: User) -> UnitQuerySet:
        """Keep units in scopes where the user can potentially edit."""
        if user.is_authenticated and not user.email:
            return self.none()
        if user.is_superuser:
            return self

        return self.filter(
            (
                Q(translation__component__is_glossary=False)
                & get_permission_scope_query(
                    user,
                    "unit.edit",
                    component_path="translation__component",
                    language_path="translation__language_id",
                )
            )
            | (
                Q(translation__component__is_glossary=True)
                & get_permission_scope_query(
                    user,
                    "glossary.edit",
                    component_path="translation__component",
                    language_path="translation__language_id",
                )
            ),
            translation__component__locked=False,
        ).exclude(state=STATE_READONLY)

    def get_ordered(self, ids):
        """Return list of units ordered by ID."""
        order = {unit_id: pos for pos, unit_id in enumerate(ids)}
        return sorted(self.filter(id__in=ids), key=lambda unit: order[unit.id])

    # pylint: disable-next=arguments-differ
    def select_for_update(self) -> UnitQuerySet:  # type: ignore[override]
        # Use weaker locking and limit locking to Unit table only
        return super().select_for_update(no_key=True, of=("self",))

    def annotate_stats(self, *, custom_sources: bool = True):
        source = self.effective_source_expression(custom_sources=custom_sources)
        return self.annotate(
            strings=Count("pk"), words=Sum("num_words"), chars=Sum(Length(source))
        )

    def clear_disk_state(self) -> None:
        """Remove snapshot bookkeeping from the current JSON inside a transaction."""
        units = self.filter(details__has_key="disk_state").select_for_update()
        # Keep write routing and the caller-owned transaction contract. The
        # UPDATE itself locks rows, so no SELECT FOR UPDATE needs to execute.
        if connections[units.db].get_autocommit():
            msg = "Disk-state cleanup requires a transaction."
            raise TransactionManagementError(msg)

        details = CombinedExpression(
            F("details"), "-", Value("disk_state"), output_field=models.JSONField()
        )
        units.update(
            details=CombinedExpression(
                details, "-", Value("disk_identity"), output_field=models.JSONField()
            )
        )


class OldUnit(TypedDict):
    tbx_terms: dict | None
    state: StringState
    source: str
    target: str
    context: str
    extra_flags: str
    explanation: str
    automatically_translated: bool


class UnitAttributesDict(TypedDict):
    tbx_terms: dict | None
    tbx_flags: dict | None
    location: str
    explanation: str
    source_explanation: str
    flags: Flags
    source: str
    target: str
    context: str
    note: str
    previous_source: str
    unit: TranslationUnit
    created: bool
    pos: int
    line_number: int | None
    id_hash: int
    automatically_translated: bool


class TranslationDeltaEntry(TypedDict):
    stats: TranslationStats
    base_stats_timestamp: StatItem
    delta: dict[str, int]


class Unit(models.Model, LoggerMixin):
    # Present on instances loaded with with_last_content_author().
    last_content_author_id: int | None
    translation = models.ForeignKey(
        "trans.Translation", on_delete=models.deletion.CASCADE, db_index=False
    )
    id_hash = models.BigIntegerField()
    location = models.TextField(default="", blank=True)
    context = models.TextField(default="", blank=True)
    note = models.TextField(default="", blank=True)
    flags = models.TextField(default="", blank=True)
    source = models.TextField()
    previous_source = models.TextField(default="", blank=True)
    target = models.TextField(default="", blank=True)
    state = models.IntegerField(default=STATE_EMPTY, choices=StringState.choices)
    # Stores string state ignoring Weblate originated read-only state
    original_state = models.IntegerField(
        default=STATE_EMPTY, choices=StringState.choices
    )
    details = models.JSONField(default=dict)

    position = models.IntegerField()

    line_number = models.IntegerField(null=True, blank=True)

    num_words = models.IntegerField(default=0)

    priority = models.IntegerField(default=100)

    timestamp = models.DateTimeField(auto_now_add=True)
    last_updated = models.DateTimeField(auto_now=True)

    extra_flags = models.TextField(
        verbose_name=gettext_lazy("Translation flags"),
        default="",
        help_text=gettext_lazy(
            "Additional comma-separated flags to influence Weblate behavior."
        ),
        validators=[validate_check_flags],
        blank=True,
    )
    explanation = models.TextField(
        verbose_name=gettext_lazy("Explanation"),
        default="",
        blank=True,
        help_text=gettext_lazy(
            "Additional explanation to clarify meaning or usage of the string."
        ),
    )
    variant = models.ForeignKey(
        "trans.Variant",
        on_delete=models.deletion.SET_NULL,
        blank=True,
        null=True,
        default=None,
    )
    labels = ManyToManyField("Label", verbose_name=gettext_lazy("Labels"), blank=True)
    automatically_translated = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name=gettext_lazy("Automatically translated"),
        help_text=gettext_lazy(
            "Indicates whether this string was translated automatically."
        ),
    )

    # The type annotation hides that field can be None because
    # save() updates it to non-None immediately.
    source_unit: Unit = models.ForeignKey(
        "trans.Unit", on_delete=models.deletion.CASCADE, blank=True, null=True
    )  # type: ignore[assignment]
    translation_parent: Unit | None = models.ForeignKey(
        "trans.Unit",
        on_delete=models.SET_NULL,
        related_name="translation_children",
        blank=True,
        null=True,
        editable=False,
    )  # type: ignore[assignment]

    objects = UnitQuerySet.as_manager()

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        unique_together = [("translation", "id_hash")]  # ruff: ignore[mutable-class-default]
        verbose_name = "string"
        verbose_name_plural = "strings"
        indexes = [  # ruff: ignore[mutable-class-default]
            models.Index(
                MD5(Lower("source")), "translation", name="trans_unit_source_md5"
            ),
            models.Index(
                MD5(Lower("target")), "translation", name="trans_unit_target_md5"
            ),
            models.Index(
                MD5(Lower("context")), "translation", name="trans_unit_context_md5"
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("source"), name="gin_trgm_ops"),
                models.F("translation"),
                name="unit_source_fulltext",
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("target"), name="gin_trgm_ops"),
                models.F("translation"),
                name="unit_target_fulltext",
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("context"), name="gin_trgm_ops"),
                models.F("translation"),
                name="unit_context_fulltext",
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("note"), name="gin_trgm_ops"),
                models.F("translation"),
                name="unit_note_fulltext",
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("location"), name="gin_trgm_ops"),
                models.F("translation"),
                name="unit_location_fulltext",
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("explanation"), name="gin_trgm_ops"),
                models.F("translation"),
                name="unit_explanation_fulltext",
            ),
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("source"), name="gin_trgm_ops"),
                condition=Q(state__gte=STATE_TRANSLATED) & ~Q(target=""),
                name="trans_unit_source_tm_idx",
            ),
        ]

    def __str__(self) -> str:
        source = self.get_source_plurals()[0]
        if self.translation.is_template:
            name = self.context
        elif self.context:
            name = f"[{self.context}] {source}"
        else:
            name = source
        return f"{self.pk}: {name}"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.is_batch_update = False
        self.source_updated = False
        self.check_cache: dict[str, Any] = {}
        self.trigger_update_variants = True
        self.fixups: list[str] = []
        # Data for machinery integration
        self.machinery: UnitMemoryResultDict = {}
        # PluralMapper integration
        self.plural_map: list[str] = []
        # Data for glossary integration
        self.glossary_terms: list[Unit] | None = None
        self.matched_sources: tuple[str, ...] | None = None
        self.glossary_notes: dict[str, list[str]] = {}
        self.glossary_sources: list[TermRecord] = []
        self.glossary_targets: list[TermRecord] = []
        self.glossary_positions: tuple[tuple[int, int], ...] = ()
        # Project backup integration
        self.import_data: dict[str, Any] = {}
        # Store original attributes for change tracking
        self.old_unit: OldUnit
        # Unit attributes used when parsing
        self.unit_attributes: UnitAttributesDict | None = None
        # To handle pending update for enforced checks
        self.pending_unit_change: PendingUnitChange | None = None
        self.updated_old_checks_names: set[str] | None = None
        # Avoid loading self-referencing source unit from the database
        # Skip this when deferred fields are present to avoid database access
        if (
            self.id
            and not self.get_deferred_fields()
            and self.source_unit_id == self.id
        ):
            self.source_unit = self
        if "state" in self.__dict__ and "source" in self.__dict__:
            # Avoid storing if .only() was used to fetch the query (eg. in stats)
            self.store_old_unit(self)

    @source_operation_method
    # pylint: disable-next=arguments-differ
    def save(  # type: ignore[override]
        self,
        *,
        same_content: bool = False,
        run_checks: bool = True,
        force_propagate_checks: bool = False,
        force_insert: bool = False,
        force_update: bool = False,
        only_save: bool = False,
        sync_terminology: bool = True,
        source_change_author: User | None = None,
        using=None,
        update_fields: list[str] | None = None,
    ) -> None:
        """
        Save the unit.

        Wrapper around save to run checks or update fulltext.
        """
        was_created = force_insert or self.pk is None
        previous_parent_values = None
        if not only_save:
            previous_parent_values = getattr(
                self,
                "_saved_parent_values",
                (
                    self.old_unit["target"],
                    self.old_unit["state"],
                    self.original_state,
                    None,
                ),
            )
        self._prepare_save(
            same_content=same_content,
            was_created=was_created,
            update_fields=update_fields,
        )

        # Actually save the unit
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        self._store_saved_parent_values()

        # Set source_unit for source units, this needs to be done after
        # having a primary key
        if self.is_source and not self.source_unit_id:
            self.source_unit = self
            # Avoid using save() for recursion
            Unit.objects.filter(pk=self.pk).update(source_unit=self)

        if only_save:
            return

        # Update checks if content or fuzzy flag has changed
        if run_checks:
            self.run_checks(force_propagate=force_propagate_checks)
        if self.is_source and not was_created:
            self.source_unit_save()

        # Update manual variants
        if (
            self.old_unit["extra_flags"] != self.extra_flags
            or self.context != self.old_unit["context"]
            or force_insert
        ):
            component = self.translation.component
            # Newly created units cannot have stale variant links; skip the
            # many-to-many lookup unless this unit can create variant links.
            if (
                not was_created
                or component.variant_regex
                or self.all_flags.has_value("variant")
            ):
                self.update_variants()

        # Update terminology
        if sync_terminology:
            self.sync_terminology()

        if was_created or (
            previous_parent_values is not None
            and self._saved_parent_values != previous_parent_values
        ):
            propagate_parent_change(
                self.translation, self.pk, source_change_author, created=was_created
            )

    def get_absolute_url(self) -> str:
        return f"{self.translation.get_translate_url()}?checksum={self.checksum}"

    def _prepare_save(
        self,
        *,
        same_content: bool,
        was_created: bool,
        update_fields: list[str] | None,
    ) -> None:
        """Prepare unit content for either an individual or reconciliation save."""
        if update_fields and "last_updated" not in update_fields:
            update_fields.append("last_updated")
        if (
            self.state >= STATE_TRANSLATED
            and self.state != STATE_READONLY
            and "translation_parent" in self.details
        ):
            self.accept_source_snapshot()
            if update_fields and "details" not in update_fields:
                update_fields.append("details")

        if was_created:
            self.resolve_translation_parent()

        # Workload follows the source shown to the translator.
        if not same_content or not self.num_words:
            self.num_words = self.effective_source_num_words
            if update_fields and "num_words" not in update_fields:
                update_fields.append("num_words")

    def _store_saved_parent_values(self) -> None:
        """Remember persisted parent inputs after save notifications finish."""
        self._saved_parent_values = (
            self.target,
            self.state,
            self.original_state,
            deepcopy(self.details.get("tbx_terms")),
        )

    @source_operation_method
    def delete(self, using=None, keep_parents=False):
        return super().delete(using=using, keep_parents=keep_parents)

    def accept_source_snapshot(self) -> None:
        """Clear an accepted invalidation without losing the reconciled source."""
        metadata = self.details["translation_parent"]
        if "missing" in metadata:
            return
        if "applied" in metadata and self.translation.has_custom_source:
            self.details["translation_parent"] = {"applied": metadata["applied"]}
        else:
            self.details.pop("translation_parent", None)

    prefetched_translation_parent: Unit | None
    prefetched_missing_sources: MissingSourceCache

    def resolve_translation_parent(self) -> None:
        """Link a newly created unit to its configured translation parent."""
        if (
            not self.is_source
            and self.translation.component.project.translation_parent_language_ids
        ):
            if "prefetched_translation_parent" in self.__dict__:
                self.translation_parent = self.prefetched_translation_parent
            else:
                parent_translation = self.translation.effective_source_translation
                if (
                    parent_translation is not None
                    and parent_translation.pk
                    != self.translation.component.source_translation.pk
                ):
                    self.translation_parent = parent_translation.unit_set.filter(
                        id_hash=self.id_hash
                    ).first()
            self.update_missing_source(
                getattr(self, "prefetched_missing_sources", None)
            )
            if self.translation.has_custom_source:
                self.details["translation_parent"]["applied"] = (
                    self.source_snapshot.as_dict()
                )
            if self.translation_parent_blocked:
                if not self.readonly:
                    self.original_state = self.state
                self.state = STATE_READONLY
                self.details["translation_parent"]["blocked"] = True

    def fill_new_unit_cache(self) -> None:
        """
        Populate object cache for new unit.

        This avoids fetching non-existing relations.
        """
        # Avoid fetching empty list of checks from the database
        self.__dict__["all_checks"] = []
        self.__dict__["_has_source_issue"] = False
        # Avoid fetching empty list of variants
        if not hasattr(self, "_prefetched_objects_cache"):
            self._prefetched_objects_cache = {}
        self._prefetched_objects_cache["defined_variants"] = Variant.objects.none()

    def get_url_path(self) -> tuple[str, ...]:
        return (*self.translation.get_url_path(), str(self.pk))

    def invalidate_checks_cache(self) -> None:
        self.check_cache = {}
        for key in ["propagated_units"]:
            if key in self.__dict__:
                del self.__dict__[key]

    def save_labels(self, labels: list[Label], user: User) -> None:
        """Save new labels for the unit."""
        old_labels = set(self.labels.all())

        self.labels.set(labels)

        new_labels = set(self.labels.all())

        for label in new_labels - old_labels:
            self.change_set.create(
                action=ActionEvents.LABEL_ADD,
                user=user,
                target=f"Added label {label.name}",
            )

        for label in old_labels - new_labels:
            self.change_set.create(
                action=ActionEvents.LABEL_REMOVE,
                user=user,
                target=f"Removed label {label.name}",
            )

    def store_old_unit(self, unit) -> None:
        self._saved_parent_values = (
            unit.target,
            unit.state,
            unit.__dict__.get("original_state", unit.state),
            deepcopy(unit.__dict__.get("details", {}).get("tbx_terms")),
        )
        self.old_unit = {
            "state": unit.state,
            "source": unit.source,
            "target": unit.target,
            "context": unit.context,
            "tbx_terms": deepcopy(unit.details.get("tbx_terms")),
            "extra_flags": unit.extra_flags,
            "explanation": unit.explanation,
            "automatically_translated": unit.automatically_translated,
        }

    @staticmethod
    def get_disk_state(
        *,
        target: str,
        state: int,
        explanation: str,
        automatically_translated: bool,
        tbx_terms: dict | None = None,
    ) -> dict[str, Any]:
        return {
            **({"tbx_terms": tbx_terms} if tbx_terms is not None else {}),
            "target": target,
            "state": state,
            "explanation": explanation,
            "automatically_translated": automatically_translated,
        }

    @property
    def file_state(self) -> int:
        """Stored state without dependency-only editor restrictions."""
        if self.state == STATE_READONLY and self.details.get(
            "translation_parent", {}
        ).get("blocked"):
            return self.original_state
        return self.state

    def store_disk_state(self, *, save: bool = True) -> None:
        """
        Store a snapshot of unit state before pending changes are created.

        Only stores the state if it doesn't already exist (first pending change).
        Set save=False to include the snapshot in a subsequent unit save.
        """
        if self.old_unit is None:
            msg = "`store_old_unit` should be called before saving disk state."
            raise ValueError(msg)
        if "disk_state" not in self.details:
            self.details["disk_state"] = self.get_disk_state(
                target=self.old_unit["target"],
                tbx_terms=self.old_unit.get("tbx_terms"),
                state=self.old_unit["state"],
                explanation=self.old_unit["explanation"],
                automatically_translated=self.old_unit["automatically_translated"],
            )
            if save:
                # Saving bookkeeping must not accept target/state changes still in memory.
                saved_parent_values = self._saved_parent_values
                self.save(same_content=True, only_save=True, update_fields=["details"])
                self._saved_parent_values = saved_parent_values

    def clear_disk_state(self) -> None:
        """
        Clear the disk_state snapshot from the details field.

        This should be called after all pending changes for this unit have been committed.
        """
        if "disk_state" in self.details:
            del self.details["disk_state"]
            self.details.pop("disk_identity", None)
            self.save(same_content=True, only_save=True, update_fields=["details"])

    def get_comparison_state(self) -> dict[str, Any]:
        """
        Get the fields that can differ in database and disk to compare against during check_sync.

        If disk_state exists, returns it. Otherwise, returns the current unit state.
        This allows comparing file contents against the state before pending changes.

        Returns:
            Dictionary containing unit state fields.

        """
        if "disk_state" in self.details:
            disk_state = self.details["disk_state"]
            # Compatibility code to handle disk_state without automatically_translated flag
            # TODO: remove this in future release
            if "automatically_translated" not in disk_state:
                disk_state["automatically_translated"] = self.automatically_translated
            return disk_state

        return {
            "target": self.target,
            "state": self.state,
            "explanation": self.explanation,
            "automatically_translated": self.automatically_translated,
        }

    @property
    def approved(self) -> bool:
        return self.state == STATE_APPROVED

    @property
    def translated(self) -> bool:
        return self.state >= STATE_TRANSLATED

    @property
    def readonly(self) -> bool:
        return self.state == STATE_READONLY

    @property
    def fuzzy(self) -> bool:
        return self.state in FUZZY_STATES

    @property
    def has_failing_check(self) -> bool:
        if "api_failing_checks" in self.__dict__:
            return bool(self.__dict__["api_failing_checks"])
        return bool(self.active_checks)

    @property
    def has_source_issue(self) -> bool:
        if "_has_source_issue" in self.__dict__:
            return self.__dict__["_has_source_issue"]
        return self.pk is not None and self.comment_set.open_source_issues().exists()

    @property
    def has_comment(self) -> bool:
        if "api_comments" in self.__dict__:
            return bool(self.__dict__["api_comments"])
        # Use bool here as unresolved_comments might be list
        # or a queryset (from prefetch)
        return bool(self.unresolved_comments)

    @property
    def failing_checks_count(self) -> int:
        if "api_failing_checks" in self.__dict__:
            return len(self.__dict__["api_failing_checks"])
        return len(self.active_checks)

    @property
    def unresolved_comments_count(self) -> int:
        if "api_comments" in self.__dict__:
            return len(self.__dict__["api_comments"])
        return len(self.unresolved_comments)

    @property
    def has_suggestion(self) -> bool:
        if "api_suggestions" in self.__dict__:
            return bool(self.__dict__["api_suggestions"])
        return bool(self.suggestions)

    def source_unit_save(self) -> None:
        # Run checks, update state and priority if flags changed
        # or running bulk edit
        if (
            self.old_unit["extra_flags"] != self.extra_flags
            or self.state != self.old_unit["state"]
        ):
            # We can not exclude current unit here as we need to trigger
            # the updates below
            for unit in self.unit_set.select_for_update().prefetch().prefetch_bulk():
                # Share component instance for locking and possible bulk updates
                unit.translation.component = self.translation.component
                unit.update_state()
                unit.update_priority()
                unit.run_checks()
            if not self.is_batch_update:
                self.translation.component.invalidate_cache()

    def sync_terminology(self) -> None:
        try:
            unit_flags = Flags(self.flags)
        except ParseException:
            unit_flags = None
        new_flags = Flags(self.extra_flags, unit_flags)

        if "terminology" in new_flags:
            self.translation.component.schedule_sync_terminology()

    def update_variants(self) -> None:
        variants = self.defined_variants.all()
        component = self.translation.component
        flags = self.all_flags
        new_variant = None
        remove = False

        if not flags.has_value("variant"):
            remove = bool(variants)
        else:
            new_variant = flags.get_value("variant")
            if any(variant.key != new_variant for variant in variants):
                remove = True

        # Delete stale variant
        if remove:
            for variant in variants:
                variant.defining_units.remove(self)
                if variant.defining_units.count() == 0:
                    variant.delete()
                else:
                    variant.unit_set.filter(id_hash=self.id_hash).update(variant=None)

        # Add new variant
        if new_variant:
            variant = Variant.objects.filter(
                key__md5=MD5(Value(new_variant))
            ).get_or_create(key=new_variant, component=component, variant_regex="")[0]
            variant.defining_units.add(self)

        # Update variant links
        has_variant_match = False
        if component.variant_regex:
            try:
                has_variant_match = bool(
                    regex_findall(component.variant_regex, self.context)
                )
            except TimeoutError:
                report_error(
                    "Component variant regex timed out", project=component.project
                )
                component.log_warning("variant regex timed out for %s", self.context)

        stale_regex_link = bool(
            self.variant_id
            and self.context != self.old_unit["context"]
            and Variant.objects.filter(
                pk=self.variant_id, variant_regex__gt=""
            ).exists()
        )
        if stale_regex_link:
            Unit.objects.filter(pk=self.pk).update(variant=None)
            self.variant = None

        if remove or new_variant or has_variant_match or stale_regex_link:
            if self.trigger_update_variants:
                component.update_variants()
            else:
                component.needs_variants_update = True

    def get_unit_state(
        self,
        unit,
        flags: Flags | str | None,
        string_changed: bool = False,
        disk_unit_state: StringState | None = None,
        include_weblate_readonly: bool = True,
    ) -> StringState:
        """Calculate translated and fuzzy status."""
        # Read-only from the file format is always considered for the unit state
        if unit.is_readonly():
            return STATE_READONLY

        # when checking for original_state, ignore Weblate originated readonly state
        if include_weblate_readonly:
            if self.translation_parent_blocked:
                return STATE_READONLY
            # Read-only from the source
            if (
                not self.is_source
                and self.source_unit.state < STATE_TRANSLATED
                and self.translation.component.intermediate
            ):
                return STATE_READONLY

            # Read-only from flags (flags=None indicates skipping this logic)
            if flags is not None and "read-only" in self.get_all_flags(flags):
                return STATE_READONLY

        # We need to keep approved/fuzzy state for formats which do not
        # support saving it
        is_existing_fuzzy_state = self.fuzzy or disk_unit_state in FUZZY_STATES
        if unit.is_fuzzy(is_existing_fuzzy_state and not string_changed):
            # Preserve specific fuzzy sub-state when possible
            if self.state in FUZZY_STATES:
                return self.state
            if disk_unit_state in FUZZY_STATES:
                return disk_unit_state
            return STATE_FUZZY

        if not unit.is_translated():
            return STATE_EMPTY

        is_existing_approved_state = self.approved or disk_unit_state == STATE_APPROVED
        if (
            unit.is_approved(is_existing_approved_state and not string_changed)
            and self.translation.enable_review
        ):
            return STATE_APPROVED

        return STATE_TRANSLATED

    def get_unit_automatically_translated(
        self,
        unit,
        string_changed: bool,
        state_changed: bool,
        disk_automatically_translated: bool | None = None,
    ) -> bool:
        if not unit.is_translated():
            return False

        is_existing_automatically_translated = (
            self.automatically_translated or disk_automatically_translated
        )

        return unit.is_automatically_translated(
            is_existing_automatically_translated
            and not string_changed
            and not state_changed
        )

    @staticmethod
    def check_valid(texts) -> None:
        for text in texts:
            if any(char in text for char in CONTROLCHARS):
                raise ValueError(
                    gettext("String contains control character: %s") % repr(text)
                )

    def update_source_unit(
        self,
        component,
        source,
        context,
        pos,
        note,
        location,
        flags: Flags,
        explanation,
        *,
        metadata_updates: dict[int, Unit] | None = None,
        tbx_terms: dict | None = None,
        tbx_flags: dict | None = None,
    ) -> None:
        source_terms = (
            {"source": tbx_terms["source"], "target": tbx_terms["source"]}
            if tbx_terms is not None
            else None
        )
        source_unit = component.get_source(
            self.id_hash,
            create={
                "source": source,
                "target": source,
                "context": context,
                "position": pos,
                "note": note,
                "location": location,
                "explanation": explanation,
                "flags": flags.format_for_storage(),
                "details": {"tbx_terms": deepcopy(source_terms), "tbx_flags": tbx_flags}
                if source_terms is not None
                else {},
            },
        )
        try:
            parsed_flags = Flags(source_unit.flags)
        except ParseException:
            parsed_flags = Flags()
        disk_state = source_unit.details.get("disk_state")
        disk_terms_changed = False
        if source_terms is not None and disk_state is not None:
            # Another language can refresh metadata while source edits are pending.
            if source == disk_state["target"]:
                from weblate.utils.terminology import reconcile_terms  # ruff: ignore[import-outside-top-level]

                disk_terms_changed = disk_state.get("tbx_terms") != source_terms
                disk_state["tbx_terms"] = deepcopy(source_terms)
                records = reconcile_terms(
                    source_terms["source"], split_plural(source_unit.source)
                )
                source_terms = {"source": records, "target": deepcopy(records)}
                source = source_unit.source
            if explanation == disk_state["explanation"]:
                explanation = source_unit.explanation
        same_source = source == source_unit.source
        same_terms = (
            source_unit.details.get("tbx_terms") == source_terms
            and same_source
            and not disk_terms_changed
            and source_unit.details.get("tbx_flags") == tbx_flags
        )
        same_flags = flags == parsed_flags
        same_explanation = explanation == source_unit.explanation
        if (
            not source_unit.source_updated
            and not source_unit.translation.filename
            and (
                not same_terms
                or pos != source_unit.position
                or location != source_unit.location
                or not same_flags
                or note != source_unit.note
                or explanation != source_unit.explanation
            )
        ):
            source_unit.source = source_unit.target = source
            if source_terms is None:
                source_unit.details.pop("tbx_terms", None)
                source_unit.details.pop("tbx_flags", None)
            else:
                source_unit.details["tbx_terms"] = source_terms
                source_unit.details["tbx_flags"] = tbx_flags
            source_unit.position = pos
            source_unit.source_updated = True
            source_unit.location = location
            source_unit.explanation = explanation
            source_unit.flags = flags.format_for_storage()
            source_unit.note = note
            if (
                same_flags
                and same_explanation
                and same_source
                and metadata_updates is not None
            ):
                metadata_updates[source_unit.pk] = source_unit
            else:
                source_unit.save(
                    update_fields=[
                        "source",
                        "target",
                        "details",
                        "position",
                        "location",
                        "explanation",
                        "flags",
                        "note",
                    ],
                    same_content=same_source,
                    run_checks=not same_source,
                    only_save=same_flags and same_source,
                )
                if source_terms is not None and not same_source:
                    # Unchanged sibling files will not be reparsed. Keep their
                    # searchable source and derived checks/counts in sync too.
                    siblings = source_unit.unit_set.exclude(
                        pk__in=[self.pk, source_unit.pk]
                    )
                    for sibling in siblings.prefetch().prefetch_bulk():
                        sibling.translation.component = component
                        sibling.source_unit = source_unit
                        sibling.source = source
                        sibling.save(update_fields=["source"], sync_terminology=False)
                        sibling.translation.invalidate_cache()
        self.source_unit = source_unit

    def store_unit_attributes(
        self,
        *,
        unit: TranslationUnit,
        pos: int,
        created: bool,
        id_hash: int,
    ) -> UnitAttributesDict:
        """Get unit attributes."""
        if self.unit_attributes is None:
            translation = self.translation
            component = translation.component
            try:
                self.unit_attributes = self.build_unit_attributes(
                    unit=unit,
                    pos=pos,
                    created=created,
                    id_hash=id_hash,
                    translation=translation,
                )
            except DjangoDatabaseError:
                raise
            except Exception as error:
                report_error("Unit update error", project=component.project)
                translation.component.handle_parse_error(error, translation)
        return self.unit_attributes

    def build_unit_attributes(
        self,
        *,
        unit: TranslationUnit,
        pos: int,
        created: bool,
        id_hash: int,
        translation: Translation,
    ) -> UnitAttributesDict:
        location = unit.locations
        if self.translation.component.file_format_cls.supports_explanation:
            explanation = unit.explanation
            source_explanation = unit.source_explanation
        else:
            explanation = self.explanation
            source_explanation = "" if created else self.source_unit.explanation
        flags = Flags(unit.flags)
        source = unit.source
        self.check_valid(split_plural(source))
        if not translation.is_template and translation.is_source:
            # Load target from source string for bilingual source translations
            target = source
        else:
            target = unit.target
            self.check_valid(split_plural(target))
        context = unit.context
        self.check_valid([context])
        return {
            "tbx_terms": getattr(unit, "tbx_terms", None),
            "tbx_flags": getattr(unit, "tbx_flags", None),
            "location": location,
            "explanation": explanation,
            "source_explanation": source_explanation,
            "flags": flags,
            "source": source,
            "target": target,
            "context": context,
            "note": unit.notes,
            "previous_source": unit.previous_source,
            "unit": unit,
            "created": created,
            "pos": pos,
            "id_hash": id_hash,
            "automatically_translated": unit.is_automatically_translated(),
            "line_number": unit.line_number,
        }

    def update_from_unit(  # ruff: ignore[complex-structure, too-many-locals, too-many-statements]
        self,
        *,
        user: User | None = None,
        author: User | None = None,
        metadata_updates: dict[int, Unit] | None = None,
    ) -> None:
        """Update Unit from ttkit unit."""
        translation = self.translation
        component = translation.component
        user = user or component.get_update_user(None)
        self.is_batch_update = True
        self.trigger_update_variants = False
        self.source_updated = True

        pending = False

        # Get unit attributes
        if self.unit_attributes is None:
            msg = "store_unit_attributes has to be called first"
            raise ValueError(msg)
        unit_attributes = self.unit_attributes
        tbx_terms = deepcopy(unit_attributes["tbx_terms"])
        location = unit_attributes["location"]
        explanation = unit_attributes["explanation"]
        source_explanation = unit_attributes["source_explanation"]
        flags = unit_attributes["flags"]
        source = unit_attributes["source"]
        target = unit_attributes["target"]
        context = unit_attributes["context"]
        note = unit_attributes["note"]
        source_change = previous_source = unit_attributes["previous_source"]
        unit = unit_attributes["unit"]
        created = unit_attributes["created"]
        pos = unit_attributes["pos"]
        line_number = unit_attributes["line_number"]
        automatically_translated = unit_attributes["automatically_translated"]

        # Should not be needed again
        self.unit_attributes = None

        # Ensure we track source string for bilingual, this can not use
        # Unit.is_source as that depends on source_unit attribute, which
        # we set here
        old_source_unit = self.source_unit
        if not translation.is_source:
            self.update_source_unit(
                component,
                source,
                context,
                pos,
                note,
                location,
                flags,
                source_explanation,
                metadata_updates=metadata_updates,
                tbx_terms=tbx_terms,
                tbx_flags=unit_attributes["tbx_flags"],
            )

        # Get comparison state (disk_state if exists, otherwise current state)
        comparison_state = self.get_comparison_state()

        # Has source/target changed
        same_source = source == self.source and context == self.context
        same_target = target == comparison_state["target"]
        string_changed = not same_source or not same_target
        # Calculate state
        state = self.get_unit_state(
            unit,
            flags,
            string_changed=string_changed,
            disk_unit_state=comparison_state["state"],
        )
        original_state = self.get_unit_state(unit, None, include_weblate_readonly=False)

        # Monolingual files handling (without target change)
        if (
            not created
            and state != STATE_READONLY
            and unit.template is not None
            and same_target
        ):
            if not same_source and state in {STATE_TRANSLATED, STATE_APPROVED}:
                if (
                    self.previous_source == source
                    and comparison_state["state"] in FUZZY_STATES
                ):
                    # Source change was reverted
                    source_change = self.source
                    previous_source = ""
                    state = STATE_TRANSLATED
                else:
                    # Store previous source and fuzzy flag for monolingual
                    if not previous_source:
                        source_change = previous_source = self.source
                        # Keep previous source if already set in case source
                        # changes multiple times
                        if self.previous_source:
                            previous_source = self.previous_source
                    state = STATE_NEEDS_REWRITING
                pending = True
            elif (
                comparison_state["state"] in FUZZY_STATES
                and state in FUZZY_STATES
                and not previous_source
            ):
                # Avoid losing previous source of fuzzy strings
                previous_source = self.previous_source

        # Update checks on fuzzy update or on content change
        same_state = state == comparison_state["state"] and flags == Flags(self.flags)

        automatically_translated = self.get_unit_automatically_translated(
            unit,
            string_changed=string_changed,
            state_changed=not same_state,
            disk_automatically_translated=comparison_state["automatically_translated"],
        )

        same_metadata = (
            tbx_terms
            == comparison_state.get("tbx_terms", self.details.get("tbx_terms"))
            and self.details.get("tbx_flags") == unit_attributes["tbx_flags"]
            and location == self.location
            and note == self.note
            and pos == self.position
            and line_number == self.line_number
            and automatically_translated == self.automatically_translated
            and not pending
        )
        same_data = (
            not created
            and same_source
            and same_target
            and same_state
            and flags == Flags(self.flags)
            and previous_source == self.previous_source
            and self.source_unit == old_source_unit
            and old_source_unit is not None
        )

        supports_explanation = component.file_format_cls.supports_explanation
        same_explanation = explanation == comparison_state["explanation"]
        if supports_explanation:
            same_data &= same_explanation
        else:
            same_metadata &= same_explanation

        # Conditionally check original state changes if it would be used. It is not
        # properly tracked in PendingUnitChange, so this would not work for units
        # with pending changes. But there shouldn't be any uncommitable pending changes
        # for read-only units.
        if STATE_READONLY in {state, self.state, comparison_state["state"]}:
            same_data &= original_state == self.original_state

        # Check if we actually need to change anything
        if same_data and same_metadata:
            return

        preserve_pending_target = (
            tbx_terms is not None
            and "disk_state" in self.details
            and not created
            and same_target
            and same_state
            and same_explanation
        )

        # Store imported terminology metadata without losing pending text edits.
        if tbx_terms is None:
            self.details.pop("tbx_terms", None)
            self.details.pop("tbx_flags", None)
        else:
            if (same_data or preserve_pending_target) and "disk_state" in self.details:
                from weblate.utils.terminology import reconcile_terms  # ruff: ignore[import-outside-top-level]

                self.details["disk_state"]["tbx_terms"] = deepcopy(tbx_terms)
                tbx_terms["target"] = reconcile_terms(
                    tbx_terms["target"], split_plural(self.target)
                )
            self.details["tbx_terms"] = tbx_terms
            self.details["tbx_flags"] = unit_attributes["tbx_flags"]
        # Store updated values
        self.original_state = original_state
        self.position = pos
        self.line_number = line_number
        self.location = location
        if (not same_data and not preserve_pending_target) or not supports_explanation:
            self.explanation = explanation
        self.flags = flags.format_for_storage()
        self.source = source
        if not same_data and not preserve_pending_target:
            self.target = target
            self.state = state
        self.context = context
        self.note = note
        self.previous_source = previous_source
        self.automatically_translated = automatically_translated
        self.update_priority(save=False)

        # Metadata update only, these do not trigger any actions in Weblate and
        # are display only
        if same_data and not same_metadata:
            if metadata_updates is not None:
                metadata_updates[self.pk] = self
            else:
                update_fields = [
                    "details",
                    "location",
                    "note",
                    "position",
                    "automatically_translated",
                    "line_number",
                ]
                if not supports_explanation:
                    update_fields.append("explanation")
                self.save(
                    same_content=True,
                    only_save=True,
                    update_fields=update_fields,
                )
            return

        # Sanitize number of plurals
        if self.is_plural and not component.file_format_cls.has_multiple_strings:
            self.target = join_plural(self.get_target_plurals())

        if created:
            unit_pre_create.send(sender=self.__class__, unit=self)

        if not created and not same_target:
            unit_post_sync.send(sender=self.__class__, unit=self, updated_attr="target")

        # Save into database
        self.save(
            force_insert=created,
            same_content=same_source and same_target,
            run_checks=not same_source or not same_target or not same_state,
            source_change_author=user or author,
        )
        if not preserve_pending_target:
            self.clear_disk_state()
        # Remove pending changes for existing units
        pending_author = author
        pending_user = user
        if not created and not preserve_pending_target:
            pending_changes = PendingUnitChange.objects.filter(unit=self)
            if pending and pending_author is None:
                # Keep attribution of the replaced change, for example the
                # source edit that flagged this unit.
                replaced = (
                    pending_changes.select_related("author")
                    .order_by("-timestamp")
                    .first()
                )
                if replaced is not None:
                    pending_author = replaced.author
                    if pending_user is None:
                        pending_user = replaced.get_actor()
            pending_changes.delete()

        if pending:
            PendingUnitChange.store_unit_change(
                unit=self, author=pending_author, user=pending_user
            )
        # Track updated sources for source checks
        if translation.is_template:
            component.updated_sources.add(self.id)
        # Indicate source string change
        if not same_source and source_change:
            translation.update_changes.append(
                self.generate_change(
                    user,
                    author,
                    ActionEvents.SOURCE_CHANGE,
                    check_new=False,
                    old=source_change,
                    target=self.source,
                    save=False,
                )
            )
        # Track VCS change
        if not same_data:
            translation.update_changes.append(
                self.generate_change(
                    user,
                    author,
                    change_action=translation.create_unit_change_action
                    if created
                    else translation.update_unit_change_action,
                    check_new=False,
                    save=False,
                )
            )

        # Update translation memory if needed
        if created or not same_source or not same_target:
            self.update_translation_memory(needs_user_check=False)

    def update_state(self) -> None:
        """
        Update state based on flags.

        Mark read-only strings:

        * Flagged with 'read-only'
        * Where source string is untranslated
        """
        if (
            self.translation_parent_blocked
            or "read-only" in self.all_flags
            or (
                not self.is_source
                and self.source_unit.state < STATE_TRANSLATED
                and self.translation.component.intermediate
            )
        ):
            if not self.readonly:
                self.original_state = self.state
                self.state = STATE_READONLY
                self.save(
                    same_content=True,
                    run_checks=False,
                    update_fields=["state", "original_state"],
                )
        elif self.readonly and self.state != self.original_state:
            self.state = self.original_state
            self.save(same_content=True, run_checks=False, update_fields=["state"])

    def update_priority(self, save: bool = True) -> None:
        if self.all_flags.has_value("priority"):
            priority = self.all_flags.get_value("priority")
        else:
            priority = 100
        if self.priority != priority:
            self.priority = priority
            if save:
                self.save(
                    same_content=True, run_checks=False, update_fields=["priority"]
                )

    @property
    def tbx_terms(self) -> dict:
        """Imported metadata aligned with the current alternatives."""
        if "tbx_terms" not in self.details:
            return {}
        from weblate.utils.terminology import term_records  # ruff: ignore[import-outside-top-level]

        source_unit = self.source_unit or self
        return {
            "source": term_records(source_unit, source=True),
            "target": term_records(self),
        }

    @cached_property
    def is_plural(self) -> bool:
        """Check whether message is plural."""
        return is_plural(self.source) or is_plural(self.target)

    @property
    def is_multivalue(self) -> bool:
        """Whether the current string contains independent alternatives."""
        return self.has_multiple_values(
            self.get_effective_source_plurals(), self.get_target_plurals()
        )

    def has_multiple_values(self, sources: list[str], targets: list[str]) -> bool:
        """Check actual or proposed values for independent alternatives."""
        return self.translation.component.is_multivalue and (
            len(sources) > 1 or len(targets) > 1
        )

    @cached_property
    def is_source(self) -> bool:
        return self.source_unit_id is None or self.source_unit_id == self.id

    def get_source_plurals(self) -> list[str]:
        """Return source plurals in array."""
        return split_plural(self.source)

    @property
    def source_snapshot(self) -> SourceSnapshot:
        return self.missing_source_snapshot or SourceSnapshot.from_unit(self)

    @property
    def effective_source_unit(self) -> Unit | None:
        if self.missing_source_snapshot is not None:
            return None
        return self.translation_parent or self.source_unit or self

    @property
    def missing_source_snapshot(self) -> SourceSnapshot | None:
        missing = self.details.get("translation_parent", {}).get("missing")
        return SourceSnapshot.from_dict(missing) if missing is not None else None

    def update_missing_source(
        self, snapshots: MissingSourceCache | None = None
    ) -> None:
        """Record an unavailable configured source without falling back to file text."""
        if snapshots is not None:
            self.prefetched_missing_sources = snapshots
        metadata = self.details.setdefault("translation_parent", {})
        language_id = self.translation.custom_source_language_id
        if language_id is None or self.translation_parent is not None:
            metadata.pop("missing", None)
            return
        from weblate.lang.models import Language  # ruff: ignore[import-outside-top-level]

        if snapshots is not None and language_id in snapshots:
            metadata["missing"] = snapshots[language_id][0].as_dict()
            return
        language = Language.objects.get(pk=language_id)
        parent_translation = self.translation.effective_source_translation
        plural = (
            parent_translation.plural
            if parent_translation is not None
            else language.plural
        )
        snapshot = SourceSnapshot(
            "",
            language.pk,
            language.code,
            language.name,
            language.direction,
            plural.pk,
            plural.number,
            plural.formula,
            plural.type,
        )
        metadata["missing"] = snapshot.as_dict()
        if snapshots is not None:
            snapshots[language_id] = (snapshot, language)

    @property
    def effective_source(self) -> str:
        if self.details.get("translation_parent", {}).get("missing") is not None:
            return ""
        parent = self.translation_parent
        return parent.target if parent is not None else self.source

    @property
    def effective_source_num_words(self) -> int:
        source = self.effective_source
        return count_words(source, self.effective_source_language) if source else 0

    @property
    def effective_source_language(self) -> Language:
        if missing := self.missing_source_snapshot:
            if cached := getattr(self, "prefetched_missing_sources", {}).get(
                missing.language_id
            ):
                return cached[1]
            from weblate.lang.models import (  # ruff: ignore[import-outside-top-level]
                Language,
            )

            return Language.objects.get(pk=missing.language_id)
        parent = self.translation_parent
        if parent is not None:
            return parent.translation.language
        return self.translation.component.source_language

    @property
    def effective_source_plural(self) -> Plural:
        if missing := self.missing_source_snapshot:
            return missing.plural
        parent = self.translation_parent
        if parent is not None:
            return parent.translation.plural
        return (self.source_unit or self).translation.plural

    def get_effective_source_plurals(self) -> list[str]:
        return split_plural(self.effective_source)

    @property
    def effective_source_string(self) -> str:
        """Effective singular, with a fallback for unused singular forms."""
        plurals = self.get_effective_source_plurals()
        singular = plurals[0]
        if len(plurals) == 1 or not is_unused_string(singular):
            return singular
        return plurals[1]

    @property
    def effective_previous_source(self) -> str:
        metadata = self.details.get("translation_parent", {})
        if (previous := metadata.get("previous")) is not None:
            return previous["text"]
        if self.translation_parent_id is not None or "missing" in metadata:
            return ""
        return self.previous_source

    def get_effective_previous_source_plurals(self) -> list[str]:
        return split_plural(self.effective_previous_source)

    @property
    def translation_parent_blocked(self) -> bool:
        if self.details.get("translation_parent", {}).get("missing") is not None:
            return True
        parent = self.translation_parent
        if parent is None:
            return False
        state = (
            parent.original_state if parent.state == STATE_READONLY else parent.state
        )
        return (
            not any(parent.get_target_plurals())
            or state < STATE_TRANSLATED
            or bool(parent.details.get("translation_parent", {}).get("blocked"))
            or (
                bool(parent.translation.component.intermediate)
                and parent.source_unit.state < STATE_TRANSLATED
            )
        )

    @cached_property
    def source_string(self) -> str:
        """
        Return a single source string.

        In most cases it's singular with exception of unused singulars
        generated by some frameworks.
        """
        plurals = self.get_source_plurals()
        singular = plurals[0]
        if len(plurals) == 1 or not is_unused_string(singular):
            return singular
        return plurals[1]

    def adjust_plurals(
        self, values: list[str], plurals: int | None = None
    ) -> list[str]:
        if not self.is_plural:
            plurals = 1
        elif plurals is None:
            plurals = self.translation.plural.number

        # Check if we have expected number of them
        if len(values) == plurals:
            return values

        # Pad with empty translations
        while len(values) < plurals:
            values.append("")

        # Delete extra plurals
        while len(values) > plurals:
            del values[-1]

        return values

    def get_target_plurals(self, plurals: int | None = None) -> list[str]:
        """Return target plurals in array."""
        # Split plurals
        ret = split_plural(self.target)

        if not self.translation.component.is_multivalue:
            ret = self.adjust_plurals(ret, plurals=plurals)

        return ret

    @staticmethod
    def can_propagate_text(
        unit: Unit,
        target_plurals: list[str],
        submitted_target: list[str] | None,
        user: User | None,
        request: AuthenticatedHttpRequest | None,
        warnings: list[str],
    ) -> bool:
        """
        Check that propagated text fits the limit of the target string.

        Components can have different limits, for example by the max-length flag.
        The submitted text before autofixes is accepted as well, matching the
        validation of a direct edit, where autofixes can extend the text.
        """
        current = unit.get_target_plurals()
        if not is_translation_text_change_too_long(unit, target_plurals, current):
            return True
        if (
            submitted_target is not None
            and not is_translation_text_change_too_long(unit, submitted_target, current)
            and not is_autofixed_text_too_long(unit, target_plurals, submitted_target)
        ):
            return True
        component = unit.translation.component
        if request and user is not None and user.can_access_component(component):
            warnings.append(
                gettext("String could not be propagated to %(component)s: %(reason)s")
                % {
                    "component": component,
                    "reason": gettext("Translation text too long!"),
                },
            )
        return False

    def show_propagation_warnings(
        self, request: AuthenticatedHttpRequest | None, warnings: list[str]
    ) -> None:
        if not warnings:
            return
        if self.is_batch_update:
            # Summarized once for the whole batch, see merge_translations
            self.translation.batch_propagation_failures += 1
        elif len(warnings) > 10:
            messages.warning(
                request,
                ngettext(
                    "String could not be propagated to %d component.",
                    "String could not be propagated to %d components.",
                    len(warnings),
                )
                % len(warnings),
            )
        else:
            for warning in warnings:
                messages.warning(request, warning)

    @source_operation_method
    def propagate(
        self,
        user: User | None,
        change_action=None,
        author=None,
        request=None,
        *,
        exclude_ids: Collection[int] = (),
        explicit_approval: bool = False,
        submitted_target: list[str] | None = None,
    ) -> bool:
        """
        Propagate current translation to all others.

        The submitted_target is the translation before autofixes, if available.
        """
        warnings: list[str] = []

        with start_span(op="unit.propagate", name=f"{self.pk}"):
            to_update: list[Unit] = []
            target_plurals = split_plural(self.target)
            units = self.propagated_units
            if self.state != STATE_APPROVED:
                units = units.exclude(target=self.target, state=self.state)
            for unit in units.select_for_update():
                # Bulk selections apply each target's own edit. Propagating into
                # another selected target would change its replacement input.
                if unit.pk in exclude_ids:
                    continue
                if user is not None and not (
                    denied := user.has_perm("unit.edit", unit)
                ):
                    component = unit.translation.component
                    if (
                        request
                        and isinstance(denied, PermissionResult)
                        and user.can_access_component(component)
                    ):
                        warnings.append(
                            gettext(
                                "String could not be propagated to %(component)s: %(reason)s"
                            )
                            % {"component": component, "reason": denied.reason},
                        )
                    continue

                state = self.state
                if state == STATE_APPROVED and (
                    not unit.translation.enable_review
                    or user is None
                    or not user.has_perm("unit.review", unit)
                ):
                    state = STATE_TRANSLATED
                if unit.target == self.target and unit.state == state:
                    continue
                if not self.can_propagate_text(
                    unit, target_plurals, submitted_target, user, request, warnings
                ):
                    continue

                # Update unit attributes for the current instance, the database is bulk updated later
                unit.store_old_unit(unit)
                unit.target = self.target
                unit.state = unit.original_state = state
                unit.last_updated = self.last_updated

                PendingUnitChange.store_unit_change(
                    unit=unit,
                    author=author,
                    user=user,
                )

                to_update.append(unit)

                unit.update_translation_memory(user)

            self.show_propagation_warnings(request, warnings)
            if not to_update:
                return False

            # Bulk update units
            Unit.objects.bulk_update(
                to_update, ["target", "state", "original_state", "last_updated"]
            )

            from weblate.checks.tasks import schedule_propagated_checks  # ruff: ignore[import-outside-top-level]

            propagated_checks = {
                name for name, check in CHECKS.items() if check.propagates
            }
            for unit in to_update:
                schedule_propagated_checks(unit, propagated_checks, refresh_unit=True)

            # Postprocess changes and generate change objects
            changes = [
                unit.post_save(
                    user,
                    author or user,
                    change_action=ActionEvents.PROPAGATED_EDIT,
                    change_details={"explicit_approval": True}
                    if explicit_approval and unit.approved
                    else None,
                    check_new=False,
                    save=False,
                )
                for unit in to_update
            ]

            for unit in to_update:
                propagate_parent_change(unit.translation, unit.pk, author or user)

            # Bulk create changes
            Change.objects.bulk_create(changes)

            # Update user stats
            if user is not None:
                user.profile.increase_count("translated", len(to_update))

            return True

    def save_backend(
        self,
        user: User | None,
        propagate: bool = True,
        change_action=None,
        author: User | None = None,
        run_checks: bool = True,
        request=None,
        change_details: dict[str, Any] | None = None,
        propagation_exclude_ids: Collection[int] = (),
        *,
        submitted_target: list[str] | None = None,
    ) -> bool:
        """
        Store unit to backend.

        Optional user parameters defines authorship of a change.

        This should be always called in a transaction with updated unit
        locked for update.
        """
        verify_in_transaction()
        # For case when authorship specified, use user
        author = author or user

        # Propagate to other projects
        # This has to be done before changing source for template
        was_propagated = False
        if propagate:
            was_propagated = self.propagate(
                user,
                change_action,
                author=author,
                request=request,
                exclude_ids=propagation_exclude_ids,
                explicit_approval=change_details is not None
                and change_details.get("explicit_approval") is True,
                submitted_target=submitted_target,
            )

        # Return if there was no change
        # We have to explicitly check for fuzzy flag change on monolingual
        # files, where we handle it ourselves without storing to backend
        if (
            self.old_unit["state"] == self.state
            and self.old_unit["target"] == self.target
            and self.old_unit["explanation"] == self.explanation
            and self.old_unit["automatically_translated"]
            == self.automatically_translated
            and not was_propagated
        ):
            return False

        update_fields = [
            "target",
            "state",
            "original_state",
            "explanation",
            "automatically_translated",
        ]
        if "tbx_terms" in self.details:
            update_fields.append("details")
        if self.is_source and not self.translation.component.intermediate:
            self.source = self.target
            update_fields.extend(["source"])

        # Unit is pending for write
        self.pending_unit_change = PendingUnitChange.store_unit_change(
            unit=self,
            author=author,
            user=user or author,
            save=not self.is_batch_update,
        )
        if self.is_batch_update:
            self.translation.pending_unit_changes.append(self.pending_unit_change)

        # Update translated flag (not fuzzy and at least one translation)
        translation = any(self.get_target_plurals())
        if self.state >= STATE_TRANSLATED and not translation:
            self.state = STATE_EMPTY
        elif self.state == STATE_EMPTY and translation:
            self.state = STATE_TRANSLATED
        self.original_state = self.state

        # Save updated unit to database, skip running checks
        self.save(
            update_fields=update_fields,
            run_checks=run_checks,
            force_propagate_checks=was_propagated,
            source_change_author=user or author,
        )

        # Generate change and process it
        change = self.post_save(
            user or author,
            author,
            change_action,
            save=not self.is_batch_update,
            change_details=change_details,
        )
        if self.is_batch_update:
            self.translation.update_changes.append(change)

        # Update related source strings if working on a template
        if self.translation.is_template and self.old_unit["target"] != self.target:
            self.update_source_units(self.old_unit["target"], user or author, author)

        return True

    def post_save(
        self,
        user: User | None,
        author: User | None,
        change_action: int | None,
        *,
        save: bool = True,
        check_new: bool = True,
        change_details: dict[str, Any] | None = None,
    ) -> Change:
        # Generate Change object for this change
        change = self.generate_change(
            user or author,
            author,
            change_action,
            save=save,
            check_new=check_new,
            change_details=change_details,
        )

        if change.action not in {
            ActionEvents.UPLOAD,
            ActionEvents.AUTO,
            ActionEvents.BULK_EDIT,
        }:
            old_translated = self.translation.stats.translated
            # Update translation stats
            self.translation.invalidate_cache()

            # Postpone completed translation detection for translated strings
            if self.state >= STATE_TRANSLATED:
                transaction.on_commit(
                    partial(
                        self.translation.detect_completed_translation,
                        change,
                        old_translated,
                        user=user or author,
                    )
                )

            # Update user stats
            if save and change.author and not change.author.is_anonymous:
                change.author.profile.increase_count("translated")
        return change

    @source_operation_method
    def update_source_units(
        self, previous_source: str, user: User | None, author: User | None
    ) -> None:
        """
        Update source for units within same component.

        This is needed when editing template translation for monolingual formats.
        """
        user = user or self.translation.component.get_update_user(None)
        with start_span(op="unit.update_source_units", name=f"{self.pk}"):
            changes = []
            translation_parent_stats = {}
            delta_failed = False
            translation_delta_data: dict[int, TranslationDeltaEntry] = {}

            # Find relevant units and lock them, each one is fully saved below
            # and a concurrent change would otherwise be overwritten by stale data
            units = (
                self.unit_set.exclude(id=self.id)
                .order_by("pk")
                .select_for_update()
                .prefetch()
                .prefetch_bulk()
            )
            for unit in units:
                if not self.update_unit_from_source_change(
                    unit,
                    previous_source,
                    author,
                    translation_delta_data,
                    user=user,
                ):
                    delta_failed = True
                # Generate change
                changes.append(
                    unit.generate_change(
                        user,
                        author,
                        ActionEvents.SOURCE_CHANGE,
                        check_new=False,
                        old=previous_source,
                        target=self.target,
                        save=False,
                    )
                )
                for stat in unit.translation.stats.get_update_objects(full=False):
                    translation_parent_stats[stat.cache_key] = stat
            if self.translation.component.project.translation_parent_language_ids:
                from weblate.trans.models.source import (  # ruff: ignore[import-outside-top-level]
                    DependencyWork,
                    request_reconciliation,
                )

                request_reconciliation(
                    self.translation.component,
                    DependencyWork(
                        children={unit.pk for unit in units}, author=author, actor=user
                    ),
                )
                delta_failed = True
            if changes:
                # Bulk create changes
                Change.objects.bulk_create(changes)
                if delta_failed:
                    self.translation.component.invalidate_cache()
                    return

                def update_source_stats_on_commit() -> None:
                    for data in translation_delta_data.values():
                        stats = data["stats"]
                        if not stats.apply_source_delta(
                            data["base_stats_timestamp"], data["delta"]
                        ):
                            stats.update_stats(update_parents=False)
                    for stat in translation_parent_stats.values():
                        stat.update_stats()
                    self.translation.component.stats.update_stats()
                    self.translation.component.stats.update_parents()

                transaction.on_commit(update_source_stats_on_commit)

    def update_source_unit_state(
        self,
        unit,
        previous_source: str,
        author: User | None,
        *,
        user: User | None = None,
    ) -> None:
        # Update source and number of words
        unit.source = self.target
        unit.num_words = unit.effective_source_num_words
        # Find reverted units
        if (
            unit.state in FUZZY_STATES
            and unit.previous_source == self.target
            and unit.target
        ):
            # Unset fuzzy on reverted
            unit.original_state = unit.state = STATE_TRANSLATED
            PendingUnitChange.store_unit_change(unit=unit, author=author, user=user)
            unit.previous_source = ""
            return
        if (
            unit.original_state in FUZZY_STATES
            and unit.previous_source == self.target
            and unit.target
        ):
            # Unset fuzzy on reverted
            unit.original_state = STATE_TRANSLATED
            unit.previous_source = ""
            return
        if unit.state >= STATE_TRANSLATED and unit.target:
            # Set fuzzy on changed
            unit.original_state = STATE_NEEDS_REWRITING
            if unit.state < STATE_READONLY:
                unit.state = STATE_NEEDS_REWRITING
                PendingUnitChange.store_unit_change(unit=unit, author=author, user=user)
            unit.previous_source = previous_source

    def update_unit_from_source_change(
        self,
        unit,
        previous_source: str,
        author: User | None,
        translation_delta_data: dict[int, TranslationDeltaEntry],
        *,
        user: User | None = None,
    ) -> bool:
        stats = unit.translation.stats
        old_stats_snapshot = (
            stats.capture_unit_snapshot(unit) if stats.can_apply_delta() else None
        )

        self.update_source_unit_state(unit, previous_source, author, user=user)
        with unit.translation.suppress_cache_invalidation():
            unit.save()

        if unit.translation.consume_full_stats_rebuild_requirement():
            return False
        if old_stats_snapshot is None:
            return False

        new_stats_snapshot = stats.capture_unit_snapshot(unit)
        entry = translation_delta_data.setdefault(
            unit.translation_id,
            {
                "stats": stats,
                "base_stats_timestamp": stats.stats_timestamp,
                "delta": {},
            },
        )
        old_bucket = stats.snapshot_to_bucket(old_stats_snapshot)
        new_bucket = stats.snapshot_to_bucket(new_stats_snapshot)
        for key in stats.UNIT_DELTA_KEYS:
            delta = new_bucket.get(key, 0) - old_bucket.get(key, 0)
            if delta:
                entry["delta"][key] = entry["delta"].get(key, 0) + delta
        return True

    def generate_change(
        self,
        user: User | None,
        author: User | None,
        change_action: int | None,
        *,
        check_new: bool = True,
        save: bool = True,
        old: str | None = None,
        target: str | None = None,
        change_details: dict[str, Any] | None = None,
    ) -> Change:
        """Create Change entry for saving unit."""
        # Notify about new contributor
        if (
            check_new
            and not self.is_batch_update
            and user is not None
            and not user.is_bot
            and not self.translation.change_set.filter(user=user).exists()
        ):
            self.change_set.create(
                unit=self,
                action=ActionEvents.NEW_CONTRIBUTOR,
                user=user,
                author=author,
            )

        # Action type to store
        if change_action is not None:
            action = change_action
        elif self.state in FUZZY_STATES:
            action = ActionEvents.MARKED_EDIT
        elif self.old_unit["state"] >= STATE_FUZZY:
            if self.state == STATE_APPROVED:
                action = ActionEvents.APPROVE
            else:
                action = ActionEvents.CHANGE
        elif self.state == STATE_APPROVED:
            action = ActionEvents.APPROVE
        else:
            action = ActionEvents.NEW

        # Create change object
        details = {
            "state": self.state,
            "old_state": self.old_unit["state"],
            "source": self.source,
            "context": self.context,
        }
        if (
            self.translation_parent_id or self.missing_source_snapshot
        ) and action != ActionEvents.SOURCE_CHANGE:
            snapshot = self.source_snapshot
            details.update(
                source_snapshot=snapshot.as_dict(),
                source=snapshot.text,
            )
        if change_details:
            details.update(change_details)

        change = Change(
            unit=self,
            action=action,
            user=user,
            author=author,
            target=self.target if target is None else target,
            old=self.old_unit["target"] if old is None else old,
            details=details,
        )
        if save:
            change.save(force_insert=True)
        return change

    @cached_property
    def suggestions(self) -> models.QuerySet[Suggestion]:
        """Return all suggestions for this unit."""
        return self.suggestion_set.order()

    @cached_property
    def all_checks(self) -> models.QuerySet[Check]:
        result = self.check_set.order()
        # Force fetching
        list(result)
        return result

    def clear_checks_cache(self) -> None:
        self.__dict__.pop("_has_source_issue", None)
        if "all_checks" in self.__dict__:
            del self.__dict__["all_checks"]
        if "_all_checks_names_cache" in self.__dict__:
            del self.__dict__["_all_checks_names_cache"]
        if "_replace_highlighted_cache" in self.__dict__:
            del self.__dict__["_replace_highlighted_cache"]

    def _all_checks_names(self) -> frozenset[str]:
        try:
            return self.__dict__["_all_checks_names_cache"]
        except KeyError:
            if "all_checks" not in self.__dict__:
                result = frozenset(self.check_set.values_list("name", flat=True))
            else:
                result = frozenset(check.name for check in self.all_checks)
            self.__dict__["_all_checks_names_cache"] = result
            return result

    @property
    def all_checks_names(self) -> set[str]:
        return set(self._all_checks_names())

    def state_with_enforced_checks(
        self, state: int, enforced_checks: Collection[str]
    ) -> int:
        """Resolve a proposed state against the unit's recorded checks."""
        if (
            state >= STATE_TRANSLATED
            and enforced_checks
            and not self._all_checks_names().isdisjoint(enforced_checks)
        ):
            if (
                self.is_source
                and "source_issue" in enforced_checks
                and self.has_check("source_issue")
            ):
                return STATE_NEEDS_CHECKING
            return STATE_NEEDS_REWRITING
        return state

    def has_check(self, name: str) -> bool:
        return name in self._all_checks_names()

    @property
    def dismissed_checks(self) -> list[Check]:
        return [check for check in self.all_checks if check.dismissed]

    @property
    def active_checks(self) -> list[Check]:
        """Active (not ignored) checks for this unit."""
        return [check for check in self.all_checks if not check.dismissed]

    @cached_property
    def all_comments(self) -> models.QuerySet[Comment]:
        """Return list of target comments."""
        if self.is_source:
            comments = Comment.objects.filter(unit__source_unit=self)
        else:
            comments = self.comment_set.all() | self.source_unit.comment_set.all()
            if self.translation_parent_id is not None:
                comments |= Comment.objects.filter(unit_id=self.translation_parent_id)
        return (
            comments.prefetch()
            .prefetch_related(
                "unit__translation__language",
                "unit__translation__component__project",
            )
            .order()
        )

    @cached_property
    def unresolved_comments(self) -> list[Comment]:
        return [
            comment
            for comment in self.all_comments
            if not comment.resolved and comment.unit_id == self.id
        ]

    def get_label_count(self) -> int:
        if "labels" in self._prefetched_objects_cache:
            return len(self._prefetched_objects_cache["labels"])
        return self.labels.count()

    def run_checks(
        self, *, force_propagate: bool = False, skip_propagate: bool = False
    ) -> None:
        """Update checks under the current component access boundary."""
        if self.is_source or not (CHECKS.get("inconsistent") or CHECKS.get("reused")):
            self._run_checks_unlocked(
                force_propagate=force_propagate, skip_propagate=skip_propagate
            )
            return

        from weblate.checks.locks import (  # ruff: ignore[import-outside-top-level]
            check_project_read_lock,
        )

        with check_project_read_lock(self.translation.component) as changed:
            if changed:
                self.clear_checks_cache()
                self.invalidate_checks_cache()
            self._run_checks_unlocked(
                force_propagate=force_propagate, skip_propagate=skip_propagate
            )

    def _run_checks_unlocked(  # ruff: ignore[complex-structure]
        self, *, force_propagate: bool = False, skip_propagate: bool = False
    ) -> None:
        """Update checks for this unit."""
        existing_checks = self.all_checks_names
        self.updated_old_checks_names = set(existing_checks)
        old_checks = set(existing_checks)
        create = []

        component = self.translation.component

        if component.is_glossary:
            checks = CHECKS.glossary
            target_checks = True
        elif self.is_source:
            checks = CHECKS.source
            target_checks = False
        elif self.readonly:
            checks = {
                name: check
                for name, check in CHECKS.target.items()
                if not check.ignore_readonly
            }
            target_checks = True
        elif self.state:
            checks = CHECKS.target
            target_checks = True
        else:
            # Most target checks ignore untranslated units in check_target().
            # Keep checks that opt into untranslated handling so stale checks are
            # removed and existing untranslated behavior is preserved.
            checks = CHECKS.target_untranslated
            target_checks = True

        # Initial propagation setup
        propagation: set[str] = set()
        if force_propagate:
            propagation.update(
                name for name, check in CHECKS.items() if check.propagates == "source"
            )
        if not skip_propagate and not component.batch_checks:
            for name, check in CHECKS.items():
                if check.propagates and any(
                    self.old_unit.get(field, getattr(self, field))
                    != getattr(self, field)
                    for field in ("source", "context", "target", "state")
                ):
                    propagation.add(name)

        # Run all checks
        if checks:
            src = (
                self.get_effective_source_plurals()
                if target_checks
                else self.get_source_plurals()
            )
            if target_checks:
                tgt = self.get_target_plurals()
                # Target checks mostly use the base skip logic; compute flags once.
                all_flags = self.all_flags
                for check, check_obj in checks.items():
                    # Does the check fire?
                    if check_obj.check_target_with_flags(src, tgt, self, all_flags):
                        if check in old_checks:
                            # We already have this check
                            old_checks.remove(check)
                            # Propagation is handled later in this method
                        else:
                            # Create new check
                            create.append(Check(unit=self, dismissed=False, name=check))
                            if check_obj.propagates and not skip_propagate:
                                propagation.add(check)
            else:
                # Source checks mostly use the base skip logic; compute flags once.
                all_flags = self.all_flags
                for check, check_obj in checks.items():
                    # Does the check fire?
                    if check_obj.check_source_with_flags(src, self, all_flags):
                        if check in old_checks:
                            # We already have this check
                            old_checks.remove(check)
                            # Propagation is handled later in this method
                        else:
                            # Create new check
                            create.append(Check(unit=self, dismissed=False, name=check))
                            if check_obj.propagates and not skip_propagate:
                                propagation.add(check)

        if create:
            Check.objects.bulk_create(create, batch_size=500, ignore_conflicts=True)

        # Delete no longer failing checks
        if old_checks:
            Check.objects.filter(unit=self, name__in=old_checks).delete()
            if not skip_propagate:
                propagation.update(
                    name
                    for name in old_checks
                    if (removed_check := CHECKS.get(name)) is not None
                    and removed_check.propagates
                )

        if propagation and not skip_propagate:
            from weblate.checks.tasks import schedule_propagated_checks  # ruff: ignore[import-outside-top-level]

            schedule_propagated_checks(self, propagation)

        # Trigger source checks on target check update (multiple failing checks)
        if (create or old_checks) and not self.is_source:
            if self.is_batch_update:
                # Reuse component object for improved performance
                self.source_unit.translation.component = self.translation.component
                self.translation.component.updated_sources.add(self.source_unit.id)
            else:
                self.source_unit.run_checks(skip_propagate=skip_propagate)

        current_checks = (existing_checks - old_checks) | {
            check.name for check in create
        }

        # This is always preset as it is used in top of this method
        self.clear_checks_cache()
        self.__dict__["_all_checks_names_cache"] = frozenset(current_checks)

        if not self.is_batch_update and (create or old_checks):
            self.translation.invalidate_cache()

    def nearby(self, count: int) -> models.QuerySet[Unit]:
        """Return list of nearby messages based on location."""
        with start_span(op="unit.nearby", name=f"{self.pk}"):
            if self.line_number is not None:
                qs = self.translation.unit_set.exclude(line_number=None)
                before = list(
                    qs.filter(
                        Q(line_number__lt=self.line_number)
                        | Q(line_number=self.line_number, position__lt=self.position)
                    )
                    .order_by("-line_number", "-position")
                    .values_list("id", flat=True)[:count]
                )
                after = list(
                    qs.filter(
                        Q(line_number__gt=self.line_number)
                        | Q(line_number=self.line_number, position__gt=self.position)
                    )
                    .order_by("line_number", "position")
                    .values_list("id", flat=True)[:count]
                )
                return (
                    self.translation.unit_set.filter(id__in=[self.id, *before, *after])
                    .prefetch_embed()
                    .order_by("line_number", "position")
                    .fill_in_source_translation()
                )

            if self.position == 0:
                return Unit.objects.none()
            # Limiting the query is needed to avoid issues when unit
            # position is not properly populated
            result = (
                self.translation.unit_set.prefetch_embed()
                .order_by("position")
                .filter(
                    position__gte=self.position - count,
                    position__lte=self.position + count,
                )[: ((2 * count) + 1)]
            )
            # Force materializing the query
            return result.fill_in_source_translation()

    def nearby_keys(self, count: int) -> Iterable[Unit]:
        # Do not show nearby keys on bilingual
        if not self.translation.component.has_template():
            return []
        with start_span(op="unit.nearby_keys", name=f"{self.pk}"):
            key = self.translation.keys_cache_key
            key_list = cache.get(key)
            unit_set = self.translation.unit_set
            if key_list is None or self.pk not in key_list:
                key_list = list(
                    unit_set.order_by("context").values_list("id", flat=True)
                )
                cache.set(key, key_list)
            offset = key_list.index(self.pk)
            nearby = key_list[max(offset - count, 0) : offset + count]
            return (
                unit_set.filter(id__in=nearby)
                .prefetch_embed()
                .order_by("context")
                .fill_in_source_translation()
            )

    def variants(self) -> Iterable[Unit]:
        if not self.variant:
            return []
        return (
            self.variant.unit_set.filter(translation=self.translation)
            .prefetch()
            .prefetch_full()
            .order_by("context")
        )

    def validate_review_state(self, expected_state: int) -> None:
        """Reject an edit based on an outdated review state."""
        if expected_state == self.state:
            return
        previous = StringState(expected_state)
        current = StringState(self.state)
        enable_review = self.translation.enable_review
        raise ValidationError(
            gettext(
                "The review state of this string has changed from %(previous)s "
                "to %(current)s while you were editing it. "
                "Reload the editor and review your changes before saving."
            ),
            params={
                "previous": get_state_label(previous, previous.label, enable_review),
                "current": get_state_label(current, current.label, enable_review),
            },
        )

    def prepare_translation_update(
        self,
        *,
        select_for_update: bool,
        expected_source_hash: int | None,
        expected_state: int | None,
    ) -> None:
        """Lock the current unit and revalidate the source and review state."""
        if expected_source_hash is None:
            expected_source_hash = self.edit_content_hash

        # Fetch current copy from database and lock it for update
        if select_for_update:
            old_unit = Unit.objects.select_for_update().get(pk=self.pk)
        else:
            old_unit = self
        self.store_old_unit(old_unit)
        if old_unit is not self and (
            self.translation_parent_id
            or old_unit.translation_parent_id
            or "translation_parent" in self.details
            or "translation_parent" in old_unit.details
        ):
            self.translation_parent = old_unit.translation_parent
            self.details = deepcopy(old_unit.details)
            self.state = old_unit.state
            self.original_state = old_unit.original_state
            self.source = old_unit.source
            self.context = old_unit.context
            self.__dict__.pop("content_hash", None)
            if (
                self.translation_parent_blocked
                or self.edit_content_hash != expected_source_hash
            ):
                raise ValidationError(
                    gettext(
                        "The source string has changed meanwhile. "
                        "Please check your changes."
                    )
                )
        if expected_state is not None and expected_state != old_unit.state:
            self.state = old_unit.state
            self.original_state = old_unit.original_state
            self.validate_review_state(expected_state)
        if "disk_identity" in old_unit.details:
            # A source edit may have happened since this editor loaded the unit.
            self.source = old_unit.source
            self.context = old_unit.context
            self.id_hash = old_unit.id_hash
            self.details = deepcopy(old_unit.details)
            self.__dict__.pop("content_hash", None)

    def fix_target_with_length_limit(
        self,
        target: list[str],
        submitted_target: list[str],
        validate_length: bool,
    ) -> list[str]:
        """Apply fixups without storing excessive expansion."""
        if self.translation.is_template:
            return target
        fixed, self.fixups = fix_target(target, self)
        if is_autofixed_text_too_long(self, fixed, submitted_target):
            if validate_length:
                raise TranslationTextTooLongError
            self.fixups = []
            return submitted_target
        return fixed

    @transaction.atomic
    @source_operation_method
    # ruff: ignore[too-many-parameters]
    def translate(
        self,
        user: User | None,
        new_target: str | list[str],
        new_state: StringState,
        *,
        change_action: int | None = None,
        propagate: bool = True,
        propagation_exclude_ids: Collection[int] = (),
        author: User | None = None,
        request: AuthenticatedHttpRequest | None = None,
        add_alternative: bool = False,
        select_for_update: bool = True,
        change_details: dict[str, Any] | None = None,
        expected_source_hash: int | None = None,
        expected_state: int | None = None,
        validate_length: bool = True,
        record_translation_memory: bool = True,
    ) -> bool:
        """
        Store new translation of a unit.

        Propagation is currently disabled on import.

        The length validation can be skipped only for text which was already
        stored, such as when reverting a change.
        """
        component = self.translation.component

        # Force flushing checks cache
        self.invalidate_checks_cache()

        self.prepare_translation_update(
            select_for_update=select_for_update,
            expected_source_hash=expected_source_hash,
            expected_state=expected_state,
        )

        # Handle simple string units
        new_target_list = [new_target] if isinstance(new_target, str) else new_target

        # Handle managing alternative translations
        if add_alternative:
            new_target_list.append("")
        elif component.is_multivalue:
            new_target_list = [target for target in new_target_list if target]
            if not new_target_list:
                new_target_list = [""]

        if not component.is_multivalue:
            new_target_list = self.adjust_plurals(new_target_list)

        # Validated before autofixes to match the editor form validation
        if validate_length:
            validate_translation_text_change(
                self, new_target_list, split_plural(self.old_unit["target"])
            )

        # Kept for propagation, which validates the same text as above
        submitted_target = list(new_target_list)

        # Apply autofixes
        new_target_list = self.fix_target_with_length_limit(
            new_target_list, submitted_target, validate_length
        )

        # Files containing these characters would fail validation on reload.
        new_target_list = [
            text.translate(CONTROLCHARS_TRANS) for text in new_target_list
        ]

        # Update unit and save it
        if "tbx_terms" in self.details:
            from weblate.utils.terminology import reconcile_terms  # ruff: ignore[import-outside-top-level]

            self.details["tbx_terms"]["target"] = reconcile_terms(
                self.details["tbx_terms"]["target"], new_target_list
            )
        self.target = join_plural(new_target_list)
        not_empty = any(new_target_list)

        # Newlines fixup
        if DOSLineEndings.get_value(self.translation.component.file_format_params):
            self.target = NEWLINES.sub("\r\n", self.target)

        # Update string state
        if not_empty:
            self.state = new_state
        else:
            self.state = STATE_EMPTY

        # Update original state unless we are updating read-only strings. This
        # does never happen directly, but FillReadOnlyAddon does this.
        if new_state != STATE_READONLY:
            self.original_state = self.state

        self.automatically_translated = change_action == ActionEvents.AUTO

        # Save to the database
        saved = self.save_backend(
            user,
            change_action=change_action,
            propagate=propagate,
            propagation_exclude_ids=propagation_exclude_ids,
            author=author,
            request=request,
            change_details=change_details,
            submitted_target=submitted_target,
        )

        enforced_state = self.state_with_enforced_checks(
            self.state, component.effective_enforced_checks
        )
        if enforced_state != self.state:
            self.state = self.original_state = enforced_state
            self.save(
                run_checks=False,
                same_content=True,
                update_fields=["state", "original_state"],
            )
            self.generate_change(
                user or author, author, ActionEvents.ENFORCED_CHECK, check_new=False
            )
            if self.pending_unit_change is not None:
                # Update PendingUnitChange if there is one
                self.pending_unit_change.state = enforced_state
                # if already saved update in DB else deferred via bulk create
                if self.pending_unit_change.pk is not None:
                    self.pending_unit_change.save(update_fields=["state"])
            else:
                if saved:
                    # There should be a pending unit if saved
                    msg = "Updating unit, but pending unit change is not set!"
                    raise ValueError(msg)
                # Generate pending unit change otherwise
                PendingUnitChange.store_unit_change(
                    unit=self, author=author, user=user or author
                )
                # Indicate as saved
                saved = True

        if record_translation_memory:
            self.update_translation_memory(user)

        return saved

    def get_inherited_flags(self, override: Flags | str | None = None) -> Flags:
        """Return translation and file flags, excluding manually set unit flags."""
        # Validate flags from the unit to avoid crash
        try:
            unit_flags = Flags(override or self.flags)
        except ParseException:
            unit_flags = None

        return Flags(self.translation.all_flags, unit_flags)

    def get_all_flags(
        self,
        override: Flags | str | None = None,
        *,
        source_flags: str | None = None,
        extra_flags: str | None = None,
    ) -> Flags:
        """Return inherited flags with source and translation overrides."""
        if source_flags is None:
            # The source_unit is None before saving the object for the first time.
            source_flags = getattr(self.source_unit, "extra_flags", "")
        # Ordering is important here as that defines overriding
        flags = Flags(
            self.get_inherited_flags(override),
            source_flags,
            self.extra_flags if extra_flags is None else extra_flags,
        )

        # Explicit source-wide read-only cannot be discarded by a translation.
        # Do not inherit source translation restrictions imposed by its format.
        if not self.is_source and "read-only" in Flags(source_flags):
            flags.merge("read-only")
        return flags

    @cached_property
    def all_flags(self) -> Flags:
        return self.get_all_flags()

    @cached_property
    def untranslatable(self) -> bool:
        """
        Whether the string itself carries the read-only flag.

        Unlike checking :attr:`all_flags`, this ignores the flag inherited from
        the translation or component, which only means the strings cannot be
        edited there (for example source strings of a bilingual file).
        Glossaries use this to tell untranslatable terms apart.
        """
        return self._has_untranslatable_flag(
            getattr(self.source_unit, "extra_flags", ""), self.extra_flags
        )

    def _has_untranslatable_flag(self, source_flags: str, extra_flags: str) -> bool:
        parsed_source = Flags(source_flags)

        # Explicit source-wide read-only cannot be discarded by a translation.
        if not self.is_source and "read-only" in parsed_source:
            return True

        # Validate flags from the unit to avoid crash
        try:
            unit_flags = Flags(self.flags)
        except ParseException:
            unit_flags = None

        return "read-only" in Flags(
            # Apply unit flags from the file format
            unit_flags,
            parsed_source,
            # This unit flag overrides
            extra_flags,
        )

    def get_unit_flags(self) -> Flags:
        return FlagsValidator(self.extra_flags)

    def can_set_extra_flags(self, user: User, extra_flags: str) -> bool:
        """Check permission when adding terminology to a glossary string."""
        return bool(
            not self.translation.component.is_glossary
            or "terminology" not in Flags(extra_flags)
            or "terminology" in Flags(self.extra_flags)
            or user.has_perm("glossary.terminology", self.translation)
        )

    @cached_property
    def edit_mode(self) -> str:
        """Return syntax highlighting mode for Prismjs."""
        flags = self.all_flags
        if "icu-message-format" in flags:
            icu_flags = flags.get_value_fallback("icu-flags", [])
            if "xml" in icu_flags or "strict-xml" in icu_flags:
                return "icu-message-format-xml"
            return "icu-message-format"
        if "rst-text" in flags:
            return "rest"
        if "md-text" in flags:
            return "markdown"
        if "xml-text" in flags:
            return "xml"
        if "safe-html" in flags:
            return "html"
        return "none"

    def get_secondary_units(self, user: User) -> list[Unit]:
        """Return list of secondary units."""
        translation = self.translation
        component = translation.component
        secondary_langs = user.profile.secondary_language_ids.copy()

        # Add project/component secondary languages
        if component.effective_secondary_language is not None:
            secondary_langs.add(component.effective_secondary_language.pk)

        # Remove current source and target language
        secondary_langs -= {
            translation.language_id,
            component.source_language_id,
            self.effective_source_language.pk,
        }

        if not secondary_langs:
            return []
        result = list(
            self.source_unit.unit_set.filter(
                Q(translation__language__in=secondary_langs)
                & Q(state__gte=STATE_TRANSLATED)
                & Q(state__lt=STATE_READONLY)
                & ~Q(target__lower__md5=MD5(Value("")))
                & ~Q(pk=self.pk)
            )
            .select_related(
                "source_unit",
                "translation__language",
                "translation__plural",
            )
            .order_by("target")
            .distinct("target")
        )
        # Avoid fetching component again from the database
        for unit in result:
            unit.translation.component = component
        return result

    @property
    def checksum(self):
        """
        Unique hex identifier.

        Unsigned representation of id_hash in hex.
        """
        return hash_to_checksum(self.id_hash)

    @cached_property
    def propagated_units(self) -> UnitQuerySet:
        return (
            Unit.objects.same(self)
            .prefetch()
            .filter(
                translation__component__allow_translation_propagation=True,
                translation__plural_id=self.translation.plural_id,
            )
        )

    def get_max_length(self):
        """Return maximal translation length."""
        # Fallback to reasonably big value
        fallback = 10000

        # Not yet saved unit
        if not self.pk:
            return fallback
        # Flag defines length
        if self.all_flags.has_value("max-length"):
            return self.all_flags.get_value("max-length")
        # Avoid limiting source strings
        if self.is_source and not self.translation.component.intermediate:
            return fallback
        # Base length on source string
        if settings.LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH:
            return max(100, len(self.get_effective_source_plurals()[0]) * 10)

        return fallback

    def get_target_hash(self) -> int:
        return calculate_hash(self.target)

    @cached_property
    def content_hash(self) -> int:
        return calculate_hash(self.source, self.context)

    @property
    def edit_content_hash(self) -> int:
        """Detect changes to both the file source and the source shown in the editor."""
        if self.translation_parent_id is None and not self.details.get(
            "translation_parent", {}
        ).get("applied"):
            return self.content_hash
        return calculate_hash(
            self.source, self.context, *map(str, self.source_snapshot.identity)
        )

    @cached_property
    def recent_content_changes(self):
        """
        Content changes for a unit ordered by timestamp.

        Use with_last_content_author() when only author IDs are needed in bulk.
        """
        return (
            self.change_set.content()
            .select_related("author")
            .order_by("-timestamp", "-pk")
        )

    def get_last_content_change(self, silent: bool = False) -> tuple[User, datetime]:
        """
        Get last content change metadata.

        Used when committing pending changes, needs to handle and report inconsistencies
        from past releases.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import (
            get_anonymous,
        )

        try:
            change = self.recent_content_changes[0]
        except IndexError:
            return get_anonymous(), timezone.now()
        return change.author or get_anonymous(), change.timestamp

    @property
    def get_last_author(self) -> User:
        """Last author of content changes to a unit."""
        return self.get_last_content_change()[0]

    def get_locations(self) -> Generator[tuple[str, str, str]]:
        """Return list of location filenames."""
        for location in self.location.split(","):
            location = location.strip()
            if not location:
                continue
            location_parts = location.split(":")
            if len(location_parts) == 2:
                filename, line = location_parts
            else:
                filename = location_parts[0]
                line = "0"
            yield location, filename, line

    @cached_property
    def all_labels(self):
        unit = self if self.is_source else self.source_unit
        return unit.labels.all()

    def get_flag_action_error(
        self, action: str, flag: str, extra_flags: str | None = None
    ) -> str:
        """Explain why a Tools action on this unit would create a glossary conflict."""
        if (
            not self.translation.component.is_glossary
            or action == "removeflag"
            or flag not in {"read-only", "forbidden"}
        ):
            return ""
        if extra_flags is None:
            flags = self.get_unit_flags()
            flags.merge(flag)
            try:
                extra_flags = flags.format_for_storage()
            except FlagLimitError:
                return FlagLimitError.get_message()
        return self.get_glossary_flags_error(extra_flags)

    def get_glossary_flags_error(self, extra_flags: str) -> str:
        """Explain why storing these flags on this unit would create a glossary conflict."""
        if (
            self.translation.component.is_glossary
            and self.extra_flags != extra_flags
            and self._introduces_glossary_flag_conflict(extra_flags)
        ):
            return gettext(
                "A glossary entry cannot be both untranslatable and forbidden in the same language."
            )
        return ""

    def _introduces_glossary_flag_conflict(self, extra_flags: str) -> bool:
        source_flags = (
            self.extra_flags if self.is_source else self.source_unit.extra_flags
        )

        def has_conflict(unit: Unit, source_flags: str, extra_flags: str) -> bool:
            return "forbidden" in unit.get_all_flags(
                source_flags=source_flags, extra_flags=extra_flags
            ) and unit._has_untranslatable_flag(source_flags, extra_flags)

        if has_conflict(
            self, extra_flags if self.is_source else source_flags, extra_flags
        ) and not has_conflict(self, source_flags, self.extra_flags):
            return True

        if not self.is_source:
            return False

        for unit in self.unit_set.exclude(pk=self.pk).select_related("translation"):
            unit.translation.component = self.translation.component
            if has_conflict(unit, extra_flags, unit.extra_flags) and not has_conflict(
                unit, source_flags, unit.extra_flags
            ):
                return True
        return False

    def get_flag_actions(self, user: User | None = None) -> list[UnitFlagAction]:
        """Return flag operations with explicit source or translation scope."""
        result = []
        source = self.source_unit
        glossary = self.translation.component.is_glossary
        source_readonly = "read-only" in source.get_unit_flags()
        local_readonly = "read-only" in self.get_unit_flags()

        def add(action: str, flag: str, label: str, scope: str) -> None:
            targets = [source] if scope == "source" else [self]
            if action == "promoteflag":
                targets = [source, self]
            if (
                scope == "source"
                and flag == "read-only"
                and "read-only" in self.translation.component.all_flags
            ):
                return
            if (
                action == "addflag"
                and flag == "terminology"
                and user is not None
                and not source.can_set_extra_flags(user, "terminology")
            ):
                return
            if user is not None and not all(
                user.has_perm("meta:unit.flag", unit.translation) for unit in targets
            ):
                return
            # Promotion keeps the translation untranslatable through the source.
            disabled_reason = targets[0].get_flag_action_error(action, flag)
            result.append(UnitFlagAction(action, flag, label, scope, disabled_reason))

        if source_readonly:
            # Only offer removal when removing the stored flag can unlock it.
            if "read-only" not in self.translation.component.all_flags:
                add(
                    "removeflag",
                    "read-only",
                    gettext("Unmark as untranslatable for all languages")
                    if glossary
                    else gettext("Unmark as read-only for all languages"),
                    "source",
                )
        elif not self.is_source and local_readonly:
            if "read-only" not in self.get_inherited_flags():
                add(
                    "removeflag",
                    "read-only",
                    gettext("Unmark this translation as untranslatable")
                    if glossary
                    else gettext("Unmark this translation as read-only"),
                    "translation",
                )
            add(
                "promoteflag",
                "read-only",
                gettext("Make untranslatable apply to all languages")
                if glossary
                else gettext("Make read-only apply to all languages"),
                "source",
            )
        else:
            if not self.is_source and "read-only" not in self.all_flags:
                add(
                    "addflag",
                    "read-only",
                    gettext("Mark this translation as untranslatable")
                    if glossary
                    else gettext("Mark this translation as read-only"),
                    "translation",
                )
            add(
                "addflag",
                "read-only",
                gettext("Mark as untranslatable for all languages")
                if glossary
                else gettext("Mark as read-only for all languages"),
                "source",
            )
        if glossary:
            for flag, target, scope, add_label, remove_label in (
                (
                    "forbidden",
                    self,
                    "source" if self.is_source else "translation",
                    gettext("Mark as forbidden for all languages")
                    if self.is_source
                    else gettext("Mark this translation as forbidden"),
                    gettext("Unmark as forbidden for all languages")
                    if self.is_source
                    else gettext("Unmark this translation as forbidden"),
                ),
                (
                    "terminology",
                    source,
                    "source",
                    gettext("Mark as terminology for all languages"),
                    gettext("Unmark as terminology for all languages"),
                ),
            ):
                if flag in target.get_unit_flags():
                    add("removeflag", flag, remove_label, scope)
                elif flag not in target.all_flags:
                    add("addflag", flag, add_label, scope)
        return result

    def invalidate_related_cache(self) -> None:
        # Invalidate stats counts
        self.translation.invalidate_cache()
        # Invalidate unit cached properties
        for key in ["all_comments", "suggestions"]:
            if key in self.__dict__:
                del self.__dict__[key]

    def update_explanation(
        self, explanation: str, user: User, save: bool = True
    ) -> bool:
        """Update glossary explanation."""
        verify_in_transaction()
        old = self.old_unit["explanation"]
        if old == explanation:
            return False
        self.explanation = explanation
        file_format_support = (
            self.translation.component.file_format_cls.supports_explanation
        )
        units: Iterable[Unit] = []
        if self.is_source:
            units = self.unit_set.exclude(id=self.id).select_for_update()
        # Mark change as pending if file format supports this
        if file_format_support:
            for unit in units:
                PendingUnitChange.store_unit_change(
                    unit=unit,
                    author=user,
                    user=user,
                )

            # translation file does not exist for source strings in bilingual formats
            if (
                not self.is_source
                or self.translation.component.file_format_cls.monolingual
            ):
                PendingUnitChange.store_unit_change(
                    unit=self,
                    author=user,
                    user=user,
                )

        if save:
            self.save(update_fields=["explanation"], only_save=True)

        # Always generate change for self
        units = [*units, self]

        for unit in units:
            unit.generate_change(
                user=user,
                author=user,
                change_action=ActionEvents.EXPLANATION,
                check_new=False,
                save=True,
                target=explanation,
                old=old,
            )
        return True

    def update_extra_flags(
        self,
        extra_flags: str,
        user: User,
        save: bool = True,
        *,
        enforce_permissions: bool = True,
    ) -> None:
        """Update unit extra flags."""
        verify_in_transaction()
        old = self.old_unit["extra_flags"]
        if old == extra_flags:
            return
        if enforce_permissions and not self.can_set_extra_flags(user, extra_flags):
            raise PermissionDenied
        self.extra_flags = extra_flags
        self.__dict__.pop("all_flags", None)
        self.__dict__.pop("untranslatable", None)
        units: Iterable[Unit] = []
        if self.is_source:
            units = self.unit_set.select_for_update().exclude(id=self.id)
        # Always generate change for self
        units = [*units, self]
        if save:
            self.save(
                update_fields=["extra_flags"], same_content=True, run_checks=False
            )
            if not self.is_source:
                self.update_state()
                self.update_priority()
                self.run_checks()
                self.translation.invalidate_cache()
            else:
                self.run_checks()

        for unit in units:
            unit.generate_change(
                user=user,
                author=user,
                change_action=ActionEvents.EXTRA_FLAGS,
                check_new=False,
                save=True,
                old=old,
                target=self.extra_flags,
            )

    @cached_property
    def glossary_sort_key(self):
        return (self.translation.component.priority, self.source.lower())

    def update_translation_memory(
        self,
        user: User | None = None,
        *,
        needs_user_check: bool = True,
        memory_updates: list[MemoryUpdatePayload] | None = None,
    ) -> None:
        if needs_user_check and (
            not user
            or user.is_bot
            or not user.is_active
            or (
                self.target == self.old_unit["target"]
                and self.state == self.old_unit["state"]
            )
        ):
            return

        translation = self.translation
        component = translation.component
        if (
            (not translation.is_source or component.intermediate)
            and (self.state >= STATE_TRANSLATED or self.state != self.old_unit["state"])
            and not component.is_glossary
            and is_valid_memory_entry(source=self.effective_source, target=self.target)
        ):
            payload = get_unit_memory_update(self, user, component)
            if payload is None:
                return
            if memory_updates is not None:
                memory_updates.append(payload)
            elif user is None and component.batch_memory:
                component.add_batched_memory_update(payload)
            else:
                schedule_memory_update(payload)

    @property
    def has_pending_changes(self) -> bool:
        if "api_pending_changes" in self.__dict__:
            return bool(self.__dict__["api_pending_changes"])
        return self.pending_changes.exists()

    @property
    def is_blocked_by_commit_policy(self) -> bool:
        commit_policy = self.translation.component.project.commit_policy
        return not self.readonly and (
            (commit_policy == CommitPolicyChoices.WITHOUT_NEEDS_EDITING and self.fuzzy)
            or (
                commit_policy == CommitPolicyChoices.APPROVED_ONLY
                and self.translation.enable_review
                and not self.approved
            )
        )
