# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for user handling."""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from kombu.exceptions import OperationalError

from weblate.accounts.models import VerifiedEmail
from weblate.auth.models import Group, Invitation, TeamMembership, User
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Change, Project
from weblate.trans.tests.utils import TempDirMixin, get_test_file
from weblate.workspaces.models import Workspace


class CommandTest(TestCase, TempDirMixin):
    """Test for management commands."""

    def test_createadmin(self) -> None:
        call_command("createadmin")
        user = User.objects.get(username="admin")
        self.assertEqual(user.full_name, "Weblate Admin")
        self.assertFalse(user.check_password("admin"))
        self.assertTrue(user.auditlog_set.filter(activity="superuser-granted").exists())

    def test_createadmin_password(self) -> None:
        call_command("createadmin", password="admin")
        user = User.objects.get(username="admin")
        self.assertEqual(user.full_name, "Weblate Admin")
        self.assertTrue(user.check_password("admin"))

    def test_createadmin_reuse_password(self) -> None:
        call_command("createadmin", password="admin")
        user = User.objects.get(username="admin")
        self.assertEqual(user.full_name, "Weblate Admin")
        self.assertTrue(user.check_password("admin"))
        # Ensure the password is not changed when not needed
        old = user.password
        call_command("createadmin", password="admin", update=True)
        user = User.objects.get(username="admin")
        self.assertEqual(old, user.password)

    def test_createadmin_username(self) -> None:
        call_command("createadmin", username="admin2")
        user = User.objects.get(username="admin2")
        self.assertEqual(user.full_name, "Weblate Admin")

    def test_createadmin_email(self) -> None:
        call_command("createadmin", email="noreply1@weblate.org")
        user = User.objects.get(username="admin")
        self.assertEqual(user.email, "noreply1@weblate.org")

    def test_createadmin_twice(self) -> None:
        call_command("createadmin")
        with self.assertRaises(CommandError):
            call_command("createadmin")

    def test_createadmin_update(self) -> None:
        call_command("createadmin", update=True)
        call_command("createadmin", update=True, password="123456")
        user = User.objects.get(username="admin")
        self.assertTrue(user.check_password("123456"))

    def test_createadmin_update_duplicate(self) -> None:
        email = "noreply+admin@weblate.org"
        User.objects.create(username="another", email=email)
        call_command("createadmin", update=True)
        with self.assertRaises(CommandError):
            call_command("createadmin", update=True, password="123456", email=email)
        user = User.objects.get(username="another")
        self.assertFalse(user.check_password("123456"))

    def test_createadmin_update_email(self) -> None:
        email = "noreply+admin@weblate.org"
        User.objects.create(username="another", email=email)
        call_command("createadmin", update=True, password="123456", email=email)
        user = User.objects.get(username="another")
        self.assertTrue(user.check_password("123456"))

    def test_importusers(self) -> None:
        # First import
        call_command("importusers", get_test_file("users.json"))

        # Test that second import does not change anything
        user = User.objects.get(username="weblate")
        user.full_name = "Weblate test user"
        user.save()
        call_command("importusers", get_test_file("users.json"))
        user2 = User.objects.get(username="weblate")
        self.assertEqual(user.full_name, user2.full_name)

    def test_importdjangousers(self) -> None:
        # First import
        call_command("importusers", get_test_file("users-django.json"))
        # Automatic assignments can also create their dedicated service identity.
        self.assertEqual(User.objects.filter(is_bot=False).count(), 2)

    def test_import_empty_users(self) -> None:
        """Test importing empty file."""
        call_command("importusers", get_test_file("users-empty.json"))
        # Only anonymous user
        self.assertEqual(User.objects.count(), 1)

    def test_import_invalid_users(self) -> None:
        """Test error handling in user import."""
        call_command("importusers", get_test_file("users-invalid.json"))
        # Only anonymous user
        self.assertEqual(User.objects.count(), 1)

    def test_setupgroups(self) -> None:
        call_command("setupgroups")
        group = Group.objects.get(name="Users")
        self.assertTrue(group.roles.filter(name="Power user").exists())

    def test_setupgroups_does_not_assign_custom_viewers_to_anonymous(self) -> None:
        project = Project.objects.create(
            name="Private project", slug="private-project", web="https://example.com/"
        )
        custom = Group.objects.create(name="Viewers", defining_project=project)
        anonymous = User.objects.get(username=settings.ANONYMOUS_USER_NAME)
        TeamMembership.objects.create(user=anonymous, group=custom)

        migration = import_module(
            "weblate.auth.migrations.0023_cleanup_anonymous_team_memberships"
        )
        migration.cleanup_anonymous_team_memberships(
            apps, SimpleNamespace(connection=connection)
        )
        self.assertFalse(anonymous.groups.filter(pk=custom.pk).exists())
        self.assertEqual(
            set(
                anonymous.groups.filter(
                    name__in=("Guests", "Viewers"),
                    internal=True,
                    defining_project=None,
                    defining_workspace=None,
                ).values_list("name", flat=True)
            ),
            {"Guests", "Viewers"},
        )

        TeamMembership.objects.create(user=anonymous, group=custom)
        call_command("setupgroups")

        self.assertFalse(anonymous.groups.filter(pk=custom.pk).exists())
        self.assertEqual(
            set(
                anonymous.groups.filter(
                    name__in=("Guests", "Viewers"),
                    internal=True,
                    defining_project=None,
                    defining_workspace=None,
                ).values_list("name", flat=True)
            ),
            {"Guests", "Viewers"},
        )

    def test_list_permissions(self) -> None:
        """Test list permissions command."""
        out = StringIO()
        call_command("list_permissions", stdout=out)
        self.assertIn("Managing per-project access control", out.getvalue())
        self.assertIn("List of privileges", out.getvalue())
        self.assertIn("List of built-in roles", out.getvalue())
        self.assertIn("List of teams", out.getvalue())

        out = StringIO()
        call_command("list_permissions", "--sections", "teams", stdout=out)
        self.assertIn("List of teams", out.getvalue())
        self.assertNotIn("List of built-in roles", out.getvalue())

        out = StringIO()
        call_command("list_permissions", "--sections", "roles", stdout=out)
        self.assertNotIn("List of teams", out.getvalue())
        self.assertIn("List of built-in roles", out.getvalue())


