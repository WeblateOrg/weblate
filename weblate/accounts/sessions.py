# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Authenticated browser sessions, independent of Django's session store."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    update_session_auth_hash,
)
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Least
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.timezone import now

from weblate.accounts.models import LegacySession, UserSession
from weblate.auth.models import User
from weblate.utils.request import get_ip_address, get_user_agent

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from django.db.models import QuerySet
    from django.http import HttpRequest

    from weblate.auth.models import AuthenticatedHttpRequest


def lock_session_user(request: AuthenticatedHttpRequest) -> User:
    """Recheck the original authentication state after waiting for the lock."""
    user = User.objects.select_for_update().get(pk=request.user.pk)
    if not user.is_active or not constant_time_compare(
        request.session.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash()
    ):
        raise PermissionDenied
    if (
        not active_sessions(user)
        .select_for_update()
        .filter(pk=session_id(request))
        .exists()
    ):
        raise PermissionDenied
    return user


def revoke_other_sessions[T](
    request: AuthenticatedHttpRequest, operation: Callable[[User], T]
) -> T:
    """Commit a credential operation and revocation before rotating the store."""
    with transaction.atomic():
        user = lock_session_user(request)
        result = operation(user)
        identifier = session_id(request)
        generation = user.session_generation + 1
        if (
            not active_sessions(user)
            .filter(pk=identifier)
            .update(generation=generation)
        ):
            raise PermissionDenied
        UserSession.objects.filter(user=user).exclude(pk=identifier).delete()
        LegacySession.objects.filter(user=user).delete()
        User.objects.filter(pk=user.pk).update(session_generation=generation)

        def rotate() -> None:
            # ATOMIC_REQUESTS commits before response middleware refreshes
            # metadata and persists the rotated Django session.
            user.session_generation = generation
            record = getattr(request, "weblate_session", None)
            if record is not None and record.pk == identifier:
                record.generation = user.session_generation
            request.user.session_generation = user.session_generation
            request.weblate_cached_user = request.user
            update_session_auth_hash(request, user)

        transaction.on_commit(rotate)
    return result


SESSION_ID = "weblate:session_id"
ACTIVITY_INTERVAL = timedelta(minutes=5)


def session_id(request: HttpRequest) -> UUID:
    identifier = read_session_id(request)
    if identifier is None:
        raise PermissionDenied
    return identifier


def read_session_id(request: HttpRequest) -> UUID | None:
    value = request.session.get(SESSION_ID)
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


_retained_session: ContextVar[HttpRequest | None] = ContextVar(
    "retained_session", default=None
)


@contextmanager
def retain_password_session(request: HttpRequest) -> Generator[None, None, None]:
    """Retain the initiating session during password checks and changes."""
    token = _retained_session.set(request)
    try:
        yield
    finally:
        _retained_session.reset(token)


def clear_password_sessions(user: User, using: str) -> None:
    """Remove sessions invalidated by a persisted password hash change."""
    sessions = UserSession.objects.using(using).filter(user=user)
    request = _retained_session.get()
    if (
        request is not None
        and request.user == user
        and (identifier := read_session_id(request)) is not None
    ):
        sessions = sessions.exclude(pk=identifier)
        # Checking the current password can persist a stronger hash even if
        # validation of a new password later fails. The views still rotate
        # the session key when granting verification or changing passwords.
        request.session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    sessions.delete()


def active_sessions(user: User) -> QuerySet[UserSession]:
    return UserSession.objects.filter(
        user=user, generation=user.session_generation, expires_at__gt=now()
    )


def create_session(request: HttpRequest, user: User) -> UserSession:
    return UserSession.objects.create(
        user=user,
        generation=user.session_generation,
        expires_at=request.session.get_expiry_date(),
        address=get_ip_address(request) or None,
        user_agent=get_user_agent(request),
        backend=request.session.get(BACKEND_SESSION_KEY, ""),
        oidc_only=request.session.get("oidc_only", False),
    )


