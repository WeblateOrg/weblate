# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from functools import reduce
from itertools import batched
from typing import TYPE_CHECKING, ClassVar, Literal, NotRequired, TypedDict, cast

from django.db import connection
from django.db.models import (
    BigIntegerField,
    BooleanField,
    Case,
    Exists,
    F,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Value,
    When,
)
from django.db.models.functions import MD5, Lower
from django.db.models.lookups import In
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy, ngettext

from weblate.checks.base import BatchCheckMixin, TargetCheck
from weblate.trans.actions import ACTIONS_REVERTABLE, ActionEvents
from weblate.trans.propagation import (
    get_propagation_scope,
    propagation_filter,
    propagation_uses_custom_sources,
    workspace_propagation,
)
from weblate.trans.util import split_plural
from weblate.utils.html import format_html_join_comma
from weblate.utils.state import STATE_TRANSLATED

if TYPE_CHECKING:
    from collections.abc import Iterable

    from weblate.checks.models import Check
    from weblate.trans.models import Change, Component, Project, Unit
    from weblate.trans.models.unit import UnitQuerySet

    from .base import FixupType


class BatchCheckMatch(TypedDict):
    check_source_language: int
    plural_id: int
    id_hash: NotRequired[int]
    target: NotRequired[str]
    target_hash: NotRequired[str]


def _case_insensitive_languages() -> list[int]:
    from weblate.lang.models import Language  # ruff: ignore[import-outside-top-level]

    return [
        language.pk
        for language in Language.objects.all()
        if not language.is_case_sensitive()
    ]


_PROJECT_ELIGIBLE_TRANSLATIONS_SQL = """
    WITH eligible_translations (
        id, component_id, language_id, plural_id, source_language_id, restricted
    ) AS MATERIALIZED ({eligible_sql}),
"""

# A translated public unit can differ from any target. Otherwise compare
# public targets with targets of translated units.
_VISIBLE_TRANSLATED_CONFLICT = """
    (
        BOOL_OR(NOT t.restricted AND u.state >= threshold.state)
        AND MIN(u.target) <> MAX(u.target)
    ) OR (
        MIN(u.target) FILTER (WHERE NOT t.restricted)
            <> MAX(u.target) FILTER (WHERE u.state >= threshold.state)
        OR MAX(u.target) FILTER (WHERE NOT t.restricted)
            <> MIN(u.target) FILTER (WHERE u.state >= threshold.state)
    )
"""

# Only the fixed conflict predicate is interpolated. The threshold is bound.
PROJECT_INCONSISTENT_MATCHES_SQL = f"""
    translated_threshold AS NOT MATERIALIZED (SELECT %s::smallint AS state),
    matchable_translations AS MATERIALIZED (
        -- Each component has one translation per language and each translation
        -- has one unit per id_hash. A pair needs two translations and a public unit.
        SELECT id, language_id, plural_id, source_language_id, restricted
        FROM (
            SELECT t.*, COUNT(*) OVER peers AS peer_count,
                   BOOL_OR(NOT restricted) OVER peers AS has_public_peer
            FROM eligible_translations t
            WINDOW peers AS (PARTITION BY language_id, plural_id, source_language_id)
        ) translation_groups
        WHERE peer_count > 1 AND has_public_peer
    ),
    translation_group_lookup AS (
        -- Store each group's members once and look up only the candidate's group.
        SELECT JSONB_OBJECT_AGG(group_key, members) AS groups
        FROM (
            SELECT CONCAT_WS(':', language_id, plural_id, source_language_id)
                       AS group_key,
                   -- Keep IDs and restriction flags aligned for paired UNNEST.
                   JSONB_BUILD_OBJECT(
                       'ids', ARRAY_AGG(id ORDER BY id)::text,
                       'restricted', ARRAY_AGG(restricted ORDER BY id)::text
                   ) AS members
            FROM matchable_translations
            GROUP BY language_id, plural_id, source_language_id
        ) translation_groups
    ),
    candidate_groups AS (
        SELECT u.id_hash, t.language_id, t.plural_id, t.source_language_id
        FROM (
            SELECT translation_id, id_hash, target, state
            FROM trans_unit
            WHERE translation_id = ANY (ARRAY(SELECT id FROM matchable_translations))
            -- Scan eligible units together so PostgreSQL can read them in page order.
            OFFSET 0
        ) u
        JOIN matchable_translations t ON t.id = u.translation_id
        CROSS JOIN translated_threshold threshold
        GROUP BY u.id_hash, t.language_id, t.plural_id, t.source_language_id
        HAVING {_VISIBLE_TRANSLATED_CONFLICT}
    ),
    ordered_candidates AS (
        -- Collapse candidates from different target languages into one result key.
        SELECT id_hash, plural_id, source_language_id, ARRAY_AGG(language_id)
            AS language_ids
        FROM candidate_groups
        GROUP BY id_hash, plural_id, source_language_id
        ORDER BY id_hash, plural_id, source_language_id
        -- Keep exact verification above the sort so LIMIT can stop it early.
        OFFSET 0
    )
    SELECT matches.id_hash, matches.source_language_id, matches.plural_id
    FROM ordered_candidates matches
    WHERE (
        SELECT TRUE
        FROM unnest(matches.language_ids) candidate_language(id)
        WHERE (
            SELECT TRUE
            FROM (
                SELECT (SELECT groups FROM translation_group_lookup) -> CONCAT_WS(
                    ':', candidate_language.id, matches.plural_id,
                    matches.source_language_id
                ) AS members
            ) translation_group
            CROSS JOIN LATERAL UNNEST(
                (translation_group.members ->> 'ids')::integer[],
                (translation_group.members ->> 'restricted')::boolean[]
            ) AS t(id, restricted)
            JOIN trans_unit u ON u.translation_id = t.id AND u.id_hash = matches.id_hash
            CROSS JOIN translated_threshold threshold
            -- Match source and context exactly even when id_hash collides.
            GROUP BY u.source, u.context
            HAVING {_VISIBLE_TRANSLATED_CONFLICT}
            LIMIT 1
        )
        LIMIT 1
    )
    ORDER BY matches.id_hash, matches.plural_id, matches.source_language_id
    LIMIT 100
"""  # ruff: ignore[suspicious-sql-string-construction]

