# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Assert user categories after migrating off username heuristics."""

from django.conf import settings

from weblate.auth.data import (
    ANONYMOUS_USER,
    INTERNAL_BOT,
    PROJECT_BOT,
    REGULAR_USER,
    SITE_BOT,
)
from weblate.auth.models import User

expected = {
    settings.ANONYMOUS_USER_NAME: ANONYMOUS_USER,
    "mt:category-migration": INTERNAL_BOT,
    "bot-category-migration": PROJECT_BOT,
    "sitebot-category-migration": SITE_BOT,
    "custom-category-migration-bot": REGULAR_USER,
    "category-migration-human": REGULAR_USER,
}

for username, category in expected.items():
    user = User.objects.get(username=username)
    assert user.category == category, (
        f"Unexpected category for {username}: expected {category!r}, "
        f"got {user.category!r}"
    )
