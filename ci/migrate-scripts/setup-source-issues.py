# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.apps import apps

from weblate.utils.state import STATE_APPROVED

Component = apps.get_model("trans", "Component")
Comment = apps.get_model("trans", "Comment")
Label = apps.get_model("trans", "Label")
component = Component.objects.get(slug="test")
units = component.source_translation.unit_set.filter(
    source__in=["Hello, world!\n", "Thank you for using Weblate."]
)
units.update(state=STATE_APPROVED, original_state=STATE_APPROVED)
legacy = Label.objects.create(
    project=component.project, name="Source needs review", color="red"
)
other = Label.objects.create(
    project=component.project, name="Keep this label", color="blue"
)
for unit in units:
    unit.labels.add(legacy, other)
    Comment.objects.bulk_create([Comment(unit=unit, comment="Existing discussion")])
