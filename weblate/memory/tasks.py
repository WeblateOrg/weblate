# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from itertools import batched
from operator import itemgetter
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Min, Q, Value
from django.db.models.functions import MD5
from django.utils import timezone

from weblate.machinery.base import get_machinery_language
from weblate.memory.models import Memory, MemoryScope, MemoryScopeMigrationState
from weblate.memory.utils import is_valid_memory_entry
from weblate.utils.celery import app
from weblate.utils.state import STATE_APPROVED, STATE_NEEDS_REWRITING, STATE_TRANSLATED

if TYPE_CHECKING:
    from celery import Celery
    from django.db.models import QuerySet

    from weblate.auth.models import User
    from weblate.lang.models import Language
    from weblate.trans.models import Component, Project, Unit

MEMORY_UPDATE_BATCH_SIZE = 1000
MEMORY_UPDATE_LOOKUP_CHUNK_SIZE = 50
MEMORY_SCOPE_BACKFILL_STALE_SECONDS = 15 * 60
MEMORY_SCOPE_COMPACTION_STALE_SECONDS = 4 * MEMORY_SCOPE_BACKFILL_STALE_SECONDS
MEMORY_SCOPE_COMPACTION_BATCH_SIZE = 50000
MEMORY_SCOPE_BACKFILL_STATE = "memory-scope-backfill"
MEMORY_SCOPE_COMPACTION_STATE = "memory-scope-compaction"
MEMORY_COMPONENT_BACKFILL_STATE = "memory-component-backfill"


class MemoryUpdatePayload(TypedDict):
    source_language_id: int
    target_language_id: int
    source: str
    context: str
    target: str
    origin: str
    add_shared: bool
    add_workspace: bool
    add_project: bool
    add_user: bool
    user_id: int | None
    workspace_id: UUID | None
    project_id: int
    component_id: NotRequired[int]
    unit_state: int


type MemoryKey = tuple[str, int, int, str, str]
type MemoryGroupKey = tuple[str, int, int]
type MemoryCategory = tuple[str, int | None] | tuple[str, UUID | None, int | None]
type MemoryGroupEntry = tuple[int, MemoryKey, MemoryUpdatePayload, int]
type MemoryScopeKey = tuple[int, int | None, UUID | None, int | None, int | None]
type MemoryDuplicateIdentity = tuple[int, int, str, str, str, str, int, bool]
AUTOMATIC_SCOPE_TYPES = (
    MemoryScope.SCOPE_PROJECT,
    MemoryScope.SCOPE_SHARED,
    MemoryScope.SCOPE_USER,
    MemoryScope.SCOPE_WORKSPACE,
)
FILE_SCOPE_TYPES = (
    MemoryScope.SCOPE_GLOBAL_FILE,
    MemoryScope.SCOPE_PROJECT_FILE,
    MemoryScope.SCOPE_USER_FILE,
)


def get_component_scope_query(project_id: int, component_id: int | None) -> Q:
    """
    Select automatic scopes a component can claim for entries of its origin.

    The origin does not identify the component on its own: entries keep the old
    path when a project or category is renamed and another project can reuse it
    later. Project, shared and workspace scopes are therefore matched only
    within the owning project. A different live component can reuse the same
    origin within one project after a category rename. Personal scopes have no
    project, so only explicit component attribution can identify their owner.
    """
    attribution = Q(source_component_id=component_id) | Q(source_component__isnull=True)
    result = attribution & (
        Q(scope=MemoryScope.SCOPE_PROJECT, project_id=project_id)
        | Q(
            scope__in=(MemoryScope.SCOPE_SHARED, MemoryScope.SCOPE_WORKSPACE),
            source_project_id=project_id,
        )
    )
    if component_id is not None:
        result |= Q(scope=MemoryScope.SCOPE_USER, source_component_id=component_id)
    return result


def is_component_scope(
    scope: MemoryScope, project_id: int, component_id: int | None
) -> bool:
    """Check a loaded scope the same way as get_component_scope_query does."""
    if scope.scope == MemoryScope.SCOPE_USER:
        return component_id is not None and scope.source_component_id == component_id
    if scope.source_component_id not in {None, component_id}:
        return False
    if scope.scope == MemoryScope.SCOPE_PROJECT:
        return scope.project_id == project_id
    if scope.scope in {MemoryScope.SCOPE_SHARED, MemoryScope.SCOPE_WORKSPACE}:
        return scope.source_project_id == project_id
    return False


@app.task(trail=False)
def import_memory(project_id: int, component_id: int | None = None) -> None:
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Project, Unit

    project = Project.objects.select_related("workspace").get(pk=project_id)

    components = project.component_set.prefetch()
    if component_id:
        components = components.filter(id=component_id)

    for component in components:
        component.log_info("updating translation memory")
        with transaction.atomic():
            payloads = []
            units = Unit.objects.filter(
                translation__component=component,
                state__gte=STATE_TRANSLATED,
                translation__component__is_glossary=False,
            ).exclude(target="")
            if not component.intermediate:
                units = units.exclude(
                    translation__language_id=component.source_language_id
                )
            for unit in units.prefetch_translation_parent().prefetch_related(
                "translation__language",
            ):
                payload = get_unit_memory_update(unit, None, component, project)
                if payload is not None:
                    payloads.append(payload)
            schedule_memory_updates(payloads)


def handle_unit_translation_change(
    unit: Unit,
    user: User | None = None,
    component: Component | None = None,
    project: Project | None = None,
) -> None:
    payload = get_unit_memory_update(unit, user, component, project)
    if payload is not None:
        schedule_memory_update(payload)


