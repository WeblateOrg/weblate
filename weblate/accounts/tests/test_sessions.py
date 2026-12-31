# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.hashers import PBKDF2PasswordHasher, check_password
from django.contrib.auth.models import User as DjangoUser
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.test import (
    Client,
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now
from social_core.exceptions import AuthSessionError
from social_django.models import DjangoStorage, UserSocialAuth
from social_django.views import disconnect

from weblate.accounts.continuation import SESSION_PENDING
from weblate.accounts.models import UserSession, VerifiedEmail
from weblate.accounts.pipeline import bind_identity
from weblate.accounts.sessions import (
    SESSION_ID,
    cleanup_sessions,
    refresh_session,
    revoke_other_sessions,
)
from weblate.accounts.strategy import WeblateStrategy
from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
from weblate.auth.models import User

if TYPE_CHECKING:
    from django.http import HttpRequest
    from django.test.client import _MonkeyPatchedWSGIResponse

    from weblate.auth.models import AuthenticatedHttpRequest


class SessionHashTest(TestCase):
    def test_hash_and_fallback(self) -> None:
        user = User.objects.create_user("sessions", password="old")
        self.assertEqual(
            user.get_session_auth_hash(),
            DjangoUser(password=user.password).get_session_auth_hash(),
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


@override_settings(
    PASSWORD_HASHERS=[
        "django.contrib.auth.hashers.MD5PasswordHasher",
        "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    ]
)
class PasswordUpgradeTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user("upgrade", "upgrade@example.org")
        self.legacy = PBKDF2PasswordHasher().encode(
            "secret", "upgrade-salt", iterations=1
        )
        self.user.password = self.legacy
        self.user.save(update_fields=["password"])
        self.client = verified_client(self.user)
        self.identifier = self.client.session[SESSION_ID]
        self.old_key = self.client.session.session_key
        self.other = verified_client(self.user)

    def assert_upgraded_session(self, password: str) -> None:
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.password, self.legacy)
        self.assertTrue(check_password(password, self.user.password))
        session = self.client.session
        self.assertEqual(session[HASH_SESSION_KEY], self.user.get_session_auth_hash())
        self.assertEqual(session[SESSION_ID], self.identifier)
        record = UserSession.objects.get(user=self.user)
        self.assertEqual(str(record.pk), self.identifier)
        self.assertEqual(record.generation, self.user.session_generation)
        self.assertEqual(self.client.get("/about/").wsgi_request.user, self.user)
        self.assertFalse(self.other.get("/about/").wsgi_request.user.is_authenticated)

    def clear_verification(self) -> None:
        session = self.client.session
        del session[SESSION_SENSITIVE_FACTOR_GRANT]
        session.save()

    def confirm_password(self, password: str) -> _MonkeyPatchedWSGIResponse:
        self.clear_verification()
        return self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": password},
        )

    def assert_upgraded_confirmation(
        self, response: _MonkeyPatchedWSGIResponse
    ) -> None:
        self.assertRedirects(
            response, reverse("profile"), fetch_redirect_response=False
        )
        self.assertNotEqual(self.client.session.session_key, self.old_key)
        self.assert_upgraded_session("secret")
        self.assertEqual(
            self.client.session[SESSION_SENSITIVE_FACTOR_GRANT]["hash"],
            self.user.get_session_auth_hash(),
        )

    def test_sensitive_confirmation(self) -> None:
        self.assert_upgraded_confirmation(self.confirm_password("secret"))

    def stage_sign_out(self) -> str:
        self.clear_verification()
        response = self.client.post(reverse("terminate-other-sessions"))
        self.assertIn(SESSION_PENDING, self.client.session)
        self.assertIn("target=sensitive", response["Location"])
        return response["Location"]

    def test_hash_upgrade_requires_resubmission(self) -> None:
        verification_url = self.stage_sign_out()
        response = self.client.post(verification_url, {"password": "secret"})
        self.assert_upgraded_confirmation(response)
        self.assertNotIn(SESSION_PENDING, self.client.session)
        self.assertIn(
            "The saved submission could not be completed. Please submit it again.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        # The hash upgrade itself already invalidated the other session.
        # Only an explicit sign-out advances the generation and logs the action.
        events = self.user.auditlog_set.filter(activity="sessions-end")
        self.assertFalse(events.exists())
        self.assertEqual(self.user.session_generation, 0)

        response = self.client.post(reverse("terminate-other-sessions"))
        self.assertRedirects(
            response, f"{reverse('profile')}#security", fetch_redirect_response=False
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.session_generation, 1)
        self.assertEqual(events.count(), 1)

    def assert_staged_sign_out_rejected(self, url: str, password: str) -> None:
        response = self.client.post(url, {"password": password})
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        self.assertNotIn(SESSION_PENDING, self.client.session)
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, self.client.session)
        self.assertFalse(
            self.user.auditlog_set.filter(activity="sessions-end").exists()
        )

    def test_password_change_invalidates_staged_sign_out(self) -> None:
        verification_url = self.stage_sign_out()
        self.user.set_password("changed")
        self.user.save(update_fields=["password"])
        self.assert_staged_sign_out_rejected(verification_url, "changed")

    def test_revocation_invalidates_staged_sign_out(self) -> None:
        verification_url = self.stage_sign_out()
        response = self.other.post(
            reverse("terminate-session", args=(self.identifier,))
        )
        self.assertEqual(response.status_code, 302)
        self.assert_staged_sign_out_rejected(verification_url, "secret")
        self.assertEqual(self.other.get("/about/").wsgi_request.user, self.user)

    def test_wrong_password(self) -> None:
        self.confirm_password("wrong")
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, self.legacy)
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, self.client.session)
        self.assertEqual(UserSession.objects.filter(user=self.user).count(), 2)

    def change_password(
        self, confirmation: str, *, admin: bool = False
    ) -> _MonkeyPatchedWSGIResponse:
        if admin:
            User.objects.filter(pk=self.user.pk).update(is_superuser=True)
        return self.client.post(
            reverse("admin:password_change" if admin else "password"),
            {
                "old_password" if admin else "password": "secret",
                "new_password1": "new-verified-password",
                "new_password2": confirmation,
            },
        )

    def test_password_change(self) -> None:
        response = self.change_password("new-verified-password")
        self.assertRedirects(
            response, f"{reverse('profile')}#security", fetch_redirect_response=False
        )
        self.assertNotEqual(self.client.session.session_key, self.old_key)
        self.assert_upgraded_session("new-verified-password")

    def test_mismatched_new_passwords(self) -> None:
        response = self.change_password("different")
        self.assertEqual(response.status_code, 200)
        self.assert_upgraded_session("secret")

    def test_admin_password_change(self) -> None:
        response = self.change_password("new-verified-password", admin=True)
        self.assertRedirects(
            response,
            reverse("admin:password_change_done"),
            fetch_redirect_response=False,
        )
        self.assertNotEqual(self.client.session.session_key, self.old_key)
        self.assert_upgraded_session("new-verified-password")

    def test_admin_mismatched_new_passwords(self) -> None:
        response = self.change_password("different", admin=True)
        self.assertEqual(response.status_code, 200)
        self.assert_upgraded_session("secret")


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
class CachePasswordUpgradeTest(PasswordUpgradeTest):
    pass


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.db")
class DisconnectSuccessTest(TransactionTestCase):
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

    def test_configured_passwordless(self) -> None:
        self.check_disconnect("github", None)

    def test_unavailable_passwordless(self) -> None:
        self.check_disconnect("retired", None)


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
class CacheDisconnectSuccessTest(DisconnectSuccessTest):
    pass


