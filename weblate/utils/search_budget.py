# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Bound database work caused by user-supplied search expressions."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from math import ceil
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from django.db import connections, transaction
from django.db.utils import OperationalError
from django.utils.translation import gettext

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from django.db.backends.base.base import BaseDatabaseWrapper

SEARCH_REGEX_BUDGET_SECONDS = 5
RELATED_SEARCH_SQL_MARKER = "/* weblate:related-search */"


class SearchBudgetExceededError(Exception):
    """The database budget for a search has expired."""

    def __init__(self, *, related: bool = False) -> None:
        self.related = related
        super().__init__(self.get_message())

    def get_message(self) -> str:
        if self.related:
            return gettext("Search query is too complex.")
        return gettext("Regular expression is too complex.")


def execute_with_local_timeout(
    connection: BaseDatabaseWrapper,
    execute: Callable[[str, object, bool, dict[str, object]], object],
    sql: str,
    params: object,
    many: bool,
    context: dict[str, object],
    timeout_ms: int,
) -> object:
    """Run one statement with a transaction-local PostgreSQL timeout."""
    # A transaction pins the PostgreSQL backend under PgBouncer pooling.
    with transaction.atomic(using=connection.alias):
        # Driver cursors bypass the execute wrapper for housekeeping.
        with connection.connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            previous = cursor.fetchone()[0]
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(timeout_ms),),
            )
        result = execute(sql, params, many, context)
        with connection.connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (previous,),
            )
    return result


@dataclass
class SearchBudget:
    remaining_ms: float | None = None
    expired: bool = False
    original_settings_dict: dict[str, Any] | None = None

    def activate(self, *, related: bool = False) -> None:
        if self.expired:
            raise SearchBudgetExceededError(related=related)
        if self.remaining_ms is None:
            self.remaining_ms = SEARCH_REGEX_BUDGET_SECONDS * 1000
            connection = connections["default"]
            self.original_settings_dict = connection.settings_dict
            # A server-side cursor fetches after execute() returns. Use a
            # client-side cursor so PostgreSQL does the work inside the limit.
            # The original settings dictionary is shared between threads, so
            # replace this connection's reference instead of mutating it.
            connection.settings_dict = {
                **connection.settings_dict,
                "DISABLE_SERVER_SIDE_CURSORS": True,
            }

    def execute(
        self,
        execute: Callable[[str, object, bool, dict[str, object]], object],
        sql: str,
        params: object,
        many: bool,
        context: dict[str, object],
    ) -> object:
        # Transaction control must remain available after cancellation so
        # Django can roll back the savepoint and recover the connection.
        related = RELATED_SEARCH_SQL_MARKER in sql
        if related and self.remaining_ms is None:
            self.activate(related=True)
        if (
            self.remaining_ms is None
            or ("~" not in sql and not related)
            or sql.lstrip()
            .upper()
            .startswith(
                ("BEGIN", "SAVEPOINT", "ROLLBACK", "RELEASE SAVEPOINT", "COMMIT")
            )
        ):
            return execute(sql, params, many, context)

        if self.expired or self.remaining_ms <= 0:
            self.expired = True
            raise SearchBudgetExceededError(related=related)

        connection = cast("BaseDatabaseWrapper", context["connection"])
        started = monotonic()
        try:
            result = execute_with_local_timeout(
                connection,
                execute,
                sql,
                params,
                many,
                context,
                ceil(self.remaining_ms),
            )
        except OperationalError as error:
            if getattr(error.__cause__, "sqlstate", None) == "57014":
                self.expired = True
                raise SearchBudgetExceededError(related=related) from error
            raise
        finally:
            self.remaining_ms -= (monotonic() - started) * 1000
        return result


_active_budget: ContextVar[SearchBudget | None] = ContextVar(
    "active_search_budget", default=None
)


def activate_search_budget(*, related: bool = False) -> None:
    """Start a shared budget for expensive searches in this operation."""
    if budget := _active_budget.get():
        budget.activate(related=related)


@contextmanager
def search_budget_session() -> Generator[SearchBudget, None, None]:
    """Install a budget on the default connection for an HTTP operation."""
    if existing := _active_budget.get():
        yield existing
        return
    budget = SearchBudget()
    token = _active_budget.set(budget)
    try:
        with connections["default"].execute_wrapper(budget.execute):
            yield budget
    finally:
        if budget.original_settings_dict is not None:
            connections["default"].settings_dict = budget.original_settings_dict
        _active_budget.reset(token)


@contextmanager
def regex_query_budget_session() -> Generator[SearchBudget, None, None]:
    """Bound regex queries, sharing an active HTTP search's shorter budget."""
    if (existing := _active_budget.get()) and existing.remaining_ms is not None:
        yield existing
        return
    budget = SearchBudget()
    connection = connections["default"]
    budget.activate()
    try:
        with connection.execute_wrapper(budget.execute):
            yield budget
    finally:
        if budget.original_settings_dict is not None:
            connection.settings_dict = budget.original_settings_dict


def with_search_budget[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Keep one budget across a callable's synchronous database work."""

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with search_budget_session():
            return function(*args, **kwargs)

    return wrapped
