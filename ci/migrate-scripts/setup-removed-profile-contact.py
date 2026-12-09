# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seed removed profiles with retained contact details before upgrading."""

from __future__ import annotations

from weblate.accounts.models import Profile
from weblate.auth.models import User

for kind, suffix, username_offset, email_offset, active in (
    ("plain", "", 0, 0, False),
    ("suffixed", "-collision", 0, 0, False),
    ("wrong-id", "-collision", 10000, 10000, False),
    ("wrong-email", "-collision", 0, 10000, False),
    ("active", "", 0, 0, True),
):
    user = User.objects.create_user(
        f"profile-scrub-{kind}", f"profile-scrub-{kind}@example.org", "secret"
    )
    if not active:
        User.objects.filter(pk=user.pk).update(
            username=f"deleted-{user.pk + username_offset}{suffix}",
            email=f"noreply+{user.pk + email_offset}{suffix}@weblate.org",
            full_name="Deleted User",
            is_active=False,
        )
    profile, _ = Profile.objects.get_or_create(user_id=user.pk)
    Profile.objects.filter(pk=profile.pk).update(
        editor_link=f"profile-scrub-{kind}",
        contact=f"https://example.org/{kind}",
        commit_email=f"{kind}@example.org",
    )
