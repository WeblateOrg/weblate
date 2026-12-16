# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from weblate.utils.management.base import WeblateLangCommand

if TYPE_CHECKING:
    from weblate.trans.models.unit import UnitQuerySet


class Command(WeblateLangCommand):
    help = "updates checks for units"

    def get_units(self, **options) -> UnitQuerySet:
        return super().get_units(**options).with_source_issues()

    def handle(self, *args, **options) -> None:
        translations = {}
        for unit in self.iterate_units(*args, **options):
            unit.run_checks()
            if unit.translation.id not in translations:
                translations[unit.translation.id] = unit.translation

        for translation in translations.values():
            translation.invalidate_cache()