PROJECT_REUSED_MATCHES_SQL = """
    boundary_sources AS (
        SELECT u.target, t.plural_id, t.source_language_id,
               CASE WHEN t.restricted THEN t.component_id END AS restricted_id,
               MIN(u.source) AS first_source, MAX(u.source) AS last_source,
               MIN(LOWER(u.source)) AS first_folded,
               MAX(LOWER(u.source)) AS last_folded,
               BOOL_OR(t.language_id <> ALL (%s::integer[])) AS has_sensitive,
               BOOL_OR(t.language_id = ANY (%s::integer[])) AS has_insensitive
        FROM trans_unit u
        JOIN eligible_translations t ON t.id = u.translation_id
        WHERE u.translation_id = ANY (ARRAY(SELECT id FROM eligible_translations))
          AND u.state >= %s AND MD5(LOWER(u.target)) <> MD5('')
        GROUP BY u.target, t.plural_id, t.source_language_id, restricted_id
    ),
    visible_sources AS (
        -- Public units see only public sources. Restricted units also see
        -- sources from their own component. Other restricted components do
        -- not see one another.
        SELECT b.target, b.plural_id, b.source_language_id,
               b.has_sensitive, b.has_insensitive,
               LEAST(b.first_source, p.first_source) AS first_source,
               GREATEST(b.last_source, p.last_source) AS last_source,
               LEAST(b.first_folded, p.first_folded) AS first_folded,
               GREATEST(b.last_folded, p.last_folded) AS last_folded
        FROM boundary_sources b
        LEFT JOIN boundary_sources p
          ON p.target = b.target AND p.plural_id = b.plural_id
         AND p.source_language_id = b.source_language_id
         AND p.restricted_id IS NULL
    )
    SELECT DISTINCT target, plural_id, source_language_id,
           MD5(LOWER(target)) AS target_hash
    FROM visible_sources
    WHERE (has_sensitive AND first_source <> last_source)
       OR (has_insensitive AND first_folded <> last_folded)
    ORDER BY target_hash, target, plural_id, source_language_id
    LIMIT 20
"""


def project_batch_matches(
    project: Project, check_id: Literal["inconsistent", "reused"]
) -> list[BatchCheckMatch]:
    """Select bounded conflict groups for canonical sources in one project."""
    from weblate.trans.models import Translation  # ruff: ignore[import-outside-top-level]

    eligible = Translation.objects.filter(
        component__project_id=project.pk, component__allow_translation_propagation=True
    ).order_by()
    if check_id == "reused":
        eligible = eligible.filter(plural__number__gt=1)
    eligible_sql, eligible_params = eligible.values_list(
        "id",
        "component_id",
        "language_id",
        "plural_id",
        "component__source_language_id",
        "component__restricted",
    ).query.sql_with_params()

    fields: tuple[str, ...]
    params: tuple[int | list[int], ...] = (*eligible_params, STATE_TRANSLATED)
    if check_id == "reused":
        query = PROJECT_REUSED_MATCHES_SQL
        fields = ("target", "plural_id", "check_source_language", "target_hash")
        insensitive = _case_insensitive_languages()
        params = (*eligible_params, insensitive, insensitive, STATE_TRANSLATED)
    else:
        query = PROJECT_INCONSISTENT_MATCHES_SQL
        fields = ("id_hash", "check_source_language", "plural_id")

    # The ORM supplies the eligibility query and keeps all values bound.
    sql = _PROJECT_ELIGIBLE_TRANSLATIONS_SQL.format(eligible_sql=eligible_sql) + query
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return [
            cast("BatchCheckMatch", dict(zip(fields, row, strict=True)))
            for row in cursor.fetchall()
        ]


def project_custom_source_matches(project: Project) -> list[dict[str, object]]:
    """Find inconsistent source groups without probing every unit for a peer."""
    from weblate.trans.models import Unit  # ruff: ignore[import-outside-top-level]

    fields = (
        "check_source",
        "context",
        "check_source_language",
        "check_source_number",
        "check_source_formula",
        "check_source_type",
    )
    group_fields = (*fields, "plural_id", "language_id")
    boundary = Case(
        When(
            translation__component__restricted=True,
            then=F("translation__component_id"),
        ),
        default=Value(None),
        output_field=BigIntegerField(),
    )
    groups = (
        Unit.objects.exclude_blocked(custom_sources=True)
        .filter(
            translation__component__project=project,
            translation__component__allow_translation_propagation=True,
        )
        .with_effective_source(custom_sources=True)
        .annotate(
            plural_id=F("translation__plural_id"),
            language_id=F("translation__language_id"),
            boundary_component_id=boundary,
        )
        .values(*group_fields, "boundary_component_id")
        .annotate(
            first_target=Min("target"),
            last_target=Max("target"),
            translated_target=Min("target", filter=Q(state__gte=STATE_TRANSLATED)),
        )
        .order_by(*group_fields, F("boundary_component_id").asc(nulls_first=True))
    )
    matches: list[dict[str, object]] = []
    seen: set[tuple[object, ...]] = set()
    current_group: tuple[object, ...] | None = None
    public_targets: tuple[str, str, bool] | None = None
    with closing(groups.iterator(chunk_size=500)) as rows:
        for row in rows:
            group = tuple(row[field] for field in group_fields)
            if group != current_group:
                current_group = group
                public_targets = None
            first = cast("str", row["first_target"])
            last = cast("str", row["last_target"])
            translated = row["translated_target"] is not None
            if row["boundary_component_id"] is None:
                public_targets = (first, last, translated)
            elif public_targets is not None:
                public_first, public_last, public_translated = public_targets
                first = min(first, public_first)
                last = max(last, public_last)
                translated |= public_translated
            if translated and first != last:
                key = group
                if key not in seen:
                    seen.add(key)
                    matches.append(
                        {
                            field: row[field]
                            for field in (*fields, "plural_id", "language_id")
                        }
                    )
                    if len(matches) == 100:
                        break
    return matches


