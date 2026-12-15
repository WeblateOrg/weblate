# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import contextlib
import json
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import time
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, cast

import httpx2
from celery.schedules import crontab
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpRequest
from django.utils import timezone
from django.utils.timezone import now

from weblate.addons.cdn_worker import OUTPUT_LIMIT
from weblate.addons.events import (
    AddonActivityLogReason,
    AddonActivityLogStatus,
    AddonEvent,
    AddonEventOutcome,
)
from weblate.addons.models import (
    Addon,
    AddonActivityLog,
    branch_repository_scope,
    branch_subscribers,
    execute_addon_event,
    handle_addon_event,
    handle_daily_addon_event,
    handle_scoped_addon_event,
)
from weblate.addons.utils import is_remote_cdn_source
from weblate.lang.models import Language
from weblate.trans.exceptions import FileParseError
from weblate.trans.models import Change, Component, Project
from weblate.trans.validators import TranslationTextTooLongError
from weblate.utils.celery import app
from weblate.utils.change_origin import acting_user_context
from weblate.utils.hash import calculate_checksum
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.requests import (
    fetch_restricted_asset_url,
)
from weblate.utils.search_budget import SearchBudgetExceededError
from weblate.utils.validators import validate_filename
from weblate.vcs.base import RepositoryError, get_repository_error_diagnoses

if TYPE_CHECKING:
    from celery import Celery, Task

    from weblate.addons.ai import AIEvaluationConfiguration
    from weblate.addons.consistency import LanguageConsistencyAddon

IGNORED_TAGS = {"script", "style"}
BRANCH_DISCOVERY_RETRIES = 3


def is_transient_repository_error(error: RepositoryError) -> bool:
    """Retry only failures likely to go away, not configuration or access errors."""
    if isinstance(error.__cause__, subprocess.TimeoutExpired):
        return True
    return any(
        diagnosis["code"] == "temporary_failure"
        for diagnosis in (
            *error.diagnoses,
            *get_repository_error_diagnoses(str(error)),
        )
    )


@app.task(trail=False)
def dispatch_branch_create(
    component_id: int, scope: str, branch: str, addon_ids: list[int]
) -> None:
    component = (
        Component.objects.select_related("project")
        .filter(
            pk=component_id,
            vcs="github-app",
            project__enable_hooks=True,
            linked_component__isnull=True,
        )
        .first()
    )
    if component is None or branch_repository_scope(component) != scope:
        return
    for storage in branch_subscribers(component, branch):
        if storage.pk in addon_ids:
            execute_addon_event(
                storage,
                component,
                component,
                AddonEvent.EVENT_BRANCH_CREATE,
                "branch_create",
                args=(component, branch),
            )


@app.task(bind=True, trail=False, max_retries=BRANCH_DISCOVERY_RETRIES)
def discover_branch(
    self: Task, addon_id: int, scope: str, branch: str, activity_log_id: int | None
) -> None:
    from weblate.addons.discovery import BranchDiscoveryAddon  # ruff: ignore[import-outside-top-level]

    outcome = AddonEventOutcome.skipped(AddonActivityLogReason.TARGET_MISSING)
    storage = BranchDiscoveryAddon.installations().filter(pk=addon_id).first()
    if storage is not None and storage.component is not None:
        component = storage.component
        addon = BranchDiscoveryAddon(storage)
        if branch_repository_scope(component) == scope and addon.matches_branch(
            component, branch
        ):
            try:
                with acting_user_context(addon.user):
                    outcome = addon.discover(component, scope, branch)
            except RepositoryError as error:
                transient = is_transient_repository_error(error)
                if transient and self.request.retries < BRANCH_DISCOVERY_RETRIES:
                    raise self.retry(countdown=15 * 2**self.request.retries) from None
                detail = component.error_text(error, localize=False)
                attempts = (
                    f" after {self.request.retries + 1} attempts" if transient else ""
                )
                outcome = AddonEventOutcome.error(
                    result=f"Could not load branch {branch} from the configured remote{attempts}. {detail}"
                )
            except Exception as error:
                if activity_log_id is not None:
                    update_addon_activity_log(
                        activity_log_id,
                        result=str(error),
                        status=AddonActivityLogStatus.ERROR,
                        reason=AddonActivityLogReason.EXECUTION_FAILED,
                    )
                raise
    if activity_log_id is not None:
        update_addon_activity_log(
            activity_log_id,
            result=outcome.result,
            status=outcome.status,
            reason=outcome.reason,
        )


