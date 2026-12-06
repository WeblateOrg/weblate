# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Set Matplotlib's environment before its first import."""

from __future__ import annotations

import os
from contextlib import suppress

from weblate.utils.data import data_path


def prepare_matplotlib_environment() -> None:
    # Weblate installations often have a read-only home directory. Keep the
    # generated cache with other application caches and use a headless backend.
    cache_dir = data_path("cache") / "matplotlib"
    with suppress(OSError):
        cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MPLCONFIGDIR", str(cache_dir))
    os.environ.setdefault("MPLBACKEND", "Agg")