class InviteUserCommandTest(TestCase):
    email = "deploy-admin@example.com"
    team = "Deployment team"
    group: Group

    @classmethod
    def setUpTestData(cls) -> None:
        cls.group = Group.objects.create(name=cls.team)

    def invite(self, **options: str | bool) -> str:
        output = StringIO()
        call_command(
            "inviteuser", "--team", self.team, self.email, stdout=output, **options
        )
        return output.getvalue()

    def test_bootstrap_superuser_invitation(self) -> None:
        self.assertFalse(User.objects.filter(is_superuser=True).exists())
        output = self.invite(superuser=True, username="deploy-admin", name="Site Admin")

        invitation = Invitation.objects.get(email=self.email, group=self.group)
        self.assertIsNone(invitation.user)
        self.assertTrue(invitation.is_superuser)
        self.assertFalse(invitation.allow_local_password)
        self.assertEqual(invitation.username, "deploy-admin")
        self.assertEqual(invitation.full_name, "Site Admin")
        self.assertEqual(invitation.author.username, "weblate:deployment-invitation")
        self.assertTrue(invitation.author.is_bot)
        self.assertFalse(invitation.author.is_active)
        self.assertFalse(User.objects.filter(is_superuser=True).exists())

        change = Change.objects.get(
            action=ActionEvents.INVITE_USER, user=invitation.author
        )
        self.assertEqual(change.details["email"], self.email)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.email])
        self.assertIn(invitation.get_absolute_url(), mail.outbox[0].body)
        self.assertEqual(output, f"Queued invitation for {self.email}.\n")

    def test_enable_local_password_setup(self) -> None:
        call_command(
            "inviteuser",
            self.email,
            "--team",
            self.team,
            "--superuser",
            "--allow-local-password",
            stdout=StringIO(),
        )
        invitation = Invitation.objects.get(email=self.email, group=self.group)
        self.assertTrue(invitation.allow_local_password)
        self.assertIn(invitation.get_absolute_url(), mail.outbox[0].body)

    def test_local_password_setup_requires_superuser_status(self) -> None:
        with self.assertRaisesMessage(CommandError, "requires superuser status"):
            self.invite(allow_local_password=True)
        self.assertFalse(Invitation.objects.exists())
        self.assertFalse(mail.outbox)

    def test_local_password_setup_rejects_existing_account_addresses(self) -> None:
        user = User.objects.create_user("deploy-admin", self.email.upper())
        with self.assertRaisesMessage(CommandError, "only available for new accounts"):
            self.invite(superuser=True, allow_local_password=True)

        user.email = "primary@example.com"
        user.save(update_fields=["email"])
        social = user.social_auth.create(provider="github", uid="100", id_key="id")
        VerifiedEmail.objects.create(social=social, email=self.email.upper())
        with self.assertRaisesMessage(CommandError, "only available for new accounts"):
            self.invite(superuser=True, allow_local_password=True)
        self.assertFalse(Invitation.objects.exists())
        self.assertFalse(mail.outbox)

    def test_existing_user_receives_superuser_access_on_acceptance(self) -> None:
        user = User.objects.create_user("deploy-admin", self.email.upper())
        TeamMembership.objects.create(user=user, group=self.group)
        self.invite(superuser=True)

        invitation = Invitation.objects.get(user=user, group=self.group)
        self.assertEqual(invitation.email, "")
        self.assertEqual(
            user.auditlog_set.get(activity="invited").params["username"],
            invitation.author.username,
        )
        user.refresh_from_db()
        self.assertFalse(user.is_superuser)
        with self.assertRaisesMessage(CommandError, "is already pending"):
            self.invite(superuser=True)

        invitation.accept(None, user)
        self.assertTrue(user.is_superuser)
        self.assertEqual(
            user.auditlog_set.get(activity="superuser-granted").params["username"],
            invitation.author.username,
        )
        with self.assertRaisesMessage(CommandError, "already has the requested access"):
            self.invite(superuser=True)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD=3600)
    def test_pending_and_expired_invitations(self) -> None:
        call_command("inviteuser", self.email.upper(), team=self.team)
        first = Invitation.objects.get(email__iexact=self.email, group=self.group)
        self.assertFalse(first.is_superuser)
        with self.assertRaisesMessage(CommandError, "is already pending"):
            self.invite()
        self.assertEqual(len(mail.outbox), 1)

        Invitation.objects.filter(pk=first.pk).update(
            timestamp=timezone.now() - timedelta(hours=2)
        )
        self.invite()
        self.assertEqual(len(mail.outbox), 2)
        replacement = (
            Invitation.objects.filter(email=self.email, group=self.group)
            .exclude(pk=first.pk)
            .get()
        )
        self.assertFalse(replacement.is_superuser)

    def test_ordinary_invitation_does_not_block_superuser_invitation(self) -> None:
        self.invite()
        self.invite(superuser=True)
        self.assertCountEqual(
            Invitation.objects.filter(email=self.email).values_list(
                "is_superuser", flat=True
            ),
            [False, True],
        )

    def test_invalid_input(self) -> None:
        with self.assertRaisesMessage(CommandError, "--team"):
            call_command("inviteuser", self.email)
        with self.assertRaisesMessage(CommandError, "Enter a valid e-mail address"):
            call_command("inviteuser", "invalid", team=self.team)
        with self.assertRaisesMessage(CommandError, "username"):
            self.invite(username=".invalid")
        with self.assertRaisesMessage(CommandError, "full_name"):
            self.invite(name="Invalid\nName")
        self.assertFalse(Invitation.objects.exists())
        self.assertFalse(mail.outbox)

    def test_rejects_missing_scoped_or_ambiguous_team(self) -> None:
        project = Project.objects.create(name="Project", slug="project")
        workspace = Workspace.objects.create(name="Workspace")
        Group.objects.create(name="Project team", defining_project=project)
        Group.objects.create(name="Workspace team", defining_workspace=workspace)
        Group.objects.create(name=self.team)
        for team in ("Missing", "Project team", "Workspace team"):
            with (
                self.subTest(team=team),
                self.assertRaisesMessage(CommandError, "No site-wide team"),
            ):
                call_command("inviteuser", self.email, team=team)
        with self.assertRaisesMessage(CommandError, "More than one site-wide team"):
            self.invite()
        self.assertFalse(Invitation.objects.exists())
        self.assertFalse(mail.outbox)

    def test_queuing_failure_rolls_back_invitation(self) -> None:
        user = User.objects.create_user("deploy-admin", self.email)
        with (
            patch(
                "weblate.accounts.tasks.send_mails.delay",
                side_effect=OperationalError("Broker unavailable"),
            ),
            self.assertRaisesMessage(CommandError, "Could not queue the invitation"),
        ):
            self.invite(superuser=True)

        self.assertFalse(Invitation.objects.filter(user=user).exists())
        self.assertFalse(
            Change.objects.filter(action=ActionEvents.INVITE_USER).exists()
        )
        self.assertFalse(user.auditlog_set.filter(activity="invited").exists())
        self.invite(superuser=True)
        self.assertTrue(
            Invitation.objects.filter(user=user, is_superuser=True).exists()
        )
        self.assertEqual(len(mail.outbox), 1)