def register_login(request: HttpRequest, user: User) -> User | None:
    """Return the locked account only if the original login evidence is valid."""
    current = User.objects.select_for_update().get(pk=user.pk)
    if not current.is_active or not constant_time_compare(
        request.session[HASH_SESSION_KEY], current.get_session_auth_hash()
    ):
        return None
    if SESSION_ID in request.session:
        # Django also emits login for second-factor confirmation.
        return current if validate_session(request, current) else None
    record = create_session(request, current)
    request.session[SESSION_ID] = str(record.pk)
    request.__dict__["weblate_session"] = record
    request.__dict__["weblate_expiry_changed"] = True
    return current


@transaction.atomic
def adopt_session(request: HttpRequest, user: User) -> UserSession | None:
    """Converge concurrent pre-upgrade requests on one logical session."""
    key = (
        request.COOKIES.get(settings.SESSION_COOKIE_NAME) or request.session.session_key
    )
    if user.session_generation or not key:
        return None
    current = User.objects.select_for_update().get(pk=user.pk)
    if current.session_generation or current.password != user.password:
        return None
    # Stable across SECRET_KEY rotation. Never persist a reusable cookie.
    fingerprint = salted_hmac(
        "weblate.accounts.legacy", key, secret=current.password, algorithm="sha256"
    ).hexdigest()
    prior = LegacySession.objects.filter(user=user, pk=fingerprint).first()
    if prior is not None:
        return active_sessions(user).filter(pk=prior.session_id).first()
    record = create_session(request, user)
    LegacySession.objects.create(
        user=user,
        fingerprint=fingerprint,
        session_id=record.pk,
        expires_at=max(
            record.expires_at,
            now() + timedelta(seconds=settings.SESSION_COOKIE_AGE_AUTHENTICATED),
        ),
    )
    return record


def validate_session(request: HttpRequest, user: User) -> bool:
    """Reject missing records and enroll only markerless legacy sessions."""
    if SESSION_ID in request.session:
        identifier = read_session_id(request)
        if identifier is None:
            return False
        record = active_sessions(user).filter(pk=identifier).first()
    else:
        record = adopt_session(request, user)
        if record is not None:
            request.session[SESSION_ID] = str(record.pk)
    request.__dict__["weblate_session"] = record
    return record is not None


def refresh_session(request: HttpRequest) -> None:
    """Follow Weblate's expiry scope after login, OTP and provider processing."""
    record = getattr(request, "weblate_session", None)
    if record is None or read_session_id(request) != record.pk:
        return
    timestamp = now()
    if timestamp - record.last_activity < ACTIVITY_INTERVAL and not getattr(
        request, "weblate_expiry_changed", False
    ):
        return
    # Activity and expiry advance independently. A competing activity update
    # must not suppress a scope change or restore the old deadline.
    sessions = UserSession.objects.filter(
        pk=record.pk,
        generation=record.generation,
        expires_at__gt=timestamp,
    )
    sessions.filter(
        last_activity=record.last_activity, last_activity__lt=timestamp
    ).update(
        last_activity=timestamp,
        address=get_ip_address(request) or None,
        user_agent=get_user_agent(request),
    )
    if not request.session.modified:
        return

    expiry = request.session.get_expiry_date(modification=timestamp)
    if request.session.get("oidc_only"):
        # A fixed deadline may shorten a sliding session, never extend it.
        sessions.update(oidc_only=True, expires_at=Least("expires_at", expiry))
    elif not record.oidc_only:
        # Apply an explicit shortening to the original or a concurrently
        # extended deadline. Never undo another request's shorter scope.
        candidates = sessions.filter(oidc_only=False, expires_at__gte=record.expires_at)
        if expiry >= record.expires_at:
            candidates = candidates.filter(expires_at__lt=expiry)
        candidates.update(expires_at=expiry)


def forget_session(request: HttpRequest, user: User) -> None:
    if user.is_authenticated and (identifier := read_session_id(request)):
        UserSession.objects.filter(
            user=user, generation=user.session_generation, pk=identifier
        ).delete()


def cleanup_sessions() -> None:
    UserSession.objects.filter(
        Q(expires_at__lte=now()) | ~Q(generation=F("user__session_generation"))
    ).delete()
    LegacySession.objects.filter(
        Q(expires_at__lte=now()) | Q(user__session_generation__gt=0)
    ).delete()
