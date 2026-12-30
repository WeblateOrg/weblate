# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for user handling."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib import messages
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.db.models import Q
from django.shortcuts import redirect
from django.test.utils import CaptureQueriesContext, modify_settings, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django_otp.plugins.otp_totp.models import TOTPDevice
from jsonschema import validate
from jwt.exceptions import InvalidAlgorithmError
from rest_framework.authtoken.models import Token
from social_core.exceptions import (
    AuthAssociationError,
    AuthCanceled,
    AuthConfigurationError,
    AuthCredentialError,
    AuthPolicyError,
    AuthProviderError,
    AuthResponseError,
    AuthSessionError,
    AuthUnknownError,
)
from weblate_schemas import load_schema

from weblate.accounts.captcha import solve_altcha
from weblate.accounts.forms import (
    CommitForm,
    GroupAddForm,
    ProfileForm,
    UserForm,
    UserSettingsForm,
)
from weblate.accounts.models import (
    AccountActivity,
    AuditLog,
    Profile,
    Subscription,
    VerifiedEmail,
)
from weblate.accounts.notifications import (
    NOTIFICATIONS,
    NotificationFrequency,
    NotificationScope,
)
from weblate.accounts.tests.visibility import VisibilityPermissions
from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
from weblate.accounts.views import (
    auth_token_error_message,
    handle_auth_error,
    log_handled_auth_failure,
    team_search,
)
from weblate.auth.data import SELECTION_ALL
from weblate.auth.models import Group, Invitation, Permission, Role, User, UserBlock
from weblate.billing.defines import TRIAL_PLAN_SLUG
from weblate.billing.models import Billing, Plan
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.defines import CATEGORY_DEPTH
from weblate.trans.models import (
    Category,
    Change,
    ComponentList,
    ContributorAgreement,
    Project,
    SavedSearch,
    Translation,
)
from weblate.trans.models.saved_search import MAX_SAVED_SEARCHES
from weblate.trans.tests.test_models import RepoTestCase
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.trans.tests.utils import (
    create_test_billing,
    enable_login_required_settings,
    social_core_modify_settings,
    social_core_override_settings,
)
from weblate.utils.const import SUPPORT_STATUS_CACHE_KEY
from weblate.utils.docs import get_doc_url
from weblate.utils.errors import ERROR_LOGGER
from weblate.utils.ratelimit import reset_rate_limit
from weblate.utils.state import STATE_TRANSLATED
from weblate.utils.tests import http_mock
from weblate.utils.tests.cache_clock import controlled_cache_clock
from weblate.wladmin.models import SupportStatus
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponseRedirect

CONTACT_DATA = {
    "name": "Test",
    "email": "noreply@weblate.org",
    "subject": "Message from dark side",
    "message": "Hi\n\nThis app looks really cool!",
}


