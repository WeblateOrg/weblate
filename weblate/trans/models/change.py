# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
import warnings
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypedDict, cast, overload
from uuid import uuid5

from django.conf import settings
from django.core.cache import cache
from django.db import connections, models, router, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy, pgettext, pgettext_lazy
from rapidfuzz.distance import DamerauLevenshtein, Hamming

from weblate.automation.context import automation_origin
from weblate.trans.actions import (
    ACTIONS_ADDON,
    ACTIONS_CONTENT,
    ACTIONS_LOG,
    ACTIONS_MERGE_FAILURE,
    ACTIONS_REPOSITORY,
    ACTIONS_REPOSITORY_STATUS,
    ACTIONS_REVERTABLE,
    ACTIONS_SHOW_CONTENT,
    ActionEvents,
)
from weblate.trans.mixins import UserDisplayMixin
from weblate.trans.models.alert import visible_conflict_components
from weblate.trans.models.backup import BackupAuthorshipMixin, apply_backup_authorship
from weblate.trans.models.project import Project
from weblate.trans.signals import change_bulk_create
from weblate.trans.util import split_plural
from weblate.utils.change_origin import get_change_origin
from weblate.utils.const import WEBLATE_UUID_NAMESPACE
from weblate.utils.decorators import disable_for_loaddata
from weblate.utils.errors import report_message
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_READONLY,
    STATE_TRANSLATED,
    StringState,
)
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.utils.tracing import start_span

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable
    from uuid import UUID

    from django.contrib.auth.models import AnonymousUser
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import User
    from weblate.lang.models import Language
    from weblate.trans.models import Category, Component, Translation, Unit
    from weblate.workspaces.models import Workspace

LOGGER = logging.getLogger("weblate.change")

CHANGE_PROJECT_LOOKUP_KEY = "change:project-lookup"
MAX_EXACT_DISTANCE_PAIRS = 1_000_000
REVERT_USER_EDITS_BATCH_SIZE = 25

PREFETCH_FIELDS = (
    "user",
    "author",
    "translation",
    "language",
    "component",
    "component__project",
    "category",
    "workspace",
    "project",
    "component__source_language",
    "component__secondary_language",
    "project__secondary_language",
    "unit",
    "unit__source_unit",
    "unit__source_unit__translation__plural",
    "translation__plural",
)

COMPONENT_ORIGINS = {
    "scratch": gettext_lazy("Component created from scratch"),
    "branch": gettext_lazy("Component created as a branch"),
    "api": gettext_lazy("Component created via API"),
    "vcs": gettext_lazy("Component created from version control"),
    "zip": gettext_lazy("Component created via ZIP upload"),
    "document": gettext_lazy("Component created via document upload"),
}


class RevertUserEditsResult(TypedDict):
    reverted: int
    skipped: int
    skipped_newer: int
    skipped_failed: int


def dt_as_day_range(dt: datetime | date) -> tuple[datetime, datetime]:
    """
    Convert given datetime/date to a range for that day.

    The resulting tuple contains the start of the day (00:00:00) and end of the
    day (23:59:59.999999).
    """
    if isinstance(dt, date):
        dt = timezone.make_aware(datetime.combine(dt, datetime.min.time()))
    return (
        dt.replace(hour=0, minute=0, second=0, microsecond=0),
        dt.replace(hour=23, minute=59, second=59, microsecond=999999),
    )


@contextmanager
def lock_change_projects(
    changes: Collection[Change], using: str
) -> Generator[None, None, None]:
    """Keep the owning component or category's project stable during history writes."""
    component_ids = {
        change.component_id for change in changes if change.component_id is not None
    }
    category_ids = {
        change.category_id
        for change in changes
        if change.component_id is None and change.category_id is not None
    }
    if not component_ids and not category_ids:
        yield
        return

    with transaction.atomic(using=using, savepoint=False):
        # Component moves take FOR UPDATE. KEY SHARE allows concurrent history
        # writers and ordinary updates to the component's non-key fields.
        with connections[using].cursor() as cursor:
            category_projects = {}
            if category_ids:
                cursor.execute(
                    "SELECT id, project_id FROM trans_category "
                    "WHERE id = ANY(%s) ORDER BY id FOR SHARE",
                    [sorted(category_ids)],
                )
                category_projects = dict(cursor.fetchall())
            locations = {}
            if component_ids:
                cursor.execute(
                    "SELECT id, project_id, category_id FROM trans_component "
                    "WHERE id = ANY(%s) ORDER BY id FOR KEY SHARE",
                    [sorted(component_ids)],
                )
                locations = {
                    pk: (project, category) for pk, project, category in cursor
                }
        for change in changes:
            if change.component_id is None and change.category_id in category_projects:
                change.project_id = category_projects[change.category_id]
            if change.component_id not in locations:
                continue
            change.project_id, change.category_id = locations[change.component_id]
        yield