CDN_INPUT_LIMIT = 16 * 1024 * 1024
CDN_MACOS_INPUT_LIMIT = 256 * 1024
CDN_DOCUMENT_TIMEOUT = 20
CDN_TOTAL_TIMEOUT = 60


class CDNProcessingLimitError(Exception):
    """CDN HTML processing exceeded a resource limit."""


def cdn_input_limit() -> int:
    return CDN_MACOS_INPUT_LIMIT if sys.platform == "darwin" else CDN_INPUT_LIMIT


@app.task(trail=False, autoretry_for=(WeblateLockTimeoutError,), retry_backoff=60)
def evaluate_quality(
    addon_id: int,
    component_ids: list[int],
    configuration: AIEvaluationConfiguration,
    *,
    unit_ids: list[int] | None = None,
    scheduled: bool = False,
    activity_log_id: int | None = None,
) -> None:
    from weblate.addons.ai import (  # ruff: ignore[import-outside-top-level]
        AIEvaluationAddon,
        evaluate_component,
        log_evaluation_error,
    )
    from weblate.machinery.base import MachineTranslationError  # ruff: ignore[import-outside-top-level]

    storage = Addon.objects.filter(pk=addon_id, name=AIEvaluationAddon.name).first()
    status = AddonActivityLogStatus.SKIPPED
    results = {}
    if storage is not None and storage.addon.get_configuration() == configuration:
        for component in Component.objects.filter(pk__in=component_ids):
            try:
                result = evaluate_component(
                    AIEvaluationAddon(storage),
                    component,
                    configuration,
                    unit_ids,
                    scheduled=scheduled,
                )
            except (
                MachineTranslationError,
                httpx2.HTTPError,
                SearchBudgetExceededError,
            ) as error:
                result = {
                    "evaluated": 0,
                    "failed": 0,
                    "skipped": 0,
                    "errors": [log_evaluation_error(component, error)],
                }
            result.pop("rate_limited", None)
            results[component.full_slug] = result
            if result.get("errors"):
                status = AddonActivityLogStatus.ERROR
        if results and status != AddonActivityLogStatus.ERROR:
            status = AddonActivityLogStatus.SUCCESS
    if activity_log_id is not None:
        update_addon_activity_log(activity_log_id, result=results, status=status)


def read_component_file(component: Component, filename: str) -> str:
    validate_filename(filename)
    repository = component.repository
    with repository.lock.read():
        resolved = repository.resolve_symlinks(filename)
        path = Path(repository.path, resolved)
        if path.stat().st_size > cdn_input_limit():
            msg = "HTML input exceeds the CDN processing limit"
            raise CDNProcessingLimitError(msg)
        return path.read_text(encoding="utf-8")


def read_cdn_file(component: Component, filename: str) -> str:
    if not is_remote_cdn_source(filename):
        return read_component_file(component, filename)

    return fetch_restricted_asset_url(
        "get",
        filename,
        max_response_size=min(settings.ALLOWED_ASSET_SIZE, cdn_input_limit()),
        allow_private_targets=not settings.ASSET_RESTRICT_PRIVATE,
        private_allowlist=settings.ASSET_PRIVATE_ALLOWLIST,
    ).text


