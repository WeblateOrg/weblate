# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for user handling."""

from __future__ import annotations

import inspect
import os
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import responses
from bs4 import BeautifulSoup, Tag
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.hashers import make_password
from django.contrib.messages import get_messages
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.test.utils import modify_settings, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.authtoken.models import Token
from social_core.backends.email import EmailAuth
from social_core.backends.gitea import GiteaOAuth2
from social_core.pipeline.social_auth import social_names
from social_core.utils import PARTIAL_TOKEN_SESSION_NAME
from social_django.models import Code, DjangoStorage, Partial, UserSocialAuth

from weblate.accounts.captcha import solve_altcha
from weblate.accounts.flows import (
    PASSWORD_RESET_AUTH_HASH_SESSION,
    PASSWORD_RESET_EMAIL_SESSION,
    PASSWORD_RESET_SCOPE_TOKEN_PARAM,
    PASSWORD_RESET_SCOPE_WEBLATE_SERVICES,
    get_signed_password_reset_scope,
    sign_password_reset_scope,
)
from weblate.accounts.forms import SetPasswordForm, UniqueEmailMixin
from weblate.accounts.models import (
    AccountActivity,
    AuditLog,
    UserSession,
    VerifiedEmail,
)
from weblate.accounts.pipeline import (
    ensure_valid,
    handle_invite,
    reauthenticate,
    store_email,
    user_full_name,
)
from weblate.accounts.strategy import WeblateStrategy
from weblate.accounts.tasks import (
    cleanup_inactive_accounts,
    cleanup_social_auth,
    get_registration_attempt_password_reset_url,
)
from weblate.accounts.utils import (
    FIRST_FACTOR_VERIFY_SECONDS,
    SESSION_SENSITIVE_FACTOR_GRANT,
    grant_sensitive_verification,
    lock_user,
)
from weblate.auth.forms import bulk_lookup_invited_users, lookup_invited_user
from weblate.auth.models import (
    Group,
    Invitation,
    InvitationExpiredError,
    InvitationUserMismatchError,
    TeamMembership,
    User,
)
from weblate.auth.views import InvitationView, accept_invitation
from weblate.lang.models import Language
from weblate.trans.defines import EMAIL_LENGTH, FULLNAME_LENGTH
from weblate.trans.tests.test_views import RegistrationTestMixin
from weblate.trans.tests.utils import (
    enable_login_required_settings,
    get_test_file,
    social_core_modify_settings,
    social_core_override_settings,
)
from weblate.utils.ratelimit import reset_rate_limit

if TYPE_CHECKING:
    from altcha import ChallengeV1 as Challenge
    from django.test.client import _MonkeyPatchedWSGIResponse

    from weblate.auth.models import AuthenticatedHttpRequest

REGISTRATION_DATA = {
    "username": "username",
    "email": "noreply-weblate@example.org",
    "fullname": "First Last",
    "captcha": "9999",
    "altcha": "value",
}

GH_BACKENDS = (
    "social_core.backends.email.EmailAuth",
    "social_core.backends.github.GithubOAuth2",
    "weblate.accounts.auth.WeblateUserBackend",
)

GITEA_BACKENDS = (
    "social_core.backends.email.EmailAuth",
    "social_core.backends.gitea.GiteaOAuth2",
    "weblate.accounts.auth.WeblateUserBackend",
)

GITEA_OAUTH_Fetches_EMAILS = "/emails" in inspect.getsource(GiteaOAuth2.user_data)

SAML_BACKENDS = (
    "social_core.backends.email.EmailAuth",
    "social_core.backends.saml.SAMLAuth",
    "weblate.accounts.auth.WeblateUserBackend",
)
SAML_CERT = Path(get_test_file("saml.crt")).read_text(encoding="utf-8")
SAML_KEY = Path(get_test_file("saml.key")).read_text(encoding="utf-8")

REGISTRATION_SUCCESS = (
    "Click the confirmation link sent to your e-mail inbox "
    "and start using your account."
)


class MissingBackendDisconnectTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user("retired-user", "old@example.org")
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.old = self.user.social_auth.create(
            provider="retired-provider", uid="retired-id", id_key="id"
        )
        self.current = self.user.social_auth.create(
            provider="email", uid="current@example.org", id_key="email"
        )
        VerifiedEmail.objects.create(social=self.old, email="old@example.org")
        VerifiedEmail.objects.create(social=self.current, email="current@example.org")
        self.url = reverse(
            "social:disconnect_individual",
            kwargs={"backend": self.old.provider, "association_id": self.old.pk},
        )
        self.client.force_login(self.user)

    def test_disconnect(self) -> None:
        response = self.client.get(reverse("profile"))
        self.assertContains(response, self.url)

        old_code = Code.objects.create(email="old@example.org", code="old-code")
        current_code = Code.objects.create(
            email="current@example.org", code="current-code"
        )
        other_client = Client()
        other_client.force_login(self.user)
        response = self.client.post(self.url)

        self.assertRedirects(
            response, f"{reverse('profile')}#security", fetch_redirect_response=False
        )
        self.assertFalse(self.user.social_auth.filter(pk=self.old.pk).exists())
        self.assertFalse(VerifiedEmail.objects.filter(social_id=self.old.pk).exists())
        self.assertFalse(Code.objects.filter(pk=old_code.pk).exists())
        self.assertTrue(Code.objects.filter(pk=current_code.pk).exists())
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "current@example.org")
        self.assertIn(SESSION_KEY, self.client.session)
        other_client.get(reverse("profile"))
        self.assertNotIn(SESSION_KEY, other_client.session)
        self.assertEqual(
            AuditLog.objects.get(user=self.user, activity="auth-disconnect").params,
            {"method": "retired-provider", "name": "retired-id"},
        )

    def test_requires_post_and_login(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertTrue(self.user.social_auth.filter(pk=self.old.pk).exists())

    def test_requires_csrf_token(self) -> None:
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(self.url).status_code, 403)
        self.assertTrue(self.user.social_auth.filter(pk=self.old.pk).exists())

    def test_rejects_other_user_or_provider(self) -> None:
        other_user = User.objects.create_user("other-user", "other@example.org", "x")
        other = other_user.social_auth.create(
            provider="retired-provider", uid="other-id", id_key="id"
        )
        for backend, association_id in (
            ("retired-provider", other.pk),
            ("different-provider", self.old.pk),
        ):
            url = reverse(
                "social:disconnect_individual",
                kwargs={"backend": backend, "association_id": association_id},
            )
            self.assertEqual(self.client.post(url).status_code, 404)
        self.assertTrue(self.user.social_auth.filter(pk=self.old.pk).exists())
        self.assertTrue(other_user.social_auth.filter(pk=other.pk).exists())

    def test_rejects_missing_association(self) -> None:
        url = reverse("social:disconnect", kwargs={"backend": self.old.provider})
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertTrue(self.user.social_auth.filter(pk=self.old.pk).exists())

    def test_keeps_last_identity(self) -> None:
        self.current.delete()
        response = self.client.post(self.url, follow=True)
        self.assertContains(response, "Could not remove user identity")
        self.assertTrue(self.user.social_auth.filter(pk=self.old.pk).exists())

    def test_keeps_last_verified_email(self) -> None:
        VerifiedEmail.objects.filter(social=self.current).delete()
        response = self.client.post(self.url, follow=True)
        self.assertContains(
            response, "Add another identity by confirming your e-mail address first."
        )
        self.assertTrue(self.user.social_auth.filter(pk=self.old.pk).exists())


class RegistrationAttemptPasswordResetURLTest(SimpleTestCase):
    def test_disabled_for_other_activity(self) -> None:
        self.assertIsNone(get_registration_attempt_password_reset_url("password"))

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "django.contrib.auth.backends.ModelBackend",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        PASSWORD_RESET_URL=None,
    )
    def test_disabled_without_email_auth(self) -> None:
        self.assertIsNone(get_registration_attempt_password_reset_url("connect"))

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "django.contrib.auth.backends.ModelBackend",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        PASSWORD_RESET_URL="https://id.example.net/password-reset",
    )
    def test_external_url_without_email_auth(self) -> None:
        self.assertEqual(
            get_registration_attempt_password_reset_url("connect"),
            "https://id.example.net/password-reset",
        )

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "social_core.backends.email.EmailAuth",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        PASSWORD_RESET_URL=None,
    )
    def test_internal_url_with_email_auth(self) -> None:
        self.assertEqual(
            get_registration_attempt_password_reset_url("register"),
            reverse("password_reset"),
        )


class WeblateStrategyTest(SimpleTestCase):
    def test_legacy_pipeline_deadline_is_ignored(self) -> None:
        strategy = MagicMock()
        strategy.request.user.is_authenticated = False
        ensure_valid(
            strategy,
            MagicMock(),
            user=None,
            registering_user=None,
            weblate_action="activation",
            new_association=False,
            details={},
            weblate_expires=0,
        )

    @override_settings(AUTH_TOKEN_VALID=60)
    def test_code_expiry_uses_native_setting(self) -> None:
        strategy = WeblateStrategy(DjangoStorage)
        self.assertEqual(strategy.setting("EMAIL_VALIDATION_EXPIRED_THRESHOLD"), 172800)
        with override_settings(SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=120):
            self.assertEqual(
                strategy.setting("EMAIL_VALIDATION_EXPIRED_THRESHOLD"), 120
            )

    @override_settings(SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=60)
    def test_reset_scope_token_uses_native_lifetime(self) -> None:
        with patch("django.core.signing.time") as signing_time:
            signing_time.time.return_value = 1000
            token = sign_password_reset_scope(
                PASSWORD_RESET_SCOPE_WEBLATE_SERVICES, "test@example.com"
            )
            signing_time.time.return_value = 1061
            self.assertEqual(get_signed_password_reset_scope(token), "")
            with override_settings(SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=0):
                self.assertEqual(
                    get_signed_password_reset_scope(token),
                    PASSWORD_RESET_SCOPE_WEBLATE_SERVICES,
                )

    def test_password_reset_request_data_uses_session_email(self) -> None:
        """Password reset social auth can continue without e-mail in request data."""
        request = RequestFactory().post("/complete/email/")
        request.session = {
            "password_reset": True,
            PASSWORD_RESET_EMAIL_SESSION: "test@example.com",
        }

        strategy = WeblateStrategy(DjangoStorage, request)

        self.assertEqual(strategy.request_data()["email"], "test@example.com")

    def test_replayed_link_data_takes_precedence_over_session_email(self) -> None:
        request = RequestFactory().post(
            "/complete/email/", {"partial_pipeline_confirm": "1"}
        )
        SessionMiddleware(lambda _request: HttpResponse()).process_request(request)
        request.session.update(
            {
                "password_reset": True,
                PASSWORD_RESET_EMAIL_SESSION: "other@example.com",
            }
        )
        strategy = WeblateStrategy(DjangoStorage, request)
        data = {"partial_token": "saved-token", "verification_code": "saved-code"}
        with strategy.pipeline_request_data(data):
            self.assertEqual(strategy.request_data(), data)
            self.assertNotIn("email", strategy.request_data())
        self.assertEqual(strategy.request_data()["email"], "other@example.com")

    def test_request_data_sanitizes_return_url(self) -> None:
        request = RequestFactory().post(
            "/complete/email/", {"next": "https://attacker.example/"}
        )
        SessionMiddleware(lambda _request: HttpResponse()).process_request(request)
        strategy = WeblateStrategy(DjangoStorage, request)
        self.assertEqual(
            strategy.request_data()["next"], f"{reverse('profile')}#account"
        )


class UserFullNameTest(TestCase):
    def setUp(self) -> None:
        self.strategy = WeblateStrategy(DjangoStorage)
        self.backend = EmailAuth(self.strategy)
        self.user = User.objects.create_user("name-test", full_name="")
        # User.save() fills an empty name from the username; reset it to test
        # provider name initialization in the authentication pipeline.
        User.objects.filter(pk=self.user.pk).update(full_name="")
        self.user.refresh_from_db()

    def update_name(self, details, username="name-test") -> None:
        normalized = social_names(self.backend, details)["details"]
        user_full_name(self.strategy, normalized, username, self.user)
        self.user.refresh_from_db()

    def test_normalized_names(self) -> None:
        for details, expected in (
            ({"first_name": "First", "last_name": "Last"}, "First Last"),
            ({"first_name": "First", "last_name": "First Last"}, "First Last"),
            ({"first_name": "First"}, "First"),
            ({"last_name": "Last"}, "Last"),
            ({"fullname": "  Provided Name  "}, "Provided Name"),
            ({"fullname": "Provided Name", "first_name": "Other"}, "Provided Name"),
        ):
            with self.subTest(details=details):
                User.objects.filter(pk=self.user.pk).update(full_name="")
                self.user.refresh_from_db()
                self.update_name(details)
                self.assertEqual(self.user.full_name, expected)

    def test_existing_name_is_preserved(self) -> None:
        self.user.full_name = "Chosen Name"
        self.user.save(update_fields=["full_name"])
        self.update_name({"fullname": "Provider Name"})
        self.assertEqual(self.user.full_name, "Chosen Name")

    def test_invalid_or_missing_names_use_username(self) -> None:
        for details in (
            {},
            {"fullname": None},
            {"fullname": "   "},
            {"fullname": "<>"},
        ):
            with self.subTest(details=details):
                User.objects.filter(pk=self.user.pk).update(full_name="")
                self.user.refresh_from_db()
                self.update_name(details, "pipeline-username")
                self.assertEqual(self.user.full_name, "pipeline-username")

    def test_user_username_fallback(self) -> None:
        self.update_name({}, "")
        self.assertEqual(self.user.full_name, "name-test")

    def test_cleanup_and_length_limit(self) -> None:
        for name, expected in (
            ("First\x00 Last", "First Last"),
            ("a" * (FULLNAME_LENGTH + 20), "a" * FULLNAME_LENGTH),
        ):
            with self.subTest(name=name):
                User.objects.filter(pk=self.user.pk).update(full_name="")
                self.user.refresh_from_db()
                self.update_name({"fullname": name})
                self.assertEqual(self.user.full_name, expected)

    def test_full_name_generation_can_be_disabled(self) -> None:
        with override_settings(SOCIAL_AUTH_EMAIL_FULL_FROM_FIRSTLAST=False):
            self.update_name({"first_name": "First", "last_name": "Last"})
        self.assertEqual(self.user.full_name, "name-test")


