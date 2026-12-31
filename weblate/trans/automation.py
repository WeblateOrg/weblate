# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronous operations shared by add-ons and declarative automation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.db.models import F, Q

from weblate.machinery.base import MachineTranslationError
from weblate.trans.autotranslate import BatchAutoTranslate
from weblate.trans.bulk import bulk_perform
from weblate.trans.models import Unit

if TYPE_CHECKING:
    from weblate.addons.ai import EvaluatedUnitSnapshot
    from weblate.auth.models import User
    from weblate.trans.models import Component
    from weblate.trans.models.unit import UnitQuerySet


@dataclass
class UnitSelection:
    """Runtime-only unit selection; source edits also select their target units."""

    unit_ids: set[int] | None = None
    source_unit_ids: set[int] = field(default_factory=set)
    expand_source_ids: set[int] = field(default_factory=set)
    # Non-None marks an AI-derived scope. Each entry binds an evaluated target
    # to the exact target and source content that may later be approved.
    unit_snapshots: dict[int, EvaluatedUnitSnapshot] | None = None
    # None means no event binding (for example a manual run). A null value for
    # an individual unit means its event text was replaced before scheduling.
    event_fingerprints: dict[int, str | None] | None = None

    def queryset(self, component: Component) -> UnitQuerySet:
        units = Unit.objects.filter(translation__component=component)
        if self.unit_ids is None:
            return units
        selected = Q(pk__in=self.unit_ids)
        if self.expand_source_ids:
            selected |= Q(source_unit_id__in=self.expand_source_ids) & ~Q(
                pk=F("source_unit_id")
            )
        return units.filter(selected)

    def count(self, component: Component) -> int:
        return self.queryset(component).count()


def automatic_translation(
    component: Component,
    settings: dict[str, Any],
    user: User | None,
    *,
    enforce_permissions: bool = True,
    selection: UnitSelection | None = None,
    affected: UnitSelection | None = None,
) -> dict[str, Any]:
    unit_ids = None
    if selection is not None and selection.unit_ids is not None:
        unit_ids = list(
            selection.queryset(component)
            .exclude(pk=F("source_unit_id"))
            .values_list("pk", flat=True)
        )
    auto = BatchAutoTranslate(
        component,
        user=user,
        q=settings["q"],
        mode=settings["mode"],
        component_wide=True,
        enforce_permissions=enforce_permissions,
        unit_ids=unit_ids,
    )
    try:
        message = auto.perform(
            auto_source=settings["auto_source"],
            engines=settings["engines"],
            threshold=settings["threshold"],
            source_component_ids=(
                [settings["component"]] if settings.get("component") else None
            ),
        )
    finally:
        # Completed languages can have committed before another language defers.
        component.run_batched_checks()
    if auto.failure_message:
        raise MachineTranslationError(auto.failure_message)
    if affected is not None:
        affected.unit_ids = auto.affected_unit_ids
        affected.source_unit_ids = auto.affected_source_unit_ids
        if selection is not None and selection.unit_snapshots is not None:
            affected.unit_snapshots = (
                {
                    unit_id: selection.unit_snapshots[unit_id]
                    for unit_id in auto.affected_unit_ids
                    if unit_id in selection.unit_snapshots
                }
                if settings["mode"] == "suggest"
                else {}
            )
        if selection is not None and selection.event_fingerprints is not None:
            affected.event_fingerprints = {
                unit_id: auto.affected_unit_fingerprints.get(
                    unit_id, selection.event_fingerprints.get(unit_id)
                )
                for unit_id in auto.affected_unit_ids
            }
    return {
        "component": component.pk,
        "updated": auto.updated,
        "message": message,
        "warnings": auto.get_warnings(),
    }


def bulk_edit(
    component: Component,
    settings: dict[str, Any],
    user: User | None,
    selection: UnitSelection | None = None,
    affected: UnitSelection | None = None,
) -> dict[str, Any]:
    labels = component.project.label_set
    if selection is None:
        selection = UnitSelection()
    affected_ids: set[int] = set()
    affected_sources: set[int] = set()
    rewritten_fingerprints: dict[int, str] = {}
    too_long: set[int] = set()
    updated = bulk_perform(
        user,
        selection.queryset(component),
        components=[component],
        query=settings["q"],
        target_state=settings["state"],
        search=settings.get("search", ""),
        replacement=settings.get("replacement", ""),
        search_type=settings.get("search_type", "text"),
        add_flags=settings["add_flags"],
        remove_flags=settings["remove_flags"],
        add_translation_flags=settings.get("add_translation_flags", ""),
        remove_translation_flags=settings.get("remove_translation_flags", ""),
        add_labels=labels.filter(name__in=settings["add_labels"]),
        remove_labels=labels.filter(name__in=settings["remove_labels"]),
        project=component.project,
        # Saved add-on configuration authorizes the edit; the bot records its actor.
        enforce_permissions=False,
        affected_unit_ids=affected_ids,
        affected_source_unit_ids=affected_sources,
        expected_unit_snapshots=selection.unit_snapshots,
        expected_unit_fingerprints=(
            selection.event_fingerprints if selection.unit_snapshots is None else None
        ),
        affected_unit_fingerprints=rewritten_fingerprints,
        too_long_unit_ids=too_long,
    )
    if affected is not None:
        affected.unit_ids = affected_ids
        affected.source_unit_ids = affected_sources
        affected.expand_source_ids = affected_ids & affected_sources
        if selection.unit_snapshots is not None:
            affected.unit_snapshots = {
                unit_id: selection.unit_snapshots[unit_id]
                for unit_id in affected_ids
                if unit_id in selection.unit_snapshots
            }
        if selection.event_fingerprints is not None:
            affected.event_fingerprints = {
                unit_id: rewritten_fingerprints.get(
                    unit_id, selection.event_fingerprints.get(unit_id)
                )
                for unit_id in affected_ids
            }
    result: dict[str, Any] = {"component": component.pk, "updated": updated}
    if too_long:
        result["skipped_too_long"] = len(too_long)
    return result
