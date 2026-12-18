# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from collections import defaultdict
from datetime import timedelta
from typing import TYPE_CHECKING, ClassVar

from django.db.models import Count, F, Q
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from weblate.checks.base import BatchCheckMixin, CodeDescriptionMixin, SourceCheck
from weblate.utils.html import format_html_join_comma
from weblate.utils.state import FUZZY_STATES, STATE_EMPTY

if TYPE_CHECKING:
    from collections.abc import Iterable

    from weblate.checks.models import Check
    from weblate.trans.models import Component, Unit

# Matches (s) not followed by alphanumeric chars or at the end
PLURAL_MATCH = re.compile(r"\w\(s\)(\W|\Z)")


class OptionalPluralCheck(SourceCheck):
    """Check for not used plural form."""

    check_id = "optional_plural"
    name = gettext_lazy("Unpluralised")
    description = gettext_lazy(
        "The string is used as plural, but not using plural forms."
    )

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        if len(sources) > 1:
            return False
        return len(PLURAL_MATCH.findall(sources[0])) > 0


class EllipsisCheck(CodeDescriptionMixin, SourceCheck):
    """Check for using "..." instead of "…"."""

    check_id = "ellipsis"
    name = gettext_lazy("Ellipsis")
    # Translators: dots and ellipsis are punctuation examples, formatted for display.
    description_template = gettext_lazy(
        "The string uses three dots {dots} instead of an ellipsis character {ellipsis}."
    )
    description_values: ClassVar[dict[str, str]] = {"dots": "...", "ellipsis": "…"}
    description = format_lazy(description_template, **description_values)

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        return "..." in sources[0]


class SourceMaxLengthCheck(SourceCheck):
    """Check whether source leaves enough room for translations."""

    check_id = "source-max-length"
    name = gettext_lazy("Source string length")
    description = gettext_lazy(
        "Source string is close to or exceeds the configured maximum length for "
        "translations."
    )

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        if not unit.all_flags.has_value("max-length"):
            return False
        try:
            max_length = unit.all_flags.get_value("max-length")
        except ValueError:
            return True

        try:
            replace = self.get_replacement_function(unit)
            if unit.translation.component.source_language.is_base({"en"}):
                return any(
                    len(replace(source)) * 100 > max_length * 85 for source in sources
                )
            return any(len(replace(source)) > max_length for source in sources)
        except ValueError:
            return True


class MultipleFailingCheck(SourceCheck, BatchCheckMixin):
    """Check whether there are more failing checks on this translation."""

    check_id = "multiple_failures"
    name = gettext_lazy("Multiple failing checks")
    description = gettext_lazy(
        "The translations in several languages have failing checks."
    )

    def get_related_checks(self, unit_ids: Iterable[int]):
        # ruff: ignore[import-outside-top-level]
        from weblate.checks.models import Check

        return (
            Check.objects.filter(unit__source_unit_id__in=unit_ids)
            .exclude(unit_id__in=unit_ids)
            .select_related("unit__translation")
        )

    def check_source_unit(self, sources: list[str], unit: Unit):
        if unit.translation.component.batch_checks:
            return self.handle_batch(unit, unit.translation.component)
        return self._check_unit(unit)

    def _check_unit(self, unit: Unit) -> bool:
        related = (
            self.get_related_checks([unit.pk])
            .values_list("unit__translation", flat=True)
            .distinct()
        )
        # We only need to know whether two translations are affected.
        return len(related[:2]) >= 2

    def check_component(self, component: Component) -> Iterable[Unit]:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        source_translation = component.get_source_translation()
        if source_translation is None:
            return []

        unit_id_and_check_count = (
            self.get_related_checks(
                source_translation.unit_set.values_list("pk", flat=True)
            )
            .values_list("unit__source_unit_id")
            .annotate(translation_count=Count("unit__translation_id", distinct=True))
            .filter(translation_count__gte=2)
        )
        return (
            Unit.objects.prefetch()
            .prefetch_bulk()
            .filter(
                id__in=unit_id_and_check_count.values_list(
                    "unit__source_unit_id", flat=True
                )
            )
        )

    def get_description(self, check_obj: Check):
        related = self.get_related_checks([check_obj.unit_id]).select_related(
            "unit__translation__language",
            "unit__translation__component__project",
            "unit__translation__component__category__project",
            "unit__translation__component__category__category__project",
            "unit__translation__component__category__category__category__project",
        )
        if not related:
            return super().get_description(check_obj)

        checks = defaultdict(list)

        for check in related:
            checks[check.name].append(check)

        return format_html(
            "{}<dl>{}</dl>",
            gettext("Following checks are failing:"),
            format_html_join(
                "\n",
                "<dt>{}</dt><dd>{}</dd>",
                (
                    (
                        check_list[0].get_name(),
                        format_html_join_comma(
                            '<a href="{}">{}</a>',
                            (
                                (
                                    check.unit.get_absolute_url(),
                                    str(check.unit.translation.language),
                                )
                                for check in check_list
                            ),
                        ),
                    )
                    for check_list in checks.values()
                ),
            ),
        )


