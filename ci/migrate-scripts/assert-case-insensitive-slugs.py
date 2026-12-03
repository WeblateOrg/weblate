# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Check that upgraded slugs retain their casing and project scope."""

from __future__ import annotations

from django.db import IntegrityError, transaction

from weblate.trans.models import Component, Project

assert Project.objects.filter(slug="slug-upgrade-repaired").exists()
assert Component.objects.filter(
    project__slug="Slug-Upgrade", slug="component-repaired"
).exists()
assert set(
    Component.objects.filter(
        project__slug__in=["Slug-Upgrade", "slug-upgrade-duplicate"],
        slug="Shared-Component",
    ).values_list("project__slug", flat=True)
) == {"Slug-Upgrade", "slug-upgrade-duplicate"}

for queryset, slug, constraint in (
    (
        Project.objects.filter(slug="slug-upgrade-repaired"),
        "Slug-Upgrade-Duplicate",
        "project_slug_ci_unique",
    ),
    (
        Component.objects.filter(
            project__slug="Slug-Upgrade", slug="component-repaired"
        ),
        "shared-component",
        "component_slug_ci_unique",
    ),
):
    try:
        with transaction.atomic():
            queryset.update(slug=slug)
            msg = f"The database accepted a slug conflict for {constraint}."
            raise AssertionError(msg)
    except IntegrityError as error:
        assert constraint in str(error)