class ChangeQuerySet(models.QuerySet["Change", "Change"]):
    def content(self, prefetch: bool = False) -> Self:
        """Return queryset with content changes."""
        base = self
        if prefetch:
            base = base.prefetch()
        return base.filter(action__in=ACTIONS_CONTENT)

    def for_category(self, category: Category) -> Self:
        return self.filter(
            Q(component_id__in=category.get_component_ids_with_links())
            | Q(category=category)
        )

    def filter_announcements(self) -> Self:
        return self.filter(action=ActionEvents.ANNOUNCEMENT)

    def count_stats(
        self, days: int, step: int, dtstart: datetime
    ) -> list[tuple[datetime, int]]:
        """Count the number of changes in a given period grouped by step days."""
        # Count number of changes
        result = []
        for _unused in range(0, days, step):
            # Calculate interval
            int_start = dtstart
            int_end = int_start + timedelta(days=step)

            # Count changes
            int_base = self.filter(timestamp__range=(int_start, int_end))
            count = int_base.aggregate(Count("id"))

            # Append to result
            result.append((int_start, count["id__count"]))

            # Advance to next interval
            dtstart = int_end

        return result

    def base_stats(
        self,
        days: int,
        step: int,
        project: Project | None = None,
        component: Component | None = None,
        translation: Translation | None = None,
        language: Language | None = None,
        user: User | None = None,
    ) -> list[tuple[datetime, int]]:
        """Core of daily/weekly/monthly stats calculation."""
        # Get range (actually start)
        dtstart = timezone.now() - timedelta(days=days + 1)

        # Base for filtering
        base = self.all()

        # Filter by translation/project
        if translation is not None:
            base = base.filter(translation=translation)
        elif component is not None:
            base = base.filter(component=component)
        elif project is not None:
            base = base.filter(project=project)

        # Filter by language
        if language is not None:
            base = base.filter(language=language)

        # Filter by language
        if user is not None:
            base = base.filter(user=user)

        return base.count_stats(days, step, dtstart)

    def prefetch_for_render(self, *, live_component_category: bool = False) -> Self:
        """
        Prefetch needed related fields for rendering.

        Enable live_component_category when links follow the current component
        path. Callers using Change.fill_in_prefetched use the recorded category.
        """
        result = (
            self.prefetch()
            .prefetch_related(
                "category__project__workspace",
                "category__category__project__workspace",
                "category__category__category__project__workspace",
            )
            .select_related(
                "alert",
                "screenshot",
                "announcement",
                "suggestion",
                "comment",
            )
        )
        if live_component_category:
            result = result.prefetch_related(
                "component__category__project__workspace",
                "component__category__category__project__workspace",
                "component__category__category__category__project__workspace",
            )
        return result

    def prefetch(self) -> Self:
        """
        Fetch related fields at once to avoid loading them individually.

        Call prefetch or prefetch_list later on paginated results to complete.
        """
        return self.prefetch_related(*PREFETCH_FIELDS)

    @overload
    def preload_list(
        self, results: ChangeQuerySet, skip: str | None = None
    ) -> ChangeQuerySet: ...
    @overload
    def preload_list(
        self, results: list[Change], skip: str | None = None
    ) -> list[Change]: ...
    def preload_list(self, results, skip=None):
        """Companion for prefetch to fill in nested references."""
        for item in results:
            if (
                item.project
                and skip != "project"
                and item.project.workspace_id == item.workspace_id
            ):
                item.project.workspace = item.workspace
            if (
                item.component
                and skip != "component"
                and item.component.project_id == item.project_id
            ):
                item.component.project = item.project
            if item.translation and skip != "translation":
                item.translation.component = item.component
                if item.language_id is not None:
                    item.translation.language = item.language
            if item.unit and skip != "unit":
                item.unit.translation = item.translation
        return results

    def authors_list(
        self,
        date_range: tuple[datetime, datetime] | None = None,
        *,
        values_list: tuple[str, ...] = (),
    ) -> models.QuerySet[Change, tuple[Any, ...]]:
        """Return list of authors."""
        authors = self.content()
        if date_range is not None:
            authors = authors.filter(timestamp__range=date_range)
        return (
            authors.exclude(author__isnull=True)
            .values("author")
            .annotate(change_count=Count("id"))
            .values_list(
                "author__email",
                "author__username",
                "author__full_name",
                "change_count",
                *values_list,
            )
        )

    def order(self) -> Self:
        return self.order_by("-timestamp")

    def recent(
        self, *, count: int = 10, skip_preload: str | None = None
    ) -> list[Change]:
        """
        Return recent changes to show on object pages.

        Fetch the identifiers first to keep the ordered and limited query
        narrow. Related objects are loaded only for the selected changes.
        """
        with start_span(op="change.recent"):
            change_ids = list(self.order().values_list("pk", flat=True)[:count])
            if not change_ids:
                return []

            selected_changes = cast(
                "ChangeQuerySet",
                self.filter(pk__in=change_ids)
                .prefetch_for_render(live_component_category=True)
                .order(),
            )
            changes: dict[int, Change] = {
                change.pk: change for change in selected_changes
            }
            result = [
                changes[change_id] for change_id in change_ids if change_id in changes
            ]
            return self.preload_list(result, skip_preload)

    def bulk_create(  # type: ignore[override]
        self,
        objs: Iterable[Change],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[Change]:
        """
        Bulk creation of changes.

        Add processing to bulk creation.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.notifications import (
            dispatch_changes_notifications,
        )

        objs = list(objs)
        for change in objs:
            change.fixup_references()
            change.check_user()

        self._for_write = True
        with lock_change_projects(objs, self.db):
            changes: list[Change] = super().bulk_create(  # type: ignore[assignment]
                objs,  # type: ignore[arg-type]
                batch_size=batch_size,
                ignore_conflicts=ignore_conflicts,
                update_conflicts=update_conflicts,
                update_fields=update_fields,
                unique_fields=unique_fields,
            )

        # Dispatch notifications
        dispatch_changes_notifications(changes)

        # Executes post save to ensure messages are sent to fedora messaging
        change_bulk_create.send(Change, instances=changes)

        # Store last content change in cache for improved performance
        translations = set()
        for change in reversed(changes):
            # Process latest change on each translation (when invoked in
            # Translation.add_unit, it spans multiple translations)
            if (
                change.translation_id not in translations
                and change.is_last_content_change_storable()
            ):
                transaction.on_commit(change.update_cache_last_change)
                translations.add(change.translation_id)

        # Log to the log
        for change in changes:
            change.log_event()

        return changes

    def filter_team_history(self, user: User) -> Self:
        """Keep historical access-management details out of public activity."""
        if user.is_superuser:
            return self
        return self.filter(
            ~Q(
                action__in=(
                    ActionEvents.ADD_USER,
                    ActionEvents.REMOVE_USER,
                    ActionEvents.INVITE_USER,
                    ActionEvents.USER_ACCESS_CHANGE,
                )
            )
            | Q(project__in=user.accessible_managed_projects)
        )

    def filter_workspaces(self, user: User) -> Self:
        """
        Hide changes in workspaces the user cannot view.

        Only workspace-only rows (no project) are judged here: rows carrying
        a project keep the workspace they were recorded with even after the
        project moves (see the workspace backfill), and their visibility is
        governed by the project access checks instead. For workspace-only
        rows, visibility follows Workspace.can_view(): a workspace is
        visible when it holds one of the user's allowed projects, the user
        has a workspace permission on it, or the user can view it globally
        (management access, or billing management for workspaces that carry
        a billing; billed workspaces otherwise reduce to the
        workspace.edit permission).
        """
        if user.is_superuser or user.has_perm("management.use"):
            return self
        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import Workspace

        condition = Q(projects__in=user.allowed_projects.all()) | Q(
            pk__in=(
                user.workspace_ids_with_perm("workspace.edit")
                | user.workspace_ids_with_perm("workspace.add_project")
                | user.workspace_ids_with_perm("workspace.edit_members")
            )
        )
        if "weblate.billing" in settings.INSTALLED_APPS and user.has_perm(
            "billing.manage"
        ):
            condition |= Q(billing__isnull=False)
        visible_workspaces = Workspace.objects.filter(condition)
        return self.filter(
            Q(project__isnull=False)
            | Q(workspace__isnull=True)
            | Q(workspace__in=visible_workspaces)
        )

    def filter_components(self, user: User) -> Self:
        if not user.is_superuser:
            # The former visibility of older removed components cannot be recovered.
            # Only project administrators may see removal records without a flag.
            result = self.filter(
                ~Q(action=ActionEvents.REMOVE_COMPONENT)
                | Q(project__in=user.accessible_managed_projects)
                | Q(details__restricted=False)
            ).filter(
                # Removed projects have no remaining access rules to check.
                ~Q(action=ActionEvents.REMOVE_PROJECT)
                | Q(
                    details__access_control__in=(
                        Project.ACCESS_PUBLIC,
                        Project.ACCESS_PROTECTED,
                    )
                )
            )
        else:
            result = self
        result = result.filter_team_history(user)
        if user.needs_project_filter:
            result = result.filter(
                Q(component__isnull=True)
                | user.get_project_access_query("component__project")
            )
        if not user.needs_component_restrictions_filter:
            return result
        return result.filter(
            Q(component__isnull=True) | user.get_component_access_query("component")
        )

    def filter_visible_alerts(self, user: User) -> Self:
        """Hide historical conflict signals with no accessible stored peer."""
        if user.is_superuser:
            return self
        peers = visible_conflict_components(
            user,
            Coalesce(
                OuterRef("details__alert_snapshot__details__component_ids"),
                OuterRef("alert__details__component_ids"),
                output_field=models.JSONField(),
            ),
        )
        conflict = Q(
            action__in=(
                ActionEvents.ALERT,
                ActionEvents.ALERT_DISMISSED,
                ActionEvents.ALERT_REOPENED,
            )
        ) & (
            Q(alert__name="ConflictingRepositorySetup")
            | Q(details__alert="ConflictingRepositorySetup")
        )
        return self.alias(
            repository_conflict=models.Case(
                models.When(conflict, then=models.Value(True)),
                default=models.Value(False),
                output_field=models.BooleanField(),
            )
        ).filter(Q(repository_conflict=False) | Exists(peers))

    def filter_projects(self, user: User) -> Self:
        if not user.needs_project_filter:
            return self
        return self.filter(user.get_project_access_query("project"))

    def lookup_project_rename(self, name: str) -> Project | None:
        lookup = cache.get(CHANGE_PROJECT_LOOKUP_KEY)
        if lookup is None:
            lookup = self.generate_project_rename_lookup()
        if name not in lookup:
            return None
        try:
            return Project.objects.get(pk=lookup[name])
        except Project.DoesNotExist:
            return None

    def generate_project_rename_lookup(self) -> dict[str, int]:
        lookup: dict[str, int] = {}
        for change in self.filter(action=ActionEvents.RENAME_PROJECT).order():
            if change.old not in lookup and change.project_id is not None:
                lookup[change.old] = change.project_id
        cache.set(CHANGE_PROJECT_LOOKUP_KEY, lookup, 3600 * 24 * 7)
        return lookup

    def filter_by_day(self, dt: datetime | date) -> Self:
        """
        Filter changes by given date.

        Optimized to use Database index by not converting timestamp to date object
        """
        return self.filter(timestamp__range=dt_as_day_range(dt))

    def since_day(self, dt: datetime | date) -> Self:
        """
        Filter changes since given date.

        Optimized to use Database index by not converting timestamp to date object
        """
        return self.filter(timestamp__gte=dt_as_day_range(dt)[0])


class ChangeManager(models.Manager["Change"]):
    def get_queryset(self) -> ChangeQuerySet:
        return cast("ChangeQuerySet", super().get_queryset())

    def _last_site_changes(self, user: User) -> ChangeQuerySet:
        result = self.get_queryset()
        if user.needs_project_filter:
            # Keep workspace-only rows alive so filter_workspaces() can
            # decide their visibility; other projectless rows keep the
            # historical project filtering.
            result = result.filter(
                Q(project__isnull=True, workspace__isnull=False)
                | user.get_project_access_query("project")
            )
        return result.filter_components(user).filter_workspaces(user)

    def _last_category_changes(
        self,
        user: User,
        category: Category,
        language: Language | None,
    ) -> ChangeQuerySet:
        result = self.get_queryset()
        if not user.can_access_project(category.project):
            return result.none()
        result = (
            result.for_category(category).filter_projects(user).filter_components(user)
        )
        if language is not None:
            result = result.filter(language=language)
        return result

    def last_changes(
        self,
        user: User,
        unit: Unit | None = None,
        translation: Translation | None = None,
        component: Component | None = None,
        project: Project | None = None,
        category: Category | None = None,
        language: Language | None = None,
        workspace: Workspace | None = None,
    ) -> ChangeQuerySet:
        """
        Return the most recent changes for a user.

        Filters Change objects by user permissions and fetches related fields for
        last changes display.
        """
        result: models.QuerySet[Change, Change]
        if unit is not None:
            if not user.can_access_component(unit.translation.component):
                return cast("ChangeQuerySet", self.none())
            result = unit.change_set.filter_team_history(user)
        elif translation is not None:
            if not user.can_access_component(translation.component):
                return cast("ChangeQuerySet", self.none())
            result = translation.change_set.filter_team_history(user)
        elif component is not None:
            if not user.can_access_component(component):
                return cast("ChangeQuerySet", self.none())
            result = component.change_set.filter_team_history(user)
        elif project is not None:
            if not user.can_access_project(project):
                return cast("ChangeQuerySet", self.none())
            result = project.change_set.filter_components(user)
            if language is not None:
                result = result.filter(language=language)
            if category is not None:
                result = result.filter(category=category)
        elif category is not None:
            result = self._last_category_changes(user, category, language)
        elif workspace is not None:
            if not workspace.can_view(user):
                return cast("ChangeQuerySet", self.none())
            result = cast("ChangeQuerySet", self.filter(workspace=workspace))
            if user.needs_project_filter:
                result = cast(
                    "ChangeQuerySet",
                    result.filter(
                        Q(project__isnull=True)
                        | user.get_project_access_query("project")
                    ),
                )
            result = result.filter_components(user)
        elif language is not None:
            result = language.change_set.filter_projects(user).filter_components(user)
        else:
            result = self._last_site_changes(user)
        return (
            cast("ChangeQuerySet", result)
            .filter_visible_alerts(user)
            .prefetch_for_render(live_component_category=True)
            .order()
        )

    def latest_revertable_changes(
        self,
        user: User,
        *,
        project: Project | None = None,
    ) -> ChangeQuerySet:
        latest_revertable_change = (
            self.filter(unit=OuterRef("unit"), action__in=ACTIONS_REVERTABLE)
            .order_by("-timestamp", "-pk")
            .values("pk")[:1]
        )
        result = self.filter(
            user=user,
            unit__isnull=False,
            action__in=ACTIONS_REVERTABLE,
        )
        if project is not None:
            result = result.filter(unit__translation__component__project=project)
        return cast(
            "ChangeQuerySet",
            result.annotate(
                latest_revertable_change_id=Subquery(latest_revertable_change)
            )
            .filter(pk=F("latest_revertable_change_id"))
            .select_related("unit"),
        )

    def revert_user_edits(
        self,
        target_user: User,
        acting_user: User,
        *,
        project: Project | None = None,
        request=None,
    ) -> RevertUserEditsResult:
        from weblate.checks.tasks import coalesce_propagated_check_refreshes  # ruff: ignore[import-outside-top-level]

        base = self.filter(
            user=target_user,
            unit__isnull=False,
            action__in=ACTIONS_REVERTABLE,
        )
        if project is not None:
            base = base.filter(unit__translation__component__project=project)

        reverted = 0
        attempted = 0
        skipped_failed = 0
        total = base.values("unit_id").distinct().count()
        changes = self.latest_revertable_changes(target_user, project=project).iterator(
            chunk_size=100
        )
        # Keep row locks and deferred refresh payloads bounded during large reverts.
        for batch in batched(changes, REVERT_USER_EDITS_BATCH_SIZE):
            translations: dict[int, Translation] = {}
            with coalesce_propagated_check_refreshes():
                for change in batch:
                    attempted += 1
                    if change.revert_user_edits(
                        acting_user,
                        project=project,
                        change_action=ActionEvents.USER_REVERT,
                        request=request,
                        change_details={"username": target_user.username},
                        translations=translations,
                    ):
                        reverted += 1
                    else:
                        skipped_failed += 1

        # A component can enter the project between the count and selection.
        skipped_newer = max(0, total - attempted)
        return {
            "reverted": reverted,
            "skipped": skipped_newer + skipped_failed,
            "skipped_newer": skipped_newer,
            "skipped_failed": skipped_failed,
        }


class Change(BackupAuthorshipMixin, UserDisplayMixin):
    ACTIONS_DICT: ClassVar[dict[int, StrOrPromise]] = dict(ActionEvents.choices)
    ACTION_STRINGS: ClassVar[dict[str, int]] = {
        name.lower().replace(" ", "-"): value for value, name in ActionEvents.choices
    }

    ACTIONS_REVERTABLE = ACTIONS_REVERTABLE
    ACTIONS_CONTENT = ACTIONS_CONTENT
    ACTIONS_REPOSITORY = ACTIONS_REPOSITORY
    ACTIONS_REPOSITORY_STATUS = ACTIONS_REPOSITORY_STATUS
    ACTIONS_SHOW_CONTENT = ACTIONS_SHOW_CONTENT
    ACTIONS_MERGE_FAILURE = ACTIONS_MERGE_FAILURE
    ACTIONS_ADDON = ACTIONS_ADDON

    ACTION_NAMES: ClassVar[dict[str, int]] = {
        str(name): value for value, name in ActionEvents.choices
    }
    AUTO_ACTIONS: ClassVar[dict[ActionEvents, StrOrPromise]] = {
        # Translators: Name of event in the history
        ActionEvents.LOCK: gettext_lazy(
            "The component was automatically locked because of an alert."
        ),
        # Translators: Name of event in the history
        ActionEvents.UNLOCK: gettext_lazy(
            "Fixing an alert automatically unlocked the component."
        ),
    }

    unit = models.ForeignKey(
        "trans.Unit", null=True, on_delete=models.deletion.CASCADE, db_index=False
    )
    language = models.ForeignKey(
        "lang.Language", null=True, on_delete=models.deletion.CASCADE, db_index=False
    )
    project = models.ForeignKey(
        "trans.Project", null=True, on_delete=models.deletion.CASCADE, db_index=False
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        null=True,
        on_delete=models.deletion.CASCADE,
        db_index=False,
    )
    category = models.ForeignKey(
        "trans.Category", null=True, on_delete=models.deletion.CASCADE, db_index=False
    )
    component = models.ForeignKey(
        "trans.Component", null=True, on_delete=models.deletion.CASCADE, db_index=False
    )
    translation = models.ForeignKey(
        "trans.Translation",
        null=True,
        on_delete=models.deletion.CASCADE,
        db_index=False,
    )
    comment = models.ForeignKey(
        "trans.Comment", null=True, on_delete=models.deletion.SET_NULL
    )
    suggestion = models.ForeignKey(
        "trans.Suggestion", null=True, on_delete=models.deletion.SET_NULL
    )
    announcement = models.ForeignKey(
        "trans.Announcement", null=True, on_delete=models.deletion.SET_NULL
    )
    screenshot = models.ForeignKey(
        "screenshots.Screenshot",
        null=True,
        on_delete=models.deletion.SET_NULL,
    )
    alert = models.ForeignKey(
        "trans.Alert", null=True, on_delete=models.deletion.SET_NULL
    )
    addon = models.ForeignKey(
        "addons.Addon",
        null=True,
        on_delete=models.deletion.SET_NULL,
        related_name="+",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.deletion.CASCADE
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        related_name="+",
        db_index=False,
        on_delete=models.deletion.CASCADE,
    )
    timestamp = models.DateTimeField(auto_now_add=True)
    action = models.IntegerField(
        choices=ActionEvents.choices, default=ActionEvents.CHANGE
    )
    target = models.TextField(default="", blank=True)
    old = models.TextField(default="", blank=True)
    details = models.JSONField(default=dict)
    # Private snapshot for comment history, including after the comment is deleted.
    mentions = models.JSONField(null=True, editable=False)
    mention_users: dict[int, User] | None = None

    objects = ChangeManager.from_queryset(ChangeQuerySet)()

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        # ruff: ignore[mutable-class-default]
        indexes = [
            models.Index(
                fields=["-timestamp", "action"],
                name="trans_change_action_idx",
            ),
            models.Index(
                fields=["project", "-timestamp", "action"],
                condition=Q(project__isnull=False),
                name="trans_change_project_idx",
            ),
            models.Index(
                fields=["workspace", "-timestamp", "action"],
                condition=Q(workspace__isnull=False),
                name="trans_change_workspace_idx",
            ),
            models.Index(
                fields=["language", "-timestamp", "action"],
                condition=Q(language__isnull=False),
                name="trans_change_language_idx",
            ),
            models.Index(
                fields=["project", "language", "-timestamp", "action"],
                condition=Q(project__isnull=False) & Q(language__isnull=False),
                name="trans_change_prj_language_idx",
            ),
            models.Index(
                fields=["component", "-timestamp", "action"],
                condition=Q(component__isnull=False),
                name="trans_change_component_idx",
            ),
            models.Index(
                fields=["translation", "-timestamp", "action"],
                condition=Q(translation__isnull=False),
                name="trans_change_translation_idx",
            ),
            models.Index(
                fields=["category", "-timestamp", "action"],
                condition=Q(category__isnull=False),
                name="trans_change_category_idx",
            ),
            models.Index(
                fields=["-timestamp"],
                condition=Q(action=ActionEvents.ANNOUNCEMENT),
                name="trans_change_announce_idx",
            ),
            models.Index(
                fields=["language", "component", "-timestamp"],
                condition=Q(component__isnull=False) & Q(language__isnull=False),
                name="trans_change_lang_comp_idx",
            ),
            models.Index(
                fields=["language", "category", "-timestamp"],
                condition=Q(category__isnull=False) & Q(language__isnull=False),
                name="trans_change_lang_cat_idx",
            ),
            models.Index(
                fields=["unit", "-timestamp", "action"],
                condition=Q(unit__isnull=False),
                name="trans_change_unit_idx",
            ),
            models.Index(
                fields=["-timestamp"],
                condition=Q(action__in=ACTIONS_ADDON)
                & Q(project__isnull=True)
                & Q(category__isnull=True)
                & Q(component__isnull=True),
                name="trans_change_site_addon_idx",
            ),
            models.Index(
                fields=["project", "-timestamp"],
                condition=Q(action__in=ACTIONS_ADDON)
                & Q(project__isnull=False)
                & Q(component__isnull=True),
                name="trans_change_proj_addon_idx",
            ),
            models.Index(
                fields=["user", "-timestamp", "action"],
                name="trans_change_user_idx",
            ),
        ]
        verbose_name = "history event"
        verbose_name_plural = "history events"

    def __str__(self) -> str:
        # Translators: condensed rendering of a change action in history
        return gettext("%(action)s at %(time)s on %(translation)s") % {
            "action": self.get_action_display(),
            "time": self.timestamp,
            "translation": self.translation
            or self.component
            or self.project
            or self.workspace,
        }

    def __init__(self, *args, **kwargs) -> None:
        if not args and not kwargs.get("pk") and not kwargs.get("id"):
            apply_backup_authorship(kwargs)
        for attr in ("user", "author"):
            user = kwargs.get(attr)
            if user is not None and hasattr(user, "get_token_user"):
                # ProjectToken / ProjectUser integration
                kwargs[attr] = user.get_token_user()
        user = kwargs.get("user")
        self._anonymous_user = user is not None and not user.is_authenticated
        if self._anonymous_user:
            kwargs["user"] = None
        super().__init__(*args, **kwargs)
        # Database loading uses positional values, including deferred fields;
        # fixture loading uses keyword fields with an existing primary key.
        # Only newly constructed history entries should receive provenance.
        if not args and self.pk is None:
            self.details = deepcopy(self.details)
            self.details.setdefault("change_origin", get_change_origin())
        if not self.pk:
            self.fixup_references()

    def save(self, *args, **kwargs) -> None:
        self.fixup_references()
        self.check_user()

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with lock_change_projects([self], using):
            super().save(*args, **kwargs)

        if self.is_last_content_change_storable():
            translation = cast("Translation", self.translation)
            # Update cache for stats so that it does not have to hit
            # the database again
            translation.stats.last_change_cache = self
            # Update currently loaded
            if translation.stats.is_loaded:
                translation.stats.fetch_last_change()
            # Update stats at the end of transaction
            transaction.on_commit(self.update_cache_last_change)
            # Make sure stats is updated at the end of transaction
            translation.invalidate_cache()

        if self.action == ActionEvents.RENAME_PROJECT:
            Change.objects.generate_project_rename_lookup()

        self.log_event()

    def get_absolute_url(self) -> str:
        """Return link either to unit or translation."""
        if self.unit is not None:
            return self.unit.get_absolute_url()
        if self.screenshot is not None:
            return self.screenshot.get_absolute_url()
        if self.path_object is not None:
            return self.path_object.get_absolute_url()
        return "/"

    def check_user(self) -> None:
        """Report and warn about missing actors on new history entries."""
        if not self._state.adding or self.user_id is not None or self._anonymous_user:
            return
        # Message reporting captures the calling stack instead of a synthetic exception.
        report_message(
            "History entry created without a user",
            level="error",
            project=self.project,
            extra_log=f"Change action: {self.action}",
        )
        warnings.warn(
            "History entry created without a user",
            RuntimeWarning,
            stacklevel=3,
        )

    def log_event(self) -> None:
        if self.action in ACTIONS_LOG:
            message = self.get_action_display()
            # Task logs are visible without contribution.view_author. History
            # keeps the actor and author for viewers allowed to see them.
            if self.target:
                message = f"{message}: {self.target}"
            if self.translation:
                self.translation.log_info("%s", message)
            elif self.component:
                self.component.log_info("%s", message)
            elif self.project:
                self.project.log_info("%s", message)
            else:
                LOGGER.info("%s", message)

    @cached_property
    def path_object(
        self,
    ) -> (
        Translation
        | Component
        | Category
        | Project
        | Workspace
        | ProjectLanguage
        | CategoryLanguage
        | Language
        | None
    ):
        """Object linked from the change path."""
        if self.translation is not None:
            return self.translation
        if self.component is not None:
            if self.language is not None:
                translation = self.component.translation_set.filter(
                    language=self.language
                ).first()
                if translation is not None:
                    translation.component = self.component
                    translation.language = self.language
                    return translation
            return self.component
        if self.category is not None:
            if self.language is not None:
                return CategoryLanguage(self.category, self.language)
            return self.category
        if self.project is not None:
            if self.language is not None:
                return ProjectLanguage(self.project, self.language)
            return self.project
        if self.language is not None:
            return self.language
        if self.workspace is not None:
            return self.workspace
        return None

    @staticmethod
    def get_last_change_cache_key(translation_id: int) -> str:
        return f"last-content-change-{translation_id}"

    @classmethod
    def store_last_change(cls, translation: Translation, change: Change | None) -> None:
        translation.stats.last_change_cache = change
        cache_key = cls.get_last_change_cache_key(translation.id)
        cache.set(cache_key, change.pk if change else 0, 180 * 86400)

    def is_last_content_change_storable(self) -> bool:
        return self.translation_id is not None

    def update_cache_last_change(self) -> None:
        self.store_last_change(cast("Translation", self.translation), self)

    def fixup_references(self) -> None:
        """
        Update references based to least specific one.

        Update Change.fill_in_prefetched together with this one
        """
        if origin := automation_origin.get():
            self.details |= {"automation_origin": origin}
        if self.unit:
            self.translation = self.unit.translation
        if self.screenshot:
            self.translation = self.screenshot.translation
        if self.translation:
            self.component = self.translation.component
            self.language = self.translation.language
        if self.component:
            self.project = self.component.project
            self.category = self.component.category
        elif self.category:
            self.project = self.category.project
        if self.project:
            self.workspace = self.project.workspace
        if (self.user is None or not self.user.is_authenticated) and (
            ip_address := self.get_ip_address()
        ):
            self.details["ip_address"] = ip_address

    @property
    def plural_count(self) -> int:
        return self.details.get("count", 1)

    @property
    def auto_status(self) -> bool:
        return self.details.get("auto", False)

    def get_action_display(self) -> str:  # type: ignore[no-redef]
        return str(self.ACTIONS_DICT.get(self.action, self.action))

    def get_state_display(self) -> StrOrPromise:
        state = self.details.get("state")
        if state is None:
            return ""
        return StringState(state).label

    def get_old_state_display(self) -> StrOrPromise:
        """Return the previous state label if the change altered the state."""
        old_state = self.parse_revert_state(self.details)
        if old_state is None or old_state == self.details.get("state"):
            return ""
        return old_state.label

    def get_origin_display(self) -> StrOrPromise:
        origin = self.details.get("change_origin")
        if not isinstance(origin, dict):
            return ""
        scope = origin.get("scope")
        if not isinstance(scope, str):
            return ""
        return {
            "api": pgettext_lazy("Change origin badge", "API"),
            "ui": pgettext_lazy("Change origin badge", "Web"),
            "repository": pgettext_lazy("Change origin badge", "Repository"),
            "system": pgettext_lazy("Change origin badge", "System"),
            "automation": pgettext_lazy("Change origin badge", "Automation"),
        }.get(scope, "")

    def get_origin_description(self) -> StrOrPromise:
        """Explain the origin, including any recorded automation identifiers."""
        origin = self.details.get("change_origin")
        if not isinstance(origin, dict):
            return ""
        scope = origin.get("scope")
        if not isinstance(scope, str):
            return ""
        if scope == "automation":
            automation = origin.get("automation")
            if (
                isinstance(automation, dict)
                and isinstance(automation.get("addon_id"), int)
                and isinstance(automation.get("activity_id"), int)
            ):
                return (
                    pgettext(
                        "Change origin tooltip",
                        "Created by automation #%(addon_id)s (run #%(activity_id)s).",
                    )
                    % automation
                )
            return pgettext_lazy("Change origin tooltip", "Created by an automation.")
        return {
            "api": pgettext_lazy(
                "Change origin tooltip",
                "Initiated through the API using an authentication token.",
            ),
            "ui": pgettext_lazy(
                "Change origin tooltip", "Initiated through the web interface."
            ),
            "repository": pgettext_lazy(
                "Change origin tooltip",
                "Imported from translation files in the repository.",
            ),
            "system": pgettext_lazy(
                "Change origin tooltip",
                "Created by Weblate without a recorded initiating request.",
            ),
        }.get(scope, "")

    def is_merge_failure(self) -> bool:
        return self.action in ACTIONS_MERGE_FAILURE

    def can_revert(self) -> bool:
        return (
            self.unit is not None
            and self.action in ACTIONS_REVERTABLE
            and self.get_revert_state() is not None
        )

    @staticmethod
    def parse_revert_state(details: dict[str, Any]) -> StringState | None:
        try:
            return StringState(details["old_state"])
        except (KeyError, TypeError, ValueError):
            return None

    def get_revert_state(self) -> StringState | None:
        return self.parse_revert_state(self.details)

    @staticmethod
    def permitted_revert_state(
        state: StringState, unit: Unit, user: User
    ) -> StringState:
        """Restore content without copying read-only state or unauthorized approval."""
        if state == STATE_READONLY or (
            state == STATE_APPROVED
            and (
                not unit.translation.enable_review
                or not user.has_perm("unit.review", unit)
            )
        ):
            return STATE_TRANSLATED
        return state

    def get_latest_user_revert_target(self) -> tuple[str, StringState] | None:
        if self.unit_id is None or self.user_id is None:
            return None

        boundary_old: str | None = None
        boundary_state: StringState | None = None
        history = (
            Change.objects.filter(unit_id=self.unit_id, action__in=ACTIONS_REVERTABLE)
            .order_by("-timestamp", "-pk")
            .values_list("pk", "user_id", "old", "details")
        )
        for pk, user_id, old, details in history.iterator(chunk_size=100):
            if boundary_old is None and (pk != self.pk or user_id != self.user_id):
                return None
            if user_id != self.user_id:
                break
            boundary_state = self.parse_revert_state(details)
            if boundary_state is None:
                return None
            boundary_old = old

        if boundary_old is None or boundary_state is None:
            return None
        return boundary_old, boundary_state

    @transaction.atomic
    def revert_user_edits(
        self,
        user: User,
        *,
        project: Project | None = None,
        change_action: ActionEvents = ActionEvents.USER_REVERT,
        author: User | None = None,
        request=None,
        change_details: dict[str, str] | None = None,
        translations: dict[int, Translation] | None = None,
    ) -> bool:
        if self.unit is None or self.action not in ACTIONS_REVERTABLE:
            return False

        from weblate.checks.locks import check_project_read_lock  # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.source import source_project_gate  # ruff: ignore[import-outside-top-level]

        unit = cast("Unit", self.unit)
        component = unit.translation.component

        while True:
            gate_project_id = component.project_id
            # Component moves take the source gate before the check boundary.
            # Hold both through translation, including its nested source operation.
            # A rollback of this savepoint releases both locks before retrying.
            with transaction.atomic():
                with (
                    source_project_gate([gate_project_id]),
                    check_project_read_lock(component),
                ):
                    if component.project_id == gate_project_id:
                        locked_unit = unit.__class__.objects.select_for_update().get(
                            pk=unit.pk
                        )
                        if project is not None:
                            from weblate.trans.models.component import Component  # ruff: ignore[import-outside-top-level]

                            # A component can move after the change queryset was selected.
                            # Keep its owner fixed through the translation and history write.
                            current_project_id = (
                                Component.objects.select_for_update()
                                .values_list("project_id", flat=True)
                                .get(pk=locked_unit.translation.component_id)
                            )
                            if current_project_id != project.pk:
                                return False
                        revert_target = self.get_latest_user_revert_target()
                        if revert_target is None:
                            return False

                        # Reuse the pending cache invalidation for edits to the same translation.
                        if translations is not None:
                            if locked_unit.translation_id in translations:
                                locked_unit.translation = translations[
                                    locked_unit.translation_id
                                ]
                            else:
                                translations[locked_unit.translation_id] = (
                                    locked_unit.translation
                                )
                        target, state = revert_target
                        return locked_unit.translate(
                            user,
                            split_plural(target),
                            self.permitted_revert_state(state, locked_unit, user),
                            change_action=change_action,
                            author=author,
                            request=request,
                            select_for_update=False,
                            change_details=change_details,
                            # The text was stored before, possibly with a different limit
                            validate_length=False,
                        )
                transaction.set_rollback(True)

    @transaction.atomic
    def revert(
        self,
        user: User,
        *,
        change_action: ActionEvents = ActionEvents.REVERT,
        author: User | None = None,
        request=None,
        change_details: dict[str, str] | None = None,
    ) -> bool:
        if self.unit is None or self.action not in ACTIONS_REVERTABLE:
            return False

        unit = cast("Unit", self.unit)
        locked_unit = unit.__class__.objects.select_for_update().get(pk=unit.pk)
        state = self.get_revert_state()
        if state is None:
            return False

        return locked_unit.translate(
            user,
            split_plural(self.old),
            self.permitted_revert_state(state, locked_unit, user),
            change_action=change_action,
            author=author,
            request=request,
            select_for_update=False,
            change_details=change_details,
            # The text was stored before, possibly with a different limit
            validate_length=False,
        )

    def show_source(self) -> bool:
        """Whether to show content as source change."""
        return self.action in {
            ActionEvents.SOURCE_CHANGE,
            ActionEvents.NEW_SOURCE,
            ActionEvents.NEW_SOURCE_UPLOAD,
            ActionEvents.NEW_SOURCE_REPO,
        }

    def show_diff(self) -> bool:
        """Whether to show content as diff."""
        return self.action in {
            ActionEvents.EXPLANATION,
            ActionEvents.EXTRA_FLAGS,
        }

    def show_removed_string(self) -> bool:
        """Whether to show content as source change."""
        return self.action == ActionEvents.STRING_REMOVE

    def show_content(self) -> bool:
        """Whether to show content as translation."""
        return self.action in ACTIONS_SHOW_CONTENT or self.action in ACTIONS_REVERTABLE

    def get_details_display(
        self, *, viewer: User | AnonymousUser | None = None, trusted: bool = False
    ) -> StrOrPromise:
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.visibility import can_view_contributor
        from weblate.trans.change_display import (  # ruff: ignore[import-outside-top-level]
            ChangeDetailsRenderFactory,
        )

        if (
            not trusted
            and not can_view_contributor(viewer, self)
            and self.action != ActionEvents.COMMENT
        ):
            return ""
        strategy = ChangeDetailsRenderFactory.get_strategy(self, viewer=viewer)
        return strategy.render_details(self)

    def get_distance(self) -> int:
        """Return exact edit distance for small changes and an estimate for large ones."""
        old, target = self.old, self.target
        if not old:
            return len(target)
        if not target:
            return len(old)
        if len(old) * len(target) <= MAX_EXACT_DISTANCE_PAIRS:
            return DamerauLevenshtein.distance(old, target)

        # Bound quadratic work on stored, translator-controlled content. Trim
        # shared affixes so isolated insertions and deletions count accurately.
        start = 0
        old_end, target_end = len(old), len(target)
        prefix_end = min(old_end, target_end)
        while start < prefix_end and old[start] == target[start]:
            start += 1
        while (
            old_end > start
            and target_end > start
            and old[old_end - 1] == target[target_end - 1]
        ):
            old_end -= 1
            target_end -= 1
        return Hamming.distance(old[start:old_end], target[start:target_end], pad=True)

    def get_source(self) -> str:
        return self.details.get("source", cast("Unit", self.unit).source)

    def get_ip_address(self) -> str | None:
        if ip_address := self.details.get("ip_address"):
            return ip_address
        if self.suggestion and (
            ip_address := self.suggestion.userdetails.get("address")
        ):
            return ip_address
        if self.comment and (ip_address := self.comment.userdetails.get("address")):
            return ip_address
        return None

    def show_unit_state(self) -> bool:
        return "state" in self.details and self.action not in {
            ActionEvents.SUGGESTION,
            ActionEvents.SUGGESTION_DELETE,
            ActionEvents.SUGGESTION_CLEANUP,
        }

    def get_uuid(self) -> UUID:
        """Return uuid for this change."""
        return uuid5(WEBLATE_UUID_NAMESPACE, f"{self.action}.{self.id}")

    def fill_in_prefetched(self) -> None:
        """
        Fill in prefetched data into nested objects.

        - Based on fixup_references.
        - Uses data from prefetch_for_render
        """
        if self.unit:
            self.unit.translation = cast("Translation", self.translation)
        if self.screenshot:
            self.screenshot.translation = cast("Translation", self.translation)
        if self.translation:
            self.translation.component = cast("Component", self.component)
            if self.language_id is not None:
                self.translation.language = cast("Language", self.language)
        if self.component:
            if self.component.project_id == self.project_id:
                self.component.project = cast("Project", self.project)
            if self.component.category_id == self.category_id:
                self.component.category = cast("Category", self.category)
        if self.project and self.project.workspace_id == self.workspace_id:
            self.project.workspace = self.workspace


@receiver(post_save, sender=Change)
@disable_for_loaddata
def change_notify(sender, instance: Change, created: bool = False, **kwargs) -> None:
    # ruff: ignore[import-outside-top-level]
    from weblate.accounts.notifications import (
        dispatch_changes_notifications,
    )

    dispatch_changes_notifications([instance])