def get_unit_memory_update(
    unit: Unit,
    user: User | None = None,
    component: Component | None = None,
    project: Project | None = None,
) -> MemoryUpdatePayload | None:
    if unit.is_multivalue or unit.missing_source_snapshot:
        return None
    if component is None:
        component = unit.translation.component
    if project is None:
        project = component.project

    # Do not keep per-user memory for bots
    if user is None or (user and user.is_bot):
        user_id = None
        add_user = False
    else:
        user_id = user.id
        add_user = user.profile.contribute_personal_tm

    if unit.translation_parent_id:
        snapshot = unit.source_snapshot
        source_language = get_machinery_language(snapshot.language)
        source = snapshot.text
    else:
        source_language = get_machinery_language(
            unit.translation.component.source_language
        )
        source = unit.source
    target_language: Language = get_machinery_language(unit.translation.language)
    target = unit.target
    origin = component.full_slug

    if not is_valid_memory_entry(source=source, target=target):
        return None

    return {
        "source_language_id": source_language.id,
        "target_language_id": target_language.id,
        "source": source,
        "target": target,
        "origin": origin,
        "add_shared": project.contribute_shared_tm and not component.restricted,
        "add_workspace": project.effective_contribute_workspace_tm,
        "user_id": user_id,
        "workspace_id": project.workspace_id,
        "project_id": project.id,
        "component_id": component.id,
        "add_project": component.contribute_project_tm,
        "add_user": add_user,
        "unit_state": STATE_NEEDS_REWRITING
        if unit.translation_parent_blocked
        else unit.state,
        "context": unit.context or "",
    }


def schedule_memory_update(payload: MemoryUpdatePayload) -> None:
    update_memory.delay_on_commit(**payload)


def schedule_memory_updates(payloads: list[MemoryUpdatePayload]) -> None:
    for offset in range(0, len(payloads), MEMORY_UPDATE_BATCH_SIZE):
        update_memory_bulk.delay_on_commit(
            payloads[offset : offset + MEMORY_UPDATE_BATCH_SIZE]
        )


def get_memory_status(project: Project, unit_state: int) -> int:
    if (project.translation_review and unit_state == STATE_APPROVED) or (
        not project.translation_review and unit_state >= STATE_TRANSLATED
    ):
        return Memory.STATUS_ACTIVE
    return Memory.STATUS_PENDING


get_memory_key = itemgetter(
    "origin", "source_language_id", "target_language_id", "source", "target"
)


def infer_scope_source_project_ids(memories: list[Memory]) -> dict[int, int]:
    # TODO(2028.1): Remove this legacy source-project inference once Weblate no
    # longer supports direct upgrades from 2026 releases. Runtime visibility is
    # scope-only; this exists for the temporary migration/backfill window.
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Change, Project

    project_slugs = {
        memory.origin.split("/", 1)[0] for memory in memories if "/" in memory.origin
    }
    projects = Project.objects.in_bulk(project_slugs, field_name="slug")
    renamed_projects = {
        slug: project
        for slug in project_slugs - projects.keys()
        if (project := Change.objects.lookup_project_rename(slug)) is not None
    }

    result = {}
    for memory in memories:
        if memory.legacy_project_id is not None:
            result[memory.id] = memory.legacy_project_id
            continue
        slug = memory.origin.split("/", 1)[0] if "/" in memory.origin else ""
        project = projects.get(slug) or renamed_projects.get(slug)
        if project is not None:
            result[memory.id] = project.id
    return result


def set_scope_source_project_ids(memories: list[Memory]) -> None:
    source_project_ids = infer_scope_source_project_ids(memories)
    for memory in memories:
        memory.scope_source_project_id = source_project_ids.get(memory.id)


def _get_component_path_lookup(
    components: list[Component],
) -> dict[tuple[int, str], Component]:
    """Build a current project-relative component path lookup."""
    return {
        (
            component.project_id,
            component.full_slug.split("/", 1)[1].casefold(),
        ): component
        for component in components
    }


def _attribute_memory_scope_components(scopes: list[MemoryScope]) -> None:
    """Associate a batch of memory scopes with their source components."""
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Component

    memories = list({scope.memory_id: scope.memory for scope in scopes}.values())
    inferred_project_ids = infer_scope_source_project_ids(memories)
    scope_project_ids = {
        scope.id: (
            scope.project_id
            or scope.source_project_id
            or inferred_project_ids.get(scope.memory_id)
        )
        for scope in scopes
    }
    project_ids = {
        project_id
        for project_id in scope_project_ids.values()
        if project_id is not None
    }
    components = list(Component.objects.filter(project_id__in=project_ids).prefetch())
    components_by_project_path = _get_component_path_lookup(components)
    restricted_shared_scope_ids = []
    to_update = []
    for scope in scopes:
        _project_slug, separator, component_path = scope.memory.origin.partition("/")
        scope_project_id = scope_project_ids[scope.id]
        component = (
            components_by_project_path.get(
                (scope_project_id, component_path.casefold())
            )
            if scope.scope in AUTOMATIC_SCOPE_TYPES
            and separator
            and scope_project_id is not None
            else None
        )
        scope.source_component = component
        if (
            component is not None
            and component.restricted
            and scope.scope == MemoryScope.SCOPE_SHARED
        ):
            restricted_shared_scope_ids.append(scope.id)
        else:
            to_update.append(scope)

    if to_update:
        MemoryScope.objects.using("default").bulk_update(
            to_update,
            fields=["source_component"],
        )
    if restricted_shared_scope_ids:
        Memory.objects.using("default").filter(
            scopes__id__in=restricted_shared_scope_ids
        ).delete_scope(Q(id__in=restricted_shared_scope_ids), delete_legacy=False)


def _lock_memory_scope_batch(
    queryset: QuerySet[MemoryScope], candidates: list[tuple[int, int]]
) -> list[MemoryScope]:
    """Lock parents before scopes, matching scope cleanup's lock order."""
    if not candidates:
        return []
    parent_ids = list(
        Memory.objects.using("default")
        .filter(pk__in={memory_id for _, memory_id in candidates})
        .order_by("pk")
        .select_for_update(no_key=True, of=("self",))
        .values_list("pk", flat=True)
    )
    # Cleanup may remove candidates while we wait. Recheck the original
    # selection and only lock scopes whose parents we have already locked.
    return list(
        queryset.filter(
            pk__in=[scope_id for scope_id, _ in candidates], memory_id__in=parent_ids
        )
        .select_for_update(no_key=True, of=("self",))
        .select_related("memory")
        .order_by("id")
    )


