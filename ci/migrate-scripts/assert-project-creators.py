# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify the upgrade narrows only the built-in Project creators team."""

from __future__ import annotations

from weblate.auth.models import Group, User

creators = Group.objects.get(
    name="Project creators",
    internal=True,
    defining_project=None,
    defining_workspace=None,
)
member = User.objects.get(username="project-creator-upgrade")
assert creators.project_selection == 0
assert member.groups.filter(pk=creators.pk).exists()
assert member.has_perm("project.add")
assert member.has_perm("workspace.add")
assert (
    Group.objects.get(
        name="Project creators",
        internal=False,
        defining_project=None,
        defining_workspace=None,
    ).project_selection
    == 1
)
assert Group.objects.get(name="Reviewers", internal=True).project_selection == 1
