# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Verify historical removed-profile contact cleanup after upgrading."""

from __future__ import annotations

from weblate.accounts.models import Profile

for kind in ("plain", "suffixed", "wrong-id", "wrong-email", "active"):
    profile = Profile.objects.select_related("user").get(
        editor_link=f"profile-scrub-{kind}"
    )
    if kind in {"plain", "suffixed"}:
        assert not profile.contact
        assert not profile.commit_email
        assert not profile.user.is_active
        assert profile.user.username.startswith(f"deleted-{profile.user_id}")
        assert profile.user.email.startswith(f"noreply+{profile.user_id}")
    else:
        assert profile.contact == f"https://example.org/{kind}"
        assert profile.commit_email == f"{kind}@example.org"
