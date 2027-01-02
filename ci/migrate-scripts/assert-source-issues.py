# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.apps import apps

from weblate.auth.data import INTERNAL_BOT
from weblate.utils.state import STATE_APPROVED

Component = apps.get_model("trans", "Component")
component = Component.objects.get(slug="test")
units = component.source_translation.unit_set.filter(
    source__in=["Hello, world!\n", "Thank you for using Weblate."]
)
assert units.count() == 2
assert not component.project.label_set.filter(name="Source needs review").exists()
for unit in units:
    assert unit.state == STATE_APPROVED
    assert unit.labels.filter(name="Keep this label").exists()
    assert (
        unit.comment_set.get(comment="Existing discussion").classification == "general"
    )
    report = unit.comment_set.get(classification="source_issue")
    assert not report.resolved
    assert report.user.username == "weblate:update"
    assert report.user.is_bot
    assert report.user.kind == INTERNAL_BOT
    assert report.user.is_internal
    assert not unit.check_set.get(name="source_issue").dismissed
