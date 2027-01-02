# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import models
from django.utils.html import format_html
from django.utils.translation import gettext_lazy

from weblate.checks.flags import Flags
from weblate.utils.colors import ColorChoices

if TYPE_CHECKING:
    from typing import Self

LABEL_NAME_MAX_LENGTH = 190


class LabelQuerySet(models.QuerySet["Label", "Label"]):
    def order(self) -> Self:
        return self.order_by("name")


class Label(models.Model):
    project = models.ForeignKey(
        "trans.Project", on_delete=models.deletion.CASCADE, db_index=False
    )
    name = models.CharField(
        verbose_name=gettext_lazy("Label name"), max_length=LABEL_NAME_MAX_LENGTH
    )
    color = models.CharField(
        verbose_name=gettext_lazy("Color"),
        max_length=30,
        choices=ColorChoices.choices,
        blank=False,
        default=None,
    )
    description = models.CharField(
        verbose_name=gettext_lazy("Label description"),
        default="",
        max_length=250,
        blank=True,
    )

    objects = LabelQuerySet.as_manager()

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        # ruff: ignore[mutable-class-default]
        unique_together = [("project", "name")]
        verbose_name = "label"
        verbose_name_plural = "label"

    def __str__(self) -> str:
        return format_html(
            '<span class="align-middle badge label label-{}">{}</span>',
            self.color,
            self.name,
        )

    @property
    def filter_name(self) -> str:
        return f"label:{Flags.format_value(self.name)}"

    def get_destination_label(
        self,
        project_id: int,
        component_slug: str,
        source_names: set[str],
        *,
        using: str,
    ) -> Label:
        """Find the equivalent label or copy it under an available name."""
        labels = Label.objects.using(using)
        defaults = {"color": self.color, "description": self.description}
        destination, _ = labels.get_or_create(
            project_id=project_id, name=self.name, defaults=defaults
        )
        if destination.color == self.color:
            return destination

        index = 1
        while True:
            qualifier = component_slug if index == 1 else f"{component_slug} {index}"
            index += 1
            suffix = f" ({qualifier})"
            name = f"{self.name[: LABEL_NAME_MAX_LENGTH - len(suffix)]}{suffix}"
            # Keep the original names available for their own labels.
            if name in source_names:
                continue
            destination, created = labels.get_or_create(
                project_id=project_id, name=name, defaults=defaults
            )
            if created:
                return destination