class BaseRegistrationTest(TestCase, RegistrationTestMixin):
    clear_cookie = False
    social_cleanup = False

    def setUp(self) -> None:
        super().setUp()
        reset_rate_limit("registration", address="127.0.0.1")
        reset_rate_limit("login", address="127.0.0.1")
        reset_rate_limit("confirm", address="127.0.0.1")
        reset_rate_limit("password_reset", address="127.0.0.1")

    def assert_registration(self, match=None, reset=False):
        if match is None and reset:
            match = "[Weblate] Password reset on Weblate"

        url = self.assert_registration_mailbox(match)

        if self.clear_cookie and "sessionid" in self.client.cookies:
            del self.client.cookies["sessionid"]

        # Verify that cleanup does not break the workflow
        if self.social_cleanup:
            cleanup_social_auth()

        # Confirm account
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url, follow=True)
        if reset:
            # Ensure we can set the password
            self.assertRedirects(response, reverse("password_reset"))
            self.assertContains(response, "You can now set new one")
            # Invalid submission
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("password_reset"))
            self.assertContains(response, "You can now set new one")
            # Set password
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("password_reset"),
                    {
                        "new_password1": "2pa$$word!",
                        "new_password2": "2pa$$word!",
                        "regenerate_api_key": "on",
                    },
                    follow=True,
                )
            self.assertContains(response, "Your password has been changed")
        else:
            # Accept terms if using legal
            if "weblate.legal.pipeline.tos_confirm" in settings.SOCIAL_AUTH_PIPELINE:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.confirm_tos(self.client, response)

            self.assertRedirects(response, reverse("password"))
        return url

    def request_password_reset(
        self, email: str | None, *, client: Client | None = None, follow: bool = False
    ) -> _MonkeyPatchedWSGIResponse:
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.client).post(
                reverse("password_reset"), {"email": email}, follow=follow
            )

    def do_register(self, data=None):
        if data is None:
            data = REGISTRATION_DATA
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("register"), data, follow=True)

    def create_registration_invitation(
        self, email: str = REGISTRATION_DATA["email"], *, is_superuser: bool = False
    ) -> tuple[Group, Invitation]:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author,
            email=email,
            username=REGISTRATION_DATA["username"],
            full_name=REGISTRATION_DATA["fullname"],
            group=invited_group,
            is_superuser=is_superuser,
        )
        return invited_group, invitation

    def use_invitation(self, invitation: Invitation) -> None:
        session = self.client.session
        session["invitation_link"] = str(invitation.pk)
        session.save()

    def expire_invitation(self, invitation: Invitation) -> None:
        Invitation.objects.filter(pk=invitation.pk).update(
            timestamp=timezone.now()
            - timedelta(
                seconds=settings.SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD + 1
            )
        )

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def perform_registration(self) -> None:
        response = self.do_register()
        # Check we did succeed
        self.assertContains(response, REGISTRATION_SUCCESS)

        # Confirm account
        self.assert_registration()
        mail.outbox.pop()

        # Set password
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("password"),
                {
                    "new_password1": "1pa$$word!",
                    "new_password2": "1pa$$word!",
                    "regenerate_api_key": "on",
                },
            )
        self.assertRedirects(response, reverse("profile"))
        # Password change notification
        notification = mail.outbox.pop()
        self.assert_notify_mailbox(notification)

        # Check we can access home (was redirected to password change)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "First Last")

        user = User.objects.get(username="username")
        # Verify user is active
        self.assertTrue(user.is_active)
        # Verify stored first/last name
        self.assertEqual(user.full_name, "First Last")

        # Ensure we've picked up all mails
        self.assertEqual(len(mail.outbox), 0)

        # Ensure the audit log matches expectations
        expected_audit = {"sent-email", "password", "sitewide-team-add"}
        if "weblate.legal.pipeline.tos_confirm" in settings.SOCIAL_AUTH_PIPELINE:
            expected_audit.add("tos")
        self.assertEqual(
            set(user.auditlog_set.values_list("activity", flat=True)),
            expected_audit,
        )

    def verify_sensitive_password(self, password: str) -> None:
        response = self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": password},
        )
        self.assertRedirects(response, reverse("profile"))


class EmailRecoveryTest(BaseRegistrationTest):
    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_empty_primary_email_requires_recovery_link(self) -> None:
        user = User.objects.create_user("empty-primary", "")
        social = user.social_auth.create(
            provider="email", uid="recovery@example.org", id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email="recovery@example.org")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("password_reset"), {"email": "recovery@example.org"}
            )

        self.assertRedirects(response, reverse("email-sent"))
        url = self.assert_registration_mailbox("[Weblate] Password reset on Weblate")
        self.assertEqual(mail.outbox[-1].to, ["recovery@example.org"])
        self.assertNotIn("perform_reset", self.client.session)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url, follow=True)

        self.assertRedirects(response, reverse("password_reset"))
        self.assertEqual(self.client.session["perform_reset"], user.pk)
        self.assertContains(response, "You can now set new one")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_password_reset_token_is_not_logged(self) -> None:
        user = User.objects.create_user("reset-log", "reset-log@example.org", "secret")

        with (
            self.assertLogs("weblate", level="INFO") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                reverse("password_reset"), {"email": user.email}
            )

        self.assertRedirects(response, reverse("email-sent"))
        url = self.assert_registration_mailbox("[Weblate] Password reset on Weblate")
        logged = "\n".join(logs.output)
        self.assertIn("sending notification reset on email", logged)
        for values in parse_qs(urlparse(url).query).values():
            self.assertNotIn(values[0], logged)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_expired_email_setup_completes_password_recovery(self) -> None:
        user = User.objects.create_user("email-only", "email-only@example.com")
        user.set_unusable_password()
        user.save(update_fields=["password"])
        self.client.force_login(user, backend="social_core.backends.email.EmailAuth")
        session = self.client.session
        original_session_key = session.session_key
        if original_session_key is None:
            self.fail("Email login did not create a session")
        grant = session[SESSION_SENSITIVE_FACTOR_GRANT]
        grant["time"] -= FIRST_FACTOR_VERIFY_SECONDS + 1
        session[SESSION_SENSITIVE_FACTOR_GRANT] = grant
        session.save()

        response = self.client.get(reverse("password"))
        self.assertIn("target=sensitive", response["Location"])
        response = self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "email_recovery": "1"},
        )
        self.assertRedirects(response, reverse("password_reset"))

        stale_client = Client()
        stale_client.cookies[settings.SESSION_COOKIE_NAME] = original_session_key
        self.assertNotIn(SESSION_KEY, stale_client.session)
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, stale_client.session)
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, self.client.session)

        response = self.request_password_reset(user.email)
        self.assertRedirects(response, reverse("email-sent"))
        url = self.assert_registration_mailbox("[Weblate] Password reset on Weblate")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url, follow=True)
        self.assertRedirects(response, reverse("password_reset"))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("password_reset"),
                {"new_password1": "2pa$$word!", "new_password2": "2pa$$word!"},
            )
        self.assertRedirects(response, reverse("login"))
        user.refresh_from_db()
        self.assertTrue(user.check_password("2pa$$word!"))

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "2pa$$word!"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))
        self.assertNotIn("show_set_password", self.client.session)