class ViewTest(RepoTestCase):
    """Test for views."""

    def setUp(self) -> None:
        super().setUp()
        reset_rate_limit("login", address="127.0.0.1")
        reset_rate_limit("message", address="127.0.0.1")

    def get_user(self):
        user = User.objects.create_user(
            username="testuser", password="testpassword", full_name="Test User"
        )
        user.full_name = "First Second"
        user.email = "noreply@example.com"
        user.save()
        return user

    def confirm_sensitive_password(self) -> None:
        response = self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "testpassword"},
        )
        self.assertEqual(response.status_code, 302)

    @staticmethod
    def get_backend(name: str = "github") -> mock.Mock:
        backend = mock.Mock()
        backend.name = name
        return backend

    def assert_social_complete_result(
        self,
        error: Exception,
        *,
        expected_text: str,
        backend: str = "github",
        session_updates: dict[str, object] | None = None,
        reportable: bool,
    ) -> None:
        session = self.client.session
        if session_updates is not None:
            for key, value in session_updates.items():
                session[key] = value
            session.save()

        with (
            mock.patch("weblate.accounts.views.complete", side_effect=error),
            mock.patch("weblate.accounts.views.report_error") as mocked_report_error,
            mock.patch(
                "weblate.accounts.views.log_handled_auth_failure"
            ) as mocked_handled_error,
        ):
            response = self.client.get(
                reverse("social:complete", args=(backend,)), follow=True
            )

        self.assertRedirects(response, reverse("login"))
        self.assertContains(response, expected_text)
        if reportable:
            mocked_report_error.assert_called_once()
            mocked_handled_error.assert_not_called()
        else:
            mocked_report_error.assert_not_called()
            mocked_handled_error.assert_called_once()

    @override_settings(
        REGISTRATION_CAPTCHA=False, ADMINS=("Weblate test <noreply@weblate.org>",)
    )
    def test_contact(self) -> None:
        """Test for contact form."""
        # Topic chooser is shown by default
        response = self.client.get(reverse("contact"))
        self.assertNotContains(response, 'id="id_message"')
        self.assertContains(response, "?topic=server")

        # Form is shown after picking the server topic
        response = self.client.get(reverse("contact"), {"topic": "server"})
        self.assertContains(response, 'id="id_message"')

        # Form is also shown for known subject deep-links
        response = self.client.get(reverse("contact"), {"t": "trial"})
        self.assertContains(response, 'id="id_message"')

        # Sending message
        response = self.client.post(reverse("contact"), CONTACT_DATA)
        self.assertRedirects(response, reverse("home"))

        # Verify message
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "[Weblate] Message from dark side")
        self.assertEqual(mail.outbox[0].to, list(settings.ADMINS))

    @override_settings(
        REGISTRATION_CAPTCHA=False,
        ADMINS=("Weblate test <noreply@weblate.org>",),
        ADMINS_CONTACT=["noreply@weblate.org"],
        ZAMMAD_URL="https://support.example.com",
    )
    @http_mock.activate
    def test_contact_handles_zammad_error(self) -> None:
        submit_url = f"{settings.ZAMMAD_URL}/api/v1/form_submit"
        http_mock.register(
            "POST",
            f"{settings.ZAMMAD_URL}/api/v1/form_config",
            json={"enabled": True, "endpoint": submit_url, "token": "token"},
        )
        http_mock.register(
            "POST", submit_url, json={"errors": {"email": "Verification failed"}}
        )
        with mock.patch("weblate.utils.zammad.report_message") as report_message:
            response = self.client.post(reverse("contact"), CONTACT_DATA, follow=True)

        self.assertContains(response, "Customer care is currently unavailable.")
        self.assertNotContains(response, "Verification failed")
        report_message.assert_called_once_with(
            "Zammad ticket submission API error",
            extra_log="Zammad errors: {'email': 'Verification failed'}",
        )

    @override_settings(
        REGISTRATION_CAPTCHA=True,
        ENABLE_HTTPS=True,
        ALTCHA_COST=1,
        ALTCHA_MEMORY_COST=8,
        ALTCHA_PARALLELISM=1,
        ADMINS=("Weblate test <noreply@weblate.org>",),
        ADMINS_CONTACT=["noreply@weblate.org"],
        ZAMMAD_URL="https://support.example.com",
    )
    @http_mock.activate
    def test_contact_can_retry_zammad_email_rejection(self) -> None:
        config_url = f"{settings.ZAMMAD_URL}/api/v1/form_config"
        submit_url = f"{settings.ZAMMAD_URL}/api/v1/form_submit"
        http_mock.register(
            "POST",
            config_url,
            json={"enabled": True, "endpoint": submit_url, "token": "token"},
        )
        http_mock.register("POST", submit_url, json={"errors": {"email": "invalid"}})
        contact_url = reverse("contact")
        response = self.client.get(contact_url, {"topic": "server"}, secure=True)
        form = response.context["form"]
        original_challenge = form.challenge
        data = {
            **CONTACT_DATA,
            "captcha": form.mathcaptcha.result,
            "altcha": solve_altcha(original_challenge),
        }

        with (
            mock.patch("weblate.utils.zammad.report_message") as report_message,
            mock.patch("weblate.utils.zammad.report_error") as report_error,
        ):
            response = self.client.post(contact_url, data, secure=True)

        self.assertContains(response, "Customer care rejected this e-mail address.")
        form = response.context["form"]
        self.assertEqual(list(form.errors), ["email"])
        for field, value in CONTACT_DATA.items():
            self.assertEqual(form[field].value(), value)
        self.assertIsNone(form["captcha"].value())
        self.assertNotEqual(form.challenge.signature, original_challenge.signature)
        report_message.assert_not_called()
        report_error.assert_not_called()
        http_mock.assert_call_count(submit_url, 1)

        http_mock.replace(
            "POST", submit_url, json={"ticket": {"id": 123, "number": 4123}}
        )
        data.update(
            email="corrected@example.com",
            captcha=form.mathcaptcha.result,
            altcha=solve_altcha(form.challenge),
        )
        response = self.client.post(contact_url, data, secure=True)
        self.assertRedirects(response, reverse("home"))
        http_mock.assert_call_count(submit_url, 2)

    @override_settings(
        REGISTRATION_CAPTCHA=False, ADMINS_CONTACT=["noreply@example.com"]
    )
    def test_contact_separate(self) -> None:
        """Test for contact form."""
        # Sending message
        response = self.client.post(reverse("contact"), CONTACT_DATA)
        self.assertRedirects(response, reverse("home"))

        # Verify message
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "[Weblate] Message from dark side")
        self.assertEqual(mail.outbox[0].to, ["noreply@example.com"])

    @override_settings(
        REGISTRATION_CAPTCHA=False,
        ADMINS_CONTACT=["noreply@weblate.org"],
        ZAMMAD_URL="https://support.example.com",
    )
    def test_contact_invalid(self) -> None:
        """Test for contact form."""
        # Sending message
        data = CONTACT_DATA.copy()
        data["email"] = "rejected&mail@example.com"
        with mock.patch("weblate.accounts.views.submit_zammad_ticket") as submit:
            response = self.client.post(reverse("contact"), data)
        submit.assert_not_called()
        self.assertContains(response, "Enter a valid e-mail address.")

    @override_settings(RATELIMIT_MESSAGE_ATTEMPTS=0)
    def test_contact_rate(self) -> None:
        """Test for contact form rate limiting."""
        response = self.client.post(reverse("contact"), CONTACT_DATA)
        self.assertContains(response, "Too many messages sent, please try again later.")

    @override_settings(
        RATELIMIT_MESSAGE_ATTEMPTS=1, RATELIMIT_WINDOW=1, RATELIMIT_LOCKOUT=1
    )
    def test_contact_rate_window(self) -> None:
        """Test for contact form rate limiting."""
        message = "Too many messages sent, please try again later."
        with controlled_cache_clock() as advance:
            response = self.client.post(reverse("contact"), CONTACT_DATA)
            self.assertNotContains(response, message)
            response = self.client.post(reverse("contact"), CONTACT_DATA)
            self.assertContains(response, message)
            advance(1)
            response = self.client.post(reverse("contact"), CONTACT_DATA)
            self.assertNotContains(response, message)

    @override_settings(CONTACT_FORM="disabled")
    def test_contact_disabled(self) -> None:
        """Test for disabled contact form."""
        # Test GET request
        response = self.client.get(reverse("contact"))
        self.assertEqual(response.status_code, 404)

        # Test POST request
        response = self.client.post(reverse("contact"), CONTACT_DATA)
        self.assertEqual(response.status_code, 404)

    @override_settings(OFFER_HOSTING=False)
    def test_hosting_disabled(self) -> None:
        """Test for hosting form with disabled hosting."""
        self.get_user()
        self.client.login(username="testuser", password="testpassword")
        response = self.client.get(reverse("hosting"))
        self.assertRedirects(response, reverse("home"))

    @override_settings(OFFER_HOSTING=True)
    def test_libre(self) -> None:
        """Test for hosting form with enabled hosting."""
        user = self.get_user()
        self.client.login(username="testuser", password="testpassword")

        Plan.objects.create(price=0, slug="libre", name="Libre")
        self.client.login(username="testuser", password="testpassword")
        response = self.client.get(reverse("hosting"))
        self.assertContains(response, "trial")

        # Creating a trial
        response = self.client.post(reverse("trial"), {"plan": "libre"}, follow=True)
        self.assertContains(response, "Create project")
        billing = Billing.objects.get(workspace__defined_groups__memberships__user=user)
        self.assertEqual(billing.plan.slug, "libre")

    @override_settings(OFFER_HOSTING=False)
    def test_trial_disabled(self) -> None:
        """Test for trial form with disabled hosting."""
        self.get_user()
        self.client.login(username="testuser", password="testpassword")
        response = self.client.get(reverse("trial"))
        self.assertRedirects(response, reverse("home"))

    @override_settings(OFFER_HOSTING=True)
    @modify_settings(INSTALLED_APPS={"append": "weblate.billing"})
    def test_trial(self) -> None:
        """Test for trial form with disabled hosting."""
        Plan.objects.create(price=1, slug=TRIAL_PLAN_SLUG)
        user = self.get_user()
        self.client.login(username="testuser", password="testpassword")
        response = self.client.get(reverse("trial"))
        self.assertContains(response, "640k")
        response = self.client.post(reverse("trial"), follow=True)
        self.assertContains(response, "Create project")
        billing = Billing.objects.get(workspace__defined_groups__memberships__user=user)
        self.assertTrue(billing.is_trial)
        self.assertEqual(billing.plan.slug, TRIAL_PLAN_SLUG)

        # Repeated attempt should fail
        response = self.client.get(reverse("trial"), follow=True)
        contact = f"{reverse('contact')}?t=trial"
        self.assertRedirects(response, contact)
        link = f'<a href="{reverse("hosting")}">Ask for Libre hosting</a>'
        self.assertContains(response, link, html=True)
        self.assertContains(response, f'action="{contact}"')

        response = self.client.post(contact, {})
        self.assertTrue(response.context["form"].errors)
        self.assertContains(response, link, html=True)
        self.assertContains(response, f'action="{contact}"')

    @override_settings(OFFER_HOSTING=True)
    @modify_settings(INSTALLED_APPS={"append": "weblate.billing"})
    def test_trial_plan_validation(self) -> None:
        Plan.objects.create(name="Trial", price=1, slug=TRIAL_PLAN_SLUG)
        Plan.objects.create(name="Larger", price=2, slug="10M")
        user = self.get_user()
        self.client.login(username=user.username, password="testpassword")
        billing_count = Billing.objects.count()
        workspace_count = Workspace.objects.count()

        for plan in ("10M", "missing"):
            with self.subTest(plan=plan):
                reset_rate_limit("trial", user=user)
                response = self.client.post(reverse("trial"), {"plan": plan})
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, "Invalid trial plan.", status_code=400)
                self.assertEqual(Billing.objects.count(), billing_count)
                self.assertEqual(Workspace.objects.count(), workspace_count)
                self.assertFalse(user.auditlog_set.filter(activity="trial").exists())

        reset_rate_limit("trial", user=user)
        response = self.client.post(reverse("trial"), {"plan": TRIAL_PLAN_SLUG})
        self.assertEqual(response.status_code, 302)
        billing = Billing.objects.get(workspace__defined_groups__memberships__user=user)
        self.assertEqual(billing.plan.slug, TRIAL_PLAN_SLUG)

    def test_contact_subject(self) -> None:
        for topic, subject in (
            ("reg", "Registration problems"),
            ("ssh", "SSH host key verification"),
        ):
            with self.subTest(topic=topic):
                response = self.client.get(reverse("contact"), {"t": topic})
                self.assertContains(response, f'value="{subject}"')

    def test_contact_user(self) -> None:
        user = self.get_user()
        # Login
        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(reverse("contact"), {"topic": "server"})
        self.assertContains(response, 'value="First Second"')
        self.assertContains(response, user.email)

    def test_profile_visibility_policy(self) -> None:
        viewer = self.get_user()
        target = User.objects.create_user(
            "visible-contributor", "visible@example.org", "x"
        )
        target.profile.website = "https://example.org/"
        target.profile.contact = "https://example.org/contact/"
        target.profile.save()
        urls = [
            reverse(name, kwargs={"user": target.username})
            for name in (
                "user_page",
                "user_contributions",
                "user_suggestions",
                "user_contact",
            )
        ] + [
            reverse(
                "user_profile_link", kwargs={"user": target.username, "link": "website"}
            ),
            reverse("user_avatar", kwargs={"user": target.username, "size": 32}),
        ]
        for mode in ("authenticated", "admins"):
            with (
                self.subTest(mode=mode),
                VisibilityPermissions(profile=mode),
            ):
                self.client.logout()
                for url in urls:
                    with self.subTest(url=url):
                        response = self.client.get(url)
                        self.assertEqual(response.status_code, 404)
                        self.assertIn("no-store", response["Cache-Control"])
                self.client.force_login(viewer)
                with mock.patch(
                    "weblate.accounts.views.get_avatar_image", return_value=b"avatar"
                ):
                    for url in urls:
                        with self.subTest(url=url):
                            response = self.client.get(url)
                            self.assertEqual(
                                response.status_code, 404 if mode == "admins" else 200
                            )
                            if response.status_code == 200:
                                self.assertIn("private", response["Cache-Control"])
                                self.assertIn("no-store", response["Cache-Control"])
                own_profile = self.client.get(viewer.get_absolute_url())
                self.assertEqual(own_profile.status_code, 200)
                viewer.is_superuser = True
                viewer.save()
                with mock.patch(
                    "weblate.accounts.views.get_avatar_image", return_value=b"avatar"
                ):
                    for url in urls:
                        self.assertEqual(self.client.get(url).status_code, 200)
                viewer.is_superuser = False
                viewer.save()

    @VisibilityPermissions(profile="admins")
    def test_restricted_notification_diagnostics(self) -> None:
        viewer = self.get_user()
        target = User.objects.create_user(
            "restricted-diagnostics", "diagnostics@example.org", "x"
        )
        self.client.force_login(viewer)
        for username in (target.username, "missing-user"):
            response = self.client.get(
                reverse("user_notifications", kwargs={"user": username})
            )
            self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("user_notifications", kwargs={"user": viewer.username})
            ).status_code,
            200,
        )

    def test_directory_visibility_policy(self) -> None:
        viewer = self.get_user()
        self.client.force_login(viewer)
        url = reverse("user_list")
        for mode in ("scoped", "disabled"):
            with (
                self.subTest(mode=mode),
                VisibilityPermissions(directory=mode),
            ):
                for query in (
                    "",
                    viewer.username,
                    "language:cs",
                    "NOT contributes:test",
                    "contributes:test OR test",
                    "(",
                ):
                    self.assertEqual(
                        self.client.get(url, {"q": query}).status_code, 404
                    )
                response = self.client.get(url, {"q": "contributes:test"})
                self.assertEqual(response.status_code, 200 if mode == "scoped" else 404)
                own_profile = self.client.get(viewer.get_absolute_url())
                self.assertContains(own_profile, "<span>Users</span>", html=True)
                self.assertNotContains(own_profile, f'href="{url}"')
                viewer.is_superuser = True
                viewer.save()
                self.assertEqual(self.client.get(url).status_code, 200)
                viewer.is_superuser = False
                viewer.save()

    def test_user_list(self) -> None:
        """Test user pages."""
        user = self.get_user()
        response = self.client.get(reverse("user_list"), {"q": user.username})
        self.assertEqual(response.status_code, 302)
        self.client.login(username=user.username, password="testpassword")
        user_url = user.get_absolute_url()
        response = self.client.get(reverse("user_list"), {"q": user.username})
        self.assertContains(response, user_url)
        response = self.client.get(reverse("user_list"), {"q": user.full_name})
        self.assertContains(response, user_url)
        response = self.client.get(reverse("user_list"), {"sort_by": "invalid"})
        self.assertContains(response, user_url)

    def test_user_list_bot_visibility(self) -> None:
        """User listing hides bots unless the caller can view users globally."""
        user = self.get_user()
        bot = User.objects.create(
            username="bot-confidential-project-ui-token",
            full_name="Confidential UI token",
            is_bot=True,
        )
        self.client.login(username=user.username, password="testpassword")

        response = self.client.get(reverse("user_list"))
        self.assertNotContains(response, bot.get_absolute_url())
        response = self.client.get(reverse("user_list"), {"q": bot.username})
        self.assertNotContains(response, bot.get_absolute_url())

        permission = Permission.objects.get(codename="user.view")
        role = Role.objects.create(name="View bot users")
        role.permissions.add(permission)
        group = Group.objects.create(name="View bot users")
        group.roles.add(role)
        user.groups.add(group)
        user.clear_permissions_cache()

        response = self.client.get(reverse("user_list"))
        self.assertContains(response, bot.get_absolute_url())
        response = self.client.get(reverse("user_list"), {"q": bot.username})
        self.assertContains(response, bot.get_absolute_url())

    def test_user(self) -> None:
        """Test user pages."""
        # Setup user
        user = self.get_user()

        # Login as user
        self.client.login(username=user.username, password="testpassword")

        # Get public profile
        response = self.client.get(user.get_absolute_url())
        self.assertContains(response, "table-activity")

    @modify_settings(INSTALLED_APPS={"remove": "weblate.billing"})
    def test_user_without_billing(self) -> None:
        """Test user pages without billing."""
        user = self.get_user()

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(user.get_absolute_url())

        self.assertContains(response, "table-activity")
        self.assertEqual(response.context["page_user_billings"], [])

    def test_user_billing_tab(self) -> None:
        """Test billing tab on user pages."""
        user = self.get_user()
        user.is_superuser = True
        user.save()
        billing = create_test_billing(user, invoice=False)

        self.client.login(username=user.username, password="testpassword")
        response = self.client.get(user.get_absolute_url())

        self.assertEqual(response.context["page_user_billings"], [billing])
        self.assertContains(response, 'data-bs-target="#billing"')

    def test_protected_bot_user_page_is_read_only(self) -> None:
        """Test protected bot user pages do not expose mutation controls."""
        admin = self.get_user()
        admin.is_superuser = True
        admin.save(update_fields=["is_superuser"])
        protected_bot = User.objects.create(
            username="addon:test",
            full_name="Addon Bot",
            email="addon-test@example.org",
            is_bot=True,
            is_active=False,
        )

        self.client.login(username=admin.username, password="testpassword")
        response = self.client.get(protected_bot.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_edit_page_user"])
        self.assertContains(response, 'data-bs-target="#audit"')
        self.assertNotContains(response, 'data-bs-target="#edit"')
        self.assertNotContains(response, 'name="disable_password"')
        self.assertNotContains(response, "Add user to a team")

        response = self.client.post(
            protected_bot.get_absolute_url(),
            {
                "username": protected_bot.username,
                "full_name": "Renamed Bot",
                "email": protected_bot.email,
                "is_active": "on",
            },
        )

        self.assertEqual(response.status_code, 403)
        protected_bot.refresh_from_db()
        self.assertEqual(protected_bot.full_name, "Addon Bot")

    def test_anonymous_user_page_is_read_only(self) -> None:
        """Test anonymous user page does not allow direct mutations."""
        admin = self.get_user()
        admin.is_superuser = True
        admin.save(update_fields=["is_superuser"])
        anonymous = User.objects.get(username=settings.ANONYMOUS_USER_NAME)

        self.client.login(username=admin.username, password="testpassword")
        response = self.client.get(anonymous.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_edit_page_user"])
        self.assertNotContains(response, 'data-bs-target="#edit"')

        response = self.client.post(
            anonymous.get_absolute_url(),
            {
                "username": anonymous.username,
                "full_name": "Renamed Anonymous",
                "email": anonymous.email,
                "is_active": "on",
            },
        )

        self.assertEqual(response.status_code, 403)
        anonymous.refresh_from_db()
        self.assertEqual(anonymous.full_name, "Anonymous")

    def test_suggestions(self) -> None:
        """Test user pages."""
        # Setup user
        user = self.get_user()

        # Get public profile
        response = self.client.get(
            reverse("user_suggestions", kwargs={"user": user.username})
        )
        self.assertContains(response, "Suggestions")

        response = self.client.get(reverse("user_suggestions", kwargs={"user": "-"}))
        self.assertContains(response, "Suggestions")

    def test_contributions(self) -> None:
        """Test user pages."""
        # Setup user
        user = self.get_user()

        # Get public profile
        response = self.client.get(
            reverse("user_contributions", kwargs={"user": user.username})
        )
        self.assertContains(response, "Translates")

    def test_login(self) -> None:
        user = self.get_user()

        # Login
        response = self.client.post(
            reverse("login"), {"username": user.username, "password": "testpassword"}
        )
        self.assertRedirects(response, reverse("home"))

        # Login redirect
        response = self.client.get(reverse("login"))
        self.assertRedirects(response, reverse("profile"))

        # Logout with GET should fail
        response = self.client.get(reverse("logout"))
        self.assertEqual(response.status_code, 405)

        # Logout
        response = self.client.post(reverse("logout"))
        self.assertContains(response, "Thank you for using Weblate")

        response = self.client.get(reverse("profile"))
        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('profile')}",
            fetch_redirect_response=False,
        )

    def test_login_support_badge(self) -> None:
        cases = (
            ("community", True, "dedicated.example", "Expired"),
            ("community", True, "self-hosted.example", "Expired"),
            ("hosted", True, "dedicated.example", "Dedicated"),
            ("hosted", True, "hosted.weblate.org", "Cloud"),
            ("community", False, "self-hosted.example", "Self-hosted"),
        )
        for name, has_subscription, domain, badge in cases:
            with (
                self.subTest(badge=badge, domain=domain),
                override_settings(SITE_DOMAIN=domain),
            ):
                SupportStatus.objects.filter(enabled=True).update(enabled=False)
                SupportStatus.objects.create(
                    name=name,
                    secret="test-secret",
                    expiry=timezone.now(),
                    has_subscription=has_subscription,
                )
                cache.delete(SUPPORT_STATUS_CACHE_KEY)

                response = self.client.get(reverse("login"))

                self.assertContains(response, f">{badge}</span>")
                if badge == "Expired":
                    self.assertNotContains(response, ">Self-hosted</span>")

    def test_login_next_redirect(self) -> None:
        user = self.get_user()

        response = self.client.post(
            reverse("login"),
            {
                "username": user.username,
                "password": "testpassword",
                "next": f"{reverse('profile')}#account",
            },
        )

        self.assertRedirects(response, f"{reverse('profile')}#account")

    def test_login_rejects_unsafe_next(self) -> None:
        user = self.get_user()

        for next_url in ("https://evil.example/", "////evil.example"):
            with self.subTest(next_url=next_url):
                self.client.logout()
                response = self.client.post(
                    reverse("login"),
                    {
                        "username": user.username,
                        "password": "testpassword",
                        "next": next_url,
                    },
                )

                self.assertRedirects(response, reverse("home"))

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "social_core.backends.github.GithubOAuth2",
            "weblate.accounts.auth.WeblateUserBackend",
        )
    )
    def test_login_redirect(self) -> None:
        response = self.client.get(reverse("login"))
        self.assertContains(response, "Redirecting you to the authentication provider.")

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "social_core.backends.github.GithubOAuth2",
            "weblate.accounts.auth.WeblateUserBackend",
        )
    )
    def test_single_provider_callback_error(self) -> None:
        for error, text in (
            (
                AuthProviderError(self.get_backend(), status_code=401),
                "Authentication could not be completed. Please contact the administrator.",
            ),
            (
                AuthCanceled(self.get_backend(), code="authorization_declined"),
                "Authentication cancelled.",
            ),
            (
                AuthAssociationError(self.get_backend(), code="email_in_use"),
                "Could not complete registration.",
            ),
        ):
            with (
                self.subTest(error=error),
                mock.patch("weblate.accounts.views.complete", side_effect=error),
                mock.patch("weblate.accounts.views.report_error"),
            ):
                response = self.client.get(
                    reverse("social:complete", args=("github",)), follow=True
                )
                self.assertEqual(response.redirect_chain, [(reverse("login"), 302)])
                self.assertContains(response, text)
                self.assertTemplateUsed(response, "accounts/login.html")
                self.assertContains(
                    response, f'data-href="{reverse("social:begin", args=("github",))}"'
                )
                self.assertNotContains(response, "link-auto")
                self.assertTemplateUsed(
                    self.client.get(reverse("login")), "accounts/redirect.html"
                )

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "social_core.backends.github.GithubOAuth2",
            "weblate.accounts.auth.WeblateUserBackend",
        )
    )
    def test_single_provider_begin_error(self) -> None:
        error = AuthConfigurationError(self.get_backend(), code="missing_setting")
        with (
            mock.patch("weblate.accounts.views.do_auth", side_effect=error),
            mock.patch("weblate.accounts.views.report_error"),
        ):
            response = self.client.post(
                reverse("social:begin", args=("github",)), follow=True
            )
        self.assertContains(
            response,
            "Authentication needs an administrator to check its configuration.",
        )
        self.assertTemplateUsed(response, "accounts/login.html")
        self.assertNotContains(response, "link-auto")

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "social_core.backends.github.GithubOAuth2",
            "weblate.accounts.auth.WeblateUserBackend",
        )
    )
    def test_single_provider_informational_message(self) -> None:
        def complete_with_message(
            request: HttpRequest, backend: str
        ) -> HttpResponseRedirect:
            messages.info(request, "Informational login message")
            return redirect("login")

        with mock.patch(
            "weblate.accounts.views.complete", side_effect=complete_with_message
        ):
            response = self.client.get(
                reverse("social:complete", args=("github",)), follow=True
            )
        self.assertContains(response, "Informational login message")
        self.assertTemplateUsed(response, "accounts/redirect.html")

    def test_login_email(self) -> None:
        user = self.get_user()

        # Login
        response = self.client.post(
            reverse("login"), {"username": user.email, "password": "testpassword"}
        )
        self.assertRedirects(response, reverse("home"))

    def test_login_anonymous(self) -> None:
        # Login
        response = self.client.post(
            reverse("login"),
            {"username": settings.ANONYMOUS_USER_NAME, "password": "testpassword"},
        )
        self.assertContains(
            response, "This username/password combination was not found."
        )

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "django.contrib.auth.backends.ModelBackend",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        REGISTRATION_OPEN=False,
        PASSWORD_RESET_URL="https://id.example.net/password-reset",
    )
    def test_login_password_reset_url(self) -> None:
        response = self.client.get(reverse("login"))
        self.assertContains(response, 'href="https://id.example.net/password-reset"')

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "django.contrib.auth.backends.ModelBackend",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        REGISTRATION_OPEN=False,
        PASSWORD_RESET_URL=None,
    )
    def test_login_without_configured_password_reset_url(self) -> None:
        response = self.client.get(reverse("login"))
        self.assertNotContains(response, reverse("password_reset"))

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=(
            "social_core.backends.email.EmailAuth",
            "weblate.accounts.auth.WeblateUserBackend",
        ),
        REGISTRATION_OPEN=False,
        PASSWORD_RESET_URL=None,
    )
    def test_login_uses_internal_password_reset_url(self) -> None:
        response = self.client.get(reverse("login"))
        self.assertContains(response, f'href="{reverse("password_reset")}"')

    def test_social_complete_logs_missing_provider_email(self) -> None:
        self.assert_social_complete_result(
            AuthResponseError(
                self.get_backend(), code="profile_email_missing", stage="pipeline"
            ),
            expected_text=(
                "Got no e-mail address from third party authentication service."
            ),
            reportable=False,
        )

    def test_social_complete_logs_disabled_registration(self) -> None:
        self.assert_social_complete_result(
            AuthPolicyError(
                self.get_backend(),
                code="weblate.registration_disabled",
                stage="pipeline",
            ),
            expected_text="New registrations are turned off.",
            reportable=False,
        )

    def test_social_complete_logs_invalid_email_for_reset(self) -> None:
        self.assert_social_complete_result(
            AuthCredentialError(
                self.get_backend("email"),
                code="email_verification_rejected",
                stage="callback",
            ),
            expected_text=(
                "Try resetting your password again to verify your identity, "
                "the confirmation link probably expired."
            ),
            backend="email",
            session_updates={"password_reset": True},
            reportable=False,
        )

    def test_social_complete_logs_missing_state(self) -> None:
        self.assert_social_complete_result(
            AuthSessionError(
                self.get_backend(), code="session_context_missing", stage="callback"
            ),
            expected_text="Could not authenticate due to invalid session state.",
            reportable=False,
        )

    def test_social_complete_logs_rejected_provider_code(self) -> None:
        self.assert_social_complete_result(
            AuthCredentialError(
                self.get_backend(),
                code="authorization_code_rejected",
                stage="token_exchange",
            ),
            expected_text="The authorization code was rejected. Please try signing in again.",
            reportable=False,
        )

    def test_social_complete_reports_credential_error(self) -> None:
        self.assert_social_complete_result(
            AuthCredentialError(self.get_backend()),
            expected_text="Please authenticate with the provider again.",
            reportable=True,
        )

    def test_social_complete_logs_oidc_signature_error(self) -> None:
        path = reverse("social:complete", args=("oidc",))
        for cause in (None, InvalidAlgorithmError("private-jwt-error")):
            with self.subTest(has_cause=cause is not None):
                error = AuthResponseError(
                    self.get_backend("oidc"),
                    "private-provider-detail",
                    code="invalid_signature",
                    stage="token_validation",
                    claim="private-claim",
                    parameter="private-parameter",
                    context={"reason": "private-reason"},
                )
                error.__cause__ = cause
                with (
                    mock.patch("weblate.accounts.views.complete", side_effect=error),
                    self.assertLogs(ERROR_LOGGER, level="WARNING") as logged,
                ):
                    response = self.client.get(
                        path, {"code": "private-authorization-code"}, follow=True
                    )

                self.assertRedirects(response, reverse("login"))
                self.assertContains(
                    response,
                    "Authentication could not be completed. Please contact the administrator.",
                )
                details = (
                    f"backend=oidc, action=activation, path={path}, "
                    "code=invalid_signature, source=provider_response, stage=token_validation"
                )
                if cause is not None:
                    details += ", cause=InvalidAlgorithmError"
                self.assertIn(
                    f"Could not authenticate: AuthResponseError: {details}",
                    [record.getMessage() for record in logged.records],
                )
                for private_value in (
                    "private-jwt-error",
                    "private-provider-detail",
                    "private-authorization-code",
                    "private-claim",
                    "private-parameter",
                    "private-reason",
                ):
                    self.assertNotIn(private_value, "\n".join(logged.output))
                    self.assertNotContains(response, private_value)

    def test_auth_token_error_guidance(self) -> None:
        for code, text in (
            (
                "nonce_mismatch",
                "The authentication response could not be verified. Please try signing in again.",
            ),
            (
                "response_expired",
                "The authentication response has expired. Please try signing in again.",
            ),
            (
                "reauthentication_required",
                "Please authenticate with the provider again.",
            ),
        ):
            for detail in (
                "original provider description",
                "Signature has expired access_denied",
                ValueError("other wording"),
            ):
                with self.subTest(code=code, detail=detail):
                    error = AuthResponseError(self.get_backend(), detail, code=code)
                    self.assertEqual(auth_token_error_message(error), text)

    def test_social_complete_does_not_classify_diagnostic_text(self) -> None:
        self.assert_social_complete_result(
            AuthUnknownError(
                self.get_backend(), "bad_verification_code incorrect or expired"
            ),
            expected_text="Authentication could not be completed. Please contact the administrator.",
            reportable=True,
        )

    def test_social_begin_uses_same_error_policy(self) -> None:
        error = AuthConfigurationError(self.get_backend(), code="missing_setting")
        with (
            mock.patch("weblate.accounts.views.do_auth", side_effect=error),
            mock.patch("weblate.accounts.views.report_error") as report,
        ):
            response = self.client.post(
                reverse("social:begin", args=("github",)), follow=True
            )
        self.assertContains(
            response,
            "Authentication needs an administrator to check its configuration.",
        )
        report.assert_called_once()

    def test_social_complete_token_error_preserves_session(self) -> None:
        user = self.get_user()
        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated):
                if authenticated:
                    self.client.force_login(user)
                session = self.client.session
                session["token_error_test"] = "preserved"
                session.save()
                error = AuthResponseError(
                    self.get_backend(),
                    "Incorrect id_token: nonce",
                    code="nonce_mismatch",
                    stage="token_validation",
                )
                with (
                    mock.patch("weblate.accounts.views.complete", side_effect=error),
                    mock.patch("weblate.accounts.views.report_error") as report,
                    mock.patch(
                        "weblate.accounts.views.log_handled_auth_failure"
                    ) as handled,
                ):
                    response = self.client.get(
                        reverse("social:complete", args=("github",))
                    )
                self.assertRedirects(
                    response, reverse("login"), fetch_redirect_response=False
                )
                self.assertEqual(
                    [str(message) for message in get_messages(response.wsgi_request)],
                    [auth_token_error_message(error)],
                )
                report.assert_called_once_with(
                    "Could not authenticate",
                    extra_log=(
                        "backend=github, action=activation, path=/accounts/complete/github/, "
                        "code=nonce_mismatch, source=provider_response, stage=token_validation"
                    ),
                )
                handled.assert_not_called()
                self.assertEqual(self.client.session["token_error_test"], "preserved")
                if authenticated:
                    self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
                    self.assertRedirects(
                        self.client.get(reverse("login")), reverse("profile")
                    )
                else:
                    self.assertNotIn("_auth_user_id", self.client.session)
                    self.assertEqual(self.client.get(reverse("login")).status_code, 200)

    def test_social_complete_logs_auth_policy_rejection(self) -> None:
        self.assert_social_complete_result(
            AuthPolicyError(
                self.get_backend(), code="authentication_disallowed", stage="callback"
            ),
            expected_text="The server does not allow authentication.",
            reportable=False,
        )

    def test_social_complete_preserves_registration_guidance(self) -> None:
        error = AuthAssociationError(self.get_backend(), code="email_in_use")
        with mock.patch("weblate.accounts.views.complete", side_effect=error):
            response = self.client.get(
                reverse("social:complete", args=("github",)), follow=True
            )
        self.assertContains(response, "Could not complete registration.")
        self.assertContains(
            response, "Please check if you have already registered an account."
        )
        self.assertContains(
            response,
            "You can also request a new password, if you have lost your credentials.",
        )

    def test_social_complete_reports_provider_http_error(self) -> None:
        error = AuthProviderError(
            self.get_backend(), stage="token_exchange", status_code=401
        )
        with (
            mock.patch("weblate.accounts.views.complete", side_effect=error),
            self.assertLogs(ERROR_LOGGER, level="WARNING") as logged,
        ):
            response = self.client.get(
                reverse("social:complete", args=("github",)), follow=True
            )
        self.assertRedirects(response, reverse("login"))
        self.assertContains(
            response,
            "Authentication could not be completed. Please contact the administrator.",
        )
        self.assertIn("stage=token_exchange, status_code=401", "\n".join(logged.output))

    def test_social_complete_reports_transient_provider_errors(self) -> None:
        for code in ("connection_failed", "timeout", "rate_limited", "unavailable"):
            with self.subTest(code=code):
                self.assert_social_complete_result(
                    AuthProviderError(self.get_backend(), code=code),
                    expected_text="The authentication provider is temporarily unavailable. Please try again later.",
                    reportable=True,
                )

    def test_social_complete_logs_auth_canceled(self) -> None:
        self.assert_social_complete_result(
            AuthCanceled(
                self.get_backend(),
                "access_denied",
                code="authorization_declined",
                stage="callback",
            ),
            expected_text="Authentication cancelled.",
            reportable=False,
        )

    def test_log_handled_auth_failure_uses_structured_reason(self) -> None:
        request = self.client.get(reverse("login")).wsgi_request
        request.session["password_reset"] = True
        with mock.patch("weblate.accounts.views.log_handled_exception") as logged:
            log_handled_auth_failure(
                request,
                "github",
                AuthCredentialError(
                    self.get_backend(),
                    "private description",
                    code="authorization_code_rejected",
                    stage="token_exchange",
                    parameter="code",
                    status_code=400,
                ),
            )
        logged.assert_called_once_with(
            "Handled auth failure",
            extra_log=(
                "backend=github, action=reset, path=/accounts/login/, "
                "code=authorization_code_rejected, source=provider_response, "
                "stage=token_exchange, parameter=code, status_code=400"
            ),
        )

    def test_auth_failure_logs_only_recognized_context(self) -> None:
        request = self.client.get(reverse("login")).wsgi_request
        error = AuthResponseError(
            self.get_backend("oidc"),
            code="invalid_claim",
            stage="user_info",
            claim="sub",
            context={"reason": "userinfo_subject_mismatch", "uid": "private-uid"},
        )
        with mock.patch("weblate.accounts.views.report_error") as report:
            handle_auth_error(request, "oidc", error)
        report.assert_called_once_with(
            "Could not authenticate",
            extra_log=(
                "backend=oidc, action=activation, path=/accounts/login/, "
                "code=invalid_claim, source=provider_response, stage=user_info, "
                "claim=sub, reason=userinfo_subject_mismatch"
            ),
        )

    @override_settings(RATELIMIT_ATTEMPTS=20, AUTH_LOCK_ATTEMPTS=5)
    def test_login_ratelimit(self, login: bool = False) -> None:
        if login:
            self.test_login()
            user = User.objects.get(username="testuser")
        else:
            user = self.get_user()
        old_token = user.auth_token.key

        # Use auth attempts
        for _unused in range(5):
            response = self.client.post(
                reverse("login"), {"username": "testuser", "password": "invalid"}
            )
            self.assertContains(response, "Please try again.")

        # Try login with valid password
        response = self.client.post(
            reverse("login"), {"username": "testuser", "password": "testpassword"}
        )
        self.assertContains(response, "Please try again.")
        self.assertEqual(Token.objects.get(user=user).key, old_token)

    @override_settings(RATELIMIT_ATTEMPTS=10, AUTH_LOCK_ATTEMPTS=5)
    def test_login_ratelimit_login(self) -> None:
        self.test_login_ratelimit(True)

    @override_settings(RATELIMIT_ATTEMPTS=5, AUTH_LOCK_ATTEMPTS=10)
    def test_admin_login_ratelimit_signed_in(self) -> None:
        user = self.get_user()
        for username in ("ownuser", "otheruser"):
            User.objects.create_user(username=username, password="ownpassword")
        admin_url = reverse("admin:login")
        data = {"username": "testuser", "password": "invalid"}
        for _index in range(4):
            response = self.client.post(admin_url, data)
            self.assertContains(response, "Please enter the correct username")

        self.assertTrue(self.client.login(username="ownuser", password="ownpassword"))
        response = self.client.post(admin_url, data)
        self.assertContains(response, "Please enter the correct username")
        audit = AuditLog.objects.filter(user=user, activity="failed-auth").latest("pk")
        self.assertEqual(audit.address, "127.0.0.1")
        response = self.client.post(admin_url, data)
        self.assertContains(response, "Too many authentication attempts")

        self.assertTrue(self.client.login(username="otheruser", password="ownpassword"))
        response = self.client.post(
            admin_url, {"username": "testuser", "password": "testpassword"}
        )
        self.assertContains(response, "Too many authentication attempts")
        self.assertFalse(AuditLog.objects.filter(user=user, activity="login").exists())

    @override_settings(RATELIMIT_ATTEMPTS=5, AUTH_LOCK_ATTEMPTS=10)
    def test_successful_login_does_not_clear_other_failures(self) -> None:
        self.get_user()
        User.objects.create_user(username="ownuser", password="ownpassword")
        login_url = reverse("login")
        for _index in range(4):
            response = self.client.post(
                login_url, {"username": "testuser", "password": "invalid"}
            )
            self.assertContains(response, "Please enter the correct username")

        response = self.client.post(
            login_url, {"username": "ownuser", "password": "ownpassword"}
        )
        self.assertEqual(response.status_code, 302)
        self.client.logout()

        response = self.client.post(
            login_url, {"username": "testuser", "password": "invalid"}
        )
        self.assertContains(response, "Please enter the correct username")
        response = self.client.post(
            login_url, {"username": "testuser", "password": "invalid"}
        )
        self.assertContains(response, "Too many authentication attempts")

    def test_password(self) -> None:
        # Create user
        user = self.get_user()
        old_token = user.auth_token.key
        # Login
        self.client.login(username="testuser", password="testpassword")
        self.confirm_sensitive_password()
        # Change without data
        response = self.client.post(reverse("password"))
        self.assertContains(response, "You have entered an invalid password.")
        response = self.client.get(reverse("password"))
        self.assertContains(response, "Current password")
        # Change with wrong password
        with mock.patch(
            "weblate.accounts.password_validation.PastPasswordsValidator.validate"
        ) as history_check:
            response = self.client.post(
                reverse("password"),
                {
                    "password": "123456",
                    "new_password1": "123456",
                    "new_password2": "123456",
                },
            )
        history_check.assert_not_called()
        self.assertContains(response, "You have entered an invalid password.")
        self.assertFalse(response.context["form"].initial["regenerate_api_key"])
        # Change
        response = self.client.post(
            reverse("password"),
            {
                "password": "testpassword",
                "new_password1": "1pa$$word!",
                "new_password2": "1pa$$word!",
                "regenerate_api_key": "on",
            },
        )

        self.assertRedirects(response, f"{reverse('profile')}#security")
        updated_user = User.objects.get(username="testuser")
        self.assertTrue(updated_user.check_password("1pa$$word!"))
        self.assertNotEqual(updated_user.auth_token.key, old_token)
        self.assertFalse(Token.objects.filter(key=old_token).exists())

    def test_bot_cannot_change_own_password(self) -> None:
        bot = self.get_user()
        original_password = bot.password
        bot.is_bot = True
        bot.save(update_fields=["is_bot"])
        self.client.force_login(bot)
        self.confirm_sensitive_password()

        url = reverse("password")
        self.assertEqual(self.client.get(url).status_code, 403)
        response = self.client.post(
            url,
            {
                "password": "testpassword",
                "new_password1": "1pa$$word!",
                "new_password2": "1pa$$word!",
            },
        )
        self.assertEqual(response.status_code, 403)
        bot.refresh_from_db()
        self.assertEqual(bot.password, original_password)

    def test_password_keeps_api_key(self) -> None:
        user = self.get_user()
        old_token = user.auth_token.key

        self.client.login(username="testuser", password="testpassword")
        self.confirm_sensitive_password()
        response = self.client.post(
            reverse("password"),
            {
                "password": "testpassword",
                "new_password1": "1pa$$word!",
                "new_password2": "1pa$$word!",
            },
        )

        self.assertRedirects(response, f"{reverse('profile')}#security")
        updated_user = User.objects.get(username="testuser")
        self.assertTrue(updated_user.check_password("1pa$$word!"))
        self.assertEqual(updated_user.auth_token.key, old_token)

    def test_api_key(self) -> None:
        # Create user
        user = self.get_user()
        # Login
        self.client.login(username="testuser", password="testpassword")
        self.confirm_sensitive_password()

        # API key reset with GET should fail
        response = self.client.get(reverse("reset-api-key"))
        self.assertEqual(response.status_code, 405)

        # API key reset
        response = self.client.post(reverse("reset-api-key"))
        self.assertRedirects(response, f"{reverse('profile')}#api")

        # API key reset without token
        user.auth_token.delete()
        response = self.client.post(reverse("reset-api-key"))
        self.assertRedirects(response, f"{reverse('profile')}#api")