def _visible_peer_query(project: Project, *, custom_sources: bool) -> UnitQuerySet:
    """Build a peer query relative to an outer unit in its propagation group."""
    from weblate.trans.models import Project, Unit  # ruff: ignore[import-outside-top-level]

    public = (Project.ACCESS_PUBLIC, Project.ACCESS_PROTECTED)
    return (
        # Add boundary joins before effective-source joins so selective scope
        # filters remain available within PostgreSQL's default join limit.
        Unit.objects.exclude_blocked(custom_sources=custom_sources)
        .filter(
            propagation_filter(
                project,
                "translation__component__",
                OuterRef("translation__component__name"),
            ),
            translation__component__allow_translation_propagation=True,
            translation__plural_id=OuterRef("translation__plural_id"),
        )
        .filter(
            Q(
                translation__component__project_id=OuterRef(
                    "translation__component__project_id"
                )
            )
            | (
                Q(translation__component__project__access_control__in=public)
                & Q(
                    In(
                        OuterRef("translation__component__project__access_control"),
                        public,
                    )
                )
            )
        )
        .filter(
            Q(translation__component__restricted=False)
            | Q(translation__component_id=OuterRef("translation__component_id"))
        )
        .with_effective_source(custom_sources=custom_sources, select=False)
        .filter(check_source_language=OuterRef("check_source_language"))
    )


def inconsistent_peer_exists(
    project: Project, *, custom_sources: bool, translated_only: bool = False
) -> Exists:
    """Whether an outer unit has an accessible peer with a different target."""
    peers = (
        _visible_peer_query(project, custom_sources=custom_sources)
        .filter(
            translation__language_id=OuterRef("translation__language_id"),
            context=OuterRef("context"),
            # Retain exact equality; the hash enables the existing B-tree index.
            context__lower__md5=MD5(Lower(OuterRef("context"))),
        )
        .filter(Q(check_source=OuterRef("check_source")))
    )
    if custom_sources:
        for field in ("number", "formula", "type"):
            peers = peers.filter(
                **{f"check_source_{field}": OuterRef(f"check_source_{field}")}
            )
    else:
        peers = peers.filter(id_hash=OuterRef("id_hash"))
    if translated_only:
        peers = peers.filter(state__gte=STATE_TRANSLATED)
    return Exists(peers.exclude(target=OuterRef("target")))


def reused_peer_exists(
    project: Project, *, custom_sources: bool, folded: bool = False
) -> Exists:
    """Whether an outer unit has an accessible peer with a different source."""
    peers = _visible_peer_query(project, custom_sources=custom_sources).filter(
        state__gte=STATE_TRANSLATED,
        target=OuterRef("target"),
        target__lower__md5=MD5(Lower(OuterRef("target"))),
        translation__plural__number__gt=1,
    )
    if custom_sources:
        for field in ("number", "formula", "type"):
            peers = peers.filter(
                **{f"check_source_{field}": OuterRef(f"check_source_{field}")}
            )
    if folded:
        peers = peers.exclude(
            Q(check_source__lower__md5=MD5(Lower(OuterRef("check_source"))))
        )
    else:
        peers = peers.exclude(Q(check_source=OuterRef("check_source")))
    return Exists(peers)


def reused_peer_condition(project: Project, *, custom_sources: bool) -> Case:
    """Apply target-language case sensitivity to the reused peer lookup."""
    return Case(
        When(
            translation__language_id__in=_case_insensitive_languages(),
            then=reused_peer_exists(
                project, custom_sources=custom_sources, folded=True
            ),
        ),
        default=reused_peer_exists(project, custom_sources=custom_sources),
        output_field=BooleanField(),
    )


def _reused_visible_unit_ids(
    units: UnitQuerySet, group_fields: tuple[str, ...]
) -> dict[tuple[object, ...], set[int]]:
    """Find reused units with one scan per target group and visibility boundary."""
    from weblate.trans.models import Project  # ruff: ignore[import-outside-top-level]

    public_access = {Project.ACCESS_PUBLIC, Project.ACCESS_PROTECTED}
    rows = units.order_by().values(
        "pk",
        "state",
        "check_source",
        "translation__language_id",
        "translation__component_id",
        "translation__component__restricted",
        "translation__component__project_id",
        "translation__component__project__access_control",
        *group_fields,
    )
    # Keep only two distinct source values in each bucket. Two are enough to
    # decide whether a source has a different visible peer, regardless of the
    # number of copies of either source.
    source_buckets: dict[tuple[object, ...], tuple[set[str], set[str]]] = defaultdict(
        lambda: (set(), set())
    )

    def remember(key: tuple[object, ...], source: str) -> None:
        exact, folded = source_buckets[key]
        if len(exact) < 2:
            exact.add(source)
        if len(folded) < 2:
            folded.add(source.lower())

    for row in rows.iterator(chunk_size=500):
        if row["state"] < STATE_TRANSLATED:
            continue
        group = tuple(row[field] for field in group_fields)
        source = row["check_source"]
        component_id = row["translation__component_id"]
        project_id = row["translation__component__project_id"]
        if row["translation__component__restricted"]:
            remember((group, "restricted", component_id), source)
        else:
            remember((group, "project", project_id), source)
            if row["translation__component__project__access_control"] in public_access:
                remember((group, "workspace"), source)

    insensitive = set(_case_insensitive_languages())
    result: dict[tuple[object, ...], set[int]] = defaultdict(set)
    for row in rows.iterator(chunk_size=500):
        group = tuple(row[field] for field in group_fields)
        source = row["check_source"]
        folded = row["translation__language_id"] in insensitive
        if folded:
            source = source.lower()
        project_id = row["translation__component__project_id"]
        keys: tuple[tuple[object, ...], ...] = (
            ((group, "workspace"),)
            if row["translation__component__project__access_control"] in public_access
            else ((group, "project", project_id),)
        )
        if row["translation__component__restricted"]:
            keys += ((group, "restricted", row["translation__component_id"]),)
        for key in keys:
            bucket = source_buckets.get(key)
            if bucket is None:
                continue
            values = bucket[1 if folded else 0]
            if len(values) > 1 or (values and source not in values):
                result[group].add(row["pk"])
                break
    return result


