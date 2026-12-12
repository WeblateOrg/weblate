# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Q
from kombu.exceptions import OperationalError

from weblate.auth.bots import InternalBot
from weblate.auth.forms import AdminInviteUserForm, lookup_invited_user
from weblate.auth.invitations import create_team_invitation
from weblate.auth.models import Group, Invitation
from weblate.utils.email import email_key, email_key_expression
from weblate.utils.management.base import BaseCommand

if TYPE_CHECKING:
    from django.core.management.base import CommandParser


class Command(BaseCommand):
    help = "Invite a user by e-mail to a site-wide team"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email", help="E-mail address to invite")
        parser.add_argument(
            "--team", required=True, help="Exact name of a site-wide team"
        )
        parser.add_argument("--username", default="", help="Suggested username")
        parser.add_argument("--name", default="", help="Suggested full name")
        parser.add_argument(
            "--superuser",
            action="store_true",
            help="Grant superuser status when the invitation is accepted",
        )
        parser.add_argument(
            "--allow-local-password",
            action="store_true",
            help="Let a new superuser set a local password using the invitation link",
        )

    @staticmethod
    def get_team(name: str) -> Group:
        # Serialize CLI invitations and acceptance for this team.
        try:
            return Group.objects.select_for_update(no_key=True).get(
                name=name, defining_project=None, defining_workspace=None
            )
        except Group.DoesNotExist as error:
            msg = f"No site-wide team named {name!r} exists."
            raise CommandError(msg) from error
        except Group.MultipleObjectsReturned as error:
            msg = f"More than one site-wide team is named {name!r}."
            raise CommandError(msg) from error

    @transaction.atomic
    def invite(
        self,
        *,
        email: str,
        team: str,
        username: str,
        name: str,
        superuser: bool,
        allow_local_password: bool,
    ) -> str:
        group = self.get_team(team)
        form = AdminInviteUserForm(
            {
                "email": email,
                "group": group.pk,
                "username": username,
                "full_name": name,
                "is_superuser": superuser,
                "allow_local_password": allow_local_password,
            }
        )
        if not form.is_valid():
            raise CommandError(form.errors.as_text())

        email = form.cleaned_data["email"]
        user = None if allow_local_password else lookup_invited_user(email)
        recipient = Q(normalized_email=email_key(email))
        if user is not None:
            if (
                user.is_superuser or not superuser
            ) and user.team_memberships.unlimited().filter(group=group).exists():
                msg = f"{email} already has the requested access."
                raise CommandError(msg)
            recipient |= Q(user=user)

        pending = (
            Invitation.objects.filter(group=group, is_superuser=superuser)
            .alias(normalized_email=email_key_expression("email"))
            .filter(recipient)
            .only("timestamp")
        )
        if any(not invitation.is_expired() for invitation in pending.iterator()):
            msg = f"A matching invitation for {email} is already pending."
            raise CommandError(msg)

        create_team_invitation(
            author=InternalBot.DEPLOYMENT_INVITATION.get_user(),
            group=group,
            user=user,
            email="" if user is not None else email,
            username=form.cleaned_data["username"],
            full_name=form.cleaned_data["full_name"],
            is_superuser=superuser,
            allow_local_password=allow_local_password,
        )
        return email

    def handle(self, *args: object, **options: object) -> None:
        try:
            email = self.invite(
                email=cast("str", options["email"]),
                team=cast("str", options["team"]),
                username=cast("str", options["username"]),
                name=cast("str", options["name"]),
                superuser=cast("bool", options["superuser"]),
                allow_local_password=cast("bool", options["allow_local_password"]),
            )
        except OperationalError as error:
            msg = "Could not queue the invitation e-mail."
            raise CommandError(msg) from error
        self.stdout.write(f"Queued invitation for {email}.")