class DisconnectTest(TestCase):
    def test_rejected_disconnect_keeps_both_sessions(self) -> None:
        user, url = create_identity("github", "secret")
        client = verified_client(user)
        other = verified_client(user)
        VerifiedEmail.objects.filter(social__user=user).delete()
        self.assertEqual(client.post(url).status_code, 302)
        user.refresh_from_db()
        self.assertEqual(user.session_generation, 0)
        self.assertTrue(user.social_auth.filter(provider="github").exists())
        for browser in (client, other):
            self.assertTrue(browser.get("/about/").wsgi_request.user.is_authenticated)

    def test_resume_with_reloaded_user(self) -> None:
        user, url = create_identity("github", "secret")
        strategy = WeblateStrategy(DjangoStorage)
        backend = strategy.get_backend("github")
        social = user.social_auth.get(provider="github")
        evidence = bind_identity(backend, user, social)
        self.assertEqual(verified_client(user).post(url).status_code, 302)
        user.refresh_from_db()
        with self.assertRaises(AuthSessionError):
            strategy.authenticate(backend, user=user, social=social, **evidence)

    def test_rollback(self) -> None:
        user, url = create_identity("github", None)
        client = verified_client(user)
        other = verified_client(user)
        old_key = client.session.session_key

        def fail_after_deletion(*args: object) -> None:
            disconnect(*args)
            self.assertFalse(user.social_auth.filter(provider="github").exists())
            raise RuntimeError

        with (
            patch("weblate.accounts.views.disconnect", side_effect=fail_after_deletion),
            self.assertRaises(RuntimeError),
        ):
            client.post(url)
        user.refresh_from_db()
        self.assertEqual(user.session_generation, 0)
        self.assertTrue(user.social_auth.filter(provider="github").exists())
        self.assertEqual(client.session.session_key, old_key)
        self.assertTrue(other.get("/about/").wsgi_request.user.is_authenticated)


