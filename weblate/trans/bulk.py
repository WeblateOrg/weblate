# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, prefetch_related_objects
from django.utils.translation import gettext, ngettext

from weblate.checks.ai import evaluation_fingerprint
from weblate.checks.flags import Flags, FlagsValidator
from weblate.checks.tasks import coalesce_propagated_check_refreshes
from weblate.trans.actions import ActionEvents
from weblate.trans.autofixes import fix_target
from weblate.trans.models import Change, Component, Unit
from weblate.trans.models.component import component_settings_lookups
from weblate.trans.models.pending import PendingUnitChange
from weblate.trans.models.source import propagate_parent_change, source_operation
from weblate.trans.validators import (
    MAX_TRANSLATION_ALTERNATIVES,
    MAX_TRANSLATION_TOTAL_LENGTH,
    TranslationTextTooLongError,
    get_translation_text_max_length,
    is_autofixed_text_too_long,
    is_translation_text_change_too_long,
)
from weblate.utils.bulk_regex import regex_session, replace_regex, validate_regex
from weblate.utils.hash import calculate_json_fingerprint
from weblate.utils.search_budget import with_search_budget
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_TRANSLATED,
    StringState,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

    from django.db.models import QuerySet

    from weblate.addons.ai import EvaluatedUnitSnapshot
    from weblate.auth.models import User
    from weblate.trans.models import Label, Project
    from weblate.trans.models.unit import UnitQuerySet

BULK_EDIT_PREVIEW_LIMIT = 250
BULK_EDIT_MAX_UNITS = 20_000

EDITABLE_STATES = {
    STATE_FUZZY,
    STATE_NEEDS_REWRITING,
    STATE_NEEDS_CHECKING,
    STATE_TRANSLATED,
    STATE_APPROVED,
}


def exclude_stale_evaluations(
    units: UnitQuerySet,
    snapshots: dict[int, EvaluatedUnitSnapshot],
) -> UnitQuerySet:
    """
    Lock and retain targets whose evaluated target and source are unchanged.

    This deliberately guarantees only that the target and source content used by
    AI quality evaluation still match immediately before approval. It does not
    hold locks during the provider request or version every mutable prompt input.
    """
    from weblate.addons.ai import evaluation_snapshot  # ruff: ignore[import-outside-top-level]

    selected_ids = set(
        units.exclude(pk=F("source_unit_id")).values_list("pk", flat=True)
    )
    relevant = {pk: snapshots[pk] for pk in selected_ids & snapshots.keys()}
    locked: dict[int, Unit] = {}
    lock_ids = {
        item_id
        for pk, snapshot in relevant.items()
        for item_id in (pk, snapshot.source_unit_id)
    }
    # Bound each lock query for large result scopes while retaining all acquired
    # row locks until the surrounding bulk-operation transaction commits.
    for chunk in batched(sorted(lock_ids), 1000):
        locked.update(
            (unit.pk, unit)
            for unit in Unit.objects.filter(pk__in=chunk)
            .order_by("pk")
            .select_related("translation")
            .select_for_update()
        )
    valid_ids = {
        pk
        for pk, snapshot in relevant.items()
        if pk in locked
        and snapshot.source_unit_id in locked
        and locked[pk].source_unit_id == snapshot.source_unit_id
        and evaluation_snapshot(locked[pk]).fingerprint == snapshot.unit.fingerprint
        and evaluation_snapshot(locked[snapshot.source_unit_id]).fingerprint
        == snapshot.source_unit.fingerprint
    }
    return units.filter(pk__in=valid_ids)


