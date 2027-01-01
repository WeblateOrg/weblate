# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Value
from django.db.models.functions import MD5, Lower

from weblate.checks.base import BatchCheckMixin
from weblate.checks.locks import (
    check_boundary_lock,
    check_component_session_read_lock,
    check_project_session_read_lock,
)
from weblate.checks.models import CHECKS, Check
from weblate.checks.stats import (
    defer_check_stats,
    refresh_translation_check_stats,
    schedule_check_stats,
    schedule_component_check_stats,
    schedule_translation_check_stats,
)
from weblate.trans.models import Component, Project, Translation, Unit
from weblate.trans.propagation import (
    get_propagation_scope,
    propagation_filter,
    propagation_uses_custom_sources,
    workspace_propagation,
)
from weblate.trans.util import split_plural
from weblate.utils.celery import app
from weblate.utils.change_origin import (
    capture_change_origin,
    get_acting_user,
    get_change_origin,
)
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.tasks import update_translation_stats

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from weblate.checks.stats import CheckStatsKind
    from weblate.trans.models.unit import UnitQuerySet


@dataclass
class PendingComponentChecks:
    """Component batches collected at a successful workflow transaction boundary."""

    requests: dict[int, tuple[set[int], set[str]]]
    inline: bool
    publish: Callable[[], None] = field(init=False, repr=False)
    context_key: tuple[bool, int | None, str] = field(init=False)

    def __post_init__(self) -> None:
        user = get_acting_user()
        self.context_key = (
            self.inline,
            user.pk if user is not None else None,
            json.dumps(get_change_origin(), sort_keys=True),
        )
        self.publish = capture_change_origin(self._publish)

    def __call__(self) -> None:
        self.publish()

    def _publish(self) -> None:
        scheduled = set()
        for component in (
            Component.objects.filter(pk__in=self.requests)
            .select_related("project__workspace")
            .order_by("pk")
        ):
            units, requested = self.requests[component.pk]
            checks = []
            project = component.project
            scope = get_propagation_scope(project)
            boundary = (
                ("project", str(project.pk), None)
                if scope == "project"
                else (
                    "workspace",
                    str(project.workspace_id),
                    component.name if scope == "component_name" else None,
                )
            )
            for name in sorted(requested):
                check = CHECKS.get(name)
                if not isinstance(check, BatchCheckMixin):
                    continue
                if check.batch_project_wide and component.allow_translation_propagation:
                    key = (boundary, name)
                    if key in scheduled:
                        continue
                    scheduled.add(key)
                checks.append(name)
            if not units and not checks:
                continue
            if self.inline:
                finalize_component_checks(
                    component.pk,
                    sorted(units),
                    checks,
                    batch_mode=True,
                    refresh_source_checks=True,
                )
            else:
                finalize_component_checks.delay(
                    component.pk,
                    sorted(units),
                    checks,
                    batch_mode=True,
                    refresh_source_checks=True,
                )


def schedule_component_check_batch(
    component: Component, source_ids: set[int], checks: set[str], *, using: str
) -> None:
    from weblate.automation.context import automation_origin  # ruff: ignore[import-outside-top-level]

    transaction.on_commit(
        PendingComponentChecks(
            {component.pk: (set(source_ids), set(checks))},
            bool(settings.CELERY_TASK_ALWAYS_EAGER or automation_origin.get()),
        ),
        using=using,
    )


@contextmanager
def coalesce_component_check_batches(*, using: str) -> Generator[None]:
    """Adopt successful child callbacks without merging across rollback boundaries."""
    connection = transaction.get_connection(using)
    start = len(connection.run_on_commit)
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        if succeeded:
            _coalesce_component_check_batches(using=using, start=start)


