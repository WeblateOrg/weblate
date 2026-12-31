# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from functools import wraps
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib import admin
from django.contrib.admin import AdminSite, sites
from django.contrib.admin.views.autocomplete import AutocompleteJsonView
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponseBase, HttpResponseRedirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.cache import never_cache

if TYPE_CHECKING:
    from django.http import HttpRequest

    from weblate.auth.models import AuthenticatedHttpRequest


class WeblateAutocompleteJsonView(AutocompleteJsonView):
    def serialize_result(self, obj, to_field_name: str):
        from weblate.workspaces.models import Workspace  # ruff: ignore[import-outside-top-level]

        if isinstance(obj, Workspace):
            return {"id": str(getattr(obj, to_field_name)), "text": obj.display_name}
        return super().serialize_result(obj, to_field_name)


class WeblateAdminSite(AdminSite):
    site_header = gettext_lazy("Weblate administration")
    site_title = gettext_lazy("Weblate administration")
    index_template = "admin/weblate-index.html"
    enable_nav_sidebar = False

    def admin_view(self, view, cacheable=False):
        @wraps(view)
        def verified_view(
            request: AuthenticatedHttpRequest, *args: object, **kwargs: object
        ) -> HttpResponseBase:
            # Imported here because this site is initialized before app models.
            # ruff: ignore[import-outside-top-level]
            from weblate.accounts.utils import (
                has_recent_sensitive_verification,
                sensitive_verification_redirect,
            )

            # Django leaves login unwrapped; logout must remain available.
            if request.path != reverse(
                "admin:logout", current_app=self.name
            ) and not has_recent_sensitive_verification(request):
                return sensitive_verification_redirect(request, request.get_full_path())
            return view(request, *args, **kwargs)

        # Django's wrapper checks staff permission and CSRF before this view.
        return super().admin_view(verified_view, cacheable=cacheable)

    def autocomplete_view(self, request):
        return WeblateAutocompleteJsonView.as_view(admin_site=self)(request)

    @property
    def login_form(self):  # type: ignore[override]
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.forms import AdminLoginForm

        return AdminLoginForm

    def password_change(
        self, request: HttpRequest, extra_context: dict[str, object] | None = None
    ):
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.sessions import retain_password_session

        with retain_password_session(request):
            return super().password_change(request, extra_context)

    def logout(self, request, extra_context=None):
        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.views import WeblateLogoutView

        return WeblateLogoutView.as_view()(request)

    @method_decorator(never_cache)
    @method_decorator(login_not_required)
    def login(self, request, extra_context=None):
        """
        Display the login form for the given HttpRequest.

        Essentially a copy of django.contrib.admin.sites.AdminSite.login
        """
        # Since this module gets imported in the application's root package,
        # it cannot import models from other applications at the module level,
        # and django.contrib.admin.forms eventually imports User.

        # ruff: ignore[import-outside-top-level]
        from weblate.accounts.views import BaseLoginView

        if request.method == "GET" and self.has_permission(request):
            # Already logged-in, redirect to admin index
            index_path = reverse("admin:index", current_app=self.name)
            return HttpResponseRedirect(index_path)

        context = {
            **self.each_context(request),
            "title": gettext("Sign in"),
            "subtitle": None,
            "app_path": request.get_full_path(),
            "username": request.user.get_username(),
        }
        if (
            REDIRECT_FIELD_NAME not in request.GET
            and REDIRECT_FIELD_NAME not in request.POST
        ):
            context[REDIRECT_FIELD_NAME] = reverse("admin:index", current_app=self.name)
        context.update(extra_context or {})

        defaults = {
            "extra_context": context,
            "authentication_form": self.login_form,
            "template_name": self.login_template or "admin/login.html",
        }
        request.current_app = self.name
        return BaseLoginView.as_view(**defaults)(request)

    @property
    def site_url(self) -> str:  # type: ignore[override]
        if settings.URL_PREFIX:
            return settings.URL_PREFIX
        return "/"

    def each_context(self, request: AuthenticatedHttpRequest):  # type: ignore[override]
        # ruff: ignore[import-outside-top-level]
        from weblate.wladmin.models import ConfigurationError

        result = super().each_context(request)
        empty = [gettext("Object listing turned off")]
        result["empty_selectable_objects_list"] = [empty]
        result["empty_objects_list"] = empty
        result["configuration_errors"] = ConfigurationError.objects.filter(
            ignored=False
        )
        return result


SITE = WeblateAdminSite()


def patch_admin_site() -> None:
    sites.site = admin.site = SITE
