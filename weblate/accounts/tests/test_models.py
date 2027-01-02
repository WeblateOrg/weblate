# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for models (AuditLog and Profile)."""

from __future__ import annotations

from unittest import mock

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import override_settings
from django.utils.translation import override
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp_webauthn.models import (
    WebAuthnAttestation,
    WebAuthnCredential,
    WebAuthnUserHandle,
)

from weblate.accounts import defaults
from weblate.accounts.admin import AuditLogAdmin
from weblate.accounts.models import (
    AUDIT_WARNING,
    LISTING_COLUMN_CHOICES,
    MAX_LISTING_COLUMNS,
    NOTIFY_ACTIVITY,
    AuditLog,
    Profile,
    validate_listing_columns,
)
from weblate.accounts.notifications import get_notification_emails
from weblate.accounts.tasks import notify_auditlog
from weblate.accounts.utils import remove_user
from weblate.auth.models import Group, Invitation, User
from weblate.lang.models import Language
from weblate.trans.models import ComponentList
from weblate.utils.html import html_to_mail_text


class AuditLogTestCase(SimpleTestCase):
    def test_notification_optional_fields(self) -> None:
        for notification in ("account_activity", "reset-nonexisting"):
            for address in (None, "", "192.0.2.0"):
                for user_agent in ("", "PC / Linux / Firefox"):
                    with self.subTest(
                        notification=notification,
                        address=address,
                        user_agent=user_agent,
                    ):
                        body = get_notification_emails(
                            "en",
                            ["target@example.com"],
                            notification,
                            context={
                                "message": "Superuser privileges granted.",
                                "address": address,
                                "user_agent": user_agent,
                            },
                        )[0]["body"]
                        for content in (body, html_to_mail_text(body)):
                            self.assertEqual("IP address" in content, bool(address))
                            self.assertEqual("User agent" in content, bool(user_agent))
                            if address:
                                self.assertIn(address, content)
                                self.assertIn("including the IP address.", content)
                            else:
                                self.assertIn(
                                    "Sign in to see the full audit log.", content
                                )
                            if user_agent:
                                self.assertIn(user_agent, content)

    def test_notification_actor_display(self) -> None:
        for activity, params, actor_count in (
            ("superuser-granted", {"username": "<admin>"}, 1),
            ("superuser-granted", {}, 0),
            ("accepted", {"username": "<admin>"}, 0),
        ):
            with self.subTest(activity=activity, params=params):
                audit = AuditLog(activity=activity, params=params)
                body = get_notification_emails(
                    "en",
                    ["target@example.com"],
                    "account_activity",
                    context={
                        "message": audit.get_message,
                        "extra_message": audit.get_extra_message,
                    },
                )[0]["body"]
                self.assertNotIn("<admin>", body)
                for content in (body, html_to_mail_text(body)):
                    self.assertEqual(content.count("Triggered by"), actor_count)
                if params:
                    self.assertEqual(body.count("&lt;admin&gt;"), 1)

    def test_actor_and_guidance_are_escaped(self) -> None:
        audit = AuditLog(
            activity="blocked", params={"username": "<admin>", "project": "Test"}
        )
        message = audit.get_extra_message()
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("Triggered by <code>&lt;admin&gt;</code>.", message)
        self.assertIn("Please contact project maintainers", message)

    def test_actor_is_not_repeated(self) -> None:
        for activity in ("team-add", "sitewide-team-remove", "invited", "accepted"):
            with self.subTest(activity=activity):
                audit = AuditLog(activity=activity, params={"username": "admin"})
                self.assertIsNone(audit.get_extra_message())

    def test_legacy_entry_without_actor(self) -> None:
        audit = AuditLog(activity="superuser-granted", params={})
        self.assertIsNone(audit.get_extra_message())
        self.assertEqual(audit.get_message(), "Superuser privileges granted.")

    def test_address_ipv4(self) -> None:
        audit = AuditLog(address="127.0.0.1")
        self.assertEqual(audit.shortened_address, "127.0.0.0")

    def test_address_ipv6_local(self) -> None:
        audit = AuditLog(address="fe80::54c2:1234:5678:90ab")
        self.assertEqual(audit.shortened_address, "fe80::")

    def test_address_ipv6_weblate(self) -> None:
        audit = AuditLog(address="2a01:4f8:c0c:a84b::1")
        self.assertEqual(audit.shortened_address, "2a01:4f8:c0c::")

    def test_address_blank(self) -> None:
        audit = AuditLog()
        self.assertEqual(audit.shortened_address, "")

    def test_superuser_audit_classification(self) -> None:
        self.assertIn("superuser-granted", AUDIT_WARNING)
        self.assertIn("superuser-revoked", AUDIT_WARNING)
        self.assertIn("superuser-granted", NOTIFY_ACTIVITY)
        self.assertIn("superuser-revoked", NOTIFY_ACTIVITY)

    def test_rate_limit_audit_classification(self) -> None:
        self.assertNotIn("rate-limit", AUDIT_WARNING)
        self.assertNotIn("rate-limit", NOTIFY_ACTIVITY)

    def test_user_agent_display_empty(self) -> None:
        audit = AuditLog(user_agent="")
        self.assertEqual(audit.get_user_agent_display(), "")

    def test_user_agent_display(self) -> None:
        audit = AuditLog(user_agent="PC / Linux / Chrome 120.0.0")
        self.assertEqual(audit.get_user_agent_display(), "PC / Linux / Chrome 120.0.0")

    def test_user_agent_display_localizes_first_part_via_mapping(self) -> None:
        with mock.patch.dict(
            "weblate.accounts.models.USER_AGENT_DEVICE_TYPES",
            {"PC": "Translated PC"},
            clear=False,
        ):
            audit = AuditLog(user_agent="PC / Linux / Chrome 120.0.0")
            result = audit.get_user_agent_display()
            self.assertEqual(result, "Translated PC / Linux / Chrome 120.0.0")