def _coalesce_component_check_batches(*, using: str, start: int) -> None:
    connection = transaction.get_connection(using)
    pending: dict[tuple[bool, int | None, str], PendingComponentChecks] = {}
    keep = connection.run_on_commit[:start]
    for entry in connection.run_on_commit[start:]:
        callback = entry[1]
        if not isinstance(callback, PendingComponentChecks):
            keep.append(entry)
            continue
        if callback.context_key not in pending:
            pending[callback.context_key] = callback
            continue
        batch = pending[callback.context_key]
        for component_id, (units, checks) in callback.requests.items():
            current_units, current_checks = batch.requests.setdefault(
                component_id, (set(), set())
            )
            current_units.update(units)
            current_checks.update(checks)
    connection.run_on_commit = keep
    for batch in pending.values():
        transaction.on_commit(batch, using=using)


class PropagatedCheckGroup(TypedDict):
    check: str
    component_id: int
    scope: Literal["source", "target"]
    source_language_id: int | None
    language_id: int
    plural_id: int
    source: str
    context: str
    target: str
    source_rules: NotRequired[tuple[int, str, int]]


@dataclass
class PendingCheckRefresh:
    """Collect refreshes within one savepoint without retaining model instances."""

    project_id: int
    groups: list[PropagatedCheckGroup] = field(default_factory=list)
    group_keys: set[tuple[object, ...]] = field(default_factory=set)
    unit_ids: set[int] = field(default_factory=set)

    def add_group(self, group: PropagatedCheckGroup) -> None:
        key = tuple(group.values())
        if key not in self.group_keys:
            self.group_keys.add(key)
            self.groups.append(group)

    def __call__(self) -> None:
        refresh_propagated_checks.delay(
            self.project_id, self.groups, sorted(self.unit_ids)
        )


@contextmanager
def coalesce_propagated_check_refreshes() -> Generator[None]:
    """Merge refresh callbacks from successful savepoints in a bounded batch."""
    with transaction.atomic(), coalesce_pending_propagated_check_refreshes():
        yield


PROPAGATED_CHECK_REFRESH_BATCH_SIZE = 100


@contextmanager
def coalesce_pending_propagated_check_refreshes() -> Generator[None]:
    """Merge refresh callbacks without changing the caller's transaction boundary."""
    connection = transaction.get_connection()
    if not connection.in_atomic_block:
        yield
        return

    start = len(connection.run_on_commit)
    try:
        yield
    finally:
        # An add-on can catch an error and commit earlier successful saves.
        # Django has already discarded callbacks from failed inner savepoints.
        if not connection.needs_rollback:
            _merge_pending_propagated_check_refreshes(start)


def _merge_pending_propagated_check_refreshes(start: int) -> None:
    callbacks = transaction.get_connection().run_on_commit
    pending: dict[int, PendingCheckRefresh] = {}
    keep = []
    for entry in callbacks[start:]:
        callback = entry[1]
        if not isinstance(callback, PendingCheckRefresh):
            keep.append(entry)
            continue
        batch = pending.setdefault(
            callback.project_id, PendingCheckRefresh(callback.project_id)
        )
        batch.unit_ids.update(callback.unit_ids)
        for group in callback.groups:
            batch.add_group(group)
    callbacks[start:] = keep
    for batch in pending.values():
        transaction.on_commit(batch)