def attribute_memory_scope_queryset(
    queryset: QuerySet[MemoryScope], batch_size: int = 5000
) -> None:
    """Attribute scopes from a restricted queryset in batches."""
    last_scope_id = 0
    while True:
        with transaction.atomic(using="default"):
            selected = queryset.filter(id__gt=last_scope_id)
            candidates = list(
                selected.order_by("id").values_list("pk", "memory_id")[:batch_size]
            )
            if not candidates:
                return
            last_scope_id = candidates[-1][0]
            scopes = _lock_memory_scope_batch(selected, candidates)
            if scopes:
                _attribute_memory_scope_components(scopes)


@app.task(trail=False)
def backfill_memory_scopes(batch_size: int = 5000) -> None:
    # TODO(2028.1): Remove this background TM scope backfill once Weblate no
    # longer supports direct upgrades from 2026 releases.
    memory_objects = Memory.objects.using("default")
    memory_scope_objects = MemoryScope.objects.db_manager("default")
    migration_state_objects = MemoryScopeMigrationState.objects.db_manager("default")

    with transaction.atomic(using="default"):
        state, _created = migration_state_objects.select_for_update().get_or_create(
            name=MEMORY_SCOPE_BACKFILL_STATE
        )
        if state.completed:
            return

        memories = list(
            memory_objects.filter(id__gt=state.last_memory_id)
            .order_by("id")
            .select_related(
                "legacy_project",
                "legacy_user",
            )[:batch_size]
        )
        if not memories:
            state.completed = True
            state.updated = timezone.now()
            state.save(using="default", update_fields=["completed", "updated"])
            run_compact = True
            run_next = False
        else:
            set_scope_source_project_ids(memories)
            memory_scope_objects.bulk_create_for_memories(memories)
            state.last_memory_id = memories[-1].id
            state.updated = timezone.now()

            if len(memories) == batch_size:
                state.save(using="default", update_fields=["last_memory_id", "updated"])
                run_next = True
                run_compact = False
            else:
                state.completed = True
                state.save(
                    using="default",
                    update_fields=["last_memory_id", "completed", "updated"],
                )
                run_next = False
                run_compact = True

    if run_next:
        backfill_memory_scopes.delay(batch_size=batch_size)
    elif run_compact:
        schedule_memory_scope_compaction()


@app.task(trail=False)
def backfill_memory_scope_components(batch_size: int = 5000) -> None:
    # TODO(2028.1): Remove this component-attribution backfill once Weblate no
    # longer supports direct upgrades from 2026 releases.
    """Associate existing automatic memory scopes with source components."""
    scope_objects = MemoryScope.objects.using("default")
    state_objects = MemoryScopeMigrationState.objects.using("default")

    with transaction.atomic(using="default"):
        state, _created = state_objects.select_for_update().get_or_create(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        )
        if state.completed:
            return

        selected = scope_objects.filter(
            id__gt=state.last_memory_id,
            scope__in=AUTOMATIC_SCOPE_TYPES,
            source_component__isnull=True,
        )
        candidates = list(
            selected.order_by("id").values_list("pk", "memory_id")[:batch_size]
        )
        if not candidates:
            state.completed = True
            state.updated = timezone.now()
            state.save(using="default", update_fields=["completed", "updated"])
            run_next = False
        else:
            scopes = _lock_memory_scope_batch(selected, candidates)
            if scopes:
                _attribute_memory_scope_components(scopes)

            state.last_memory_id = candidates[-1][0]
            state.updated = timezone.now()
            run_next = len(candidates) == batch_size
            if not run_next:
                state.completed = True
            state.save(
                using="default",
                update_fields=["last_memory_id", "completed", "updated"],
            )

    if run_next:
        backfill_memory_scope_components.delay(batch_size=batch_size)


def set_memory_scope_compaction_completed(
    completed: bool, *, last_memory_id: int | None = None
) -> None:
    # TODO(2028.1): Remove this helper once Weblate no longer supports direct
    # upgrades from 2026 releases.
    defaults: dict[str, Any] = {"completed": completed, "updated": timezone.now()}
    if last_memory_id is not None:
        defaults["last_memory_id"] = last_memory_id
    MemoryScopeMigrationState.objects.using("default").update_or_create(
        name=MEMORY_SCOPE_COMPACTION_STATE,
        defaults=defaults,
    )


def set_memory_scope_backfill_completed() -> None:
    # TODO(2028.1): Remove this helper once Weblate no longer supports direct
    # upgrades from 2026 releases.
    MemoryScopeMigrationState.objects.using("default").update_or_create(
        name=MEMORY_SCOPE_BACKFILL_STATE,
        defaults={"completed": True, "updated": timezone.now()},
    )


def get_memory_scope_compaction_state() -> MemoryScopeMigrationState | None:
    # TODO(2028.1): Remove this helper once Weblate no longer supports direct
    # upgrades from 2026 releases.
    return (
        MemoryScopeMigrationState.objects.using("default")
        .filter(name=MEMORY_SCOPE_COMPACTION_STATE)
        .first()
    )


def resume_memory_scope_compaction() -> None:
    # TODO(2028.1): Remove this helper once Weblate no longer supports direct
    # upgrades from 2026 releases.
    state = get_memory_scope_compaction_state()
    if state is not None:
        if state.completed:
            return
        stale_before = timezone.now() - timedelta(
            seconds=MEMORY_SCOPE_COMPACTION_STALE_SECONDS
        )
        if state.updated > stale_before:
            return

    if has_duplicate_memory_groups():
        schedule_memory_scope_compaction()
    else:
        set_memory_scope_compaction_completed(True)


def schedule_memory_scope_compaction() -> None:
    # TODO(2028.1): Remove this helper once Weblate no longer supports direct
    # upgrades from 2026 releases.
    state = get_memory_scope_compaction_state()
    reset_cursor = state is None or state.completed
    set_memory_scope_compaction_completed(
        False, last_memory_id=0 if reset_cursor else None
    )
    compact_memory_scopes.delay()