def exclude_replaced_event_units(
    units: UnitQuerySet, fingerprints: dict[int, str | None]
) -> UnitQuerySet:
    """Keep event targets whose content still matches under row locks."""
    selected = list(
        units.values_list("pk", "source_unit_id", "translation_parent_id").order_by(
            "pk"
        )
    )
    lock_ids = {
        item_id
        for unit_id, source_id, parent_id in selected
        for item_id in (unit_id, source_id, parent_id)
        if item_id is not None
    }
    locked = {
        unit.pk: unit
        for unit in Unit.objects.filter(pk__in=lock_ids)
        .order_by("pk")
        .select_related(
            "translation__language",
            "translation__plural",
            "translation__component__source_language",
        )
        .prefetch_source()
        .select_for_update()
    }
    valid_ids = set()
    for unit_id, source_id, parent_id in selected:
        if (
            unit_id not in locked
            or (source_id is not None and source_id not in locked)
            or (parent_id is not None and parent_id not in locked)
            or locked[unit_id].source_unit_id != source_id
            or locked[unit_id].translation_parent_id != parent_id
            or fingerprints.get(unit_id) is None
        ):
            continue
        if parent_id is not None:
            locked[unit_id].translation_parent = locked[parent_id]
        if fingerprints[unit_id] == evaluation_fingerprint(locked[unit_id]):
            valid_ids.add(unit_id)
    return units.filter(pk__in=valid_ids)


def preview_fingerprint(unit: Unit) -> str:
    """Identify the content and state a bulk edit preview was calculated from."""
    return calculate_json_fingerprint(
        {
            "source": unit.source,
            "effective_source": unit.effective_source,
            "target": unit.target,
            "state": unit.state,
        }
    )


def exclude_changed_since_preview(
    units: Iterable[Unit],
    fingerprints: dict[int, str],
    changed_unit_ids: set[int] | None,
    locked_units: Mapping[int, Unit],
) -> Iterator[Unit]:
    """
    Retain locked strings still having the content shown in the confirmed preview.

    The confirmation covers the previewed text only, so a string edited after
    the preview is left unchanged instead of being replaced or approved unseen.
    """
    for unit in units:
        if unit.translation_parent_id is not None:
            parent = locked_units.get(unit.translation_parent_id)
            if parent is None:
                if changed_unit_ids is not None:
                    changed_unit_ids.add(unit.pk)
                continue
            unit.translation_parent = parent
        if fingerprints.get(unit.pk) == preview_fingerprint(unit):
            yield unit
        elif changed_unit_ids is not None:
            changed_unit_ids.add(unit.pk)


@dataclass
class BulkReplacement:
    search: str = ""
    replacement: str = ""
    search_type: str = "text"
    prepared: dict[str, str] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        if self.search_type not in {"text", "regex"}:
            raise ValidationError(gettext("Invalid search type."))
        if not self.search and self.replacement:
            raise ValidationError(gettext("Enter a search string to replace."))
        if self.search and self.search_type == "regex":
            validate_regex(self.search, self.replacement)

    def prepare(self, units: list[Unit]) -> None:
        self.prepared.clear()
        if not self.search or self.search_type != "regex":
            return
        values = [value for unit in units for value in unit.get_target_plurals()]
        results = replace_regex(self.search, self.replacement, values)
        self.prepared.update(zip(values, results, strict=True))

    def replace(
        self,
        value: str,
        *,
        max_length: int | None = None,
    ) -> str:
        if not self.search:
            return value
        if self.search_type == "text":
            if self.search == self.replacement:
                return value
            if max_length is not None:
                occurrences = value.count(self.search)
                result_length = len(value) + occurrences * (
                    len(self.replacement) - len(self.search)
                )
                # Do not expand oversized text to compare it with stored
                # alternatives; the comparison itself can be unbounded work.
                if occurrences and result_length > max_length:
                    raise TranslationTextTooLongError
            return value.replace(self.search, self.replacement)
        if value in self.prepared:
            return self.prepared[value]
        return replace_regex(self.search, self.replacement, [value])[0]


@dataclass
class BulkUnitEdit:
    unit: Unit
    target: list[str] | None = None
    # Target before autofixes, validated and stored like an editor submission
    submitted_target: list[str] | None = None
    state: int | None = None
    enforced_check: bool = False
    source_flags: str | None = None
    translation_flags: str | None = None
    add_labels: set[int] = field(default_factory=set)
    remove_labels: set[int] = field(default_factory=set)
    # The text change was skipped as the result exceeds the length limit
    too_long: bool = False

    @property
    def state_label(self) -> str:
        return str(StringState(self.state).label) if self.state is not None else ""

    @property
    def changed(self) -> bool:
        return (
            self.state is not None
            or self.source_flags is not None
            or self.translation_flags is not None
            or bool(self.add_labels or self.remove_labels)
        )


