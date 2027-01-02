# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pending team administration grants through invitations."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from weblate.accounts.models import VerifiedEmail
from weblate.accounts.utils import (
    SESSION_SENSITIVE_FACTOR_GRANT,
    grant_sensitive_verification,
)
from weblate.auth.invitations import create_team_invitation
from weblate.auth.models import (
    Group,
    Invitation,
    InvitationBlockedAdminError,
    InvitationExpiredError,
    InvitationRemovedError,
    InvitationUserMismatchError,
    User,
    UserBlock,
    get_anonymous,
)
from weblate.auth.tasks import cleanup_invitations
from weblate.auth.utils import get_auth_keys
from weblate.lang.models import Language
from weblate.trans.models import Project
from weblate.trans.tests.utils import social_core_override_settings
from weblate.utils.ratelimit import reset_rate_limit

if TYPE_CHECKING:
    from weblate.auth.models import AuthenticatedHttpRequest


class TeamAdminInvitationTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.author = User.objects.create_user("inviter", "inviter@example.com", "x")
        self.user = User.objects.create_user("invited", "invited@example.com", "x")
        self.project = Project.objects.create(name="Test", slug="test")
        self.team = Group.objects.create(name="Invited", defining_project=self.project)
        self.team.projects.add(self.project)

    def create_invitation(self, *, team_admin: bool = True) -> Invitation:
        with patch.object(Invitation, "send_email"):
            return create_team_invitation(
                author=self.author,
                group=self.team,
                project=self.project,
                user=self.user,
                team_admin=team_admin,
            )

    def assert_not_granted(self) -> None:
        self.assertFalse(self.team.admins.filter(pk=self.user.pk).exists())
        self.assertFalse(self.user.groups.filter(pk=self.team.pk).exists())
        self.assertFalse(self.user.auditlog_set.filter(activity="accepted").exists())

    def test_grant_on_acceptance(self) -> None:
        invitation = self.create_invitation()
        self.assert_not_granted()

        invitation.accept(None, self.user)

        self.assertTrue(self.team.admins.filter(pk=self.user.pk).exists())
        self.assertTrue(self.user.groups.filter(pk=self.team.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())
        audit = self.user.auditlog_set.get(activity="accepted")
        self.assertTrue(audit.params["team_admin"])
        self.assertEqual(audit.params["username"], self.author.username)

    def test_existing_member(self) -> None:
        self.user.add_team(None, self.team, user=self.author)
        invitation = self.create_invitation()
        self.assertFalse(self.team.admins.filter(pk=self.user.pk).exists())

        invitation.accept(None, self.user)

        self.assertTrue(self.team.admins.filter(pk=self.user.pk).exists())
        self.assertEqual(self.team.memberships.filter(user=self.user).count(), 1)

    def test_accept_through_view(self) -> None:
        invitation = self.create_invitation()
        self.client.force_login(self.user)

        response = self.client.post(invitation.get_absolute_url())

        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.team.admins.filter(pk=self.user.pk).exists())
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_membership_invitation_does_not_grant_admin(self) -> None:
        self.create_invitation(team_admin=False).accept(None, self.user)

        self.assertTrue(self.user.groups.filter(pk=self.team.pk).exists())
        self.assertFalse(self.team.admins.filter(pk=self.user.pk).exists())

    def test_membership_invitation_preserves_existing_admin(self) -> None:
        self.user.add_team(None, self.team, user=self.author)
        self.team.admins.add(self.user)

        self.create_invitation(team_admin=False).accept(None, self.user)

        self.assertTrue(self.team.admins.filter(pk=self.user.pk).exists())

    def test_legacy_admin_invitation_with_limit(self) -> None:
        invitation = self.create_invitation()
        invitation.limit_languages.add(Language.objects.get(code="cs"))
        with self.assertRaisesMessage(
            InvitationBlockedAdminError, "per-member language limit"
        ):
            invitation.accept(None, self.user)
        self.assert_not_granted()

    def test_revoked(self) -> None:
        invitation = self.create_invitation()
        stale = Invitation.objects.get(pk=invitation.pk)
        invitation.revoke()

        with self.assertRaises(InvitationRemovedError):
            stale.accept(None, self.user)

        self.assert_not_granted()

    @override_settings(SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=60)
    def test_expired(self) -> None:
        invitation = self.create_invitation()
        Invitation.objects.filter(pk=invitation.pk).update(
            timestamp=timezone.now() - timedelta(seconds=61)
        )

        with self.assertRaises(InvitationExpiredError):
            invitation.accept(None, self.user)

        self.assert_not_granted()
        cleanup_invitations()
        self.assertFalse(Invitation.objects.filter(pk=invitation.pk).exists())

    @override_settings(SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=0)
    def test_invitations_with_disabled_expiry(self) -> None:
        invitation = self.create_invitation()
        Invitation.objects.filter(pk=invitation.pk).update(
            timestamp=timezone.now() - timedelta(days=30)
        )

        cleanup_invitations()
        invitation.accept(None, self.user)

        self.assertTrue(self.team.admins.filter(pk=self.user.pk).exists())

    def test_mismatched_user(self) -> None:
        invitation = self.create_invitation()
        with self.assertRaises(InvitationUserMismatchError):
            invitation.accept(None, self.author)

        self.assert_not_granted()
        self.assertFalse(self.team.admins.filter(pk=self.author.pk).exists())

    def test_stale_grant_uses_current_invitation(self) -> None:
        invitation = self.create_invitation()
        Invitation.objects.filter(pk=invitation.pk).update(team_admin=False)

        invitation.accept(None, self.user)

        self.assertFalse(self.team.admins.filter(pk=self.user.pk).exists())

    def test_blocked_user_cannot_accept_admin_grant(self) -> None:
        UserBlock.objects.create(user=self.user, project=self.project)
        invitation = self.create_invitation()
        # A language limit must not bypass validation of the administrative grant.
        invitation.limit_languages.add(Language.objects.get(code="cs"))

        with self.assertRaises(InvitationBlockedAdminError):
            invitation.accept(None, self.user)

        self.assert_not_granted()
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())

    def test_acceptance_is_not_replayed(self) -> None:
        invitation = self.create_invitation()
        stale = Invitation.objects.get(pk=invitation.pk)
        invitation.accept(None, self.user)
        self.team.admins.remove(self.user)

        with self.assertRaises(InvitationRemovedError):
            stale.accept(None, self.user)

        self.assertFalse(self.team.admins.filter(pk=self.user.pk).exists())

    def test_pending_role_is_disclosed(self) -> None:
        invitation = self.create_invitation()
        self.client.force_login(self.user)
        message = (
            "Accepting this invitation will also make you a team administrator, "
            "allowing you to add or remove team members."
        )
        self.assertContains(self.client.get(invitation.get_absolute_url()), message)
        with patch("weblate.accounts.notifications.queue_mails") as queue:
            invitation.send_email()
        self.assertIn(message, queue.call_args.args[0][0]["body"])
        invitation.team_admin = False
        self.assertNotIn(
            message,
            render_to_string(
                "snippets/invite-info.html",
                {"invitation": invitation, "site_title": "Weblate"},
            ),
        )

    def test_invitation_token_is_only_in_mail(self) -> None:
        invitation = self.create_invitation()

        with (
            self.assertLogs("weblate", level="INFO") as logs,
            patch("weblate.accounts.notifications.queue_mails") as queue,
        ):
            invitation.send_email()

        logged = "\n".join(logs.output)
        self.assertIn("sending notification invite on invitation for", logged)
        self.assertNotIn(str(invitation.uuid), logged)
        self.assertIn(str(invitation.uuid), queue.call_args.args[0][0]["body"])

    def test_notification_log_omits_full_name(self) -> None:
        self.user.full_name = "someone@example.invalid"
        self.user.save(update_fields=["full_name"])
        invitation = self.create_invitation()

        with (
            self.assertLogs("weblate", level="INFO") as logs,
            patch("weblate.accounts.notifications.queue_mails"),
        ):
            invitation.send_email()

        logged = "\n".join(logs.output)
        self.assertIn("invitation for existing user to Invited", logged)
        self.assertNotIn("someone@example.invalid", logged)