def has_duplicate_memory_groups() -> bool:
    # TODO(2028.1): Remove this helper once Weblate no longer supports direct
    # upgrades from 2026 releases.
    last_memory_id = 0
    memory_objects = Memory.objects.using("default")

    while True:
        duplicate_groups = get_duplicate_memory_candidate_groups(
            memory_objects,
            last_memory_id=last_memory_id,
            batch_size=MEMORY_SCOPE_COMPACTION_BATCH_SIZE,
        )
        if not duplicate_groups:
            return False
        for group in duplicate_groups:
            memories = get_duplicate_memory_candidate_memories(memory_objects, group)
            if get_exact_duplicate_memory_groups(memories):
                return True
        last_memory_id = duplicate_groups[-1]["first_id"]


def get_duplicate_memory_candidate_group_queryset(
    memory_objects, *, last_memory_id: int = 0
):
    # Group on the expressions covered by memory_md5_index. Exact identity
    # splitting, including context/status/file ownership, happens after loading
    # these candidates.
    queryset = (
        memory_objects.annotate(
            origin_md5=MD5("origin"),
            source_md5=MD5("source"),
            target_md5=MD5("target"),
        )
        .values(
            "source_language_id",
            "target_language_id",
            "origin_md5",
            "source_md5",
            "target_md5",
        )
        .annotate(first_id=Min("id"), count=Count("id"))
        .filter(count__gt=1)
    )
    if last_memory_id:
        queryset = queryset.filter(first_id__gt=last_memory_id)
    return queryset


def get_duplicate_memory_candidate_groups(
    memory_objects, *, last_memory_id: int, batch_size: int
) -> list[dict[str, Any]]:
    return list(
        get_duplicate_memory_candidate_group_queryset(
            memory_objects, last_memory_id=last_memory_id
        ).order_by("first_id")[:batch_size]
    )


def get_duplicate_memory_candidate_memories(
    memory_objects, group: dict[str, Any]
) -> list[Memory]:
    return list(
        memory_objects.filter(
            source_language_id=group["source_language_id"],
            target_language_id=group["target_language_id"],
            origin__md5=group["origin_md5"],
            source__md5=group["source_md5"],
            target__md5=group["target_md5"],
        )
        .order_by("id")
        .select_related(
            "legacy_project",
            "legacy_user",
        )
    )


@app.task(trail=False)
def resume_memory_scope_backfill() -> None:
    # TODO(2028.1): Remove this background TM scope backfill once Weblate no
    # longer supports direct upgrades from 2026 releases.
    state = (
        MemoryScopeMigrationState.objects.using("default")
        .filter(
            name=MEMORY_SCOPE_BACKFILL_STATE,
        )
        .first()
    )
    if state is None:
        memory_objects = Memory.objects.using("default")
        needs_backfill = (
            memory_objects.alias(memory_has_scope=memory_objects.get_has_scope_exists())
            .filter(memory_has_scope=False)
            .exists()
        )
        if needs_backfill:
            backfill_memory_scopes.delay()
        else:
            set_memory_scope_backfill_completed()
            resume_memory_scope_compaction()
        return

    if state.completed:
        resume_memory_scope_compaction()
        return

    stale_before = timezone.now() - timedelta(
        seconds=MEMORY_SCOPE_BACKFILL_STALE_SECONDS
    )
    if state.updated <= stale_before:
        backfill_memory_scopes.delay()


@app.task(trail=False)
def resume_memory_component_backfill() -> None:
    # TODO(2028.1): Remove this component-attribution backfill once Weblate no
    # longer supports direct upgrades from 2026 releases.
    """Resume the component attribution backfill after interrupted workers."""
    state_objects = MemoryScopeMigrationState.objects.using("default")
    state = state_objects.filter(name=MEMORY_COMPONENT_BACKFILL_STATE).first()
    last_scope_id = 0 if state is None else state.last_memory_id
    needs_backfill = MemoryScope.objects.using("default").filter(
        id__gt=last_scope_id,
        scope__in=AUTOMATIC_SCOPE_TYPES,
        source_component__isnull=True,
    )
    if not needs_backfill.exists():
        if state is None:
            state_objects.create(
                name=MEMORY_COMPONENT_BACKFILL_STATE,
                completed=True,
                updated=timezone.now(),
            )
        elif not state.completed:
            state.completed = True
            state.updated = timezone.now()
            state.save(using="default", update_fields=["completed", "updated"])
        return

    if state is None:
        backfill_memory_scope_components.delay()
        return
    if state.completed:
        state.completed = False
        state.updated = timezone.now()
        state.save(
            using="default",
            update_fields=["completed", "updated"],
        )
        backfill_memory_scope_components.delay()
        return

    stale_before = timezone.now() - timedelta(
        seconds=MEMORY_SCOPE_BACKFILL_STALE_SECONDS
    )
    if state.updated <= stale_before:
        backfill_memory_scope_components.delay()


@app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs: object) -> None:
    sender.add_periodic_task(
        MEMORY_SCOPE_BACKFILL_STALE_SECONDS,
        resume_memory_scope_backfill.s(),
        name="resume-memory-scope-backfill",
    )
    sender.add_periodic_task(
        MEMORY_SCOPE_BACKFILL_STALE_SECONDS,
        resume_memory_component_backfill.s(),
        name="resume-memory-component-backfill",
    )