@override_settings(REGISTRATION_CAPTCHA=False)
class EmailLinkingTest(TestCase, RegistrationTestMixin):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            "linking-user", "old-mailbox@example.org", "secret"
        )
        social = self.user.social_auth.create(
            provider="email", uid=self.user.email, id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email=self.user.email)
        self.owner = User.objects.create_user(
            "existing-owner", "primary-mailbox@example.org", "other-secret"
        )
        social = self.owner.social_auth.create(
            provider="email", uid="secondary@example.net", id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@example.net")
        self.client.force_login(self.user)
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "secret"},
        )
        self.original_identities = set(
            self.user.social_auth.values_list("pk", flat=True)
        )

    def submit_email(self, email: str):
        self.client.post(reverse("social:begin", args=("email",)))
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("email_login"), {"email": email}, follow=True
            )

    def start_addition(self) -> str:
        mail.outbox.clear()
        response = self.submit_email("unused@example.net")
        self.assertRedirects(response, reverse("email-sent"))
        return self.assert_registration_mailbox(
            "[Weblate] Verify your e-mail address on Weblate"
        )

    def test_disabled_email_auth_rejects_address_addition(self) -> None:
        url = self.start_addition()
        with social_core_modify_settings(
            AUTHENTICATION_BACKENDS={"remove": "social_core.backends.email.EmailAuth"}
        ):
            # Keep the session authenticated after disabling the original backend.
            self.client.force_login(self.user)
            self.client.post(
                reverse("first-factor-verify"),
                {"target": "sensitive", "password": "secret"},
            )
            self.assertRedirects(
                self.client.get(url), reverse("login"), fetch_redirect_response=False
            )
            response = self.client.post(
                reverse("email_login"), {"email": "another@example.net"}
            )
            self.assertEqual(response.status_code, 404)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("remove_confirm", self.client.session)
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )

    def assert_addition_rejected(self, url: str) -> None:
        token = parse_qs(urlparse(url).query)["partial_token"][0]
        response = self.confirm_registration_url(url)
        self.assertContains(response, "confirmation link probably expired")
        self.assertNotIn("reauthenticate", self.client.session)
        self.assertNotIn("reauthenticate_done", self.client.session)
        self.assertFalse(Partial.objects.filter(token=token).exists())
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )
        self.assertEqual(
            set(self.user.social_auth.values_list("pk", flat=True)),
            self.original_identities,
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old-mailbox@example.org")

    def change_password(self) -> None:
        response = self.client.post(
            reverse("password"),
            {
                "password": "secret",
                "new_password1": "1new-pa$$word!",
                "new_password2": "1new-pa$$word!",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("1new-pa$$word!"))

    def test_password_change_revokes_pending_addition(self) -> None:
        url = self.start_addition()
        self.change_password()
        self.client.logout()
        self.assertTrue(
            self.client.login(username=self.user.username, password="1new-pa$$word!")
        )
        self.assert_addition_rejected(url)

    def test_password_confirmation_records_association(self) -> None:
        association = {
            "backend": "email",
            "uid": "unused@example.net",
            "user_pk": self.user.pk,
            "partial_token": "pending-token",
        }
        session = self.client.session
        session["reauthenticate"] = {**association, "backend_verbose": "E-mail"}
        session.save()

        response = self.client.post(reverse("confirm"), {"password": "secret"})

        self.assertRedirects(
            response,
            reverse("social:complete", args=("email",)),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.session["reauthenticate_done"], association)

        response = self.client.get(reverse("confirm"))
        self.assertRedirects(response, reverse("home"))
        self.assertEqual(self.client.session["reauthenticate_done"], association)

    def test_legacy_password_confirmation_expires(self) -> None:
        session = self.client.session
        session["reauthenticate"] = {
            "backend": "email",
            "uid": "unused@example.net",
            "user_pk": self.user.pk,
            "backend_verbose": "E-mail",
        }
        session.save()

        response = self.client.post(reverse("confirm"), {"password": "secret"})

        self.assertRedirects(response, reverse("home"))
        self.assertNotIn("reauthenticate", self.client.session)
        self.assertNotIn("reauthenticate_done", self.client.session)

    def test_signed_out_addition_link_does_not_link_account(self) -> None:
        url = self.start_addition()
        self.client.logout()

        response = self.confirm_registration_url(url)

        self.assertRedirects(response, reverse("login"))
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )

    def test_signed_out_browser_cannot_confirm_passwordless_addition(self) -> None:
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.client.force_login(
            self.user, backend="social_core.backends.email.EmailAuth"
        )
        url = self.start_addition()

        other_client = Client()
        response = self.confirm_registration_url(url, other_client)
        self.assertRedirects(response, reverse("login"))
        self.assertNotIn(SESSION_KEY, other_client.session)
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url)
        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=self.user, email="unused@example.net"
            ).exists()
        )

    def test_password_confirmation_cannot_authorize_other_association(self) -> None:
        backend = EmailAuth(WeblateStrategy(DjangoStorage))
        session = {
            "reauthenticate_done": {
                "backend": "email",
                "uid": "other-unused@example.net",
                "user_pk": self.owner.pk,
                "partial_token": "pending-token",
            }
        }
        strategy = SimpleNamespace(request=SimpleNamespace(session=session))
        current_partial = SimpleNamespace(token="pending-token")
        session[PARTIAL_TOKEN_SESSION_NAME] = "pending-token"

        response = reauthenticate.__wrapped__(
            strategy,
            backend,
            self.user,
            None,
            "unused@example.net",
            "activation",
            current_partial,
        )
        self.assertEqual(response.url, reverse("confirm"))
        self.assertEqual(session["reauthenticate"]["user_pk"], self.user.pk)
        self.assertNotIn("reauthenticate_done", session)

        session["reauthenticate_done"] = {
            "backend": "email",
            "uid": "unused@example.net",
            "user_pk": self.user.pk,
            "partial_token": "old-token",
        }
        response = reauthenticate.__wrapped__(
            strategy,
            backend,
            self.user,
            None,
            "unused@example.net",
            "activation",
            current_partial,
        )
        self.assertEqual(response.url, reverse("confirm"))
        self.assertNotIn("reauthenticate_done", session)
        session["reauthenticate_done"] = {
            key: session["reauthenticate"][key]
            for key in ("backend", "uid", "user_pk", "partial_token")
        }
        self.assertIsNone(
            reauthenticate.__wrapped__(
                strategy,
                backend,
                self.user,
                None,
                "unused@example.net",
                "activation",
                current_partial,
            )
        )
        self.assertNotIn("reauthenticate_done", session)
        response = reauthenticate.__wrapped__(
            strategy,
            backend,
            self.user,
            None,
            "unused@example.net",
            "activation",
            current_partial,
        )
        self.assertEqual(response.url, reverse("confirm"))

    def test_password_change_revokes_pending_password_confirmation(self) -> None:
        url = self.start_addition()
        response = self.confirm_registration_url(url)
        self.assertRedirects(response, reverse("confirm"))
        self.change_password()
        response = self.client.post(
            reverse("confirm"), {"password": "1new-pa$$word!"}, follow=True
        )
        self.assertContains(response, "confirmation link probably expired")
        self.assertNotIn("reauthenticate", self.client.session)
        self.assertNotIn("reauthenticate_done", self.client.session)
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )
        self.assertEqual(
            set(self.user.social_auth.values_list("pk", flat=True)),
            self.original_identities,
        )

    def test_password_change_revokes_pending_second_factor(self) -> None:
        url = self.start_addition()
        TOTPDevice.objects.create(user=self.user, name="test", confirmed=True)
        response = self.confirm_registration_url(url)
        self.assertIn("/second-factor/totp/", response.redirect_chain[-1][0])
        continuation = parse_qs(urlparse(response.redirect_chain[-1][0]).query)["next"][
            0
        ]
        self.user.set_password("1new-pa$$word!")
        self.user.save(update_fields=["password"])
        self.client.force_login(self.user)
        self.assert_addition_rejected(continuation)

    def test_password_reset_revokes_pending_addition(self) -> None:
        url = self.start_addition()
        self.client.logout()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("password_reset"), {"email": self.user.email})
        reset_url = self.assert_registration_mailbox(
            "[Weblate] Password reset on Weblate"
        )
        # Open the password reset link in a fresh browser session.
        self.client = Client()
        response = self.confirm_registration_url(reset_url)
        self.assertRedirects(response, reverse("password_reset"))
        response = self.client.post(
            reverse("password_reset"),
            {
                "new_password1": "1new-pa$$word!",
                "new_password2": "1new-pa$$word!",
            },
        )
        self.assertRedirects(response, reverse("login"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("1new-pa$$word!"))
        self.client.force_login(self.user)
        self.assert_addition_rejected(url)

    def test_password_setup_revokes_pending_addition(self) -> None:
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.client.force_login(self.user)
        # Model recent proof from an already-linked sign-in provider.
        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/"))
        request.user = self.user
        request.session = self.client.session
        grant_sensitive_verification(request)
        request.session.save()
        url = self.start_addition()
        self.client.post(
            reverse("password"),
            {
                "new_password1": "1new-pa$$word!",
                "new_password2": "1new-pa$$word!",
            },
        )
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("1new-pa$$word!"))
        self.assert_addition_rejected(url)

    def test_account_lock_revokes_pending_addition(self) -> None:
        url = self.start_addition()
        lock_user(self.user, "admin-locked")
        self.assert_addition_rejected(url)

    def test_fresh_addition_after_password_change(self) -> None:
        old_url = self.start_addition()
        self.change_password()
        self.assert_addition_rejected(old_url)
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "1new-pa$$word!"},
        )
        url = self.start_addition()
        self.confirm_registration_url(url)
        self.client.post(
            reverse("confirm"), {"password": "1new-pa$$word!"}, follow=True
        )
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=self.user, email="unused@example.net"
            ).exists()
        )

    def test_legacy_addition_survives_password_change(self) -> None:
        url = self.start_addition()
        token = parse_qs(urlparse(url).query)["partial_token"][0]
        partial = cast("Partial", Partial.objects.get(token=token))
        del partial.data["kwargs"]["weblate_email_auth_hash"]
        partial.save(update_fields=["data"])
        self.change_password()
        self.confirm_registration_url(url)
        self.client.post(
            reverse("confirm"), {"password": "1new-pa$$word!"}, follow=True
        )
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=self.user, email="unused@example.net"
            ).exists()
        )

    def test_malformed_binding_rejected(self) -> None:
        bindings: tuple[object, ...] = (None, "", 1, [], {})
        for binding in bindings:
            with self.subTest(binding=binding):
                url = self.start_addition()
                token = parse_qs(urlparse(url).query)["partial_token"][0]
                partial = cast("Partial", Partial.objects.get(token=token))
                partial.data["kwargs"]["weblate_email_auth_hash"] = binding
                partial.save(update_fields=["data"])
                self.assert_addition_rejected(url)

    def test_missing_user_rejected(self) -> None:
        url = self.start_addition()
        token = parse_qs(urlparse(url).query)["partial_token"][0]
        partial = cast("Partial", Partial.objects.get(token=token))
        partial.data["kwargs"]["user"] = None
        partial.save(update_fields=["data"])
        self.assert_addition_rejected(url)

    def test_browser_response_does_not_disclose_ownership(self) -> None:
        pages = []
        for email in (
            "unused@example.net",
            self.owner.email,
            "secondary@example.net",
        ):
            with self.subTest(email=email):
                response = self.submit_email(email)
                self.assertRedirects(response, reverse("email-sent"))
                self.assertContains(response, "Check your e-mail")
                self.assertContains(response, "If you receive a verification link")
                self.assertNotContains(response, self.owner.username)
                self.assertNotContains(response, email)
                # Django masks CSRF tokens independently for each rendered page.
                pages.append(
                    re.sub(
                        rb'name="csrfmiddlewaretoken" value="[^"]+"',
                        b'name="csrfmiddlewaretoken" value="TOKEN"',
                        response.content,
                    )
                )
        self.assertEqual(pages[0], pages[1])
        self.assertEqual(pages[0], pages[2])

    def test_unused_email_receives_verification(self) -> None:
        self.submit_email("unused@example.net")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["unused@example.net"])
        self.assertEqual(
            message.subject, "[Weblate] Verify your e-mail address on Weblate"
        )
        for content in (message.body, message.alternatives[0].content):
            self.assertIn("Verify e-mail address", content)
            self.assertIn("verification_code=", content)
            self.assertNotIn("Confirm registration", content)
        self.assertEqual(
            set(self.user.social_auth.values_list("pk", flat=True)),
            self.original_identities,
        )
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )

    def test_empty_primary_email_requires_addition_link(self) -> None:
        self.user.email = ""
        self.user.save(update_fields=["email"])

        response = self.submit_email("unused@example.net")

        self.assertRedirects(response, reverse("email-sent"))
        url = self.assert_registration_mailbox(
            "[Weblate] Verify your e-mail address on Weblate"
        )
        self.assertEqual(mail.outbox[-1].to, ["unused@example.net"])
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url)
        self.assertRedirects(response, reverse("confirm"))
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("confirm"), {"password": "secret"}, follow=True
            )
        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=self.user, email="unused@example.net"
            ).exists()
        )

    def test_add_email_confirmation(self) -> None:
        self.check_add_email_confirmation(has_password=True)

    def test_add_email_without_password(self) -> None:
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.client.force_login(
            self.user, backend="social_core.backends.email.EmailAuth"
        )
        session = self.client.session
        session.pop("show_set_password", None)
        session.save()
        self.check_add_email_confirmation(has_password=False)

    def check_add_email_confirmation(self, *, has_password: bool) -> None:
        response = self.submit_email("unused@example.net")
        self.assert_breadcrumbs(response, "Check your e-mail")
        url = self.assert_registration_mailbox(
            "[Weblate] Verify your e-mail address on Weblate"
        )
        query = parse_qs(urlparse(url).query)
        user_count = User.objects.count()

        response = self.client.get(url)
        self.assert_breadcrumbs(response, "Verify e-mail address")
        self.assertContains(response, "Continue e-mail verification")
        self.assertNotContains(response, "create a Weblate account")
        self.assertNotContains(response, "Create account")
        self.assertIsNotNone(DjangoStorage.partial.load(query["partial_token"][0]))
        code = DjangoStorage.code.get_code(query["verification_code"][0])
        self.assertIsNotNone(code)
        self.assertFalse(code.verified)
        self.assertFalse(
            VerifiedEmail.objects.filter(email="unused@example.net").exists()
        )
        self.assertEqual(User.objects.count(), user_count)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url)
        if has_password:
            self.assertRedirects(response, reverse("confirm"))
            self.assert_breadcrumbs(response, "Confirm adding e-mail address")
            self.assertContains(response, "unused@example.net")
            self.assertContains(response, "current password")
            response = self.client.post(reverse("confirm"), {"password": "wrong"})
            self.assertContains(response, "You have entered an invalid password.")
            self.assertFalse(
                VerifiedEmail.objects.filter(email="unused@example.net").exists()
            )
            self.assertNotContains(response, "Your e-mail address has been added.")
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("confirm"), {"password": "secret"}, follow=True
                )
        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.assertContains(response, "Your e-mail address has been added.")
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=self.user, email="unused@example.net"
            ).exists()
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old-mailbox@example.org")
        self.assertEqual(User.objects.count(), user_count)

    def assert_breadcrumbs(
        self, response: _MonkeyPatchedWSGIResponse, current: str
    ) -> None:
        breadcrumbs = BeautifulSoup(response.content, "html.parser").select_one(
            "ol.breadcrumb"
        )
        assert isinstance(breadcrumbs, Tag)
        self.assertEqual(
            [
                " ".join(item.stripped_strings)
                for item in breadcrumbs.select("li.breadcrumb-item")
            ],
            ["Your profile", current],
        )
        ancestor = breadcrumbs.select_one("a")
        assert isinstance(ancestor, Tag)
        self.assertEqual(ancestor["href"], f"{reverse('profile')}#account")
        current_item = breadcrumbs.select_one('[aria-current="page"]')
        assert isinstance(current_item, Tag)
        self.assertEqual(current_item.get_text(strip=True), current)
        self.assertIsNone(current_item.find("a"))
        self.assertIsNone(breadcrumbs.find("a", href=reverse("register")))

    def test_add_email_entry_points(self) -> None:
        response = self.client.get(reverse("profile"))
        document = BeautifulSoup(response.content, "html.parser")
        for tab in ("account", "security"):
            with self.subTest(tab=tab):
                link = document.select_one(
                    f'#{tab} [data-href="{reverse("social:begin", args=("email",))}?next={reverse("profile")}%23account"]'
                )
                assert isinstance(link, Tag)
                self.assertIn("Add and verify e-mail address", link.get_text())
        response = self.client.post(
            reverse("social:begin", args=("email",)), follow=True
        )
        self.assert_breadcrumbs(response, "Add and verify e-mail address")
        self.assertContains(response, "You do not need access to your old mailbox.")

    def test_conflict_delivery_and_privacy(self) -> None:
        for email, expected_recipients in (
            (self.owner.email, [[self.owner.email]]),
            ("PRIMARY-MAILBOX@EXAMPLE.ORG", [["PRIMARY-MAILBOX@EXAMPLE.ORG"]]),
            ("secondary@example.net", [[self.owner.email], ["secondary@example.net"]]),
        ):
            with self.subTest(email=email):
                mail.outbox.clear()
                self.submit_email(email)
                self.assertEqual(
                    [message.to for message in mail.outbox], expected_recipients
                )
                guidance = mail.outbox[-1]
                self.assertEqual(
                    guidance.extra_headers["X-Weblate-Notification"], "email-conflict"
                )
                for content in (
                    guidance.body,
                    guidance.alternatives[0].content,
                    str(guidance.extra_headers),
                ):
                    self.assertNotIn(self.user.username, content)
                    self.assertNotIn(self.owner.username, content)
                    self.assertNotIn(self.owner.email, content)
                    self.assertNotIn("verification_code", content)
                    self.assertNotIn("partial_token", content)
                self.assertIn(
                    "sign out and use password recovery",
                    " ".join(guidance.body.split()),
                )
                self.assertIn(
                    f'href="http://example.com{reverse("password_reset")}"',
                    guidance.alternatives[0].content,
                )
                if len(mail.outbox) == 2:
                    self.assertEqual(
                        mail.outbox[0].extra_headers["X-Weblate-Notification"],
                        "account_activity",
                    )
        self.assertEqual(self.owner.auditlog_set.filter(activity="connect").count(), 3)
        self.assertEqual(
            set(self.user.social_auth.values_list("pk", flat=True)),
            self.original_identities,
        )
        self.assertFalse(Code.objects.exists())
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.check_password("other-secret"))

    def test_conflict_delivery_waits_for_commit(self) -> None:
        self.client.post(reverse("social:begin", args=("email",)))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("email_login"), {"email": self.owner.email})
            self.assertEqual(mail.outbox, [])
        self.assertEqual([message.to for message in mail.outbox], [[self.owner.email]])

    @override_settings(PASSWORD_RESET_URL="https://identity.example.org/recover")
    def test_external_recovery(self) -> None:
        self.submit_email(self.owner.email)
        self.assertIn(
            'href="https://identity.example.org/recover"',
            mail.outbox[0].alternatives[0].content,
        )

    @override_settings(CONTACT_FORM="disabled")
    def test_disabled_contact(self) -> None:
        for email in (self.owner.email, "unused@example.net"):
            with self.subTest(email=email):
                mail.outbox.clear()
                response = self.submit_email(email)
                self.assertNotContains(response, reverse("contact"))
                for content in (
                    mail.outbox[0].body,
                    mail.outbox[0].alternatives[0].content,
                ):
                    self.assertNotIn("Contact support", content)
                    self.assertNotIn(reverse("contact"), content)

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "django.contrib.auth.backends.ModelBackend",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        PASSWORD_RESET_URL=None,
    )
    def test_unavailable_recovery(self) -> None:
        self.client.force_login(
            self.user, backend="weblate.accounts.auth.WeblateUserBackend"
        )
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "secret"},
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("email_login"), {"email": self.owner.email})
        self.assertNotIn("Open password recovery", mail.outbox[0].body)
        self.assertIn("Contact support", mail.outbox[0].body)