class ConcurrentLoginTest(TransactionTestCase):
    def test_disconnect_before_login_signal(self) -> None:
        user, url = create_identity("github", "secret")
        initiating = verified_client(user)
        stale = User.objects.get(pk=user.pk)
        self.assertEqual(initiating.post(url).status_code, 302)
        with self.assertRaises(PermissionDenied):
            self.client.force_login(
                stale, backend="social_core.backends.github.GithubOAuth2"
            )
        self.assertEqual(UserSession.objects.filter(user=user).count(), 1)
        self.assertTrue(initiating.get("/about/").wsgi_request.user.is_authenticated)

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


def legacy_client(user: User) -> Client:
    client = Client()
    session = client.session
    session[SESSION_KEY] = str(user.pk)
    session[BACKEND_SESSION_KEY] = "weblate.accounts.auth.WeblateUserBackend"
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key or ""
    return client


class RegistryTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user("sessions", password="secret")

    def check_concurrent_profile_update(self) -> None:
        account = User.objects.filter(pk=self.user.pk)
        account.update(full_name="", email="old@example.org")
        authenticated = account.get()
        # Another request commits after authentication but before user_logged_in.
        account.update(full_name="New Name", email="new@example.org")
        self.client.force_login(
            authenticated, backend="weblate.accounts.auth.WeblateUserBackend"
        )

        self.user.refresh_from_db()
        self.assertEqual(self.user.full_name, "New Name")
        self.assertEqual(self.user.email, "new@example.org")
        social = self.user.social_auth.get(provider="email")
        self.assertEqual(social.uid, self.user.email)
        self.assertEqual(
            VerifiedEmail.objects.get(social=social).email, self.user.email
        )

    def test_concurrent_profile_update_at_login(self) -> None:
        self.check_concurrent_profile_update()

    def test_concurrent_profile_update_at_second_factor(self) -> None:
        self.client.force_login(self.user)
        identifier = self.client.session[SESSION_ID]
        # Second-factor confirmation calls Django login again on the same session.
        self.check_concurrent_profile_update()
        self.assertEqual(self.client.session[SESSION_ID], identifier)

    def test_activity(self) -> None:
        self.client.force_login(self.user)
        self.client.get("/about/")
        record = UserSession.objects.get(user=self.user)
        previous = record.last_activity
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/about/", REMOTE_ADDR="192.0.2.1")
        self.assertTrue(response.wsgi_request.user.is_authenticated)
        registry_queries = [
            query["sql"] for query in queries if "accounts_usersession" in query["sql"]
        ]
        self.assertEqual(len(registry_queries), 1)
        self.assertTrue(registry_queries[0].startswith("SELECT"))
        record.refresh_from_db()
        self.assertEqual(previous, record.last_activity)
        UserSession.objects.filter(user=self.user).update(
            last_activity=previous - timedelta(minutes=6)
        )
        self.client.get(
            "/about/", REMOTE_ADDR="192.0.2.1", headers={"user-agent": "Firefox/130.0"}
        )
        record.refresh_from_db()
        self.assertGreater(record.last_activity, previous)
        self.assertEqual(record.address, "192.0.2.1")
        self.assertIn("Firefox", record.user_agent)
        self.client.logout()
        self.assertFalse(UserSession.objects.filter(user=self.user).exists())

    def test_concurrent_expiry(self) -> None:
        self.client.force_login(self.user)
        timestamp = now()
        record = UserSession.objects.get(user=self.user)

        def snapshot() -> HttpRequest:
            request = RequestFactory().get("/about/")
            request.session = self.client.session
            request.__dict__["weblate_session"] = UserSession.objects.get(pk=record.pk)
            return request

        for scope in ("authenticated", "2fa", "oidc"):
            for activity_first in (True, False):
                with self.subTest(scope=scope, activity_first=activity_first):
                    UserSession.objects.filter(pk=record.pk).update(
                        last_activity=timestamp - timedelta(minutes=10),
                        expires_at=timestamp + timedelta(minutes=10),
                        oidc_only=False,
                    )
                    activity = snapshot()
                    change = snapshot()
                    change.__dict__["weblate_expiry_changed"] = True
                    seconds = {"authenticated": 3600, "2fa": 300, "oidc": 60}[scope]
                    deadline = timestamp + timedelta(seconds=seconds)
                    change.session.set_expiry(deadline)
                    if scope == "oidc":
                        change.session["oidc_only"] = True
                    if scope != "authenticated":
                        activity.session.set_expiry(7200)
                    if activity_first:
                        refresh_session(activity)
                    refresh_session(change)
                    if not activity_first:
                        refresh_session(activity)
                    record.refresh_from_db()
                    self.assertEqual(record.expires_at, deadline)
                    self.assertEqual(record.oidc_only, scope == "oidc")
                    self.assertGreaterEqual(record.last_activity, timestamp)

    def test_stale_expiry_after_revocation(self) -> None:
        self.client.force_login(self.user)
        request = self.client.get("/about/").wsgi_request
        record = UserSession.objects.get(user=self.user)
        request.session.set_expiry(60)
        request.__dict__["weblate_expiry_changed"] = True
        sessions = UserSession.objects.filter(pk=record.pk)
        sessions.update(generation=record.generation + 1)
        refresh_session(request)
        retained = sessions.get()
        self.assertEqual(retained.expires_at, record.expires_at)
        self.assertEqual(retained.last_activity, record.last_activity)
        sessions.delete()
        refresh_session(request)
        self.assertFalse(sessions.exists())

    def test_fixed_oidc_deadline(self) -> None:
        self.client.force_login(self.user)
        session = self.client.session
        session["oidc_only"] = True
        session.save()
        self.client.get("/about/")
        record = UserSession.objects.get(user=self.user)
        deadline = record.expires_at
        self.assertTrue(record.oidc_only)
        self.assertLessEqual(deadline, now() + timedelta(minutes=1))
        self.client.get("/about/")
        record.refresh_from_db()
        self.assertEqual(record.expires_at, deadline)

    def test_expiry(self) -> None:
        self.client.force_login(self.user)
        other = verified_client(self.user)
        UserSession.objects.filter(pk=self.client.session[SESSION_ID]).update(
            expires_at=now() - timedelta(seconds=1)
        )
        self.assertFalse(self.client.get("/about/").wsgi_request.user.is_authenticated)
        self.assertTrue(other.get("/about/").wsgi_request.user.is_authenticated)
        User.objects.filter(pk=self.user.pk).update(session_generation=1)
        cleanup_sessions()
        self.assertFalse(UserSession.objects.filter(user=self.user).exists())

    def test_external_password_change(self) -> None:
        self.client.force_login(self.user)
        self.user.set_password("changed")
        self.user.save(update_fields=["full_name"])
        self.assertTrue(UserSession.objects.filter(user=self.user).exists())
        self.user.save(update_fields=["password"])
        self.assertFalse(UserSession.objects.filter(user=self.user).exists())
        self.assertFalse(self.client.get("/about/").wsgi_request.user.is_authenticated)

    def test_secret_rotation(self) -> None:
        self.client.force_login(self.user)
        session = self.client.session
        original_id = session[SESSION_ID]
        with self.settings(
            SECRET_KEY_FALLBACKS=[settings.SECRET_KEY], SECRET_KEY="new"
        ):
            self.assertTrue(
                self.client.get("/about/").wsgi_request.user.is_authenticated
            )
            self.assertNotEqual(session.session_key, self.client.session.session_key)
            self.assertEqual(original_id, self.client.session[SESSION_ID])
            UserSession.objects.filter(user=self.user).delete()
            self.assertFalse(
                self.client.get("/about/").wsgi_request.user.is_authenticated
            )

    def test_legacy_replay(self) -> None:
        client = legacy_client(self.user)
        stale = client.session
        self.assertNotIn(SESSION_ID, stale)
        self.assertTrue(client.get("/about/").wsgi_request.user.is_authenticated)
        self.assertIn(SESSION_ID, client.session)
        UserSession.objects.filter(user=self.user).delete()
        stale.save()
        self.assertFalse(client.get("/about/").wsgi_request.user.is_authenticated)
        self.assertFalse(UserSession.objects.filter(user=self.user).exists())

    def test_stale_rotation(self) -> None:
        self.client.force_login(self.user)
        stale = self.client.session
        identifier = stale[SESSION_ID]
        UserSession.objects.filter(pk=identifier).delete()
        stale.cycle_key()
        stale.save()
        self.client.cookies[settings.SESSION_COOKIE_NAME] = stale.session_key or ""
        self.assertFalse(self.client.get("/about/").wsgi_request.user.is_authenticated)
        self.assertFalse(UserSession.objects.filter(user=self.user).exists())

    def test_anonymous_and_api_token(self) -> None:
        self.client.get("/about/")
        self.client.get(
            reverse("api:api-root"),
            headers={"authorization": f"Token {self.user.auth_token.key}"},
        )
        self.assertFalse(UserSession.objects.exists())


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
class CacheRegistryTest(RegistryTest):
    pass


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
class SignedCookieTest(TestCase):
    def test_replay(self) -> None:
        user = User.objects.create_user("sessions", password="secret")
        client = legacy_client(user)
        original = client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertTrue(client.get("/about/").wsgi_request.user.is_authenticated)
        registered = client.cookies[settings.SESSION_COOKIE_NAME].value
        client.logout()
        for value in (original, registered):
            client.cookies[settings.SESSION_COOKIE_NAME] = value
            self.assertFalse(client.get("/about/").wsgi_request.user.is_authenticated)


class SessionManagementTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            "sessions", "primary@example.org", "secret"
        )
        self.client = verified_client(self.user)
        self.other = verified_client(self.user)
        self.current_id = self.client.session[SESSION_ID]
        self.other_id = self.other.session[SESSION_ID]
        self.url = reverse("terminate-session", args=(self.other_id,))
        self.all_url = reverse("terminate-other-sessions")

    def test_listing_and_termination(self) -> None:
        self.other.get(
            "/about/", REMOTE_ADDR="192.0.2.1", headers={"user-agent": "Firefox/130.0"}
        )
        response = self.client.get(reverse("profile"))
        self.assertContains(response, "Current session", count=1)
        self.assertContains(response, self.url)
        self.assertContains(response, self.all_url)
        self.assertContains(response, "Firefox")
        self.assertContains(response, "192.0.2.1")
        self.assertNotContains(response, self.current_id)
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertTrue(self.user.auditlog_set.filter(activity="session-end").exists())
        self.assertFalse(self.other.get("/about/").wsgi_request.user.is_authenticated)
        self.assertTrue(self.client.get("/about/").wsgi_request.user.is_authenticated)
        self.user.refresh_from_db()
        self.assertEqual(self.user.session_generation, 0)
        self.assertEqual(self.client.post(self.url).status_code, 404)

    def test_stale_save_cannot_restore_sensitive_grant(self) -> None:
        stale = self.other.session
        self.assertIn(SESSION_SENSITIVE_FACTOR_GRANT, stale)
        self.assertEqual(self.client.post(self.url).status_code, 302)
        stale.save()
        self.other.post(self.all_url)
        self.assertTrue(self.client.get("/about/").wsgi_request.user.is_authenticated)
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, self.other.session)
        self.assertFalse(
            self.user.auditlog_set.filter(activity="sessions-end").exists()
        )

    def test_authorization(self) -> None:
        outsider = verified_client(User.objects.create_user("outsider"))
        self.assertNotContains(outsider.get(reverse("profile")), self.other_id)
        self.assertEqual(outsider.post(self.url).status_code, 404)
        self.assertEqual(self.other.post(self.url).status_code, 404)
        protected = Client(enforce_csrf_checks=True)
        protected.cookies.update(self.client.cookies)
        for url in (self.url, self.all_url):
            self.assertEqual(self.client.get(url).status_code, 405)
            self.assertEqual(protected.post(url).status_code, 403)
        self.assertTrue(self.other.get("/about/").wsgi_request.user.is_authenticated)

    def test_verification(self) -> None:
        session = self.client.session
        del session[SESSION_SENSITIVE_FACTOR_GRANT]
        session.save()
        response = self.client.post(self.url)
        self.assertIn("target=sensitive", response["Location"])
        self.assertTrue(self.other.get("/about/").wsgi_request.user.is_authenticated)
        self.client.post(response["Location"], {"password": "secret"})
        self.assertFalse(self.other.get("/about/").wsgi_request.user.is_authenticated)


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
class CacheSessionManagementTest(SessionManagementTest):
    pass


