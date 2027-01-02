# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import TYPE_CHECKING, NoReturn, cast

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils.translation import gettext
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.models import Device
from social_core.exceptions import (
    AuthAssociationError,
    AuthPolicyError,
    AuthResponseError,
    AuthSessionError,
)
from social_core.pipeline.partial import partial
from social_core.pipeline.social_auth import (
    associate_by_email as core_associate_by_email,
)
from social_core.utils import PARTIAL_TOKEN_SESSION_NAME

from weblate.accounts.flows import (
    EMAIL_SENT_SESSION,
    PASSWORD_RESET_AUTH_HASH_SESSION,
    PASSWORD_RESET_SCOPE_SESSION,
    PASSWORD_RESET_USER_SESSION,
    get_email_link_lifetime,
)
from weblate.accounts.forms import UniqueEmailMixin
from weblate.accounts.inactivity import record_account_activity
from weblate.accounts.models import AuditLog, VerifiedEmail
from weblate.accounts.notifications import send_notification_email
from weblate.accounts.strategy import InvitationStrategy, validate_identity
from weblate.accounts.templatetags.authnames import get_auth_name
from weblate.accounts.utils import (
    SESSION_FIRST_FACTOR_SSO,
    adjust_session_expiry,
    clear_pending_first_factor,
    grant_first_factor,
    grant_sensitive_verification,
    has_recent_second_factor,
    has_recent_sensitive_verification,
    invalidate_reset_codes,
    sensitive_verification_redirect,
    set_second_factor_session,
    valid_first_factor_sso_intent,
)
from weblate.auth.models import (
    Invitation,
    InvitationError,
    InvitationExpiredError,
    InvitationRemovedError,
    User,
    get_anonymous,
)
from weblate.auth.utils import get_auth_keys
from weblate.trans.defines import FULLNAME_LENGTH, USERNAME_LENGTH
from weblate.utils import messages
from weblate.utils.email import email_key
from weblate.utils.ratelimit import reset_rate_limit
from weblate.utils.validators import (
    CRUD_RE,
    USERNAME_MATCHER,
    EmailValidator,
    clean_fullname,
    validate_username,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from social_core.backends.base import BaseAuth
    from social_django.models import UserSocialAuth

    from weblate.accounts.strategy import WeblateStrategy
    from weblate.auth.models import AuthenticatedHttpRequest

STRIP_MATCHER = re.compile(r"[^\w\s.@+-]")
CLEANUP_MATCHER = re.compile(r"[-\s]+")
VerifiedEmailList = list[tuple[str, bool]]
GitHubEmailData = Mapping[str, str | bool | None]


def bind_identity(backend, user=None, social=None, **kwargs):
    """Pin the authentication state before social-auth can pause or reload it."""
    if user is None or social is None or kwargs.get("weblate_identity"):
        return None
    identity = [user.pk, social.pk, user.get_session_auth_hash()]
    validate_identity(backend, user, social, identity)
    return {"weblate_identity": identity}


def verify_first_factor_sso(strategy, backend, user, social, **kwargs):
    """Finish first-enrollment proof before normal social login can mutate accounts."""
    request = strategy.request
    intent = request.session.pop(SESSION_FIRST_FACTOR_SSO, None)
    if intent is None:
        # A proof intent lets social_auth() start a provider flow without recent
        # verification, and the callback cannot tell such a flow from ordinary
        # linking once the intent is consumed or replaced. Require the same
        # verification again before a new identity is linked. E-mail additions
        # are verified in email_login() and second-factor users are challenged
        # by verify_recent_second_factor().
        if (
            social is None
            and backend.name != "email"
            and request.user.is_authenticated
            and not request.user.profile.has_2fa
            and not has_recent_sensitive_verification(request)
        ):
            return sensitive_verification_redirect(
                request, f"{reverse('profile')}#security"
            )
        return None
    if not (
        isinstance(intent, dict)
        and valid_first_factor_sso_intent(request, intent, backend.name)
        and social is not None
        and social.pk == intent.get("association")
        and social.user_id == request.user.pk
        and user is not None
        and user.pk == request.user.pk
        and not request.user.profile.has_2fa
    ):
        raise AuthSessionError(
            backend, code="weblate.first_factor_identity_mismatch", stage="pipeline"
        )
    request.session.cycle_key()
    rotate_token(request)
    if intent["target"] == "sensitive":
        grant_sensitive_verification(request)
        next_url = intent.get("next", "")
        if (
            isinstance(next_url, str)
            and next_url.startswith("/")
            and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={request.get_host()}
            )
        ):
            request.sensitive_provider_proof = next_url
            return redirect(next_url)
        return redirect("profile")
    clear_pending_first_factor(request)
    grant_first_factor(request)
    return redirect("totp" if intent["target"] == "totp" else "webauthn-register")


