# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed user-kind heuristics for kind migration testing."""

from weblate.auth.models import User
from weblate.trans.models import Project

project = Project.objects.get(slug="test")
administration = project.defined_groups.get(name="Administration")

User.objects.create_user(
    "mt:category-migration",
    "noreply-mt-category-migration@weblate.org",
    full_name="Category migration internal bot",
    is_bot=True,
    is_active=False,
)
project_token = User.objects.create_user(
    "bot-category-migration",
    "bot-category-migration@bots.noreply.weblate.org",
    full_name="Category migration project token",
    is_bot=True,
)
# A project team keeps the stale-token cleanup from renaming this account.
project_token.groups.add(administration)
User.objects.create_user(
    "sitebot-category-migration",
    "sitebot-category-migration@bots.noreply.weblate.org",
    full_name="Category migration site token",
    is_bot=True,
)
User.objects.create_user(
    "custom-category-migration-bot",
    "custom-category-migration-bot@example.org",
    full_name="Category migration custom bot",
    is_bot=True,
)
User.objects.create_user(
    "category-migration-human",
    "category-migration-human@example.org",
    full_name="Category migration human",
)
User.objects.create_user(
    "bot-colon:kind",
    "bot-colon-kind@bots.noreply.weblate.org",
    full_name="Kind migration colon project token",
    is_bot=True,
)
