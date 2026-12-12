# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from weblate.accounts.models import AuditLog, VerifiedEmail
from weblate.auth.models import Invitation, User
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Change
from weblate.utils.email import email_key, email_key_expression

if TYPE_CHECKING:
    from collections.abc import Iterable

    from weblate.auth.models import AuthenticatedHttpRequest, Group
    from weblate.lang.models import Language
    from weblate.trans.models import Project
    from weblate.trans.models.backup import BackupAuthorClaim


def address_has_account(email: str, *, exclude_user: User | None = None) -> bool:
    key = email_key(email)
    accounts = User.objects.alias(
        normalized_email=email_key_expression("email")
    ).filter(normalized_email=key)
    verified = VerifiedEmail.objects.alias(
        normalized_email=email_key_expression("email")
    ).filter(normalized_email=key)
    if exclude_user is not None:
        accounts = accounts.exclude(pk=exclude_user.pk)
        verified = verified.exclude(social__user=exclude_user)
    return accounts.exists() or verified.exists()


@transaction.atomic
def create_team_invitation(  # ruff: ignore[too-many-parameters]
    *,
    author: User,
    group: Group,
    request: AuthenticatedHttpRequest | None = None,
    project: Project | None = None,
    user: User | None = None,
    email: str = "",
    username: str = "",
    full_name: str = "",
    is_superuser: bool = False,
    allow_local_password: bool = False,
    limit_languages: Iterable[Language | int] | None = None,
    automatic: bool = False,
    team_admin: bool = False,
    backup_author_claim: BackupAuthorClaim | None = None,
    defer_email: bool = False,
) -> Invitation:
    """Create an invitation and record its actor independently of the request."""
    invitation = Invitation.objects.create(
        author=author,
        automatic=automatic,
        user=user,
        username=username,
        full_name=full_name,
        group=group,
        email=email,
        is_superuser=is_superuser,
        allow_local_password=allow_local_password,
        team_admin=team_admin,
        backup_authorship=backup_author_claim is not None,
    )
    if backup_author_claim is not None:
        backup_author_claim.invitation = invitation
        backup_author_claim.save(update_fields=["invitation"])
    if limit_languages is not None:
        invitation.limit_languages.set(limit_languages)

    if invitation.user:
        details = {"username": invitation.user.username}
    else:
        details = {"email": invitation.email}

    Change.objects.create(
        project=project,
        action=ActionEvents.INVITE_USER,
        user=author,
        details=details,
    )
    if invitation.user:
        audit_details = {"username": author.username}
        if project:
            audit_details["project"] = project.name
            audit_details["method"] = "project"
        AuditLog.objects.create(
            user=invitation.user,
            request=request,
            activity="invited",
            actor=author,
            **audit_details,
        )

    if automatic or defer_email:
        if invitation.email or (invitation.user and invitation.user.email):
            transaction.on_commit(invitation.send_email)
    else:
        invitation.send_email()
    return invitation


@transaction.atomic
@sensitive_variables("user")
def register_invited_superuser(
    request: AuthenticatedHttpRequest, invitation: Invitation, user: User
) -> None:
    # Create an ordinary account first. Acceptance handles authorization and
    # attribution, and any failure rolls back the account and its credentials.
    user.save(force_insert=True)
    invitation.accept(request, user, local_password_signup=True)
    social = user.social_auth.create(
        provider="email", uid=invitation.email, id_key="email"
    )
    VerifiedEmail.objects.create(social=social, email=invitation.email)
    AuditLog.objects.create(user, request, "password", actor=user, method="configured")