def invalid_invitation(
    strategy, backend, message: str, error: Exception | None = None
) -> NoReturn:
    strategy.request.session.pop("invitation_link", None)
    messages.warning(strategy.request, message)
    messages.warning(
        strategy.request, gettext("The registration link has been invalidated.")
    )
    raise AuthPolicyError(
        backend,
        code="weblate.invitation_invalid",
        stage="pipeline",
        recovery="restart_login",
    ) from error


def get_valid_invitation(
    strategy, backend, invitation_pk: str | None
) -> Invitation | None:
    if not invitation_pk:
        return None

    invitation = Invitation.objects.filter(pk=invitation_pk).first()
    if invitation is None:
        invalid_invitation(
            strategy, backend, gettext("The invitation link is no longer valid.")
        )
    if invitation.is_expired():
        invalid_invitation(strategy, backend, gettext("This invitation has expired."))
    return invitation


def parse_provider_emails(
    data: Iterable[GitHubEmailData],
    backend_name: str,
) -> tuple[str | None, VerifiedEmailList]:
    """Parse e-mails fetched by python-social-auth (GitHub and Gitea)."""
    email: str | None = None
    primary: str | None = None
    public: str | None = None
    emails: VerifiedEmailList = []
    for entry in data:
        address = entry.get("email")
        if not isinstance(address, str):
            continue

        # Skip noreply e-mail only if we need deliverable e-mails
        if backend_name == "github" and address.endswith("@users.noreply.github.com"):
            # Add E-Mail and set is_deliverable to false
            emails.append((address, False))
            continue
        # Skip not verified ones
        if not entry.get("verified"):
            continue

        # Add E-Mail and set is_deliverable to true
        emails.append((address, True))
        if entry.get("visibility") == "public":
            # There is just one public mail, prefer it
            public = address
            continue
        email = address
        if entry.get("primary"):
            primary = address
    return public or primary or email, emails


@partial
def verify_recent_second_factor(
    strategy,
    backend,
    user: User | None,
    social,
    weblate_action,
    current_partial,
    **kwargs,
):
    """Require a fresh factor before linking a new sign-in identity."""
    if (
        user is not None
        and social is None
        and weblate_action == "activation"
        and user.profile.has_2fa
        and not has_recent_second_factor(strategy.request, user=user)
    ):
        set_second_factor_session(strategy.request, user, "", social=True)
        continue_url = f"{reverse('social:complete', args=(backend.name,))}?partial_token={current_partial.token}"
        login_url = reverse(
            "2fa-login", kwargs={"backend": user.profile.get_second_factor_type()}
        )
        return HttpResponseRedirect(f"{login_url}?{urlencode({'next': continue_url})}")
    return None


@partial
def reauthenticate(
    strategy,
    backend,
    user: User,
    social,
    uid,
    weblate_action,
    current_partial,
    **kwargs,
):
    """Force authentication when adding new association."""
    session = strategy.request.session
    confirmed = session.pop("reauthenticate_done", None)
    if weblate_action != "activation":
        return None
    if user and not social and user.has_usable_password():
        association = {
            "backend": backend.name,
            "uid": uid,
            "user_pk": user.pk,
        }
        if confirmed == {
            **association,
            "partial_token": session.get(PARTIAL_TOKEN_SESSION_NAME),
        }:
            return None
        session["reauthenticate"] = {
            **association,
            "partial_token": current_partial.token,
            "backend_verbose": str(get_auth_name(backend.name)),
        }
        return redirect("confirm")
    return None


def has_unverified_email(
    backend: BaseAuth, details: dict[str, Any], social: UserSocialAuth | None
) -> bool:
    """Check whether this provider's address still needs local confirmation."""
    email = details.get("email")
    if not email or not (
        backend.REQUIRES_EMAIL_VALIDATION
        or backend.setting("FORCE_EMAIL_VALIDATION", False)
    ):
        return False
    if social is None:
        return True
    return email_key(email) not in {
        email_key(verified.email) for verified in social.verifiedemail_set.all()
    }