class ProfileTest(FixtureTestCase):
    def test_account_form_preserves_concurrent_deactivation(self) -> None:
        user = self.user
        form = UserForm(
            {
                "username": user.username,
                "full_name": "Updated name",
                "email": user.email,
            },
            instance=user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        User.objects.filter(pk=user.pk).update(is_active=False, password="locked")

        form.save()

        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(user.password, "locked")
        self.assertEqual(user.full_name, "Updated name")

    def test_unchanged_account_form_preserves_concurrent_removal(self) -> None:
        user = self.user
        form = UserForm(
            {
                "username": user.username,
                "full_name": user.full_name,
                "email": user.email,
            },
            instance=user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        User.objects.filter(pk=user.pk).update(
            is_active=False,
            username="deleted-account",
            full_name="Deleted User",
            email=None,
        )

        form.save()

        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(user.username, "deleted-account")
        self.assertEqual(user.full_name, "Deleted User")
        self.assertIsNone(user.email)

    @staticmethod
    def get_muted_subscription_count() -> int:
        return sum(
            1 for notification in NOTIFICATIONS if not notification.ignore_watched
        )

    def test_bot_cannot_edit_own_profile(self) -> None:
        bot = User.objects.create(username="bot-profile", full_name="Bot", is_bot=True)
        self.client.force_login(bot)
        response = self.client.post(
            reverse("profile"), {"activetab": "#profile", "location": "New location"}
        )
        self.assertEqual(response.status_code, 403)
        bot.profile.refresh_from_db()
        self.assertEqual(bot.profile.location, "")

    def test_profile(self) -> None:
        # Get profile page
        response = self.client.get(reverse("profile"))
        self.assertContains(response, 'action="/accounts/profile/"')
        self.assertContains(response, 'name="secondary_languages"')
        self.assertContains(response, reverse("userdata"))

        # Save profile
        response = self.client.post(
            reverse("profile"),
            {
                "language": "en",
                "languages": Language.objects.get(code="cs").id,
                "secondary_languages": Language.objects.get(code="cs").id,
                "full_name": "First Last",
                "email": "weblate@example.org",
                "username": "testik",
                "dashboard_view": Profile.DASHBOARD_WATCHED,
                "translate_mode": Profile.TRANSLATE_FULL,
                "zen_mode": Profile.ZEN_VERTICAL,
                "nearby_strings": 10,
                "theme": "auto",
                "wide_tables": "on",
                "listing_columns": ["total", "untranslated", "checks"],
                "notifications__0-scope": 0,
                "notifications__0-project": "",
                "notifications__0-component": "",
                "notifications__1-scope": 10,
                "notifications__1-project": "",
                "notifications__1-component": "",
                "notifications__2-scope": 20,
                "notifications__2-project": "",
                "notifications__2-component": "",
            },
        )
        self.assertRedirects(response, reverse("profile"))
        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.wide_tables)
        self.assertEqual(
            self.user.profile.listing_columns, ["total", "untranslated", "checks"]
        )

    def test_profile_with_blank_language_and_no_active_translation(self) -> None:
        profile = self.user.profile
        profile.language = ""
        profile.dashboard_view = Profile.DASHBOARD_COMPONENT_LIST
        profile.save(update_fields=["language", "dashboard_view"])

        with mock.patch("weblate.accounts.models.get_language", return_value=None):
            response = self.client.get(reverse("profile"))

        self.assertEqual(response.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.language, "")
        self.assertEqual(profile.dashboard_view, Profile.DASHBOARD_WATCHED)

    def test_profile_tab_navigation_and_identity_selects(self) -> None:
        response = self.client.get(reverse("profile"))
        content = response.content.decode()
        navigation = content.split('<ul class="nav nav-pills flex-wrap"', 1)[1].split(
            "</ul>", 1
        )[0]
        tabs = (
            "account",
            "profile",
            "languages",
            "preferences",
            "notifications",
            "security",
            "api",
            "teams",
            "licenses",
            "audit",
        )
        positions = [navigation.index(f'data-bs-target="#{tab}"') for tab in tabs]
        self.assertEqual(positions, sorted(positions))
        self.assertRegex(content, r'class="tab-pane show active"\s+id="account"')
        for field in ("email", "commit_email", "commit_name"):
            self.assertRegex(content, rf'<select[^>]*name="{field}"')

        account = content.split('id="account"', 1)[1].split('id="profile"', 1)[0]
        security = content.split('id="security"', 1)[1].split('id="api"', 1)[0]
        developer = content.split('id="api"', 1)[1].split('id="teams"', 1)[0]
        for field, anchor in (
            ("commit_name", "private-version-control-identities"),
            ("commit_email", "private-version-control-identities"),
            ("public_email", "public-profile-and-avatars"),
        ):
            field_html = content.split(f'id="div_id_{field}"', 1)[1].split(
                "</label>", 1
            )[0]
            self.assertIn(
                get_doc_url("admin/privacy", anchor, user=self.user), field_html
            )
        self.assertIn("Personal information", account)
        self.assertIn("Version control identity", account)
        self.assertIn("Commit e-mail", account)
        self.assertIn("Account management", account)
        self.assertIn("Two-factor authentication", security)
        self.assertIn(reverse("webauthn-register"), security)
        self.assertNotIn('id="passkey-registration-placeholder"', security)
        self.assertIn("Add sign-in method", security)
        self.assertIn("API access", developer)
        self.assertNotIn("Code-hosting connections", content)

    def test_profile_saves_only_submitted_tab(self) -> None:
        original_theme = self.user.profile.theme
        response = self.client.post(
            reverse("profile"),
            {
                "activetab": "#account",
                "username": self.user.username,
                "full_name": "Updated name",
                "email": self.user.email,
                "theme": "invalid",
                "website": "https://127.0.0.1/profile",
            },
        )

        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.full_name, "Updated name")
        self.assertEqual(self.user.profile.theme, original_theme)
        self.assertEqual(self.user.profile.website, "")

    @override_settings(
        PRIVATE_COMMIT_EMAIL_OPT_IN=True,
        PRIVATE_COMMIT_EMAIL_TEMPLATE="user-{user_id}@users.noreply.example.com",
    )
    def test_profile_preserves_legacy_private_email(self) -> None:
        with override_settings(
            PRIVATE_COMMIT_EMAIL_TEMPLATE="{username}@users.noreply.example.com"
        ):
            email = self.user.profile.get_site_commit_email()
            form = CommitForm(
                {
                    "commit_email": email,
                    "commit_name": Profile.CommitNameChoices.DEFAULT,
                },
                instance=self.user.profile,
            )
            self.assertTrue(form.is_valid(), form.errors)
            form.save()

        response = self.client.get(reverse("profile"))
        self.assertContains(
            response, f'<option value="{email}" selected>{email}</option>', html=True
        )
        response = self.client.post(
            reverse("profile"),
            {
                "activetab": "#account",
                "username": self.user.username,
                "full_name": "Updated name",
                "email": self.user.email,
                "commit_email": email,
                "commit_name": Profile.CommitNameChoices.DEFAULT,
            },
        )
        self.assertRedirects(response, f"{reverse('profile')}#account")
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.full_name, "Updated name")
        self.assertEqual(self.user.profile.commit_email, email)
        self.assertEqual(self.user.profile.get_commit_email(), email)

    def test_profile_ignores_other_tabs_on_public_profile_save(self) -> None:
        original_name = self.user.full_name
        response = self.client.post(
            reverse("profile"),
            {
                "activetab": "#profile",
                "website": "https://example.org/profile",
                "username": "invalid username",
                "theme": "invalid",
            },
        )

        self.assertRedirects(response, f"{reverse('profile')}#profile")
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.full_name, original_name)
        self.assertEqual(self.user.profile.website, "https://example.org/profile")

    def test_dashboard_visibility_is_saved_with_preferences(self) -> None:
        response = self.client.post(
            reverse("profile"),
            {
                "activetab": "#preferences",
                "theme": "auto",
                "translate_mode": Profile.TRANSLATE_FULL,
                "zen_mode": Profile.ZEN_VERTICAL,
                "nearby_strings": 10,
                "dashboard_view": Profile.DASHBOARD_WATCHED,
                "hide_completed": "on",
            },
        )

        self.assertRedirects(response, f"{reverse('profile')}#preferences")
        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.hide_completed)

    def test_profile_error_reopens_submitted_tab(self) -> None:
        response = self.client.post(
            reverse("profile"),
            {"activetab": "#profile", "website": "https://127.0.0.1/profile"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form_errors"])
        self.assertContains(response, 'data-active-tab="#profile"')
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.website, "")

    def test_profile_rejects_unknown_tab(self) -> None:
        response = self.client.post(reverse("profile"), {"activetab": "#security"})
        self.assertEqual(response.status_code, 400)

    def test_profile_listing_columns_rejects_duplicates(self) -> None:
        original_listing_columns = self.user.profile.listing_columns
        response = self.client.post(
            reverse("profile"),
            {
                "language": "en",
                "languages": Language.objects.get(code="cs").id,
                "secondary_languages": Language.objects.get(code="cs").id,
                "full_name": "First Last",
                "email": "weblate@example.org",
                "username": "testuser",
                "dashboard_view": Profile.DASHBOARD_WATCHED,
                "translate_mode": Profile.TRANSLATE_FULL,
                "zen_mode": Profile.ZEN_VERTICAL,
                "nearby_strings": 10,
                "theme": "auto",
                "listing_columns": ["comments", "comments"],
                "notifications__0-scope": 0,
                "notifications__0-project": "",
                "notifications__0-component": "",
                "notifications__1-scope": 10,
                "notifications__1-project": "",
                "notifications__1-component": "",
                "notifications__2-scope": 20,
                "notifications__2-project": "",
                "notifications__2-component": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        form = next(
            form
            for form in response.context["all_forms"]
            if isinstance(form, UserSettingsForm)
        )
        self.assertIn("listing_columns", form.errors)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.listing_columns, original_listing_columns)

    def test_profile_group_display_uses_scoped_team_queryset(self) -> None:
        workspace = Workspace.objects.create(name="Profile workspace")
        project_group = Group.objects.create(
            name="Profile project team", defining_project=self.project
        )
        workspace_group = Group.objects.create(
            name="Profile workspace team", defining_workspace=workspace
        )
        self.user.groups.add(project_group, workspace_group)

        response = self.client.get(reverse("profile"))
        user_groups = response.context["user_groups"]
        sql = str(user_groups.query)

        self.assertIn("trans_project", sql)
        self.assertIn("workspaces_workspace", sql)
        self.assertIn(project_group, user_groups)
        self.assertIn(workspace_group, user_groups)

    def test_profile_hides_blocked_team_assignment_names(self) -> None:
        visible = Project.objects.create(name="Visible Public", slug="visible-public")
        private = Project.objects.create(
            name="Hidden Private",
            slug="hidden-private",
            access_control=Project.ACCESS_PRIVATE,
        )
        hidden_component = self._create_component(
            "po-mono",
            "po-mono/*.po",
            "po-mono/en.po",
            project=private,
            name="HiddenPart",
        )
        team = Group.objects.create(
            name="Blocked profile team",
            language_selection=SELECTION_ALL,
        )
        team.projects.add(visible, private)
        team.components.add(hidden_component)
        self.user.groups.add(team)
        invited = Group.objects.create(
            name="Blocked invitation team",
            language_selection=SELECTION_ALL,
        )
        invited.projects.add(private)
        invited.components.add(hidden_component)
        Invitation.objects.create(author=self.user, user=self.user, group=invited)
        UserBlock.objects.create(user=self.user, project=private)
        self.user.clear_permissions_cache()

        response = self.client.get(reverse("profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, visible.name)
        self.assertNotContains(response, private.name)
        self.assertNotContains(response, private.slug)
        self.assertNotContains(response, hidden_component.name)

    def test_profile_inherited_license_display(self) -> None:
        self.project.license = "MIT"
        self.project.save(update_fields=["license"])
        self.component.license = ""
        self.component.inherit_license = True
        self.component.save(update_fields=["license", "inherit_license"])
        unit = self.get_unit()
        unit.change_set.create(
            action=ActionEvents.CHANGE, user=self.user, author=self.user
        )

        response = self.client.get(reverse("profile"))

        self.assertContains(response, "MIT License")
        self.assertContains(response, 'class="license badge">MIT</span>')

    def test_profile_agreement_links_load_nested_scopes_in_bulk(self) -> None:
        workspace = Workspace.objects.create(name_managed=True)
        project = Project.objects.create(
            name="Agreement workspace project",
            slug="agreement-workspace-project",
            workspace=workspace,
            access_control=Project.ACCESS_PUBLIC,
        )
        categories: list[Category] = []
        for depth in range(CATEGORY_DEPTH):
            categories.append(
                Category.objects.create(
                    project=self.project,
                    category=categories[-1] if categories else None,
                    name=f"Agreement category {depth}",
                    slug=f"agreement-category-{depth}",
                )
            )
        leaf = categories[-1]
        self.project.component_set.filter(pk=self.component.pk).update(category=leaf)
        ContributorAgreement.objects.bulk_create(
            [
                ContributorAgreement(user=self.user, component=self.component),
                ContributorAgreement(user=self.user, category=leaf),
                ContributorAgreement(user=self.user, workspace=workspace),
            ]
        )

        response = self.client.get(reverse("profile"))
        with self.assertNumQueries(2):
            links = []
            for agreement in response.context["agreements"].all():
                scope = agreement.component or agreement.category or agreement.workspace
                label = (
                    scope.display_name if isinstance(scope, Workspace) else str(scope)
                )
                url = reverse(
                    "contributor-agreement", kwargs={"path": scope.get_url_path()}
                )
                links.append((url, label))
        self.assertEqual(len(links), 3)
        for url, label in links:
            self.assertContains(response, f'<a href="{url}">{label}</a>', html=True)
        self.assertContains(response, project.name)

    def test_profile_contact_rejects_direct_download(self) -> None:
        form = ProfileForm(
            {"contact": "https://example.org/file.zip"},
            instance=self.user.profile,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("not directly to a file download", form.errors["contact"][0])

    def test_profile_contact_rejects_userinfo(self) -> None:
        form = ProfileForm(
            {"contact": "https://user@example.org/contact"},
            instance=self.user.profile,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("username or password credentials", form.errors["contact"][0])

    def test_profile_contact_rejects_private_target(self) -> None:
        form = ProfileForm(
            {"contact": "https://127.0.0.1/contact"},
            instance=self.user.profile,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("internal or non-public address", form.errors["contact"][0])

    def test_profile_url_fields_reject_direct_download(self) -> None:
        for field in ("website", "codesite", "fediverse"):
            with self.subTest(field=field):
                form = ProfileForm(
                    {field: "https://example.org/file.zip"},
                    instance=self.user.profile,
                )

                self.assertFalse(form.is_valid())
                self.assertIn("not directly to a file download", form.errors[field][0])

    def test_profile_url_fields_reject_userinfo(self) -> None:
        for field in ("website", "codesite", "fediverse"):
            with self.subTest(field=field):
                form = ProfileForm(
                    {field: "https://user@example.org/profile"},
                    instance=self.user.profile,
                )

                self.assertFalse(form.is_valid())
                self.assertIn("username or password credentials", form.errors[field][0])

    def test_profile_url_fields_reject_private_target(self) -> None:
        for field in ("website", "codesite", "fediverse"):
            with self.subTest(field=field):
                form = ProfileForm(
                    {field: "https://127.0.0.1/profile"},
                    instance=self.user.profile,
                )

                self.assertFalse(form.is_valid())
                self.assertIn("internal or non-public address", form.errors[field][0])

    def test_profile_url_fields_reject_non_profile_paths(self) -> None:
        for field, url, message in (
            (
                "codesite",
                "https://codeberg.org/explore/repos",
                "profile or repository page on a code-hosting site",
            ),
            (
                "fediverse",
                "https://mastodon.example/tags/weblate",
                "Fediverse user profile",
            ),
        ):
            with self.subTest(field=field):
                form = ProfileForm({field: url}, instance=self.user.profile)

                self.assertFalse(form.is_valid())
                self.assertIn(message, form.errors[field][0])

    def test_profile_url_fields_accept_common_legacy_or_platform_paths(self) -> None:
        for field, url in (
            ("codesite", "https://codeberg.org/user/project"),
            ("codesite", "https://gitlab.example/group/subgroup/project"),
            ("fediverse", "https://peertube.example/accounts/example"),
            ("fediverse", "https://hubzilla.example/channel/example"),
            ("fediverse", "https://social.example/example"),
            ("fediverse", "https://social.example/web/@example"),
        ):
            with self.subTest(field=field, url=url):
                form = ProfileForm({field: url}, instance=self.user.profile)

                self.assertTrue(form.is_valid())

    def test_user_profile_link_warning(self) -> None:
        profile = self.anotheruser.profile
        profile.website = (
            "https://example.org/users/profile-with-a-very-long-path-name-that-"
            "should-not-be-shortened-on-warning-page"
        )
        profile.contact = "https://example.org/contact"
        profile.codesite = "https://codeberg.org/example"
        profile.fediverse = "https://mastodon.example/@example"
        profile.save(update_fields=["website", "contact", "codesite", "fediverse"])

        response = self.client.get(
            reverse("user_page", kwargs={"user": self.anotheruser.username})
        )

        for link, url in (
            ("website", profile.website),
            ("contact", "https://example.org/contact"),
            ("codesite", "https://codeberg.org/example"),
        ):
            with self.subTest(link=link):
                warning_url = reverse(
                    "user_profile_link",
                    kwargs={"user": self.anotheruser.username, "link": link},
                )
                self.assertContains(response, f'href="{warning_url}"')
                self.assertNotContains(response, f'href="{url}"')

                warning_response = self.client.get(warning_url)
                self.assertContains(warning_response, "External profile link")
                self.assertContains(warning_response, f"Destination: {url}")
                self.assertContains(warning_response, f'href="{url}"')

        self.assertContains(response, 'href="https://mastodon.example/@example"')
        self.assertContains(response, 'rel="ugc me"')
        self.assertNotContains(
            response,
            reverse(
                "user_profile_link",
                kwargs={"user": self.anotheruser.username, "link": "fediverse"},
            ),
        )

    @enable_login_required_settings()
    def test_profile_links_require_login_when_enabled(self) -> None:
        profile = self.anotheruser.profile
        profile.website = "https://example.org/profile"
        profile.contact = "https://example.org/contact"
        profile.codesite = "https://codeberg.org/example"
        profile.save(update_fields=["website", "contact", "codesite"])
        urls = [
            reverse("user_page", kwargs={"user": self.anotheruser.username}),
            reverse("user_contact", kwargs={"user": self.anotheruser.username}),
            *(
                reverse(
                    "user_profile_link",
                    kwargs={"user": self.anotheruser.username, "link": link},
                )
                for link in ("website", "contact", "codesite")
            ),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.client.logout()
        for url in urls:
            with self.subTest(url=url, anonymous=True):
                self.assertRedirects(
                    self.client.get(url),
                    f"{reverse('login')}?next={url}",
                    fetch_redirect_response=False,
                )

    def test_user_profile_link_missing(self) -> None:
        for link in ("website", "contact", "codesite", "fediverse"):
            with self.subTest(link=link):
                response = self.client.get(
                    reverse(
                        "user_profile_link",
                        kwargs={"user": self.anotheruser.username, "link": link},
                    )
                )

                self.assertEqual(response.status_code, 404)

    def test_user_profile_link_redirects_legacy_invalid_values(self) -> None:
        profile_url = reverse("user_page", kwargs={"user": self.anotheruser.username})

        for link, url in (
            ("website", "https://example.org/file.zip"),
            ("contact", "https://user@example.org/contact"),
            ("codesite", "https://127.0.0.1/profile"),
        ):
            with self.subTest(link=link):
                warning_url = reverse(
                    "user_profile_link",
                    kwargs={"user": self.anotheruser.username, "link": link},
                )
                Profile.objects.filter(pk=self.anotheruser.profile.pk).update(
                    **{link: url}
                )

                response = self.client.get(warning_url, follow=True)

                self.assertRedirects(response, profile_url)
                self.assertContains(
                    response, "This profile link is no longer available."
                )

    def test_profile_dashboard_restricted_component_list(self) -> None:
        restricted = self.create_po(
            project=self.project, name="Restricted", restricted=True
        )
        hidden = ComponentList.objects.create(
            name="RestrictedCL", slug="restrictedcl", show_dashboard=True
        )
        hidden.components.add(restricted)
        visible = ComponentList.objects.create(
            name="VisibleCL", slug="visiblecl", show_dashboard=True
        )
        visible.components.add(self.component, restricted)

        self.assertEqual(
            list(self.user.profile.allowed_dashboard_component_lists), [visible]
        )
        response = self.client.get(reverse("profile"))
        self.assertContains(response, "Component list: VisibleCL")
        self.assertNotContains(response, "RestrictedCL")

    def test_profile_dashboard_empty_component_list_for_manager(self) -> None:
        ComponentList.objects.create(
            name="EmptyCL", slug="emptycl", show_dashboard=True
        )
        visible = ComponentList.objects.create(
            name="VisibleCL", slug="visiblecl", show_dashboard=True
        )
        visible.components.add(self.component)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])

        self.assertEqual(
            list(self.user.profile.allowed_dashboard_component_lists), [visible]
        )

    def test_profile_dashboard_restricted_list_for_list_manager(self) -> None:
        restricted = self.create_po(
            project=self.project, name="Restricted", restricted=True
        )
        hidden = ComponentList.objects.create(
            name="RestrictedCL", slug="restrictedcl", show_dashboard=True
        )
        hidden.components.add(restricted)
        visible = ComponentList.objects.create(
            name="VisibleCL", slug="visiblecl", show_dashboard=True
        )
        visible.components.add(self.component)
        group = Group.objects.create(
            name="Component list managers", language_selection=SELECTION_ALL
        )
        role = Role.objects.create(name="Component list management")
        role.permissions.add(Permission.objects.get(codename="componentlist.edit"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        self.assertEqual(
            list(self.user.profile.allowed_dashboard_component_lists), [visible]
        )

    def test_profile_dashboard(self) -> None:
        # Save profile with invalid settings
        response = self.client.post(
            reverse("profile"),
            {
                "language": "en",
                "languages": Language.objects.get(code="cs").id,
                "secondary_languages": Language.objects.get(code="cs").id,
                "full_name": "First Last",
                "email": "weblate@example.org",
                "username": "testik",
                "dashboard_view": Profile.DASHBOARD_COMPONENT_LIST,
                "translate_mode": Profile.TRANSLATE_FULL,
                "zen_mode": Profile.ZEN_VERTICAL,
                "nearby_strings": 10,
                "theme": "auto",
                "notifications__0-scope": 0,
                "notifications__0-project": "",
                "notifications__0-component": "",
                "notifications__1-scope": 10,
                "notifications__1-project": "",
                "notifications__1-component": "",
                "notifications__2-scope": 20,
                "notifications__2-project": "",
                "notifications__2-component": "",
            },
        )
        self.assertContains(response, "Select a valid choice.")

    def test_userdata(self) -> None:
        notification = NOTIFICATIONS[0]
        frequency = notification.get_freq_choices()[0][0]
        self.user.subscription_set.create(
            notification=notification.get_name(),
            scope=NotificationScope.SCOPE_PROJECT,
            frequency=frequency,
            project=self.project,
            onetime=True,
        )
        self.user.subscription_set.create(
            notification=notification.get_name(),
            scope=NotificationScope.SCOPE_COMPONENT,
            frequency=frequency,
            component=self.component,
        )
        url = reverse("userdata")
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        response = self.client.post(url)
        self.assertTrue(response["Location"].startswith(reverse("first-factor-verify")))
        self.assertNotIn("Content-Disposition", response.headers)
        self.client.post(response["Location"], {"password": "testpassword"})
        response = self.client.post(url)
        self.assertContains(response, "basic")

        # Add more languages
        self.user.profile.languages.add(Language.objects.get(code="pl"))
        self.user.profile.secondary_languages.add(Language.objects.get(code="de"))
        self.user.profile.secondary_languages.add(Language.objects.get(code="uk"))
        response = self.client.post(reverse("userdata"))
        self.assertContains(response, '"pl"')
        self.assertContains(response, '"de"')
        validate(response.json(), load_schema("weblate-userdata.schema.json"))
        self.assertIn("commented", response.json()["profile"])
        self.assertIn("last_2fa", response.json()["profile"])
        self.assertIn(
            {
                "notification": notification.get_name(),
                "scope": NotificationScope.SCOPE_PROJECT,
                "frequency": frequency,
                "onetime": True,
                "project": self.project.slug,
                "component": None,
            },
            response.json()["notifications"],
        )
        self.assertIn(
            {
                "notification": notification.get_name(),
                "scope": NotificationScope.SCOPE_COMPONENT,
                "frequency": frequency,
                "onetime": False,
                "project": None,
                "component": "/".join(self.component.get_url_path()),
            },
            response.json()["notifications"],
        )

    def test_userdata_nested_component_paths(self) -> None:
        parent = Category(name="Parent", slug="parent", project=self.project)
        Category.objects.bulk_create([parent])
        child = Category(
            name="Child", slug="child", project=self.project, category=parent
        )
        Category.objects.bulk_create([child])
        type(self.component).objects.filter(pk=self.component.pk).update(category=child)
        for notification in NOTIFICATIONS[:2]:
            self.user.subscription_set.create(
                notification=notification.get_name(),
                scope=NotificationScope.SCOPE_COMPONENT,
                frequency=notification.get_freq_choices()[0][0],
                component=self.component,
            )
        with CaptureQueriesContext(connection) as queries:
            data = self.user.profile.dump_data()
        expected = f"{self.project.slug}/parent/child/{self.component.slug}"
        self.assertEqual(
            [rule["component"] for rule in data["notifications"] if rule["component"]],
            [expected, expected],
        )
        self.assertEqual(
            sum('FROM "trans_category"' in query["sql"] for query in queries), 2
        )

    def test_import_userdata_settings(self) -> None:
        data = self.user.profile.dump_data()
        data["basic"]["full_name"] = "Imported Person"
        data["profile"].update(
            theme="dark",
            website="https://example.org/",
            fediverse="https://example.org/file.zip",
            nearby_strings=15,
            hide_completed=not self.user.profile.hide_completed,
            languages=["cs", "not-available", "\x00"],
            watched=[self.project.slug, "not-available", "\x00"],
            translated=999999,
            dashboard_component_list=123456,
            public_email="unverified@example.org",
            editor_link="javascript:alert(1)",
        )
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                )
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not-available")
        self.user.profile.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(self.user.full_name, "Imported Person")
        self.assertEqual(self.user.profile.theme, "dark")
        self.assertEqual(self.user.profile.website, "https://example.org/")
        self.assertEqual(self.user.profile.fediverse, "")
        self.assertEqual(self.user.profile.nearby_strings, 15)
        self.assertEqual(
            self.user.profile.hide_completed, data["profile"]["hide_completed"]
        )
        self.assertEqual(self.user.profile.translated, 0)
        self.assertEqual(self.user.profile.public_email, "")
        self.assertEqual(self.user.profile.editor_link, "")
        self.assertTrue(self.user.profile.languages.filter(code="cs").exists())
        self.assertTrue(self.user.profile.watched.filter(pk=self.project.pk).exists())

    def test_userdata_saved_searches(self) -> None:
        SavedSearch.objects.create(
            user=self.user, name="Personal", query="has:comment", description="Mine"
        )
        SavedSearch.objects.create(
            project=self.project, name="Project", query="priority:>100"
        )
        data = self.user.profile.dump_data()
        self.assertEqual(
            data["saved_searches"],
            [{"name": "Personal", "query": "has:comment", "description": "Mine"}],
        )

        data["saved_searches"] = [
            {"name": "Personal", "query": "has:check", "description": ""},
            {"name": "New", "query": "state:<translated", "description": ""},
            {"name": "Broken", "query": "invalidfield:x", "description": ""},
            {"name": "x" * 191, "query": "has:check", "description": ""},
        ]
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                )
            },
            follow=True,
        )
        self.assertContains(response, "Saved search: Broken")
        self.assertEqual(
            set(
                SavedSearch.objects.filter(user=self.user).values_list(
                    "name", "query", "description"
                )
            ),
            {("Personal", "has:check", ""), ("New", "state:<translated", "")},
        )
        # Project searches are not touched
        self.assertTrue(
            SavedSearch.objects.filter(project=self.project, name="Project").exists()
        )

    def test_userdata_rejects_too_many_saved_searches(self) -> None:
        data = self.user.profile.dump_data()
        data["profile"]["theme"] = "dark"
        data["saved_searches"] = [
            {"name": f"Search {index}", "query": "a", "description": ""}
            for index in range(MAX_SAVED_SEARCHES + 1)
        ]
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                )
            },
            follow=True,
        )
        self.assertContains(response, "too many saved searches")
        self.assertFalse(SavedSearch.objects.filter(user=self.user).exists())
        self.user.profile.refresh_from_db()
        self.assertNotEqual(self.user.profile.theme, "dark")

    def test_userdata_saved_searches_combined_limit(self) -> None:
        SavedSearch.objects.bulk_create(
            SavedSearch(user=self.user, name=f"Search {index}", query="a")
            for index in range(MAX_SAVED_SEARCHES - 1)
        )
        data = self.user.profile.dump_data()
        data["saved_searches"] = [
            {"name": "Search 0", "query": "has:check", "description": ""},
            {"name": "New", "query": "has:comment", "description": ""},
            {"name": "Extra", "query": "has:comment", "description": ""},
        ]
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                )
            },
            follow=True,
        )
        self.assertContains(response, "Saved search: Extra")
        self.assertEqual(self.user.savedsearch_set.count(), MAX_SAVED_SEARCHES)
        self.assertEqual(
            self.user.savedsearch_set.get(name="Search 0").query, "has:check"
        )
        self.assertTrue(self.user.savedsearch_set.filter(name="New").exists())
        self.assertFalse(self.user.savedsearch_set.filter(name="Extra").exists())

    def test_import_userdata_rejects_invalid_file(self) -> None:
        original_theme = self.user.profile.theme
        response = self.client.post(
            reverse("import-userdata"),
            {"file": SimpleUploadedFile("user.json", b'{"profile": {}}')},
            follow=True,
        )
        self.assertContains(response, "not valid user data")
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.theme, original_theme)

    def test_import_userdata_ignores_scoped_notification_limit(self) -> None:
        data = self.user.profile.dump_data()
        data["profile"]["theme"] = "dark"
        rule = data["notifications"][0].copy()
        rule.update(scope=NotificationScope.SCOPE_PROJECT, project=self.project.slug)
        data["notifications"].extend([rule] * 501)
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                ),
                "notifications": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.theme, "dark")

    def test_import_userdata_preserves_invalid_notification(self) -> None:
        data = self.user.profile.dump_data()
        rule = next(
            rule
            for rule in data["notifications"]
            if rule["scope"] in NotificationScope.configurable()
            and rule["project"] is None
            and rule["component"] is None
        )
        original_frequency = rule["frequency"]
        rule["frequency"] = 999
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                ),
                "notifications": "on",
            },
            follow=True,
        )
        self.assertContains(response, "could not be imported")
        self.assertEqual(
            self.user.subscription_set.get(
                notification=rule["notification"],
                scope=rule["scope"],
                project=None,
                component=None,
            ).frequency,
            original_frequency,
        )

    def test_import_userdata_optional_settings(self) -> None:
        data = self.user.profile.dump_data()
        exported = {
            (rule["notification"], rule["scope"]) for rule in data["notifications"]
        }
        stale_notification, stale_scope = next(
            (notification, scope)
            for notification in NOTIFICATIONS
            for scope in NotificationScope.configurable()
            if (notification.get_name(), scope) not in exported
        )
        stale = self.user.subscription_set.create(
            notification=stale_notification.get_name(),
            scope=stale_scope,
            frequency=stale_notification.get_freq_choices()[0][0],
        )
        data["profile"]["commit_name"] = Profile.CommitNameChoices.PUBLIC
        rule = data["notifications"][0]
        notification = next(
            item for item in NOTIFICATIONS if item.get_name() == rule["notification"]
        )
        rule["frequency"] = next(
            value
            for value, _label in notification.get_freq_choices()
            if value != rule["frequency"]
        )

        def upload(**options: str) -> None:
            self.client.post(
                reverse("import-userdata"),
                {
                    "file": SimpleUploadedFile(
                        "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                    ),
                    **options,
                },
            )

        original_frequency = self.user.subscription_set.get(
            notification=rule["notification"],
            scope=rule["scope"],
            project=None,
            component=None,
        ).frequency
        upload()
        self.assertTrue(self.user.subscription_set.filter(pk=stale.pk).exists())
        self.user.profile.refresh_from_db()
        self.assertNotEqual(
            self.user.profile.commit_name, Profile.CommitNameChoices.PUBLIC
        )
        self.assertEqual(
            self.user.subscription_set.get(
                notification=rule["notification"],
                scope=rule["scope"],
                project=None,
                component=None,
            ).frequency,
            original_frequency,
        )

        upload(notifications="on", commit_identity="on")
        self.assertFalse(self.user.subscription_set.filter(pk=stale.pk).exists())
        self.user.profile.refresh_from_db()
        self.assertEqual(
            self.user.profile.commit_name, Profile.CommitNameChoices.PUBLIC
        )
        self.assertEqual(
            self.user.subscription_set.get(
                notification=rule["notification"],
                scope=rule["scope"],
                project=None,
                component=None,
            ).frequency,
            rule["frequency"],
        )

    def test_import_userdata_commit_emails(self) -> None:
        email = "previous@users.noreply.example.com"
        for opt_in in (True, False):
            for template in ("user-{user_id}@users.noreply.example.com", ""):
                with override_settings(
                    PRIVATE_COMMIT_EMAIL_OPT_IN=opt_in,
                    PRIVATE_COMMIT_EMAIL_TEMPLATE=template,
                ):
                    current_email = self.user.profile.get_site_commit_email()
                    for imported in (
                        email,
                        self.user.email,
                        current_email,
                        "other-user@users.noreply.example.com",
                        "",
                    ):
                        with self.subTest(
                            opt_in=opt_in, template=template, imported=imported
                        ):
                            self.user.profile.commit_email = email
                            self.user.profile.language = "en"
                            self.user.profile.save(
                                update_fields=["commit_email", "language"]
                            )
                            data = self.user.profile.dump_data()
                            data["profile"]["commit_email"] = imported
                            reset_rate_limit("userdata", user=self.user)
                            response = self.client.post(
                                reverse("import-userdata"),
                                {
                                    "file": SimpleUploadedFile(
                                        "user.json",
                                        json.dumps(
                                            data, cls=DjangoJSONEncoder
                                        ).encode(),
                                    ),
                                    "commit_identity": "on",
                                },
                                follow=True,
                            )
                            imported_messages = [
                                str(message)
                                for message in get_messages(response.wsgi_request)
                            ]
                            expected = imported
                            if imported == "other-user@users.noreply.example.com":
                                expected = current_email or email
                            if (
                                not current_email
                                and imported == "other-user@users.noreply.example.com"
                            ):
                                self.assertIn(
                                    "Some settings could not be imported: Commit e-mail",
                                    imported_messages,
                                )
                            else:
                                self.assertIn(
                                    "Your settings have been imported.",
                                    imported_messages,
                                )
                            self.user.profile.refresh_from_db()
                            self.assertEqual(self.user.profile.commit_email, expected)
                            if imported and current_email:
                                self.assertEqual(
                                    self.user.profile.get_commit_email(), expected
                                )

    @override_settings(REGISTRATION_ALLOW_DISPOSABLE_EMAILS=False)
    def test_import_userdata_email_validation(self) -> None:
        social = self.user.social_auth.create(
            provider="email", uid="import-test", id_key="email"
        )
        self.user.profile.language = "en"
        self.user.profile.save(update_fields=["language"])
        for email, pattern in (
            ("imported@outside.example", r"^.*@example\.org$"),
            ("imported@disposablemails.com", ".*"),
        ):
            VerifiedEmail.objects.create(social=social, email=email)
            with (
                self.subTest(email=email),
                override_settings(REGISTRATION_EMAIL_MATCH=pattern),
            ):
                data = self.user.profile.dump_data()
                data["profile"].update(commit_email=email, public_email=email)
                response = self.client.post(
                    reverse("import-userdata"),
                    {
                        "file": SimpleUploadedFile(
                            "user.json",
                            json.dumps(data, cls=DjangoJSONEncoder).encode(),
                        ),
                        "commit_identity": "on",
                    },
                    follow=True,
                )
                imported_messages = [
                    str(message) for message in get_messages(response.wsgi_request)
                ]
                self.assertIn(
                    "Some settings could not be imported: Public e-mail, Commit e-mail",
                    imported_messages,
                )
                self.user.profile.refresh_from_db()
                self.assertEqual(self.user.profile.commit_email, "")
                self.assertEqual(self.user.profile.public_email, "")

    @override_settings(
        REGISTRATION_EMAIL_MATCH=r"^.*@example\.org$",
        PRIVATE_COMMIT_EMAIL_TEMPLATE="private@outside.example",
    )
    def test_import_userdata_rejects_disallowed_private_email_fallback(self) -> None:
        self.user.profile.language = "en"
        self.user.profile.save(update_fields=["language"])
        data = self.user.profile.dump_data()
        data["profile"]["commit_email"] = "other@another.example"
        response = self.client.post(
            reverse("import-userdata"),
            {
                "file": SimpleUploadedFile(
                    "user.json", json.dumps(data, cls=DjangoJSONEncoder).encode()
                ),
                "commit_identity": "on",
            },
            follow=True,
        )
        imported_messages = [
            str(message) for message in get_messages(response.wsgi_request)
        ]
        self.assertIn(
            "Some settings could not be imported: Commit e-mail", imported_messages
        )
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.commit_email, "")

    def test_subscription(self) -> None:
        # Get profile page
        response = self.client.get(reverse("profile"))
        self.assertEqual(self.user.subscription_set.count(), 10)

        # Extract current form data
        data: dict[str, str | list[str]] = {}
        for form in response.context["all_forms"]:
            for field in form:
                value = field.value()
                name = field.html_name
                if value is None:
                    data[name] = ""
                elif isinstance(value, list):
                    data[name] = value
                else:
                    data[name] = str(value)

        # Save unchanged data
        response = self.client.post(reverse("profile"), data, follow=True)
        self.assertContains(response, "Your profile has been updated.")
        self.assertEqual(self.user.subscription_set.count(), 10)

        # Remove some subscriptions
        data["notifications__1-notify-LastAuthorCommentNotificaton"] = "0"
        data["notifications__1-notify-MentionCommentNotificaton"] = "0"
        response = self.client.post(reverse("profile"), data, follow=True)
        self.assertContains(response, "Your profile has been updated.")
        self.assertEqual(self.user.subscription_set.count(), 8)

        # Add some subscriptions
        data["notifications__2-notify-ChangedStringNotificaton"] = "1"
        response = self.client.post(reverse("profile"), data, follow=True)
        self.assertContains(response, "Your profile has been updated.")
        self.assertEqual(self.user.subscription_set.count(), 9)

    def test_subscription_customize(self) -> None:
        # Initial view
        response = self.client.get(reverse("profile"))
        self.assertNotContains(response, "Project: Test")
        self.assertNotContains(response, "Component: Test/Test")

        # Configure project
        response = self.client.get(
            reverse("profile"), {"notify_project": self.project.pk}
        )
        self.assertContains(response, "Project: Test")
        self.assertNotContains(response, "Component: Test/Test")
        # Configure component
        response = self.client.get(
            reverse("profile"), {"notify_component": self.component.pk}
        )
        self.assertNotContains(response, "Project: Test")
        self.assertContains(response, "Component: Test/Test")
        # Configure invalid
        response = self.client.get(reverse("profile"), {"notify_component": "a"})
        self.assertNotContains(response, "Project: Test")
        self.assertNotContains(response, "Component: Test/Test")
        # Configure invalid
        response = self.client.get(reverse("profile"), {"notify_project": "a"})
        self.assertNotContains(response, "Project: Test")
        self.assertNotContains(response, "Component: Test/Test")

    def test_subscription_scope_names_render_as_text(self) -> None:
        self.project.name = "Project & <name>"
        self.project.save(update_fields=["name"])
        self.component.name = "{{ user.username }} & <name>"
        self.component.save(update_fields=["name"])
        for parameter, pk, name in (
            ("notify_project", self.project.pk, "Project &amp; &lt;name&gt;"),
            (
                "notify_component",
                self.component.pk,
                "Project &amp; &lt;name&gt;/{{ user.username }} &amp; &lt;name&gt;",
            ),
        ):
            with self.subTest(scope=parameter):
                response = self.client.get(reverse("profile"), {parameter: pk})
                self.assertContains(
                    response,
                    f"You will receive a notification for every such event in {name}.",
                )
                self.assertContains(
                    response,
                    "You will only receive these notifications for your "
                    f"translated languages in {name}.",
                )

    def test_subscription_hides_inaccessible_scopes(self) -> None:
        self.project.name = "PRIVATE_TEST_PROJECT_12345"
        self.project.access_control = self.project.ACCESS_PRIVATE
        self.project.save(update_fields=["name", "access_control"])
        self.component.name = "PRIVATE_TEST_COMPONENT_12345"
        self.component.save(update_fields=["name"])
        self.project.add_user(self.user, "Translate")
        subscriptions = [
            self.user.subscription_set.create(
                scope=NotificationScope.SCOPE_PROJECT,
                project=self.project,
                notification="RepositoryNotification",
                frequency=NotificationFrequency.FREQ_INSTANT,
            ),
            self.user.subscription_set.create(
                scope=NotificationScope.SCOPE_COMPONENT,
                component=self.component,
                notification="LockNotification",
                frequency=NotificationFrequency.FREQ_INSTANT,
            ),
        ]

        self.project.remove_user(self.user)
        self.user.clear_permissions_cache()

        self.assertFalse(self.user.allowed_projects.filter(pk=self.project.pk).exists())
        self.assertTrue(self.user.profile.watched.filter(pk=self.project.pk).exists())
        self.assertEqual(
            self.user.subscription_set.filter(
                pk__in=[subscription.pk for subscription in subscriptions]
            ).count(),
            2,
        )
        response = self.client.get(reverse("profile"))
        self.assertNotContains(response, self.project.name)
        self.assertNotContains(response, self.component.name)

        # Retained watches and subscriptions must not reveal later renames
        # through the account export after project access has been revoked.
        self.project.slug = "renamed-private-project"
        self.project.save(update_fields=["slug"])
        self.component.slug = "renamed-private-component"
        self.component.save(update_fields=["slug"])
        data = self.user.profile.dump_data()
        self.assertNotIn(self.project.slug, data["profile"]["watched"])
        self.assertNotIn(
            self.project.slug,
            [subscription["project"] for subscription in data["notifications"]],
        )
        self.assertFalse(
            any(
                subscription["component"]
                and self.component.slug in subscription["component"]
                for subscription in data["notifications"]
            )
        )

    def test_subscription_additional_form_defaults_to_active_scope(self) -> None:
        initial_response = self.client.get(
            f"{reverse('profile')}?notify_project={self.project.pk}"
        )
        existing_indexes = [
            int(form.prefix.split("__", 1)[1])
            for form in initial_response.context["all_forms"]
            if form.prefix and form.prefix.startswith("notifications__")
        ]
        extra_index = max(existing_indexes) + 5

        response = self.client.post(
            f"{reverse('profile')}?notify_project={self.project.pk}",
            {
                "username": "",
                f"notifications__{extra_index}-scope": "",
            },
        )
        self.assertEqual(response.status_code, 200)

        form = next(
            (
                item
                for item in response.context["all_forms"]
                if item.prefix == f"notifications__{extra_index}"
            ),
            None,
        )
        if form is None:
            self.fail(f"Expected extra notification form notifications__{extra_index}")
        self.assertEqual(form.initial["scope"], NotificationScope.SCOPE_PROJECT)
        self.assertEqual(form.initial["project"], self.project)

    def test_watch(self) -> None:
        muted_subscription_count = self.get_muted_subscription_count()
        self.assertEqual(self.user.profile.watched.count(), 0)
        self.assertEqual(self.user.subscription_set.count(), 10)

        # Watch project
        self.client.post(reverse("watch", kwargs={"path": self.project.get_url_path()}))
        self.assertEqual(self.user.profile.watched.count(), 1)
        self.assertEqual(
            self.user.subscription_set.filter(project=self.project).count(), 0
        )

        # Mute notifications for component
        self.client.post(reverse("mute", kwargs=self.kw_component))
        self.assertEqual(
            self.user.subscription_set.filter(component=self.component).count(),
            muted_subscription_count,
        )

        # Mute notifications for project
        self.client.post(reverse("mute", kwargs={"path": self.project.get_url_path()}))
        self.assertEqual(
            self.user.subscription_set.filter(project=self.project).count(),
            muted_subscription_count,
        )

        # Unwatch project
        self.client.post(
            reverse("unwatch", kwargs={"path": self.project.get_url_path()})
        )
        self.assertEqual(self.user.profile.watched.count(), 0)
        self.assertEqual(
            self.user.subscription_set.filter(project=self.project).count(), 0
        )
        self.assertEqual(
            self.user.subscription_set.filter(component=self.component).count(), 0
        )
        self.assertEqual(self.user.subscription_set.count(), 10)

    def test_watch_component(self) -> None:
        muted_subscription_count = self.get_muted_subscription_count()
        self.assertEqual(self.user.profile.watched.count(), 0)
        self.assertEqual(self.user.subscription_set.count(), 10)

        # Watch component
        self.async_client.force_login(self.user)
        async_to_sync(self.async_client.post)(
            reverse("watch", kwargs=self.kw_component)
        )
        self.assertEqual(self.user.profile.watched.count(), 1)
        # All project notifications should be muted
        self.assertEqual(
            self.user.subscription_set.filter(project=self.project).count(),
            muted_subscription_count,
        )
        # Only default notifications should be enabled
        self.assertEqual(
            self.user.subscription_set.filter(component=self.component).count(), 4
        )

    def test_unsubscribe(self) -> None:
        response = self.client.get(reverse("unsubscribe"), follow=True)
        self.assertRedirects(response, f"{reverse('profile')}#notifications")

        response = self.client.get(reverse("unsubscribe"), {"i": "x"}, follow=True)
        self.assertRedirects(response, f"{reverse('profile')}#notifications")
        self.assertContains(response, "notification change link is no longer valid")

        response = self.client.get(
            reverse("unsubscribe"), {"i": Subscription.sign_id("-1")}, follow=True
        )
        self.assertRedirects(response, f"{reverse('profile')}#notifications")
        self.assertContains(response, "notification change link is no longer valid")

        subscription = Subscription.objects.create(
            user=self.user,
            notification="x",
            frequency=NotificationFrequency.FREQ_DAILY,
            scope=NotificationScope.SCOPE_WATCHED,
        )
        response = self.client.get(
            reverse("unsubscribe"),
            {"i": subscription.get_signed_id()},
            follow=True,
        )
        self.assertRedirects(response, f"{reverse('profile')}#notifications")
        self.assertContains(response, "Notification settings adjusted")
        subscription.refresh_from_db()
        self.assertEqual(subscription.frequency, NotificationFrequency.FREQ_NONE)

    def test_profile_password_warning(self) -> None:
        with mock.patch.object(User, "has_usable_password", return_value=False):
            response = self.client.get(reverse("profile"))
            self.assertContains(response, "Please enable the password authentication")
            with social_core_modify_settings(
                AUTHENTICATION_BACKENDS={
                    "remove": "social_core.backends.email.EmailAuth"
                }
            ):
                response = self.client.get(reverse("profile"))
                self.assertNotContains(
                    response, "Please enable the password authentication"
                )
        self.assertTrue(self.user.has_usable_password())
        response = self.client.get(reverse("profile"))
        self.assertNotContains(response, "Please enable the password authentication")

    def test_language(self) -> None:
        self.user.profile.languages.clear()

        # English is not saved
        self.client.get(reverse("profile"), headers={"accept-language": "en"})
        self.assertFalse(self.user.profile.languages.exists())

        # Other language is saved
        self.client.get(reverse("profile"), headers={"accept-language": "cs"})
        self.assertEqual(
            set(self.user.profile.languages.values_list("code", flat=True)), {"cs"}
        )


class EditUserTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_superuser = True
        self.user.save()

    @override_settings(INACTIVE_ACCOUNT_EXPIRY=365)
    def test_account_activity_and_removal_dates(self) -> None:
        target = User.objects.create_user(username="target", email="target@example.org")
        url = target.get_absolute_url()
        response = self.client.get(url)
        self.assertNotContains(response, "Last activity on")
        self.assertNotContains(response, "Scheduled for removal on")

        now = timezone.now()
        last_login = now - timedelta(days=500)
        last_activity = now - timedelta(days=400)
        expires_at = now + timedelta(days=90)
        User.objects.filter(pk=target.pk).update(
            last_login=last_login, date_expires=expires_at
        )
        activity = AccountActivity.objects.create(
            user=target, last_activity=last_activity
        )
        activity_label = (
            f"Last activity on {date_format(timezone.localtime(last_activity))}"
        )
        for removal_at in (now + timedelta(days=10), now - timedelta(days=1), None):
            with self.subTest(removal_at=removal_at):
                activity.removal_at = removal_at
                activity.save(update_fields=["removal_at"])
                response = self.client.get(url)
                self.assertContains(
                    response,
                    f"Last sign-in on {date_format(timezone.localtime(last_login))}",
                )
                self.assertContains(response, activity_label)
                self.assertContains(
                    response,
                    f"Account expires on {date_format(timezone.localtime(expires_at))}",
                )
                if removal_at is None:
                    self.assertNotContains(response, "Scheduled for removal on")
                else:
                    self.assertContains(
                        response,
                        f"Scheduled for removal on {date_format(timezone.localtime(removal_at))}",
                    )

        activity.removal_at = now + timedelta(days=10)
        activity.save(update_fields=["removal_at"])
        with override_settings(INACTIVE_ACCOUNT_EXPIRY=0):
            response = self.client.get(url)
        self.assertContains(response, activity_label)
        self.assertNotContains(response, "Scheduled for removal on")

    @override_settings(INACTIVE_ACCOUNT_EXPIRY=365)
    def test_account_activity_and_removal_require_user_edit(self) -> None:
        target = User.objects.create_user(username="target", email="target@example.org")
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        now = timezone.now()
        activity = AccountActivity.objects.create(
            user=target,
            last_activity=now - timedelta(days=400),
            removal_at=now + timedelta(days=10),
        )
        url = target.get_absolute_url()
        with VisibilityPermissions(profile="authenticated"):
            response = self.client.get(url)
        self.assertNotContains(response, "Last activity on")
        self.assertNotContains(response, "Scheduled for removal on")

        self.client.force_login(target)
        # Preserve the pending schedule so this request tests visibility.
        activity.removal_at = now + timedelta(days=10)
        activity.save(update_fields=["removal_at"])
        with mock.patch(
            "weblate.accounts.middleware.record_account_activity", return_value=True
        ):
            response = self.client.get(url)
        self.assertContains(response, "Last sign-in on")
        self.assertNotContains(response, "Last activity on")
        self.assertNotContains(response, "Scheduled for removal on")

    def test_team_choices_are_loaded_on_demand(self) -> None:
        groups = [
            Group.objects.create(name=f"Large site team {index:02}")
            for index in range(30)
        ]
        with self.assertNumQueries(1):
            form = GroupAddForm()
            self.assertNotIn(groups[0].name, str(form["add_group"]))
        with self.assertNumQueries(2):
            form = GroupAddForm(
                {"add_group": groups[0].pk, "limit_languages": ["invalid"]}
            )
        self.assertFalse(form.is_valid())
        with self.assertNumQueries(0):
            self.assertIn(groups[0].name, str(form["add_group"]))
            self.assertNotIn(groups[1].name, str(form["add_group"]))
        self.assertEqual(form.cleaned_data["add_group"], groups[0])
        for value in ("invalid", "9" * 100, str(groups[-1].pk + 1000)):
            form = GroupAddForm({"add_group": value})
            self.assertFalse(form.is_valid())
            self.assertNotIn(groups[0].name, str(form["add_group"]))
        response = self.client.get(self.user.get_absolute_url())
        self.assertNotContains(response, groups[1].name)

    def test_team_search(self) -> None:
        workspace = Workspace.objects.create(name="Lookup workspace")
        groups = [
            Group.objects.create(
                name=f"Lookup {index:02}", defining_workspace=workspace
            )
            for index in range(30)
        ]
        url = reverse("team-search")
        self.assertEqual(url, "/js/teams/")
        response = self.client.get(url, {"q": workspace.name})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["more"])
        self.assertEqual(len(data["results"]), 25)
        self.assertEqual(
            data["results"][0], {"id": groups[0].pk, "text": groups[0].long_name()}
        )
        data = self.client.get(url, {"q": workspace.name, "page": "2"}).json()
        self.assertFalse(data["more"])
        self.assertEqual(
            [item["id"] for item in data["results"]],
            [group.pk for group in groups[25:]]
            + list(
                workspace.defined_groups.exclude(pk__in=[group.pk for group in groups])
                .order()
                .values_list("pk", flat=True)
            ),
        )
        for page in ("invalid", "0", "-1", "10001"):
            self.assertEqual(self.client.get(url, {"page": page}).status_code, 400)
        self.assertEqual(self.client.post(url).status_code, 405)
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_team_search_query_count(self) -> None:
        workspace = Workspace.objects.create(name_managed=True)
        project = Project.objects.create(
            name="Query workspace",
            slug="query-workspace",
            workspace=workspace,
            access_control=Project.ACCESS_PUBLIC,
        )
        for index in range(3):
            Group.objects.create(
                name=f"Query team {index}", defining_workspace=workspace
            )
        project_team = Group.objects.create(
            name="Project-only team", defining_project=project
        )
        request = self.get_request()
        request.GET = {"q": project.name}
        # Warm permission caches before measuring relation loading.
        request.user.has_perm("management.use")
        request.user.has_perm("user.edit")
        with self.assertNumQueries(1):
            response = team_search(request)
        results = json.loads(response.content)["results"]
        expected_ids = Group.objects.filter(
            Q(defining_workspace=workspace) | Q(defining_project=project)
        ).values_list("pk", flat=True)
        self.assertCountEqual([item["id"] for item in results], expected_ids)
        self.assertIn(
            {"id": project_team.pk, "text": f"{project.name} / {project_team.name}"},
            results,
        )
        self.assertTrue(
            all(item["text"].startswith(f"{project.name} / ") for item in results)
        )

    def test_recent_contributions_are_distinct_and_limited(self) -> None:
        source = self.component.source_translation
        languages = Language.objects.exclude(
            pk__in=self.component.translation_set.values("language_id")
        ).order_by("code")[:13]
        translations = Translation.objects.bulk_create(
            [
                Translation(
                    component=self.component,
                    language=language,
                    plural=source.plural,
                    language_code=language.code,
                    filename=f"preview-{language.code}.po",
                )
                for language in languages
            ]
        )
        now = timezone.now()
        for index, translation in enumerate(translations):
            change = Change.objects.create(
                translation=translation,
                component=self.component,
                project=self.project,
                user=self.user,
                author=self.user,
                action=ActionEvents.USER_REVERT,
                details={"username": self.user.username, "email": self.user.email},
            )
            Change.objects.filter(pk=change.pk).update(
                timestamp=now - timedelta(hours=index)
            )
        # Many changes on one translation must not crowd out distinct results.
        for _index in range(12):
            Change.objects.create(
                translation=translations[0],
                component=self.component,
                project=self.project,
                user=self.user,
                author=self.user,
                action=ActionEvents.USER_REVERT,
                details={"username": self.user.username, "email": self.user.email},
            )
        # An old contribution is excluded even when its translation ID is small.
        old = Change.objects.create(
            translation=source,
            component=self.component,
            project=self.project,
            user=self.user,
            author=self.user,
            action=ActionEvents.USER_REVERT,
            details={"username": self.user.username, "email": self.user.email},
        )
        Change.objects.filter(pk=old.pk).update(timestamp=now - timedelta(days=91))
        response = self.client.get(self.user.get_absolute_url())
        selected = response.context["page_user_translations"]
        self.assertCountEqual(
            [translation.pk for translation in selected],
            [translation.pk for translation in translations[:10]],
        )
        # With a tied latest timestamp, the translation ID determines selection.
        Change.objects.filter(translation__in=translations).update(timestamp=now)
        response = self.client.get(self.user.get_absolute_url())
        self.assertCountEqual(
            [
                translation.pk
                for translation in response.context["page_user_translations"]
            ],
            sorted(translation.pk for translation in translations)[:10],
        )

    def test_profile_blocks_load_related_objects(self) -> None:
        UserBlock.objects.create(user=self.user, project=self.project)
        response = self.client.get(self.user.get_absolute_url())
        blocks = list(response.context["page_user_blocks"])
        with self.assertNumQueries(0):
            self.assertEqual(
                [block.project.name for block in blocks], [self.project.name]
            )
            self.assertEqual(
                [block.user.username for block in blocks], [self.user.username]
            )

    def test_edit(self) -> None:
        # Change user as superuser
        response = self.client.post(
            self.user.get_absolute_url(),
            {
                "username": "us",
                "full_name": "Full name",
                "email": "noreply@example.com",
                "is_active": "1",
            },
        )
        user = User.objects.get(pk=self.user.pk)
        self.assertRedirects(response, user.get_absolute_url())
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_superuser)
        audit = user.auditlog_set.get(activity="superuser-revoked")
        self.assertNotIn("username", audit.params)
        # No permissions now
        response = self.client.post(
            self.user.get_absolute_url(),
            {
                "username": "us",
                "full_name": "Full name",
                "email": "noreply@example.com",
                "is_active": "1",
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_add_team_with_language_limit(self) -> None:
        target = User.objects.create_user(
            username="team-target", password="testpassword"
        )
        group = Group.objects.create(name="Translate", defining_project=self.project)
        language = Language.objects.get(code="cs")

        response = self.client.post(
            target.get_absolute_url(),
            {"add_group": group.pk, "limit_languages": [language.code]},
        )
        self.assertRedirects(response, f"{target.get_absolute_url()}#groups")

        membership = target.team_memberships.get(group=group)
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["cs"]
        )

        response = self.client.post(target.get_absolute_url(), {"add_group": group.pk})
        self.assertRedirects(response, f"{target.get_absolute_url()}#groups")
        self.assertFalse(membership.limit_languages.exists())
        audit = target.auditlog_set.get(activity="team-change")
        self.assertEqual(audit.params["team"], group.name)
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertEqual(audit.params["previous_limit_languages"], ["cs"])
        self.assertEqual(audit.params["limit_languages"], [])

        response = self.client.get(target.get_absolute_url())
        self.assertContains(response, "No language limit")

    def test_edit_audits_administrator(self) -> None:
        target = User.objects.create_user("edit-target", "target@example.com", "x")
        for is_active, activity in ((False, "disabled"), (True, "enabled")):
            with self.subTest(activity=activity):
                data = {
                    "username": "renamed-target",
                    "full_name": "Edited name",
                    "email": "edited@example.com",
                    "is_superuser": "1",
                }
                if is_active:
                    data["is_active"] = "1"
                response = self.client.post(target.get_absolute_url(), data)
                target.refresh_from_db()
                self.assertRedirects(response, target.get_absolute_url())
                audit = target.auditlog_set.get(activity=activity)
                self.assertEqual(audit.params["username"], self.user.username)
                self.assertIsNone(audit.address)
                self.assertEqual(audit.user_agent, "")

        for activity in ("superuser-granted", "username", "full_name", "email"):
            audit = target.auditlog_set.get(activity=activity)
            self.assertEqual(audit.params["username"], self.user.username)
        del data["is_superuser"]
        response = self.client.post(target.get_absolute_url(), data)
        self.assertRedirects(response, target.get_absolute_url())
        audit = target.auditlog_set.get(activity="superuser-revoked")
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertEqual(target.auditlog_set.filter(activity="enabled").count(), 1)
        response = self.client.get(target.get_absolute_url())
        self.assertContains(
            response, f"Triggered by <code>{self.user.username}</code>."
        )
        self.client.force_login(target)
        response = self.client.get(reverse("profile"))
        self.assertContains(
            response, f"Triggered by <code>{self.user.username}</code>."
        )

    def test_remove_second_factor_audits_administrator(self) -> None:
        target = User.objects.create_user("2fa-target", "target@example.com", "x")
        device = TOTPDevice.objects.create(user=target, name="Test device")
        response = self.client.post(target.get_absolute_url(), {"remove_2fa": "1"})
        self.assertRedirects(response, f"{target.get_absolute_url()}#edit")
        self.assertFalse(TOTPDevice.objects.filter(pk=device.pk).exists())
        audit = target.auditlog_set.get(activity="twofactor-remove")
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertIsNone(audit.address)

    def test_remove_user_audits_administrator(self) -> None:
        target = User.objects.create_user("remove-target", "target@example.com", "x")
        target.savedsearch_set.create(name="Private", query="state:empty")
        self.client.post(target.get_absolute_url(), {"remove_user": "1"})
        self.assertFalse(target.savedsearch_set.exists())
        audit = target.auditlog_set.get(activity="removed")
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertIsNone(audit.address)

    def test_disable_password_regenerates_api_key(self) -> None:
        target = User.objects.create_user(
            username="password-reset-target", password="testpassword"
        )
        old_token = target.auth_token.key

        response = self.client.get(target.get_absolute_url())
        self.assertContains(response, 'name="regenerate_api_key"')
        self.assertContains(response, "checked")

        response = self.client.post(
            target.get_absolute_url(),
            {"disable_password": "1", "regenerate_api_key": "on"},
        )

        self.assertRedirects(response, f"{target.get_absolute_url()}#edit")
        target.refresh_from_db()
        self.assertFalse(target.has_usable_password())
        self.assertTrue(target.is_active)
        token = Token.objects.get(user=target)
        self.assertNotEqual(token.key, old_token)
        self.assertFalse(Token.objects.filter(key=old_token).exists())
        audit = target.auditlog_set.get(activity="admin-locked")
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertIsNone(audit.address)

    def test_disable_password_keeps_api_key(self) -> None:
        target = User.objects.create_user(
            username="password-reset-target", password="testpassword"
        )
        old_token = target.auth_token.key

        response = self.client.post(
            target.get_absolute_url(), {"disable_password": "1"}
        )

        self.assertRedirects(response, f"{target.get_absolute_url()}#edit")
        target.refresh_from_db()
        self.assertFalse(target.has_usable_password())
        self.assertEqual(Token.objects.get(user=target).key, old_token)


class AdminUserRevertTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_superuser = True
        self.user.save()
        self.target_user = User.objects.create_user(
            username="sitewide-target", password="testpassword"
        )

    def test_revert_user_edits(self) -> None:
        unit = self.get_unit()
        self.change_unit("Nazdar svete!\n", user=self.target_user)

        with mock.patch(
            "weblate.accounts.views.revert_user_edits_task.delay",
            return_value=SimpleNamespace(id="task-1"),
        ) as mocked_delay:
            response = self.client.post(
                self.target_user.get_absolute_url(),
                {"revert_user_edits": "1"},
                follow=True,
            )

        mocked_delay.assert_called_once_with(
            target_user_id=self.target_user.id,
            acting_user_id=self.user.id,
            sitewide=True,
        )
        self.assertContains(
            response, "Reverting edits by sitewide-target site-wide was scheduled."
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Nazdar svete!\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)

    def test_revert_user_edits_cleanup_options(self) -> None:
        with (
            mock.patch(
                "weblate.accounts.views.revert_user_edits_task.delay",
                return_value=SimpleNamespace(id="task-revert"),
            ) as mocked_revert,
            mock.patch(
                "weblate.accounts.views.cleanup_user_contributions_task.delay",
                return_value=SimpleNamespace(id="task-cleanup"),
            ) as mocked_cleanup,
        ):
            response = self.client.post(
                self.target_user.get_absolute_url(),
                {
                    "cleanup_user_contributions": "1",
                    "revert_edits": "on",
                    "reject_suggestions": "on",
                    "delete_comments": "on",
                },
                follow=True,
            )

        mocked_revert.assert_called_once_with(
            target_user_id=self.target_user.id,
            acting_user_id=self.user.id,
            sitewide=True,
        )
        mocked_cleanup.assert_called_once_with(
            target_user_id=self.target_user.id,
            acting_user_id=self.user.id,
            sitewide=True,
            reject_suggestions=True,
            delete_comments=True,
        )
        self.assertContains(
            response,
            "Cleaning up contributions by sitewide-target site-wide was scheduled.",
        )
