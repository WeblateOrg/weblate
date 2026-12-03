#!/usr/bin/env python3

# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from setuptools import setup
from setuptools.command.build_py import build_py


class WeblateBuildPy(build_py):
    def find_package_modules(
        self, package: str, package_dir: str
    ) -> list[tuple[str, str, str]]:
        """Filter settings.py from built module."""
        result = super().find_package_modules(package, package_dir)
        return [
            item
            for item in result
            if item[2] != "weblate/settings.py" and item[1] != "tests"
        ]


setup(cmdclass={"build_py": WeblateBuildPy})