@partial
def require_email(
    strategy: WeblateStrategy,
    backend: BaseAuth,
    details: dict[str, Any],
    weblate_action: str,
    user: User | None = None,
    social: UserSocialAuth | None = None,
    is_new: bool = False,
    **kwargs: object,
) -> dict[str, bool] | None:
    """Force entering e-mail for backends which don't provide it."""
    if backend.name in {"github", "gitea"}:
        response = cast("Mapping[str, Any]", kwargs["response"])
        if "emails" in response:
            email, emails = parse_provider_emails(response["emails"], backend.name)
            details["verified_emails"] = emails
            if email is not None:
                details["email"] = email

    # Remove any pending e-mail validation codes
    if details.get("email") and backend.name == "email":
        verify_email_confirmation(strategy, backend)
        invalidate_reset_codes(emails=(details["email"],))
        # Remove all account reset codes
        if user and weblate_action == "reset":
            invalidate_reset_codes(user=user)

    if user:
        # Force validation of new e-mail address
        if backend.name == "email" or has_unverified_email(backend, details, social):
            return {"is_new": True}

        if user.email:
            return None

    if is_new and not details.get("email"):
        raise AuthResponseError(
            backend, code="profile_email_missing", stage="pipeline", claim="email"
        )
    return None


def validate_invited_address(
    strategy, backend, details, invitation_pk, user, is_new, **kwargs
) -> None:
    """Verify that the invitation proves ownership for this new account."""
    invitation = get_valid_invitation(strategy, backend, invitation_pk)
    if (
        not isinstance(strategy, InvitationStrategy)
        or user is not None
        or not is_new
        or not invitation
        or not invitation.permits_local_password_signup
        or not invitation.matches_email(details.get("email", ""))
    ):
        invalid_invitation(
            strategy, backend, gettext("The invitation link is no longer valid.")
        )


def validate_password_reset(
    backend: BaseAuth,
    details: dict[str, Any],
    user_id: int | None,
    user: User | None = None,
) -> User:
    """Lock and recheck the account bound to an e-mail recovery request."""
    owner = None
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        owner = User.objects.select_for_update().filter(pk=user_id).first()
    match = UniqueEmailMixin.get_email_owner(details.get("email", ""))
    if (
        owner is None
        or match is None
        or match[0].pk != owner.pk
        or (user is not None and user.pk != owner.pk)
    ):
        raise AuthSessionError(
            backend, code="weblate.confirmation_expired", stage="pipeline"
        )
    return owner


def verify_email_confirmation(strategy: WeblateStrategy, backend: BaseAuth) -> None:
    """Allow e-mail confirmation only from a checked Weblate form request."""
    if backend.name == "email" and not getattr(
        strategy.request, "weblate_email_confirmation", False
    ):
        raise AuthPolicyError(
            backend,
            code="weblate.confirmation_not_requested",
            stage="pipeline",
            recovery="restart_login",
        )


def send_validation(strategy, backend, code, partial_token) -> None:
    """Send verification e-mail."""
    verify_email_confirmation(strategy, backend)

    # We need to have existing session
    session = strategy.request.session
    if not session.session_key:
        session.create()
    session[EMAIL_SENT_SESSION] = backend.name

    url = f"{reverse('social:complete', args=(backend.name,))}?verification_code={code.code}&partial_token={partial_token}"

    context = {
        "url": url,
        "validity": get_email_link_lifetime(strategy, backend.name),
        "password_reset_scope": session.get(PASSWORD_RESET_SCOPE_SESSION, ""),
    }

    template = "activation"
    if session.get("password_reset"):
        template = "reset"
    elif session.get("account_remove"):
        template = "remove"
    elif strategy.request.user.is_authenticated:
        template = "verify-email"
        context["contact_form"] = settings.CONTACT_FORM

    # Use None for user to enable linking by e-mail later for the registration
    AuditLog.objects.create(
        strategy.request.user if strategy.request.user.is_authenticated else None,
        strategy.request,
        "sent-email",
        email=code.email,
    )

    # The validation URL is a credential and must not be included in log context.
    transaction.on_commit(
        lambda: send_notification_email(
            None, [code.email], template, info=backend.name, context=context
        )
    )


