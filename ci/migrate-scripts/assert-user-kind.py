# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Assert user kinds after migrating off username heuristics."""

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
    "bot-colon:kind": PROJECT_BOT,
}

missing: list[str] = []
for username, kind in expected.items():
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        missing.append(username)
        continue
    assert user.kind == kind, (
        f"Unexpected kind for {username}: expected {kind!r}, got {user.kind!r}"
    )

alerts = User.objects.filter(username="weblate:alerts").first()
if alerts is not None:
    assert alerts.kind == INTERNAL_BOT, (
        f"Unexpected kind for weblate:alerts: expected {INTERNAL_BOT!r}, got {alerts.kind!r}"
    )
    assert alerts.is_internal

if missing:
    present = list(User.objects.order_by("username").values_list("username", flat=True))
    msg = f"Missing users {missing!r}; present usernames: {present!r}"
    raise AssertionError(msg)
