# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from django.contrib.admin import ModelAdmin
from django.contrib.admin.utils import unquote
from django.db import router, transaction
from django.utils.decorators import method_decorator
from django.utils.translation import gettext
from django.views.decorators.debug import sensitive_post_parameters

from weblate.accounts.utils import (
    has_recent_sensitive_verification,
    sensitive_verification_redirect,
)

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse, HttpResponseRedirect

    from weblate.auth.models import AuthenticatedHttpRequest


class SensitiveModelAdmin(ModelAdmin):
    """Require recent verification before sensitive Django admin requests."""

    verify_changeform_reads = False

    @staticmethod
    def requires_admin_verification(request: HttpRequest) -> bool:
        return not has_recent_sensitive_verification(
            cast("AuthenticatedHttpRequest", request)
        )

    def verify_admin_request(self, request: HttpRequest) -> HttpResponseRedirect:
        if request.method == "POST":
            self.message_user(
                request, gettext("Submit the form again after verification.")
            )
        return sensitive_verification_redirect(
            cast("AuthenticatedHttpRequest", request), request.get_full_path()
        )

    @method_decorator(sensitive_post_parameters())
    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        if (
            request.method == "POST" or self.verify_changeform_reads
        ) and self.requires_admin_verification(request):
            if object_id is None or (
                request.method == "POST" and "_saveasnew" in request.POST
            ):
                allowed = self.has_add_permission(request)
            else:
                # The account admin locks rows while processing some POSTs.
                with transaction.atomic(using=router.db_for_write(self.model)):
                    obj = self.get_object(request, unquote(object_id))
                permission = (
                    self.has_change_permission
                    if request.method == "POST"
                    else self.has_view_or_change_permission
                )
                allowed = obj is not None and permission(request, obj)
            if allowed:
                return self.verify_admin_request(request)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def delete_view(
        self,
        request: HttpRequest,
        object_id: str,
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        if request.method == "POST" and self.requires_admin_verification(request):
            obj = self.get_object(request, unquote(object_id))
            if obj is not None and self.has_delete_permission(request, obj):
                return self.verify_admin_request(request)
        return super().delete_view(request, object_id, extra_context)

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        if (
            request.method == "POST"
            and self.has_view_or_change_permission(request)
            and self.requires_admin_verification(request)
        ):
            return self.verify_admin_request(request)
        return super().changelist_view(request, extra_context)