@partial
def password_reset(
    strategy,
    backend,
    user: User,
    social,
    details,
    weblate_action,
    current_partial,
    **kwargs,
):
    """Set unusable password on reset."""
    if strategy.request is not None and user is not None and weblate_action == "reset":
        # Ownership was verified even if the user leaves before setting a password.
        if not record_account_activity(user, force=True):
            raise AuthSessionError(
                backend, code="weblate.confirmation_expired", stage="pipeline"
            )
        usable_password = user.has_usable_password()
        if usable_password:
            AuditLog.objects.create(
                user,
                strategy.request,
                "reset",
                method=backend.name,
                name=social.uid,
                password=user.password,
            )
        else:
            AuditLog.objects.create(
                user, strategy.request, "reset", method=backend.name, name=social.uid
            )
        # Keep already unusable passwords, so parallel confirmed resets share
        # one state until one of them completes.
        if usable_password:
            user.set_unusable_password()
            user.save(update_fields=["password"])
        # Remove partial pipeline, we do not need it
        strategy.clean_partial_pipeline(current_partial.token)
        session = strategy.request.session
        # Store user ID
        session["perform_reset"] = user.pk
        # A later password change or account lock invalidates this reset.
        session[PASSWORD_RESET_AUTH_HASH_SESSION] = user.get_session_auth_hash()
        # Redirect to form to change password
        return redirect("password_reset")
    return None


@partial
def remove_account(
    strategy,
    backend,
    user: User,
    social,
    details,
    weblate_action: str,
    current_partial,
    **kwargs,
):
    """Set unusable password on reset."""
    if strategy.request is not None and user is not None and weblate_action == "remove":
        # Remove partial pipeline, we do not need it
        strategy.clean_partial_pipeline(current_partial.token)
        # Set short session expiry
        session = strategy.request.session
        session["remove_confirm"] = True
        # Reset rate limit to allow form submission
        reset_rate_limit("remove", strategy.request)
        # Redirect to the confirmation form
        return redirect("remove")
    return None


def verify_open(
    strategy,
    backend,
    user: User,
    weblate_action: str,
    invitation_link: Invitation | None,
    **kwargs,
) -> None:
    """Check whether it is possible to create new user."""
    # Keep ordinary provider callbacks bound to the local user who initiated
    # them. social-auth-core separately enforces this for external partial
    # resumes, but callbacks without a partial still need this application guard.
    current_user = strategy.request.user.pk
    init_user = strategy.request.session.get("social_auth_user")
    if strategy.request.session.session_key and current_user != init_user:
        raise AuthSessionError(
            backend, code="weblate.confirmation_user_mismatch", stage="pipeline"
        )

    # Check whether registration is open
    if (
        not user
        and weblate_action not in {"reset", "remove"}
        and not invitation_link
        and (not settings.REGISTRATION_OPEN or settings.REGISTRATION_ALLOW_BACKENDS)
        and backend.name not in settings.REGISTRATION_ALLOW_BACKENDS
    ):
        raise AuthPolicyError(
            backend,
            code="weblate.registration_disabled",
            stage="pipeline",
            recovery="none",
        )


def store_params(
    strategy: WeblateStrategy,
    backend: BaseAuth,
    user: User | None,
    **kwargs: object,
) -> dict[str, object]:
    """Store Weblate specific parameters in the pipeline."""
    # Map standard Django anonymous user to Weblate database backed one
    request = cast("AuthenticatedHttpRequest", strategy.request)
    if isinstance(request.user, AnonymousUser):
        request.user = get_anonymous()
    # Registering user
    registering_user = user.pk if user and user.is_authenticated else None

    # Pipeline action
    session = request.session
    if session.get("password_reset"):
        action = "reset"
    elif session.get("account_remove"):
        action = "remove"
    else:
        action = "activation"

    invitation = None
    if invitation_pk := (
        strategy.invitation_id
        if isinstance(strategy, InvitationStrategy)
        else session.get("invitation_link")
    ):
        try:
            invitation = Invitation.objects.get(pk=invitation_pk)
        except Invitation.DoesNotExist:
            session.pop("invitation_link", None)
            invitation_pk = None
        else:
            if invitation.is_expired():
                session.pop("invitation_link", None)
                invitation = None
                invitation_pk = None

    params: dict[str, object] = {
        "weblate_auth_pipeline": list(strategy.get_pipeline(backend)),
        "weblate_action": action,
        "registering_user": registering_user,
        "invitation_link": invitation,
        "invitation_pk": str(invitation_pk) if invitation_pk else None,
    }
    if backend.name == "email" and action == "reset":
        params["weblate_reset_user"] = session.get(PASSWORD_RESET_USER_SESSION)
    if (
        backend.name == "email"
        and user is not None
        and user.is_authenticated
        and action == "activation"
        and kwargs.get("social") is None
    ):
        params["weblate_email_auth_hash"] = user.get_session_auth_hash()
    return params