def propagated_peer_condition(
    project: Project, check_id: str, *, custom_sources: bool
) -> Case:
    if check_id == "inconsistent":
        return Case(
            When(
                state__gte=STATE_TRANSLATED,
                then=inconsistent_peer_exists(project, custom_sources=custom_sources),
            ),
            default=inconsistent_peer_exists(
                project, custom_sources=custom_sources, translated_only=True
            ),
            output_field=BooleanField(),
        )
    return reused_peer_condition(project, custom_sources=custom_sources)


def _remember_distinct_targets(
    buckets: dict[tuple[object, ...], list[str | None]],
    key: tuple[object, ...],
    target: str,
    translated: bool,
) -> None:
    """Keep the first two distinct all-state and translated targets."""
    bucket = buckets.get(key)
    if bucket is None:
        bucket = [None, None, None, None]
        buckets[key] = bucket
    if bucket[0] is None:
        bucket[0] = target
    elif bucket[0] != target and bucket[1] is None:
        bucket[1] = target
    if translated:
        if bucket[2] is None:
            bucket[2] = target
        elif bucket[2] != target and bucket[3] is None:
            bucket[3] = target


def _inconsistent_visible_unit_ids(
    units: UnitQuerySet,
    group_fields: tuple[str, ...],
    *,
    selected_project_id: int | None = None,
) -> dict[tuple[object, ...], set[int]]:
    """Find inconsistent units with one scan per source and visibility boundary."""
    from weblate.trans.models import Project  # ruff: ignore[import-outside-top-level]

    public_access = {Project.ACCESS_PUBLIC, Project.ACCESS_PROTECTED}
    fields = (
        "pk",
        "state",
        "target",
        "translation__language_id",
        "translation__component_id",
        "translation__component__restricted",
        "translation__component__project_id",
        "translation__component__project__access_control",
        *group_fields,
    )
    # Each visibility bucket needs at most two distinct targets from all units
    # and two from translated units. Compact slots keep memory linear in the
    # number of groups without allocating Python sets for every source string.
    buckets: dict[tuple[object, ...], list[str | None]] = {}

    rows = units.order_by().values(*fields)
    with closing(rows.iterator(chunk_size=500)) as iterator:
        for row in iterator:
            group = (
                row["translation__language_id"],
                *(row[field] for field in group_fields),
            )
            component_id = row["translation__component_id"]
            project_id = row["translation__component__project_id"]
            target = row["target"]
            translated = row["state"] >= STATE_TRANSLATED
            if row["translation__component__restricted"]:
                _remember_distinct_targets(
                    buckets, (group, "restricted", component_id), target, translated
                )
            else:
                _remember_distinct_targets(
                    buckets, (group, "project", project_id), target, translated
                )
                if (
                    row["translation__component__project__access_control"]
                    in public_access
                ):
                    _remember_distinct_targets(
                        buckets, (group, "workspace"), target, translated
                    )

    matching: dict[tuple[object, ...], set[int]] = defaultdict(set)
    with closing(rows.iterator(chunk_size=500)) as iterator:
        for row in iterator:
            if (
                selected_project_id is not None
                and row["translation__component__project_id"] != selected_project_id
            ):
                continue
            group = (
                row["translation__language_id"],
                *(row[field] for field in group_fields),
            )
            target = row["target"]
            project_id = row["translation__component__project_id"]
            if row["translation__component__project__access_control"] in public_access:
                keys: tuple[tuple[object, ...], ...] = ((group, "workspace"),)
            else:
                keys = ((group, "project", project_id),)
            if row["translation__component__restricted"]:
                keys += ((group, "restricted", row["translation__component_id"]),)
            for key in keys:
                bucket = buckets.get(key)
                if bucket is None:
                    continue
                index = 0 if row["state"] >= STATE_TRANSLATED else 2
                if (bucket[index] is not None and bucket[index] != target) or (
                    bucket[index + 1] is not None and bucket[index + 1] != target
                ):
                    matching[group[1:]].add(row["pk"])
                    break
    return matching