def get_bulk_too_long_message(count: int, *, preview: bool = False) -> str:
    if preview:
        return (
            ngettext(
                "%d string will be left unchanged because the edited text "
                "would be too long.",
                "%d strings will be left unchanged because the edited text "
                "would be too long.",
                count,
            )
            % count
        )
    return (
        ngettext(
            "%d string was left unchanged because the edited text would be too long.",
            "%d strings were left unchanged because the edited text would be too long.",
            count,
        )
        % count
    )


def get_bulk_changed_message(count: int) -> str:
    return (
        ngettext(
            "%d string was left unchanged because it changed after the preview.",
            "%d strings were left unchanged because they changed after the preview.",
            count,
        )
        % count
    )


def changed_flags(unit: Unit, add: str | Flags, remove: str | Flags) -> str | None:
    if not add and not remove:
        return None
    flags = unit.get_unit_flags()
    flags.merge(add)
    flags.remove(remove)
    value = flags.format_for_edit()
    return value if value != unit.extra_flags else None


def allowed_changed_flags(
    unit: Unit,
    user: User | None,
    add: str | Flags,
    remove: str | Flags,
    *,
    enforce_permissions: bool,
) -> str | None:
    """Apply permitted flag changes without dropping unrelated bulk edits."""
    value = changed_flags(unit, add, remove)
    if (
        value is not None
        and enforce_permissions
        and user is not None
        and not unit.can_set_extra_flags(user, value)
    ):
        flags = Flags(value)
        flags.remove("terminology")
        value = flags.format_for_edit()
        if value == unit.extra_flags:
            return None
    return value


def can_bulk_edit_target(
    unit: Unit, user: User | None, target_state: int, *, enforce_permissions: bool
) -> bool:
    return bool(
        not unit.readonly
        and (
            not enforce_permissions
            or (
                user is not None
                and user.has_perm("unit.edit", unit)
                and user.has_perm(
                    "unit.bulk_edit",
                    unit.translation.component if unit.is_source else unit,
                )
                and (
                    target_state != STATE_APPROVED or user.has_perm("unit.review", unit)
                )
            )
        )
    )


def plan_bulk_units(
    units: Iterable[Unit],
    planner: Callable[[Unit], BulkUnitEdit],
    replacement: BulkReplacement,
    user: User | None,
    target_state: int,
    *,
    enforce_permissions: bool,
) -> Iterator[BulkUnitEdit]:
    """Prepare regex results in bounded batches, retaining per-unit eligibility."""
    for chunk in batched(units, BULK_EDIT_PREVIEW_LIMIT):
        if (
            replacement.search
            and replacement.search_type == "regex"
            and target_state != STATE_EMPTY
        ):
            replacement.prepare(
                [
                    unit
                    for unit in chunk
                    if can_bulk_edit_target(
                        unit,
                        user,
                        target_state,
                        enforce_permissions=enforce_permissions,
                    )
                ]
            )
        try:
            for unit in chunk:
                yield planner(unit)
        finally:
            replacement.prepared.clear()


def get_bulk_target(
    unit: Unit, target_state: int, replacement: BulkReplacement
) -> tuple[list[str], int, bool]:
    """Prepare submitted text, normalizing empty alternatives as Unit.translate()."""
    old_target = unit.get_target_plurals()
    target = old_target
    state = unit.state
    if target_state == STATE_EMPTY:
        if not unit.is_source:
            target = [""] * len(old_target)
            state = STATE_EMPTY
    else:
        max_length = get_translation_text_max_length(unit)
        if (
            unit.translation.component.is_multivalue
            and replacement.search_type == "text"
            and replacement.search
            and replacement.search != replacement.replacement
        ):
            # A large number of individually acceptable replacements can still
            # allocate an oversized aggregate before validation sees it.
            length_delta = len(replacement.replacement) - len(replacement.search)
            projected_total = 0
            projected_count = 0
            changed = False
            for value in old_target:
                occurrences = value.count(replacement.search)
                changed |= bool(occurrences)
                projected_length = len(value) + occurrences * length_delta
                if projected_length:
                    projected_count += 1
                    projected_total += projected_length
            if changed and (
                projected_count > MAX_TRANSLATION_ALTERNATIVES
                or projected_total > MAX_TRANSLATION_TOTAL_LENGTH
            ):
                return old_target, unit.state, True
        try:
            target = [
                replacement.replace(value, max_length=max_length)
                for value in old_target
            ]
        except TranslationTextTooLongError:
            return old_target, unit.state, True
        if target_state != -1 and (unit.state in EDITABLE_STATES or any(target)):
            state = target_state
    if target != old_target and unit.translation.component.is_multivalue:
        target = [value for value in target if value] or [""]
    if target != old_target and is_translation_text_change_too_long(
        unit, target, old_target
    ):
        return old_target, unit.state, True
    return target, state, False


