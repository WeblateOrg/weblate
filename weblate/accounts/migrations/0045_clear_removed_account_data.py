# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from django.db import migrations

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def clear_removed_account_data(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    alias = schema_editor.connection.alias
    User = apps.get_model("weblate_auth", "User")
    Profile = apps.get_model("accounts", "Profile")
    candidates = (
        User.objects.using(alias)
        .filter(
            is_active=False,
            full_name="Deleted User",
            username__startswith="deleted-",
            email__startswith="noreply+",
            email__endswith="@weblate.org",
        )
        .values_list("pk", "username", "email")
        .iterator(chunk_size=1000)
    )
    # Match both identifiers, including independent collision suffixes.
    removed = (
        pk
        for pk, username, email in candidates
        if (username == f"deleted-{pk}" or username.startswith(f"deleted-{pk}-"))
        and (email == f"noreply+{pk}@weblate.org" or email.startswith(f"noreply+{pk}-"))
    )
    private_models = (
        apps.get_model("trans", "SavedSearch"),
        apps.get_model("weblate_auth", "Invitation"),
        apps.get_model("otp_static", "StaticDevice"),
        apps.get_model("otp_totp", "TOTPDevice"),
        apps.get_model("django_otp_webauthn", "WebAuthnCredential"),
        apps.get_model("django_otp_webauthn", "WebAuthnUserHandle"),
    )
    defaults = Profile()
    retained = {"user", "suggested", "translated", "uploaded", "commented"}
    reset = {
        field.attname: getattr(defaults, field.attname)
        for field in Profile._meta.concrete_fields  # ruff: ignore[private-member-access]
        if not field.primary_key and field.name not in retained
    }
    for ids in batched(removed, 1000):
        for model in private_models:
            model.objects.using(alias).filter(user_id__in=ids).delete()
        profiles = Profile.objects.using(alias).filter(user_id__in=ids)
        for relation in (
            Profile.languages,
            Profile.secondary_languages,
            Profile.watched,
        ):
            relation.through.objects.using(alias).filter(profile__in=profiles).delete()
        profiles.update(**reset)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0044_clear_removed_profile_contact"),
        ("weblate_auth", "0021_invitation_backup_authorship"),
        ("trans", "0122_backupauthorclaim_change_backup_author_claim_and_more"),
        ("otp_static", "0003_add_timestamps"),
        ("otp_totp", "0003_add_timestamps"),
        ("django_otp_webauthn", "0004_webauthnuserhandle"),
    ]

    operations = [
        migrations.RunPython(clear_removed_account_data, migrations.RunPython.noop)
    ]
