# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Minimal Sphinx configuration for extraction-only builds."""

from docutils.parsers.rst.directives.misc import Include

project = "Documentation"
extensions: list[str] = []
exclude_patterns: list[str] = ["_build", "locales"]

# Docutils converts the :parser: option of the include directive by importing
# the named module. This happens while parsing the directive, before it honors
# file_insertion_enabled from the bundled docutils.conf, so remove the option to
# keep documents from importing code. The include directive registered by
# Sphinx inherits this option table.
Include.option_spec = {
    name: conversion
    for name, conversion in (Include.option_spec or {}).items()
    if name != "parser"
}