def extract_cdn_strings(content: str, css_selector: str, timeout: float) -> list[str]:
    """Evaluate a selector outside the Celery worker with bounded resources."""
    command = [sys.executable, "-I", str(Path(__file__).with_name("cdn_worker.py"))]
    input_limit = cdn_input_limit()
    if len(content) + len(css_selector) + 64 > input_limit:
        msg = "HTML input exceeds the CDN processing limit"
        raise CDNProcessingLimitError(msg)
    payload = json.dumps(
        {"content": content, "css_selector": css_selector}, ensure_ascii=False
    ).encode()
    if len(payload) > input_limit:
        msg = "HTML input exceeds the CDN processing limit"
        raise CDNProcessingLimitError(msg)
    if timeout <= 0:
        raise subprocess.TimeoutExpired(command, timeout)
    with TemporaryFile() as output:
        subprocess.run(
            command,
            input=payload,
            stdout=output,
            stderr=subprocess.DEVNULL,
            env={"PYTHONUTF8": "1"},
            check=True,
            timeout=min(CDN_DOCUMENT_TIMEOUT, timeout),
        )
        output.seek(0)
        result = output.read(OUTPUT_LIMIT + 1)
    if len(result) > OUTPUT_LIMIT:
        msg = "HTML extraction output exceeds the CDN processing limit"
        raise CDNProcessingLimitError(msg)
    response = json.loads(result)
    if "error" in response:
        raise CDNProcessingLimitError(response["error"])
    return response["strings"]


def parse_cdn_html(addon: Addon, component: Component) -> list[dict[str, str]]:
    source_translation = component.source_translation
    source_units = set(source_translation.unit_set.values_list("source", flat=True))
    # Text mapped to the file it was found in
    units: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    waited = 0.0

    for line, filename in enumerate(addon.configuration["files"].splitlines(), start=1):
        filename = filename.strip()
        remote = is_remote_cdn_source(filename)
        source_label = f"Remote source (line {line})" if remote else filename
        try:
            content = read_cdn_file(component, filename)
        except (
            OSError,
            httpx2.HTTPError,
            ValidationError,
            ValueError,
            CDNProcessingLimitError,
        ) as error:
            errors.append(
                {
                    "filename": source_label,
                    "error": "Could not read remote source" if remote else str(error),
                }
            )
            continue

        started = time.monotonic()
        try:
            strings = extract_cdn_strings(
                content,
                addon.configuration["css_selector"],
                CDN_TOTAL_TIMEOUT - waited,
            )
        except (
            OSError,
            subprocess.SubprocessError,
            CDNProcessingLimitError,
            json.JSONDecodeError,
        ):
            errors.append(
                {
                    "filename": source_label,
                    "error": "HTML processing failed or exceeded its resource limit",
                }
            )
            continue
        finally:
            waited += time.monotonic() - started

        for text in strings:
            if text in source_units or text in units:
                continue
            units[text] = source_label

    # Actually create units
    for text, source_label in units.items():
        try:
            source_translation.add_unit(
                request=None,
                context=calculate_checksum(text),
                source=text,
                target=None,
                author=addon.addon.user,
            )
        except TranslationTextTooLongError:
            # Alert occurrences are stored, so the message is not localized
            errors.append(
                {"filename": source_label, "error": "Translation text too long"}
            )

    if errors:
        for occurrence in errors:
            occurrence.update(addon=addon.name, addon_id=str(addon.pk))
        component.add_alert("CDNAddonError", occurrences=errors)
    else:
        component.delete_alert("CDNAddonError")
    return errors


@app.task(
    trail=False,
    autoretry_for=(WeblateLockTimeoutError,),
    retry_backoff=600,
    retry_backoff_max=3600,
)
def cdn_parse_html(
    addon_id: int, component_id: int, activity_log_id: int | None = None
) -> None:
    try:
        addon = Addon.objects.get(pk=addon_id)
    except Addon.DoesNotExist:
        return

    component = Component.objects.get(pk=component_id)
    errors = parse_cdn_html(addon, component)
    if activity_log_id:
        update_addon_activity_log(
            activity_log_id,
            errors or None,
            status=(
                AddonActivityLogStatus.ERROR
                if errors
                else AddonActivityLogStatus.SUCCESS
            ),
        )


