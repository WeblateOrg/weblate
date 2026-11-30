# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Bound database work caused by user-supplied search expressions."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from time import monotonic
from typing import TYPE_CHECKING, cast

from django.db import connections
from django.db.utils import OperationalError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from django.db.backends.base.base import BaseDatabaseWrapper

SEARCH_REGEX_BUDGET_SECONDS = 5


class SearchBudgetExceededError(Exception):
    """The database budget for a regex search has expired."""


@dataclass
class SearchBudget:
    deadline: float | None = None
    expired: bool = False

    def activate(self) -> None:
        if self.expired:
            raise SearchBudgetExceededError
        if self.deadline is None:
            self.deadline = monotonic() + SEARCH_REGEX_BUDGET_SECONDS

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
        if self.deadline is None or sql.lstrip().upper().startswith(
            ("SAVEPOINT", "ROLLBACK", "RELEASE SAVEPOINT", "COMMIT")
        ):
            return execute(sql, params, many, context)

        remaining = round((self.deadline - monotonic()) * 1000)
        if remaining <= 0:
            self.expired = True
            self.deadline = None
            raise SearchBudgetExceededError

        connection = cast("BaseDatabaseWrapper", context["connection"])
        # Use the driver cursor so these housekeeping statements do not enter
        # the execute wrapper recursively. Restore the previous timeout for
        # pooled connections and unrelated queries.
        with connection.connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            previous = cursor.fetchone()[0]
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, false)", (str(remaining),)
            )
            try:
                return execute(sql, params, many, context)
            except OperationalError as error:
                if getattr(error.__cause__, "sqlstate", None) == "57014":
                    self.expired = True
                    self.deadline = None
                    raise SearchBudgetExceededError from error
                raise
            finally:
                try:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, false)",
                        (previous,),
                    )
                except Exception:
                    # A canceled query can leave an enclosing transaction
                    # aborted. The enclosing savepoint restores SET on
                    # rollback. An autocommit connection is discarded if its
                    # previous setting cannot be restored.
                    if not connection.in_atomic_block:
                        connection.close()


_active_budget: ContextVar[SearchBudget | None] = ContextVar(
    "active_search_budget", default=None
)


def activate_search_budget() -> None:
    """Start one deadline for all regex statements in this operation."""
    if budget := _active_budget.get():
        budget.activate()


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
        _active_budget.reset(token)


def with_search_budget[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Keep one budget across parsing and evaluation in non-HTTP callers."""

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with search_budget_session():
            return function(*args, **kwargs)

    return wrapped
