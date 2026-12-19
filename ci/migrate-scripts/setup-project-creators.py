# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed Project creators membership before narrowing its project selection."""

from __future__ import annotations

from weblate.auth.models import Group, User

creators = Group.objects.get(
    name="Project creators",
    internal=True,
    defining_project=None,
    defining_workspace=None,
)
assert creators.project_selection == 1
member = User.objects.create_user(
    "project-creator-upgrade", "project-creator-upgrade@example.org", "testpassword"
)
member.groups.add(creators)
Group.objects.create(name="Project creators", project_selection=1)