class ListingColumnsValidationTestCase(SimpleTestCase):
    def test_valid(self) -> None:
        validate_listing_columns([])
        validate_listing_columns([column for column, _name in LISTING_COLUMN_CHOICES])

    def test_invalid(self) -> None:
        for value in (
            "comments",
            ["invalid"],
            ["comments", "comments"],
            ["comments"] * (MAX_LISTING_COLUMNS + 1),
            [["comments"]],
        ):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_listing_columns(value)


class AuditLogLoggingTestCase(TestCase):
    def test_request_actor_and_privacy(self) -> None:
        user = User.objects.create_user("target", "target@example.com")
        actor = User.objects.create_user("admin", "admin@example.com")
        request = RequestFactory().post("/", HTTP_USER_AGENT="Admin browser")
        request.user = actor
        audit = AuditLog.objects.create(user, request, "admin-locked")
        self.assertEqual(audit.params["username"], actor.username)
        self.assertIsNone(audit.address)
        self.assertEqual(audit.user_agent, "")

        request.user = user
        audit = AuditLog.objects.create(user, request, "password")
        self.assertNotIn("username", audit.params)
        self.assertEqual(audit.address, "127.0.0.1")
        self.assertEqual(audit.user_agent, "Other / Other / Other")

        request.user = AnonymousUser()
        audit = AuditLog.objects.create(user, request, "reset-request")
        self.assertNotIn("username", audit.params)
        self.assertEqual(audit.address, "127.0.0.1")

        audit = AuditLog.objects.create(user, None, "disabled-expiry")
        self.assertNotIn("username", audit.params)

    def test_explicit_actor_and_existing_username(self) -> None:
        user = User.objects.create_user("target", "target@example.com")
        actor = User.objects.create_user("inviter", "inviter@example.com")
        request = RequestFactory().post("/")
        request.user = user
        audit = AuditLog.objects.create(user, request, "superuser-granted", actor=actor)
        self.assertEqual(audit.params["username"], actor.username)
        audit = AuditLog.objects.create(
            user, request, "accepted", username=actor.username
        )
        self.assertEqual(audit.params["username"], actor.username)

    def test_authentication_events_do_not_disclose_request_user(self) -> None:
        user = User.objects.create_user("target", "target@example.com")
        actor = User.objects.create_user("requester", "requester@example.com")
        request = RequestFactory().post("/")
        request.user = actor
        for activity in ("connect", "register", "failed-auth", "reset-request"):
            with self.subTest(activity=activity):
                audit = AuditLog.objects.create(user, request, activity)
                self.assertNotIn("username", audit.params)
                self.assertNotIn("requester", str(audit.get_extra_message()))

    def test_actor_in_notification(self) -> None:
        user = User.objects.create_user("target", "target@example.com")
        user.profile.language = "en"
        user.profile.save(update_fields=["language"])
        actor = User.objects.create_user("admin", "admin@example.com")
        audit = AuditLog.objects.create(user, None, "superuser-granted", actor=actor)
        with override("cs"):
            notify_auditlog(audit.pk, user.email)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("admin", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].body.count("Triggered by"), 1)

    def test_notification_log_omits_ip_address(self) -> None:
        user = User.objects.create_user("target", "target@example.com")
        request = RequestFactory().post("/", REMOTE_ADDR="192.0.2.10")
        request.user = user
        audit = AuditLog.objects.create(user, request, "connect")
        self.assertEqual(audit.address, "192.0.2.10")
        with self.assertLogs("weblate", "INFO") as logs:
            notify_auditlog(audit.pk, user.email)
        output = "\n".join(logs.output)
        self.assertIn("sending notification account_activity on connect to", output)
        self.assertNotIn("192.0.2.10", output)

    def test_sitewide_team_add_logged(self) -> None:
        user = User.objects.create_user(
            username="audit-user",
            email="audit-user@example.com",
        )

        with self.assertLogs("weblate.audit", level="INFO") as captured:
            AuditLog.objects.create(
                user, None, "sitewide-team-add", team="Users", username="admin"
            )

        self.assertTrue(
            any("audit[sitewide-team-add]" in entry for entry in captured.output)
        )


