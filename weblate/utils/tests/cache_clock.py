# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from contextlib import contextmanager
from time import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


@contextmanager
def controlled_cache_clock() -> Generator[Callable[[float], None]]:
    """Advance the local-memory cache's clock without waiting for expiry."""
    now = time()

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    clock = SimpleNamespace(time=lambda: now)
    with (
        patch("django.core.cache.backends.base.time", clock),
        patch("django.core.cache.backends.locmem.time", clock),
    ):
        yield advance