def schedule_propagated_checks(
    unit: Unit, checks: set[str], *, refresh_unit: bool = False
) -> None:
    component = unit.translation.component
    connection = transaction.get_connection()
    pending = None
    # Never merge into an outer savepoint's callback: a rollback of the inner
    # savepoint must discard its refreshes as well as its changes.
    for savepoints, callback, _robust in connection.run_on_commit:
        if (
            savepoints == set(connection.savepoint_ids)
            and isinstance(callback, PendingCheckRefresh)
            and callback.project_id == component.project_id
        ):
            pending = callback
            break
    if pending is None:
        pending = PendingCheckRefresh(component.project_id)
    if refresh_unit:
        pending.unit_ids.add(unit.pk)

    custom_sources = propagation_uses_custom_sources(component.project)
    for check in sorted(checks):
        scope = CHECKS[check].propagates
        if scope is None:
            continue
        states = [
            {
                "source": unit.old_unit["source"],
                "context": unit.old_unit["context"],
                "target": unit.old_unit["target"],
            },
            {"source": unit.source, "context": unit.context, "target": unit.target},
        ]
        for state in states:
            group: PropagatedCheckGroup = {
                "check": check,
                "component_id": component.pk,
                "scope": scope,
                "source_language_id": component.source_language_id,
                "language_id": unit.translation.language_id,
                "plural_id": unit.translation.plural_id,
                "source": state.get("source", unit.source),
                "context": state.get("context", unit.context),
                "target": state.get("target", unit.target),
            }
            if custom_sources:
                group["source_language_id"] = unit.effective_source_language.pk
                plural = unit.effective_source_plural
                group["source_rules"] = (plural.number, plural.formula, plural.type)
                if unit.translation_parent_id or unit.missing_source_snapshot:
                    group["source"] = unit.effective_source
            if scope == "source":
                group["target"] = ""
            else:
                if not any(split_plural(group["target"])):
                    continue
                group["source"] = group["context"] = ""
                # Target groups are shared by translations with the same plural.
                group["language_id"] = 0
            pending.add_group(group)
    if (pending.groups or pending.unit_ids) and not any(
        callback is pending for _, callback, _ in connection.run_on_commit
    ):
        transaction.on_commit(pending)


@transaction.atomic
def _store_propagated_checks(
    check_id: str, create: list[Check], remove: list[int]
) -> None:
    create.sort(key=lambda check: (check.unit_id, check.name))
    Check.objects.bulk_create(create, batch_size=500, ignore_conflicts=True)
    Check.objects.filter(unit_id__in=remove, name=check_id).delete()


def _get_propagated_check_units(
    project_id: int, group: PropagatedCheckGroup
) -> UnitQuerySet:
    """Find peers sharing the check's effective source or target context."""
    component = (
        Component.objects.select_related("project__workspace")
        .filter(pk=group["component_id"], project_id=project_id)
        .first()
    )
    if component is None:
        return Unit.objects.none()
    # Membership and policy may have changed since the refresh was queued.
    project = component.project
    custom_sources = propagation_uses_custom_sources(project)
    if custom_sources and "source_rules" not in group:
        # A project-only group can outlive a scope/workflow change. The boundary
        # rebuild handles the new groups; this incomplete payload must not
        # expand its old group to incompatible effective source plural rules.
        return Unit.objects.none()
    units = (
        Unit.objects.exclude_blocked(custom_sources=custom_sources)
        .filter(
            propagation_filter(project, "translation__component__", component.name),
            translation__component__allow_translation_propagation=True,
            translation__plural_id=group["plural_id"],
        )
        .with_effective_source(custom_sources=custom_sources, select=False)
        .filter(check_source_language=group["source_language_id"])
    )
    if custom_sources and "source_rules" in group:
        number, formula, plural_type = group["source_rules"]
        units = units.filter(
            check_source_number=number,
            check_source_formula=formula,
            check_source_type=plural_type,
        )
    if group["scope"] == "source":
        units = units.filter(
            translation__language_id=group["language_id"],
            check_source=group["source"],
            context=group["context"],
            check_source__lower__md5=MD5(Lower(Value(group["source"]))),
            context__lower__md5=MD5(Lower(Value(group["context"]))),
        )
    else:
        units = units.filter(
            target=group["target"],
            target__lower__md5=MD5(Lower(Value(group["target"]))),
        )
    if workspace_propagation(project):
        units = units.annotate(workspace_propagation=Value(True))
    return units.prefetch().prefetch_source().prefetch_all_checks()


@app.task(
    trail=False,
    autoretry_for=(
        WeblateLockTimeoutError,
        OperationalError,
        IntegrityError,
        ObjectDoesNotExist,
    ),
    retry_backoff=60,
)
def refresh_propagated_checks(
    project_id: int,
    groups: list[PropagatedCheckGroup],
    unit_ids: list[int] | None = None,
) -> None:
    translations: dict[int, Translation] = {}
    named_scope = False
    with defer_check_stats():
        try:
            # Warning writes commit in chunks so concurrent saves can proceed.
            with check_project_session_read_lock(project_id):
                project = (
                    Project.objects.select_related("workspace")
                    .filter(pk=project_id)
                    .first()
                )
                if project is None:
                    return
                named_scope = get_propagation_scope(project) == "component_name"
                if named_scope:
                    _refresh_checks_by_component_name(
                        project, groups, unit_ids or [], translations
                    )
                else:
                    with check_boundary_lock(project):
                        _refresh_propagated_checks(
                            project, groups, unit_ids, translations
                        )
        finally:
            # A later group can fail after earlier warning chunks committed.
            _schedule_propagated_check_stats(translations, named_scope=named_scope)


