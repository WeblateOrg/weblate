# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import batched, groupby
from operator import attrgetter
from typing import TYPE_CHECKING, ClassVar, NotRequired, TypedDict, cast

import httpx2
from django import forms
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext_lazy

from weblate.addons.base import BaseAddon
from weblate.addons.events import AddonActivityLogReason, AddonEvent, AddonEventOutcome
from weblate.addons.forms import BaseAddonForm
from weblate.checks.ai import AI_CHECKS, evaluation_fingerprint
from weblate.checks.models import CHECKS
from weblate.machinery.base import MachineryRateLimitError, MachineTranslationError
from weblate.machinery.evaluation import EvaluationResponseError
from weblate.machinery.llm import BaseLLMTranslation
from weblate.machinery.models import (
    MACHINERY,
    machinery_settings_for_project,
    resolve_installation,
)
from weblate.trans.actions import ACTIONS_CONTENT, ActionEvents
from weblate.trans.alerts.registry import update_alerts
from weblate.trans.models import Unit
from weblate.utils.errors import report_message
from weblate.utils.forms import QueryField
from weblate.utils.lock import LockScope, WeblateLock
from weblate.utils.search_budget import SearchBudgetExceededError, with_search_budget

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from weblate.addons.models import Addon
    from weblate.auth.models import User
    from weblate.machinery.evaluation import EvaluationIssue
    from weblate.trans.models import Category, Change, Component, Project
    from weblate.trans.models.unit import UnitQuerySet


def available_evaluation_services(configured: Iterable[str]) -> list[str]:
    """Return configured services that support quality evaluation."""
    available = [
        key
        for key in configured
        if key.partition(":")[0] in MACHINERY
        and issubclass(MACHINERY[key.partition(":")[0]], BaseLLMTranslation)
    ]
    counts = Counter(key.partition(":")[0] for key in available)
    return available + [
        engine
        for engine, count in counts.items()
        if count == 1 and engine not in available
    ]


class AIEvaluationConfiguration(TypedDict, total=False):
    service: str
    q: str
    interval: str
    on_change: bool
    on_update: bool


class AIEvaluationResult(TypedDict):
    evaluated: int
    failed: int
    skipped: int
    errors: NotRequired[list[str]]
    rate_limited: NotRequired[int]


class EvaluationServiceUnavailableError(MachineTranslationError):
    """The configured evaluation service could not be resolved."""


class AIEvaluationForm(BaseAddonForm[AIEvaluationConfiguration, "AIEvaluationAddon"]):
    public_configuration_fields = frozenset(
        {"service", "q", "interval", "on_change", "on_update"}
    )
    service = forms.ChoiceField(label=gettext_lazy("Evaluation service"))
    q = QueryField(initial="state:>=translated")
    interval = forms.ChoiceField(
        label=gettext_lazy("Evaluation frequency"),
        initial="weekly",
        choices=(
            ("disabled", gettext_lazy("Disabled")),
            ("daily", gettext_lazy("Daily")),
            ("weekly", gettext_lazy("Weekly")),
            ("monthly", gettext_lazy("Monthly")),
        ),
    )
    on_change = forms.BooleanField(
        label=gettext_lazy("Evaluate translation changes"), required=False
    )
    on_update = forms.BooleanField(
        label=gettext_lazy("Evaluate repository updates"), required=False
    )

    def __init__(
        self,
        user: User | None,
        addon: AIEvaluationAddon,
        instance: Addon | None = None,
        *args: object,
        **kwargs: object,
    ) -> None:
        super().__init__(user, addon, instance, *args, **kwargs)
        service_field = cast("forms.ChoiceField", self.fields["service"])
        if addon.documentation_build:
            service_field.choices = [
                (key, service.name)
                for key, service in MACHINERY.items()
                if issubclass(service, BaseLLMTranslation)
            ]
            return
        storage = addon.instance
        project = storage.project
        if storage.component is not None:
            project = storage.component.project
        elif storage.category is not None:
            project = storage.category.project
        configured = (
            project.get_machinery_settings()
            if project
            else machinery_settings_for_project()
        )
        available = available_evaluation_services(configured)
        choices = [
            (key, f"{MACHINERY[key.partition(':')[0]].name} ({key})")
            for key in available
        ]
        for key, configuration in configured.items():
            if key not in available:
                continue
            if slug := configuration.get("_installation_slug"):
                alias = f"{key.partition(':')[0]}:{slug}"
                choices.append(
                    (alias, f"{MACHINERY[key.partition(':')[0]].name} ({alias})")
                )
        service_field.choices = choices


