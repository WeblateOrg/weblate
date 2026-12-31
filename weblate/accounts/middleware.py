# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import auth
from django.contrib.auth.models import AnonymousUser
from django.utils.cache import add_never_cache_headers
from django.utils.functional import SimpleLazyObject
from django.utils.translation import activate, get_language, get_language_from_request
from django_otp.middleware import OTPMiddleware

from weblate.accounts.inactivity import record_account_activity
from weblate.accounts.models import set_lang_cookie
from weblate.accounts.sessions import refresh_session, validate_session
from weblate.accounts.utils import (
    SESSION_EXPIRY_SCOPE_2FA,
    adjust_session_expiry,
    get_session_expiry_scope,
)
from weblate.auth.models import get_anonymous
from weblate.utils.change_origin import acting_user_context, set_acting_user

if TYPE_CHECKING:
    from django.http import HttpResponse

    from weblate.auth.models import AuthenticatedHttpRequest


def get_user(request: AuthenticatedHttpRequest):
    """
    Based on django.contrib.auth.middleware.get_user.

    Adds handling of anonymous user which is stored in database.
    """
    if not hasattr(request, "weblate_cached_user"):
        early_user = getattr(request, "pow_authenticated_user", None)
        user = early_user
        if user is None:
            user = auth.get_user(request)
        if isinstance(user, AnonymousUser):
            user = get_anonymous()
        elif user.is_authenticated and (
            not user.is_active
            or (early_user is None and not validate_session(request, user))
        ):
            # Some backends return inactive users from existing sessions.
            auth.logout(request)
            user = get_anonymous()

        request.weblate_cached_user = user
    return request.weblate_cached_user


async def aget_user(request: AuthenticatedHttpRequest):
    """Return the user prepared by Weblate's authentication middleware."""
    if hasattr(request, "weblate_cached_user"):
        return request.weblate_cached_user
    return await sync_to_async(get_user, thread_sensitive=True)(request)


class AuthenticationMiddleware(OTPMiddleware):
    """
    Copy of django.contrib.auth.middleware.AuthenticationMiddleware.

    It subclasses OTPMiddleware to get access to _verify_user_sync.
    """

    def __call__(self, request: AuthenticatedHttpRequest):
        if self._is_async:
            return self.__acall__(request)

        with acting_user_context(None):
            user = self.prepare_request(request)
            response = self.get_response(request)
            return self.finalize_response(request, response, user)

    async def __acall__(self, request: AuthenticatedHttpRequest):  # ruff: ignore[bad-dunder-method-name]
        # Sentry invokes this entry point directly, bypassing __call__.
        with acting_user_context(None):
            user = await sync_to_async(self.prepare_request, thread_sensitive=True)(
                request
            )
            response = await self.get_response(request)
            return await sync_to_async(self.finalize_response, thread_sensitive=True)(
                request, response, user
            )

    def prepare_request(self, request: AuthenticatedHttpRequest):
        # ruff: ignore[import-outside-top-level]
        from weblate.lang.models import Language

        # Django uses lazy object here, but we need the user in pretty
        # much every request, so there is no reason to delay this
        request.user = user = get_user(request)
        request.auser = partial(aget_user, request)
        self._verify_user_sync(request, user)

        if user.is_authenticated:
            scope = get_session_expiry_scope(request=request, user=user, is_login=False)
            if not record_account_activity(
                user, record=scope != SESSION_EXPIRY_SCOPE_2FA
            ):
                auth.logout(request)
                request.user = request.weblate_cached_user = user = get_anonymous()
            else:
                adjust_session_expiry(
                    request=request, user=user, scope=scope, is_login=False
                )
        set_acting_user(user)

        # Get language to use in this request
        if user.is_authenticated and user.profile.language:
            language = user.profile.language
        else:
            language = get_language_from_request(request)

        request.accepted_language = SimpleLazyObject(
            lambda: Language.objects.get_request_language(request)
        )

        # Based on django.middleware.locale.LocaleMiddleware
        activate(language)
        request.LANGUAGE_CODE = get_language() or language

        return user

    @staticmethod
    def finalize_response(
        request: AuthenticatedHttpRequest, response: HttpResponse, user
    ) -> HttpResponse:
        refresh_session(request)
        # Even public HTML includes user-specific navigation when authenticated.
        # Prevent restoring that content after the session ends.
        if user.is_authenticated and response.get("Content-Type", "").startswith(
            "text/html"
        ):
            add_never_cache_headers(response)

        # Update the language cookie if needed
        if user.is_authenticated and user.profile.language != request.COOKIES.get(
            settings.LANGUAGE_COOKIE_NAME
        ):
            set_lang_cookie(response, user.profile)

        return response