def workspace_check_units(  # ruff: ignore[complex-structure]
    component: Component, check_id: str
) -> UnitQuerySet:
    """Evaluate workspace groups with visibility applied before the group limit."""
    from weblate.trans.models import Unit  # ruff: ignore[import-outside-top-level]

    units = (
        Unit.objects.exclude_blocked()
        .filter(
            propagation_filter(
                component.project, "translation__component__", component.name
            ),
            translation__component__allow_translation_propagation=True,
        )
        .with_effective_source()
    )
    fields: tuple[str, ...] = (
        "translation__plural_id",
        "check_source_language",
        "check_source_number",
        "check_source_formula",
        "check_source_type",
    )
    if get_propagation_scope(component.project) == "component_name":
        fields += ("translation__component__name",)
    if check_id == "inconsistent":
        fields += ("check_source", "context")
        limit = 100
    else:
        units = units.filter(
            state__gte=STATE_TRANSLATED, translation__plural__number__gt=1
        ).exclude(target="")
        fields += ("target",)
        limit = 20
    candidate_fields = fields
    if check_id == "inconsistent":
        candidate_fields += ("translation__language_id",)
    comparison = "target" if check_id == "inconsistent" else "check_source"
    candidates = (
        units.order_by()
        .values(*candidate_fields)
        .alias(candidate_min=Min(comparison), candidate_max=Max(comparison))
        .exclude(candidate_min=F("candidate_max"))
    )
    if check_id == "inconsistent":
        candidates = candidates.alias(candidate_state=Max("state")).filter(
            candidate_state__gte=STATE_TRANSLATED
        )
    candidates = candidates.order_by(*candidate_fields)
    groups: list[dict[str, object]] = []
    matching_ids: set[int] = set()
    inconsistent_matches = (
        _inconsistent_visible_unit_ids(units, fields)
        if check_id == "inconsistent"
        else {}
    )
    with closing(candidates.iterator(chunk_size=100)) as rows:

        def distinct_groups() -> Iterable[dict[str, object]]:
            previous = None
            for row in rows:
                group = {field: row[field] for field in fields}
                if group != previous:
                    previous = group
                    yield group

        for page in batched(distinct_groups(), 100):
            if check_id == "inconsistent":
                for group in page:
                    ids = inconsistent_matches.get(
                        tuple(group[field] for field in fields)
                    )
                    if ids:
                        groups.append(group)
                        matching_ids.update(ids)
                        if len(groups) == limit:
                            break
            else:
                group_filter = reduce(
                    lambda query, group: query | Q(**group), page, Q()
                )
                visible = _reused_visible_unit_ids(units.filter(group_filter), fields)
                for group in page:
                    ids = visible.get(tuple(group[field] for field in fields))
                    if ids:
                        groups.append(group)
                        matching_ids.update(ids)
                        if len(groups) == limit:
                            break
            if len(groups) == limit:
                break
    return units.filter(pk__in=matching_ids).prefetch().prefetch_bulk()


def evaluate_workspace_checks(
    units: UnitQuerySet, check: ConsistencyCheck | ReusedCheck
) -> Iterable[tuple[Unit, bool]]:
    """Evaluate each unit against peers inside its visibility boundary."""
    first = units.first()
    if first is None:
        return
    project = first.translation.component.project
    if check.check_id == "inconsistent":
        fields: tuple[str, ...] = (
            "translation__plural_id",
            "check_source_language",
            "check_source_number",
            "check_source_formula",
            "check_source_type",
            "check_source",
            "context",
        )
        if get_propagation_scope(project) == "component_name":
            fields += ("translation__component__name",)
        visible = _inconsistent_visible_unit_ids(units.with_effective_source(), fields)
    else:
        fields = (
            "target",
            "translation__plural_id",
            "check_source_language",
            "check_source_number",
            "check_source_formula",
            "check_source_type",
        )
        visible = _reused_visible_unit_ids(units.with_effective_source(), fields)
    matching_ids = set().union(*visible.values()) if visible else set()
    for unit in units.iterator(chunk_size=500):
        yield (
            unit,
            check.applies_to_propagated_unit(unit)
            and not check.ignore_state(unit)
            and not check.should_skip(unit)
            and unit.pk in matching_ids,
        )


def stale_project_check_units(
    project: Project, check_id: str, *, component_name: str | None = None
) -> UnitQuerySet:
    """Find stored-check units without a peer visible after a boundary change."""
    from weblate.trans.models import Unit  # ruff: ignore[import-outside-top-level]

    custom_sources = propagation_uses_custom_sources(project)
    units = Unit.objects.filter(
        translation__component__project=project
    ).with_effective_source(custom_sources=custom_sources, select=False)
    if component_name is not None:
        units = units.filter(translation__component__name=component_name)
    if check_id == "inconsistent":
        fields: tuple[str, ...] = (
            "translation__plural_id",
            "check_source_language",
            "check_source",
            "context",
        )
        if custom_sources:
            fields += (
                "check_source_number",
                "check_source_formula",
                "check_source_type",
            )
        else:
            fields += ("id_hash",)
        if get_propagation_scope(project) == "component_name":
            fields += ("translation__component__name",)
        scope_units = (
            Unit.objects.exclude_blocked(custom_sources=custom_sources)
            .filter(
                propagation_filter(project, "translation__component__", component_name),
                translation__component__allow_translation_propagation=True,
            )
            .with_effective_source(custom_sources=custom_sources)
        )
        matching = _inconsistent_visible_unit_ids(
            scope_units, fields, selected_project_id=project.pk
        )
        matching_ids = set().union(*matching.values()) if matching else set()
        return units.exclude(pk__in=matching_ids)
    condition = propagated_peer_condition(
        project, check_id, custom_sources=custom_sources
    )
    return units.annotate(has_visible_peer=condition).filter(
        Q(has_visible_peer=False)
        | Q(translation__component__allow_translation_propagation=False)
    )


def _iter_reused_custom_units(
    source_units: UnitQuerySet, plural_fields: tuple[str, ...]
) -> Iterable[Unit]:
    """Verify grouped effective sources without a peer lookup for every unit."""
    fields = (
        "target",
        "translation__plural_id",
        "check_source_language",
        *plural_fields,
    )
    candidates = (
        source_units.filter(translation__plural__number__gt=1)
        .order_by()
        .annotate(target_hash=MD5(Lower("target")))
        .values(*fields, "target_hash")
        .alias(first_source=Min("check_source"), last_source=Max("check_source"))
        .exclude(first_source=F("last_source"))
        .order_by("target_hash", *fields)
    )
    valid_groups = 0
    with closing(candidates.iterator(chunk_size=100)) as rows:
        for page in batched(rows, 100):
            query = Q()
            for match in page:
                query |= Q(
                    target=match["target"],
                    target__lower__md5=match["target_hash"],
                    **{field: match[field] for field in fields if field != "target"},
                )
            visible = _reused_visible_unit_ids(source_units.filter(query), fields)
            matching_ids = set().union(*visible.values()) if visible else set()
            if not matching_ids:
                continue
            matched_units = {
                unit.pk: unit
                for unit in source_units.filter(pk__in=matching_ids)
                .prefetch()
                .prefetch_bulk()
            }
            for match in page:
                ids = visible.get(tuple(match[field] for field in fields), set())
                if ids:
                    for unit_id in sorted(ids):
                        yield matched_units[unit_id]
                    valid_groups += 1
                    if valid_groups == 20:
                        return