@app.task(trail=False)
def update_memory(  # ruff: ignore[too-many-parameters]
    *,
    source_language_id: int,
    target_language_id: int,
    source: str,
    context: str,
    target: str,
    origin: str,
    add_shared: bool,
    add_workspace: bool,
    add_project: bool,
    add_user: bool,
    user_id: int | None,
    workspace_id: UUID | None,
    project_id: int,
    component_id: int | None = None,
    unit_state: int,
) -> None:
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Component

    components = Component.objects.select_related("project", "project__workspace")
    if component_id is None:
        component = (
            components.filter_by_path(origin).filter(project_id=project_id).first()
        )
    else:
        component = components.filter(pk=component_id, project_id=project_id).first()
    if component is None:
        return
    component_id = component.id
    project = component.project
    origin = component.full_slug
    workspace_id = project.workspace_id
    add_project = add_project and component.contribute_project_tm
    add_workspace = add_workspace and project.effective_contribute_workspace_tm
    add_shared = (
        add_shared and project.contribute_shared_tm and not component.restricted
    )
    memory_objects = Memory.objects.using("default")
    memory_scope_objects = MemoryScope.objects.db_manager("default")
    component_scopes = get_component_scope_query(project_id, component_id)
    check_matching = True
    memory_status = get_memory_status(project, unit_state)
    if memory_status == Memory.STATUS_ACTIVE:
        if project.autoclean_tm:
            # delete old entries, including those with different targets
            matching_memory = memory_objects.filter(
                source=source,
                origin=origin,
                context=context,
                source_language_id=source_language_id,
                target_language_id=target_language_id,
            )
            matching_memory.alias(
                memory_has_scope=matching_memory.get_has_scope_exists()
            ).filter(
                legacy_project_id=project_id,
                memory_has_scope=False,
                legacy_from_file=False,
            ).delete()
            matching_memory.delete_scope(component_scopes, delete_legacy=False)
            check_matching = False
    else:
        memory_status = Memory.STATUS_PENDING
    to_create = []
    to_update: list[Memory] = []

    if check_matching:
        # Check matching entries in memory
        for matching in (
            memory_objects.filter(
                source=source,
                target=target,
                origin=origin,
                source_language_id=source_language_id,
                target_language_id=target_language_id,
            )
            .filter_scope(component_scopes)
            .prefetch_related("scopes")
        ):
            matching = split_component_scopes_for_status_update(
                matching, memory_status, project_id, component_id
            )
            associate_memory_scopes(matching, project_id, component_id)
            matching = collect_status_update(matching, memory_status, to_update)

            categories = get_memory_categories(matching)
            if ("project", project_id) in categories:
                add_project = False
            if add_shared and ("shared", project_id) in categories:
                add_shared = False
            if add_user and ("user", user_id) in categories:
                add_user = False
            if add_workspace and ("workspace", workspace_id, project_id) in categories:
                add_workspace = False

    if add_project:
        memory = Memory(
            source=source,
            context=context,
            target=target,
            origin=origin,
            source_language_id=source_language_id,
            target_language_id=target_language_id,
            status=memory_status,
        )
        memory.pending_scopes = [
            MemoryScope(
                scope=MemoryScope.SCOPE_PROJECT,
                project_id=project_id,
                source_component_id=component_id,
            )
        ]
        to_create.append(memory)
    if add_shared:
        memory = Memory(
            source=source,
            context=context,
            target=target,
            origin=origin,
            source_language_id=source_language_id,
            target_language_id=target_language_id,
            status=memory_status,
        )
        memory.pending_scopes = [
            MemoryScope(
                scope=MemoryScope.SCOPE_SHARED,
                source_project_id=project_id,
                source_component_id=component_id,
            )
        ]
        to_create.append(memory)
    if add_user:
        memory = Memory(
            source=source,
            context=context,
            target=target,
            origin=origin,
            source_language_id=source_language_id,
            target_language_id=target_language_id,
            status=memory_status,
        )
        memory.pending_scopes = [
            MemoryScope(
                scope=MemoryScope.SCOPE_USER,
                user_id=user_id,
                source_component_id=component_id,
            )
        ]
        to_create.append(memory)
    if add_workspace and workspace_id is not None:
        memory = Memory(
            source=source,
            context=context,
            target=target,
            origin=origin,
            source_language_id=source_language_id,
            target_language_id=target_language_id,
            status=memory_status,
        )
        memory.pending_scopes = [
            MemoryScope(
                scope=MemoryScope.SCOPE_WORKSPACE,
                workspace_id=workspace_id,
                source_project_id=project_id,
                source_component_id=component_id,
            )
        ]
        to_create.append(memory)

    if to_create:
        with transaction.atomic(using="default"):
            memory_objects.bulk_create(to_create)
            memory_scope_objects.bulk_create_for_memories(to_create)

    update_memory_statuses(to_update)


@app.task(trail=False)
def compact_memory_scopes(**kwargs) -> None:
    # TODO(2028.1): Remove this background TM scope compaction once Weblate no
    # longer supports direct upgrades from 2026 releases.
    # Accept and ignore legacy Celery kwargs, especially batch_size from queued
    # tasks created before the default was raised.
    _ = kwargs
    batch_size = MEMORY_SCOPE_COMPACTION_BATCH_SIZE
    memory_objects = Memory.objects.using("default")
    memory_scope_objects = MemoryScope.objects.db_manager("default")
    migration_state_objects = MemoryScopeMigrationState.objects.using("default")

    state = migration_state_objects.filter(name=MEMORY_SCOPE_BACKFILL_STATE).first()
    if state is not None and not state.completed:
        backfill_memory_scopes.delay()
        return

    compaction_state, _created = migration_state_objects.get_or_create(
        name=MEMORY_SCOPE_COMPACTION_STATE,
        defaults={"completed": False, "updated": timezone.now()},
    )
    if compaction_state.completed:
        return

    compaction_state.updated = timezone.now()
    compaction_state.save(using="default", update_fields=["updated"])

    duplicate_groups = get_duplicate_memory_candidate_groups(
        memory_objects,
        last_memory_id=compaction_state.last_memory_id,
        batch_size=batch_size,
    )
    if not duplicate_groups:
        if compaction_state.last_memory_id and has_duplicate_memory_groups():
            set_memory_scope_compaction_completed(False, last_memory_id=0)
            compact_memory_scopes.delay()
            return
        set_memory_scope_compaction_completed(True)
        return

    for group in duplicate_groups:
        memories = get_duplicate_memory_candidate_memories(memory_objects, group)
        for exact_group in get_exact_duplicate_memory_groups(memories):
            compact_exact_memory_group(
                exact_group, memory_objects, memory_scope_objects
            )

    last_memory_id = duplicate_groups[-1]["first_id"]
    set_memory_scope_compaction_completed(False, last_memory_id=last_memory_id)

    if len(duplicate_groups) == batch_size:
        compact_memory_scopes.delay()
    elif has_duplicate_memory_groups():
        set_memory_scope_compaction_completed(False, last_memory_id=0)
        compact_memory_scopes.delay()
    else:
        set_memory_scope_compaction_completed(True)


