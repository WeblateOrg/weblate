# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Literal

from django.conf import settings
from django.db import transaction

from weblate.utils.change_origin import capture_change_origin
from weblate.utils.errors import report_error
from weblate.utils.lock import LockScope, WeblateLockTimeoutError
from weblate.utils.tracing import start_span

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from weblate.trans.models import Component, Translation

type CheckStatsKind = Literal["component", "translation"]


_pending_stats: ContextVar[dict[object, Callable[[], None]] | None] = ContextVar(
    "pending_check_stats", default=None
)


@contextmanager
def defer_check_stats() -> Generator[None]:
    """Let the outermost check operation release its locks before refreshing stats."""
    if _pending_stats.get() is not None:
        yield
        return

    pending: dict[object, Callable[[], None]] = {}
    token = _pending_stats.set(pending)
    operation_failed = True
    try:
        yield
        operation_failed = False
    finally:
        _pending_stats.reset(token)
        if pending:
            with start_span(op="checks.stats_refresh"):
                _refresh_stats(pending.values(), operation_failed=operation_failed)


def _refresh_stats(
    callbacks: Iterable[Callable[[], None]], *, operation_failed: bool
) -> None:
    stats_error = None
    for callback in callbacks:
        try:
            callback()
        except Exception as error:
            if operation_failed or stats_error is not None:
                report_error("refreshing check statistics", exception=error)
            else:
                stats_error = error
    if stats_error is not None:
        raise stats_error


def schedule_check_stats(callback: Callable[[], None], *, key: object = None) -> None:
    """Refresh stats only for committed work, including successful savepoints."""
    refresh = capture_change_origin(callback)

    def after_commit() -> None:
        pending = _pending_stats.get()
        if pending is None:
            refresh()
        else:
            pending.setdefault(object() if key is None else key, refresh)

    transaction.on_commit(after_commit)


def schedule_component_check_stats(component: Component) -> None:
    schedule_check_stats(
        partial(
            _refresh_with_retry,
            partial(component.invalidate_cache, serialize_stats=True),
            "component",
            component.pk,
        ),
        key=("component", component.pk),
    )


def refresh_translation_check_stats(
    translation: Translation, *, update_parents: bool = True
) -> None:
    translation.require_full_stats_rebuild()
    translation.invalidate_cache(
        update_stats_parents=update_parents, serialize_stats=True
    )


def schedule_translation_check_stats(
    translation: Translation, *, update_parents: bool
) -> None:
    schedule_check_stats(
        partial(
            _refresh_with_retry,
            partial(
                refresh_translation_check_stats,
                translation,
                update_parents=update_parents,
            ),
            "translation",
            translation.pk,
        )
    )


def _refresh_with_retry(
    refresh: Callable[[], None], kind: CheckStatsKind, object_id: int
) -> None:
    try:
        refresh()
    except WeblateLockTimeoutError as error:
        if (
            settings.CELERY_TASK_ALWAYS_EAGER
            or error.lock.scope != LockScope.STATS_UPDATE.label
        ):
            raise

        from weblate.checks.tasks import retry_check_stats  # ruff: ignore[import-outside-top-level]

        retry_check_stats.delay(kind, object_id)