class PluralsCheck(TargetCheck):
    """Check for incomplete plural forms."""

    check_id = "plurals"
    name = gettext_lazy("Missing plurals")
    description = gettext_lazy("Some plural forms are untranslated.")

    def should_skip(self, unit: Unit):
        if unit.translation.component.is_multivalue:
            return True
        return super().should_skip(unit)

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        # Required target forms are independent of the effective source's forms.
        if len(targets) <= 1:
            return False
        # Is at least something translated?
        if targets == len(targets) * [""]:
            return False
        # Check for empty translation
        return "" in targets

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False


class SamePluralsCheck(TargetCheck):
    """Check for same plural forms."""

    check_id = "same-plurals"
    name = gettext_lazy("Same plurals")
    description = gettext_lazy("Some plural forms are translated in the same way.")

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        if unit.has_multiple_values(sources, targets):
            return False
        # Is this plural?
        if len(sources) == 1 or len(targets) == 1:
            return False
        if not targets or not targets[0]:
            return False
        return len(set(targets)) == 1

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False


def _has_visible_target_conflict(
    unit: Unit,
    source_key: tuple[object, ...],
    buckets: dict[tuple[object, ...], tuple[set[str], set[str]]],
) -> bool:
    index = 0 if unit.state >= STATE_TRANSLATED else 1
    keys: tuple[tuple[object, ...], ...] = ((source_key, None),)
    if unit.translation.component.restricted:
        keys += ((source_key, unit.translation.component_id),)
    return any(
        target != unit.target
        for key in keys
        for target in buckets.get(key, (set(), set()))[index]
    )


class ConsistencyCheck(TargetCheck, BatchCheckMixin):
    """Check for inconsistent translations."""

    check_id = "inconsistent"
    name = gettext_lazy("Inconsistent")
    description = gettext_lazy(
        "This string has more than one translation in its propagation group "
        "or is untranslated in some components."
    )
    ignore_untranslated = False
    propagates = "source"
    batch_project_wide = True
    skip_suggestions = True

    def evaluate_propagated(self, units: UnitQuerySet) -> Iterable[tuple[Unit, bool]]:
        if "workspace_propagation" in units.query.annotations:
            yield from evaluate_workspace_checks(units, self)
            return
        public_targets = set()
        public_translated_targets = set()
        restricted_targets: dict[int, set[str]] = defaultdict(set)
        restricted_translated_targets: dict[int, set[str]] = defaultdict(set)
        for target, state, component_id, restricted in units.values_list(
            "target",
            "state",
            "translation__component_id",
            "translation__component__restricted",
        ):
            if restricted:
                restricted_targets[component_id].add(target)
                if state >= STATE_TRANSLATED:
                    restricted_translated_targets[component_id].add(target)
            else:
                public_targets.add(target)
                if state >= STATE_TRANSLATED:
                    public_translated_targets.add(target)
        for unit in units.iterator(chunk_size=500):
            component = unit.translation.component
            if unit.translated:
                others = (
                    public_targets | restricted_targets[component.pk]
                    if component.restricted
                    else public_targets
                )
            else:
                others = (
                    public_translated_targets
                    | restricted_translated_targets[component.pk]
                    if component.restricted
                    else public_translated_targets
                )
            yield (
                unit,
                (
                    self.applies_to_propagated_unit(unit)
                    and not self.ignore_state(unit)
                    and not self.should_skip(unit)
                    and (len(others) > 1 or bool(others and unit.target not in others))
                ),
            )

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        component = unit.translation.component
        if not component.allow_translation_propagation:
            return False

        # Use last result if checks are batched
        if component.batch_checks:
            return self.handle_batch(unit, component)

        others = unit.propagated_units.filter_restricted_peers(unit).exclude(
            target=unit.target
        )
        if not unit.translated:
            # Look only for translated units
            others = others.filter(state__gte=STATE_TRANSLATED)
        return others.exists()

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False

    def check_component(self, component: Component) -> Iterable[Unit]:
        if workspace_propagation(component.project):
            return workspace_check_units(component, self.check_id)

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Translation, Unit

        custom_sources = bool(component.project.translation_parent_language_ids)
        translation_groups: dict[tuple[int, int | None], list[int]] = defaultdict(list)
        for translation_id, plural_id, source_language_id in Translation.objects.filter(
            component__project=component.project,
            component__allow_translation_propagation=True,
        ).values_list("id", "plural_id", "component__source_language_id"):
            # Effective source languages can vary within a translation. Canonical
            # languages can be partitioned here without joining the aggregate query.
            key = (plural_id, None if custom_sources else source_language_id)
            translation_groups[key].append(translation_id)

        fields = (
            (
                "check_source",
                "context",
                "check_source_language",
                "check_source_number",
                "check_source_formula",
                "check_source_type",
            )
            if custom_sources
            else ("id_hash", "check_source_language")
        )
        # Select only groups with an accessible conflicting peer before limiting.
        # This keeps rejected restricted-only groups out of the bounded result.
        if custom_sources:
            match_rows = project_custom_source_matches(component.project)
        else:
            match_rows = cast(
                "list[dict[str, object]]",
                project_batch_matches(component.project, "inconsistent"),
            )

        found: list[Unit] = []
        valid_groups = 0
        for match_batch in batched(match_rows, 100):
            query = Q()
            if custom_sources:
                for match in match_batch:
                    query |= Q(
                        translation_id__in=translation_groups[
                            cast("int", match["plural_id"]), None
                        ],
                        translation__language_id=match["language_id"],
                        **{field: match[field] for field in fields},
                    )
                result = (
                    Unit.objects.exclude_blocked()
                    .with_effective_source()
                    .filter(query)
                    .prefetch()
                    .prefetch_bulk()
                )
            else:
                id_hashes_by_group: dict[tuple[int, int], list[int]] = defaultdict(list)
                for match in match_batch:
                    id_hashes_by_group[
                        cast("int", match["plural_id"]),
                        cast("int", match["check_source_language"]),
                    ].append(cast("int", match["id_hash"]))
                for group_key, id_hashes in id_hashes_by_group.items():
                    query |= Q(
                        translation_id__in=translation_groups[group_key],
                        id_hash__in=id_hashes,
                    )
                result = Unit.objects.filter(query).prefetch().prefetch_bulk()

            target_buckets: dict[tuple[object, ...], tuple[set[str], set[str]]] = (
                defaultdict(lambda: (set(), set()))
            )
            candidates: dict[tuple, list[Unit]] = defaultdict(list)
            for unit in result:
                source_key: tuple
                if custom_sources:
                    source_key = (
                        unit.translation.language_id,
                        unit.translation.plural_id,
                        unit.check_source,
                        unit.context,
                        unit.check_source_language,
                        unit.check_source_number,
                        unit.check_source_formula,
                        unit.check_source_type,
                    )
                else:
                    source_key = (
                        unit.translation.plural_id,
                        unit.translation.component.source_language_id,
                        unit.id_hash,
                    )
                peer = unit.translation.component
                bucket = target_buckets[
                    source_key, peer.pk if peer.restricted else None
                ]
                if len(bucket[0]) < 2:
                    bucket[0].add(unit.target)
                if unit.state >= STATE_TRANSLATED and len(bucket[1]) < 2:
                    bucket[1].add(unit.target)
                candidates[source_key].append(unit)

            for match in match_batch:
                source_key = (
                    (
                        match["language_id"],
                        match["plural_id"],
                        *(match[field] for field in fields),
                    )
                    if custom_sources
                    else (
                        match["plural_id"],
                        match["check_source_language"],
                        match["id_hash"],
                    )
                )
                eligible = [
                    unit
                    for unit in candidates[source_key]
                    if _has_visible_target_conflict(unit, source_key, target_buckets)
                ]
                if eligible:
                    found.extend(eligible)
                    valid_groups += 1
                    if valid_groups == 100:
                        return found
        return found