def effective_evaluator(component: Component) -> Addon | None:
    """Prefer component, nearest category, project, then site configuration."""
    categories = []
    category = component.category
    while category is not None:
        categories.append(category.pk)
        category = category.category

    def priority(addon: Addon) -> tuple[int, int]:
        if addon.component_id:
            return (0, addon.pk)
        if addon.category_id:
            return (1 + categories.index(addon.category_id), addon.pk)
        return (5 if addon.project_id else 6, addon.pk)

    return min(
        (
            addon
            for addon in component.addons_cache.addons
            if addon.name == AIEvaluationAddon.name
        ),
        key=priority,
        default=None,
    )


def refresh_evaluation_checks(unit: Unit) -> None:
    unit.clear_checks_cache()
    unit.source_unit.clear_checks_cache()
    unit.source_unit.run_checks()
    unit.translation.invalidate_cache()


class AIEvaluationAddon(
    BaseAddon[AIEvaluationConfiguration, AIEvaluationConfiguration]
):
    name = "weblate.ai.quality"
    verbose = gettext_lazy("AI quality evaluation")
    description = gettext_lazy(
        "Evaluates existing translations using an LLM and records quality checks."
    )
    alert = "AIEvaluationUnavailable"
    settings_form = AIEvaluationForm
    icon = "language.svg"
    events: ClassVar[set[AddonEvent]] = {
        AddonEvent.EVENT_CHANGE,
        AddonEvent.EVENT_COMPONENT_UPDATE,
        AddonEvent.EVENT_DAILY,
        AddonEvent.EVENT_MANUAL,
    }
    INTERVALS: ClassVar[dict[str, int]] = {"daily": 1, "weekly": 7, "monthly": 30}

    def __init__(self, storage: Addon) -> None:
        super().__init__(storage)
        self.storage_id = storage.pk

    def normalize_configuration(
        self, configuration: AIEvaluationConfiguration
    ) -> AIEvaluationConfiguration:
        return {
            "service": configuration.get("service", ""),
            "q": configuration.get("q", "state:>=translated"),
            "interval": configuration.get("interval", "weekly"),
            "on_change": configuration.get("on_change", False),
            "on_update": configuration.get("on_update", False),
        }

    def cleanup_checks(self) -> None:
        storage_id = self.instance.pk or self.storage_id
        units = Unit.objects.filter(
            check__name__in=AI_CHECKS, check__metadata__addon_id=storage_id
        ).distinct()
        for unit in units.iterator(chunk_size=200):
            unit.check_set.filter(
                name__in=AI_CHECKS, metadata__addon_id=storage_id
            ).delete()
            refresh_evaluation_checks(unit)

    def configure(self, configuration: AIEvaluationConfiguration) -> None:
        if (
            self.instance.pk is not None
            and configuration != self.instance.configuration
        ):
            with transaction.atomic():
                type(self.instance).objects.select_for_update().get(pk=self.instance.pk)
                self.cleanup_checks()
                self.instance.state = {}
                super().configure(configuration)
        else:
            super().configure(configuration)

    def post_uninstall(self) -> None:
        self.cleanup_checks()
        self.refresh_diagnostics()

    def post_configure_run(self) -> None:
        self.refresh_diagnostics()

    def refresh_diagnostics(self) -> None:
        # Refresh diagnostics without initiating paid requests.
        for component in self.instance.affected_components():
            component.drop_addons_cache()
            update_alerts(component, {self.alert})

    def is_schedule_due(self, component: Component) -> bool:
        interval = self.INTERVALS.get(self.get_configuration()["interval"])
        if interval is None:
            return False
        last_run = self.get_component_state(component).get("last_run")
        if not isinstance(last_run, str):
            return True
        try:
            last_date = date.fromisoformat(last_run)
        except ValueError:
            return True
        return timezone.now().date() - last_date >= timedelta(days=interval)

    def queue(
        self,
        components: list[Component],
        *,
        activity_log_id: int | None = None,
        unit_ids: list[int] | None = None,
        scheduled: bool = False,
    ) -> AddonEventOutcome:
        from weblate.addons.tasks import evaluate_quality  # ruff: ignore[import-outside-top-level]

        component_ids = [
            component.pk
            for component in components
            if not component.is_glossary
            and (effective := effective_evaluator(component)) is not None
            and effective.pk == self.instance.pk
            and (not scheduled or self.is_schedule_due(component))
        ]
        if not component_ids:
            return AddonEventOutcome.skipped(AddonActivityLogReason.NOT_APPLICABLE)
        evaluate_quality.delay_on_commit(
            self.instance.pk,
            component_ids,
            self.get_configuration(),
            unit_ids=unit_ids,
            scheduled=scheduled,
            activity_log_id=activity_log_id,
        )
        return AddonEventOutcome.pending()

    def manual(
        self,
        component: Component | None = None,
        category: Category | None = None,
        project: Project | None = None,
        activity_log_id: int | None = None,
    ) -> AddonEventOutcome:
        return self.queue(
            list(
                self.resolve_components(
                    component=component, category=category, project=project
                )
            ),
            activity_log_id=activity_log_id,
        )

    def daily(
        self,
        component: Component | None = None,
        category: Category | None = None,
        project: Project | None = None,
        activity_log_id: int | None = None,
    ) -> AddonEventOutcome:
        if settings.BACKGROUND_TASKS == "never":
            return AddonEventOutcome.skipped(
                AddonActivityLogReason.BACKGROUND_TASKS_DISABLED
            )
        return self.queue(
            list(
                self.resolve_components(
                    component=component, category=category, project=project
                )
            ),
            scheduled=True,
            activity_log_id=activity_log_id,
        )

    def component_update(
        self, component: Component, activity_log_id: int | None = None
    ) -> AddonEventOutcome:
        if not self.get_configuration()["on_update"]:
            return AddonEventOutcome.skipped(AddonActivityLogReason.NOT_APPLICABLE)
        return self.queue([component], activity_log_id=activity_log_id)

    def check_change_action(self, change: Change) -> bool:
        return (
            self.get_configuration()["on_change"]
            and change.unit_id is not None
            and change.action in ACTIONS_CONTENT
            and change.action != ActionEvents.ENFORCED_CHECK
        )

    def change_event(
        self, change: Change, activity_log_id: int | None = None
    ) -> AddonEventOutcome:
        if not self.check_change_action(change):
            return AddonEventOutcome.skipped(AddonActivityLogReason.NO_RELEVANT_CHANGES)
        unit = change.unit
        if unit is None:
            return AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
        unit_ids = (
            list(unit.unit_set.values_list("pk", flat=True))
            if unit.is_source
            else [unit.pk]
        )
        return self.queue(
            [unit.translation.component],
            unit_ids=unit_ids,
            activity_log_id=activity_log_id,
        )