class RegistrationTest(BaseRegistrationTest):
    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_registration_rollback_discards_email(self) -> None:
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            response = self.client.post(reverse("register"), REGISTRATION_DATA)
            self.assertRedirects(
                response, reverse("email-sent"), fetch_redirect_response=False
            )
            self.assertTrue(Code.objects.exists())
            transaction.set_rollback(True)
        self.assertFalse(Code.objects.exists())
        self.assertEqual(mail.outbox, [])

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_activation_token_is_not_logged(self) -> None:
        with (
            self.assertLogs("weblate", level="INFO") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(reverse("register"), REGISTRATION_DATA)

        self.assertRedirects(response, reverse("email-sent"))
        url = self.assert_registration_mailbox()
        logged = "\n".join(logs.output)
        self.assertIn("sending notification activation on email", logged)
        for values in parse_qs(urlparse(url).query).values():
            self.assertNotIn(values[0], logged)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=True)
    def test_direct_email_completion_does_not_send_registration_mail(self) -> None:
        self.client.post(reverse("social:begin", args=("email",)))
        response = self.client.post(
            reverse("social:complete", args=("email",)),
            {"email": REGISTRATION_DATA["email"]},
            follow=True,
        )
        self.assertRedirects(response, reverse("login"))
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(Code.objects.exists())

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_direct_email_completion_does_not_resend_pending_mail(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("register"), REGISTRATION_DATA)
        self.assertRedirects(
            response, reverse("email-sent"), fetch_redirect_response=False
        )
        self.assertEqual(len(mail.outbox), 1)

        response = self.client.get(
            reverse("social:complete", args=("email",)), follow=True
        )
        self.assertRedirects(response, reverse("login"))
        self.assert_registration()

    @override_settings(REGISTRATION_CAPTCHA=True)
    def test_direct_email_completion_does_not_send_reset_mail(self) -> None:
        User.objects.create_user("testuser", "test@example.com", "x")
        self.client.post(reverse("social:begin", args=("email",)))
        session = self.client.session
        session["password_reset"] = True
        session.save()
        for email in ("test@example.com", "test@EXAMPLE.COM"):
            response = self.client.post(
                reverse("social:complete", args=("email",)),
                {"email": email},
                follow=True,
            )
            self.assertRedirects(response, reverse("login"))
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_unicode_lookalike_domain(self) -> None:
        user = User.objects.create_user("victim", "victim@github.com", "secret")

        for address in ("victim@gıthub.com", "victim@github.com"):
            with self.subTest(address=address):
                response = self.request_password_reset(address, follow=True)
                self.assertContains(response, "Password reset almost complete")
                sent_mail = mail.outbox.pop()
                self.assertEqual(sent_mail.to, [address])
                self.assertEqual(
                    "verification_code=" in sent_mail.body,
                    address == "victim@github.com",
                )
                self.assertNotIn("perform_reset", self.client.session)

        user.refresh_from_db()
        self.assertTrue(user.check_password("secret"))

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_long_s_lookalike_domain(self) -> None:
        user = User.objects.create_user("victim", "victim@staff.com", "secret")
        response = self.client.post(
            reverse("password_reset"),
            {"email": "victim@ſtaff.com"},
            follow=True,
        )

        self.assertContains(response, "Password reset almost complete")
        sent_mail = mail.outbox.pop()
        self.assertEqual(sent_mail.to, ["victim@ſtaff.com"])
        self.assertNotIn("verification_code=", sent_mail.body)
        self.assertIsNone(UniqueEmailMixin.get_email_user("victim@ſtaff.com"))
        user.refresh_from_db()
        self.assertTrue(user.check_password("secret"))

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_uses_stored_address_for_ascii_case_match(self) -> None:
        user = User.objects.create_user("victim", "Victim@GitHub.com", "secret")
        self.request_password_reset("victim@github.com", follow=True)
        sent_mail = mail.outbox.pop()
        self.assertEqual(sent_mail.to, [user.email])
        self.assertIn("verification_code=", sent_mail.body)

    def test_unicode_email_identity_paths(self) -> None:
        user = User.objects.create_user("victim", "victim@github.com", "secret")
        social = user.social_auth.create(
            provider="email", uid="secondary@github.com", id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@github.com")

        for address in ("victim@gıthub.com", "victim@github.com"):
            with self.subTest(address=address):
                expected = user if address == "victim@github.com" else None
                self.assertEqual(UniqueEmailMixin.get_email_user(address), expected)
                self.assertEqual(user.has_email(address), expected is not None)
                self.assertEqual(lookup_invited_user(address), expected)
                self.assertEqual(
                    bulk_lookup_invited_users([address])[address], expected
                )
                self.assertEqual(
                    list(DjangoStorage.user.get_users_by_email(address)),
                    [user] if expected else [],
                )

        self.assertIsNone(UniqueEmailMixin.get_email_user("secondary@gıthub.com"))
        self.assertEqual(
            UniqueEmailMixin.get_email_owner("SECONDARY@GITHUB.COM"),
            (user, "secondary@github.com"),
        )
        invitation = Invitation(email="victim@github.com")
        self.assertFalse(invitation.matches_email("victim@gıthub.com"))
        self.assertTrue(invitation.matches_email("VICTIM@GITHUB.COM"))

    def test_distinct_unicode_email_addresses(self) -> None:
        ascii_user = User.objects.create_user("ascii", "first@staff.com", "secret")
        unicode_user = User.objects.create_user("unicode", "first@ſtaff.com", "secret")

        self.assertNotEqual(ascii_user.pk, unicode_user.pk)
        self.assertEqual(User.objects.get(email__iexact="FIRST@STAFF.COM"), ascii_user)
        self.assertEqual(
            User.objects.get(email__iexact="FIRST@ſTAFF.COM"), unicode_user
        )

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_loads_altcha_script(self) -> None:
        response = self.client.get(reverse("register"))

        self.assertContains(response, "js/vendor/altcha.js")

    @override_settings(REGISTRATION_CAPTCHA=False, ENABLE_HTTPS=True)
    def test_register_without_captcha_skips_altcha_script(self) -> None:
        response = self.client.get(reverse("register"))

        self.assertNotContains(response, "js/vendor/altcha.js")

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_captcha_fail(self) -> None:
        response = self.do_register()
        self.assertContains(response, "That was not correct, please try again.")
        self.assertContains(response, "Validation failed, please try again.")

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_captcha_gates_username_validation(self) -> None:
        User.objects.create_user(REGISTRATION_DATA["username"])

        response = self.do_register()

        self.assertContains(response, "That was not correct, please try again.")
        self.assertContains(response, "Validation failed, please try again.")
        self.assertNotContains(response, "This username is already taken.")

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_valid_captcha_validates_username(self) -> None:
        User.objects.create_user(REGISTRATION_DATA["username"])
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        self.solve_captcha(response, data)

        response = self.do_register(data)

        self.assertContains(response, "This username is already taken.")

    def solve_altcha(self, response, data: dict) -> None:
        form = response.context["form"]
        challenge: Challenge = form.challenge
        data["altcha"] = solve_altcha(challenge)

    def solve_math(self, response, data: dict) -> None:
        form = response.context["form"]
        data["captcha"] = form.mathcaptcha.result

    def solve_captcha(self, response, data: dict) -> None:
        form = response.context["form"]
        if form.fields["altcha"].required:
            self.solve_altcha(response, data)
        if form.fields["captcha"].required:
            self.solve_math(response, data)

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_partial_altcha(self) -> None:
        """Test registration with captcha enabled."""
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        self.solve_altcha(response, data)
        response = self.do_register(data)
        self.assertContains(response, "That was not correct, please try again.")

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_partial_match(self) -> None:
        """Test registration with captcha enabled."""
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        self.solve_math(response, data)
        response = self.do_register(data)
        self.assertContains(response, "Validation failed, please try again.")

    @override_settings(REGISTRATION_CAPTCHA=True, ENABLE_HTTPS=False)
    def test_register_partial_no_altcha(self) -> None:
        """Test registration with captcha enabled and altcha disabled."""
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        self.solve_math(response, data)
        response = self.do_register(data)
        self.assertContains(response, REGISTRATION_SUCCESS)

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_register_captcha(self) -> None:
        """Test registration with captcha enabled."""
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        self.solve_captcha(response, data)
        response = self.do_register(data)
        self.assertContains(response, REGISTRATION_SUCCESS)

        # Second registration should fail
        response = self.do_register(data)
        self.assertNotContains(response, REGISTRATION_SUCCESS)

    @override_settings(REGISTRATION_OPEN=False)
    def test_register_closed(self) -> None:
        # Disable registration
        response = self.do_register()
        self.assertContains(
            response, "Sorry, new registrations are turned off on this site."
        )

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_invitation_registration_requires_invited_email(self) -> None:
        invited_group, invitation = self.create_registration_invitation()
        self.use_invitation(invitation)

        data = REGISTRATION_DATA.copy()
        data["email"] = "attacker@example.org"
        response = self.do_register(data)

        self.assertContains(
            response,
            "This invitation can be accepted only by the e-mail address chosen by the inviter",
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())
        self.assertFalse(User.objects.filter(email=data["email"]).exists())
        self.assertFalse(User.objects.filter(groups=invited_group).exists())

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_invitation_registration_email_match_is_case_insensitive(self) -> None:
        invited_group, invitation = self.create_registration_invitation(
            email=REGISTRATION_DATA["email"].upper()
        )
        self.use_invitation(invitation)

        response = self.do_register()

        self.assertContains(response, REGISTRATION_SUCCESS)
        response = self.client.get(self.assert_registration_mailbox())
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Confirm invitation</li>',
            html=True,
        )
        self.assertContains(
            response, f'<a href="{reverse("register")}">Registration</a>', html=True
        )
        self.assert_registration()
        user = User.objects.get(username=REGISTRATION_DATA["username"])
        self.assertTrue(user.groups.filter(pk=invited_group.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_email_invitation_link_overrides_stale_session_invitation(self) -> None:
        _, stale_invitation = self.create_registration_invitation(
            email="stale@example.com"
        )
        invited_group = Group.objects.create(name="Current invitation")
        invitation = Invitation.objects.create(
            author=stale_invitation.author,
            email=REGISTRATION_DATA["email"],
            username=REGISTRATION_DATA["username"],
            full_name=REGISTRATION_DATA["fullname"],
            group=invited_group,
        )
        self.use_invitation(stale_invitation)

        response = self.client.get(invitation.get_absolute_url())

        self.assertRedirects(response, reverse("register"))
        self.assertEqual(self.client.session["invitation_link"], str(invitation.pk))

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_user_invitation_link_clears_stale_session_invitation(self) -> None:
        _, stale_invitation = self.create_registration_invitation(
            email="stale@example.com"
        )
        author = User.objects.create_user("inviter", "inviter@example.com", "x")
        invited_user = User.objects.create_user("invited", "invited@example.com", "x")
        invited_group = Group.objects.create(name="Invited user")
        invitation = Invitation.objects.create(
            author=author,
            user=invited_user,
            group=invited_group,
        )
        self.use_invitation(stale_invitation)

        response = self.client.get(invitation.get_absolute_url())

        self.assertContains(response, "Please sign-in to view this invitation.")
        self.assertNotIn("invitation_link", self.client.session)

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_expired_invitation_does_not_open_registration(self) -> None:
        _, invitation = self.create_registration_invitation()
        self.expire_invitation(invitation)
        self.use_invitation(invitation)

        response = self.do_register()

        self.assertContains(
            response, "Sorry, new registrations are turned off on this site."
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertNotIn("invitation_link", self.client.session)
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_expired_invitation_is_rejected_at_accept_time(self) -> None:
        invited_group, invitation = self.create_registration_invitation()
        self.use_invitation(invitation)

        response = self.do_register()
        self.assertContains(response, REGISTRATION_SUCCESS)
        confirmation_url = self.assert_registration_mailbox()
        self.expire_invitation(invitation)

        response = self.confirm_registration_url(confirmation_url, follow=True)

        self.assertContains(response, "This invitation has expired.")
        self.assertFalse(User.objects.filter(email=REGISTRATION_DATA["email"]).exists())
        self.assertFalse(User.objects.filter(groups=invited_group).exists())
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_expired_user_invitation_accept_rejected(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "invited@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author, user=invited_user, group=invited_group
        )
        self.expire_invitation(invitation)

        invitation.refresh_from_db()
        with self.assertRaisesRegex(InvitationExpiredError, "expired"):
            invitation.accept(None, invited_user)

        self.assertFalse(invited_user.groups.filter(pk=invited_group.pk).exists())
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_accept_invitation_helper_deletes_once(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "invited@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author, user=invited_user, group=invited_group
        )

        accept_invitation(None, invitation, invited_user)

        self.assertTrue(invited_user.groups.filter(pk=invited_group.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_accept_invitation_limit_languages(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "invited@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        czech = Language.objects.get(code="cs")
        invitation = Invitation.objects.create(
            author=author, user=invited_user, group=invited_group
        )
        invitation.limit_languages.add(czech)

        invitation.accept(None, invited_user)

        membership = TeamMembership.objects.get(user=invited_user, group=invited_group)
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["cs"]
        )
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_accept_invitation_empty_limit_languages_clears_membership(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "invited@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        czech = Language.objects.get(code="cs")
        invited_user.groups.add(invited_group)
        membership = TeamMembership.objects.get(user=invited_user, group=invited_group)
        membership.limit_languages.add(czech)
        invitation = Invitation.objects.create(
            author=author, user=invited_user, group=invited_group
        )

        invitation.accept(None, invited_user)

        membership.refresh_from_db()
        self.assertFalse(membership.limit_languages.exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_invitation_view_accept_handles_expired_race(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "invited@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author, user=invited_user, group=invited_group
        )
        self.client.force_login(invited_user)

        with patch(
            "weblate.auth.models.Invitation.accept",
            side_effect=InvitationExpiredError("Invitation expired on accept!"),
        ):
            response = self.client.post(invitation.get_absolute_url(), follow=True)

        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.assertContains(response, "This invitation has expired.")
        self.assertFalse(invited_user.groups.filter(pk=invited_group.pk).exists())
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_signed_in_user_accepts_email_invitation_primary_email(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "Invited@Example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author, email="invited@example.com", group=invited_group
        )
        self.client.force_login(invited_user)

        response = self.client.get(invitation.get_absolute_url(), follow=True)

        self.assertContains(response, "Accept invitation")

        response = self.client.post(invitation.get_absolute_url(), follow=True)

        self.assertRedirects(response, reverse("home"))
        self.assertTrue(invited_user.groups.filter(pk=invited_group.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_signed_in_user_accepts_email_invitation_verified_email(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        invited_user = User.objects.create_user("invited", "primary@example.com", "x")
        social = UserSocialAuth.objects.create(
            user=invited_user, provider="github", uid="invited", id_key="id"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@example.com")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author, email="SECONDARY@example.com", group=invited_group
        )
        self.client.force_login(invited_user)

        response = self.client.get(invitation.get_absolute_url(), follow=True)

        self.assertContains(response, "Accept invitation")

        response = self.client.post(invitation.get_absolute_url(), follow=True)

        self.assertRedirects(response, reverse("home"))
        self.assertTrue(invited_user.groups.filter(pk=invited_group.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_signed_in_user_rejects_unowned_email_invitation(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        attacker = User.objects.create_user("attacker", "attacker@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author,
            email="victim@example.com",
            group=invited_group,
            is_superuser=True,
        )
        self.client.force_login(attacker)

        response = self.client.post(invitation.get_absolute_url(), follow=True)

        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.assertContains(
            response,
            "This invitation can be accepted only by the e-mail address chosen by the inviter",
        )
        attacker.refresh_from_db()
        self.assertFalse(attacker.is_superuser)
        self.assertFalse(attacker.groups.filter(pk=invited_group.pk).exists())
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_email_invitation_accept_requires_matching_user_email(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        attacker = User.objects.create_user("attacker", "attacker@example.com", "x")
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author,
            email="victim@example.com",
            group=invited_group,
            is_superuser=True,
        )

        with self.assertRaisesRegex(InvitationUserMismatchError, "User mismatch"):
            invitation.accept(None, attacker)

        attacker.refresh_from_db()
        self.assertFalse(attacker.is_superuser)
        self.assertFalse(attacker.groups.filter(pk=invited_group.pk).exists())
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_stale_invitation_does_not_block_existing_social_login(self) -> None:
        author = User.objects.create_user("author", "author@example.com", "x")
        existing_user = User.objects.create_user(
            "existing", "existing@example.com", "x"
        )
        invited_group = Group.objects.create(name="Invited")
        invitation = Invitation.objects.create(
            author=author,
            email="victim@example.com",
            group=invited_group,
            is_superuser=True,
        )
        strategy = MagicMock()
        strategy.request.session = {"invitation_link": str(invitation.pk)}
        backend = MagicMock()

        ensure_valid(
            strategy,
            backend,
            existing_user,
            existing_user.pk,
            "activation",
            False,
            {"email": existing_user.email},
            invitation,
            str(invitation.pk),
        )
        handle_invite(
            strategy, backend, existing_user, None, str(invitation.pk), is_new=False
        )

        existing_user.refresh_from_db()
        self.assertFalse(existing_user.is_superuser)
        self.assertFalse(existing_user.groups.filter(pk=invited_group.pk).exists())
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())
        self.assertNotIn("invitation_link", strategy.request.session)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_register_redirects_authenticated_get(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "x")
        self.client.force_login(user)

        response = self.client.get(reverse("register"))

        self.assertRedirects(response, f"{reverse('profile')}#account")

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_register_redirects_authenticated_post(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "x")
        self.client.force_login(user)

        response = self.do_register()

        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(
            User.objects.filter(username=REGISTRATION_DATA["username"]).exists()
        )

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_double_register_logout(self, logout=True) -> None:
        """Test double registration from single browser with logout."""
        # First registration
        response = self.do_register()
        first_url = self.assert_registration_mailbox()
        mail.outbox.pop()

        # Second registration
        data = REGISTRATION_DATA.copy()
        data["email"] = "noreply@example.net"
        data["username"] = "second"
        response = self.do_register(data)
        second_url = self.assert_registration_mailbox()
        mail.outbox.pop()

        # Confirm first account
        response = self.confirm_registration_url(first_url, follow=True)
        self.assertTrue(
            User.objects.filter(email="noreply-weblate@example.org").exists()
        )
        # Accept terms if using legal
        if "weblate.legal.pipeline.tos_confirm" in settings.SOCIAL_AUTH_PIPELINE:
            response = self.confirm_tos(self.client, response)
        self.assertRedirects(response, reverse("password"))
        if logout:
            self.client.post(reverse("logout"))

        # Confirm second account
        self.confirm_registration_url(second_url, follow=True)
        self.assertEqual(
            User.objects.filter(email="noreply@example.net").exists(), logout
        )
        self.assertEqual(
            VerifiedEmail.objects.filter(email="noreply@example.net").exists(), logout
        )

    def test_double_register(self) -> None:
        """Test double registration from single browser without logout."""
        self.test_double_register_logout(False)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_verified_account_registration_attempt_links_password_reset(self) -> None:
        """Test registration attempt notification guides to password reset."""
        response = self.do_register()
        self.assertContains(response, REGISTRATION_SUCCESS)
        confirmation_url = self.assert_registration_mailbox()

        response = self.confirm_registration_url(confirmation_url, follow=True)
        if "weblate.legal.pipeline.tos_confirm" in settings.SOCIAL_AUTH_PIPELINE:
            response = self.confirm_tos(self.client, response)
        self.assertRedirects(response, reverse("password"))
        mail.outbox.clear()

        self.client.post(reverse("logout"))

        data = REGISTRATION_DATA.copy()
        data["username"] = "second"
        response = self.do_register(data)
        self.assertContains(response, REGISTRATION_SUCCESS)

        self.assertEqual(len(mail.outbox), 1)
        notification = mail.outbox[0]
        self.assert_notify_mailbox(notification)
        self.assertEqual(notification.to, [REGISTRATION_DATA["email"]])
        self.assertIn(
            "If it was you, reset your password to regain access to your account.",
            notification.body,
        )
        self.assertIn("Reset my password", notification.body)
        content = notification.alternatives[0][0]
        self.assertIn(
            f'href="http://example.com{reverse("password_reset")}"',
            content,
        )

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_register_missing(self) -> None:
        """Test handling of incomplete registration URL."""
        # Disable captcha
        response = self.do_register()
        # Check we did succeed
        self.assertContains(response, REGISTRATION_SUCCESS)

        # Confirm account
        url = self.assert_registration_mailbox()

        # Remove partial_token from URL
        url = url.split("?", maxsplit=1)[0]

        # Confirm account
        response = self.client.get(url, follow=True)
        self.assertRedirects(response, reverse("login"))
        self.assertContains(response, "the confirmation link probably expired")

    @override_settings(
        REGISTRATION_CAPTCHA=False,
        AUTH_LOCK_ATTEMPTS=5,
        RATELIMIT_ATTEMPTS=20,
    )
    def test_reset_ratelimit(self) -> None:
        """Test for password reset ratelimiting."""
        reset_rate_limit("password_reset", address="127.0.0.1")
        User.objects.create_user("testuser", "test@example.com", "x")
        self.assertEqual(len(mail.outbox), 0)

        for _unused in range(10):
            response = self.request_password_reset("test@example.com", follow=True)
            self.assertContains(response, "Password reset almost complete")

        # Even though we've asked 10 times for reset, user should get only
        # e-mails until rate limit is applied
        self.assertEqual(len(mail.outbox), 4)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_nonexisting(self) -> None:
        """Test for password reset of nonexisting e-mail."""
        response = self.client.get(reverse("password_reset"))
        self.assertContains(response, "Reset my password")
        response = self.client.post(
            reverse("password_reset"), {"email": "test@example.com"}, follow=True
        )
        self.assertContains(response, "Password reset almost complete")
        self.assertEqual(len(mail.outbox), 1)
        sent_mail = mail.outbox.pop()
        self.assertNotIn("verification_code=", sent_mail.body)

    @override_settings(REGISTRATION_CAPTCHA=False, RATELIMIT_ATTEMPTS=2)
    def test_reset_nonexisting_ratelimit(self) -> None:
        """Test rate limiting password resets for a nonexisting e-mail."""
        reset_rate_limit("password_reset", address="127.0.0.1")
        for _unused in range(2):
            response = self.client.post(
                reverse("password_reset"),
                {"email": "test@example.com"},
                follow=True,
            )
            self.assertContains(response, "Password reset almost complete")

        with patch("weblate.accounts.forms.User.objects.filter") as user_filter:
            response = self.client.post(
                reverse("password_reset"),
                {"email": "test@example.com"},
                follow=True,
            )
            self.assertContains(response, "Password reset almost complete")
            user_filter.assert_not_called()

        self.assertEqual(len(mail.outbox), 2)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_invalid(self) -> None:
        """Test for password reset of invalid e-mail."""
        response = self.client.get(reverse("password_reset"))
        self.assertContains(response, "Reset my password")
        response = self.client.post(
            reverse("password_reset"), {"email": "@example.com"}
        )
        self.assertContains(response, "Enter a valid e-mail address.")
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_weblate_services_scope(self) -> None:
        """Test scoped password reset copy for weblate.org service access."""
        User.objects.create_user("testuser", "test@example.com")
        scope_token = sign_password_reset_scope(
            PASSWORD_RESET_SCOPE_WEBLATE_SERVICES, "test@example.com"
        )

        response = self.client.get(
            reverse("password_reset"),
            {PASSWORD_RESET_SCOPE_TOKEN_PARAM: scope_token},
        )
        self.assertContains(response, "Reset my password")

        response = self.request_password_reset("test@example.com", follow=True)

        self.assertContains(response, "Password reset almost complete")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            f"{settings.EMAIL_SUBJECT_PREFIX}Set password for your Weblate account",
        )
        self.assertIn(
            "Weblate.org has created this Hosted Weblate sign-in account",
            message.body,
        )
        self.assertRegex(message.body, r"Set account\s+password")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_weblate_services_scope_ignores_untrusted_scope(self) -> None:
        """Test scoped password reset copy needs a matching signed token."""
        User.objects.create_user("testuser", "test@example.com")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("password_reset"),
                {
                    "email": "test@example.com",
                    PASSWORD_RESET_SCOPE_TOKEN_PARAM: PASSWORD_RESET_SCOPE_WEBLATE_SERVICES,
                },
                follow=True,
            )

        self.assertContains(response, "Password reset almost complete")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            f"{settings.EMAIL_SUBJECT_PREFIX}Password reset on Weblate",
        )
        self.assertNotIn(
            "Weblate.org has created this Hosted Weblate sign-in account",
            message.body,
        )
        self.assertRegex(message.body, r"Confirm password\s+reset")
        mail.outbox.clear()

        scope_token = sign_password_reset_scope(
            PASSWORD_RESET_SCOPE_WEBLATE_SERVICES, "other@example.com"
        )
        response = self.client.get(
            reverse("password_reset"),
            {PASSWORD_RESET_SCOPE_TOKEN_PARAM: scope_token},
        )
        self.assertContains(response, "Reset my password")
        response = self.request_password_reset("test@example.com", follow=True)

        self.assertContains(response, "Password reset almost complete")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            f"{settings.EMAIL_SUBJECT_PREFIX}Password reset on Weblate",
        )
        self.assertNotIn(
            "Weblate.org has created this Hosted Weblate sign-in account",
            message.body,
        )
        self.assertRegex(message.body, r"Confirm password\s+reset")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_secondary_verified_email(self) -> None:
        """Test password reset confirmation for a verified secondary e-mail."""
        user = User.objects.create_user("testuser", "primary@example.com", "x")
        social = user.social_auth.create(
            provider="email", uid="secondary@example.net", id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@example.net")

        response = self.request_password_reset("SECONDARY@EXAMPLE.NET", follow=True)

        self.assertContains(response, "Password reset almost complete")
        breadcrumbs = BeautifulSoup(response.content, "html.parser").select_one(
            "ol.breadcrumb"
        )
        assert isinstance(breadcrumbs, Tag)
        self.assertIsNone(breadcrumbs.find("a", href=reverse("register")))
        self.assertIsNotNone(breadcrumbs.find("a", href=reverse("password_reset")))
        self.assertEqual(mail.outbox[-1].to, ["secondary@example.net"])
        url = self.assert_registration_mailbox("[Weblate] Password reset on Weblate")
        response = self.client.get(url)
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Confirm password reset</li>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("password_reset")}">Password reset</a>',
            html=True,
        )
        response = self.confirm_registration_url(url, follow=True)
        self.assertNotContains(response, "Your e-mail address has been added.")
        self.assertRedirects(response, reverse("password_reset"))
        self.assertContains(response, "You can now set new one")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_secondary_verified_email_lookalike(self) -> None:
        user = User.objects.create_user("victim", "primary@example.com", "secret")
        social = user.social_auth.create(
            provider="email", uid="secondary@github.com", id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@github.com")

        self.assertFalse(
            VerifiedEmail.objects.filter(email__iexact="secondary@gıthub.com").exists()
        )
        self.assertTrue(
            VerifiedEmail.objects.filter(email__iexact="SECONDARY@GITHUB.COM").exists()
        )

        response = self.client.post(
            reverse("password_reset"),
            {"email": "secondary@gıthub.com"},
            follow=True,
        )

        self.assertContains(response, "Password reset almost complete")
        sent_mail = mail.outbox.pop()
        self.assertEqual(sent_mail.to, ["secondary@gıthub.com"])
        self.assertNotIn("verification_code=", sent_mail.body)
        self.assertNotIn("perform_reset", self.client.session)
        user.refresh_from_db()
        self.assertTrue(user.check_password("secret"))

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
    )
    def test_reset_captcha(self) -> None:
        """Test for password reset of invalid captcha."""
        response = self.client.get(reverse("password_reset"))
        self.assertContains(response, "Reset my password")
        with patch("weblate.accounts.views.check_rate_limit") as rate_limit:
            response = self.client.post(
                reverse("password_reset"),
                {"email": "test@example.com", "captcha": 9999},
            )
            rate_limit.assert_not_called()
        self.assertContains(response, "That was not correct, please try again.")
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_anonymous(self) -> None:
        """Test for password reset of anonymous user."""
        response = self.client.get(reverse("password_reset"))
        self.assertContains(response, "Reset my password")
        response = self.client.post(
            reverse("password_reset"), {"email": "noreply@weblate.org"}
        )
        self.assertContains(
            response, "No password reset for deleted or anonymous user."
        )
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_twice(self) -> None:
        """Test for password reset for different users."""
        User.objects.create_user("testuser", "test@example.com", "x")
        User.objects.create_user("testuser2", "test2@example.com", "x")

        response = self.request_password_reset("test@example.com")
        self.assertRedirects(response, reverse("email-sent"))
        self.assert_registration(reset=True)

        self.assertEqual({"test@example.com"}, {i.to[0] for i in mail.outbox})
        self.assertEqual(
            {
                "[Weblate] Activity on your account at Weblate",
                "[Weblate] Password reset on Weblate",
            },
            {i.subject for i in mail.outbox},
        )
        mail.outbox.clear()

        response = self.request_password_reset("test2@example.com")
        self.assertRedirects(response, reverse("email-sent"))
        self.assert_registration(reset=True)
        self.assertEqual({"test2@example.com"}, {i.to[0] for i in mail.outbox})
        self.assertEqual(
            {
                "[Weblate] Activity on your account at Weblate",
                "[Weblate] Password reset on Weblate",
            },
            {i.subject for i in mail.outbox},
        )
        mail.outbox.clear()

    @override_settings(
        REGISTRATION_CAPTCHA=False,
        RATELIMIT_PASSWORD_RESET_ATTEMPTS=2,
        RATELIMIT_PASSWORD_RESET_WINDOW=300,
        RATELIMIT_PASSWORD_RESET_LOCKOUT=600,
    )
    def test_confirmed_reset_posts_are_limited_per_account(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "x")
        user.set_unusable_password()
        user.save(update_fields=["password"])
        session = self.client.session
        session["perform_reset"] = user.pk
        session[PASSWORD_RESET_AUTH_HASH_SESSION] = user.get_session_auth_hash()
        session.save()
        reset_rate_limit("password_reset", user=user)
        self.addCleanup(reset_rate_limit, "password_reset", user=user)
        url = reverse("password_reset")

        with patch(
            "weblate.accounts.views.SetPasswordForm", wraps=SetPasswordForm
        ) as forms:
            for _ in range(2):
                self.assertEqual(self.client.post(url, {}).status_code, 200)
            response = self.client.post(url, {}, REMOTE_ADDR="192.0.2.1")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response["Location"]).path, url)
        self.assertEqual(forms.call_count, 2)
        self.assertEqual(self.client.session["perform_reset"], user.pk)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_can_complete_with_more_passwords_than_history_limit(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "x")
        old_hash = user.password
        AuditLog.objects.bulk_create(
            AuditLog(
                user=user,
                activity="password",
                params={"password": make_password(f"historical-password-{index}")},
            )
            for index in range(17)
        )

        self.confirm_password_reset(self.client)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        self.assertEqual(
            AuditLog.objects.get(user=user, activity="reset").params["password"],
            old_hash,
        )

        password = "new-unique-password-123"
        response = self.client.post(
            reverse("password_reset"),
            {"new_password1": password, "new_password2": password},
        )
        self.assertRedirects(response, reverse("login"))
        user.refresh_from_db()
        self.assertTrue(user.check_password(password))

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_repeated_confirmations_do_not_store_unusable_hashes(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "x")
        self.confirm_password_reset(self.client)
        self.confirm_password_reset(Client())

        logs = list(AuditLog.objects.filter(user=user, activity="reset"))
        self.assertEqual(len(logs), 2)
        self.assertEqual(sum("password" in log.params for log in logs), 1)

        response = self.client.post(
            reverse("password_reset"),
            {
                "new_password1": "new-unique-password-123",
                "new_password2": "new-unique-password-123",
            },
        )
        self.assertRedirects(response, reverse("login"))
        log = AuditLog.objects.get(user=user, activity="password")
        self.assertNotIn("password", log.params)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_twice_can_open_first_link_last(self) -> None:
        """Test older password reset links survive later same-session requests."""
        User.objects.create_user("testuser", "test@example.com", "x")
        User.objects.create_user("testuser2", "test2@example.com", "x")

        response = self.request_password_reset("test@example.com")
        self.assertRedirects(response, reverse("email-sent"))
        first_url = self.assert_registration_mailbox(
            "[Weblate] Password reset on Weblate"
        )
        mail.outbox.clear()

        response = self.request_password_reset("test2@example.com")
        self.assertRedirects(response, reverse("email-sent"))
        self.assert_registration_mailbox("[Weblate] Password reset on Weblate")
        mail.outbox.clear()

        response = self.confirm_registration_url(first_url, follow=True)
        self.assertRedirects(response, reverse("password_reset"))
        self.assertContains(response, "You can now set new one")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_parallel(self) -> None:
        """Test for password reset from two browsers."""
        User.objects.create_user("testuser", "test@example.com", "x")
        match = "[Weblate] Password reset on Weblate"

        client2 = Client()

        # First reset
        response = self.request_password_reset("test@example.com")
        self.assertRedirects(response, reverse("email-sent"))

        response = self.confirm_registration_url(
            self.assert_registration_mailbox(match), follow=True
        )
        self.assertRedirects(response, reverse("password_reset"))
        self.assertContains(response, "You can now set new one")

        mail.outbox = []

        # Second reset
        response = self.request_password_reset("test@example.com", client=client2)
        self.assertRedirects(response, reverse("email-sent"))

        response = self.confirm_registration_url(
            self.assert_registration_mailbox(match), client2, follow=True
        )
        self.assertRedirects(response, reverse("password_reset"))
        self.assertContains(response, "You can now set new one")

        # Set first password
        response = self.client.post(
            reverse("password_reset"),
            {
                "new_password1": "2pa$$word!",
                "new_password2": "2pa$$word!",
                "regenerate_api_key": "on",
            },
            follow=True,
        )
        self.assertContains(response, "Your password has been changed")

        # Set second password
        response = client2.post(
            reverse("password_reset"),
            {
                "new_password1": "3pa$$word!",
                "new_password2": "3pa$$word!",
                "regenerate_api_key": "on",
            },
            follow=True,
        )
        self.assertContains(response, "Password reset has been already completed.")

    def confirm_password_reset(self, client: Client) -> None:
        mail.outbox = []
        response = self.request_password_reset("test@example.com", client=client)
        self.assertRedirects(response, reverse("email-sent"))
        response = self.confirm_registration_url(
            self.assert_registration_mailbox("[Weblate] Password reset on Weblate"),
            client,
            follow=True,
        )
        self.assertRedirects(response, reverse("password_reset"))
        self.assertContains(response, "You can now set new one")

    @override_settings(REGISTRATION_CAPTCHA=False, INACTIVE_ACCOUNT_EXPIRY=365)
    def test_reset_during_removal_cancels_final_check(self) -> None:
        now = timezone.now()
        user = User.objects.create_user(
            "testuser", "test@example.com", "x", date_joined=now - timedelta(days=400)
        )
        state = AccountActivity.objects.create(user=user, removal_at=now, reminded=True)
        self.request_password_reset(user.email, follow=True)
        url = self.assert_registration_mailbox("[Weblate] Password reset on Weblate")

        def confirm_reset(target: User, _actor: User) -> None:
            self.assertEqual(target, user)
            self.confirm_registration_url(url)

        # The repository flush separates candidate selection from the locked recheck.
        with patch(
            "weblate.accounts.utils.commit_pending_for_user", side_effect=confirm_reset
        ):
            cleanup_inactive_accounts()
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.auditlog_set.filter(activity="reset").exists())
        state.refresh_from_db()
        self.assertIsNone(state.removal_at)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_confirmation_cancels_removal(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "x")
        for _attempt in range(2):
            # The second confirmation starts with an unusable password.
            timestamp = timezone.now()
            state, _ = AccountActivity.objects.update_or_create(
                user=user,
                defaults={
                    "removal_at": timestamp,
                    "reminded": True,
                    "warning_queued_at": timestamp - timedelta(days=30),
                    "reminder_queued_at": timestamp - timedelta(days=5),
                },
            )
            client = Client()
            mail.outbox.clear()
            response = self.request_password_reset("test@example.com", client=client)
            self.assertRedirects(response, reverse("email-sent"))
            state.refresh_from_db()
            self.assertEqual(state.removal_at, timestamp)
            cache.set(f"account-activity:{user.pk}", True, 60)
            self.addCleanup(cache.delete, f"account-activity:{user.pk}")
            response = self.confirm_registration_url(
                self.assert_registration_mailbox("[Weblate] Password reset on Weblate"),
                client,
                follow=True,
            )
            self.assertRedirects(response, reverse("password_reset"))
            self.assertContains(response, "You can now set new one")
            state.refresh_from_db()
            assert state.last_activity is not None
            self.assertGreaterEqual(state.last_activity, timestamp)
            self.assertIsNone(state.removal_at)
            self.assertFalse(state.reminded)
            self.assertIsNone(state.warning_queued_at)
            self.assertIsNone(state.reminder_queued_at)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_stale_locked(self) -> None:
        """Test that confirmed password reset does not survive account lock."""
        user = User.objects.create_user("testuser", "test@example.com", "x")
        client2 = Client()

        Client().force_login(user)
        self.assertTrue(UserSession.objects.filter(user=user).exists())
        self.confirm_password_reset(self.client)
        self.assertFalse(UserSession.objects.filter(user=user).exists())

        # Complete second reset
        self.confirm_password_reset(client2)
        response = client2.post(
            reverse("password_reset"),
            {"new_password1": "2pa$$word!", "new_password2": "2pa$$word!"},
            follow=True,
        )
        self.assertContains(response, "Your password has been changed")

        # Locking the account makes the password unusable again
        lock_user(user, "locked")

        # The first reset is no longer valid
        response = self.client.post(
            reverse("password_reset"),
            {"new_password1": "3pa$$word!", "new_password2": "3pa$$word!"},
            follow=True,
        )
        self.assertContains(response, "Password reset has been already completed.")
        self.assertNotIn("perform_reset", self.client.session)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_stale_repeated(self) -> None:
        """Test that confirmed password reset does not survive later reset."""
        user = User.objects.create_user("testuser", "test@example.com", "x")
        client2 = Client()
        client3 = Client()

        # Confirm first reset, but do not complete it
        self.confirm_password_reset(self.client)

        # Complete second reset
        self.confirm_password_reset(client2)
        response = client2.post(
            reverse("password_reset"),
            {"new_password1": "2pa$$word!", "new_password2": "2pa$$word!"},
            follow=True,
        )
        self.assertContains(response, "Your password has been changed")

        # Confirming third reset makes the password unusable again
        self.confirm_password_reset(client3)

        # The first reset is no longer valid
        response = self.client.post(
            reverse("password_reset"),
            {"new_password1": "3pa$$word!", "new_password2": "3pa$$word!"},
            follow=True,
        )
        self.assertContains(response, "Password reset has been already completed.")
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())

        # The third reset can be completed
        response = client3.post(
            reverse("password_reset"),
            {"new_password1": "4pa$$word!", "new_password2": "4pa$$word!"},
            follow=True,
        )
        self.assertContains(response, "Your password has been changed")
        user.refresh_from_db()
        self.assertTrue(user.check_password("4pa$$word!"))

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_changed_during_form_validation(self) -> None:
        """A reset cannot overwrite a password changed after its first check."""
        user = User.objects.create_user("testuser", "test@example.com", "x")
        self.confirm_password_reset(self.client)
        original_is_valid = SetPasswordForm.is_valid

        def change_password_after_validation(form: SetPasswordForm) -> bool:
            valid = original_is_valid(form)
            if valid:
                user.set_password("2pa$$word!")
                user.save(update_fields=["password"])
            return valid

        with patch.object(
            SetPasswordForm, "is_valid", change_password_after_validation
        ):
            response = self.client.post(
                reverse("password_reset"),
                {"new_password1": "3pa$$word!", "new_password2": "3pa$$word!"},
                follow=True,
            )
        self.assertContains(response, "Password reset has been already completed.")
        user.refresh_from_db()
        self.assertTrue(user.check_password("2pa$$word!"))
        self.assertFalse(user.check_password("3pa$$word!"))

    def test_wrong_username(self) -> None:
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        data["username"] = ""
        self.solve_captcha(response, data)
        response = self.do_register(data)
        self.assertContains(response, "This field is required.")

    def test_wrong_mail(self) -> None:
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        data["email"] = "x"
        self.solve_captcha(response, data)
        response = self.do_register(data)
        self.assertContains(response, "Enter a valid e-mail address.")

    @override_settings(REGISTRATION_EMAIL_MATCH="^.*@weblate.org$")
    def test_filtered_mail(self) -> None:
        response = self.client.get(reverse("register"))
        data = REGISTRATION_DATA.copy()
        data["email"] = "noreply@example.com"
        self.solve_captcha(response, data)
        response = self.do_register(data)
        self.assertContains(response, "This e-mail address is disallowed.")

        response = self.client.get(reverse("register"))
        data["email"] = "noreply@weblate.org"
        self.solve_captcha(response, data)
        response = self.client.post(reverse("register"), data, follow=True)
        self.assertNotContains(response, "This e-mail address is disallowed.")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_add_mail(self, fails=False) -> None:
        """Adding mail to existing account."""
        # Create user
        self.perform_registration()
        self.verify_sensitive_password("1pa$$word!")

        # Check adding e-mail page
        response = self.client.post(
            reverse("social:begin", args=("email",)), follow=True
        )
        self.assertContains(response, "Add and verify e-mail address")
        self.assertContains(response, "Send verification e-mail")
        self.assertContains(response, f"{reverse('profile')}#account")
        self.assertContains(response, "Back to account settings")

        # Try invalid address first
        response = self.client.post(reverse("email_login"), {"email": "invalid"})
        self.assertContains(response, "is-invalid")

        # Add e-mail account
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("email_login"), {"email": "second@example.net"}, follow=True
            )
        self.assertRedirects(response, reverse("email-sent"))
        self.assertContains(response, "Check your e-mail")
        self.assertContains(response, "Check your e-mail for instructions.")
        self.assertNotContains(response, "Registration almost complete")

        if fails:
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(
                mail.outbox[0].extra_headers["X-Weblate-Notification"], "email-conflict"
            )
            return

        # Verify confirmation mail
        url = self.assert_registration_mailbox(
            "[Weblate] Verify your e-mail address on Weblate"
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url, follow=True)
        self.assertRedirects(response, reverse("confirm"))

        # Enter wrong password
        user = User.objects.get(username="username")
        reset_rate_limit("confirm", user=user)
        response = self.client.post(reverse("confirm"), {"password": "invalid"})
        self.assertContains(response, "You have entered an invalid password.")

        # Correct password
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("confirm"), {"password": "1pa$$word!"}, follow=True
            )
        self.assertRedirects(response, f"{reverse('profile')}#account")

        # Check database models
        user = User.objects.get(username="username")
        self.assertEqual(VerifiedEmail.objects.filter(social__user=user).count(), 2)
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=user, email="second@example.net"
            ).exists()
        )

        # Check notification
        notification = mail.outbox.pop()
        self.assert_notify_mailbox(notification)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_add_existing(self) -> None:
        """Adding existing mail to existing account should fail."""
        target = User.objects.create_user("testuser", "second@example.net", "x")
        self.test_add_mail(True)
        audit = target.auditlog_set.get(activity="connect")
        self.assertNotIn("username", audit.params)
        self.assertNotIn("Triggered by", str(audit.get_extra_message()))
        self.assertNotIn("username", mail.outbox[0].body)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_remove_mail(self) -> None:
        # Register user with two mails
        self.test_add_mail()
        mail.outbox = []

        user = User.objects.get(username="username")
        social = user.social_auth.get(uid="noreply-weblate@example.org")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse(
                    "social:disconnect_individual",
                    kwargs={"backend": social.provider, "association_id": social.pk},
                ),
            )
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            "Your e-mail no longer belongs to verified account, "
            "it has been changed to second@example.net.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        notification = mail.outbox.pop()
        self.assert_notify_mailbox(notification)

    def test_remove_mail_invalidates_other_sessions_without_password(self) -> None:
        """Removing a social identity rotates sessions for social-only accounts."""
        user = User.objects.create_user("username", "primary@example.org")
        user.set_unusable_password()
        user.save(update_fields=["password"])
        first_social = user.social_auth.create(provider="github", uid="1", id_key="id")
        second_social = user.social_auth.create(
            provider="email", uid="second", id_key="email"
        )
        VerifiedEmail.objects.create(social=first_social, email="primary@example.org")
        VerifiedEmail.objects.create(social=second_social, email="second@example.org")

        self.client.force_login(user)
        session = self.client.session
        session.pop("show_set_password", None)
        session.save()
        other_client = Client()
        other_client.force_login(user)
        session = other_client.session
        session.pop("show_set_password", None)
        session.save()

        response = self.client.post(
            reverse(
                "social:disconnect_individual",
                kwargs={
                    "backend": first_social.provider,
                    "association_id": first_social.pk,
                },
            ),
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(user.social_auth.filter(pk=first_social.pk).exists())
        self.assertIn(SESSION_KEY, self.client.session)

        other_client.get(reverse("profile"))
        self.assertNotIn(SESSION_KEY, other_client.session)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_remove_mail_verified(self) -> None:
        """Test rejected removal of association in case no verified e-mail left."""
        # Register user with two mails
        self.test_add_mail()
        mail.outbox = []

        user = User.objects.get(username="username")
        social = user.social_auth.get(uid="noreply-weblate@example.org")

        # Remove other verified emails
        VerifiedEmail.objects.exclude(social=social).delete()

        response = self.client.post(
            reverse(
                "social:disconnect_individual",
                kwargs={"backend": social.provider, "association_id": social.pk},
            ),
            follow=True,
        )
        self.assertContains(
            response, "Add another identity by confirming your e-mail address first."
        )

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_pipeline_redirect(self) -> None:
        """Test pipeline redirect using next parameter."""
        # Create user
        self.perform_registration()
        self.verify_sensitive_password("1pa$$word!")

        # Valid next URL
        response = self.client.post(
            reverse("social:begin", args=("email",)), {"next": "/#valid"}
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("email_login"), {"email": "second@example.net"}, follow=True
            )
        self.assertRedirects(response, reverse("email-sent"))

        # Verify confirmation mail
        url = self.assert_registration_mailbox(
            "[Weblate] Verify your e-mail address on Weblate"
        )
        # Confirmation
        mail.outbox.pop()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url, follow=True)
        self.assertRedirects(response, reverse("confirm"))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("confirm"), {"password": "1pa$$word!"}, follow=True
            )
        self.assertRedirects(response, "/#valid")
        # Activity
        mail.outbox.pop()

        # Invalid next URL
        response = self.client.post(
            reverse("social:begin", args=("email",)), {"next": "////example.com"}
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("email_login"), {"email": "third@example.net"}, follow=True
            )
        self.assertRedirects(response, reverse("email-sent"))

        # Verify confirmation mail
        url = self.assert_registration_mailbox(
            "[Weblate] Verify your e-mail address on Weblate"
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_registration_url(url, follow=True)
        self.assertRedirects(response, reverse("confirm"))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("confirm"), {"password": "1pa$$word!"}, follow=True
            )
        # We should fallback to default URL
        self.assertRedirects(response, "/accounts/profile/#account")

    def mock_oauth_json(
        self,
        token_url: str,
        user_url: str,
        emails_url: str,
        user_json: dict[str, object],
        emails: list[dict[str, object]],
    ) -> None:
        responses.add(
            responses.POST,
            token_url,
            json={"access_token": "123", "token_type": "bearer"},
        )
        responses.add(responses.GET, user_url, json=user_json)
        responses.add(responses.GET, emails_url, json=emails)

    def complete_oauth_login(self, provider: str) -> _MonkeyPatchedWSGIResponse:
        response = self.client.post(reverse("social:begin", args=(provider,)))
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response["Location"]).query)
        return_query = parse_qs(urlparse(query["redirect_uri"][0]).query)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.get(
                reverse("social:complete", args=(provider,)),
                {
                    "state": query["state"][0] or return_query["state"][0],
                    "code": "XXX",
                },
                follow=True,
            )

    def finish_oauth_tos(
        self, response: _MonkeyPatchedWSGIResponse
    ) -> _MonkeyPatchedWSGIResponse:
        if "weblate.legal.pipeline.tos_confirm" in settings.SOCIAL_AUTH_PIPELINE:
            with self.captureOnCommitCallbacks(execute=True):
                return self.confirm_tos(self.client, response)
        return response

    def assert_verified_emails(self, expected: set[tuple[str, bool]]) -> User:
        user = User.objects.get(username="weblate")
        self.assertEqual(
            set(
                VerifiedEmail.objects.filter(social__user=user).values_list(
                    "email", "is_deliverable"
                )
            ),
            expected,
        )
        return user

    @responses.activate
    @social_core_override_settings(AUTHENTICATION_BACKENDS=GH_BACKENDS)
    def test_github(self, confirm=None, fail=False, blocked=False) -> None:
        """Test GitHub integration."""
        if self.client.session.get(SESSION_KEY):
            self.verify_sensitive_password("x")
        emails_url = "https://api.github.com/user/emails"
        self.mock_oauth_json(
            "https://github.com/login/oauth/access_token",
            "https://api.github.com/user",
            emails_url,
            {
                "email": "",
                "login": "weblate",
                "id": 1,
                "name": "Test Weblate Name",
            },
            [
                {
                    "email": "noreply@users.noreply.github.com",
                    "verified": True,
                    "primary": False,
                    "visibility": "public",
                },
                {
                    "email": "noreply2@example.org",
                    "verified": False,
                    "primary": False,
                    "visibility": "public",
                },
                {
                    "email": "noreply-other@example.org",
                    "verified": True,
                    "primary": True,
                    "visibility": "private",
                },
                {
                    "email": "noreply-weblate@example.org",
                    "verified": True,
                    "primary": False,
                    "visibility": "public",
                },
            ],
        )
        response = self.complete_oauth_login("github")
        responses.assert_call_count(emails_url, 1)
        if fail:
            self.assertContains(response, "is already in use for another account")
            return
        if blocked:
            self.assertContains(response, "Could not complete registration.")
            self.assertFalse(
                User.objects.get(username="weblate")
                .social_auth.filter(provider="github")
                .exists()
            )
            self.assertNotIn(SESSION_KEY, self.client.session)
            return
        if confirm:
            self.assertContains(response, "Confirm adding user identity")
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("confirm"), {"password": confirm}, follow=True
                )
        response = self.finish_oauth_tos(response)
        self.assertContains(response, "Test Weblate Name")
        user = self.assert_verified_emails(
            {
                ("noreply-other@example.org", True),
                ("noreply-weblate@example.org", True),
                ("noreply@users.noreply.github.com", False),
            }
        )
        self.assertEqual(user.full_name, "Test Weblate Name")
        self.assertEqual(user.email, "noreply-weblate@example.org")

    @responses.activate
    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=GITEA_BACKENDS,
        SOCIAL_AUTH_GITEA_KEY="test",
        SOCIAL_AUTH_GITEA_SECRET="test",
    )
    def test_gitea(self) -> None:
        """Test Gitea integration and verified secondary e-mails."""
        if not GITEA_OAUTH_Fetches_EMAILS:
            self.skipTest(
                "Requires social-auth-core release with Gitea /api/v1/user/emails"
            )
        if self.client.session.get(SESSION_KEY):
            self.verify_sensitive_password("x")
        emails_url = "https://gitea.com/api/v1/user/emails"
        self.mock_oauth_json(
            "https://gitea.com/login/oauth/access_token",
            "https://gitea.com/api/v1/user",
            emails_url,
            {
                "email": "primary@example.org",
                "login": "weblate",
                "id": 1,
                "full_name": "Test Gitea Name",
            },
            [
                {
                    "email": "primary@example.org",
                    "verified": True,
                    "primary": True,
                },
                {
                    "email": "secondary@example.org",
                    "verified": True,
                    "primary": False,
                },
                {
                    "email": "unverified@example.org",
                    "verified": False,
                    "primary": False,
                },
            ],
        )
        response = self.complete_oauth_login("gitea")
        responses.assert_call_count(emails_url, 1)
        response = self.finish_oauth_tos(response)
        self.assertContains(response, "Test Gitea Name")
        user = self.assert_verified_emails(
            {
                ("primary@example.org", True),
                ("secondary@example.org", True),
            }
        )
        self.assertEqual(user.full_name, "Test Gitea Name")
        self.assertEqual(user.email, "primary@example.org")

    @override_settings(REGISTRATION_ALLOW_DISPOSABLE_EMAILS=False)
    def test_store_email_policy(self) -> None:
        user = User.objects.create_user("weblate", "user@example.org", "x")
        social = user.social_auth.create(provider="github", uid="1", id_key="id")
        backend = MagicMock(REQUIRES_EMAIL_VALIDATION=False)
        backend.setting.return_value = False
        noreply = "12345+weblate@users.noreply.github.com"
        for pattern, expected in (
            (".*", {("user@example.org", True), (noreply, False)}),
            (r"^.*@example\.org$", {("user@example.org", True)}),
            (
                r"^.*@(example\.org|users\.noreply\.github\.com)$",
                {("user@example.org", True), (noreply, False)},
            ),
        ):
            with (
                self.subTest(pattern=pattern),
                override_settings(REGISTRATION_EMAIL_MATCH=pattern),
            ):
                # A preexisting disallowed claim must be removed as well.
                VerifiedEmail.objects.create(
                    social=social, email="user@disposablemails.com"
                )
                store_email(
                    MagicMock(),
                    backend,
                    user,
                    social,
                    {
                        "verified_emails": [
                            ("user@example.org", True),
                            (noreply, False),
                            ("user@disposablemails.com", True),
                            ("invalid", True),
                            ("a" * EMAIL_LENGTH + "@example.org", True),
                        ]
                    },
                )
                self.assertEqual(
                    set(
                        social.verifiedemail_set.values_list("email", "is_deliverable")
                    ),
                    expected,
                )

    @override_settings(REGISTRATION_EMAIL_MATCH=r"^.*@example\.org$")
    def test_store_email_disallowed_fallback(self) -> None:
        user = User.objects.create_user("weblate", "user@example.org", "x")
        social = user.social_auth.create(provider="github", uid="1", id_key="id")
        VerifiedEmail.objects.create(social=social, email="user@outside.example")
        store_email(
            MagicMock(), MagicMock(), user, social, {"email": "user@outside.example"}
        )
        self.assertFalse(social.verifiedemail_set.exists())

    def test_store_email_multiple_existing(self) -> None:
        """Store email when an identity has several verified e-mails."""
        user = User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        social = user.social_auth.create(provider="github", uid="1", id_key="id")
        VerifiedEmail.objects.create(social=social, email="old@example.org")
        VerifiedEmail.objects.create(
            social=social,
            email="noreply-weblate@example.org",
            is_deliverable=False,
        )

        store_email(
            MagicMock(),
            MagicMock(),
            user,
            social,
            {"email": "noreply-weblate@example.org"},
        )

        self.assertEqual(VerifiedEmail.objects.filter(social=social).count(), 1)
        self.assertTrue(
            VerifiedEmail.objects.get(
                social=social, email="noreply-weblate@example.org"
            ).is_deliverable
        )
        self.assertFalse(
            VerifiedEmail.objects.filter(
                social=social, email="old@example.org"
            ).exists()
        )

    def test_store_email_multiple_existing_new_email(self) -> None:
        """Store email by reusing one of several existing verified e-mails."""
        user = User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        social = user.social_auth.create(provider="github", uid="1", id_key="id")
        VerifiedEmail.objects.create(social=social, email="old@example.org")
        VerifiedEmail.objects.create(social=social, email="second@example.org")

        store_email(
            MagicMock(),
            MagicMock(),
            user,
            social,
            {"email": "noreply-weblate@example.org"},
        )

        self.assertEqual(VerifiedEmail.objects.filter(social=social).count(), 1)
        self.assertEqual(
            set(
                VerifiedEmail.objects.filter(social=social).values_list(
                    "email", "is_deliverable"
                )
            ),
            {("noreply-weblate@example.org", True)},
        )

    def test_store_email_verified_emails_cleanup(self) -> None:
        """Store all verified e-mails and clean up stale duplicate entries."""
        user = User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        social = user.social_auth.create(provider="github", uid="1", id_key="id")
        backend = MagicMock(REQUIRES_EMAIL_VALIDATION=False)
        backend.setting.return_value = False
        VerifiedEmail.objects.create(social=social, email="old@example.org")
        VerifiedEmail.objects.create(social=social, email="first@example.org")
        VerifiedEmail.objects.create(social=social, email="first@example.org")

        store_email(
            MagicMock(),
            backend,
            user,
            social,
            {
                "verified_emails": [
                    ("first@example.org", True),
                    ("second@example.org", False),
                ]
            },
        )

        self.assertEqual(
            set(
                VerifiedEmail.objects.filter(social=social).values_list(
                    "email", "is_deliverable"
                )
            ),
            {("first@example.org", True), ("second@example.org", False)},
        )

    def test_github_existing(self) -> None:
        """A signed-out GitHub login cannot rebind an existing account."""
        User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        self.test_github(blocked=True)

    def test_github_existing_passwordless_superuser(self) -> None:
        """Missing verified e-mail and password do not permit rebinding."""
        User.objects.create_user(
            "weblate", "noreply-weblate@example.org", is_superuser=True
        )
        self.test_github(blocked=True)

    @override_settings(REGISTRATION_REBIND=True)
    def test_github_rebind_existing(self) -> None:
        """Explicitly enabled rebinding still requires the account password."""
        User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        self.test_github(confirm="x")

    @override_settings(REGISTRATION_REBIND=True)
    def test_github_rebind_existing_verified_email(self) -> None:
        """Rebinding permits an address already verified by the account."""
        user = User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        social = user.social_auth.create(
            provider="email", uid=user.email, id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email=user.email)
        self.test_github(confirm="x")

    @override_settings(REGISTRATION_REBIND=True)
    def test_github_rebind_passwordless(self) -> None:
        """Explicitly enabled rebinding accepts a passwordless account."""
        user = User.objects.create_user(
            "weblate", "noreply-weblate@example.org", is_superuser=True
        )
        self.test_github()
        self.assertEqual(int(self.client.session[SESSION_KEY]), user.pk)

    def test_github_linked(self) -> None:
        """An existing provider identity can still sign in."""
        user = User.objects.create_user("weblate", "noreply-weblate@example.org")
        user.social_auth.create(provider="github", uid="1", id_key="id")
        self.test_github()
        self.assertEqual(int(self.client.session[SESSION_KEY]), user.pk)

    def test_github_loggedin(self) -> None:
        """Adding GitHub association to existing account."""
        User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        self.client.login(username="weblate", password="x")
        user = User.objects.get(username="weblate")
        # Name should now contain username (as that is only info we have)
        self.assertEqual(user.full_name, "weblate")
        # Reset name
        user.full_name = ""
        user.save(update_fields=["full_name"])
        self.test_github(confirm="x")

    def test_github_add_other(self) -> None:
        """Adding authentication from another account."""
        User.objects.create_user("weblate", "noreply-weblate@example.org", "x")
        # Login so that verified mail objects are created
        self.client.login(username="weblate", password="x")
        # Switch to second user
        User.objects.create_user("second", "noreply-second@example.org", "x")
        # Try to add GitHub auth with other e-mail
        self.client.login(username="second", password="x")
        self.test_github(fail=True)
        # User should get a notification
        self.assertEqual(len(mail.outbox), 1)
        self.assert_notify_mailbox(mail.outbox[0])
        self.assertEqual(mail.outbox[0].to, ["noreply-weblate@example.org"])

    @responses.activate
    @social_core_override_settings(AUTHENTICATION_BACKENDS=GH_BACKENDS)
    def test_github_proof_does_not_link(self) -> None:
        """A flow started as identity proof cannot link another identity."""
        user = User.objects.create_user("weblate", "noreply-weblate@example.org")
        association = user.social_auth.create(provider="github", uid="1", id_key="id")
        self.client.force_login(
            user, backend="social_core.backends.github.GithubOAuth2"
        )
        responses.add(
            responses.POST,
            "https://github.com/login/oauth/access_token",
            json={"access_token": "123", "token_type": "bearer"},
        )
        responses.add(
            responses.GET,
            "https://api.github.com/user",
            json={"email": "", "login": "other", "id": 2, "name": "Other"},
        )
        responses.add(responses.GET, "https://api.github.com/user/emails", json=[])
        complete_url = reverse("social:complete", args=("github",))
        verify_url = reverse("first-factor-verify")
        # Direct linking is refused without recent verification
        response = self.client.post(reverse("social:begin", args=("github",)))
        self.assertTrue(response["Location"].startswith(verify_url))
        # Start two identity proofs, the first completion consumes the intent
        states = []
        for _ in range(2):
            response = self.client.post(
                verify_url, {"target": "sensitive", "association": association.pk}
            )
            query = parse_qs(urlparse(response["Location"]).query)
            states.append(query["state"][0])
        response = self.client.get(complete_url, {"state": states[0], "code": "XXX"})
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        response = self.client.get(complete_url, {"state": states[1], "code": "XXX"})
        self.assertTrue(response["Location"].startswith(verify_url))
        self.assertEqual(
            list(user.social_auth.filter(provider="github")), [association]
        )

    def test_saml_disabled(self) -> None:
        url = reverse("social:saml-metadata")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=SAML_BACKENDS,
        SOCIAL_AUTH_SAML_SP_PUBLIC_CERT=SAML_CERT,
        SOCIAL_AUTH_SAML_SP_PRIVATE_KEY=SAML_KEY,
        SOCIAL_AUTH_SAML_SP_ENTITY_ID="https://localhost/accounts/metadata/saml/",
        SOCIAL_AUTH_SAML_ORG_INFO={
            "en-US": {
                "name": "example",
                "displayname": "Example Inc.",
                "url": "http://example.com",
            }
        },
        SOCIAL_AUTH_SAML_TECHNICAL_CONTACT={
            "givenName": "Tech Gal",
            "emailAddress": "technical@example.com",
        },
        SOCIAL_AUTH_SAML_SUPPORT_CONTACT={
            "givenName": "Support Guy",
            "emailAddress": "support@example.com",
        },
    )
    def test_saml(self) -> None:
        try:
            # pylint: disable-next=unused-import
            import xmlsec  # ruff: ignore[unused-import, import-outside-top-level]
        except Exception as error:
            if "CI_SKIP_SAML" in os.environ:
                self.skipTest(f"xmlsec error: {error}")
            raise
        url = reverse("social:saml-metadata")
        response = self.client.get(url)
        self.assertContains(response, url)