def plan_bulk_unit(
    unit: Unit,
    user: User | None,
    *,
    target_state: int,
    enforced_checks: frozenset[str],
    replacement: BulkReplacement,
    add_flags: str | Flags,
    remove_flags: str | Flags,
    add_translation_flags: str | Flags,
    remove_translation_flags: str | Flags,
    add_labels: set[int],
    remove_labels: set[int],
    enforce_permissions: bool,
) -> BulkUnitEdit:
    """Calculate a candidate's changes without storing anything."""
    edit = BulkUnitEdit(unit)
    component = unit.translation.component
    trusted = not enforce_permissions
    if can_bulk_edit_target(
        unit, user, target_state, enforce_permissions=enforce_permissions
    ):
        old_target = unit.get_target_plurals()
        target, state, edit.too_long = get_bulk_target(unit, target_state, replacement)
        submitted_target = target
        if target != old_target:
            if not unit.translation.is_template:
                target, _fixups = fix_target(target, unit)
                if is_autofixed_text_too_long(unit, target, submitted_target):
                    edit.too_long = True
                    target = old_target
                    state = unit.state
            if not any(target):
                if unit.is_source:
                    target = old_target
                else:
                    state = STATE_EMPTY
            elif state == STATE_EMPTY:
                state = STATE_TRANSLATED
            state = unit.state if edit.too_long else state
        if (
            target == old_target
            and target_state >= STATE_TRANSLATED
            and not edit.too_long
        ):
            enforced_state = unit.state_with_enforced_checks(state, enforced_checks)
            edit.enforced_check = enforced_state != state
            state = enforced_state
        if target != old_target or state != unit.state:
            if target != old_target:
                edit.target = target
                edit.submitted_target = submitted_target
            edit.state = state

    if trusted or (
        user is not None
        and user.has_perm("source.edit", unit.source_unit.translation)
        and user.has_perm("unit.bulk_edit", component)
    ):
        source = unit.source_unit
        if trusted or (
            user is not None and user.has_perm("meta:unit.flag", source.translation)
        ):
            edit.source_flags = allowed_changed_flags(
                source,
                user,
                add_flags,
                remove_flags,
                enforce_permissions=enforce_permissions,
            )
        if add_labels or remove_labels:
            current = {label.pk for label in source.labels.all()}
            # Removing wins, matching the existing add-then-remove behavior.
            edit.add_labels = add_labels - current - remove_labels
            edit.remove_labels = current & remove_labels
    if not unit.is_source and (
        trusted
        or (
            user is not None
            and user.has_perm("meta:unit.flag", unit.translation)
            and user.has_perm("unit.bulk_edit", unit)
        )
    ):
        edit.translation_flags = allowed_changed_flags(
            unit,
            user,
            add_translation_flags,
            remove_translation_flags,
            enforce_permissions=enforce_permissions,
        )
    return edit


def lock_bulk_sources(units: UnitQuerySet) -> None:
    """Serialize source metadata changes before locking any sibling targets."""
    list(
        Unit.objects.filter(pk__in=units.values_list("source_unit_id", flat=True))
        .order_by("pk")
        .select_for_update()
        .values_list("pk", flat=True)
    )