def _refresh_checks_by_component_name(
    project: Project,
    groups: list[PropagatedCheckGroup],
    unit_ids: list[int],
    translations: dict[int, Translation],
) -> None:
    component_ids = {group["component_id"] for group in groups}
    unit_components = dict(
        Unit.objects.filter(
            pk__in=unit_ids, translation__component__project=project
        ).values_list("pk", "translation__component_id")
    )
    names = dict(
        Component.objects.filter(
            project=project, pk__in=component_ids.union(unit_components.values())
        ).values_list("pk", "name")
    )
    batches: dict[str, tuple[list[PropagatedCheckGroup], list[int]]] = {}
    for group in groups:
        if (name := names.get(group["component_id"])) is not None:
            batches.setdefault(name, ([], []))[0].append(group)
    for unit_id, component_id in unit_components.items():
        if (name := names.get(component_id)) is not None:
            batches.setdefault(name, ([], []))[1].append(unit_id)
    for name, (batch_groups, batch_units) in batches.items():
        with check_boundary_lock(project, name):
            _refresh_propagated_checks(project, batch_groups, batch_units, translations)


def _refresh_propagated_checks(
    project: Project,
    groups: list[PropagatedCheckGroup],
    unit_ids: list[int] | None,
    translations: dict[int, Translation],
) -> None:
    project_id = project.pk
    project.log_info("refreshing %d propagated check groups", len(groups))
    sources: set[int] = set()
    # Text propagation has already changed these units' content. They need
    # their own checks updated, in addition to related propagated warnings.
    if unit_ids:
        for unit in (
            Unit.objects.filter(
                pk__in=unit_ids, translation__component__project_id=project_id
            )
            .prefetch()
            .prefetch_source()
            .prefetch_all_checks()
            .iterator(chunk_size=500)
        ):
            with transaction.atomic():
                unit.is_batch_update = True
                unit.run_checks(skip_propagate=True)
            translations[unit.translation_id] = unit.translation
            if unit.source_unit_id is not None:
                sources.add(unit.source_unit_id)
    for group in groups:
        check = CHECKS.get(group["check"])
        if check is None or check.propagates != group["scope"]:
            continue
        if check.propagates == "target" and not any(split_plural(group["target"])):
            continue
        units = _get_propagated_check_units(project_id, group)
        create = []
        remove = []
        chunk_translations: dict[int, Translation] = {}
        for unit, failed in check.evaluate_propagated(units):
            # Also repair derived source warnings and stats on a retry
            # after an earlier attempt committed only some chunks.
            chunk_translations[unit.translation_id] = unit.translation
            if not unit.is_source and unit.source_unit_id is not None:
                sources.add(unit.source_unit_id)
            existing = check.check_id in unit.all_checks_names
            if existing == failed:
                continue
            if failed:
                create.append(Check(unit_id=unit.pk, name=check.check_id))
            else:
                remove.append(unit.pk)
            if len(create) + len(remove) >= 500:
                _store_propagated_checks(check.check_id, create, remove)
                translations.update(chunk_translations)
                chunk_translations.clear()
                create = []
                remove = []
        _store_propagated_checks(check.check_id, create, remove)
        translations.update(chunk_translations)
    for source in (
        Unit.objects.filter(pk__in=sources)
        .prefetch()
        .prefetch_all_checks()
        .iterator(chunk_size=500)
    ):
        with transaction.atomic():
            source.is_batch_update = True
            source.run_checks(skip_propagate=True)
        translations[source.translation_id] = source.translation


