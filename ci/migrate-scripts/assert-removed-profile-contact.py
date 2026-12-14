# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify historical private account data cleanup after upgrading."""

from __future__ import annotations

from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp_webauthn.models import WebAuthnCredential, WebAuthnUserHandle

from weblate.accounts.models import Profile

# Contribution counts survive anonymization and identify the seeded profiles.
kinds = ("plain", "suffixed", "wrong-id", "wrong-email", "active", "disabled")
for marker, kind in enumerate(kinds, start=923628):
    profile = Profile.objects.select_related("user").get(translated=marker)
    user = profile.user
    retained = kind not in {"plain", "suffixed"}
    assert profile.languages.exists() == retained
    assert profile.secondary_languages.exists() == retained
    assert user.savedsearch_set.exists() == retained
    assert user.invitation_set.exists() == retained
    for model in (StaticDevice, TOTPDevice, WebAuthnCredential, WebAuthnUserHandle):
        assert model.objects.filter(user=user).exists() == retained
    if retained:
        assert profile.editor_link == f"profile-scrub-{kind}"
        assert profile.special_chars == kind
        assert profile.last_2fa == "totp"
        assert profile.contact == f"https://example.org/{kind}"
        assert profile.commit_email == f"{kind}@example.org"
    else:
        assert not profile.editor_link
        assert not profile.special_chars
        assert not profile.last_2fa
        assert not profile.contact
        assert not profile.commit_email
        assert user.is_anonymized