class RevocationTransactionTest(TransactionTestCase):
    def setUp(self) -> None:
        self.user, self.disconnect_url = create_identity("github", "secret")
        self.client = verified_client(self.user)
        self.other = verified_client(self.user)
        self.current_id = self.client.session[SESSION_ID]
        self.all_url = reverse("terminate-other-sessions")
        self.enterContext(patch.dict(connection.settings_dict, ATOMIC_REQUESTS=True))

    def test_disconnect(self) -> None:
        original = self.client.session.session_key
        self.assertEqual(self.client.post(self.disconnect_url).status_code, 302)
        self.assertNotEqual(original, self.client.session.session_key)
        self.assertTrue(self.client.get("/about/").wsgi_request.user.is_authenticated)
        self.assertFalse(self.other.get("/about/").wsgi_request.user.is_authenticated)

    def test_legacy_disconnect(self) -> None:
        legacy = legacy_client(self.user)
        self.client.post(self.disconnect_url)
        self.assertFalse(legacy.get("/about/").wsgi_request.user.is_authenticated)
        self.assertTrue(self.client.get("/about/").wsgi_request.user.is_authenticated)

    def test_outer_rollback(self) -> None:
        request = cast(
            "AuthenticatedHttpRequest", self.client.get("/about/").wsgi_request
        )
        original = request.session.session_key
        with transaction.atomic():
            revoke_other_sessions(request, lambda _user: None)
            self.assertEqual(request.session.session_key, original)
            transaction.set_rollback(True)
        self.assertEqual(request.session.session_key, original)
        self.assertEqual(request.user.session_generation, 0)
        for browser in (self.client, self.other):
            self.assertTrue(browser.get("/about/").wsgi_request.user.is_authenticated)

    @override_settings(SESSION_COOKIE_AGE_AUTHENTICATED=172800)
    def test_end_all_refreshes_retained_session(self) -> None:
        previous = now() - timedelta(minutes=10)
        UserSession.objects.filter(pk=self.current_id).update(
            last_activity=previous, expires_at=now() + timedelta(minutes=10)
        )
        self.assertEqual(self.client.post(self.all_url).status_code, 302)
        retained = UserSession.objects.get(pk=self.current_id)
        self.assertGreater(retained.last_activity, previous)
        self.assertGreater(retained.expires_at, now() + timedelta(days=1))

    def test_end_all(self) -> None:
        legacy = legacy_client(self.user)
        original = self.client.session.session_key
        self.assertEqual(self.client.post(self.all_url).status_code, 302)
        self.assertEqual(self.client.session[SESSION_ID], self.current_id)
        self.assertNotEqual(original, self.client.session.session_key)
        self.assertTrue(self.user.auditlog_set.filter(activity="sessions-end").exists())
        self.assertTrue(self.client.get("/about/").wsgi_request.user.is_authenticated)
        for client in (self.other, legacy):
            self.assertFalse(client.get("/about/").wsgi_request.user.is_authenticated)


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.cache")
class CacheRevocationTransactionTest(RevocationTransactionTest):
    pass