class EmailLinkLifetimeTest(BaseRegistrationTest):
    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_confirmation_link_advertises_effective_lifetime(self) -> None:
        for overrides, duration in (
            ({}, "48 hours"),
            (
                {"SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD": 14 * 86400},
                "168 hours",
            ),
            (
                {"SOCIAL_AUTH_EMAIL_PARTIAL_PIPELINE_EXPIRED_THRESHOLD": 60},
                "1 minute",
            ),
            (
                {
                    "SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD": 0,
                    "SOCIAL_AUTH_PARTIAL_PIPELINE_EXPIRED_THRESHOLD": None,
                },
                None,
            ),
        ):
            with self.subTest(overrides=overrides), override_settings(**overrides):
                reset_rate_limit("registration", address="127.0.0.1")
                mail.outbox.clear()
                response = self.do_register()
                self.assertContains(response, REGISTRATION_SUCCESS)
                self.assert_registration_mailbox()
                if duration is None:
                    self.assertNotContains(response, "valid for up to")
                    self.assertNotIn("valid for up to", mail.outbox[0].body)
                else:
                    message = f"The confirmation link is valid for up to {duration}."
                    self.assertContains(response, message)
                    self.assertIn(message, mail.outbox[0].body)

    @override_settings(
        REGISTRATION_OPEN=True,
        REGISTRATION_CAPTCHA=False,
        SOCIAL_AUTH_EMAIL_PARTIAL_PIPELINE_EXPIRED_THRESHOLD=90,
    )
    def test_simulated_registration_advertises_same_lifetime(self) -> None:
        message = "The confirmation link is valid for up to 90 seconds."
        self.assertContains(self.do_register(), message)
        self.assert_registration_mailbox()
        self.assertIn(message, mail.outbox[0].body)
        partial = Partial.objects.get(backend="email")

        User.objects.create_user("existing", REGISTRATION_DATA["email"])

        response = self.do_register()

        self.assertContains(response, message)
        self.assertEqual(
            list(Partial.objects.values_list("pk", flat=True)), [partial.pk]
        )