def evaluation_units(
    component: Component, configuration: AIEvaluationConfiguration
) -> UnitQuerySet:
    return (
        Unit.objects.filter(translation__component=component)
        .exclude(source_unit_id=F("pk"))
        .exclude(source_unit_id__isnull=True)
        .search(configuration["q"], enforce_contributor_permissions=False)
    )


def evaluation_eligible(unit: Unit) -> bool:
    return (
        unit.translated
        and not unit.readonly
        and not unit.is_source
        and not unit.translation.component.is_glossary
        and any(
            not CHECKS[name].should_skip(unit) for name in AI_CHECKS if name in CHECKS
        )
    )


@dataclass(frozen=True)
class EvaluationSnapshot:
    fingerprint: str
    last_updated: datetime


@dataclass(frozen=True)
class EvaluatedUnitSnapshot:
    """Content versions required to safely route one evaluated target."""

    unit: EvaluationSnapshot
    source_unit_id: int
    source_unit: EvaluationSnapshot


def evaluation_snapshot(unit: Unit) -> EvaluationSnapshot:
    return EvaluationSnapshot(evaluation_fingerprint(unit), unit.last_updated)


def evaluation_batches(units: UnitQuerySet, batch_size: int) -> Iterator[list[Unit]]:
    ordered = units.select_related(
        "translation__component__project",
        "translation__language",
        "translation__plural",
        "source_unit",
    ).order_by("translation_id", "position", "pk")
    for _translation_id, translation_units in groupby(
        ordered.iterator(chunk_size=200), key=attrgetter("translation_id")
    ):
        eligible = (unit for unit in translation_units if evaluation_eligible(unit))
        for batch in batched(eligible, batch_size):
            yield list(batch)