def _schedule_propagated_check_stats(
    translations: dict[int, Translation], *, named_scope: bool
) -> None:
    batch_parents = named_scope or len(translations) > 1
    for translation in translations.values():
        schedule_translation_check_stats(translation, update_parents=not batch_parents)
    if translations and batch_parents:
        schedule_check_stats(
            partial(
                update_translation_stats.delay_on_commit,
                sorted(translations),
                update_translations=False,
            )
        )


@app.task(
    trail=False,
    autoretry_for=(WeblateLockTimeoutError,),
    retry_backoff=60,
    # Warning changes have already committed. Exhausting retries during lock
    # contention could leave their cached counts stale until another refresh.
    max_retries=None,
)
def retry_check_stats(kind: CheckStatsKind, object_id: int) -> None:
    """Refresh committed warnings' statistics independently of the check task."""
    if kind == "component":
        component = Component.objects.filter(pk=object_id).first()
        if component is not None:
            component.invalidate_cache(serialize_stats=True)
    else:
        translation = Translation.objects.filter(pk=object_id).first()
        if translation is not None:
            refresh_translation_check_stats(translation)


def _perform_batched_checks(component: Component, checks: list[str]) -> None:
    for check in sorted(checks, key=lambda check_id: check_id in CHECKS.source):
        check_obj = CHECKS[check]
        if not isinstance(check_obj, BatchCheckMixin):
            msg = (
                f"Check {check!r} with type {type(check_obj).__name__} "
                "does not support batch updates"
            )
            raise TypeError(msg)
        component.log_info("batch updating check %s", check)
        check_obj.perform_batch(component)


def _run_component_checks(component: Component, unit_ids: list[int]) -> None:
    with transaction.atomic():
        if unit_ids:
            source_translation = component.get_source_translation()
            if source_translation is not None:
                units = source_translation.unit_set.filter(
                    pk__in=unit_ids
                ).prefetch_all_checks()
                unit_count = units.count()
                component.log_info("running source checks for %d strings", unit_count)
                for unit in units.iterator(chunk_size=500):
                    unit.translation.component = component
                    unit.is_batch_update = True
                    unit.run_checks()
        if component.batched_checks:
            _perform_batched_checks(component, list(component.batched_checks))


@app.task(
    trail=False,
    autoretry_for=(WeblateLockTimeoutError,),
    retry_backoff=60,
)
def finalize_component_checks(
    component_id: int,
    unit_ids: list[int],
    checks: list[str],
    *,
    batch_mode: bool,
    component: Component | None = None,
    refresh_source_checks: bool = False,
) -> None:
    checks = [name for name in checks if isinstance(CHECKS.get(name), BatchCheckMixin)]
    if not unit_ids and not checks:
        return
    if component is None:
        try:
            component = Component.objects.select_related("project__workspace").get(
                pk=component_id
            )
        except Component.DoesNotExist:
            return
    with defer_check_stats(), ExitStack() as stack:
        try:
            stack.enter_context(check_component_session_read_lock(component))
        except Component.DoesNotExist:
            return
        boundary_lock = (
            check_boundary_lock(component.project, component.name)
            if component.allow_translation_propagation
            and (unit_ids or any(CHECKS[name].batch_project_wide for name in checks))
            else nullcontext()
        )
        with boundary_lock, component.checks_lock:
            _finalize_component_checks(
                component,
                unit_ids,
                checks,
                batch_mode=batch_mode,
                refresh_source_checks=refresh_source_checks,
            )


def _finalize_component_checks(
    component: Component,
    unit_ids: list[int],
    checks: list[str],
    *,
    batch_mode: bool,
    refresh_source_checks: bool,
) -> None:
    previous_source_checks = component.refresh_peer_source_checks
    component.refresh_peer_source_checks = refresh_source_checks
    component.batch_checks = batch_mode
    component.batched_checks = set(checks)
    try:
        _run_component_checks(component, unit_ids)
    finally:
        component.batch_checks = False
        component.batched_checks = set()
        component.refresh_peer_source_checks = previous_source_checks
    schedule_component_check_stats(component)