def get_memory_duplicate_identity(memory: Memory) -> MemoryDuplicateIdentity:
    return (
        memory.source_language_id,
        memory.target_language_id,
        memory.source,
        memory.target,
        memory.origin,
        memory.context,
        memory.status,
        memory.legacy_from_file,
    )


def get_exact_duplicate_memory_groups(memories: list[Memory]) -> list[list[Memory]]:
    exact_groups: defaultdict[MemoryDuplicateIdentity, list[Memory]] = defaultdict(list)
    for memory in memories:
        exact_groups[get_memory_duplicate_identity(memory)].append(memory)
    return [group for group in exact_groups.values() if len(group) > 1]


def compact_exact_memory_group(
    memories: list[Memory], memory_objects, memory_scope_objects
) -> None:
    if len(memories) < 2:
        return

    set_scope_source_project_ids(memories)
    memory_scope_objects.bulk_create_for_memories(memories)
    memories = list(
        memory_objects.filter(id__in=[memory.id for memory in memories]).order_by("id")
    )
    if len(memories) < 2:
        return

    scopes_by_memory = defaultdict(list)
    for scope in memory_scope_objects.filter(
        memory_id__in=[memory.id for memory in memories]
    ):
        scopes_by_memory[scope.memory_id].append(scope)
    survivor = memories[0]
    duplicate_ids = [memory.id for memory in memories[1:]]
    scope_keys = {
        get_memory_scope_key(scope)
        for memory in memories
        for scope in scopes_by_memory[memory.id]
    }
    preferred_scopes: dict[MemoryScopeKey, MemoryScope] = {}
    for memory in memories:
        for scope in scopes_by_memory[memory.id]:
            key = get_memory_scope_key(scope)
            current = preferred_scopes.get(key)
            if current is None or (
                scope.source_component_id is not None
                and current.source_component_id is None
            ):
                preferred_scopes[key] = scope

    survivor_scopes = {
        get_memory_scope_key(scope): scope for scope in scopes_by_memory[survivor.id]
    }
    scopes_to_create = []
    scopes_to_update = []
    for key, preferred in preferred_scopes.items():
        scope = survivor_scopes.get(key)
        if scope is None:
            scopes_to_create.append(
                MemoryScope(
                    memory=survivor,
                    scope=preferred.scope,
                    project_id=preferred.project_id,
                    workspace_id=preferred.workspace_id,
                    source_project_id=preferred.source_project_id,
                    source_component_id=preferred.source_component_id,
                    user_id=preferred.user_id,
                )
            )
        elif scope.source_component_id != preferred.source_component_id:
            scope.source_component_id = preferred.source_component_id
            scopes_to_update.append(scope)
    if scopes_to_create:
        memory_scope_objects.bulk_create(scopes_to_create, ignore_conflicts=True)
    if scopes_to_update:
        memory_scope_objects.bulk_update(
            scopes_to_update,
            fields=["source_component"],
        )
    if len(scope_keys) >= 2:
        normalize_compacted_memory_owner(survivor)
    memory_objects.filter(id__in=duplicate_ids).delete()


@app.task(trail=False)
def cleanup_orphaned_memory(
    origin_prefix: str | None = None, batch_size: int = 1000
) -> None:
    memories = Memory.objects.filter(
        scopes__isnull=True,
        legacy_project__isnull=True,
        legacy_user__isnull=True,
        legacy_shared=False,
        legacy_from_file=False,
    )
    if origin_prefix is not None:
        memories = memories.filter(origin__startswith=origin_prefix)

    memory_ids = list(memories.order_by("id").values_list("id", flat=True)[:batch_size])
    if not memory_ids:
        return

    Memory.objects.filter(id__in=memory_ids).delete()
    if len(memory_ids) == batch_size:
        cleanup_orphaned_memory.delay(
            origin_prefix=origin_prefix,
            batch_size=batch_size,
        )


def get_memory_scope_key(scope: MemoryScope) -> MemoryScopeKey:
    return (
        scope.scope,
        scope.project_id,
        scope.workspace_id,
        scope.source_project_id,
        scope.user_id,
    )


def split_automatic_scopes_from_file_memory(memory: Memory, status: int) -> Memory:
    scopes = list(memory.scopes.all())
    if not any(scope.scope in FILE_SCOPE_TYPES for scope in scopes) or not any(
        scope.scope in AUTOMATIC_SCOPE_TYPES for scope in scopes
    ):
        return memory

    automatic_scope_ids = [
        scope.id for scope in scopes if scope.scope in AUTOMATIC_SCOPE_TYPES
    ]
    if not automatic_scope_ids:
        return memory

    with transaction.atomic():
        automatic_memory = (
            Memory.objects.filter(
                source_language_id=memory.source_language_id,
                target_language_id=memory.target_language_id,
                source=memory.source,
                target=memory.target,
                origin=memory.origin,
                context=memory.context,
                status=status,
            )
            .exclude(pk=memory.pk)
            .filter_scope(Q(scope__in=AUTOMATIC_SCOPE_TYPES))
            .order_by("id")
            .first()
        )
        if automatic_memory is None:
            automatic_memory = Memory.objects.create(
                source_language_id=memory.source_language_id,
                target_language_id=memory.target_language_id,
                source=memory.source,
                target=memory.target,
                origin=memory.origin,
                context=memory.context,
                status=status,
            )
        else:
            automatic_memory.normalize_legacy_owner()
        copied_scopes = [
            MemoryScope(
                memory=automatic_memory,
                scope=scope.scope,
                project_id=scope.project_id,
                workspace_id=scope.workspace_id,
                source_project_id=scope.source_project_id,
                source_component_id=scope.source_component_id,
                user_id=scope.user_id,
            )
            for scope in scopes
            if scope.scope in AUTOMATIC_SCOPE_TYPES
        ]
        MemoryScope.objects.bulk_create(copied_scopes, ignore_conflicts=True)
        MemoryScope.objects.filter(id__in=automatic_scope_ids).delete()
        memory.normalize_legacy_owner()

    automatic_memory.scope_list = None
    return automatic_memory