@app.task(
    bind=True,
    trail=False,
    autoretry_for=(WeblateLockTimeoutError,),
    retry_backoff=60,
)
def publish_cdn_files(
    self: Task, addon_id: int, component_id: int, activity_log_id: int | None = None
) -> None:
    from weblate.addons.cdn import CDNFilesAddon  # ruff: ignore[import-outside-top-level]

    addon = (
        Addon.objects.select_related("component", "component__linked_component")
        .filter(pk=addon_id, name=CDNFilesAddon.name, component_id=component_id)
        .first()
    )
    if (
        addon is None
        or addon.component is None
        or not addon.addon.can_process(component=addon.component)
    ):
        if activity_log_id is not None:
            update_addon_activity_log(
                activity_log_id,
                status=AddonActivityLogStatus.SKIPPED,
                reason=AddonActivityLogReason.INCOMPATIBLE_COMPONENT,
            )
        return

    try:
        CDNFilesAddon(addon).publish_files(addon.component)
    except Exception as error:
        will_retry = isinstance(error, WeblateLockTimeoutError) and (
            self.max_retries is None or self.request.retries < self.max_retries
        )
        if activity_log_id is not None and not will_retry:
            update_addon_activity_log(
                activity_log_id,
                "Could not publish translation files to the CDN.",
                status=AddonActivityLogStatus.ERROR,
            )
        raise
    if activity_log_id is not None:
        update_addon_activity_log(
            activity_log_id, status=AddonActivityLogStatus.SUCCESS
        )


def enforce_language_consistency(
    addon: Addon,
    languages,
    fake_request: HttpRequest,
    components,
    log_result: list[str],
) -> bool:
    has_errors = False
    for component in components.iterator():
        # Keep the standard lock ordering: repository first, then component.
        # This avoids inverting the order used by create_translations().
        with component.repository.lock, component.lock:
            missing = languages.exclude(
                Q(translation__component=component) | Q(component=component)
            )
            if not missing:
                continue
            component.commit_pending("language consistency", None)
            for language in missing:
                new_lang = component.add_new_language(
                    language,
                    fake_request,  # type: ignore[arg-type]
                    send_signal=False,
                    create_translations=False,
                )
                if new_lang is None:
                    has_errors = True
                    log_result.append(
                        f"{component.full_slug}: {addon.addon.verbose}: Could not add {language}: {component.new_lang_error_message}"
                    )
                else:
                    log_result.append(
                        f"{component.full_slug}: {addon.addon.verbose}: Added {language}"
                    )
            try:
                component.create_translations_immediate()
            except FileParseError as error:
                has_errors = True
                log_result.append(
                    f"{component.full_slug}: {addon.addon.verbose}: Could not parse translation files: {error}"
                )
    return has_errors


@app.task(
    trail=False,
    autoretry_for=(WeblateLockTimeoutError,),
    retry_backoff=600,
    retry_backoff_max=3600,
)
def language_consistency(
    addon_id: int,
    language_ids: list[int],
    project_id: int | None = None,
    category_id: int | None = None,
    activity_log_id: int | None = None,
) -> None:
    log_result, has_errors = enforce_language_consistency_task(
        addon_id,
        language_ids,
        project_id=project_id,
        category_id=category_id,
    )
    if activity_log_id:
        update_addon_activity_log(
            activity_log_id,
            "\n".join(log_result) if log_result else None,
            status=(
                AddonActivityLogStatus.ERROR
                if has_errors
                else AddonActivityLogStatus.SUCCESS
            ),
        )