def verify_username(strategy, backend, details, username, user=None, **kwargs) -> None:
    """
    Verify whether username is still free.

    It can happen that user has registered several times or other user has taken the
    username meanwhile.
    """
    if user or not username:
        return
    if User.objects.filter(username=username).exists():
        raise AuthAssociationError(backend, code="username_in_use", stage="pipeline")
    return


def revoke_mail_code(strategy, details, **kwargs) -> None:
    """
    Remove old mail validation code for Python Social Auth.

    PSA keeps them around, but we really don't need them again.
    """
    data = strategy.request_data()
    if "email" in details and details["email"] and "verification_code" in data:
        try:
            code = strategy.storage.code.objects.get(
                code=data["verification_code"], email=details["email"], verified=True
            )
            code.delete()
        except strategy.storage.code.DoesNotExist:
            pass


# ruff: ignore[too-many-positional-parameters]
def ensure_valid(
    strategy,
    backend,
    user: User,
    registering_user,
    weblate_action,
    new_association,
    details,
    invitation_link: Invitation | None = None,
    invitation_pk: str | None = None,
    weblate_reset_user: int | None = None,
    **kwargs,
) -> dict[str, User] | None:
    """Validate account binding and invitations for the activation link."""
    # We allow password reset for unauthenticated users
    if weblate_action == "reset":
        if strategy.request.user.is_authenticated:
            messages.warning(
                strategy.request,
                gettext("You can not complete password reset while signed in."),
            )
            messages.warning(
                strategy.request, gettext("The registration link has been invalidated.")
            )
            raise AuthSessionError(
                backend, code="weblate.confirmation_user_mismatch", stage="pipeline"
            )
        return {
            "user": validate_password_reset(backend, details, weblate_reset_user, user)
        }

    # Preserve Weblate action ownership in addition to core's external-partial
    # binding. This also covers non-partial registration and account workflows.
    current_user = user.pk if user and user.is_authenticated else None

    if (
        new_association
        and registering_user is not None
        and weblate_action == "activation"
    ):
        # A resumed pipeline restores its saved user, who may differ from the
        # person opening the confirmation link.
        request_user = strategy.request.user
        current_user = request_user.pk if request_user.is_authenticated else None

    if current_user != registering_user:
        if registering_user is None:
            messages.warning(
                strategy.request,
                gettext("You can not complete registration while signed in."),
            )
        else:
            messages.warning(
                strategy.request,
                gettext("You can confirm your registration only while signed in."),
            )
        messages.warning(
            strategy.request, gettext("The registration link has been invalidated.")
        )

        raise AuthSessionError(
            backend, code="weblate.confirmation_user_mismatch", stage="pipeline"
        )

    if user is None:
        invitation = (
            get_valid_invitation(strategy, backend, invitation_pk) or invitation_link
        )
        if invitation and invitation.is_expired():
            invalid_invitation(
                strategy, backend, gettext("This invitation has expired.")
            )
        if (
            invitation
            and invitation.email
            and not invitation.matches_email(details.get("email", ""))
        ):
            invalid_invitation(
                strategy,
                backend,
                gettext(
                    "This invitation can be accepted only by the e-mail address "
                    "chosen by the inviter; it can't be used by your account."
                ),
            )

    # Verify if this mail is not used on other accounts
    if new_association:
        if "email" not in details:
            raise AuthResponseError(
                backend, code="profile_email_missing", stage="pipeline", claim="email"
            )
        same = VerifiedEmail.objects.filter(email__iexact=details["email"])
        if user:
            same = same.exclude(social__user=user)

        if not settings.REGISTRATION_REBIND and same.exists():
            raise AuthAssociationError(
                backend,
                code="email_in_use",
                stage="pipeline",
                context={"weblate_owner": same[0].social.user.pk},
            )

        validator = EmailValidator()
        # This raises ValidationError
        validator(details["email"])
    return None


