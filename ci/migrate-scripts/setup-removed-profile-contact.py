# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed anonymized accounts with retained private data before upgrading."""

from __future__ import annotations

from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp_webauthn.models import WebAuthnCredential, WebAuthnUserHandle

from weblate.accounts.models import Profile
from weblate.auth.models import Group, Invitation, User
from weblate.lang.models import Language

author = User.objects.create_user("scrub-inviter", "scrub-inviter@example.org")
team = Group.objects.create(name="Account cleanup invitations")
language = Language.objects.get(code="cs")

for marker, (kind, suffix, username_offset, email_offset, active) in enumerate(
    (
        ("plain", "", 0, 0, False),
        ("suffixed", "-collision", 0, 0, False),
        ("wrong-id", "-collision", 10000, 10000, False),
        ("wrong-email", "-collision", 0, 10000, False),
        ("active", "", 0, 0, True),
        ("disabled", "", 0, 0, False),
    ),
    start=923628,
):
    user = User.objects.create_user(
        f"profile-scrub-{kind}", f"profile-scrub-{kind}@example.org", "secret"
    )
    if kind == "disabled":
        User.objects.filter(pk=user.pk).update(is_active=False)
    else:
        User.objects.filter(pk=user.pk).update(
            username=f"deleted-{user.pk + username_offset}{suffix}",
            email=f"noreply+{user.pk + email_offset}{suffix}@weblate.org",
            full_name="Deleted User",
            is_active=active,
        )
    profile, _ = Profile.objects.get_or_create(user_id=user.pk)
    Profile.objects.filter(pk=profile.pk).update(
        translated=marker,
        last_2fa="totp",
        special_chars=kind,
        editor_link=f"profile-scrub-{kind}",
        contact=f"https://example.org/{kind}",
        commit_email=f"{kind}@example.org",
    )
    profile.languages.add(language)
    profile.secondary_languages.add(language)
    user.savedsearch_set.create(name=kind, description=kind, query="state:empty")
    Invitation.objects.create(author=author, user=user, group=team)
    TOTPDevice.objects.create(user=user, confirmed=False)
    device = StaticDevice.objects.create(user=user)
    StaticToken.objects.create(device=device, token=StaticToken.random_token())
    WebAuthnCredential.objects.create(user=user, credential_id=kind.encode())
    WebAuthnUserHandle.objects.create(user=user, handle_hex=f"{marker:0128x}")