class RemovedAccountAuditTestCase(TestCase):
    def setUp(self) -> None:
        self.email = "Removed.User@example.com"
        self.user = User.objects.create_user(
            username="removed-user",
            email=self.email,
        )

    def test_removed_email_is_retained(self) -> None:
        remove_user(self.user, None)

        self.user.refresh_from_db()
        self.assertNotEqual(self.user.email, self.email)
        audit = self.user.auditlog_set.get(activity="removed")
        self.assertEqual(audit.params["email"], self.email)
        self.assertTrue(
            AuditLog.objects.filter(
                activity="removed", params__email__iexact=self.email.upper()
            ).exists()
        )

    def test_removed_profile_drops_contact_and_commit_email(self) -> None:
        profile = self.user.profile
        profile.contact = "https://example.org/contact"
        profile.commit_email = "private@example.org"
        profile.save(update_fields=["contact", "commit_email"])

        remove_user(self.user, None)

        profile.refresh_from_db()
        self.assertEqual(profile.contact, "")
        self.assertEqual(profile.commit_email, "")
        self.assertNotEqual(profile.get_commit_email(), "private@example.org")

    def test_removed_profile_resets_preferences(self) -> None:
        profile = self.user.profile
        profile.language = "cs"
        profile.languages.add(Language.objects.get(code="cs"))
        profile.secondary_languages.add(Language.objects.get(code="de"))
        profile.dashboard_component_list = ComponentList.objects.create(
            name="Personal", slug="personal"
        )
        profile.editor_link = "https://example.org/private"
        profile.special_chars = "áé"
        profile.listing_columns = []
        profile.last_2fa = "totp"
        profile.translated = 17
        profile.save()

        remove_user(self.user, None)

        profile.refresh_from_db()
        self.assertEqual(profile.translated, 17)
        self.assertEqual(profile.language, "")
        self.assertFalse(profile.languages.exists())
        self.assertFalse(profile.secondary_languages.exists())
        self.assertIsNone(profile.dashboard_component_list_id)
        self.assertEqual(profile.editor_link, "")
        self.assertEqual(profile.special_chars, "")
        self.assertEqual(profile.listing_columns, Profile().listing_columns)
        self.assertEqual(profile.last_2fa, "")

    def test_removal_without_profile(self) -> None:
        self.user.profile.delete()
        self.user.savedsearch_set.create(name="Private", query="state:empty")
        remove_user(self.user, None)
        self.assertFalse(self.user.savedsearch_set.exists())
        self.assertTrue(self.user.is_anonymized)

    def test_removal_clears_second_factors(self) -> None:
        TOTPDevice.objects.create(user=self.user, confirmed=True)
        TOTPDevice.objects.create(user=self.user, confirmed=False)
        device = StaticDevice.objects.create(user=self.user)
        token = StaticToken.objects.create(device=device, token="example")
        credential = WebAuthnCredential.objects.create(user=self.user)
        attestation = WebAuthnAttestation.objects.create(
            credential=credential, fmt="none", data=b"test", client_data_json=b"{}"
        )
        WebAuthnUserHandle.objects.create(user=self.user, handle_hex="ab" * 64)
        other = User.objects.create_user("other-device-owner")
        preserved = TOTPDevice.objects.create(user=other)

        remove_user(self.user, None)

        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())
        self.assertFalse(StaticDevice.objects.filter(user=self.user).exists())
        self.assertFalse(StaticToken.objects.filter(pk=token.pk).exists())
        self.assertFalse(WebAuthnCredential.objects.filter(user=self.user).exists())
        self.assertFalse(WebAuthnAttestation.objects.filter(pk=attestation.pk).exists())
        self.assertFalse(WebAuthnUserHandle.objects.filter(user=self.user).exists())
        preserved.refresh_from_db()

    def test_removal_only_clears_incoming_invitations(self) -> None:
        team = Group.objects.create(name="Test invitations")
        other = User.objects.create_user("other-invitee")
        incoming = Invitation.objects.create(author=other, user=self.user, group=team)
        outgoing = Invitation.objects.create(author=self.user, user=other, group=team)

        remove_user(self.user, None)

        self.assertFalse(Invitation.objects.filter(pk=incoming.pk).exists())
        outgoing.refresh_from_db()

    def test_other_removal_activity_does_not_retain_email(self) -> None:
        remove_user(self.user, None, activity="token-removed", project="Test")

        audit = self.user.auditlog_set.get(activity="token-removed")
        self.assertNotIn("email", audit.params)

    def test_admin_search_finds_removed_email(self) -> None:
        remove_user(self.user, None)
        audit = self.user.auditlog_set.get(activity="removed")
        model_admin = AuditLogAdmin(AuditLog, AdminSite())

        result, _ = model_admin.get_search_results(
            RequestFactory().get("/"),
            AuditLog.objects.filter(activity="removed"),
            self.email.lower(),
        )

        self.assertSequenceEqual(list(result), [audit])


class ProfileCommitNameTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="testuser",
            full_name="Test User",
            email="test@example.com",
        )
        self.profile = self.user.profile

    @override_settings(
        PRIVATE_COMMIT_EMAIL_TEMPLATE=defaults.DEFAULT_PRIVATE_COMMIT_EMAIL_TEMPLATE,
        PRIVATE_COMMIT_NAME_TEMPLATE=defaults.DEFAULT_PRIVATE_COMMIT_NAME_TEMPLATE,
        PRIVATE_COMMIT_EMAIL_OPT_IN=False,
        PRIVATE_COMMIT_NAME_OPT_IN=False,
        SITE_TITLE="WeblateTest",
        SITE_DOMAIN="weblate.test",
    )
    def test_default_private_identities(self) -> None:
        email = f"user-{self.user.pk}@users.noreply.weblate.test"
        name = f"WeblateTest user {self.user.pk}"
        for username in ("testuser", "renamed-user"):
            with self.subTest(username=username):
                self.user.username = username
                self.assertEqual(self.profile.get_commit_email(), email)
                self.assertEqual(self.profile.get_commit_name(), name)
        other = User.objects.create_user(username="other-user")
        self.assertNotEqual(other.profile.get_commit_email(), email)
        self.assertNotEqual(other.profile.get_commit_name(), name)

    @override_settings(PRIVATE_COMMIT_EMAIL_OPT_IN=True)
    def test_default_public_email(self) -> None:
        self.assertEqual(self.profile.get_commit_email(), self.user.email)

    @override_settings(
        PRIVATE_COMMIT_EMAIL_TEMPLATE="user-{user_id}@users.noreply.example.com",
        PRIVATE_COMMIT_EMAIL_OPT_IN=False,
    )
    def test_explicit_commit_email_preserved(self) -> None:
        self.profile.commit_email = "previous@users.noreply.example.com"
        self.assertEqual(
            self.profile.get_commit_email(), "previous@users.noreply.example.com"
        )

    def test_saved_commit_email_choices(self) -> None:
        for opt_in in (True, False):
            for template in ("user-{user_id}@users.noreply.example.com", ""):
                for saved in (
                    "previous@users.noreply.example.com",
                    self.user.email,
                    "",
                ):
                    with (
                        self.subTest(opt_in=opt_in, template=template, saved=saved),
                        override_settings(
                            PRIVATE_COMMIT_EMAIL_OPT_IN=opt_in,
                            PRIVATE_COMMIT_EMAIL_TEMPLATE=template,
                        ),
                    ):
                        self.profile.commit_email = saved
                        choices = self.profile.get_commit_email_choices()
                        values = [value for value, _label in choices]
                        self.assertEqual(values.count(saved), 1)
                        self.assertEqual(values[0], "")
                        self.assertEqual(values[1:], sorted(set(values[1:])))
                        if template and not opt_in:
                            self.assertEqual(
                                choices[0][1], self.profile.get_site_commit_email()
                            )
                        else:
                            self.assertEqual(
                                choices[0][1], "Use account e-mail address"
                            )

    @override_settings(
        PRIVATE_COMMIT_EMAIL_TEMPLATE="", PRIVATE_COMMIT_EMAIL_OPT_IN=False
    )
    def test_blank_private_email_fallback(self) -> None:
        self.assertEqual(self.profile.get_commit_email(), self.user.email)

    @override_settings(PRIVATE_COMMIT_EMAIL_OPT_IN=False)
    def test_bot_email_remains_public(self) -> None:
        self.user.is_bot = True
        self.assertEqual(self.profile.get_commit_email(), self.user.email)

    @override_settings(
        PRIVATE_COMMIT_NAME_TEMPLATE="{site_title} user {user_id} from {site_domain}",
        SITE_TITLE="WeblateTest",
        SITE_DOMAIN="weblate.test:8080",
    )
    def test_get_site_commit_name(self) -> None:
        name = self.profile.get_site_commit_name()
        self.assertEqual(name, f"WeblateTest user {self.user.pk} from weblate.test")

    @override_settings(
        PRIVATE_COMMIT_NAME_TEMPLATE="Anonymous {username}",
        PRIVATE_COMMIT_NAME_OPT_IN=False,
    )
    def test_get_commit_name_default_private(self) -> None:
        self.profile.commit_name = Profile.CommitNameChoices.DEFAULT
        self.assertEqual(self.profile.get_commit_name(), "Anonymous testuser")

    @override_settings(
        PRIVATE_COMMIT_NAME_TEMPLATE="Anonymous {user_id}",
        PRIVATE_COMMIT_NAME_OPT_IN=True,
    )
    def test_get_commit_name_default_public(self) -> None:
        self.profile.commit_name = Profile.CommitNameChoices.DEFAULT
        self.assertEqual(self.profile.get_commit_name(), "Test User")

    def test_get_commit_name_explicit_public(self) -> None:
        self.profile.commit_name = Profile.CommitNameChoices.PUBLIC
        self.assertEqual(self.profile.get_commit_name(), "Test User")

    @override_settings(PRIVATE_COMMIT_NAME_TEMPLATE="Hidden Name")
    def test_get_commit_name_explicit_private(self) -> None:
        self.profile.commit_name = Profile.CommitNameChoices.PRIVATE
        self.assertEqual(self.profile.get_commit_name(), "Hidden Name")

    @override_settings(
        PRIVATE_COMMIT_NAME_TEMPLATE="Anon",
        PRIVATE_COMMIT_NAME_OPT_IN=False,
    )
    def test_bot_naming_remains_visible(self) -> None:
        self.user.is_bot = True
        self.user.save()
        self.profile.commit_name = Profile.CommitNameChoices.DEFAULT
        self.assertEqual(self.profile.get_commit_name(), "Test User")

    @override_settings(
        PRIVATE_COMMIT_NAME_TEMPLATE="Hidden",
        PRIVATE_COMMIT_NAME_OPT_IN=True,
    )
    def test_get_commit_name_explicit_private_ignores_global_public(self) -> None:
        self.profile.commit_name = Profile.CommitNameChoices.PRIVATE
        self.assertEqual(self.profile.get_commit_name(), "Hidden")

    @override_settings(
        PRIVATE_COMMIT_NAME_TEMPLATE="",
        PRIVATE_COMMIT_NAME_OPT_IN=False,
    )
    def test_get_commit_name_empty_template_fallback(self) -> None:
        self.profile.commit_name = Profile.CommitNameChoices.PRIVATE
        self.assertEqual(self.profile.get_commit_name(), "Test User")


class ProfileTMTestCase(TestCase):
    @override_settings(DEFAULT_AUTOCLEAN_TM=True)
    def test_default_tm_with_autoclean(self) -> None:
        """Test that TM is disabled by default when autoclean is on."""
        user = User.objects.create_user(username="testautoclean")
        user.refresh_from_db()
        self.assertFalse(user.profile.contribute_personal_tm)

    @override_settings(DEFAULT_AUTOCLEAN_TM=False)
    def test_default_tm_without_autoclean(self) -> None:
        """Test that TM is enabled by default when autoclean is off."""
        user = User.objects.create_user(username="testnoautoclean")
        user.refresh_from_db()
        self.assertTrue(user.profile.contribute_personal_tm)