def associate_by_email(strategy, backend, details, user=None, **kwargs):
    """Only rebind a signed-out third-party identity when explicitly enabled."""
    if isinstance(strategy, InvitationStrategy):
        return None
    if (
        user is None
        and backend.name != "email"
        and not settings.REGISTRATION_REBIND
        and (email := details.get("email"))
    ):
        owner = User.objects.filter(email__iexact=email).first()
        if owner is not None:
            raise AuthAssociationError(
                backend,
                code="email_in_use",
                stage="pipeline",
                context={"weblate_owner": owner.pk},
            )
    return core_associate_by_email(backend, details, user=user, **kwargs)


def store_email(strategy, backend, user: User, social, details, **kwargs) -> None:
    """Store verified e-mail."""
    # The email can be empty for some services
    if "verified_emails" in details:
        # For some reason tuples get converted to lists inside python social auth
        current: set[tuple[str, bool]] = set(map(tuple, details["verified_emails"]))
    elif details.get("email"):
        current = {(details["email"], True)}
    else:
        return

    if backend is not None and (
        backend.REQUIRES_EMAIL_VALIDATION
        or backend.setting("FORCE_EMAIL_VALIDATION", False)
    ):
        # Provider-supplied secondary addresses have not passed Weblate's
        # e-mail challenge. Keep only addresses already confirmed on this
        # association and the primary address checked by mail_validation().
        confirmed = {
            email_key(verified.email) for verified in social.verifiedemail_set.all()
        }
        primary = details.get("email")
        if primary:
            primary_key = email_key(primary)
            confirmed.add(primary_key)
            # The completed challenge supersedes any provider-supplied status
            # for the same address, including an undeliverable duplicate.
            current = {entry for entry in current if email_key(entry[0]) != primary_key}
            current.add((primary, True))
        current = {
            (email, deliverable)
            for email, deliverable in current
            if email_key(email) in confirmed
        }

    email_field = VerifiedEmail._meta.get_field("email")  # ruff: ignore[private-member-access]
    valid_emails: set[tuple[str, bool]] = set()
    for email, is_deliverable in current:
        try:
            email_field.clean(email, None)
        except ValidationError:
            continue
        valid_emails.add((email, is_deliverable))
    current = valid_emails

    with transaction.atomic():
        # Serialize provider refreshes and e-mail recovery for this account.
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if kwargs.get("weblate_action") == "reset":
            # A resumed second-factor pipeline can skip ensure_valid(). Check
            # again before it can restore an e-mail verification record.
            locked_user = validate_password_reset(
                backend, details, kwargs.get("weblate_reset_user"), user
            )
        previous = set()
        existing_emails = set()
        for verified in social.verifiedemail_set.order_by("pk"):
            previous.add(email_key(verified.email))
            entry = (verified.email, verified.is_deliverable)
            if entry in current and entry not in existing_emails:
                existing_emails.add(entry)
            else:
                verified.delete()

        for email, is_deliverable in sorted(current - existing_emails):
            social.verifiedemail_set.create(email=email, is_deliverable=is_deliverable)

        remaining = list(VerifiedEmail.objects.filter(social__user=user).order_by("pk"))
        revoked = previous - {email_key(entry.email) for entry in remaining}
        if revoked:
            invalidate_reset_codes(emails=revoked)

        if locked_user.email and email_key(locked_user.email) in revoked:
            replace_revoked_primary(strategy, locked_user, remaining, details)
        # The pipeline continues with the original user instance.
        user.email = locked_user.email


def replace_revoked_primary(
    strategy: WeblateStrategy,
    user: User,
    remaining: list[VerifiedEmail],
    details: dict[str, Any],
) -> None:
    """Replace a primary address only after its last verification disappears."""
    old_email = user.email
    preferred = email_key(details.get("email") or "")
    candidates = sorted(
        remaining, key=lambda entry: email_key(entry.email) != preferred
    )
    user.email = None
    for candidate in candidates:
        if not candidate.is_deliverable:
            continue
        try:
            email = User._meta.get_field("email").clean(candidate.email, user)  # ruff: ignore[private-member-access]
        except ValidationError:
            continue
        if User.objects.filter(email=email).exclude(pk=user.pk).exists():
            continue
        try:
            # A concurrent account may claim the candidate after our check.
            with transaction.atomic():
                user.email = email
                user.save(update_fields=["email"])
        except IntegrityError:
            user.email = None
            continue
        break
    else:
        user.email = None
        user.save(update_fields=["email"])

    # The user already holds the new address, so notifications cannot go to
    # the revoked mailbox. A cleared address does not trigger notifications.
    AuditLog.objects.create(
        user, strategy.request, "email", actor=user, old=old_email, new=user.email
    )
    if user.email:
        messages.warning(
            strategy.request,
            gettext(
                "Your e-mail no longer belongs to a verified account, "
                "it has been changed to {0}."
            ).format(user.email),
        )
    else:
        messages.warning(
            strategy.request,
            gettext(
                "Your account e-mail is no longer verified and has been removed. "
                "Add and verify an e-mail address to recover your password, "
                "then select it as your account e-mail in Account settings "
                "to receive notifications."
            ),
        )