class ReusedCheck(TargetCheck, BatchCheckMixin):
    """
    Check for reused translations.

    This is skipped for languages with a single plural form as that causes too
    many false positives, see https://github.com/WeblateOrg/weblate/issues/9450
    """

    check_id = "reused"
    name = gettext_lazy("Reused translation")
    description = gettext_lazy("Different strings are translated the same.")
    propagates = "target"
    batch_project_wide = True
    skip_suggestions = True
    version_added = "4.18"

    def evaluate_propagated(self, units: UnitQuerySet) -> Iterable[tuple[Unit, bool]]:
        if "workspace_propagation" in units.query.annotations:
            yield from evaluate_workspace_checks(units, self)
            return
        source_field = (
            "check_source" if "check_source" in units.query.annotations else "source"
        )
        units = units.annotate(
            propagated_source=F(source_field),
            propagated_source_folded=Lower(source_field),
        )
        public_sources = set()
        public_folded_sources = set()
        restricted_sources: dict[int, set[str]] = defaultdict(set)
        restricted_folded_sources: dict[int, set[str]] = defaultdict(set)
        for source, folded, component_id, restricted in units.filter(
            state__gte=STATE_TRANSLATED
        ).values_list(
            "propagated_source",
            "propagated_source_folded",
            "translation__component_id",
            "translation__component__restricted",
        ):
            if restricted:
                restricted_sources[component_id].add(source)
                restricted_folded_sources[component_id].add(folded)
            else:
                public_sources.add(source)
                public_folded_sources.add(folded)
        for unit in units.iterator(chunk_size=500):
            component = unit.translation.component
            if unit.translation.language.is_case_sensitive():
                distinct_sources = (
                    public_sources | restricted_sources[component.pk]
                    if component.restricted
                    else public_sources
                )
                source = unit.propagated_source
            else:
                distinct_sources = (
                    public_folded_sources | restricted_folded_sources[component.pk]
                    if component.restricted
                    else public_folded_sources
                )
                source = unit.propagated_source_folded
            yield (
                unit,
                (
                    self.applies_to_propagated_unit(unit)
                    and not self.ignore_state(unit)
                    and not self.should_skip(unit)
                    and (
                        len(distinct_sources) > 1
                        or bool(distinct_sources and source not in distinct_sources)
                    )
                ),
            )

    def should_skip(self, unit: Unit):
        if unit.translation.plural.number <= 1 or not any(unit.get_target_plurals()):
            return True
        return super().should_skip(unit)

    def check_target_unit(self, sources: list[str], targets: list[str], unit: Unit):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        translation = unit.translation
        component = translation.component

        if not component.allow_translation_propagation:
            return False

        # Use last result if checks are batched
        if component.batch_checks:
            return self.handle_batch(unit, component)

        return Unit.objects.same_target(unit).exists()

    def get_description(self, check_obj: Check):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        other_sources = (
            Unit.objects.same_target(check_obj.unit)
            .values_list(F("check_source"), flat=True)
            .distinct()
        )

        return format_html(
            "{} {}",
            ngettext(
                "Other source string:", "Other source strings:", len(other_sources)
            ),
            format_html_join_comma(
                "{}", ((gettext("“%s”") % source,) for source in other_sources)
            ),
        )

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False

    def check_component(self, component: Component) -> Iterable[Unit]:
        if workspace_propagation(component.project):
            yield from workspace_check_units(component, self.check_id)
            return

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        custom_sources = bool(component.project.translation_parent_language_ids)
        units = Unit.objects.exclude_blocked(custom_sources=custom_sources).filter(
            translation__component__project=component.project,
            translation__component__allow_translation_propagation=True,
            state__gte=STATE_TRANSLATED,
        )
        # Lower has no effect here, but we want to utilize index
        source_units = units.with_effective_source(
            custom_sources=custom_sources
        ).exclude(target__lower__md5=MD5(Value("")))

        # List strings with different sources
        # Limit this to 20 strings, otherwise the resulting query is too slow
        # Use ordering to make the limit deterministic
        if custom_sources:
            yield from _iter_reused_custom_units(
                source_units,
                ("check_source_number", "check_source_formula", "check_source_type"),
            )
            return
        match_rows = project_batch_matches(component.project, "reused")

        valid_groups = 0
        for match_batch in batched(match_rows, 20):
            result = (
                source_units.filter(
                    reduce(
                        lambda x, y: (
                            x
                            | (
                                Q(target__lower__md5=MD5(Lower(Value(y["target"]))))
                                & Q(target=y["target"])
                                & Q(translation__plural_id=y["plural_id"])
                                & Q(check_source_language=y["check_source_language"])
                            )
                        ),
                        match_batch,
                        Q(),
                    )
                )
                .prefetch()
                .prefetch_bulk()
            )

            # Keep the same visibility boundary as same_target().
            public: dict[tuple, set[str]] = defaultdict(set)
            restricted: dict[tuple, set[str]] = defaultdict(set)
            public_folded: dict[tuple, set[str]] = defaultdict(set)
            restricted_folded: dict[tuple, set[str]] = defaultdict(set)
            candidates: dict[tuple, list[Unit]] = defaultdict(list)
            for unit in result:
                peer = unit.translation.component
                key = (
                    unit.translation.plural_id,
                    unit.effective_source_language.pk,
                    unit.target,
                )
                source = unit.effective_source
                if peer.restricted:
                    restricted[key, peer.pk].add(source)
                    restricted_folded[key, peer.pk].add(source.lower())
                else:
                    public[key].add(source)
                    public_folded[key].add(source.lower())
                candidates[key].append(unit)

            for match in match_batch:
                key = (
                    match["plural_id"],
                    match["check_source_language"],
                    match["target"],
                )
                eligible = []
                for unit in candidates[key]:
                    peer = unit.translation.component
                    if unit.translation.language.is_case_sensitive():
                        sources = (
                            public[key] | restricted[key, peer.pk]
                            if peer.restricted
                            else public[key]
                        )
                    else:
                        sources = (
                            public_folded[key] | restricted_folded[key, peer.pk]
                            if peer.restricted
                            else public_folded[key]
                        )
                    if len(sources) > 1:
                        eligible.append(unit)
                if eligible:
                    yield from eligible
                    valid_groups += 1
                    if valid_groups == 20:
                        return