@transaction.atomic
def enforce_language_consistency_task(
    addon_id: int,
    language_ids: list[int],
    project_id: int | None = None,
    category_id: int | None = None,
) -> tuple[list[str], bool]:
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.models import Category

    if project_id is not None and category_id is not None:
        msg = "language_consistency cannot receive both project_id and category_id"
        raise ValueError(msg)

    try:
        addon = Addon.objects.get(pk=addon_id)
    except Addon.DoesNotExist:
        return [], False
    languages = Language.objects.filter(id__in=language_ids)
    fake_request = HttpRequest()
    fake_request.user = addon.addon.user

    project = None
    category = None

    # Filter components with missing translation
    if category_id is not None:
        category = Category.objects.get(pk=category_id)
    elif project_id is not None:
        project = Project.objects.get(pk=project_id)
    else:
        msg = "language_consistency requires either project_id or category_id"
        raise ValueError(msg)
    consistency_addon = cast("LanguageConsistencyAddon", addon.addon)
    components = consistency_addon.get_inconsistent_components(
        languages, project=project, category=category
    )

    log_result: list[str] = []

    has_errors = enforce_language_consistency(
        addon, languages, fake_request, components, log_result
    )
    return log_result, has_errors


@app.task(trail=False)
def daily_addons(modulo: bool = True) -> None:
    today = timezone.now()
    addons = Addon.objects.filter(event__event=AddonEvent.EVENT_DAILY).select_related(
        "component__project", "category", "project"
    )
    if modulo:
        addons = addons.annotate(hourmod=F("id") % 24).filter(hourmod=today.hour)
    handle_daily_addon_event(addons)


@app.task(trail=False)
def run_addon_manually(addon_id: int, user_id: int | None = None) -> None:
    from weblate.automation.context import manual_actor  # ruff: ignore[import-outside-top-level]

    try:
        addon = Addon.objects.select_related("component", "category", "project").get(
            pk=addon_id
        )
    except Addon.DoesNotExist:
        return

    if not addon.can_run_manually:
        return

    from weblate.automation.addon import AutomationAddon  # ruff: ignore[import-outside-top-level]

    if isinstance(addon.addon, AutomationAddon):
        try:
            addon.addon.schedule_manual_run(user_id=user_id)
        except ValidationError:
            # Old queued/manual callers must not bypass context validation.
            return
        return

    token = manual_actor.set(user_id)
    try:
        handle_scoped_addon_event([addon], AddonEvent.EVENT_MANUAL, "manual")
    finally:
        manual_actor.reset(token)


def update_addon_activity_log(
    pk: int,
    result: object | None = None,
    status: AddonActivityLogStatus | None = None,
    reason: AddonActivityLogReason | None = None,
    task_count: int | None = None,
) -> None:
    with transaction.atomic(savepoint=False):
        try:
            addon_activity_log = AddonActivityLog.objects.select_for_update().get(id=pk)
        except AddonActivityLog.DoesNotExist:
            # The log entry can disappear while an async add-on task is queued or
            # retrying, for example when the triggering component or add-on is
            # deleted and cascades the activity row away.
            return
        if task_count is None:
            addon_activity_log.update_activity(result, status=status, reason=reason)
        else:
            update_fanout_activity_log(
                addon_activity_log,
                result,
                status=(
                    status if status is not None else AddonActivityLogStatus.SUCCESS
                ),
                reason=reason,
                task_count=task_count,
            )
        addon_activity_log.save(update_fields=["details", "status"])