def apply_evaluation(
    unit: Unit, issues: list[EvaluationIssue], *, addon_id: int, fingerprint: str
) -> None:
    """Replace one unit's findings inside the validated batch transaction."""
    names = []
    for name in AI_CHECKS:
        if name not in CHECKS or CHECKS[name].should_skip(unit):
            continue
        findings = [issue for issue in issues if f"ai_{issue['category']}" == name]
        if not findings:
            continue
        names.append(name)
        check, _created = unit.check_set.get_or_create(name=name)
        if check.metadata.get("fingerprint") != fingerprint:
            check.dismissed = False
        check.metadata = {
            "issues": findings,
            "fingerprint": fingerprint,
            "addon_id": addon_id,
        }
        check.save(update_fields=["metadata", "dismissed"])
    unit.check_set.filter(name__in=AI_CHECKS).exclude(name__in=names).delete()
    refresh_evaluation_checks(unit)


def store_evaluation_batch(
    addon: AIEvaluationAddon,
    units: list[Unit],
    results: dict[int, list[EvaluationIssue]],
    configuration: AIEvaluationConfiguration,
    snapshots: dict[int, EvaluationSnapshot],
) -> bool:
    """Apply the whole batch only while every participating unit is current."""
    from weblate.addons.models import Addon  # ruff: ignore[import-outside-top-level]

    with transaction.atomic():
        storage = Addon.objects.select_for_update().filter(pk=addon.instance.pk).first()
        if storage is None or storage.addon.get_configuration() != configuration:
            return False
        locked = {
            item.pk: item
            for item in Unit.objects.filter(pk__in=snapshots)
            .order_by("pk")
            .select_for_update()
        }
        if locked.keys() != snapshots.keys() or any(
            evaluation_snapshot(current) != snapshots[pk]
            for pk, current in locked.items()
        ):
            return False
        component = locked[units[0].pk].translation.component
        effective = effective_evaluator(component)
        if effective is None or effective.pk != storage.pk:
            return False
        unit_ids = {unit.pk for unit in units}
        selected_ids = set(
            evaluation_units(component, configuration)
            .filter(pk__in=unit_ids)
            .values_list("pk", flat=True)
        )
        if selected_ids != unit_ids:
            return False
        for unit in units:
            current = locked[unit.pk]
            if (
                current.source_unit_id != unit.source_unit_id
                or current.translation_id != unit.translation_id
                or not evaluation_eligible(current)
            ):
                return False
        # No writes before every member of the shared context has been validated.
        for unit in units:
            apply_evaluation(
                locked[unit.pk],
                results[unit.pk],
                addon_id=storage.pk,
                fingerprint=snapshots[unit.pk].fingerprint,
            )
    return True


def get_evaluation_service(project: Project, service_key: str) -> BaseLLMTranslation:
    configured = project.get_machinery_settings()
    message = "The configured evaluation service is unavailable."
    try:
        installation = resolve_installation(service_key, project)
    except ValueError as error:
        raise EvaluationServiceUnavailableError(message) from error
    if installation.selector not in available_evaluation_services(configured):
        raise EvaluationServiceUnavailableError(message)
    service_class = cast("type[BaseLLMTranslation]", MACHINERY[installation.engine])
    return service_class(configured[installation.selector])


def evaluation_error_summary(error: Exception, status: int | None) -> str:
    if isinstance(error, SearchBudgetExceededError):
        return "Evaluation search exceeded its database time limit"
    if isinstance(error, EvaluationServiceUnavailableError):
        return "Evaluation service unavailable"
    if isinstance(error, EvaluationResponseError):
        return "Invalid evaluation response"
    if isinstance(error, MachineryRateLimitError) or status in {429, 456}:
        return "Service rate limit or quota exceeded"
    if status is not None:
        return "Service returned an HTTP error"
    if isinstance(error, httpx2.TimeoutException):
        return "Evaluation request timed out"
    if isinstance(error, httpx2.HTTPError):
        return "Evaluation request failed"
    return "Evaluation service failed"