def handle_invite(
    strategy,
    backend,
    user: User,
    social,
    invitation_pk: str | None,
    is_new=False,
    **kwargs,
) -> None:
    if isinstance(strategy, InvitationStrategy):
        invitation = get_valid_invitation(strategy, backend, invitation_pk)
        if not invitation or not is_new or not user or user.has_usable_password():
            invalid_invitation(
                strategy, backend, gettext("The invitation link is no longer valid.")
            )
        invitation.accept(
            cast("AuthenticatedHttpRequest", strategy.request),
            user,
            local_password_signup=True,
        )
        strategy.accepted_user = user
        invitation_pk = None

    # Accept triggering invitation
    if invitation_pk:
        invitation = Invitation.objects.filter(pk=invitation_pk).first()
        if invitation is None:
            strategy.request.session.pop("invitation_link", None)
        elif invitation.is_expired():
            strategy.request.session.pop("invitation_link", None)
            if is_new:
                invalid_invitation(
                    strategy,
                    backend,
                    gettext("This invitation has expired."),
                )
        elif invitation.matches_user(user):
            try:
                invitation.accept(strategy.request, user)
            except InvitationRemovedError:
                strategy.request.session.pop("invitation_link", None)
            except InvitationExpiredError as error:
                invalid_invitation(
                    strategy,
                    backend,
                    gettext("This invitation has expired."),
                    error,
                )
            except InvitationError as error:
                invalid_invitation(
                    strategy,
                    backend,
                    gettext("The invitation link is no longer valid."),
                    error,
                )
            else:
                strategy.request.session.pop("invitation_link", None)
        else:
            strategy.request.session.pop("invitation_link", None)
            if is_new:
                invalid_invitation(
                    strategy,
                    backend,
                    gettext(
                        "This invitation can be accepted only by the e-mail address "
                        "chosen by the inviter; it can't be used by your account."
                    ),
                )
    # Merge possibly pending invitations for this e-mail address
    Invitation.objects.filter(email=user.email, allow_local_password=False).update(
        user=user, email=""
    )


def notify_connect(
    strategy,
    details,
    backend,
    user: User,
    social,
    weblate_action,
    new_association=False,
    is_new=False,
    *,
    registering_user: int | None = None,
    **kwargs,
) -> None:
    """Notify about adding new link."""
    if (
        new_association
        and backend.name == "email"
        and weblate_action == "activation"
        and registering_user == user.pk
    ):
        messages.success(
            strategy.request,
            gettext(
                "Your e-mail address has been added. You can now select it as your "
                "account e-mail address in Account settings."
            ),
        )
    # Adjust possibly pending email confirmation audit logs
    AuditLog.objects.filter(
        user=None,
        activity="sent-email",
        params={"email": details["email"]},
    ).update(user=user)
    if user and not is_new and weblate_action != "reset":
        if new_association:
            action = "auth-connect"
        else:
            action = "login"
            adjust_session_expiry(request=strategy.request, user=user)
        AuditLog.objects.create(
            user,
            strategy.request,
            action,
            method=backend.name,
            name=social.uid,
        )
    # Remove partial pipeline
    session = strategy.request.session
    if PARTIAL_TOKEN_SESSION_NAME in session:
        strategy.clean_partial_pipeline(session[PARTIAL_TOKEN_SESSION_NAME])


def should_sync_username(backend: BaseAuth) -> bool:
    if backend.name == "email":
        return False
    enabled = backend.setting("SYNC_USERNAME")
    if enabled is not None:
        return enabled is True
    if get_auth_keys() - {"email"} != {backend.name}:
        return False
    return backend.name != "saml" or len(backend.setting("ENABLED_IDPS", {})) == 1