def split_component_scopes_for_status_update(
    memory: Memory, status: int, project_id: int, component_id: int | None
) -> Memory:
    """Keep another component's scopes on their original status row."""
    if memory.status == status:
        return memory
    scopes = list(memory.scopes.all())
    if all(is_component_scope(scope, project_id, component_id) for scope in scopes):
        return memory

    with transaction.atomic(using="default"):
        locked = Memory.objects.using("default").select_for_update().get(pk=memory.pk)
        scopes = list(
            MemoryScope.objects.using("default")
            .select_for_update()
            .filter(memory_id=memory.pk)
        )
        matching_ids = [
            scope.pk
            for scope in scopes
            if is_component_scope(scope, project_id, component_id)
        ]
        if not matching_ids or len(matching_ids) == len(scopes):
            return locked
        separated = Memory.objects.using("default").create(
            source_language_id=locked.source_language_id,
            target_language_id=locked.target_language_id,
            source=locked.source,
            target=locked.target,
            origin=locked.origin,
            context=locked.context,
            status=status,
        )
        MemoryScope.objects.using("default").filter(pk__in=matching_ids).update(
            memory=separated
        )
        locked.normalize_legacy_owner()
    return separated


def collect_status_update(
    memory: Memory, status: int, to_update: list[Memory]
) -> Memory:
    if memory.status == status:
        return memory
    memory = split_automatic_scopes_from_file_memory(memory, status)
    if memory.status != status:
        memory.status = status
        to_update.append(memory)
    return memory


def update_memory_statuses(memories: list[Memory]) -> None:
    """Persist prepared statuses for saved memories on the primary database."""
    if not memories:
        return

    ids_by_status: dict[int, list[int]] = defaultdict(list)
    for memory in memories:
        ids_by_status[memory.status].append(memory.pk)

    memory_objects = Memory.objects.using("default")
    with transaction.atomic(using="default", savepoint=False):
        for status, memory_ids in sorted(ids_by_status.items()):
            for batch in batched(memory_ids, MEMORY_UPDATE_BATCH_SIZE):
                memory_objects.filter(pk__in=batch).update(status=status)


def normalize_compacted_memory_owner(memory: Memory) -> None:
    # Scope rows now own visibility. Keeping legacy project/user owners on a
    # multi-scope survivor would let those cascading FKs delete unrelated scopes.
    # The legacy file flag is ownership too: without project/user owners, a later
    # save would recreate the row as global file memory.
    memory.normalize_legacy_owner()


def associate_memory_scopes(memory: Memory, project_id: int, component_id: int) -> None:
    """Attach matching automatic scopes to their current source component."""
    to_update = []
    for scope in memory.scopes.all():
        if not is_component_scope(scope, project_id, component_id):
            continue
        if scope.source_component_id != component_id:
            scope.source_component_id = component_id
            to_update.append(scope)
    if to_update:
        MemoryScope.objects.using("default").bulk_update(
            to_update, fields=["source_component"]
        )


def get_memory_categories(memory: Memory) -> set[MemoryCategory]:
    categories: set[MemoryCategory] = set()
    for scope in memory.scopes.all():
        if scope.scope == MemoryScope.SCOPE_PROJECT:
            categories.add(("project", scope.project_id))
        elif scope.scope == MemoryScope.SCOPE_SHARED:
            categories.add(("shared", scope.source_project_id))
        elif scope.scope == MemoryScope.SCOPE_USER:
            categories.add(("user", scope.user_id))
        elif scope.scope == MemoryScope.SCOPE_WORKSPACE:
            categories.add(("workspace", scope.workspace_id, scope.source_project_id))
    return categories


def get_group_matching_memory(
    group_key: MemoryGroupKey,
    group_entries: list[MemoryGroupEntry],
    statuses: dict[MemoryKey, int],
) -> tuple[dict[MemoryKey, set[MemoryCategory]], list[Memory]]:
    origin, source_language_id, target_language_id = group_key
    expected_keys = sorted({key for _, key, _, _ in group_entries})
    expected_key_set = set(expected_keys)
    components_by_key = {
        key: entry.get("component_id") for _, key, entry, _ in group_entries
    }
    # Entries are grouped by origin and owner; a reused origin alone does not
    # identify the project or component that contributed the memory.
    group_entry = group_entries[0][2]
    project_id = group_entry["project_id"]
    component_scopes = get_component_scope_query(
        project_id, group_entry.get("component_id")
    )
    existing = defaultdict(set)
    to_update: list[Memory] = []
    memory_objects = Memory.objects.using("default")

    for offset in range(0, len(expected_keys), MEMORY_UPDATE_LOOKUP_CHUNK_SIZE):
        matching_pairs = Q()
        for _, _, _, source, target in expected_keys[
            offset : offset + MEMORY_UPDATE_LOOKUP_CHUNK_SIZE
        ]:
            matching_pairs |= Q(
                source__md5=MD5(Value(source)),
                target__md5=MD5(Value(target)),
            )

        matches = memory_objects.filter(
            matching_pairs,
            origin__md5=MD5(Value(origin)),
            source_language_id=source_language_id,
            target_language_id=target_language_id,
        )
        if hasattr(matches, "filter_scope"):
            matches = matches.filter_scope(component_scopes)
        if hasattr(matches, "prefetch_related"):
            matches = matches.prefetch_related("scopes")
        for matching in matches:
            key = (
                matching.origin,
                matching.source_language_id,
                matching.target_language_id,
                matching.source,
                matching.target,
            )
            if key not in expected_key_set:
                continue
            component_id = components_by_key[key]
            matching = split_component_scopes_for_status_update(
                matching, statuses[key], project_id, component_id
            )
            if component_id is not None:
                associate_memory_scopes(matching, project_id, component_id)
            matching = collect_status_update(matching, statuses[key], to_update)
            existing[key].update(get_memory_categories(matching))

    return existing, to_update