def update_fanout_activity_log(
    activity_log: AddonActivityLog,
    result: object | None,
    *,
    status: AddonActivityLogStatus,
    reason: AddonActivityLogReason | None,
    task_count: int,
) -> None:
    """Record one task result and finalize after the entire fan-out completes."""
    if task_count < 1:
        msg = "task_count must be positive"
        raise ValueError(msg)

    details = activity_log.details or {}
    progress = details.get("task_progress")
    if not isinstance(progress, dict):
        progress = {
            "total": task_count,
            "completed": 0,
            "success": 0,
            "error": 0,
            "skipped": 0,
        }
        details["task_progress"] = progress
    activity_log.details = details
    activity_log.update_activity(result)

    status = AddonActivityLogStatus(status)
    status_key = status.name.lower()
    progress["total"] = task_count
    progress["completed"] = int(progress.get("completed", 0)) + 1
    progress[status_key] = int(progress.get(status_key, 0)) + 1
    if status == AddonActivityLogStatus.SKIPPED and reason is not None:
        progress.setdefault("reason", reason.value)

    if progress["completed"] < task_count:
        activity_log.update_activity(status=AddonActivityLogStatus.PENDING)
        return

    if progress.get("error"):
        final_status = AddonActivityLogStatus.ERROR
    elif progress.get("success"):
        final_status = AddonActivityLogStatus.SUCCESS
    elif progress.get("skipped"):
        final_status = AddonActivityLogStatus.SKIPPED
    else:
        final_status = AddonActivityLogStatus.PENDING

    final_reason = None
    if final_status == AddonActivityLogStatus.SKIPPED:
        reason_value = progress.get("reason")
        if isinstance(reason_value, str):
            with contextlib.suppress(ValueError):
                final_reason = AddonActivityLogReason(reason_value)
    activity_log.update_activity(status=final_status, reason=final_reason)


@app.task(trail=False)
def cleanup_addon_activity_log() -> None:
    """Cleanup old add-on activity log entries."""
    AddonActivityLog.objects.filter(
        created__lt=now() - timedelta(days=settings.ADDON_ACTIVITY_LOG_EXPIRY)
    ).delete()


@app.task(
    trail=False,
    autoretry_for=(WeblateLockTimeoutError,),
    retry_backoff=60,
)
@transaction.atomic
def postconfigure_addon(addon_id: int, addon: Addon | None = None) -> None:
    if addon is None:
        addon = Addon.objects.get(pk=addon_id)
    addon.addon.post_configure_run()


@app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs: object) -> None:
    sender.add_periodic_task(crontab(minute=45), daily_addons.s(), name="daily-addons")
    sender.add_periodic_task(
        crontab(hour=0, minute=40),  # Not to run on minute 0 to spread the load
        cleanup_addon_activity_log.s(),
        name="cleanup-addon-activity-log",
    )


@app.task(trail=True)
def addon_change(change_ids: list[int], **kwargs) -> None:
    """
    Process add-on change events for a list of changes.

    This task retrieves add-ons that are subscribed to change events and
    applies the change event to each relevant add-on.
    """
    addons = list(Addon.objects.filter(event__event=AddonEvent.EVENT_CHANGE))
    category_ids_cache: dict[int | None, set[int]] = {None: set()}

    def get_category_ids(change: Change) -> set[int]:
        if change.category_id not in category_ids_cache:
            category = change.category
            category_ids: set[int] = set()
            while category is not None:
                category_ids.add(category.pk)
                category = category.category
            category_ids_cache[change.category_id] = category_ids
        return category_ids_cache[change.category_id]

    for change in Change.objects.filter(pk__in=change_ids).prefetch_for_render():
        change.fill_in_prefetched()
        # Filter addons for this change
        change_addons = [
            addon
            for addon in addons
            if (addon.component_id is None or addon.component_id == change.component_id)
            and (addon.project_id is None or addon.project_id == change.project_id)
            and (
                addon.category_id is None
                or (
                    # to ensure that addons configured on ancestor categories
                    # are also considered
                    change.component_id is not None
                    and addon.category_id in get_category_ids(change)
                )
            )
            and addon.addon.check_change_action(change)
        ]
        if change_addons:
            handle_addon_event(
                AddonEvent.EVENT_CHANGE,
                "change_event",
                (change,),
                addon_queryset=change_addons,
                project=change.project,
                component=change.component,
                translation=change.translation,
            )
