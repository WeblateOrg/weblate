# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.db import migrations, models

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

    if pending:
        User.objects.using(database).bulk_update(pending, ["kind"], batch_size=1000)


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_auth", "0021_invitation_backup_authorship"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="kind",
            field=models.IntegerField(
                choices=[
                    (0, "Regular user"),
                    (1, "Anonymous user"),
                    (2, "Internal bot"),
                    (3, "Project bot"),
                    (4, "Site bot"),
                ],
                db_index=True,
                default=0,
                help_text=(
                    "Whether this is a regular account, the anonymous user, "
                    "or a Weblate-managed bot."
                ),
                verbose_name="Account kind",
            ),
        ),
        migrations.RunPython(set_user_kind, migrations.RunPython.noop),
    ]
