# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for account removal."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast

from django.core import mail
from django.test import RequestFactory
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from weblate.accounts.models import UserSession
from weblate.accounts.utils import (
    SECOND_FACTOR_VERIFY_SECONDS,
    SESSION_SECOND_FACTOR_TIMESTAMP,
    grant_sensitive_verification,
)
from weblate.auth.models import User
from weblate.trans.models import SavedSearch
from weblate.trans.tests.test_views import RegistrationTestMixin, ViewTestCase
from weblate.trans.tests.utils import social_core_modify_settings

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

    from weblate.auth.models import AuthenticatedHttpRequest


def without_email_auth() -> social_core_modify_settings:
    return social_core_modify_settings(
        AUTHENTICATION_BACKENDS={"remove": "social_core.backends.email.EmailAuth"}
    )


class AccountRemovalTest(ViewTestCase, RegistrationTestMixin):
    def test_page(self) -> None:
        response = self.client.get(reverse("remove"))
        self.assertContains(response, "Account removal deletes all your private data.")

    def verify_removal(self, response: _MonkeyPatchedWSGIResponse) -> None:
        self.assertRedirects(response, reverse("email-sent"))

        # Get confirmation URL
        url = self.assert_registration_mailbox("[Weblate] Account removal on Weblate")
        self.assertContains(
            response, f'<a href="{reverse("remove")}">Remove account</a>', html=True
        )
        response = self.client.get(url)
        self.assertContains(
            response,
            '<li class="breadcrumb-item active" aria-current="page">Confirm account removal</li>',
            html=True,
        )
        self.assertContains(
            response, f'<a href="{reverse("remove")}">Remove account</a>', html=True
        )
        # Verify confirmation URL
        response = self.confirm_registration_url(url, follow=True)
        self.assertContains(
            response,
            "By pressing the following button, you will no longer be able to use",
        )
        # Confirm removal
        response = self.client.post(reverse("remove"), follow=True)
        self.assertContains(response, "Your account has been removed.")
        self.assertFalse(User.objects.filter(username="testuser").exists())

    def test_removal(self) -> None:
        self.assertTrue(UserSession.objects.filter(user=self.user).exists())
        personal = self.user.savedsearch_set.create(
            name="Private", description="My notes", query="state:empty"
        )
        other = User.objects.create_user("other-search-owner")
        shared = self.project.savedsearch_set.create(
            name="Private", query="state:empty"
        )
        unrelated = other.savedsearch_set.create(name="Private", query="state:empty")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("remove"), {"password": "testpassword"}, follow=True
            )
        self.verify_removal(response)
        self.assertFalse(SavedSearch.objects.filter(pk=personal.pk).exists())
        self.assertFalse(UserSession.objects.filter(user=self.user).exists())
        shared.refresh_from_db()
        unrelated.refresh_from_db()

    def test_removal_failed(self) -> None:
        search = self.user.savedsearch_set.create(name="Private", query="state:empty")
        response = self.client.post(
            reverse("remove"), {"password": "invalidpassword"}, follow=True
        )
        self.assertContains(response, "You have entered an invalid password.")
        self.assertTrue(User.objects.filter(username="testuser").exists())
        search.refresh_from_db()

    def check_passwordless_removal(self) -> None:
        # Set unusable password for test user.
        self.user.set_unusable_password()
        self.user.save()
        self.client.force_login(
            self.user, backend="social_core.backends.github.GithubOAuth2"
        )
        response = self.client.post(reverse("remove"))
        self.assertIn(reverse("first-factor-verify"), response["Location"])
        self.assertEqual(len(mail.outbox), 0)

        # Model recent verification by the linked provider.
        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/"))
        request.user = self.user
        request.session = self.client.session
        grant_sensitive_verification(request)
        request.session.save()
        response = self.client.get(reverse("remove"))
        self.assertNotContains(response, 'name="password"')
        self.assertNotContains(
            response, "Leave empty if you have not set a password yet."
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("remove"), follow=True)
        self.verify_removal(response)

    def test_removal_nopass(self) -> None:
        self.check_passwordless_removal()

    @without_email_auth()
    def test_removal_nopass_without_email_auth(self) -> None:
        self.check_passwordless_removal()

    @without_email_auth()
    def test_removal_with_password_without_email_auth(self) -> None:
        url = reverse("remove")
        self.assertContains(self.client.get(url), 'name="password"')
        for password in ("", "wrong"):
            response = self.client.post(url, {"password": password})
            self.assertContains(response, "You have entered an invalid password.")
        self.assertEqual(len(mail.outbox), 0)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"password": "testpassword"}, follow=True)
        self.verify_removal(response)

    @without_email_auth()
    def test_removal_requires_account_email(self) -> None:
        self.user.email = None
        self.user.save(update_fields=["email"])
        response = self.client.post(
            reverse("remove"), {"password": "testpassword"}, follow=True
        )
        self.assertContains(
            response,
            "An account e-mail address is required to confirm account removal.",
        )
        self.assertNotIn("account_remove", self.client.session)
        self.assertNotIn("remove_confirm", self.client.session)
        self.assertEqual(len(mail.outbox), 0)

    @without_email_auth()
    def test_removal_link_requires_same_user(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("remove"), {"password": "testpassword"})
        url = self.assert_registration_mailbox("[Weblate] Account removal on Weblate")
        other = User.objects.create_user("other-removal-user")
        self.client.force_login(other)
        self.assertRedirects(
            self.client.get(url), reverse("login"), fetch_redirect_response=False
        )
        self.assertNotIn("remove_confirm", self.client.session)

    def test_removal_without_password_requires_recent_second_factor(self) -> None:
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.client.force_login(self.user)
        TOTPDevice.objects.create(user=self.user, confirmed=True)
        session = self.client.session
        session[SESSION_SECOND_FACTOR_TIMESTAMP] = {
            "user": self.user.pk,
            "time": int(time.time()) - SECOND_FACTOR_VERIFY_SECONDS - 1,
        }
        session.save()
        url = reverse("remove")

        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            reverse("2fa-login", kwargs={"backend": "totp"}), response["Location"]
        )

        response = self.client.post(url, {"password": ""})
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            reverse("2fa-login", kwargs={"backend": "totp"}), response["Location"]
        )
        self.assertFalse(self.client.session.get("account_remove"))
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(User.objects.filter(pk=self.user.pk, is_active=True).exists())

        session = self.client.session
        session[SESSION_SECOND_FACTOR_TIMESTAMP] = {
            "user": self.user.pk,
            "time": int(time.time()),
        }
        session.save()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"password": ""}, follow=True)
        self.assertRedirects(response, reverse("email-sent"))
        confirmation_url = self.assert_registration_mailbox(
            "[Weblate] Account removal on Weblate"
        )
        response = self.confirm_registration_url(confirmation_url, follow=True)
        self.assertContains(response, "By pressing the following button")

        session = self.client.session
        session[SESSION_SECOND_FACTOR_TIMESTAMP] = {
            "user": self.user.pk,
            "time": int(time.time()) - SECOND_FACTOR_VERIFY_SECONDS - 1,
        }
        session.save()
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            reverse("2fa-login", kwargs={"backend": "totp"}), response["Location"]
        )
        self.assertTrue(User.objects.filter(pk=self.user.pk, is_active=True).exists())

        session = self.client.session
        session[SESSION_SECOND_FACTOR_TIMESTAMP] = {
            "user": self.user.pk,
            "time": int(time.time()),
        }
        session.save()
        response = self.client.post(url, follow=True)
        self.assertContains(response, "Your account has been removed.")
        self.assertFalse(User.objects.filter(pk=self.user.pk, is_active=True).exists())

    def test_removal_change(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        # We should have some change to commit
        self.assertTrue(self.component.needs_commit())
        # Remove account
        self.test_removal()
        # Changes should be committed
        self.assertFalse(self.component.needs_commit())