def apply_bulk_translation_flags(
    user: User,
    component: Component,
    edits: list[BulkUnitEdit],
    changed_ids: set[int],
    changed_sources: set[int],
    *,
    enforce_permissions: bool,
) -> bool:
    """Read current source flags and unit state after all source metadata edits."""
    flags = {
        edit.unit.pk: edit.translation_flags
        for edit in edits
        if edit.translation_flags is not None
    }
    updated = False
    for unit in (
        Unit.objects.filter(pk__in=flags)
        .order_by("pk")
        .select_for_update()
        .prefetch()
        .prefetch_bulk()
        .iterator(chunk_size=BULK_EDIT_PREVIEW_LIMIT)
    ):
        unit.translation.component = component
        unit.is_batch_update = True
        unit.update_extra_flags(
            flags[unit.pk], user, enforce_permissions=enforce_permissions
        )
        changed_ids.add(unit.pk)
        changed_sources.add(unit.source_unit_id or unit.pk)
        updated = True
    return updated


@regex_session()
@with_search_budget
# ruff: ignore[complex-structure, too-many-parameters, too-many-statements, too-many-locals, too-many-branches]
def bulk_perform(
    user: User | None,
    unit_set: UnitQuerySet,
    *,
    query: str,
    target_state: int | str,
    add_flags: str | Flags,
    remove_flags: str | Flags,
    add_labels: QuerySet[Label],
    remove_labels: QuerySet[Label],
    project: Project | None,
    enforce_permissions: bool = True,
    components: QuerySet[Component] | list[Component] | None = None,
    add_translation_flags: str | Flags = "",
    remove_translation_flags: str | Flags = "",
    search: str = "",
    replacement: str = "",
    search_type: str = "text",
    affected_unit_ids: set[int] | None = None,
    affected_source_unit_ids: set[int] | None = None,
    expected_unit_snapshots: dict[int, EvaluatedUnitSnapshot] | None = None,
    expected_unit_fingerprints: dict[int, str | None] | None = None,
    affected_unit_fingerprints: dict[int, str] | None = None,
    preview: list[BulkUnitEdit] | None = None,
    progress: Callable[[int, int, int], None] | None = None,
    too_long_unit_ids: set[int] | None = None,
    preview_fingerprints: dict[int, str] | None = None,
    changed_unit_ids: set[int] | None = None,
) -> int:
    if user is None:
        msg = "Bulk edits require an explicit actor."
        raise ValueError(msg)
    matching = unit_set.search(
        query,
        project=project,
        user=user,
        enforce_contributor_permissions=enforce_permissions,
    )
    target_state = int(target_state)
    if target_state not in EDITABLE_STATES | {-1, STATE_EMPTY}:
        raise ValidationError(gettext("Invalid target state."))
    text_edit = BulkReplacement(search, replacement, search_type)
    if search and target_state == STATE_EMPTY:
        raise ValidationError(
            gettext("Choose either replacement or clearing translations.")
        )
    planner = partial(
        plan_bulk_unit,
        user=user,
        target_state=target_state,
        replacement=text_edit,
        add_flags=FlagsValidator(add_flags),
        remove_flags=FlagsValidator(remove_flags),
        add_translation_flags=FlagsValidator(add_translation_flags),
        remove_translation_flags=FlagsValidator(remove_translation_flags),
        add_labels={label.pk for label in add_labels},
        remove_labels={label.pk for label in remove_labels},
        enforce_permissions=enforce_permissions,
    )
    # Keep the complete selection stable, and exclude it from propagation so
    # each selected target is transformed independently exactly once.
    selected = list(
        matching.order_by("pk")
        .values_list("pk", flat=True)
        .distinct()[: BULK_EDIT_MAX_UNITS + 1]
    )
    if len(selected) > BULK_EDIT_MAX_UNITS:
        raise ValidationError(
            gettext(
                "Bulk edits are limited to %(limit)d strings. Narrow the search query."
            )
            % {"limit": BULK_EDIT_MAX_UNITS}
        )
    selected_ids = set(selected)
    if components is None:
        components = Component.objects.filter(
            pk__in=Unit.objects.filter(pk__in=selected_ids).values_list(
                "translation__component_id", flat=True
            )
        )
    if target_state >= STATE_TRANSLATED:
        components = list(components)
        prefetch_related_objects(components, *component_settings_lookups(defer=True))
    preview_count = 0
    changed_ids: set[int] = set()
    changed_sources: set[int] = set()
    processed_count = 0
    if progress is not None:
        progress(0, len(selected_ids), 0)
    batch_transaction = (
        coalesce_propagated_check_refreshes
        if search and preview is None
        else transaction.atomic
    )
    for component in components:
        component_planner = partial(
            planner,
            enforced_checks=(
                frozenset(component.effective_enforced_checks)
                if target_state >= STATE_TRANSLATED
                else frozenset()
            ),
        )
        component_ids = list(
            Unit.objects.filter(pk__in=selected_ids, translation__component=component)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        component_changed = False
        processed_sources: set[int] = set()
        if preview is None:
            component.start_batched_checks()
        try:
            for batch_ids in batched(component_ids, BULK_EDIT_PREVIEW_LIMIT):
                with batch_transaction(), source_operation(component):
                    component_units = Unit.objects.filter(
                        pk__in=batch_ids, translation__component=component
                    )
                    if preview is None and (
                        add_flags or remove_flags or add_labels or remove_labels
                    ):
                        lock_bulk_sources(component_units)
                    if (
                        target_state == STATE_APPROVED
                        and expected_unit_snapshots is not None
                    ):
                        component_units = exclude_stale_evaluations(
                            component_units, expected_unit_snapshots
                        )
                    if expected_unit_fingerprints is not None and (
                        target_state in {STATE_APPROVED, STATE_EMPTY} or search
                    ):
                        component_units = exclude_replaced_event_units(
                            component_units, expected_unit_fingerprints
                        )
                    units = component_units.order_by("pk").prefetch().prefetch_bulk()
                    if add_labels or remove_labels:
                        units = units.prefetch_related("source_unit__labels")
                    locked_preview_units: dict[int, Unit] = {}
                    if (
                        preview is None
                        and preview_fingerprints is not None
                        and (target_state != -1 or search)
                    ):
                        parent_ids = set(
                            component_units.exclude(
                                translation_parent_id=None
                            ).values_list("translation_parent_id", flat=True)
                        )
                        lock_ids = set(batch_ids) | parent_ids
                        locked_preview_units = {
                            locked.pk: locked
                            for locked in Unit.objects.filter(pk__in=lock_ids)
                            .order_by("pk")
                            .select_related(
                                "translation__language", "translation__plural"
                            )
                            .select_for_update()
                        }
                    if preview is None and (
                        target_state != -1
                        or search
                        or add_translation_flags
                        or remove_translation_flags
                    ):
                        units = units.select_for_update()
                    current: Iterable[Unit] = units.iterator(
                        chunk_size=BULK_EDIT_PREVIEW_LIMIT
                    )
                    if (
                        preview is None
                        and preview_fingerprints is not None
                        and (target_state != -1 or search)
                    ):
                        current = exclude_changed_since_preview(
                            current,
                            preview_fingerprints,
                            changed_unit_ids,
                            locked_preview_units,
                        )
                    planned = plan_bulk_units(
                        current,
                        component_planner,
                        text_edit,
                        user,
                        target_state,
                        enforce_permissions=enforce_permissions,
                    )
                    if preview is not None:
                        for edit in planned:
                            if edit.too_long and too_long_unit_ids is not None:
                                too_long_unit_ids.add(edit.unit.pk)
                            if edit.changed:
                                preview_count += 1
                                if len(preview) < BULK_EDIT_PREVIEW_LIMIT:
                                    preview.append(edit)
                        continue
                    edits = list(planned)
                    state_updates = []
                    changes = []
                    for edit in edits:
                        unit = edit.unit
                        unit.translation.component = component
                        if edit.too_long and too_long_unit_ids is not None:
                            too_long_unit_ids.add(unit.pk)
                        if edit.state is None:
                            continue
                        if edit.target is not None or target_state == STATE_EMPTY:
                            try:
                                saved = unit.translate(
                                    user,
                                    edit.submitted_target
                                    if edit.submitted_target is not None
                                    else unit.get_target_plurals(),
                                    StringState(edit.state),
                                    author=user,
                                    change_action=ActionEvents.REPLACE
                                    if search
                                    else ActionEvents.BULK_EDIT,
                                    change_details={"explicit_approval": True}
                                    if search and target_state == STATE_APPROVED
                                    else None,
                                    select_for_update=False,
                                    propagation_exclude_ids=selected_ids,
                                )
                            except TranslationTextTooLongError:
                                # The limit changed after planning the edit
                                if too_long_unit_ids is not None:
                                    too_long_unit_ids.add(unit.pk)
                                continue
                            if not saved:
                                continue
                        else:
                            unit.state = edit.state
                            if edit.enforced_check:
                                unit.original_state = unit.state
                            unit.automatically_translated = False
                            changes.append(
                                unit.generate_change(
                                    user,
                                    user,
                                    ActionEvents.ENFORCED_CHECK
                                    if edit.enforced_check
                                    else ActionEvents.BULK_EDIT,
                                    check_new=False,
                                    save=False,
                                )
                            )
                            state_updates.append(unit)
                        changed_ids.add(unit.pk)
                        changed_sources.add(unit.source_unit_id or unit.pk)
                        if affected_unit_fingerprints is not None and (
                            edit.target is not None or target_state == STATE_EMPTY
                        ):
                            affected_unit_fingerprints[unit.pk] = (
                                evaluation_fingerprint(unit)
                            )
                        component_changed = True
                    Unit.objects.bulk_update(
                        state_updates,
                        ["state", "original_state", "automatically_translated"],
                        batch_size=500,
                    )
                    Change.objects.bulk_create(changes, batch_size=500)
                    PendingUnitChange.objects.bulk_create(
                        [
                            PendingUnitChange.store_unit_change(
                                unit=unit, author=user, user=user, save=False
                            )
                            for unit in state_updates
                        ],
                        batch_size=500,
                    )
                    for unit in state_updates:
                        propagate_parent_change(unit.translation, unit.pk, user)
                        if unit.is_source:
                            unit.is_batch_update = True
                            unit.source_unit_save()
                    for edit in edits:
                        unit = edit.unit
                        source = unit.source_unit
                        if source.pk not in processed_sources:
                            processed_sources.add(source.pk)
                            source.translation.component = component
                            source.is_batch_update = True
                            changed = False
                            if edit.source_flags is not None:
                                source.update_extra_flags(
                                    edit.source_flags,
                                    user,
                                    enforce_permissions=enforce_permissions,
                                )
                                changed = True
                            for label_ids, action in (
                                (edit.add_labels, ActionEvents.LABEL_ADD),
                                (edit.remove_labels, ActionEvents.LABEL_REMOVE),
                            ):
                                if not label_ids:
                                    continue
                                labels = list(
                                    source.translation.component.project.label_set.filter(
                                        pk__in=label_ids
                                    )
                                )
                                if action == ActionEvents.LABEL_ADD:
                                    source.labels.add(*labels)
                                else:
                                    source.labels.remove(*labels)
                                for label in labels:
                                    source.change_set.create(
                                        action=action,
                                        user=user,
                                        author=user,
                                        details={"label": label.name},
                                    )
                                changed = True
                            if changed:
                                changed_ids.add(source.pk)
                                changed_sources.add(source.pk)
                                component_changed = True
                    if apply_bulk_translation_flags(
                        user,
                        component,
                        edits,
                        changed_ids,
                        changed_sources,
                        enforce_permissions=enforce_permissions,
                    ):
                        component_changed = True
                processed_count += len(batch_ids)
                if progress is not None:
                    progress(processed_count, len(selected_ids), len(changed_ids))
        finally:
            if preview is None and component_changed:
                component.invalidate_cache()
                component.run_batched_checks()
    if affected_unit_ids is not None:
        affected_unit_ids.update(changed_ids)
    if affected_source_unit_ids is not None:
        affected_source_unit_ids.update(changed_sources)
    return preview_count if preview is not None else len(changed_ids)
