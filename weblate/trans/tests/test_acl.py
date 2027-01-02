# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for ACL management."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext, modify_settings, override_settings
from django.urls import reverse
from django.utils import timezone
from lxml.html import fromstring
from social_django.models import UserSocialAuth

from weblate.accounts.forms import UserManageForm
from weblate.accounts.models import VerifiedEmail
from weblate.auth.data import SELECTION_ALL
from weblate.auth.forms import AdminInviteUserForm, InviteEmailForm, InviteUserForm
from weblate.auth.models import (
    Group,
    Invitation,
    InvitationBlockedAdminError,
    Permission,
    Role,
    TeamMembership,
    User,
    get_anonymous,
)
from weblate.lang.forms import LimitLanguagesField, validate_language_code
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.forms import (
    ChangesForm,
    ProjectFilterForm,
    ProjectUserGroupForm,
    UserAddTeamForm,
    UserBlockForm,
)
from weblate.trans.models import Change, Comment, Project, Suggestion
from weblate.trans.tasks import (
    cleanup_user_contributions as cleanup_user_contributions_task,
)
from weblate.trans.tasks import (
    revert_user_edits as revert_user_edits_task,
)
from weblate.trans.tests.test_views import FixtureTestCase, RegistrationTestMixin
from weblate.trans.tests.utils import enable_login_required_settings
from weblate.utils.forms import UserField
from weblate.utils.pii import mask_email
from weblate.utils.state import STATE_APPROVED, STATE_EMPTY, STATE_TRANSLATED
from weblate.utils.stats import TranslationStats

if TYPE_CHECKING:
    from collections.abc import Generator

    from django.db.models import QuerySet

    from weblate.accounts.models import AuditLog
    from weblate.trans.models import Component, Translation, Unit