class CookieRegistrationTest(BaseRegistrationTest):
    def test_register(self) -> None:
        self.perform_registration()

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_registration_link_without_code_binding_requires_restart(self) -> None:
        self.do_register()
        url = self.assert_registration_mailbox()
        query = parse_qs(urlparse(url).query)
        partial = cast("Partial", Partial.objects.get(token=query["partial_token"][0]))
        del partial.data["kwargs"]["email_validation_code_hash"]
        partial.save(update_fields=["data"])

        response = self.confirm_registration_url(url)

        self.assertRedirects(response, reverse("login"))
        self.assertContains(response, "confirmation link probably expired")
        code = DjangoStorage.code.get_code(query["verification_code"][0])
        self.assertIsNotNone(code)
        self.assertFalse(code.verified)
        self.assertFalse(
            User.objects.filter(username=REGISTRATION_DATA["username"]).exists()
        )

        mail.outbox.clear()
        self.do_register()
        self.assert_registration()
        self.assertTrue(
            User.objects.filter(username=REGISTRATION_DATA["username"]).exists()
        )

    @override_settings(
        REGISTRATION_OPEN=True,
        REGISTRATION_CAPTCHA=False,
        SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=60,
    )
    def test_expired_registration_code(self) -> None:
        self.do_register()
        url = self.assert_registration_mailbox()
        query = parse_qs(urlparse(url).query)
        verification_code = query["verification_code"][0]
        DjangoStorage.code.objects.filter(code=verification_code).update(
            timestamp=timezone.now() - timedelta(seconds=61)
        )
        response = self.confirm_registration_url(url)
        self.assertRedirects(response, reverse("login"))
        self.assertIn(
            "confirmation link probably expired",
            " ".join(str(message) for message in response.context["messages"]),
        )
        code = DjangoStorage.code.get_code(verification_code)
        self.assertIsNotNone(code)
        self.assertFalse(code.verified)
        self.assertFalse(
            User.objects.filter(username=REGISTRATION_DATA["username"]).exists()
        )

    @override_settings(
        REGISTRATION_CAPTCHA=False,
        SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=60,
    )
    def test_expired_password_reset_code(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "old-password")
        deadline = timezone.now()
        state = AccountActivity.objects.create(user=user, removal_at=deadline)
        self.request_password_reset(user.email, follow=True)
        url = self.assert_registration_mailbox("[Weblate] Password reset on Weblate")
        query = parse_qs(urlparse(url).query)
        verification_code = query["verification_code"][0]
        DjangoStorage.code.objects.filter(code=verification_code).update(
            timestamp=timezone.now() - timedelta(seconds=61)
        )
        response = self.confirm_registration_url(url)
        self.assertRedirects(response, reverse("login"))
        self.assertIn(
            "confirmation link probably expired",
            " ".join(str(message) for message in response.context["messages"]),
        )
        code = DjangoStorage.code.get_code(verification_code)
        self.assertIsNotNone(code)
        self.assertFalse(code.verified)
        self.assertNotIn("perform_reset", self.client.session)
        state.refresh_from_db()
        self.assertEqual(state.removal_at, deadline)
        user.refresh_from_db()
        self.assertTrue(user.check_password("old-password"))

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_confirmation_link_requires_post(self) -> None:
        """Test that verification link GET does not finish registration."""
        response = self.client.get(reverse("register"))
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Registration</li>',
            html=True,
        )
        response = self.do_register()
        self.assertContains(response, REGISTRATION_SUCCESS)
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Check your e-mail</li>',
            html=True,
        )
        url = self.assert_registration_mailbox()
        query = parse_qs(urlparse(url).query)
        partial_token = query["partial_token"][0]
        verification_code = query["verification_code"][0]

        response = self.client.get(url)

        self.assertTemplateUsed(
            response, "social_django/partial_pipeline_external_resume.html"
        )
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Confirm registration</li>',
            html=True,
        )
        self.assertContains(
            response, f'<a href="{reverse("register")}">Registration</a>', html=True
        )
        self.assertFalse(
            User.objects.filter(username=REGISTRATION_DATA["username"]).exists()
        )
        self.assertIsNotNone(DjangoStorage.partial.load(partial_token))
        self.assertIsNotNone(DjangoStorage.code.get_code(verification_code))

        context = response.context
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                context["action_url"],
                {
                    context["confirmation_parameter"]: context["confirmation_value"],
                    context["confirmation_nonce_parameter"]: context[
                        "confirmation_nonce"
                    ],
                },
                follow=True,
            )

        self.assertRedirects(response, reverse("password"))
        self.assertIsNone(DjangoStorage.partial.load(partial_token))
        self.assertIsNone(DjangoStorage.code.get_code(verification_code))
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Set password</li>',
            html=True,
        )
        self.assertContains(
            response, '<h4 class="card-title">Set password</h4>', html=True
        )
        self.assertNotContains(response, "Your e-mail address has been added.")

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_authenticated_user_cannot_confirm_anonymous_registration(self) -> None:
        """A forwarded registration link cannot attach to the signed-in user."""
        response = self.do_register()
        self.assertContains(response, REGISTRATION_SUCCESS)
        url = self.assert_registration_mailbox()
        query = parse_qs(urlparse(url).query)
        partial_token = query["partial_token"][0]
        verification_code = query["verification_code"][0]
        victim = User.objects.create_user(
            "victim", "victim@example.com", "password", full_name="Victim User"
        )
        victim_client = Client()
        victim_client.force_login(victim)

        response = victim_client.get(url)

        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertNotContains(response, "Confirm registration", status_code=302)
        self.assertIsNotNone(DjangoStorage.partial.load(partial_token))
        code = DjangoStorage.code.get_code(verification_code)
        self.assertIsNotNone(code)
        self.assertFalse(code.verified)
        self.assertFalse(
            victim.social_auth.filter(uid=REGISTRATION_DATA["email"]).exists()
        )
        self.assertFalse(
            User.objects.filter(username=REGISTRATION_DATA["username"]).exists()
        )
        victim.refresh_from_db()
        self.assertEqual(victim.full_name, "Victim User")

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_invalidated_on_password_change_case_insensitive(self) -> None:
        user = User.objects.create_user("testuser", "test@example.com", "old-password")
        social = user.social_auth.create(
            provider="email", uid=user.email, id_key="email"
        )
        VerifiedEmail.objects.create(social=social, email=user.email)

        response = self.request_password_reset("TEST@example.com")
        self.assertRedirects(response, reverse("email-sent"))
        reset_url = self.assert_registration_mailbox(
            "[Weblate] Password reset on Weblate"
        )

        authenticated_client = Client()
        self.assertTrue(
            authenticated_client.login(username=user.username, password="old-password")
        )
        response = authenticated_client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "old-password"},
        )
        self.assertRedirects(response, reverse("profile"))
        response = authenticated_client.post(
            reverse("password"),
            {
                "password": "old-password",
                "new_password1": "new-secure-password",
                "new_password2": "new-secure-password",
            },
        )
        self.assertRedirects(response, f"{reverse('profile')}#security")

        response = self.confirm_registration_url(reset_url, follow=True)

        self.assertRedirects(response, reverse("login"))
        self.assertContains(response, "confirmation link probably expired")
        self.assertNotIn("perform_reset", self.client.session)
        user.refresh_from_db()
        self.assertTrue(user.check_password("new-secure-password"))

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_double_link(self) -> None:
        """Test that verification link works just once."""
        response = self.do_register()
        # Check we did succeed
        self.assertContains(response, REGISTRATION_SUCCESS)
        url = self.assert_registration()
        query = parse_qs(urlparse(url).query)
        partial_token = query["partial_token"][0]
        verification_code = query["verification_code"][0]

        self.assertIsNone(DjangoStorage.partial.load(partial_token))
        self.assertIsNone(DjangoStorage.code.get_code(verification_code))

        # Clear cookies
        if self.clear_cookie and "sessionid" in self.client.cookies:
            del self.client.cookies["sessionid"]

        response = self.client.get(url)
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset(self) -> None:
        """Test for password reset."""
        user = User.objects.create_user("testuser", "test@example.com", "x")
        old_token = user.auth_token.key

        response = self.client.get(reverse("password_reset"))
        self.assertContains(response, "Reset my password")
        response = self.request_password_reset("test@example.com", follow=True)
        self.assertContains(response, "Password reset almost complete")

        self.assert_registration(reset=True)
        self.assertNotEqual(Token.objects.get(user=user).key, old_token)

    @override_settings(REGISTRATION_CAPTCHA=False)
    def test_reset_keeps_api_key(self) -> None:
        """Test for password reset without API key regeneration."""
        user = User.objects.create_user("testuser", "test@example.com", "x")
        old_token = user.auth_token.key

        response = self.request_password_reset("test@example.com", follow=True)
        self.assertContains(response, "Password reset almost complete")

        response = self.confirm_registration_url(
            self.assert_registration_mailbox("[Weblate] Password reset on Weblate"),
            follow=True,
        )
        self.assertRedirects(response, reverse("password_reset"))
        self.assertContains(response, "You can now set new one")
        self.assertContains(response, "Regenerate API key")

        response = self.client.post(
            reverse("password_reset"),
            {"new_password1": "2pa$$word!", "new_password2": "2pa$$word!"},
            follow=True,
        )
        self.assertContains(response, "Your password has been changed")
        self.assertEqual(Token.objects.get(user=user).key, old_token)