class TranslatedCheck(TargetCheck, BatchCheckMixin):
    """Check for inconsistent translations."""

    check_id = "translated"
    name = gettext_lazy("Has been translated")
    description = gettext_lazy("This string has been translated in the past.")
    ignore_untranslated = False
    skip_suggestions = True

    SOURCE_ACTIONS: ClassVar[set[ActionEvents]] = {
        ActionEvents.SOURCE_CHANGE,
        ActionEvents.MARKED_EDIT,
    }

    TRACK_ACTIONS: ClassVar[set[ActionEvents]] = ACTIONS_REVERTABLE | SOURCE_ACTIONS

    def get_description(self, check_obj):
        unit = check_obj.unit
        target = self.check_target_unit(
            unit.get_effective_source_plurals(), unit.get_target_plurals(), unit
        )
        if not target:
            return super().get_description(check_obj)
        return gettext('Previous translation was "%s".') % target

    def should_skip_change(self, change: Change, unit: Unit) -> bool:
        # Skip translation entries adding needs editing string
        return change.details.get("state", STATE_TRANSLATED) < STATE_TRANSLATED

    def should_break_changes(self, change: Change) -> bool:
        # Stop changes processing on source string change or on
        # intentional marking as needing edit
        return change.action in self.SOURCE_ACTIONS

    def check_target_unit(  # type: ignore[override]
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> Literal[False] | str:
        # TODO: this is type annotation hack, instead the check should have a proper return type
        if unit.translated:
            return False

        component = unit.translation.component

        if component.batch_checks:
            if self.handle_batch(unit, component):
                # This needs to be true-ish value
                return "present"
            return False

        changes = unit.change_set.filter(action__in=self.TRACK_ACTIONS).order()

        for change in changes:
            if self.should_break_changes(change):
                break
            if self.should_skip_change(change, unit):
                continue
            if change.target and change.target != unit.target:
                return change.target

        return False

    def check_single(self, source: str, target: str, unit: Unit) -> bool:
        """Target strings are checked in check_target_unit."""
        return False

    def get_fixup(self, unit: Unit) -> Iterable[FixupType] | None:
        target = self.check_target_unit(
            unit.get_effective_source_plurals(), unit.get_target_plurals(), unit
        )
        if not target:
            return None
        return [("plurals", split_plural(target))]

    def check_component(self, component: Component) -> Iterable[Unit]:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Change, Unit

        units = (
            Unit.objects.filter(
                Exists(
                    Change.objects.filter(
                        unit=OuterRef("pk"), action__in=self.TRACK_ACTIONS
                    )
                ),
                translation__component=component,
                state__lt=STATE_TRANSLATED,
            )
            .prefetch_related(
                Prefetch(
                    "change_set",
                    queryset=Change.objects.filter(
                        action__in=self.TRACK_ACTIONS
                    ).order(),
                    to_attr="recent_consistency_changes",
                )
            )
            .prefetch()
            .prefetch_bulk()
        )

        for unit in units:
            for change in unit.recent_consistency_changes:
                if self.should_break_changes(change):
                    break
                if self.should_skip_change(change, unit):
                    continue
                if change.target:
                    yield unit
                    break