def log_evaluation_error(
    component: Component,
    error: Exception,
    *,
    service: BaseLLMTranslation | None = None,
    batch_size: int | None = None,
) -> str:
    """Log safe diagnostic details and return the short activity summary."""
    response = getattr(error, "response", None)
    status = response.status_code if isinstance(response, httpx2.Response) else None
    summary = evaluation_error_summary(error, status)
    detail = str(error) if isinstance(error, EvaluationResponseError) else summary
    context = f"AI quality evaluation for {component.full_slug}"
    if batch_size is not None:
        context += f" (batch size {batch_size})"
    if service is not None:
        context += f" using {service.mtid}"
    message = f"{context}: {detail} ({type(error).__name__})"
    if status is not None:
        message += f" [HTTP {status}]"
    if service is None:
        report_message(message, skip_error_reporting=True)
    else:
        service.log_handled_error(message, include_exception=False)
    return summary


@with_search_budget
# ruff: ignore[complex-structure]
def evaluate_component(
    addon: AIEvaluationAddon,
    component: Component,
    configuration: AIEvaluationConfiguration,
    unit_ids: Iterable[int] | None,
    *,
    scheduled: bool,
    evaluated_unit_ids: set[int] | None = None,
    evaluated_unit_snapshots: dict[int, EvaluatedUnitSnapshot] | None = None,
) -> AIEvaluationResult:
    from weblate.addons.models import Addon  # ruff: ignore[import-outside-top-level]

    result: AIEvaluationResult = {"evaluated": 0, "failed": 0, "skipped": 0}
    lock = WeblateLock(scope=LockScope.AI_EVALUATION, key=component.pk)
    with lock:
        component.drop_addons_cache()
        effective = effective_evaluator(component)
        if (
            effective is None
            or effective.pk != addon.instance.pk
            or effective.addon.get_configuration() != configuration
            or component.is_glossary
        ):
            return result
        addon = AIEvaluationAddon(effective)
        if scheduled and not addon.is_schedule_due(component):
            return result
        try:
            update_alerts(component, {addon.alert})
            service = get_evaluation_service(
                component.project, configuration["service"]
            )
        except (MachineTranslationError, httpx2.HTTPError) as error:
            result["errors"] = [log_evaluation_error(component, error)]
            return result
        units = evaluation_units(component, configuration)
        if unit_ids is not None:
            units = units.filter(pk__in=unit_ids)
        # ruff: ignore[too-many-statements-in-try-clause]
        try:
            for batch in evaluation_batches(units, service.batch_size):
                # Stop a queued sweep when its installation changes or disappears.
                if not Addon.objects.filter(
                    pk=effective.pk, configuration=effective.configuration
                ).exists():
                    result["skipped"] += len(batch)
                    break
                if service.is_rate_limited():
                    result["skipped"] += len(batch)
                    result["rate_limited"] = result.get("rate_limited", 0) + len(batch)
                    continue
                snapshots = {
                    item.pk: evaluation_snapshot(item)
                    for unit in batch
                    for item in (unit, unit.source_unit)
                }
                try:
                    issues = service.evaluate_batch(batch)
                except (MachineTranslationError, httpx2.HTTPError) as error:
                    service.apply_rate_limit(error)
                    summary = log_evaluation_error(
                        component, error, service=service, batch_size=len(batch)
                    )
                    errors = result.setdefault("errors", [])
                    if summary not in errors:
                        errors.append(summary)
                    result["failed"] += len(batch)
                    continue
                if store_evaluation_batch(
                    addon, batch, issues, configuration, snapshots
                ):
                    result["evaluated"] += len(batch)
                    if evaluated_unit_ids is not None:
                        evaluated_unit_ids.update(unit.pk for unit in batch)
                    if evaluated_unit_snapshots is not None:
                        evaluated_unit_snapshots.update(
                            {
                                unit.pk: EvaluatedUnitSnapshot(
                                    unit=snapshots[unit.pk],
                                    source_unit_id=unit.source_unit.pk,
                                    source_unit=snapshots[unit.source_unit.pk],
                                )
                                for unit in batch
                            }
                        )
                else:
                    result["skipped"] += len(batch)
        except SearchBudgetExceededError as error:
            summary = log_evaluation_error(component, error, service=service)
            errors = result.setdefault("errors", [])
            if summary not in errors:
                errors.append(summary)
            return result
        if unit_ids is None and not result["failed"] and not result["skipped"]:
            with transaction.atomic():
                storage = (
                    Addon.objects.select_for_update()
                    .filter(
                        pk=effective.pk,
                        configuration=effective.configuration,
                    )
                    .first()
                )
                if storage is not None:
                    addon.update_component_state(
                        component,
                        lambda state: state.update(
                            {"last_run": timezone.now().date().isoformat()}
                        ),
                    )
    return result