class NoCookieRegistrationTest(CookieRegistrationTest):
    clear_cookie = True


class NoCookieCleanupRegistrationTest(CookieRegistrationTest):
    clear_cookie = True
    social_cleanup = True


@social_core_override_settings(
    AUTHENTICATION_BACKENDS=[
        "social_core.backends.email.EmailAuth",
        "social_core.backends.username.UsernameAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    ],
    SOCIAL_AUTH_USERNAME_FORM_URL="/accounts/login/",
)
class RegistrationLimitTest(TestCase):
    """
    Registration limiting tests.

    This uses social_core.backends.username.UsernameAuth which does not validation
    at all.
    """

    EMAIL = "username@example.com"
    USERNAME = "user-name"

    def do_register(self, success: bool) -> None:
        # Check that login page contains username login
        response = self.client.get(reverse("register"))
        if success:
            self.assertContains(response, "/accounts/login/username/")
        else:
            self.assertNotContains(response, "/accounts/login/username/")

        # Begin authentication
        response = self.client.post(reverse("social:begin", args=("username",)))
        self.assertRedirects(response, settings.SOCIAL_AUTH_USERNAME_FORM_URL)

        # Complete authentication
        response = self.client.post(
            reverse("social:complete", args=("username",)),
            {"username": self.USERNAME, "email": self.EMAIL},
            follow=True,
        )
        if success:
            user = User.objects.get(username=self.USERNAME)
            self.assertTrue(user.is_active)
            self.assertEqual(user.email, self.EMAIL)
        else:
            self.assertContains(response, "New registrations are turned off.")
            self.assertFalse(User.objects.filter(username=self.USERNAME).exists())

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_open(self) -> None:
        """Registration fully open."""
        self.do_register(True)

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_closed(self) -> None:
        """Registration fully closed."""
        self.do_register(False)

    @override_settings(
        REGISTRATION_OPEN=False,
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_ALLOW_BACKENDS=["username"],
    )
    def test_open_partial(self) -> None:
        """Registration open for certain backend with auto redirect."""
        self.do_register(True)

    @override_settings(
        REGISTRATION_OPEN=False,
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_ALLOW_BACKENDS=["username", "email"],
    )
    def test_open_partial_two(self) -> None:
        """Registration open for certain backend with registration form."""
        self.do_register(True)

    @override_settings(
        REGISTRATION_OPEN=False,
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_ALLOW_BACKENDS=["email"],
    )
    def test_closed_partial(self) -> None:
        """Registration closed for certain backend with registration form."""
        self.do_register(False)

    @override_settings(
        REGISTRATION_OPEN=True,
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_ALLOW_BACKENDS=["username"],
    )
    def test_open_partial_open(self) -> None:
        """Registration open for certain backend."""
        self.do_register(True)

    @override_settings(
        REGISTRATION_OPEN=True,
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_ALLOW_BACKENDS=["email"],
    )
    def test_closed_partial_open(self) -> None:
        """Registration closed for certain backend."""
        self.do_register(False)


@enable_login_required_settings()
class RegistrationLoginRequiredTestCase(RegistrationTest):
    pass


LEGAL_PIPELINE = list(settings.SOCIAL_AUTH_PIPELINE)
if "weblate.legal.pipeline.tos_confirm" in LEGAL_PIPELINE:
    LEGAL_PIPELINE.remove("weblate.legal.pipeline.tos_confirm")
LEGAL_PIPELINE.insert(
    LEGAL_PIPELINE.index("weblate.accounts.pipeline.handle_invite") + 1,
    "weblate.legal.pipeline.tos_confirm",
)


@modify_settings(SOCIAL_AUTH_PIPELINE={"append": "weblate.legal.pipeline.tos_confirm"})
class RegistrationLegalTestCase(RegistrationLoginRequiredTestCase):
    @override_settings(
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_OPEN=False,
        SOCIAL_AUTH_PIPELINE=tuple(LEGAL_PIPELINE),
    )
    def test_invitation_grants_applied_before_tos(self) -> None:
        invited_group = Group.objects.create(name="Invited")
        call_command(
            "inviteuser",
            REGISTRATION_DATA["email"],
            team=invited_group.name,
            username=REGISTRATION_DATA["username"],
            name=REGISTRATION_DATA["fullname"],
            superuser=True,
        )
        invitation = Invitation.objects.get(
            group=invited_group, email=REGISTRATION_DATA["email"]
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(invitation.get_absolute_url(), mail.outbox[0].body)
        mail.outbox.clear()
        response = self.client.get(invitation.get_absolute_url())
        self.assertRedirects(response, reverse("register"))

        response = self.do_register()
        self.assertContains(response, REGISTRATION_SUCCESS)

        response = self.confirm_registration_url(
            self.assert_registration_mailbox(), follow=True
        )
        self.assertTrue(
            response.request["PATH_INFO"].startswith(reverse("legal:confirm"))
        )

        user = User.objects.get(username=REGISTRATION_DATA["username"])
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.groups.filter(pk=invited_group.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())
        audit = user.auditlog_set.get(activity="superuser-granted")
        self.assertEqual(audit.params["username"], invitation.author.username)


class InvitationRaceTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.author = User.objects.create_user(
            "author", "author@example.com", "x", is_superuser=True
        )
        self.invited_user = User.objects.create_user(
            "invited", "invited@example.com", "x"
        )
        self.group = Group.objects.create(name="Invited")
        self.invitation = Invitation.objects.create(
            author=self.author,
            user=self.invited_user,
            group=self.group,
            is_superuser=True,
        )
        # As loaded by a request before the competing transaction commits.
        self.stale = Invitation.objects.get(pk=self.invitation.pk)

    def post_with_stale_invitation(
        self, data: dict[str, str]
    ) -> _MonkeyPatchedWSGIResponse:
        with patch.object(InvitationView, "get_object", return_value=self.stale):
            return self.client.post(self.invitation.get_absolute_url(), data)

    def assert_not_granted(self) -> None:
        user = User.objects.get(pk=self.invited_user.pk)
        self.assertFalse(user.is_superuser)
        self.assertFalse(user.groups.filter(pk=self.group.pk).exists())

    def test_accept_request_after_removal(self) -> None:
        self.client.force_login(self.invited_user)
        self.invitation.revoke()

        response = self.post_with_stale_invitation({})

        self.assertEqual(response.status_code, 404)
        self.assert_not_granted()

    def test_pipeline_accept_after_removal(self) -> None:
        strategy = SimpleNamespace(
            request=SimpleNamespace(
                session={"invitation_link": str(self.invitation.pk)}
            )
        )

        with patch.object(
            Invitation,
            "matches_user",
            autospec=True,
            side_effect=lambda _invitation, _user: self.invitation.revoke(),
        ):
            handle_invite(
                strategy, None, self.invited_user, None, str(self.invitation.pk)
            )

        self.assertNotIn("invitation_link", strategy.request.session)
        self.assert_not_granted()

    def test_remove_request_after_accept(self) -> None:
        self.client.force_login(self.author)
        self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "x"},
        )
        self.invitation.accept(None, self.invited_user)

        response = self.post_with_stale_invitation({"action": "remove"})

        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request)],
            ["This invitation was already accepted or removed."],
        )
        self.assertTrue(User.objects.get(pk=self.invited_user.pk).is_superuser)