@social_core_override_settings(
    AUTHENTICATION_BACKENDS=("weblate.accounts.auth.WeblateUserBackend",),
    REGISTRATION_OPEN=False,
    REQUIRE_LOGIN=True,
    SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=3600,
)
class LocalPasswordInvitationTest(TestCase):
    email = "new-admin@example.com"
    password = "new-admin-passphrase!123"

    def setUp(self) -> None:
        super().setUp()
        request = cast("AuthenticatedHttpRequest", RequestFactory().post("/"))
        request.user = get_anonymous()
        reset_rate_limit("registration", request)
        self.addCleanup(reset_rate_limit, "registration", request)
        self.author = User.objects.create_user("inviter", is_superuser=True)
        self.team = Group.objects.create(name="Deployment team")
        self.invitation = Invitation.objects.create(
            author=self.author,
            group=self.team,
            email=self.email,
            username="new-admin",
            full_name="New Administrator",
            is_superuser=True,
            allow_local_password=True,
        )
        self.setup_url = reverse("invitation-password")
        self.login_url = reverse("admin:login")
        self.enrollment_data = {
            "username": "new-admin",
            "full_name": "New Administrator",
        }
        self.password_data = {
            "new_password1": self.password,
            "new_password2": self.password,
        }

    def open_setup(self) -> None:
        invitation_url = self.invitation.get_absolute_url()
        self.assertContains(self.client.get(invitation_url), "Accept invitation")
        self.assertFalse(User.objects.filter(email=self.email).exists())
        self.assertRedirects(
            self.client.post(invitation_url, {"action": "accept-local-password"}),
            self.setup_url,
            fetch_redirect_response=False,
        )

    def test_notification_log_omits_address(self) -> None:
        with (
            self.assertLogs("weblate", level="INFO") as logs,
            patch("weblate.accounts.notifications.queue_mails") as queue,
        ):
            self.invitation.send_email()

        logged = "\n".join(logs.output)
        self.assertIn(
            "sending notification invite on invitation for new user to Deployment team",
            logged,
        )
        self.assertNotIn(self.email, logged)
        self.assertEqual(queue.call_args.args[0][0]["address"], self.email)

    def test_create_and_sign_in_without_email_auth(self) -> None:
        self.assertNotIn("email", get_auth_keys())
        self.check_invited_signup()
        self.assertNotIn("email", get_auth_keys())

    def check_invited_signup(self) -> None:
        with patch("weblate.accounts.notifications.queue_mails") as queue:
            self.invitation.send_email()
            self.open_setup()
            response = self.client.get(self.setup_url)
            self.assertContains(response, self.email)
            self.assertContains(response, 'value="New Administrator"')
            self.assertRedirects(
                self.client.post(
                    self.setup_url,
                    {**self.enrollment_data, "email": "different@example.com"},
                ),
                reverse("password"),
                fetch_redirect_response=False,
            )
        queue.assert_called_once()
        user = User.objects.get(email=self.email)
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))
        self.assertFalse(user.has_usable_password())
        self.assertEqual(
            self.client.post(reverse("password"), self.password_data).status_code, 302
        )
        user.refresh_from_db()
        self.assertNotIn(SESSION_SENSITIVE_FACTOR_GRANT, self.client.session)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.groups.filter(pk=self.team.pk).exists())
        self.assertTrue(user.check_password(self.password))
        self.assertTrue(
            VerifiedEmail.objects.filter(
                social__user=user, social__provider="email", email=self.email
            ).exists()
        )
        self.assertEqual(
            user.auditlog_set.get(activity="superuser-granted").params["username"],
            self.author.username,
        )
        self.assertFalse(Invitation.objects.filter(pk=self.invitation.pk).exists())
        self.client.logout()
        self.assertEqual(
            self.client.post(self.setup_url, self.enrollment_data).status_code, 404
        )
        self.assertRedirects(
            self.client.post(
                self.login_url,
                {"username": user.username, "password": self.password},
            ),
            reverse("home"),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))

    def test_username_taken_during_registration_can_retry(self) -> None:
        self.open_setup()
        create_user = User.objects.create_user

        def claim_username(**kwargs: str) -> User:
            # Claim the name after the pipeline's last availability check.
            create_user(kwargs["username"], "other@example.com")
            return create_user(**kwargs)

        with patch.object(User.objects, "create_user", claim_username):
            response = self.client.post(self.setup_url, self.enrollment_data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("username", response.context["form"].errors)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(User.objects.filter(email=self.email).exists())
        self.assertTrue(Invitation.objects.filter(pk=self.invitation.pk).exists())

        self.assertRedirects(
            self.client.post(
                self.setup_url, {**self.enrollment_data, "username": "another-admin"}
            ),
            reverse("password"),
            fetch_redirect_response=False,
        )
        user = User.objects.get(email=self.email)
        self.assertEqual(user.username, "another-admin")
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))

    def test_wrong_password_confirmation_can_retry(self) -> None:
        self.open_setup()
        self.client.post(self.setup_url, self.enrollment_data)
        response = self.client.post(
            reverse("password"), {**self.password_data, "new_password2": "different"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("new_password2", response.context["form"].errors)
        self.assertFalse(User.objects.get(email=self.email).has_usable_password())
        self.client.post(reverse("password"), self.password_data)
        self.assertTrue(
            User.objects.get(email=self.email).check_password(self.password)
        )

    def test_csrf_on_registration_and_password_setup(self) -> None:
        client = Client(enforce_csrf_checks=True)
        for url, data, target in (
            (
                self.invitation.get_absolute_url(),
                {"action": "accept-local-password"},
                self.setup_url,
            ),
            (self.setup_url, self.enrollment_data, reverse("password")),
            (reverse("password"), self.password_data, reverse("profile")),
        ):
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            if url == reverse("password"):
                self.assertContains(response, 'aria-current="page">Set password')
            page = BeautifulSoup(response.content, "html.parser")
            if url == self.setup_url:
                breadcrumb = page.select_one('ol.breadcrumb > li[aria-current="page"]')
                assert breadcrumb is not None
                self.assertEqual(breadcrumb.get_text(strip=True), "Create account")
            token = page.select_one('input[name="csrfmiddlewaretoken"]')
            assert token is not None
            self.assertEqual(client.post(url, data).status_code, 403)
            response = client.post(url, {**data, "csrfmiddlewaretoken": token["value"]})
            self.assertRedirects(response, target, fetch_redirect_response=False)

    @social_core_override_settings(
        AUTHENTICATION_BACKENDS=settings.AUTHENTICATION_BACKENDS,
    )
    def test_enabled_email_backend_uses_invitation_proof(self) -> None:
        self.assertIn("email", get_auth_keys())
        self.check_invited_signup()

    def test_existing_superuser_cannot_use_invitation_setup(self) -> None:
        self.client.force_login(self.author)
        request = cast("AuthenticatedHttpRequest", RequestFactory().get("/"))
        request.user = self.author
        request.session = self.client.session
        grant_sensitive_verification(request)
        request.session["show_set_password"] = True
        request.session.save()
        self.assertRedirects(
            self.client.post(reverse("password"), self.password_data),
            reverse("profile"),
            fetch_redirect_response=False,
        )
        self.author.refresh_from_db()
        self.assertFalse(self.author.has_usable_password())

    @override_settings(
        SOCIAL_AUTH_PIPELINE=(
            *settings.SOCIAL_AUTH_PIPELINE,
            "weblate.legal.pipeline.tos_confirm",
        )
    )
    def test_terms_before_password(self) -> None:
        self.open_setup()
        response = self.client.post(self.setup_url, self.enrollment_data)
        url = response["Location"]
        self.assertEqual(urlsplit(url).path, reverse("legal:confirm"))
        self.assertNotIn(SESSION_KEY, self.client.session)
        next_url = parse_qs(urlsplit(url).query)["next"][0]
        self.assertRedirects(
            self.client.post(url, {"confirm": "1", "next": next_url}),
            next_url,
            fetch_redirect_response=False,
        )
        self.assertRedirects(self.client.get(next_url), reverse("password"))
        self.assertEqual(
            self.client.session[SESSION_KEY], str(User.objects.get(email=self.email).pk)
        )

    def test_expired_setup_grant(self) -> None:
        self.open_setup()
        self.client.post(self.setup_url, self.enrollment_data)
        session = self.client.session
        session[SESSION_SENSITIVE_FACTOR_GRANT]["time"] -= 601
        session.save()
        response = self.client.post(reverse("password"), self.password_data)
        self.assertIn("target=sensitive", response["Location"])
        self.assertFalse(User.objects.get(email=self.email).has_usable_password())

    def test_setup_requires_invitation_session_and_csrf(self) -> None:
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(self.setup_url).status_code, 404)
        self.assertEqual(
            client.post(
                self.invitation.get_absolute_url(), {"action": "accept-local-password"}
            ).status_code,
            403,
        )
        old_session = self.client.session
        assert old_session.session_key is not None
        client.cookies[settings.SESSION_COOKIE_NAME] = old_session.session_key
        self.open_setup()
        self.assertEqual(client.get(self.setup_url).status_code, 404)

    def test_unchecked_invitation_cannot_start_local_password_setup(self) -> None:
        Invitation.objects.filter(pk=self.invitation.pk).update(
            allow_local_password=False
        )
        response = self.client.post(
            self.invitation.get_absolute_url(), {"action": "accept-local-password"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get(self.setup_url).status_code, 404)

    def test_expired_invitation_cannot_finish_setup(self) -> None:
        self.open_setup()
        Invitation.objects.filter(pk=self.invitation.pk).update(
            timestamp=timezone.now() - timedelta(hours=2)
        )
        self.assertEqual(
            self.client.post(self.setup_url, self.enrollment_data).status_code, 404
        )
        self.assertFalse(User.objects.filter(email=self.email).exists())

    def test_revocation_during_setup_rolls_back_account(self) -> None:
        self.open_setup()

        original = Invitation.accept

        def revoke_before_accept(
            invitation: Invitation,
            request: AuthenticatedHttpRequest,
            user: User,
            **kwargs: bool,
        ) -> None:
            invitation.revoke()
            original(invitation, request, user, **kwargs)

        with patch.object(Invitation, "accept", revoke_before_accept):
            response = self.client.post(self.setup_url, self.enrollment_data)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(User.objects.filter(email=self.email).exists())

    def test_existing_account_cannot_redeem_link(self) -> None:
        self.open_setup()
        existing = User.objects.create_user("existing", self.email, self.password)
        self.assertEqual(
            self.client.post(self.setup_url, self.enrollment_data).status_code, 404
        )
        self.client.force_login(existing)
        self.assertEqual(
            self.client.post(self.invitation.get_absolute_url()).status_code, 404
        )
        existing.refresh_from_db()
        self.assertFalse(existing.is_superuser)
        self.assertTrue(existing.check_password(self.password))

    def test_admin_login_rejects_regular_user_without_success_audit(self) -> None:
        user = User.objects.create_user("regular", password=self.password)
        response = self.client.post(
            self.login_url, {"username": user.username, "password": self.password}
        )
        self.assertContains(response, "Please enter the correct username and password.")
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(
            user.auditlog_set.filter(activity__in=("login", "login-new")).exists()
        )

    def test_admin_login_keeps_second_factor(self) -> None:
        admin = User.objects.create_user(
            "existing-admin", password=self.password, is_superuser=True
        )
        TOTPDevice.objects.create(user=admin, name="Authenticator")
        response = self.client.post(
            self.login_url, {"username": admin.username, "password": self.password}
        )
        self.assertRedirects(
            response,
            reverse("2fa-login", kwargs={"backend": "totp"}),
            fetch_redirect_response=False,
        )
        self.assertNotIn(SESSION_KEY, self.client.session)