def create_memory_entry(
    entry: MemoryUpdatePayload, *, status: int, category: str
) -> Memory:
    if category == "project":
        memory = Memory(
            source=entry["source"],
            context=entry["context"],
            target=entry["target"],
            origin=entry["origin"],
            source_language_id=entry["source_language_id"],
            target_language_id=entry["target_language_id"],
            status=status,
        )
        memory.pending_scopes = [
            MemoryScope(
                scope=MemoryScope.SCOPE_PROJECT,
                project_id=entry["project_id"],
                source_component_id=entry["component_id"],
            )
        ]
        return memory
    if category == "shared":
        memory = Memory(
            source=entry["source"],
            context=entry["context"],
            target=entry["target"],
            origin=entry["origin"],
            source_language_id=entry["source_language_id"],
            target_language_id=entry["target_language_id"],
            status=status,
        )
        memory.pending_scopes = [
            MemoryScope(
                scope=MemoryScope.SCOPE_SHARED,
                source_project_id=entry["project_id"],
                source_component_id=entry["component_id"],
            )
        ]
        return memory
    if category == "workspace":
        memory = Memory(
            source=entry["source"],
            context=entry["context"],
            target=entry["target"],
            origin=entry["origin"],
            source_language_id=entry["source_language_id"],
            target_language_id=entry["target_language_id"],
            status=status,
        )
        workspace_id = entry["workspace_id"]
        if workspace_id is not None:
            memory.pending_scopes = [
                MemoryScope(
                    scope=MemoryScope.SCOPE_WORKSPACE,
                    workspace_id=workspace_id,
                    source_project_id=entry["project_id"],
                    source_component_id=entry["component_id"],
                )
            ]
        return memory
    memory = Memory(
        source=entry["source"],
        context=entry["context"],
        target=entry["target"],
        origin=entry["origin"],
        source_language_id=entry["source_language_id"],
        target_language_id=entry["target_language_id"],
        status=status,
    )
    memory.pending_scopes = [
        MemoryScope(
            scope=MemoryScope.SCOPE_USER,
            user_id=entry["user_id"],
            source_component_id=entry["component_id"],
        )
    ]
    return memory


def create_missing_memory_entries(
    group_entries: list[MemoryGroupEntry],
    existing: dict[MemoryKey, set[MemoryCategory]],
    statuses: dict[MemoryKey, int],
) -> list[Memory]:
    result = []
    for _, key, entry, _status in sorted(group_entries):
        status = statuses[key]
        categories = existing[key]
        if entry["add_project"] and ("project", entry["project_id"]) not in categories:
            result.append(create_memory_entry(entry, status=status, category="project"))
            categories.add(("project", entry["project_id"]))
        if entry["add_shared"] and ("shared", entry["project_id"]) not in categories:
            result.append(create_memory_entry(entry, status=status, category="shared"))
            categories.add(("shared", entry["project_id"]))
        workspace_id = entry["workspace_id"]
        if (
            entry["add_workspace"]
            and workspace_id is not None
            and ("workspace", workspace_id, entry["project_id"]) not in categories
        ):
            result.append(
                create_memory_entry(entry, status=status, category="workspace")
            )
            categories.add(("workspace", workspace_id, entry["project_id"]))
        user_id = entry["user_id"]
        if entry["add_user"] and ("user", user_id) not in categories:
            result.append(create_memory_entry(entry, status=status, category="user"))
            categories.add(("user", user_id))
    return result


@app.task(trail=False)
def update_memory_bulk(entries: list[MemoryUpdatePayload]) -> None:
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Component

    if not entries:
        return

    components_queryset = Component.objects.select_related(
        "project", "project__workspace"
    )
    components = components_queryset.in_bulk(
        {
            component_id
            for entry in entries
            if (component_id := entry.get("component_id")) is not None
        }
    )
    # TODO(2028.1): Remove support for queued payloads without component_id once
    # Weblate no longer supports direct upgrades from 2026 releases.
    legacy_project_ids = {
        entry["project_id"] for entry in entries if entry.get("component_id") is None
    }
    legacy_components = (
        {
            component.full_slug.casefold(): component
            for component in components_queryset.filter(
                project_id__in=legacy_project_ids
            ).prefetch()
        }
        if legacy_project_ids
        else {}
    )
    fallback = []
    grouped_entries = defaultdict(list)
    memory_objects = Memory.objects.using("default")
    memory_scope_objects = MemoryScope.objects.db_manager("default")

    for position, entry in enumerate(entries):
        component_id = entry.get("component_id")
        component = (
            components.get(component_id)
            if component_id is not None
            else legacy_components.get(entry["origin"].casefold())
        )
        if component is None or component.project_id != entry["project_id"]:
            continue
        project = component.project
        entry = entry.copy()
        entry["component_id"] = component.id
        entry["origin"] = component.full_slug
        entry["workspace_id"] = project.workspace_id
        entry["add_project"] &= component.contribute_project_tm
        entry["add_workspace"] &= project.effective_contribute_workspace_tm
        entry["add_shared"] &= project.contribute_shared_tm and not component.restricted
        if project.autoclean_tm:
            fallback.append(entry)
            continue

        status = get_memory_status(project, entry["unit_state"])
        key = get_memory_key(entry)
        grouped_entries[key[:3], entry["project_id"], entry["component_id"]].append(
            (position, key, entry, status)
        )

    for entry in fallback:
        update_memory(**entry)

    to_create = []
    to_update = []

    for (
        group_key,
        _project_id,
        _component_id,
    ), group_entries in grouped_entries.items():
        statuses = {key: status for _, key, _, status in group_entries}
        existing, group_updates = get_group_matching_memory(
            group_key, group_entries, statuses
        )
        to_update.extend(group_updates)
        to_create.extend(
            create_missing_memory_entries(group_entries, existing, statuses)
        )

    if to_create:
        with transaction.atomic(using="default"):
            memory_objects.bulk_create(to_create, batch_size=MEMORY_UPDATE_BATCH_SIZE)
            memory_scope_objects.bulk_create_for_memories(to_create)

    update_memory_statuses(to_update)
