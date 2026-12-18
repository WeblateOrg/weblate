# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy

from weblate.checks.base import BaseCheck

if TYPE_CHECKING:
    from weblate.trans.models import Unit


class SourceIssueCheck(BaseCheck):
    """Report comments maintain this check independently of string content."""

    version_added = "2027.1"
    check_id = "source_issue"
    name = gettext_lazy("Reported source issue")
    description = gettext_lazy("Review the unresolved source issue in the comments.")
    source = True
    target = True
    glossary = True
    ignore_untranslated = False
    ignore_readonly = False

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        return unit.has_source_issue

    def check_target_unit(
        self, sources: list[str], targets: list[str], unit: Unit
    ) -> bool:
        return self.check_source_unit(sources, unit)
