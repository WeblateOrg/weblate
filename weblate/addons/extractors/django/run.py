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
    # The runner is started in the repository checkout, which is untrusted.
    # Importing Weblate creates the Celery app, whose Django fixup prepends the
    # working directory to sys.path. Do all imports from the trusted runner
    # directory so that repository files can never be imported as modules.
    repository = os.getcwd()
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    django.setup()

    # ruff: ignore[import-outside-top-level]
    from weblate.addons.extractors.django.command import Command

    os.chdir(repository)

    Command().run_from_argv(
        [
            sys.executable,
            "weblate-extract-makemessages",
            *sys.argv[1:],
        ]
    )


if __name__ == "__main__":
    main()
