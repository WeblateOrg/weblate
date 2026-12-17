# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.test import TestCase

from weblate.auth.models import User


class SessionHashTest(TestCase):
    def test_hash_and_fallback(self) -> None:
        user = User.objects.create_user("sessions", password="old")
        self.assertEqual(
            user.get_session_auth_hash(),
            AbstractBaseUser._get_session_auth_hash(user),  # ruff: ignore[private-member-access]
        )
        user.session_generation = 1
        with self.settings(SECRET_KEY="previous"):
            previous = user.get_session_auth_hash()
        with self.settings(SECRET_KEY_FALLBACKS=["previous"]):
            self.assertIn(previous, user.get_session_auth_fallback_hash())
            user.set_password("new")
            self.assertNotIn(previous, user.get_session_auth_fallback_hash())

    def test_stale_save(self) -> None:
        user = User.objects.create_user("sessions")
        User.objects.filter(pk=user.pk).update(session_generation=1)
        user.save()
        user.save(update_fields=["full_name", "session_generation"])
        user.refresh_from_db()
        self.assertEqual(user.session_generation, 1)