class LongUntranslatedCheck(SourceCheck, BatchCheckMixin):
    check_id = "long_untranslated"
    name = gettext_lazy("Long untranslated")
    description = gettext_lazy("The string has not been translated for a long time.")
    version_added = "4.1"

    def check_source_unit(self, sources: list[str], unit: Unit) -> bool:
        component = unit.translation.component
        if component.batch_checks:
            return self.handle_batch(unit, component)
        return self._check_unit(unit)

    def _check_unit(self, unit: Unit) -> bool:
        if unit.timestamp > timezone.now() - timedelta(days=90):
            return False

        component = unit.translation.component
        component_stats = component.stats
        if component_stats.is_loaded:
            component_translated_percent = component_stats.translated_percent
        else:
            stats_data = component_stats.load()
            if {"all", "translated"} <= stats_data.keys():
                component_stats.set_data(stats_data)
                component_translated_percent = component_stats.translated_percent
            else:
                # Avoid rebuilding full component stats just for this check.
                component_data = self.get_component_translated_percent(component)
                component_total = component_data["total"] or 0
                component_translated_percent = (
                    100
                    * (component_total - (component_data["not_translated"] or 0))
                    / component_total
                    if component_total
                    else 0
                )
        if component_translated_percent <= 0:
            return False

        states = list(unit.unit_set.values_list("state", flat=True))
        total = len(states)
        not_translated = states.count(STATE_EMPTY) + sum(
            states.count(state) for state in FUZZY_STATES
        )
        translated_percent = 100 * (total - not_translated) / total
        return total and 2 * translated_percent < component_translated_percent

    @staticmethod
    def get_component_translated_percent(component: Component):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        return Unit.objects.filter(translation__component=component).aggregate(
            total=Count("pk"),
            not_translated=Count(
                "pk", filter=Q(state__in=[STATE_EMPTY, *FUZZY_STATES])
            ),
        )

    def check_component(self, component: Component) -> Iterable[Unit]:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Unit

        component_stats = self.get_component_translated_percent(component)
        total = component_stats["total"] or 0
        if total == 0:
            return []
        component_translated_percent = (
            100 * (total - (component_stats["not_translated"] or 0)) / total
        )

        result = (
            Unit.objects.filter(
                translation__component=component,
                source_unit__timestamp__lt=timezone.now() - timedelta(days=90),
            )
            .values_list("source_unit_id")
            .annotate(
                total=Count("state"),
                not_translated=Count(
                    "state", filter=Q(state__in=[STATE_EMPTY, *FUZZY_STATES])
                ),
            )
            .filter(total__gt=0)
            .annotate(
                translated_percent=100 * (F("total") - F("not_translated")) / F("total")
            )
        ).filter(translated_percent__lt=component_translated_percent / 2)
        return (
            Unit.objects.prefetch()
            .prefetch_bulk()
            .filter(id__in=result.values_list("source_unit_id", flat=True))
        )
