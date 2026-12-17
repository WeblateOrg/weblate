# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Authenticated browser sessions, independent of Django's session store."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth import HASH_SESSION_KEY, update_session_auth_hash
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils.crypto import constant_time_compare

from weblate.auth.models import User

if TYPE_CHECKING:
    from collections.abc import Callable

    from weblate.auth.models import AuthenticatedHttpRequest


def lock_session_user(request: AuthenticatedHttpRequest) -> User:
    """Recheck the original authentication state after waiting for the lock."""
    user = User.objects.select_for_update().get(pk=request.user.pk)
    if not user.is_active or not constant_time_compare(
        request.session.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash()
    ):
        raise PermissionDenied
    return user


def revoke_other_sessions[T](
    request: AuthenticatedHttpRequest, operation: Callable[[User], T]
) -> T:
    """Commit a credential operation and revocation before rotating the store."""
    with transaction.atomic(durable=True):
        user = lock_session_user(request)
        result = operation(user)
        user.session_generation += 1
        User.objects.filter(pk=user.pk).update(
            session_generation=user.session_generation
        )

    request.user.session_generation = user.session_generation
    update_session_auth_hash(request, user)
    return result
