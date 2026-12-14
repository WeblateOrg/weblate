# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Deadline shared by remote commands during repository validation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

REPOSITORY_VALIDATION_TIMEOUT = 60
_validation_deadline: ContextVar[float | None] = ContextVar(
    "repository_validation_deadline", default=None
)


@contextmanager
def repository_validation_deadline() -> Generator[None, None, None]:
    """Apply one deadline even when validation retries recursively."""
    if _validation_deadline.get() is not None:
        yield
        return
    token = _validation_deadline.set(monotonic() + REPOSITORY_VALIDATION_TIMEOUT)
    try:
        yield
    finally:
        _validation_deadline.reset(token)


def remaining_validation_timeout(timeout: float) -> float:
    """Shorten a process timeout to the remaining validation time, if any."""
    deadline = _validation_deadline.get()
    if deadline is None:
        return timeout
    return min(timeout, max(0.0, deadline - monotonic()))
