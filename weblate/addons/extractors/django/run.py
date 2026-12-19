# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import sys

import django

os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE", "weblate.addons.extractors.django.settings"
)


def main() -> None:
    django.setup()

    # ruff: ignore[import-outside-top-level]
    from weblate.addons.extractors.django.command import Command

    # The process starts with Python isolation in the trusted runner directory.
    # Enter the repository only after importing Django and bundled code.
    os.chdir(os.environ["WEBLATE_EXTRACT_REPOSITORY_PATH"])

    Command().run_from_argv(
        [
            sys.executable,
            "weblate-extract-makemessages",
            *sys.argv[1:],
        ]
    )


if __name__ == "__main__":
    main()