class ACLTest(FixtureTestCase, RegistrationTestMixin):
    def setUp(self) -> None:
        super().setUp()
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        self.access_url = reverse("manage-access", kwargs=self.kw_project)
        self.translate_url = reverse("translate", kwargs=self.kw_translation)
        self.second_user = User.objects.create_user(
            "seconduser", "noreply@example.org", "testpassword"
        )
        self.admin_group = self.project.defined_groups.get(name="Administration")
        self.translate_group = self.project.defined_groups.get(name="Translate")

    def get_project_user_groups_url(self, user: User) -> str:
        return reverse(
            "js-project-user-groups",
            kwargs={**self.kw_project, "user_id": user.id},
        )

    def add_acl(self) -> None:
        """Add user to ACL."""
        self.project.add_user(self.user, "Translate")

    def test_email_shaped_username_does_not_capture_access_grant(self) -> None:
        address = "alice@corp.example"
        self.second_user.username = address
        self.second_user.save(update_fields=["username"])

        self.assertEqual(UserField().clean(address), self.second_user)

        owner = User.objects.create_user("alice", address, "testpassword")
        self.assertEqual(UserField().clean(address), owner)
        changes_form = ChangesForm(
            self.second_user,
            Change.objects.none,
            {"user": address, "exclude_user": address},
        )
        for field in ("user", "exclude_user"):
            cast("UserField", changes_form.fields[field]).allow_email = True
        self.assertTrue(changes_form.is_valid(), changes_form.errors)
        self.assertEqual(changes_form.cleaned_data["user"], self.second_user)
        self.assertEqual(changes_form.cleaned_data["exclude_user"], self.second_user)

        project_form = ProjectFilterForm(
            self.second_user, {"owned": address, "watched": address}
        )
        for field in ("owned", "watched"):
            cast("UserField", project_form.fields[field]).allow_email = True
        self.assertTrue(project_form.is_valid(), project_form.errors)
        self.assertEqual(project_form.cleaned_data["owned"], self.second_user)
        self.assertEqual(project_form.cleaned_data["watched"], self.second_user)

        add_form = UserAddTeamForm({"user": address}, team=self.translate_group)
        self.assertTrue(add_form.is_valid(), add_form.errors)
        self.assertEqual(add_form.cleaned_data["user"], owner)
        selected_form = UserAddTeamForm(
            {"user": address, "user_selected": "1"}, team=self.translate_group
        )
        self.assertTrue(selected_form.is_valid(), selected_form.errors)
        self.assertEqual(selected_form.cleaned_data["user"], self.second_user)
        invite_form = InviteUserForm(
            {
                "user": address,
                "group": self.translate_group.pk,
                "user_selected": "1",
            },
            project=self.project,
        )
        self.assertTrue(invite_form.is_valid(), invite_form.errors)
        self.assertEqual(invite_form.cleaned_data["user"], self.second_user)
        self.assertNotIn("user", InviteEmailForm(project=self.project).fields)
        self.assertNotIn("user", AdminInviteUserForm().fields)

        manage_form = UserManageForm({"user": address})
        self.assertTrue(manage_form.is_valid(), manage_form.errors)
        self.assertEqual(manage_form.cleaned_data["user"], self.second_user)
        block_form = UserBlockForm({"user": address})
        self.assertTrue(block_form.is_valid(), block_form.errors)
        self.assertEqual(block_form.cleaned_data["user"], self.second_user)
        inline_form = UserAddTeamForm(
            {"user": address, "add_user": "1"}, team=self.translate_group
        )
        self.assertTrue(inline_form.is_valid(), inline_form.errors)
        self.assertEqual(inline_form.cleaned_data["user"], self.second_user)

        owner.email = "other@corp.example"
        owner.save(update_fields=["email"])
        social = UserSocialAuth.objects.create(
            user=owner, provider="test", uid="verified-alice"
        )
        verified = VerifiedEmail.objects.create(
            social=social, email=address, is_deliverable=False
        )
        self.assertEqual(UserField().clean(address), self.second_user)
        verified.is_deliverable = True
        verified.save(update_fields=["is_deliverable"])
        self.assertEqual(UserField().clean(address), owner)
        secondary_form = ChangesForm(
            self.second_user, Change.objects.none, {"user": address}
        )
        cast("UserField", secondary_form.fields["user"]).allow_email = True
        self.assertTrue(secondary_form.is_valid(), secondary_form.errors)
        self.assertEqual(secondary_form.cleaned_data["user"], self.second_user)
        fallback_form = ChangesForm(
            self.second_user, Change.objects.none, {"user": owner.email}
        )
        cast("UserField", fallback_form.fields["user"]).allow_email = True
        self.assertTrue(fallback_form.is_valid(), fallback_form.errors)
        self.assertEqual(fallback_form.cleaned_data["user"], owner)

    def test_email_lookup_uses_ascii_case_folding(self) -> None:
        self.second_user.email = "USER@EXAMPLE.COM"
        self.second_user.save(update_fields=["email"])
        self.assertEqual(UserField().clean("user@example.com"), self.second_user)

        self.second_user.email = "user@domaın.example"
        self.second_user.save(update_fields=["email"])

        with self.assertRaisesMessage(ValidationError, "Could not find any such user"):
            UserField().clean("user@domain.example")

    def create_sitewide_project_group(self) -> Group:
        role = Role.objects.create(name="Site-wide user manager")
        role.permissions.add(Permission.objects.get(codename="user.edit"))
        group = Group.objects.create(name="Site-wide project team")
        group.roles.add(role)
        group.projects.add(self.project)
        return group

    def test_acl_denied(self) -> None:
        """No access to the project without ACL."""
        response = self.client.get(self.access_url)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(get_anonymous().can_access_project(self.project))

    def test_acl_disable(self) -> None:
        """Test disabling ACL."""
        response = self.client.get(self.access_url)
        self.assertEqual(response.status_code, 404)
        self.project.access_control = Project.ACCESS_PUBLIC
        self.project.save()
        self.assertTrue(get_anonymous().can_access_project(self.project))
        response = self.client.get(self.access_url)
        self.assertEqual(response.status_code, 403)
        response = self.client.get(self.translate_url)
        self.assertContains(response, ' name="save"')

    def test_anonymous_translate_view_checksum_access(self) -> None:
        self.project.access_control = Project.ACCESS_PUBLIC
        self.project.save()
        get_anonymous().clear_permissions_cache()
        unit = self.get_unit()

        response = self.client.get(self.translate_url, {"checksum": unit.checksum})

        self.assertContains(response, ' name="save"')

    def test_acl_protected(self) -> None:
        """Test ACL protected project."""
        response = self.client.get(self.access_url)
        self.assertEqual(response.status_code, 404)
        self.project.access_control = Project.ACCESS_PROTECTED
        self.project.save()
        self.assertTrue(get_anonymous().can_access_project(self.project))
        response = self.client.get(self.access_url)
        self.assertEqual(response.status_code, 403)
        response = self.client.get(self.translate_url)
        self.assertContains(
            response, "You do not have permission to save translations in this project."
        )

    def test_acl(self) -> None:
        """Regular user should not have access to user management."""
        self.add_acl()
        response = self.client.get(self.access_url)
        self.assertEqual(response.status_code, 403)

    def test_edit_acl(self) -> None:
        """Manager should have access to user management."""
        self.add_acl()
        self.make_manager()
        response = self.client.get(self.access_url)
        self.assertContains(response, "Users")

    def test_edit_acl_owner(self) -> None:
        """Owner should have access to user management."""
        self.add_acl()
        self.project.add_user(self.user, "Administration")
        response = self.client.get(self.access_url)
        self.assertContains(response, "Users")

    def test_edit_acl_user_group_form_is_lazy_loaded(self) -> None:
        """Project user team forms are not rendered in every user row."""
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Translate")
        form_url = self.get_project_user_groups_url(self.second_user)

        response = self.client.get(self.access_url)

        self.assertContains(response, form_url)
        self.assertContains(response, 'id="project-user-groups-modal"')
        self.assertContains(
            response,
            f'data-modal-title="Edit team membership for {self.second_user.username}"',
        )
        self.assertNotContains(response, f'id="edit_user_{self.second_user.id}"')
        self.assertNotContains(response, "project-membership-team-toggle")
        self.assertNotContains(
            response,
            f"id_user_{self.second_user.id}_limit_languages_{self.translate_group.pk}",
        )

    def test_edit_acl_user_group_form_fragment(self) -> None:
        """Project user team form is rendered by the JS endpoint."""
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Translate")

        response = self.client.get(self.get_project_user_groups_url(self.second_user))

        self.assertContains(response, self.second_user.username)
        self.assertContains(response, "project-membership-team-toggle")
        self.assertContains(
            response,
            f"id_user_{self.second_user.id}_limit_languages_{self.translate_group.pk}",
        )

    def test_edit_acl_user_group_form_fragment_denied(self) -> None:
        """Regular project users can not load team management forms."""
        self.add_acl()
        self.project.add_user(self.second_user, "Translate")

        response = self.client.get(self.get_project_user_groups_url(self.second_user))

        self.assertEqual(response.status_code, 403)

    def test_edit_acl_user_group_form_fragment_project_scope(self) -> None:
        """Team management form is available only for project users."""
        self.project.add_user(self.user, "Administration")
        outside_user = User.objects.create_user(
            "outsideuser", "outside@example.org", "testpassword"
        )

        response = self.client.get(self.get_project_user_groups_url(outside_user))

        self.assertEqual(response.status_code, 404)

    @override_settings(DEFAULT_PAGE_LIMIT=10)
    def test_edit_acl_users_pagination(self) -> None:
        """Project user list should be paginated."""
        self.project.add_user(self.user, "Administration")
        users = []
        for idx in range(11):
            user = User.objects.create_user(
                f"acl-page-{idx:02d}",
                f"acl-page-{idx:02d}@example.org",
                "testpassword",
            )
            self.project.add_user(user, "Translate")
            users.append(user)

        response = self.client.get(self.access_url)

        current_users = (
            fromstring(response.content).get_element_by_id("users").text_content()
        )
        self.assertIn("acl-page-00", current_users)
        self.assertIn("acl-page-09", current_users)
        self.assertNotIn("acl-page-10", current_users)
        self.assertNotContains(response, f"edit_user_{users[10].id}")
        self.assertContains(response, "?page=2&amp;limit=10#users")

        response = self.client.get(f"{self.access_url}?page=2")

        current_users = (
            fromstring(response.content).get_element_by_id("users").text_content()
        )
        self.assertIn("acl-page-10", current_users)
        self.assertIn(self.user.username, current_users)
        self.assertNotIn("acl-page-00", current_users)

    def add_user(self) -> None:
        self.add_acl()
        self.project.add_user(self.user, "Administration")

        # Add user
        response = self.client.post(
            reverse("add-user", kwargs=self.kw_project),
            {"user": self.second_user.username, "group": self.admin_group.pk},
        )
        self.assertRedirects(response, self.access_url)

        # Ensure user is now listed
        response = self.client.get(self.access_url)
        self.assertContains(response, self.second_user.username)

        # Accept invitation
        invitation = Invitation.objects.get()
        invitation.accept(None, self.second_user)
        self.assertTrue(
            self.second_user.profile.watched.filter(pk=self.project.pk).exists()
        )

        # Ensure user is now listed
        response = self.client.get(self.access_url)
        self.assertContains(response, self.second_user.username)
        invitation_audit = self.second_user.auditlog_set.get(activity="invited")
        self.assertIsNone(invitation_audit.address)

    def test_invite_invalid(self) -> None:
        """Test inviting invalid form."""
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {"email": "invalid", "group": self.admin_group.pk},
            follow=True,
        )
        self.assertContains(response, "Enter a valid e-mail address.")

    def test_invite_existing(self) -> None:
        """Test inviting existing user."""
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {"email": self.user.email, "group": self.admin_group.pk},
            follow=True,
        )
        self.assertContains(response, "User invitation e-mail was sent.")
        invitation = Invitation.objects.get()
        # Ensure invitation was mapped to existing user
        self.assertEqual(invitation.user, self.user)

        # check change display is user's username
        change = Project.objects.get(pk=self.project.pk).change_set.get(
            action=ActionEvents.INVITE_USER
        )
        self.assertEqual(
            change.get_details_display(viewer=self.user), self.user.username
        )

    def test_invite_forms_limit_language_fields(self) -> None:
        """User additions and new-user invitations can specify language limits."""
        self.project.add_user(self.user, "Administration")
        response = self.client.get(self.access_url)

        self.assertEqual(
            list(response.context["invite_user_form"].fields),
            ["user", "group", "user_selected", "limit_languages"],
        )
        self.assertEqual(
            list(response.context["invite_email_form"].fields),
            ["email", "username", "full_name", "group", "limit_languages"],
        )
        self.assertEqual(
            list(response.context["bulk_invite_form"].fields),
            ["group", "emails", "limit_languages"],
        )
        self.assertContains(response, "id_project_add_user_limit_languages")
        self.assertContains(response, "id_project_invite_limit_languages")
        self.assertContains(response, "id_project_bulk_invite_limit_languages")

    def test_invite_forms_exclude_sitewide_project_group(self) -> None:
        self.project.add_user(self.user, "Administration")
        group = self.create_sitewide_project_group()

        response = self.client.get(self.access_url)

        for context_name in (
            "invite_user_form",
            "invite_email_form",
            "bulk_invite_form",
        ):
            self.assertNotIn(
                group,
                response.context[context_name].fields["group"].queryset,
            )

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_invite_forms_reject_sitewide_project_group(self) -> None:
        self.project.add_user(self.user, "Administration")
        group = self.create_sitewide_project_group()

        requests = (
            (
                "add-user",
                {"user": self.second_user.username, "group": group.pk},
            ),
            (
                "invite-user",
                {"email": "single@example.com", "group": group.pk},
            ),
            (
                "invite-user",
                {"emails": "bulk@example.com", "group": group.pk},
            ),
        )
        for view_name, data in requests:
            response = self.client.post(
                reverse(view_name, kwargs=self.kw_project), data
            )
            self.assertRedirects(response, self.access_url)
            self.assertFalse(Invitation.objects.exists())
            self.assertFalse(group.memberships.exists())

    def test_limit_languages_form_uses_model_validation(self) -> None:
        language = Language.objects.get(code="cs")
        field = LimitLanguagesField(Language.objects.filter(pk=language.pk))

        # ruff: ignore[private-member-access]
        language_code_field = Language._meta.get_field("code")
        with patch.object(language_code_field, "clean") as clean:
            validate_language_code(language.code)
        clean.assert_called_once_with(language.code, None)

        self.assertEqual(list(field.clean([language.code])), [language])
        for code in (
            "xx/test",
            "cs\x00",
        ):
            with self.assertRaises(ValidationError):
                field.clean([code])

    def test_add_user_limit_languages(self) -> None:
        """Existing-user invitations apply selected language limits."""
        self.add_acl()
        self.project.add_user(self.user, "Administration")
        czech = Language.objects.get(code="cs")
        response = self.client.post(
            reverse("add-user", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "group": self.translate_group.pk,
                "limit_languages": [czech.code],
            },
        )

        self.assertRedirects(response, self.access_url)
        invitation = Invitation.objects.get()
        self.assertEqual(
            list(invitation.limit_languages.values_list("code", flat=True)), ["cs"]
        )

        invitation.accept(None, self.second_user)
        membership = TeamMembership.objects.get(
            user=self.second_user, group=self.translate_group
        )
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["cs"]
        )

    def test_empty_invitation_limit_clears_membership_limit(self) -> None:
        """An invitation without limits makes the resulting membership unrestricted."""
        self.second_user.groups.add(self.translate_group)
        czech = Language.objects.get(code="cs")
        membership = TeamMembership.objects.get(
            user=self.second_user, group=self.translate_group
        )
        membership.limit_languages.set([czech])
        invitation = Invitation.objects.create(
            author=self.user, user=self.second_user, group=self.translate_group
        )

        invitation.accept(None, self.second_user)

        membership.refresh_from_db()
        self.assertFalse(membership.limit_languages.exists())

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_invite_user_limit_languages(self) -> None:
        """Single new-user invitation applies selected language limits."""
        self.project.add_user(self.user, "Administration")
        czech = Language.objects.get(code="cs")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "email": "limited@example.com",
                "group": self.translate_group.pk,
                "limit_languages": [czech.code],
            },
            follow=True,
        )

        self.assertContains(response, "User invitation e-mail was sent.")
        invitation = Invitation.objects.get()
        self.assertEqual(
            list(invitation.limit_languages.values_list("code", flat=True)), ["cs"]
        )

        response = self.client.get(self.access_url)
        self.assertContains(response, "(cs)")

        invited_user = User.objects.create_user(
            "limited", "limited@example.com", "testpassword"
        )
        invitation.accept(None, invited_user)
        membership = TeamMembership.objects.get(
            user=invited_user, group=self.translate_group
        )
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["cs"]
        )

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_bulk_invite_user_limit_languages(self) -> None:
        """Bulk new-user invitations apply selected language limits."""
        self.project.add_user(self.user, "Administration")
        czech = Language.objects.get(code="cs")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": "bulk-limited@example.com another-limited@example.com",
                "group": self.translate_group.pk,
                "limit_languages": [czech.code],
            },
            follow=True,
        )

        self.assertContains(response, "2 invitation e-mails were sent.")
        self.assertEqual(Invitation.objects.count(), 2)
        for invitation in Invitation.objects.all():
            self.assertEqual(
                list(invitation.limit_languages.values_list("code", flat=True)), ["cs"]
            )

        invitation = Invitation.objects.get(email="bulk-limited@example.com")
        invited_user = User.objects.create_user(
            "bulk-limited", "bulk-limited@example.com", "testpassword"
        )
        invitation.accept(None, invited_user)
        membership = TeamMembership.objects.get(
            user=invited_user, group=self.translate_group
        )
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["cs"]
        )

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_bulk_invite_user(self) -> None:
        """Bulk invite creates invitations and skips invalid addresses."""
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": (
                    f"{self.user.email}\n"
                    "new@example.com invalid-address new@example.com"
                ),
                "group": self.admin_group.pk,
            },
            follow=True,
        )
        self.assertContains(response, "2 invitation e-mails were sent.")
        self.assertContains(response, "Skipped 2 addresses")
        self.assertContains(response, "invalid-address: Enter a valid e-mail address.")
        self.assertContains(
            response, "new@example.com: duplicate address in the submission"
        )
        self.assertEqual(Invitation.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 2)

        invitation = Invitation.objects.get(user=self.user)
        self.assertEqual(invitation.group, self.admin_group)

        change = Project.objects.get(pk=self.project.pk).change_set.filter(
            action=ActionEvents.INVITE_USER
        )
        self.assertEqual(change.count(), 2)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_bulk_invite_skips_pending_invitation(self) -> None:
        """Bulk invite skips equivalent pending invitations."""
        self.project.add_user(self.user, "Administration")
        self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {"email": "existing@example.com", "group": self.admin_group.pk},
            follow=True,
        )
        mail.outbox = []

        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": "existing@example.com another@example.com",
                "group": self.admin_group.pk,
            },
            follow=True,
        )

        self.assertContains(response, "1 invitation e-mail was sent.")
        self.assertContains(
            response, "existing@example.com: pending invitation already exists"
        )
        self.assertEqual(Invitation.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_bulk_invite_keeps_ambiguous_verified_email_email_based(self) -> None:
        """Bulk invite does not bind ambiguous verified e-mails to one user."""
        self.project.add_user(self.user, "Administration")
        first_user = User.objects.create_user(
            "verified-one", "verified-one@example.org", "testpassword"
        )
        second_user = User.objects.create_user(
            "verified-two", "verified-two@example.net", "testpassword"
        )
        first_social = UserSocialAuth.objects.create(
            user=first_user, provider="github", uid="verified-one", id_key="id"
        )
        second_social = UserSocialAuth.objects.create(
            user=second_user, provider="gitlab", uid="verified-two", id_key="id"
        )
        VerifiedEmail.objects.create(
            social=first_social, email="shared-verified@example.com"
        )
        VerifiedEmail.objects.create(
            social=second_social, email="shared-verified@example.com"
        )

        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": "shared-verified@example.com",
                "group": self.admin_group.pk,
            },
            follow=True,
        )

        self.assertContains(response, "1 invitation e-mail was sent.")
        invitation = Invitation.objects.get()
        self.assertIsNone(invitation.user)
        self.assertEqual(invitation.email, "shared-verified@example.com")

    @override_settings(
        REGISTRATION_OPEN=True,
        REGISTRATION_CAPTCHA=False,
        REGISTRATION_EMAIL_MATCH=r"^allowed@example\.com$",
    )
    def test_bulk_invite_uses_weblate_email_validation(self) -> None:
        """Bulk invite reuses the same e-mail validation as single invite."""
        self.project.add_user(self.user, "Administration")

        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": "blocked@example.com",
                "group": self.admin_group.pk,
            },
            follow=True,
        )

        self.assertContains(response, "No invitations were created.")
        self.assertContains(
            response, "blocked@example.com: This e-mail address is disallowed."
        )
        self.assertEqual(Invitation.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_bulk_invite_clears_email_when_verified_user_resolved(self) -> None:
        """Bulk invite keeps user-bound invitations in the expected either/or state."""
        self.project.add_user(self.user, "Administration")
        invited_user = User.objects.create_user(
            "verified-match", "primary@example.org", "testpassword"
        )
        social = UserSocialAuth.objects.create(
            user=invited_user, provider="github", uid="verified-match", id_key="id"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@example.com")

        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": "secondary@example.com",
                "group": self.admin_group.pk,
            },
            follow=True,
        )

        self.assertContains(response, "1 invitation e-mail was sent.")
        invitation = Invitation.objects.get()
        self.assertEqual(invitation.user, invited_user)
        self.assertEqual(invitation.email, "")

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_bulk_invite_skips_second_address_for_same_resolved_user(self) -> None:
        """Bulk invite avoids duplicate invitations for one resolved account."""
        self.project.add_user(self.user, "Administration")
        invited_user = User.objects.create_user(
            "same-user", "primary@example.org", "testpassword"
        )
        social = UserSocialAuth.objects.create(
            user=invited_user, provider="github", uid="same-user", id_key="id"
        )
        VerifiedEmail.objects.create(social=social, email="secondary@example.com")

        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {
                "emails": "primary@example.org secondary@example.com",
                "group": self.admin_group.pk,
            },
            follow=True,
        )

        self.assertContains(response, "1 invitation e-mail was sent.")
        self.assertContains(
            response, "secondary@example.com: pending invitation already exists"
        )
        self.assertEqual(Invitation.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        invitation = Invitation.objects.get()
        self.assertEqual(invitation.user, invited_user)
        self.assertEqual(invitation.email, "")

    @override_settings(REGISTRATION_OPEN=False, REGISTRATION_CAPTCHA=False)
    def test_invite_user_closed(self) -> None:
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {"email": "user@example.com", "group": self.admin_group.pk},
            follow=True,
        )
        self.assertEqual(response.status_code, 403)

        # It should work for the superuser
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {"email": "user@example.com", "group": self.admin_group.pk},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

    @override_settings(REGISTRATION_OPEN=True, REGISTRATION_CAPTCHA=False)
    def test_invite_user_open(self) -> None:
        """Test inviting user."""
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("invite-user", kwargs=self.kw_project),
            {"email": "user@example.com", "group": self.admin_group.pk},
            follow=True,
        )
        # Ensure user invitation is now listed
        self.assertContains(response, "user@example.com")
        self.assertNotContains(response, "example-username")
        # Check invitation mail
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            "[Weblate] testuser has invited you to join the Test project",
        )
        mail.outbox = []

        # Check change display is user's email masked
        change = Project.objects.get(pk=self.project.pk).change_set.get(
            action=ActionEvents.INVITE_USER
        )
        self.assertEqual(
            change.get_details_display(viewer=self.user), mask_email("user@example.com")
        )

        self.assertEqual(Invitation.objects.count(), 1)

        invitation = Invitation.objects.get()

        # Resend invitation
        response = self.client.post(
            invitation.get_absolute_url(),
            {"action": "resend"},
            follow=True,
        )
        # Check invitation mail
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            "[Weblate] testuser has invited you to join the Test project",
        )
        mail.outbox = []

        user_client = self.client_class()

        # Follow the invitation list
        response = user_client.get(invitation.get_absolute_url(), follow=True)
        self.assertRedirects(response, reverse("register"))
        self.assertContains(response, "user@example.com")
        self.assertContains(response, "You were invited")

        # Perform registration
        with self.captureOnCommitCallbacks(execute=True):
            response = user_client.post(
                reverse("register"),
                {
                    "email": "user@example.com",
                    "username": "example-username",
                    "fullname": "name",
                },
                follow=True,
            )
        url = self.assert_registration_mailbox()
        response = self.confirm_registration_url(url, user_client, follow=True)

        # Accept terms if using legal
        if "weblate.legal.pipeline.tos_confirm" in settings.SOCIAL_AUTH_PIPELINE:
            response = self.confirm_tos(user_client, response)

        self.assertRedirects(response, reverse("password"))

        # Verify user was added
        response = self.client.get(self.access_url)
        self.assertContains(response, "example-username")

        user = User.objects.get(username="example-username")
        self.assertTrue(user.profile.watched.filter(pk=self.project.pk).exists())

        # Inspect audit log
        audit: AuditLog | None = None
        for current in user.auditlog_set.filter(activity="team-add"):
            if current.params["team"] == "Administration":
                audit = current
                break

        self.assertIsNotNone(
            audit, "Audit log entry for adding to the Administration team not found"
        )
        self.assertEqual(cast("AuditLog", audit).params["username"], self.user.username)

    def remove_user(self) -> None:
        # Remove user
        response = self.client.post(
            reverse("delete-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )
        self.assertRedirects(response, self.access_url)

        # Ensure user is now not listed
        response = self.client.get(self.access_url)
        users = fromstring(response.content).get_element_by_id("users")
        self.assertNotIn(self.second_user.username, users.text_content())
        self.assertNotContains(response, self.second_user.email)

    def test_add_acl(self) -> None:
        """Adding and removing users from the ACL project."""
        self.add_user()
        self.remove_user()

    def test_add_owner(self) -> None:
        """Adding and removing owners from the ACL project."""
        self.add_user()
        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.admin_group.pk],
            },
        )
        self.assertTrue(
            User.objects.all_admins(self.project)
            .filter(username=self.second_user.username)
            .exists()
        )
        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
            },
        )
        # check group name is included in change details
        change = Project.objects.get(pk=self.project.pk).change_set.get(
            action=ActionEvents.ADD_USER
        )
        self.assertIn(
            self.translate_group.name, change.get_details_display(viewer=self.user)
        )

        self.assertFalse(
            User.objects.all_admins(self.project)
            .filter(username=self.second_user.username)
            .exists()
        )
        self.remove_user()

    def test_set_group_limit_languages(self) -> None:
        """Editing ACL groups can set per-membership language limits."""
        self.add_user()
        czech = Language.objects.get(code="cs")
        german = Language.objects.get(code="de")
        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
                f"limit_languages_{self.translate_group.pk}": [czech.code],
            },
        )

        membership = TeamMembership.objects.get(
            user=self.second_user, group=self.translate_group
        )
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["cs"]
        )

        response = self.client.get(self.access_url)
        self.assertContains(response, str(self.translate_group))
        self.assertInHTML(
            f'<span class="badge text-bg-secondary">{self.translate_group} (cs)</span>',
            response.content.decode(),
        )

        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
                f"limit_languages_{self.translate_group.pk}": [german.code],
            },
        )
        membership.refresh_from_db()
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["de"]
        )
        change = Project.objects.get(pk=self.project.pk).change_set.get(
            action=ActionEvents.USER_ACCESS_CHANGE
        )
        self.assertEqual(
            change.get_details_display(viewer=self.user),
            f"{self.second_user.username} ({self.translate_group.name})",
        )
        self.assertEqual(change.details["previous_limit_languages"], ["cs"])
        self.assertEqual(change.details["limit_languages"], ["de"])
        audit = self.second_user.auditlog_set.get(activity="team-change")
        self.assertEqual(audit.params["team"], self.translate_group.name)
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertEqual(audit.params["previous_limit_languages"], ["cs"])
        self.assertEqual(audit.params["limit_languages"], ["de"])

        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
                f"limit_languages_{self.translate_group.pk}": [german.code],
            },
        )
        self.assertEqual(
            Project.objects.get(pk=self.project.pk)
            .change_set.filter(action=ActionEvents.USER_ACCESS_CHANGE)
            .count(),
            1,
        )

    def test_set_group_keeps_limit_language_missing_in_project(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Translate")
        french = Language.objects.get(code="fr")
        self.assertNotIn(french, self.project.languages)
        membership = TeamMembership.objects.get(
            user=self.second_user, group=self.translate_group
        )
        membership.limit_languages.set([french])
        field_name = f"limit_languages_{self.translate_group.pk}"

        response = self.client.get(self.get_project_user_groups_url(self.second_user))
        field = response.context["form"][field_name]
        self.assertEqual(field.value(), ["fr"])
        self.assertContains(response, '<option value="fr" selected>')

        response = self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
                field_name: field.value(),
            },
        )
        self.assertRedirects(response, self.access_url)
        self.assertEqual(
            list(membership.limit_languages.values_list("code", flat=True)), ["fr"]
        )
        self.assertFalse(
            self.project.change_set.filter(
                action=ActionEvents.USER_ACCESS_CHANGE
            ).exists()
        )

    def test_team_form_limit_language_missing_in_project(self) -> None:
        self.project.add_user(self.second_user, "Translate")
        french = Language.objects.get(code="fr")
        data = {"user": self.second_user.username, "limit_languages": [french.code]}
        form = UserAddTeamForm(data, team=self.translate_group)
        self.assertFalse(form.is_valid())
        self.assertIn("limit_languages", form.errors)

        TeamMembership.objects.get(
            user=self.second_user, group=self.translate_group
        ).limit_languages.set([french])
        form = UserAddTeamForm(data, team=self.translate_group)
        self.assertTrue(form.is_valid(), form.errors)

        other_team_form = UserAddTeamForm(data, team=self.admin_group)
        self.assertFalse(other_team_form.is_valid())
        self.assertIn("limit_languages", other_team_form.errors)

        group_form = ProjectUserGroupForm(
            self.project,
            data={
                "user": self.second_user.username,
                "groups": [self.translate_group.pk, self.admin_group.pk],
                f"limit_languages_{self.translate_group.pk}": [french.code],
                f"limit_languages_{self.admin_group.pk}": [french.code],
            },
        )
        self.assertFalse(group_form.is_valid())
        self.assertIn(f"limit_languages_{self.admin_group.pk}", group_form.errors)
        self.assertNotIn(
            f"limit_languages_{self.translate_group.pk}", group_form.errors
        )

        email_form = ProjectUserGroupForm(
            self.project,
            data={
                "user": self.second_user.email,
                "groups": [self.translate_group.pk],
                f"limit_languages_{self.translate_group.pk}": [french.code],
            },
        )
        self.assertFalse(email_form.is_valid())
        self.assertIn("user", email_form.errors)

        username_form = ProjectUserGroupForm(
            self.project,
            data={
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
                f"limit_languages_{self.translate_group.pk}": [french.code],
            },
        )
        self.assertTrue(username_form.is_valid(), username_form.errors)

    def test_group_edit_form_plain_dict_selection(self) -> None:
        form = ProjectUserGroupForm(
            self.project,
            data={
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
            },
        )

        self.assertFalse(
            form.fields[
                ProjectUserGroupForm.get_limit_languages_field(self.translate_group)
            ].disabled
        )
        self.assertTrue(
            form.fields[
                ProjectUserGroupForm.get_limit_languages_field(self.admin_group)
            ].disabled
        )

    def test_delete_owner(self) -> None:
        """Adding and deleting owners from the ACL project."""
        self.add_user()
        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.admin_group.pk],
            },
        )
        self.remove_user()
        self.assertFalse(
            User.objects.all_admins(self.project)
            .filter(username=self.second_user.username)
            .exists()
        )

    def test_denied_owner_delete(self) -> None:
        """Test that deleting the last owner does not work."""
        self.project.add_user(self.user, "Administration")
        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.second_user.username,
                "groups": [self.translate_group.pk],
            },
        )
        self.assertTrue(
            User.objects.all_admins(self.project)
            .filter(username=self.user.username)
            .exists()
        )
        self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {
                "user": self.user.username,
                "groups": [self.translate_group.pk],
            },
        )
        self.assertTrue(
            User.objects.all_admins(self.project)
            .filter(username=self.user.username)
            .exists()
        )

    def test_nonexisting_user(self) -> None:
        """Test adding non-existing user."""
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("add-user", kwargs=self.kw_project),
            {"user": "nonexisting", "group": self.admin_group.pk},
            follow=True,
        )
        self.assertContains(response, "Could not find any such user")

    def test_special_users_denied_project_membership(self) -> None:
        """Test that special users can not be assigned to project teams."""
        self.project.add_user(self.user, "Administration")
        inactive = User.objects.create_user(
            "inactive-acl", "inactive-acl@example.org", "testpassword"
        )
        inactive.is_active = False
        inactive.save()
        users = [get_anonymous(), inactive]

        for user in users:
            response = self.client.post(
                reverse("add-user", kwargs=self.kw_project),
                {"user": user.username, "group": self.admin_group.pk},
                follow=True,
            )
            self.assertContains(response, "can not be assigned to teams")
            self.assertFalse(
                Invitation.objects.filter(user=user, group=self.admin_group).exists()
            )
            self.assertFalse(user.groups.filter(pk=self.admin_group.pk).exists())

            response = self.client.post(
                reverse("set-groups", kwargs=self.kw_project),
                {"user": user.username, "groups": [self.admin_group.pk]},
                follow=True,
            )
            self.assertContains(response, "can not be assigned to teams")
            self.assertFalse(user.groups.filter(pk=self.admin_group.pk).exists())

    def test_acl_groups(self) -> None:
        """Test handling ACL groups."""
        self.project.defined_groups.all().delete()
        self.project.access_control = Project.ACCESS_PUBLIC
        self.project.translation_review = False
        self.project.save()
        self.assertEqual(1, self.project.defined_groups.count())
        self.project.access_control = Project.ACCESS_PROTECTED
        self.project.translation_review = True
        self.project.save()
        self.assertEqual(11, self.project.defined_groups.count())
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.translation_review = True
        self.project.save()
        self.assertEqual(11, self.project.defined_groups.count())
        self.project.access_control = Project.ACCESS_CUSTOM
        self.project.save()
        self.assertEqual(11, self.project.defined_groups.count())
        self.project.access_control = Project.ACCESS_CUSTOM
        self.project.save()
        self.assertEqual(11, self.project.defined_groups.count())
        self.project.defined_groups.all().delete()
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        self.assertEqual(11, self.project.defined_groups.count())
        self.project.delete()

    def test_restricted_component(self) -> None:
        # Make the project public
        self.project.access_control = Project.ACCESS_PUBLIC
        self.project.save()
        # Add user language to ensure the suggestions are shown
        self.user.profile.languages.add(Language.objects.get(code="cs"))

        project_url = self.project.get_absolute_url()
        url = self.component.get_absolute_url()

        # It is shown on the dashboard and accessible
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.get(reverse("home")), url)
        self.assertContains(self.client.get(project_url), url)

        # Make it restricted
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])

        # It is no longer shown on the dashboard and not accessible
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get(reverse("home")), url)
        self.assertNotContains(self.client.get(project_url), url)

        # Check superuser can access it
        self.user.is_superuser = True
        self.user.save()
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.get(reverse("home")), url)
        self.assertContains(self.client.get(project_url), url)

    def test_block_user(self) -> None:
        self.project.add_user(self.user, "Administration")

        # Block user
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )
        self.assertRedirects(response, self.access_url)
        self.assertEqual(self.project.userblock_set.count(), 1)
        self.assertEqual(self.project.userblock_set.filter(note="").count(), 1)
        audit = self.second_user.auditlog_set.get(activity="blocked")
        self.assertEqual(audit.params["username"], self.user.username)
        self.assertIsNone(audit.address)
        message = audit.get_extra_message()
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("Triggered by", message)
        self.assertIn("Please contact project maintainers", message)

        # Block user, for second time
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )
        self.assertRedirects(response, self.access_url)
        self.assertEqual(self.project.userblock_set.count(), 1)

        # Unblock user
        response = self.client.post(
            reverse("unblock-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )
        self.assertRedirects(response, self.access_url)
        self.assertEqual(self.project.userblock_set.count(), 0)

        # Block user with a note
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username, "note": "Spamming"},
        )
        self.assertRedirects(response, self.access_url)
        self.assertEqual(self.project.userblock_set.count(), 1)
        self.assertEqual(self.project.userblock_set.filter(note="Spamming").count(), 1)

    def test_block_user_replaces_expired_block(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Translate")
        self.second_user.userblock_set.create(
            project=self.project,
            expiry=timezone.now() - timedelta(days=1),
            note="Expired",
        )

        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username, "note": "Spamming"},
            follow=True,
        )
        self.assertContains(response, "User has been blocked on this project.")
        block = self.second_user.userblock_set.get(project=self.project)
        self.assertIsNone(block.expiry)
        self.assertEqual(block.note, "Spamming")
        self.assertTrue(
            self.second_user.auditlog_set.filter(activity="blocked").exists()
        )
        self.assertFalse(
            User.objects.get(pk=self.second_user.pk).can_access_project(self.project)
        )

    def test_cannot_block_project_admin(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Administration")
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
            follow=True,
        )
        self.assertContains(
            response, "Remove project administration rights before blocking this user."
        )
        self.assertFalse(
            self.second_user.userblock_set.filter(project=self.project).exists()
        )

    def test_cannot_block_project_admin_with_expired_block(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Administration")
        self.second_user.userblock_set.create(
            project=self.project, expiry=timezone.now() - timedelta(days=1)
        )
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
            follow=True,
        )
        self.assertContains(
            response, "Remove project administration rights before blocking this user."
        )

    def test_cannot_block_broad_team_admin(self) -> None:
        self.project.add_user(self.user, "Administration")
        group = Group.objects.create(
            name="Broad administration", project_selection=SELECTION_ALL
        )
        group.roles.add(Role.objects.get(name="Administration"))
        self.second_user.groups.add(group)
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
            follow=True,
        )
        self.assertContains(
            response, "Remove project administration rights before blocking this user."
        )
        self.assertFalse(
            self.second_user.userblock_set.filter(project=self.project).exists()
        )

    def test_cannot_assign_blocked_user_to_broad_admin_team(self) -> None:
        self.second_user.userblock_set.create(project=self.project)
        group = Group.objects.create(
            name="Broad administration", project_selection=SELECTION_ALL
        )
        group.roles.add(Role.objects.get(name="Administration"))
        form = UserAddTeamForm({"user": self.second_user.username}, team=group)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Blocked users cannot be granted project administration rights.",
            form.non_field_errors(),
        )

    def test_cannot_make_blocked_user_team_admin(self) -> None:
        self.second_user.userblock_set.create(project=self.project)
        form = UserAddTeamForm(
            {"user": self.second_user.username, "make_admin": True},
            team=self.translate_group,
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Blocked users cannot be granted project administration rights.",
            form.non_field_errors(),
        )

    def test_language_limited_admin_membership_is_allowed(self) -> None:
        self.second_user.userblock_set.create(project=self.project)
        czech = Language.objects.get(code="cs")
        team_form = UserAddTeamForm(
            {"user": self.second_user.username, "limit_languages": [czech.code]},
            team=self.admin_group,
        )
        self.assertTrue(team_form.is_valid(), team_form.errors)

        self.project.add_user(self.second_user, "Translate")
        project_form = ProjectUserGroupForm(
            self.project,
            data={
                "user": self.second_user.username,
                "groups": [self.admin_group.pk],
                f"limit_languages_{self.admin_group.pk}": [czech.code],
            },
        )
        self.assertTrue(project_form.is_valid(), project_form.errors)

    def test_language_limited_admin_can_be_blocked(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Administration")
        membership = TeamMembership.objects.get(
            user=self.second_user, group=self.admin_group
        )
        membership.limit_languages.add(Language.objects.get(code="cs"))
        response = self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )
        self.assertRedirects(response, self.access_url)
        self.assertTrue(
            self.second_user.userblock_set.filter(project=self.project).exists()
        )

    def test_cannot_clear_blocked_admin_membership_limit(self) -> None:
        self.second_user.userblock_set.create(project=self.project)
        self.project.add_user(self.second_user, "Administration")
        membership = TeamMembership.objects.get(
            user=self.second_user, group=self.admin_group
        )
        membership.limit_languages.add(Language.objects.get(code="cs"))
        form = ProjectUserGroupForm(
            self.project,
            data={"user": self.second_user.username, "groups": [self.admin_group.pk]},
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Blocked users cannot be granted project administration rights.",
            form.non_field_errors(),
        )

    def test_invalid_admin_membership_language_shows_field_error(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Translate")
        self.second_user.userblock_set.create(project=self.project)
        field_name = f"limit_languages_{self.admin_group.pk}"
        data = {
            "user": self.second_user.username,
            "groups": [self.admin_group.pk],
            field_name: ["not-a-language"],
        }
        form = ProjectUserGroupForm(self.project, data=data)
        self.assertFalse(form.is_valid())
        self.assertIn(field_name, form.errors)
        self.assertFalse(form.non_field_errors())

        response = self.client.post(
            reverse("set-groups", kwargs=self.kw_project), data, follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            self.second_user.groups.filter(pk=self.admin_group.pk).exists()
        )

    def test_cannot_grant_project_admin_to_blocked_user(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.project.add_user(self.second_user, "Translate")
        self.second_user.userblock_set.create(project=self.project)
        response = self.client.post(
            reverse("set-groups", kwargs=self.kw_project),
            {"user": self.second_user.username, "groups": [self.admin_group.pk]},
            follow=True,
        )
        self.assertContains(
            response, "Blocked users cannot be granted project administration rights."
        )
        self.assertFalse(
            self.second_user.groups.filter(pk=self.admin_group.pk).exists()
        )

    def test_blocked_user_cannot_accept_admin_invitation(self) -> None:
        self.second_user.userblock_set.create(project=self.project)
        invitation = Invitation.objects.create(
            author=self.user,
            user=self.second_user,
            group=self.admin_group,
        )
        with self.assertRaises(InvitationBlockedAdminError):
            invitation.accept(None, self.second_user)
        self.assertTrue(Invitation.objects.filter(pk=invitation.pk).exists())
        self.assertFalse(
            self.second_user.groups.filter(pk=self.admin_group.pk).exists()
        )

    def test_blocked_user_can_accept_language_limited_admin_invitation(self) -> None:
        self.second_user.userblock_set.create(project=self.project)
        invitation = Invitation.objects.create(
            author=self.user,
            user=self.second_user,
            group=self.admin_group,
        )
        invitation.limit_languages.add(Language.objects.get(code="cs"))
        invitation.accept(None, self.second_user)
        self.assertTrue(self.second_user.groups.filter(pk=self.admin_group.pk).exists())
        self.assertFalse(self.second_user.has_perm("project.edit", self.project))

    def test_blocked_user_email_visibility(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )

        response = self.client.get(self.access_url)
        self.assertNotContains(response, self.second_user.email)

        group = self.create_sitewide_project_group()
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        response = self.client.get(self.access_url)
        self.assertContains(response, self.second_user.email)

    def test_block_user_revert_edits(self) -> None:
        self.project.add_user(self.user, "Administration")
        unit = self.get_unit()
        self.change_unit("Nazdar svete!\n", user=self.second_user)

        with patch(
            "weblate.trans.views.acl.revert_user_edits_task.delay",
            return_value=SimpleNamespace(id="task-1"),
        ) as mocked_delay:
            response = self.client.post(
                reverse("block-user", kwargs=self.kw_project),
                {
                    "user": self.second_user.username,
                    "revert_edits": "on",
                },
                follow=True,
            )

        mocked_delay.assert_called_once_with(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            sitewide=False,
        )
        self.assertContains(
            response, "Reverting edits by seconduser in this project was scheduled."
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Nazdar svete!\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)
        self.assertFalse(
            Change.objects.filter(action=ActionEvents.USER_REVERT).exists()
        )

    def test_block_user_revert_edits_already_blocked(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )

        with patch(
            "weblate.trans.views.acl.revert_user_edits_task.delay",
            return_value=SimpleNamespace(id="task-3"),
        ) as mocked_delay:
            response = self.client.post(
                reverse("block-user", kwargs=self.kw_project),
                {
                    "user": self.second_user.username,
                    "revert_edits": "on",
                },
                follow=True,
            )

        mocked_delay.assert_called_once_with(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            sitewide=False,
        )
        self.assertContains(
            response, "Reverting edits by seconduser in this project was scheduled."
        )
        self.assertNotContains(response, "User is already blocked on this project.")

    def test_block_user_cleanup_contributions(self) -> None:
        self.project.add_user(self.user, "Administration")

        with patch(
            "weblate.trans.views.acl.cleanup_user_contributions_task.delay",
            return_value=SimpleNamespace(id="task-cleanup"),
        ) as mocked_delay:
            response = self.client.post(
                reverse("block-user", kwargs=self.kw_project),
                {
                    "user": self.second_user.username,
                    "reject_suggestions": "on",
                    "delete_comments": "on",
                },
                follow=True,
            )

        mocked_delay.assert_called_once_with(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            sitewide=False,
            reject_suggestions=True,
            delete_comments=True,
        )
        self.assertContains(
            response,
            "Cleaning up contributions by seconduser in this project was scheduled.",
        )

    def test_revert_blocked_user_cleanup_contributions(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )

        with (
            patch(
                "weblate.trans.views.acl.revert_user_edits_task.delay",
                return_value=SimpleNamespace(id="task-revert"),
            ) as mocked_revert,
            patch(
                "weblate.trans.views.acl.cleanup_user_contributions_task.delay",
                return_value=SimpleNamespace(id="task-cleanup"),
            ) as mocked_cleanup,
        ):
            response = self.client.post(
                reverse("revert-blocked-user-edits", kwargs=self.kw_project),
                {
                    "user": self.second_user.username,
                    "cleanup_user_contributions": "1",
                    "reject_suggestions": "on",
                },
                follow=True,
            )

        mocked_revert.assert_not_called()
        mocked_cleanup.assert_called_once_with(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            sitewide=False,
            reject_suggestions=True,
            delete_comments=False,
        )
        self.assertContains(
            response,
            "Cleaning up contributions by seconduser in this project was scheduled.",
        )

    def test_revert_blocked_user_cleanup_with_revert_edits(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )

        with patch(
            "weblate.trans.views.acl.revert_user_edits_task.delay",
            return_value=SimpleNamespace(id="task-revert"),
        ) as mocked_revert:
            response = self.client.post(
                reverse("revert-blocked-user-edits", kwargs=self.kw_project),
                {
                    "user": self.second_user.username,
                    "cleanup_user_contributions": "1",
                    "revert_edits": "on",
                },
                follow=True,
            )

        mocked_revert.assert_called_once_with(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            sitewide=False,
        )
        self.assertContains(
            response, "Reverting edits by seconduser in this project was scheduled."
        )

    def test_revert_user_edits_task(self) -> None:
        self.project.add_user(self.user, "Administration")
        unit = self.get_unit()
        self.change_unit("Ahoj svete!\n", user=self.user)
        self.change_unit("Nazdar svete!\n", user=self.second_user)
        self.change_unit("Cus svete!\n", user=self.second_user)

        result = revert_user_edits_task(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
        )

        self.assertEqual(
            result,
            {
                "reverted": 1,
                "skipped": 0,
                "skipped_newer": 0,
                "skipped_failed": 0,
            },
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Ahoj svete!\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)

        change = Change.objects.get(action=ActionEvents.USER_REVERT, unit=unit)
        self.assertEqual(change.user, self.user)
        self.assertEqual(
            change.get_details_display(viewer=self.user), self.second_user.username
        )

    def test_revert_user_edits_uses_current_project_with_stale_history(self) -> None:
        unit = self.get_unit()
        self.change_unit("Original\n", user=self.user)
        self.change_unit("Edited\n", user=self.second_user)
        destination = Project.objects.create(
            name="Destination", slug="destination", web="https://weblate.org/"
        )
        self.component.project = destination
        self.component.save(update_fields=["project"])

        # A previous move, import, or repair can leave a stale history project.
        Change.objects.filter(unit=unit, user=self.second_user).update(
            project=self.project
        )
        self.assertFalse(
            Change.objects.latest_revertable_changes(
                self.second_user, project=self.project
            ).exists()
        )
        self.assertTrue(
            Change.objects.latest_revertable_changes(
                self.second_user, project=destination
            ).exists()
        )

        old_result = revert_user_edits_task(
            target_user_id=self.second_user.pk,
            acting_user_id=self.user.pk,
            project_id=self.project.pk,
        )
        self.assertEqual(old_result["reverted"], 0)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Edited\n")

        new_result = revert_user_edits_task(
            target_user_id=self.second_user.pk,
            acting_user_id=self.user.pk,
            project_id=destination.pk,
        )
        self.assertEqual(new_result["reverted"], 1)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Original\n")

    def test_revert_user_edits_rechecks_project_after_selection(self) -> None:
        unit = self.get_unit()
        self.change_unit("Original\n", user=self.user)
        self.change_unit("Edited\n", user=self.second_user)
        destination = Project.objects.create(
            name="Destination", slug="destination", web="https://weblate.org/"
        )
        revert_change = Change.revert_user_edits

        def move_then_revert(
            change: Change,
            acting_user: User,
            *,
            project: Project | None,
            change_action: ActionEvents,
            request: object,
            change_details: dict[str, str],
            translations: dict[int, Translation],
        ) -> bool:
            # The manager has already selected this change from the old scope.
            self.component.project = destination
            self.component.save(update_fields=["project"])
            return revert_change(
                change,
                acting_user,
                project=project,
                change_action=change_action,
                request=request,
                change_details=change_details,
                translations=translations,
            )

        with patch.object(Change, "revert_user_edits", move_then_revert):
            result = revert_user_edits_task(
                target_user_id=self.second_user.pk,
                acting_user_id=self.user.pk,
                project_id=self.project.pk,
            )

        self.assertEqual(result["reverted"], 0)
        self.assertEqual(result["skipped_failed"], 1)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Edited\n")
        self.assertFalse(
            Change.objects.filter(unit=unit, action=ActionEvents.USER_REVERT).exists()
        )

    def test_revert_user_edits_acquires_source_gate_before_check_boundary(self) -> None:
        from weblate.checks.locks import check_project_read_lock  # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.source import current_source_workflows  # ruff: ignore[import-outside-top-level]

        unit = self.get_unit()
        source = Project.objects.create(
            name="Higher-ID source", slug="higher-id-source", web="https://weblate.org/"
        )
        self.component.project = source
        self.component.save(update_fields=["project"])
        self.change_unit("Original\n", user=self.user)
        self.change_unit("Edited\n", user=self.second_user)
        change = (
            Change.objects.filter(unit=unit, user=self.second_user)
            .order_by("-pk")
            .first()
        )
        self.assertIsNotNone(change)
        change = cast("Change", change)
        stale_component = cast("Unit", change.unit).translation.component
        self.assertEqual(stale_component.project_id, source.pk)

        destination = self.project
        self.assertGreater(source.pk, destination.pk)
        moved_component = stale_component.__class__.objects.get(pk=stale_component.pk)
        moved_component.project = destination
        moved_component.save(update_fields=["project"])

        gate_projects: list[int] = []

        @contextmanager
        def verify_gate(component: Component) -> Generator[bool]:
            if component.pk == stale_component.pk:
                gate_projects.append(component.project_id)
                self.assertIsNotNone(current_source_workflows(component.project_id))
            with check_project_read_lock(component) as changed:
                yield changed

        with (
            CaptureQueriesContext(connection) as queries,
            patch("weblate.checks.locks.check_project_read_lock", verify_gate),
        ):
            self.assertTrue(change.revert_user_edits(self.user, project=destination))

        self.assertEqual(gate_projects[:2], [source.pk, destination.pk])
        statements = [query["sql"] for query in queries]
        gate_calls = [
            index
            for index, statement in enumerate(statements)
            if "weblate_source_workflow_gate" in statement
        ]
        self.assertGreaterEqual(len(gate_calls), 2)
        savepoints = [
            statement
            for statement in statements[: gate_calls[0]]
            if statement.startswith("SAVEPOINT ")
        ]
        self.assertGreaterEqual(len(savepoints), 2)
        attempt_savepoint = savepoints[-2]
        self.assertIn(
            attempt_savepoint.replace("SAVEPOINT ", "ROLLBACK TO SAVEPOINT "),
            statements[gate_calls[0] : gate_calls[1]],
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Original\n")

    def test_revert_user_edits_counters_when_component_enters_scope(self) -> None:
        unit = self.get_unit()
        self.change_unit("Original\n", user=self.user)
        self.change_unit("Edited\n", user=self.second_user)
        destination = Project.objects.create(
            name="Destination", slug="destination", web="https://weblate.org/"
        )
        select_changes = Change.objects.latest_revertable_changes

        def move_then_select(
            target_user: User, *, project: Project | None
        ) -> QuerySet[Change]:
            # The count ran before this component entered the project.
            self.component.project = destination
            self.component.save(update_fields=["project"])
            return select_changes(target_user, project=project)

        with patch.object(
            Change.objects, "latest_revertable_changes", side_effect=move_then_select
        ):
            result = Change.objects.revert_user_edits(
                self.second_user, self.user, project=destination
            )

        self.assertEqual(result["reverted"], 1)
        self.assertEqual(result["skipped_newer"], 0)
        self.assertEqual(result["skipped"], 0)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Original\n")

    def test_revert_user_edits_task_requires_review_for_approved_state(self) -> None:
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        self.project.add_user(self.second_user, "Administration")
        self.project.add_user(self.user, "Translate")
        target_user = User.objects.create_user(
            "targetuser", "targetuser@example.org", "testpassword"
        )
        unit = self.get_unit()
        original = "Approved translation\n"
        self.change_unit(original, user=self.second_user, state=STATE_APPROVED)
        self.change_unit("First revision\n", user=target_user)
        self.change_unit("Second revision\n", user=target_user)
        self.assertTrue(self.user.has_perm("unit.edit", unit))
        self.assertFalse(self.user.has_perm("unit.review", unit))

        result = revert_user_edits_task(
            target_user_id=target_user.pk,
            acting_user_id=self.user.pk,
            project_id=self.project.pk,
        )

        self.assertEqual(result["reverted"], 1)
        unit.refresh_from_db()
        self.assertEqual(unit.target, original)
        self.assertEqual(unit.state, STATE_TRANSLATED)
        self.assertEqual(
            Change.objects.get(unit=unit, action=ActionEvents.USER_REVERT).user,
            self.user,
        )

    @override_settings(STATS_LAZY=False)
    def test_revert_user_edits_batches_follow_up_work(self) -> None:
        self.project.add_user(self.user, "Administration")
        sources = ("Hello, world!\n", "Try Weblate at <https://demo.weblate.org/>!\n")
        for source in sources:
            self.change_unit("Original\n", source=source, user=self.user)
            self.change_unit("Edited\n", source=source, user=self.second_user)

        with (
            patch("weblate.checks.tasks.refresh_propagated_checks.delay") as refresh,
            patch.object(TranslationStats, "update_parents", autospec=True) as stats,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = revert_user_edits_task(
                target_user_id=self.second_user.pk,
                acting_user_id=self.user.pk,
                project_id=self.project.pk,
            )

        self.assertEqual(result["reverted"], 2)
        refresh.assert_called_once()
        project_id, groups, unit_ids = refresh.call_args.args
        self.assertEqual(project_id, self.project.pk)
        self.assertEqual(unit_ids, [])
        self.assertCountEqual(
            [group["source"] for group in groups if group["check"] == "inconsistent"],
            sources,
        )
        self.assertCountEqual(
            [group["target"] for group in groups if group["check"] == "reused"],
            ["Original\n", "Edited\n"],
        )
        translation = self.get_translation()
        self.assertEqual(
            sum(call.args[0].obj.pk == translation.pk for call in stats.call_args_list),
            1,
        )
        for source in sources:
            unit = self.get_unit(source=source, translation=translation)
            self.assertEqual(unit.target, "Original\n")
            self.assertEqual(
                unit.change_set.get(action=ActionEvents.USER_REVERT).user, self.user
            )

    def test_revert_user_edits_records_translation_completion_once(self) -> None:
        self.project.add_user(self.user, "Administration")
        translation = self.get_translation()
        sources = ("Hello, world!\n", "Thank you for using Weblate.")
        with self.captureOnCommitCallbacks(execute=True):
            for unit in translation.unit_set.all():
                unit.translate(self.user, unit.get_source_plurals(), STATE_TRANSLATED)
        with self.captureOnCommitCallbacks(execute=True):
            for source in sources:
                self.change_unit(
                    "", source=source, user=self.second_user, state=STATE_EMPTY
                )

        completions = translation.change_set.filter(action=ActionEvents.COMPLETE)
        before = completions.count()
        with self.captureOnCommitCallbacks(execute=True):
            result = revert_user_edits_task(
                target_user_id=self.second_user.pk,
                acting_user_id=self.user.pk,
                project_id=self.project.pk,
            )

        self.assertEqual(result["reverted"], 2)
        self.assertEqual(completions.count(), before + 1)
        self.assertEqual(completions.latest("pk").user, self.user)

    def test_revert_user_edits_task_invalid_old_state(self) -> None:
        self.project.add_user(self.user, "Administration")
        unit = self.get_unit()
        self.change_unit("Ahoj svete!\n", user=self.user)
        self.change_unit("Nazdar svete!\n", user=self.second_user)
        self.change_unit("Cus svete!\n", user=self.second_user)
        change = Change.objects.filter(unit=unit, user=self.second_user).order_by(
            "-timestamp", "-pk"
        )[0]
        change.details["old_state"] = -1
        change.save(update_fields=["details"])

        result = revert_user_edits_task(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
        )

        self.assertEqual(
            result,
            {
                "reverted": 0,
                "skipped": 1,
                "skipped_newer": 0,
                "skipped_failed": 1,
            },
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Cus svete!\n")
        self.assertFalse(
            Change.objects.filter(action=ActionEvents.USER_REVERT).exists()
        )

    def test_block_user_revert_edits_skips_newer_changes(self) -> None:
        self.project.add_user(self.user, "Administration")
        unit = self.get_unit()
        self.change_unit("Nazdar svete!\n", user=self.second_user)
        self.change_unit("Ahoj svete!\n", user=self.user)

        result = revert_user_edits_task(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
        )

        self.assertEqual(
            result,
            {
                "reverted": 0,
                "skipped": 1,
                "skipped_newer": 1,
                "skipped_failed": 0,
            },
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Ahoj svete!\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)
        self.assertFalse(
            Change.objects.filter(action=ActionEvents.USER_REVERT).exists()
        )

    def test_cleanup_user_contributions_task(self) -> None:
        unit = self.get_unit()
        other_user = User.objects.create_user(
            "cleanup-other", "cleanup-other@example.org", "testpassword"
        )
        target_suggestion = Suggestion.objects.create(
            unit=unit, target="Bad suggestion!\n", user=self.second_user
        )
        other_suggestion = Suggestion.objects.create(
            unit=unit, target="Other suggestion!\n", user=other_user
        )
        target_comment = Comment.objects.create(
            unit=unit, comment="Bad comment", user=self.second_user
        )
        other_comment = Comment.objects.create(
            unit=unit, comment="Other comment", user=other_user
        )

        result = cleanup_user_contributions_task(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            reject_suggestions=True,
            delete_comments=True,
        )

        self.assertEqual(result, {"comments": 1, "suggestions": 1})
        self.assertFalse(Suggestion.objects.filter(pk=target_suggestion.pk).exists())
        self.assertTrue(Suggestion.objects.filter(pk=other_suggestion.pk).exists())
        self.assertFalse(Comment.objects.filter(pk=target_comment.pk).exists())
        self.assertTrue(Comment.objects.filter(pk=other_comment.pk).exists())
        self.assertTrue(
            Change.objects.filter(
                action=ActionEvents.SUGGESTION_DELETE,
                target="Bad suggestion!\n",
                user=self.user,
                unit=unit,
            ).exists()
        )
        self.assertTrue(
            Change.objects.filter(
                action=ActionEvents.COMMENT_DELETE,
                details={
                    "comment": "Bad comment",
                    "change_origin": {"scope": "system"},
                },
                user=self.user,
                unit=unit,
            ).exists()
        )

    def test_revert_blocked_user_edits(self) -> None:
        self.project.add_user(self.user, "Administration")
        unit = self.get_unit()
        self.change_unit("Nazdar svete!\n", user=self.second_user)
        self.client.post(
            reverse("block-user", kwargs=self.kw_project),
            {"user": self.second_user.username},
        )

        with patch(
            "weblate.trans.views.acl.revert_user_edits_task.delay",
            return_value=SimpleNamespace(id="task-2"),
        ) as mocked_delay:
            response = self.client.post(
                reverse("revert-blocked-user-edits", kwargs=self.kw_project),
                {"user": self.second_user.username},
                follow=True,
            )

        mocked_delay.assert_called_once_with(
            target_user_id=self.second_user.id,
            acting_user_id=self.user.id,
            project_id=self.project.id,
            sitewide=False,
        )
        self.assertContains(
            response, "Reverting edits by seconduser in this project was scheduled."
        )
        self.assertEqual(self.project.userblock_set.count(), 1)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Nazdar svete!\n")
        self.assertEqual(unit.state, STATE_TRANSLATED)

    def test_delete_group(self) -> None:
        self.project.add_user(self.user, "Administration")
        group = self.project.defined_groups.get(name="Memory")
        response = self.client.post(
            group.get_absolute_url(),
            {"delete": group.pk},
        )
        self.assertRedirects(response, f"{self.access_url}#teams")
        self.assertFalse(Group.objects.filter(pk=group.pk).exists())

    def create_test_group(self) -> Group:
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("create-project-group", kwargs=self.kw_project),
            {
                "name": "Czech team",
                "roles": list(
                    Role.objects.filter(name="Power user").values_list("pk", flat=True)
                ),
                "languages": list(
                    Language.objects.filter(code="cs").values_list("pk", flat=True)
                ),
            },
        )
        self.assertRedirects(response, f"{self.access_url}#teams")
        return Group.objects.get(name="Czech team")

    def test_create_group(self) -> None:
        group = self.create_test_group()
        self.assertEqual(group.defining_project, self.project)
        self.assertEqual(group.language_selection, 0)
        self.assertEqual(list(group.languages.values_list("code", flat=True)), ["cs"])
        self.assertEqual(
            set(group.roles.values_list("name", flat=True)), {"Power user"}
        )

    def test_create_duplicate_group(self) -> None:
        group = self.create_test_group()
        response = self.client.post(
            reverse("create-project-group", kwargs=self.kw_project),
            {
                "name": group.name,
                "roles": list(group.roles.values_list("pk", flat=True)),
            },
            follow=True,
        )
        self.assertContains(
            response, "A team with this name already exists in this project."
        )
        self.assertEqual(self.project.defined_groups.filter(name=group.name).count(), 1)

    def test_create_group_reports_late_name_conflict(self) -> None:
        self.project.add_user(self.user, "Administration")
        error = ValidationError(
            {"name": "A team with this name already exists in this project."}
        )
        with patch.object(Group, "save", side_effect=error):
            response = self.client.post(
                reverse("create-project-group", kwargs=self.kw_project),
                {
                    "name": "Concurrent team",
                    "roles": [Role.objects.get(name="Translate").pk],
                },
                follow=True,
            )
        self.assertContains(
            response, "A team with this name already exists in this project."
        )
        self.assertFalse(
            self.project.defined_groups.filter(name="Concurrent team").exists()
        )

    def test_edit_legacy_duplicate_builtin_team(self) -> None:
        self.project.add_user(self.user, "Administration")
        group = self.project.defined_groups.get(name="Translate", internal=True)
        Group.objects.bulk_create(
            [Group(name=group.name, defining_project=self.project, internal=True)]
        )
        response = self.client.post(
            group.get_absolute_url(),
            {
                "name": group.name,
                "roles": list(group.roles.values_list("pk", flat=True)),
                "enforced_2fa": True,
                "all_languages": True,
                "autogroup_set-TOTAL_FORMS": "0",
                "autogroup_set-INITIAL_FORMS": "0",
            },
        )
        self.assertRedirects(response, group.get_absolute_url())
        group.refresh_from_db()
        self.assertTrue(group.enforced_2fa)
        self.assertEqual(group.name, "Translate")

    def test_edit_group_reports_late_name_conflict(self) -> None:
        group = self.create_test_group()
        error = ValidationError(
            {"name": "A team with this name already exists in this project."}
        )
        with patch.object(Group, "save", side_effect=error):
            response = self.client.post(
                group.get_absolute_url(),
                {
                    "name": "Concurrent team",
                    "roles": list(group.roles.values_list("pk", flat=True)),
                    "autogroup_set-TOTAL_FORMS": "1",
                    "autogroup_set-INITIAL_FORMS": "0",
                    "autogroup_set-0-match": "^concurrent$",
                },
            )
        self.assertContains(
            response, "A team with this name already exists in this project."
        )
        group.refresh_from_db()
        self.assertEqual(group.name, "Czech team")
        self.assertFalse(group.autogroup_set.exists())

    def test_rename_group_to_duplicate(self) -> None:
        group = self.create_test_group()
        Group.objects.create(name="Other team", defining_project=self.project)
        response = self.client.post(
            group.get_absolute_url(),
            {
                "name": "Other team",
                "roles": list(group.roles.values_list("pk", flat=True)),
                "autogroup_set-TOTAL_FORMS": "0",
                "autogroup_set-INITIAL_FORMS": "0",
            },
        )
        self.assertContains(
            response, "A team with this name already exists in this project."
        )
        group.refresh_from_db()
        self.assertEqual(group.name, "Czech team")

    def test_create_group_all_lang(self) -> None:
        self.project.add_user(self.user, "Administration")
        response = self.client.post(
            reverse("create-project-group", kwargs=self.kw_project),
            {
                "name": "All team",
                "roles": list(
                    Role.objects.filter(name="Power user").values_list("pk", flat=True)
                ),
                "all_languages": "on",
                "languages": list(
                    Language.objects.filter(code="cs").values_list("pk", flat=True)
                ),
            },
        )
        self.assertRedirects(response, f"{self.access_url}#teams")
        group = Group.objects.get(name="All team")
        self.assertEqual(group.defining_project, self.project)
        self.assertEqual(group.language_selection, 1)
        self.assertFalse(group.languages.exists())
        self.assertEqual(
            set(group.roles.values_list("name", flat=True)), {"Power user"}
        )

    def test_edit_group(self) -> None:
        group = self.create_test_group()

        response = self.client.post(
            group.get_absolute_url(),
            {
                "name": "Global team",
                "roles": list(
                    Role.objects.filter(name="Power user").values_list("pk", flat=True)
                ),
                "all_languages": "on",
                "autogroup_set-TOTAL_FORMS": "0",
                "autogroup_set-INITIAL_FORMS": "0",
            },
        )
        self.assertRedirects(response, group.get_absolute_url())
        group = Group.objects.get(name="Global team")
        self.assertEqual(group.defining_project, self.project)
        self.assertEqual(group.language_selection, 1)
        # The manual selection is preserved when switching to all languages
        self.assertEqual(list(group.languages.values_list("code", flat=True)), ["cs"])

        # Unchecking the box goes back to the preserved manual selection
        response = self.client.post(
            group.get_absolute_url(),
            {
                "name": "Global team",
                "roles": list(
                    Role.objects.filter(name="Power user").values_list("pk", flat=True)
                ),
                "languages": list(
                    Language.objects.filter(code="cs").values_list("pk", flat=True)
                ),
                "autogroup_set-TOTAL_FORMS": "0",
                "autogroup_set-INITIAL_FORMS": "0",
            },
        )
        self.assertRedirects(response, group.get_absolute_url())
        group.refresh_from_db()
        self.assertEqual(group.language_selection, 0)
        self.assertEqual(list(group.languages.values_list("code", flat=True)), ["cs"])


@enable_login_required_settings()
class ACLLoginRequiredTestCase(ACLTest):
    pass


@modify_settings(SOCIAL_AUTH_PIPELINE={"append": "weblate.legal.pipeline.tos_confirm"})
class ACLLegalTestCase(ACLLoginRequiredTestCase):
    pass
