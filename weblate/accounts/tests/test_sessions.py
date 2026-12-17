# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from social_core.exceptions import AuthSessionError
from social_django.models import DjangoStorage, UserSocialAuth

from weblate.accounts.models import VerifiedEmail
from weblate.accounts.pipeline import bind_identity
from weblate.accounts.strategy import WeblateStrategy
from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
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


def verified_client(user: User) -> Client:
    client = Client()
    client.force_login(user)
    session = client.session
    session[SESSION_SENSITIVE_FACTOR_GRANT] = {
        "user": user.pk,
        "hash": user.get_session_auth_hash(),
        "time": int(time.time()),
    }
    session.save()
    return client


def create_identity(provider: str, password: str | None) -> tuple[User, str]:
    user = User.objects.create_user("sessions", "primary@example.org", password)
    email = user.social_auth.create(provider="email", uid=user.email, id_key="email")
    VerifiedEmail.objects.create(social=email, email=user.email)
    identity = user.social_auth.create(provider=provider, uid="123", id_key="id")
    url = reverse("social:disconnect_individual", args=(provider, identity.pk))
    return user, url


class DisconnectTest(TestCase):
    def check_disconnect(self, provider: str, password: str | None) -> None:
        user, url = create_identity(provider, password)
        original = user.password
        client = verified_client(user)
        other = verified_client(user)
        old_key = client.session.session_key
        self.assertEqual(client.post(url).status_code, 302)
        user.refresh_from_db()
        self.assertEqual(user.password, original)
        self.assertEqual(user.session_generation, 1)
        self.assertFalse(user.social_auth.filter(provider=provider).exists())
        self.assertNotEqual(client.session.session_key, old_key)
        self.assertEqual(client.get(reverse("profile")).status_code, 200)
        self.assertFalse(other.get("/about/").wsgi_request.user.is_authenticated)
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, other.session)

    def test_configured(self) -> None:
        self.check_disconnect("github", "secret")

    def test_unavailable(self) -> None:
        self.check_disconnect("retired", "secret")

    @override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
    def test_cache_configured(self) -> None:
        self.check_disconnect("github", "secret")

    @override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
    def test_cache_unavailable(self) -> None:
        self.check_disconnect("retired", None)

    def test_rollback(self) -> None:
        user, url = create_identity("github", None)
        client = verified_client(user)
        other = verified_client(user)
        old_key = client.session.session_key
        with (
            patch("weblate.accounts.views.disconnect", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            client.post(url)
        user.refresh_from_db()
        self.assertEqual(user.session_generation, 0)
        self.assertTrue(user.social_auth.filter(provider="github").exists())
        self.assertEqual(client.session.session_key, old_key)
        self.assertTrue(other.get("/about/").wsgi_request.user.is_authenticated)


class ConcurrentLoginTest(TransactionTestCase):
    def test_disconnect_before_identity_lock(self) -> None:
        user, url = create_identity("github", "secret")
        client = verified_client(user)
        resolved = Event()
        disconnected = Event()

        def login() -> None:
            try:
                strategy = WeblateStrategy(DjangoStorage)
                backend = strategy.get_backend("github")
                with transaction.atomic():
                    social = UserSocialAuth.objects.get(user=user, provider="github")
                    resolved.set()
                    self.assertTrue(disconnected.wait(30))
                    # The association was read before the disconnect. Its lazy
                    # user lookup now sees the new generation.
                    bind_identity(backend, social.user, social)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(login)
            try:
                self.assertTrue(resolved.wait(30))
                self.assertEqual(client.post(url).status_code, 302)
            finally:
                disconnected.set()
            with self.assertRaises(AuthSessionError):
                future.result(timeout=30)
