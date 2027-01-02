# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.db import migrations

if TYPE_CHECKING:
    from typing import Protocol

    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps

    class KindUser(Protocol):
        pk: int
        username: str
        email: str | None
        is_bot: bool
        kind: int


# frozen copies of weblate.auth.data user kinds.
REGULAR_USER = 0
ANONYMOUS_USER = 1
INTERNAL_BOT = 2
PROJECT_BOT = 3
SITE_BOT = 4

BOT_NOREPLY_EMAIL_SUFFIX = "@bots.noreply.weblate.org"
PROJECT_BOT_USERNAME_PREFIX = "bot-"
SITE_BOT_USERNAME_PREFIX = "sitebot-"


def _has_generated_token_identity(user: KindUser, username_prefix: str) -> bool:
    return (
        user.is_bot
        and user.username.lower().startswith(username_prefix)
        and (user.email or "").lower().endswith(BOT_NOREPLY_EMAIL_SUFFIX.lower())
    )


def _kind_for_user(user: KindUser) -> int:
    if user.username == settings.ANONYMOUS_USER_NAME:
        return ANONYMOUS_USER
    if _has_generated_token_identity(user, PROJECT_BOT_USERNAME_PREFIX):
        return PROJECT_BOT
    if _has_generated_token_identity(user, SITE_BOT_USERNAME_PREFIX):
        return SITE_BOT
    if user.is_bot and ":" in user.username:
        return INTERNAL_BOT
    return REGULAR_USER


def set_user_kind(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    User = apps.get_model("weblate_auth", "User")
    database = schema_editor.connection.alias
    pending: list[KindUser] = []
    queryset = User.objects.using(database).only(
        "pk", "username", "email", "is_bot", "kind"
    )
    for user in queryset.iterator(chunk_size=1000):
        kind = _kind_for_user(user)
        if kind == REGULAR_USER:
            continue
        user.kind = kind
        pending.append(user)
        if len(pending) >= 1000:
            User.objects.using(database).bulk_update(pending, ["kind"])
            pending.clear()

    if pending:
        User.objects.using(database).bulk_update(pending, ["kind"])


def get_dependencies() -> list[tuple[str, str]]:
    # Bot-creating data migrations must finish before kind is classified.
    dependencies = [
        ("weblate_auth", "0027_user_kind"),
        ("wladmin", "0010_detect_legacy_email_aliases"),
        ("trans", "0130_source_issues"),
    ]
    if "weblate.billing" in settings.INSTALLED_APPS:
        dependencies.append(("billing", "0019_disable_terminated_recurring"))
    return dependencies


class Migration(migrations.Migration):
    dependencies = get_dependencies()

    operations = [
        migrations.RunPython(set_user_kind, migrations.RunPython.noop),
    ]