def sync_username(
    strategy: WeblateStrategy,
    backend: BaseAuth,
    details: Mapping[str, object],
    user: User,
    weblate_action: str,
    *,
    is_new: bool,
    new_association: bool,
    **kwargs: object,
) -> None:
    """Refresh a returning user's username after second-factor verification."""
    if (
        is_new
        or new_association
        or weblate_action != "activation"
        or strategy.request is None
        or strategy.request.user.is_authenticated
        or not should_sync_username(backend)
    ):
        return

    value = details.get("username")
    if not isinstance(value, str) or not value:
        return
    username = slugify_username(
        strategy.storage.user.clean_username(value[:USERNAME_LENGTH])
    )
    if username == user.username:
        return
    try:
        validate_username(username)
    except ValidationError:
        return

    with transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        old = current.username
        user.username = old
        if (
            old == username
            or not current.is_active
            or current.is_bot
            or current.is_anonymous
        ):
            return
        current.username = username
        try:
            with transaction.atomic():
                current.save(update_fields={"username"})
        except IntegrityError:
            # The case-insensitive unique constraint also handles concurrent claims.
            if User.objects.filter(username=username).exclude(pk=user.pk).exists():
                return
            raise
        AuditLog.objects.create(
            current, strategy.request, "username", old=old, new=username
        )
        user.username = username


def user_full_name(strategy, details, username, user=None, **kwargs) -> None:
    """Update user full name using data from provider."""
    if user and not user.full_name:
        full_name = details.get("fullname") or ""
        full_name = full_name.strip()

        if CRUD_RE.match(full_name):
            full_name = ""

        if not full_name and username:
            full_name = username

        if not full_name and user.username:
            full_name = user.username

        full_name = clean_fullname(full_name)

        # The User model limit is 150 chars
        if len(full_name) > FULLNAME_LENGTH:
            full_name = full_name[:FULLNAME_LENGTH]

        if full_name:
            user.full_name = full_name
            strategy.storage.user.changed(user)


def slugify_username(value):
    """
    Clean up username.

    This is based on Django slugify with exception of lowercasing

    - Converts to ascii
    - Removes not wanted chars
    - Merges whitespaces and - into single -
    """
    value = (
        unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    )

    # Return username if it matches our standards
    if USERNAME_MATCHER.match(value):
        return value

    value = STRIP_MATCHER.sub("", value).strip().lstrip(".")
    return CLEANUP_MATCHER.sub("-", value)


def adjust_primary_mail(strategy, entries, user: User, *args, **kwargs) -> None:
    """Fix primary mail on disconnect."""
    # Remove pending verification codes
    invalidate_reset_codes(user=user, entries=entries)

    # Check remaining verified mails
    verified = VerifiedEmail.objects.filter(social__user=user).exclude(
        social__in=entries
    )
    if verified.filter(email=user.email).exists():
        return

    user.email = verified[0].email
    user.save(update_fields=["email"])
    messages.warning(
        strategy.request,
        gettext(
            "Your e-mail no longer belongs to verified account, "
            "it has been changed to {0}."
        ).format(user.email),
    )


def notify_disconnect(strategy, backend, entries, user: User, **kwargs) -> None:
    """Store verified e-mail."""
    for social in entries:
        AuditLog.objects.create(
            user,
            strategy.request,
            "auth-disconnect",
            method=backend.name,
            name=social.uid,
        )


@partial
def second_factor(strategy, backend, user: User, current_partial, **kwargs):
    """Require a second factor verified for the user being signed in."""
    if not user.profile.has_2fa:
        return None
    session = strategy.request.session
    persistent_id = session.get(DEVICE_ID_SESSION_KEY)
    device = (
        Device.from_persistent_id(persistent_id)
        if isinstance(persistent_id, str)
        else None
    )
    if (
        device is None
        or device.user_id != user.pk
        or (
            kwargs.get("weblate_action") == "activation"
            and kwargs.get("social") is None
            and not has_recent_second_factor(strategy.request, user=user)
        )
    ):
        session.pop(DEVICE_ID_SESSION_KEY, None)
        # Store session indication for second factor
        set_second_factor_session(strategy.request, user, "", social=True)
        # Redirect to second factor login
        continue_url = f"{reverse('social:complete', args=(backend.name,))}?partial_token={current_partial.token}"
        login_params = {"next": continue_url}
        login_url = reverse(
            "2fa-login", kwargs={"backend": user.profile.get_second_factor_type()}
        )
        return HttpResponseRedirect(f"{login_url}?{urlencode(login_params)}")
    return None
