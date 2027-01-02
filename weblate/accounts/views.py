# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import re
import time
from base64 import b32encode
from binascii import unhexlify
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import wraps
from operator import attrgetter
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote

import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME, get_backends
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_not_required, login_required
from django.contrib.auth.views import LoginView, RedirectURLMixin
from django.contrib.messages import ERROR, get_messages
from django.contrib.messages.storage.base import BaseStorage
from django.core.exceptions import (
    ImproperlyConfigured,
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.core.mail.message import EmailMessage
from django.core.signing import BadSignature, SignatureExpired
from django.db import transaction
from django.db.models import Count, Max, Prefetch, Q
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseBase,
    HttpResponseRedirect,
    JsonResponse,
    QueryDict,
)
from django.middleware.csrf import rotate_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.cache import patch_response_headers
from django.utils.crypto import constant_time_compare
from django.utils.decorators import method_decorator
from django.utils.encoding import force_str
from django.utils.functional import cached_property
from django.utils.http import (
    content_disposition_header,
    url_has_allowed_host_and_scheme,
    urlencode,
)
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import (
    DetailView,
    FormView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp import login as otp_login
from django_otp.models import Device
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp_webauthn.exceptions import OTPWebAuthnApiError
from django_otp_webauthn.models import WebAuthnCredential
from django_otp_webauthn.views import (
    BeginCredentialAuthenticationView,
    BeginCredentialRegistrationView,
    CompleteCredentialAuthenticationView,
    CompleteCredentialRegistrationView,
)
from social_core.actions import do_auth
from social_core.backends.base import BaseAuth
from social_core.backends.utils import get_backend
from social_core.exceptions import (
    AuthConfigurationError,
    SocialAuthBaseException,
)
from social_core.utils import PARTIAL_TOKEN_SESSION_NAME, partial_pipeline_result
from social_django.constants import IDP_LAUNCH_FIELD, LaunchBridge
from social_django.utils import (
    Storage,
    is_launch_bridge_enabled,
    load_backend,
    load_strategy,
)
from social_django.views import auth as social_django_auth
from social_django.views import complete, disconnect

from weblate.accounts.auth import WeblateUserBackend
from weblate.accounts.avatar import get_avatar_image, get_fallback_avatar_url
from weblate.accounts.continuation import (
    Submission,
    complete_sensitive_submission,
    matches_second_factor_continuation,
    pending_destination,
    sensitive_operation,
    stage_sensitive_submission,
    start_pending_verification,
)
from weblate.accounts.data import (
    NotificationFrequency,
    NotificationScope,
)
from weblate.accounts.flows import (
    EMAIL_SENT_SESSION,
    PASSWORD_RESET_AUTH_HASH_SESSION,
    PASSWORD_RESET_EMAIL_SESSION,
    PASSWORD_RESET_SCOPE_SESSION,
    PASSWORD_RESET_SCOPE_TOKEN_PARAM,
    PASSWORD_RESET_SCOPE_TOKEN_SESSION,
    PASSWORD_RESET_USER_SESSION,
    get_email_link_lifetime,
    get_signed_password_reset_scope,
)
from weblate.accounts.forms import (
    CommitForm,
    ContactForm,
    DashboardSettingsForm,
    EmailForm,
    EmptyConfirmForm,
    FirstFactorPasswordForm,
    GroupAddForm,
    GroupRemoveForm,
    LanguagesForm,
    LoginForm,
    NotificationDebugForm,
    NotificationForm,
    OTPTokenForm,
    PasswordConfirmForm,
    ProfileForm,
    RegistrationForm,
    ResetForm,
    SetPasswordForm,
    SubscriptionForm,
    TOTPDeviceForm,
    TOTPTokenForm,
    UserDataImportForm,
    UserForm,
    UserSearchForm,
    UserSettingsForm,
    WebAuthnTokenForm,
)
from weblate.accounts.idp_launch import IDP_LAUNCH_SESSION
from weblate.accounts.import_data import import_user_settings
from weblate.accounts.inactivity import account_expiry_days, change_activity
from weblate.accounts.models import (
    AccountActivity,
    AuditLog,
    Subscription,
    VerifiedEmail,
)
from weblate.accounts.notification_debug import (
    NOTIFICATION_DETAIL_LIMIT,
    NotificationDebugger,
)
from weblate.accounts.notifications import (
    NOTIFICATIONS,
    get_email_headers,
    send_notification_email,
)
from weblate.accounts.oidc import prepare_oidc_login
from weblate.accounts.pipeline import adjust_primary_mail
from weblate.accounts.sessions import (
    active_sessions,
    lock_session_user,
    revoke_other_sessions,
    session_id,
)
from weblate.accounts.strategy import (
    InvitationStrategy,
    RemovalStrategy,
    WeblateStrategy,
)
from weblate.accounts.tasks import notify_email_conflict
from weblate.accounts.templatetags.authnames import get_auth_name
from weblate.accounts.utils import (
    FIRST_FACTOR_VERIFY_SECONDS,
    SESSION_FIRST_FACTOR_GRANT,
    SESSION_FIRST_FACTOR_SSO,
    SESSION_FIRST_WEBAUTHN_NAME,
    SESSION_SECOND_FACTOR_HASH,
    SESSION_SECOND_FACTOR_SOCIAL,
    SESSION_SECOND_FACTOR_TIMESTAMP,
    SESSION_SECOND_FACTOR_TOTP,
    SESSION_SECOND_FACTOR_USER,
    SESSION_SENSITIVE_FACTOR_GRANT,
    SESSION_WEBAUTHN_AUDIT,
    TOTP_ENROLLMENT_SECONDS,
    adjust_session_expiry,
    clear_pending_first_factor,
    clear_second_factor_session,
    get_key_name,
    grant_first_factor,
    grant_sensitive_verification,
    has_first_factor_grant,
    has_recent_first_factor_verification,
    has_recent_second_factor,
    has_recent_sensitive_verification,
    lock_user,
    remove_user,
    require_sensitive_verification,
    reset_api_token,
    second_factor_verification_redirect,
    sensitive_verification_redirect,
    set_second_factor_session,
    valid_first_factor_sso_intent,
)
from weblate.accounts.visibility import (
    can_browse_users,
    can_search_scoped_users,
    check_profile_access,
    contributor_translations,
    filter_contributor_changes,
    is_resource_bounded,
    profile_response,
)
from weblate.auth.audit import audit_team_changes
from weblate.auth.decorators import check_account_edit_access, check_management_access
from weblate.auth.forms import UserEditForm
from weblate.auth.models import Group, Invitation, User, get_anonymous
from weblate.auth.utils import (
    format_address,
    format_membership_limit_language_codes,
    get_auth_keys,
    prefetch_membership_limit_languages,
    validate_admin_team_assignment,
    validate_team_assignable_user,
)
from weblate.billing.defines import TRIAL_DAYS, TRIAL_PLAN_SLUG
from weblate.logger import LOGGER
from weblate.trans.defines import CATEGORY_DEPTH
from weblate.trans.models import Change, Component, Project, Suggestion, Translation
from weblate.trans.models.component import translation_prefetch_tasks
from weblate.trans.models.project import prefetch_project_flags
from weblate.trans.tasks import (
    cleanup_user_contributions as cleanup_user_contributions_task,
)
from weblate.trans.tasks import (
    revert_user_edits as revert_user_edits_task,
)
from weblate.trans.util import redirect_next, sort_unicode
from weblate.utils import messages
from weblate.utils.errors import add_breadcrumb, log_handled_exception, report_error
from weblate.utils.hash import calculate_checksum
from weblate.utils.ratelimit import check_rate_limit, session_ratelimit_post
from weblate.utils.request import get_ip_address, get_user_agent
from weblate.utils.search import SearchQueryError, parse_query
from weblate.utils.stats import prefetch_stats
from weblate.utils.validators import (
    WeblateURLValidator,
    validate_code_site_url,
    validate_contact_url,
    validate_profile_url,
)
from weblate.utils.version import USER_AGENT
from weblate.utils.views import aparse_path, get_paginator
from weblate.utils.zammad import (
    ZammadError,
    ZammadInvalidEmailError,
    submit_zammad_ticket,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from django.forms import Form

    from weblate.accounts.forms import ProfileBaseForm
    from weblate.accounts.types import DeviceType
    from weblate.auth.models import AuthenticatedHttpRequest

CONTACT_TEMPLATE = """
Message from %(name)s <%(email)s>:

%(message)s
"""


MESSAGE_TEMPLATE = """
{message}

--
User: {username}
IP address: {address}
User agent: {agent}
"""

CONTACT_SUBJECTS = {
    "lang": "New language request",
    "reg": "Registration problems",
    "hosting": "Commercial hosting",
    "account": "Suspicious account activity",
    "trial": "Trial extension request",
    "ssh": "SSH host key verification",
}

ANCHOR_RE = re.compile(r"^#[a-z]+$")


@dataclass(frozen=True)
class AuthErrorPolicy:
    response: HttpResponse | None
    reportable: bool
    cause: str
    handled: bool = True


NOTIFICATION_PREFIX_TEMPLATE = "notifications__{}"

# Override python-social-auth User-Agent header
settings.SOCIAL_AUTH_USER_AGENT = USER_AGENT


@method_decorator(login_not_required, name="dispatch")
class EmailSentView(TemplateView):
    r"""Class for rendering "E-mail sent" page."""

    template_name = "accounts/email-sent.html"

    do_password_reset: bool
    do_account_remove: bool
    email_backend: str

    def get_context_data(self, **kwargs):
        """Create context for rendering page."""
        context = super().get_context_data(**kwargs)
        context["validity"] = get_email_link_lifetime(
            load_strategy(self.request), self.email_backend
        )
        context["is_reset"] = False
        context["is_remove"] = False
        context["is_email_verification"] = False
        if self.do_password_reset:
            context["title"] = gettext("Password reset")
            context["is_reset"] = True
        elif self.do_account_remove:
            context["title"] = gettext("Remove account")
            context["is_remove"] = True
        elif self.request.user.is_authenticated:
            context["title"] = gettext("E-mail verification")
            context["is_email_verification"] = True
        else:
            context["title"] = gettext("User registration")

        return context

    def get(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        backend = request.session.pop(EMAIL_SENT_SESSION, None)
        if not backend:
            return redirect("home")

        self.email_backend = backend if isinstance(backend, str) else "email"
        self.do_password_reset = request.session["password_reset"]
        self.do_account_remove = request.session["account_remove"]

        # Remove session for not authenticated user here.
        # It is no longer needed and will just cause problems
        # with multiple registrations from single browser.
        if not request.user.is_authenticated:
            request.session.flush()

        return super().get(request, *args, **kwargs)


def mail_admins_contact(
    request: AuthenticatedHttpRequest,
    *,
    subject: str,
    message: str,
    context: dict[str, Any],
    name: str,
    email: str,
    to: list[str],
    raise_invalid_email: bool = False,
) -> bool:
    """Return whether the mail backend or Zammad accepted the message."""
    LOGGER.info("contact form from %s", calculate_checksum(email))
    subject = f"{settings.EMAIL_SUBJECT_PREFIX}{subject}"
    body = MESSAGE_TEMPLATE.format(
        message=message % context,
        address=get_ip_address(request),
        agent=get_user_agent(request),
        username=request.user.username,
    )

    if not to and settings.ADMINS:
        to = list(settings.ADMINS)
    elif not settings.ADMINS:
        messages.error(request, gettext("Could not send message to administrator."))
        LOGGER.error("ADMINS not configured, cannot send message")
        return False

    if settings.ZAMMAD_URL and len(to) == 1 and to[0].endswith("@weblate.org"):
        try:
            submit_zammad_ticket(
                title=subject,
                body=body,
                name=name,
                email=email,
            )
        except ZammadError as error:
            if raise_invalid_email and isinstance(error, ZammadInvalidEmailError):
                raise
            messages.error(request, str(error))
            return False
    else:
        headers = get_email_headers("contact")
        sender = format_address(name, email)

        if settings.CONTACT_FORM == "reply-to":
            headers["Reply-To"] = sender
            from_email = settings.DEFAULT_FROM_EMAIL
        else:
            from_email = sender

        mail = EmailMessage(
            subject=subject, body=body, to=to, from_email=from_email, headers=headers
        )

        if not mail.send(fail_silently=False):
            messages.error(request, gettext("Could not send message to administrator."))
            return False

    messages.success(
        request,
        gettext("Your request has been sent, you will shortly hear from us."),
    )
    return True


def redirect_profile(page: str | None = None):
    url = reverse("profile")
    if page and ANCHOR_RE.match(page):
        url = f"{url}{page}"
    return HttpResponseRedirect(url)


def get_notification_forms(request: AuthenticatedHttpRequest, *, data=None, query=None):
    if query is None:
        query = request.GET
    user = request.user
    subscriptions: dict[tuple[NotificationScope, int, int], dict[str, int]] = (
        defaultdict(dict)
    )
    initials: dict[tuple[NotificationScope | int, int, int], dict[str, Any]] = {}
    key: tuple[NotificationScope, int, int]

    # Ensure watched, admin and all scopes are visible
    for needed in (
        NotificationScope.SCOPE_WATCHED,
        NotificationScope.SCOPE_ADMIN,
        NotificationScope.SCOPE_ALL,
    ):
        key = (needed, -1, -1)
        subscriptions[key] = {}
        initials[key] = {"scope": needed, "project": None, "component": None}
    active = (NotificationScope.SCOPE_WATCHED, -1, -1)

    # Include additional scopes from request
    if "notify_project" in query:
        try:
            project = user.allowed_projects.get(pk=query["notify_project"])
        except (ObjectDoesNotExist, ValueError):
            pass
        else:
            active = key = (NotificationScope.SCOPE_PROJECT, project.pk, -1)
            subscriptions[key] = {}
            initials[key] = {
                "scope": NotificationScope.SCOPE_PROJECT,
                "project": project,
                "component": None,
            }
    if "notify_component" in query:
        try:
            component = Component.objects.filter_access(user).get(
                pk=query["notify_component"],
            )
        except (ObjectDoesNotExist, ValueError):
            pass
        else:
            active = key = (NotificationScope.SCOPE_COMPONENT, -1, component.pk)
            subscriptions[key] = {}
            initials[key] = {
                "scope": NotificationScope.SCOPE_COMPONENT,
                "component": component,
            }

    # Populate scopes from the database
    for subscription in user.subscription_set.filter_access(user).select_related(
        "project", "component"
    ):
        key = (
            subscription.scope,
            subscription.project_id or -1,
            subscription.component_id or -1,
        )
        subscriptions[key][subscription.notification] = subscription.frequency
        initials[key] = {
            "scope": subscription.scope,
            "project": subscription.project,
            "component": subscription.component,
        }

    # Generate forms
    for i, details in enumerate(sorted(subscriptions.items())):
        yield NotificationForm(
            user=user,
            show_default=i > 1,
            removable=i > 2,
            subscriptions=details[1],
            is_active=details[0] == active,
            initial=initials[details[0]],
            prefix=NOTIFICATION_PREFIX_TEMPLATE.format(i),
            data=data,
        )
    for i in range(len(subscriptions), 200):
        prefix = NOTIFICATION_PREFIX_TEMPLATE.format(i)
        if data is not None and f"{prefix}-scope" in data:
            yield NotificationForm(
                user=user,
                show_default=i > 1,
                removable=i > 2,
                subscriptions={},
                is_active=i == 0,
                prefix=prefix,
                data=data,
                initial=initials[active],
            )


@never_cache
@login_required
def user_profile(request: AuthenticatedHttpRequest):
    if request.method == "POST":
        return submit_profile(request, Submission(request.POST, request.GET))
    return profile_settings(request)


@sensitive_operation("account-profile")
def submit_profile(request: AuthenticatedHttpRequest, submission: Submission):
    return profile_settings(request, submission)


def profile_settings(
    request: AuthenticatedHttpRequest, submission: Submission | None = None
):
    data = submission.data if submission is not None else None
    user = request.user
    if request.method == "POST":
        check_account_edit_access(user)
    profile = user.profile
    profile.fixup_profile(request)

    form_classes: list[type[ProfileBaseForm | UserForm]] = [
        LanguagesForm,
        SubscriptionForm,
        UserSettingsForm,
        DashboardSettingsForm,
        ProfileForm,
        CommitForm,
        UserForm,
    ]
    form_tabs = (
        "#languages",
        "#notifications",
        "#preferences",
        "#preferences",
        "#profile",
        "#account",
        "#account",
    )
    active_tab = data.get("activetab") if data is not None else None
    if active_tab and active_tab not in form_tabs:
        return HttpResponseBadRequest("Unknown profile tab")

    forms = [
        form(
            data if not active_tab or active_tab == tab else None,
            instance=user if form is UserForm else profile,
        )
        for form, tab in zip(form_classes, form_tabs, strict=True)
    ]
    forms.extend(
        get_notification_forms(
            request,
            data=data if active_tab in {None, "#notifications"} else None,
            query=submission.query if submission is not None else None,
        )
    )
    if active_tab:
        submitted_forms = [
            form
            for form, tab in zip(forms[:7], form_tabs, strict=True)
            if tab == active_tab
        ]
        if active_tab == "#notifications":
            submitted_forms.extend(forms[7:])
    else:
        submitted_forms = forms
    all_backends = get_auth_keys()
    form_errors = False

    if data is not None:
        if any(
            isinstance(form, (UserForm, CommitForm)) for form in submitted_forms
        ) and not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(
                request, "account-profile", f"{reverse('profile')}#account"
            )
        validation_results = [form.is_valid() for form in submitted_forms]
        form_errors = not all(validation_results)
        if not form_errors:
            # Save changes
            for form in submitted_forms:
                if hasattr(form, "audit"):
                    form.audit(request)
                form.save()

            messages.success(request, gettext("Your profile has been updated."))

            # Redirect after saving (and possibly changing language)
            return redirect_profile(active_tab)
    elif not user.has_usable_password() and "email" in all_backends:
        messages.warning(request, render_to_string("accounts/password-warning.html"))

    social = user.social_auth.all()
    social_names = [assoc.provider for assoc in social]
    new_backends = [
        x for x in sorted(all_backends) if x == "email" or x not in social_names
    ]
    user_translation_ids = set(
        Change.objects.filter(
            user=user, timestamp__gte=timezone.now() - timedelta(days=90)
        ).values_list("translation", flat=True)
    )
    license_components = (
        Component.objects.filter_access(user)
        .filter(translation__id__in=user_translation_ids)
        .prefetch(alerts=False)
        .distinct()
    )
    license_components = sorted(
        (
            component
            for component in license_components
            if component.effective_license
            and component.effective_license != "proprietary"
        ),
        key=lambda component: component.effective_license,
    )

    from weblate.workspaces.models import Workspace  # ruff: ignore[import-outside-top-level]

    agreements = (
        user.contributoragreement_set.order()
        .select_related(
            "project",
            *(
                "__".join([scope] + ["category"] * depth + ["project"])
                for scope, max_depth in (
                    ("component", CATEGORY_DEPTH),
                    ("category", CATEGORY_DEPTH - 1),
                )
                for depth in range(max_depth + 1)
            ),
        )
        .prefetch_related(
            Prefetch("workspace", queryset=Workspace.objects.with_display_names())
        )
    )

    return render(
        request,
        "accounts/profile.html",
        {
            "languagesform": forms[0],
            "subscriptionform": forms[1],
            "usersettingsform": forms[2],
            "dashboardsettingsform": forms[3],
            "profileform": forms[4],
            "commitform": forms[5],
            "userform": forms[6],
            "notification_forms": forms[7:],
            "all_forms": forms,
            "active_tab": active_tab,
            "form_errors": form_errors,
            "userdata_import_form": UserDataImportForm(),
            "user_groups": user.groups.select_related(
                "defining_project", "defining_workspace"
            )
            .prefetch_related("roles", "projects", "languages", "components")
            .order(),
            "profile": profile,
            "title": gettext("User profile"),
            "licenses": license_components,
            "agreements": agreements,
            "associated": social,
            "new_backends": new_backends,
            "has_email_auth": "email" in all_backends,
            "auditlog": user.auditlog_set.order()[:20],
            "active_sessions": active_sessions(user)
            .annotate(is_current=Q(pk=session_id(request)))
            .order_by("-is_current", "-last_activity", "pk"),
            "saved_searches": user.savedsearch_set.order(),
            "totp_keys": user.totpdevice_set.filter(confirmed=True),
            "webauthn_keys": user.webauthncredential_set.all(),
            "recovery_keys_count": StaticToken.objects.filter(
                device__user=user
            ).count(),
        },
    )


@login_required
@require_sensitive_verification
@session_ratelimit_post("remove")
@never_cache
def user_remove(request: AuthenticatedHttpRequest):
    if request.method == "POST":
        check_account_edit_access(request.user)
    is_confirmation = "remove_confirm" in request.session
    if not is_confirmation and not request.user.email:
        messages.error(
            request,
            gettext(
                "An account e-mail address is required to confirm account removal."
            ),
        )
        return redirect_profile("#account")
    form_class = (
        PasswordConfirmForm
        if not is_confirmation and request.user.has_usable_password()
        else EmptyConfirmForm
    )
    confirm_form = form_class(
        request, request.POST if request.method == "POST" else None
    )
    if request.method == "POST" and confirm_form.is_valid():
        if is_confirmation:
            remove_user(request.user, request)
            rotate_token(request)
            auth_logout(request)
            messages.success(request, gettext("Your account has been removed."))
            return redirect("home")

        store_userid(request, remove=True)
        request.GET = {"email": request.user.email}  # type: ignore[assignment]
        AuditLog.objects.create(
            request.user, request, "removal-request", email=request.user.email
        )
        return send_email_confirmation(request)

    return render(
        request,
        "accounts/removal.html",
        {"confirm_form": confirm_form, "is_confirmation": is_confirmation},
    )


@session_ratelimit_post("confirm")
@login_not_required
@never_cache
def confirm(request: AuthenticatedHttpRequest):
    details = request.session.get("reauthenticate")
    if not details:
        return redirect("home")
    if not details.get("partial_token"):
        # Confirmations started before token binding cannot authorize a
        # resumed pipeline. Discard them on submission and require a fresh
        # confirmation without letting a GET erase a completed proof.
        if request.method == "POST":
            request.session.pop("reauthenticate", None)
            request.session.pop("reauthenticate_done", None)
        return redirect("home")

    if request.method == "POST":
        confirm_form = PasswordConfirmForm(
            request, request.POST, user=User.objects.get(pk=details["user_pk"])
        )
        if confirm_form.is_valid():
            request.session.pop("reauthenticate")
            request.session["reauthenticate_done"] = {
                key: details[key]
                for key in ("backend", "uid", "user_pk", "partial_token")
            }
            return redirect("social:complete", backend=details["backend"])
    else:
        confirm_form = PasswordConfirmForm(request)

    context = {"confirm_form": confirm_form}
    context.update(details)

    return render(request, "accounts/confirm.html", context)


def get_initial_contact(request: AuthenticatedHttpRequest):
    """Fill in initial contact form fields from request."""
    initial = {}
    if request.user.is_authenticated:
        initial["name"] = request.user.full_name
        initial["email"] = request.user.email
    return initial


@never_cache
@login_not_required
def contact(request: AuthenticatedHttpRequest):
    if settings.CONTACT_FORM == "disabled":
        msg = "Contact form is disabled."
        raise Http404(msg)

    show_form = False
    if request.method == "POST":
        show_form = True
        form = ContactForm(
            request=request,
            hide_captcha=request.user.is_authenticated,
            data=request.POST,
        )
        if not check_rate_limit("message", request):
            messages.error(
                request, gettext("Too many messages sent, please try again later.")
            )
        elif form.is_valid():
            try:
                mail_admins_contact(
                    request,
                    subject=form.cleaned_data["subject"],
                    message=CONTACT_TEMPLATE,
                    context=form.cleaned_data,
                    name=form.cleaned_data["name"],
                    email=form.cleaned_data["email"],
                    to=settings.ADMINS_CONTACT,
                    raise_invalid_email=True,
                )
            except ZammadInvalidEmailError as error:
                form.add_error("email", str(error))
                # Successful validation consumed the submitted CAPTCHA challenges.
                if form.fields["captcha"].required:
                    form.data = form.data.copy()
                    form.data.pop("captcha", None)
                    form.generate_captcha()
                if form.fields["altcha"].required:
                    form.store_challenge()
            else:
                return redirect("home")
    else:
        initial = get_initial_contact(request)
        if request.GET.get("t") in CONTACT_SUBJECTS:
            initial["subject"] = CONTACT_SUBJECTS[request.GET["t"]]
            show_form = True
        if request.GET.get("topic") == "server":
            show_form = True
        form = ContactForm(
            request=request, hide_captcha=request.user.is_authenticated, initial=initial
        )

    return render(
        request,
        "accounts/contact.html",
        {"form": form, "title": gettext("Contact"), "show_form": show_form},
    )


@login_required
@session_ratelimit_post("hosting")
@never_cache
def hosting(request: AuthenticatedHttpRequest):
    """Form for hosting request."""
    if not settings.OFFER_HOSTING:
        return redirect("home")

    # ruff: ignore[import-outside-top-level]
    from weblate.billing.models import Billing

    billings = (
        Billing.objects.for_user(request.user)
        .filter(state=Billing.STATE_TRIAL)
        .prefetch()
        .order_by("-payment", "expiry")
    )

    return render(
        request,
        "accounts/hosting.html",
        {
            "title": gettext("Hosting"),
            "billings": billings,
            "trial_days": TRIAL_DAYS,
        },
    )


@login_required
@session_ratelimit_post("trial")
@never_cache
def trial(request: AuthenticatedHttpRequest):
    """Form for hosting request."""
    if not settings.OFFER_HOSTING:
        return redirect("home")

    plan = request.POST.get("plan", TRIAL_PLAN_SLUG)
    if plan not in {"libre", TRIAL_PLAN_SLUG}:
        return HttpResponseBadRequest(
            gettext("Invalid trial plan."),
            content_type="text/plain; charset=utf-8",
        )

    # Avoid frequent requests for a trial for same user
    if plan != "libre" and request.user.auditlog_set.filter(activity="trial").exists():
        messages.error(
            request,
            gettext(
                "Seems you've already requested a trial period recently. "
                "Please contact us with your inquiry so we can find the "
                "best solution for you."
            ),
        )
        return redirect(f"{reverse('contact')}?t=trial")

    if request.method == "POST":
        # ruff: ignore[import-outside-top-level]
        from weblate.billing.models import Billing, BillingEvent, Plan

        AuditLog.objects.create(request.user, request, "trial")
        billing = Billing.objects.create(
            plan=Plan.objects.get(slug=plan),
            state=Billing.STATE_TRIAL,
            expiry=timezone.now() + timedelta(days=TRIAL_DAYS),
        )
        billing.billinglog_set.create(event=BillingEvent.CREATED, user=request.user)
        billing.workspace.add_owner(request.user, request)
        messages.info(
            request,
            gettext(
                "Your trial period is now up and running; "
                "create your translation project and start Weblating!"
            ),
        )
        return redirect(f"{reverse('create-project')}?workspace={billing.workspace_id}")

    return render(
        request,
        "accounts/trial.html",
        {
            "title": gettext("Gratis trial"),
            "trial_days": TRIAL_DAYS,
            "trial_plan": TRIAL_PLAN_SLUG,
        },
    )


@method_decorator(login_required, name="dispatch")
@method_decorator(profile_response, name="dispatch")
class UserNotifications(DetailView):
    model = User
    template_name = "accounts/notification_debug.html"
    slug_field = "username"
    slug_url_kwarg = "user"
    context_object_name = "page_user"
    request: AuthenticatedHttpRequest

    def get_object(self, queryset=None):
        user = super().get_object(queryset)
        check_profile_access(self.request.user, user)
        if user.pk != self.request.user.pk:
            check_management_access(self.request, "user.edit")
        return user

    def get_queryset(self):
        return super().get_queryset().select_related("profile")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = gettext("Notification diagnostics for %(user)s") % {
            "user": self.object
        }
        context.update(self.get_notification_context())
        return context

    def get_notification_context(self) -> dict[str, Any]:
        request = self.request
        user = self.object
        submitted = "notification_target" in request.GET
        form = NotificationDebugForm(request, request.GET if submitted else None)
        groups: list[dict[str, Any]] = []
        subscriptions = list(
            user.subscription_set.filter(
                Q(project__isnull=True, component__isnull=True)
                | Q(component__isnull=True, project__in=request.user.allowed_projects)
                | Q(component__in=Component.objects.filter_access(request.user))
            )
            .select_related("project", "component__project", "component__category")
            .order()
        )
        for scope in NotificationScope:
            scoped_groups: dict[int | None, list[Subscription]] = defaultdict(list)
            for subscription in subscriptions:
                if subscription.scope != scope:
                    continue
                target = subscription.component or subscription.project
                scoped_groups[target.pk if target else None].append(subscription)
            groups.extend(
                {
                    "label": scope.label,
                    "target": rows[0].component or rows[0].project,
                    "subscriptions": rows,
                }
                for rows in scoped_groups.values()
            )
        watched_projects = (
            user.profile.watched.all() & request.user.allowed_projects
        ).order()
        languages = user.profile.languages.all()
        watched_count = watched_projects.count()
        language_count = languages.count()
        context = {
            "notification_form": form,
            "notification_subscription_groups": groups,
            "notification_detail_limit": NOTIFICATION_DETAIL_LIMIT,
            "notification_watched_count": watched_count,
            "notification_language_count": language_count,
            "notification_watched_projects": list(
                watched_projects[:NOTIFICATION_DETAIL_LIMIT]
            )
            if watched_count <= NOTIFICATION_DETAIL_LIMIT
            else [],
            "notification_languages": sort_unicode(
                languages[:NOTIFICATION_DETAIL_LIMIT], str
            )
            if language_count <= NOTIFICATION_DETAIL_LIMIT
            else [],
        }
        if submitted and form.is_valid():
            target = form.cleaned_data["notification_target"]
            try:
                summary = NotificationDebugger(user).inspect(target, request.user)
            except ValidationError as error:
                form.add_error("notification_target", error)
                return context
            context.update(
                {
                    "notification_debug_target": target,
                    "notification_results": summary.results,
                    "notification_summary": summary,
                }
            )
        return context


@require_GET
@never_cache
def team_search(request: AuthenticatedHttpRequest) -> JsonResponse:
    """Look up teams without loading the site's complete team list."""
    check_management_access(request, "user.edit")
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        return JsonResponse({"error": "Invalid page."}, status=400)
    if page < 1 or page > 10000:
        return JsonResponse({"error": "Invalid page."}, status=400)
    query = request.GET.get("q", "").strip()[:200]
    from weblate.workspaces.models import Workspace  # ruff: ignore[import-outside-top-level]

    groups = Group.objects.select_related("defining_project").annotate(
        workspace_label=Workspace.objects.display_name_for("defining_workspace_id")
    )
    if query:
        groups = groups.filter(
            Q(name__icontains=query)
            | Q(defining_project__name__icontains=query)
            | Q(workspace_label__icontains=query)
        )
    offset = (page - 1) * 25
    matches = list(
        groups.order_by("defining_project__name", "workspace_label", "name", "pk")[
            offset : offset + 26
        ]
    )
    return JsonResponse(
        {
            "results": [
                {
                    "id": group.pk,
                    "text": group.long_name(workspace_label=group.workspace_label),
                }
                for group in matches[:25]
            ],
            "more": len(matches) > 25,
        }
    )


@dataclass
class NoticeEvent:
    timestamp: datetime
    message: str


def removal_diagnostics(user: User, state: AccountActivity | None) -> dict[str, Any]:
    """Combine the retained decision or live schedule with the audit timeline."""
    removal = (
        user.auditlog_set.removals().order().first() if user.is_anonymized else None
    )
    if not removal and not (state and state.removal_at):
        return {}

    params = removal.params if removal else {}
    snapshot = params.get("inactivity", {})

    def recorded(field: str) -> datetime | None:
        value = snapshot.get(field)
        return datetime.fromisoformat(value) if value else None

    warning = state.warning_queued_at if state else recorded("warning_queued_at")
    reminder = state.reminder_queued_at if state else recorded("reminder_queued_at")
    final = recorded("final_attempt_at")
    notices = []
    if warning:
        notices.append(NoticeEvent(warning, gettext("Inactivity warning queued.")))
    if reminder:
        notices.append(NoticeEvent(reminder, gettext("Removal reminder queued.")))
    if final:
        notices.append(
            NoticeEvent(
                final,
                gettext("Removal confirmation queued.")
                if snapshot["final_queued"]
                else gettext("Failed to queue removal confirmation."),
            )
        )

    return {
        "removal": removal,
        "automatic": bool(snapshot)
        or params.get("username") == "weblate:account-cleanup",
        "owner_request": params.get("owner_request", False),
        "expiry_days": snapshot.get("expiry_days")
        if removal
        else account_expiry_days(),
        "cutoff": recorded("cutoff"),
        "last_login": recorded("last_login") if snapshot else user.last_login,
        "last_activity": state.last_activity if state else recorded("last_activity"),
        "last_change": recorded("last_change")
        if snapshot
        else change_activity(user.pk).first(),
        "last_authored": Change.objects.filter(author=user)
        .order_by("-timestamp")
        .values_list("timestamp", flat=True)
        .first(),
        "deadline": state.removal_at if state else recorded("removal_at"),
        "warning": warning,
        "reminder": reminder,
        "reminded": state.reminded if state else bool(reminder),
        "final": final,
        "timeline": sorted(
            [*user.auditlog_set.order(), *notices],
            key=attrgetter("timestamp"),
            reverse=True,
        ),
    }


@method_decorator(profile_response, name="dispatch")
class UserPage(UpdateView):
    model = User
    template_name = "accounts/user.html"
    slug_field = "username"
    slug_url_kwarg = "user"
    context_object_name = "page_user"
    form_class = UserEditForm

    group_form = None
    request: AuthenticatedHttpRequest

    def handle_add_group(
        self, request: AuthenticatedHttpRequest, user: User, data
    ) -> HttpResponseRedirect | None:
        self.group_form = GroupAddForm(data)
        if not self.group_form.is_valid():
            return None
        try:
            validate_team_assignable_user(user)
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, message)
            return HttpResponseRedirect(f"{self.get_success_url()}#groups")
        group = self.group_form.cleaned_data["add_group"]
        limits = self.group_form.cleaned_data["limit_languages"]
        with audit_team_changes(group, request.user, request):
            try:
                validate_admin_team_assignment(user, group, limit_languages=limits)
            except ValidationError as error:
                self.group_form.add_error("limit_languages", error)
                return None
            had_membership = user.team_memberships.filter(group=group).exists()
            user.add_team(request, group)
            membership = user.team_memberships.get(group=group)
            membership.set_limit_languages(limits, request, audit=had_membership)
        return HttpResponseRedirect(f"{self.get_success_url()}#groups")

    def post(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        return self.submit(request, Submission(request.POST, request.GET))

    def submit(self, request: AuthenticatedHttpRequest, submission: Submission):
        check_management_access(request, "user.edit")
        user = self.object = self.get_object()
        data = submission.data
        check_account_edit_access(request.user, user)
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(
                request, "edit-user", request.path, user_id=user.pk
            )
        if "add_group" in data:
            response = self.handle_add_group(request, user, data)
            if response is not None:
                return response
        if "remove_group" in data:
            remove_form = GroupRemoveForm(data)
            if remove_form.is_valid():
                user.remove_team(request, remove_form.cleaned_data["remove_group"])
                return HttpResponseRedirect(f"{self.get_success_url()}#groups")
        if "cleanup_user_contributions" in data or "revert_user_edits" in data:
            cleanup_form_submitted = "cleanup_user_contributions" in data
            revert_edits = "revert_edits" in data or (
                "revert_user_edits" in data and not cleanup_form_submitted
            )
            reject_suggestions = "reject_suggestions" in data
            delete_comments = "delete_comments" in data
            if revert_edits:
                revert_user_edits_task.delay(
                    target_user_id=user.id,
                    acting_user_id=request.user.id,
                    sitewide=True,
                )
                messages.success(
                    request,
                    gettext("Reverting edits by %(user)s site-wide was scheduled.")
                    % {
                        "user": user.username,
                    },
                )
            if reject_suggestions or delete_comments:
                cleanup_user_contributions_task.delay(
                    target_user_id=user.id,
                    acting_user_id=request.user.id,
                    sitewide=True,
                    reject_suggestions=reject_suggestions,
                    delete_comments=delete_comments,
                )
                messages.success(
                    request,
                    gettext(
                        "Cleaning up contributions by %(user)s site-wide was scheduled."
                    )
                    % {
                        "user": user.username,
                    },
                )
            if not revert_edits and not reject_suggestions and not delete_comments:
                messages.error(request, gettext("No cleanup action was selected."))
            return HttpResponseRedirect(f"{self.get_success_url()}#edit")
        if "remove_user" in data:
            remove_user(user, request, skip_notify=True)
            return HttpResponseRedirect(f"{self.get_success_url()}#groups")

        if "remove_2fa" in data:
            for device in user.profile.second_factors:
                key_name = get_key_name(device)
                device.delete()
                AuditLog.objects.create(
                    user, request, "twofactor-remove", device=key_name
                )
            return HttpResponseRedirect(f"{self.get_success_url()}#edit")

        if "disable_password" in data:
            lock_user(
                user,
                "admin-locked",
                request,
                regenerate_api_key="regenerate_api_key" in data,
            )
            return HttpResponseRedirect(f"{self.get_success_url()}#edit")

        user.store_audit_state()
        kwargs = self.get_form_kwargs()
        kwargs.update(data=data, files=submission.files)
        form = self.get_form_class()(**kwargs)
        if form.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def get_object(self, queryset=None):
        user = super().get_object(queryset)
        check_profile_access(self.request.user, user)
        return user

    def get_queryset(self):
        queryset = super().get_queryset().select_related("profile")
        if self.request.user.has_perm("user.edit"):
            queryset = queryset.select_related("activity_state")
        return queryset

    def form_valid(self, form):
        response = super().form_valid(form)
        self.object.log_audit_state(self.request)
        return response

    def get_context_data(self, **kwargs):
        """Create context for rendering page."""
        context = super().get_context_data(**kwargs)
        user = self.object
        request = self.request

        allowed_projects = request.user.allowed_projects

        # Filter all user activity
        all_changes = filter_contributor_changes(
            Change.objects.last_changes(request.user), request.user
        ).filter(user=user)

        # Filter where project is active
        user_translation_ids = (
            all_changes.content()
            .filter(
                timestamp__gte=timezone.now() - timedelta(days=90),
                translation__component__project__in=allowed_projects,
            )
            .exclude(translation=None)
            .order_by()
            .values("translation")
            .annotate(last_contribution=Max("timestamp"))
            .order_by("-last_contribution", "translation")
            .values("translation")[:10]
        )
        user_translations = (
            Translation.objects.prefetch()
            .filter(
                id__in=user_translation_ids,
                component__project__in=allowed_projects,
            )
            .order()
        )

        context["page_profile"] = user.profile
        context["can_edit_page_user"] = not user.account_edit_blocked(request.user)
        # Last user activity
        context["last_changes"] = all_changes.recent()
        context["last_changes_url"] = urlencode({"user": user.username})
        context["page_user_translations"] = translation_prefetch_tasks(
            prefetch_stats(user_translations)
        )
        owned = (user.owned_projects & allowed_projects.distinct()).order()[:11]
        context["page_owned_projects_more"] = len(owned) == 11
        context["page_owned_projects"] = prefetch_project_flags(
            prefetch_stats(owned[:10]), user=request.user
        )
        watched = (user.watched_projects & allowed_projects).order()[:11]
        context["page_watched_projects_more"] = len(watched) == 11
        context["page_watched_projects"] = prefetch_project_flags(
            prefetch_stats(watched[:10]), user=request.user
        )
        context["user_languages"] = sort_unicode(user.profile.all_languages, str)[:7]
        context["page_user_billings"] = []
        if not request.user.has_perm("user.edit"):
            return context
        activity = getattr(user, "activity_state", None)
        if (
            request.user.has_perm("management.use")
            and (
                user.is_anonymized
                or (activity and activity.removal_at and account_expiry_days())
            )
            and has_recent_sensitive_verification(request)
        ):
            context["diagnostics"] = removal_diagnostics(user, activity)
        context["audit_timeline"] = context.get("diagnostics", {}).get(
            "timeline", user.auditlog_set.order()
        )
        context["page_user_last_activity"] = (
            activity.last_activity if activity else None
        )
        context["page_user_removal_at"] = (
            activity.removal_at if activity and account_expiry_days() else None
        )
        context["page_user_blocks"] = user.userblock_set.select_related(
            "project", "user"
        )
        context["group_form"] = self.group_form or GroupAddForm()
        memberships = (
            user.team_memberships.select_related(
                "group", "group__defining_project", "group__defining_workspace"
            )
            .prefetch_related(prefetch_membership_limit_languages())
            .order_by(
                "group__defining_project__name",
                "group__defining_workspace__name",
                "group__name",
            )
        )
        memberships_by_group_id = {}
        for membership in memberships:
            membership.limit_language_codes = format_membership_limit_language_codes(
                membership
            )
            memberships_by_group_id[membership.group_id] = membership
        page_user_groups = list(
            user.groups.annotate(Count("user"))
            .select_related("defining_project", "defining_workspace")
            .order()
        )
        for group in page_user_groups:
            group.team_membership = memberships_by_group_id.get(group.pk)
        context["page_user_groups"] = page_user_groups
        if "weblate.billing" in settings.INSTALLED_APPS:
            # ruff: ignore[import-outside-top-level]
            from weblate.billing.models import Billing

            context["page_user_billings"] = list(
                Billing.objects.filter(
                    workspace__defined_groups__memberships__user=user,
                    workspace__defined_groups__memberships__limit_languages__isnull=True,
                    workspace__defined_groups__roles__permissions__codename="workspace.edit",
                )
                .distinct()
                .prefetch()
            )
        return context


@profile_response
def user_contributions(request: AuthenticatedHttpRequest, user: str):
    page_user = get_object_or_404(User, username=user)
    check_profile_access(request.user, page_user)
    user_translation_ids = (
        Change.objects.content().filter(user=page_user).order_by().values("translation")
    )
    user_translations = (
        contributor_translations(request.user)
        .prefetch()
        .filter(id__in=user_translation_ids)
        .order()
    )
    return render(
        request,
        "accounts/user_contributions.html",
        {
            "page_user": page_user,
            "page_profile": page_user.profile,
            "page_user_translations": translation_prefetch_tasks(
                prefetch_stats(
                    get_paginator(
                        request, user_translations, sort_by=request.GET.get("sort_by")
                    )
                )
            ),
        },
    )


PROFILE_EXTERNAL_LINKS: dict[str, tuple[Any, Callable[[str | None], None]]] = {
    "website": (gettext_lazy("Website"), validate_profile_url),
    "contact": (gettext_lazy("Contact"), validate_contact_url),
    "codesite": (gettext_lazy("Code site"), validate_code_site_url),
}


@profile_response
def user_profile_link(request: AuthenticatedHttpRequest, user: str, link: str):
    page_user = get_object_or_404(User.objects.select_related("profile"), username=user)
    check_profile_access(request.user, page_user)
    page_profile = page_user.profile
    try:
        link_label, link_validator = PROFILE_EXTERNAL_LINKS[link]
    except KeyError as error:
        raise Http404 from error
    link_url = getattr(page_profile, link)
    if not link_url:
        raise Http404
    try:
        WeblateURLValidator()(link_url)
        link_validator(link_url)
    except ValidationError:
        messages.warning(request, gettext("This profile link is no longer available."))
        return redirect(page_profile.get_absolute_url())

    return render(
        request,
        "accounts/user_profile_link.html",
        {
            "link_field": link,
            "link_label": link_label,
            "link_url": link_url,
            "page_user": page_user,
            "page_profile": page_profile,
            "title": gettext("External profile link"),
        },
    )


def user_contact(request: AuthenticatedHttpRequest, user: str):
    return user_profile_link(request, user, "contact")


def validate_avatar_size(size: int | str) -> int:
    """Validate requested avatar size."""
    allowed_sizes = (
        # Used in top navigation
        24,
        # In text avatars
        32,
        # 80 pixels used when linked with weblate.org
        80,
        # Public profile
        128,
    )
    try:
        value = int(size)
    except ValueError as error:
        msg = f"Not supported size: {size}"
        raise Http404(msg) from error
    if value not in allowed_sizes:
        msg = f"Not supported size: {size}"
        raise Http404(msg)
    return value


@login_not_required
@profile_response
def user_avatar(request: AuthenticatedHttpRequest, user: str, size: int | str):
    """User avatar view."""
    avatar_size = validate_avatar_size(size)

    avatar_user = get_object_or_404(User, username=user)
    check_profile_access(request.user, avatar_user)
    email = avatar_user.email

    # Deleted users
    if email == f"noreply+{avatar_user.pk}@weblate.org":
        return redirect(
            f"{settings.STATIC_URL.rstrip('/')}/state/ghost.svg", permanent=True
        )
    # Bot and anonymous accounts
    if avatar_user.is_internal or not email:
        return redirect(get_fallback_avatar_url(avatar_size), permanent=True)

    email_lower = (email or "").lower()
    # Project and site API tokens, and generated bot noreply addresses
    if (
        avatar_user.is_project_api_token_bot
        or avatar_user.is_site_api_token_bot
        or email_lower.endswith("@bots.noreply.weblate.org")
    ):
        return redirect(get_fallback_avatar_url(avatar_size, "api"), permanent=True)
    # Service noreply addresses on weblate.org (not public third-party inboxes)
    if email_lower.endswith("@weblate.org") and email_lower.startswith("noreply"):
        return redirect(get_fallback_avatar_url(avatar_size), permanent=True)

    response = HttpResponse(
        content_type="image/png", content=get_avatar_image(avatar_user, avatar_size)
    )

    patch_response_headers(response, 3600 * 24 * 7)

    return response


def redirect_single(request: AuthenticatedHttpRequest, backend: str):
    """Redirect user to single authentication backend."""
    return render(
        request,
        "accounts/redirect.html",
        {"backend": backend, "next": request.GET.get("next")},
    )


@method_decorator(login_not_required, name="dispatch")
class BaseLoginView(LoginView):
    def dispatch(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        if response := prepare_oidc_login(
            request,
            request.POST.get(REDIRECT_FIELD_NAME, request.GET.get(REDIRECT_FIELD_NAME)),
        ):
            return response
        return super().dispatch(request, *args, **kwargs)

    def form_invalid(self, form):
        rotate_token(self.request)
        return super().form_invalid(form)

    def form_valid(self, form):
        """Security check complete. Log the user in."""
        user = form.get_user()
        if user.profile.has_2fa:
            # Store session indication for second factor
            set_second_factor_session(self.request, user, user.backend)
            # Redirect to second factor login
            redirect_to = self.request.POST.get(
                self.redirect_field_name, self.request.GET.get(self.redirect_field_name)
            )
            login_params: dict[str, str] = {}
            if redirect_to:
                login_params[self.redirect_field_name] = redirect_to
            login_url = reverse(
                "2fa-login", kwargs={"backend": user.profile.get_second_factor_type()}
            )
            return HttpResponseRedirect(f"{login_url}?{urlencode(login_params)}")
        auth_login(self.request, user)
        adjust_session_expiry(
            request=self.request, user=user, is_login=False, force=True
        )
        return HttpResponseRedirect(self.get_success_url())


@method_decorator(login_not_required, name="dispatch")
class WeblateLoginView(BaseLoginView):
    """Login handler, just a wrapper around standard Django login."""

    form_class = LoginForm  # type: ignore[assignment]
    template_name = "accounts/login.html"
    redirect_authenticated_user = True

    @cached_property
    def has_email_auth(self) -> bool:
        return "email" in get_auth_keys()

    @cached_property
    def show_login_form(self) -> bool:
        return self.has_email_auth or any(
            not isinstance(backend, (BaseAuth, WeblateUserBackend))
            for backend in get_backends()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        auth_backends = get_auth_keys()
        context["login_backends"] = [x for x in sorted(auth_backends) if x != "email"]
        context["can_reset"] = self.has_email_auth or bool(settings.PASSWORD_RESET_URL)
        # Show login form for e-mail login or any third-party Django auth backend such as LDAP
        context["show_login_form"] = self.show_login_form
        context["title"] = gettext("Sign in")
        return context

    @method_decorator(never_cache)
    def dispatch(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        # Redirect signed in users to profile
        if request.user.is_authenticated:
            return redirect_profile()

        # Redirect if there is only one backend
        auth_backends = get_auth_keys()
        if len(auth_backends) == 1 and "email" not in auth_backends:
            storage = get_messages(request)
            has_error = any(message.level >= ERROR for message in storage)
            # Leave messages available for rendering or a subsequent redirect.
            if isinstance(storage, BaseStorage):
                storage.used = False
            if not has_error:
                return redirect_single(request, auth_backends.pop())

        if request.method == "POST" and not self.show_login_form:
            return redirect("login")

        return super().dispatch(request, *args, **kwargs)


class WeblateLogoutView(TemplateView):
    """
    Logout handler, just a reimplementation of standard Django logout.

    - no redirect support
    - login_required decorator
    """

    # ruff: ignore[mutable-class-default]
    http_method_names = ["post", "options"]
    template_name = "registration/logged_out.html"
    request: AuthenticatedHttpRequest

    @method_decorator(require_POST)
    @method_decorator(login_required)
    @method_decorator(never_cache)
    def post(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        """Logout may be done via POST."""
        auth_logout(request)
        request.user = get_anonymous()
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = gettext("Signed out")
        return context


def fake_email_sent(request: AuthenticatedHttpRequest, reset: bool = False):
    """Fake redirect to e-mail sent page."""
    request.session[EMAIL_SENT_SESSION] = "email"
    request.session["password_reset"] = reset
    request.session["account_remove"] = False
    return redirect("email-sent")


@never_cache
@login_not_required
def register(request: AuthenticatedHttpRequest):
    """Registration form."""
    if request.user.is_authenticated:
        return redirect_profile("#account")

    # Fetch invitation
    invitation: Invitation | None = None
    initial = {}
    if invitation_pk := request.session.get("invitation_link"):
        try:
            invitation = Invitation.objects.get(pk=invitation_pk)
        except Invitation.DoesNotExist:
            del request.session["invitation_link"]
        else:
            if invitation.is_expired():
                del request.session["invitation_link"]
                invitation = None
            else:
                initial["email"] = invitation.email
                initial["username"] = invitation.username
                initial["fullname"] = invitation.full_name

    # Allow registration at all?
    registration_open = settings.REGISTRATION_OPEN or bool(invitation)

    # Hide captcha for invitations
    hide_captcha = invitation is not None

    # Get list of allowed backends
    backends = get_auth_keys()
    if settings.REGISTRATION_ALLOW_BACKENDS and not invitation:
        backends &= set(settings.REGISTRATION_ALLOW_BACKENDS)
    elif not registration_open:
        backends = set()

    if request.method == "POST" and "email" in backends:
        form = RegistrationForm(
            request=request, data=request.POST, hide_captcha=hide_captcha
        )
        if form.is_valid():
            if invitation and not invitation.matches_email(form.cleaned_data["email"]):
                form.add_error(
                    "email",
                    gettext(
                        "This invitation can be accepted only by the e-mail address "
                        "chosen by the inviter; it can't be used by your account."
                    ),
                )
            elif form.cleaned_data["email_user"]:
                AuditLog.objects.create(
                    form.cleaned_data["email_user"], request, "connect"
                )
                return fake_email_sent(request)
            else:
                store_userid(request)
                return send_email_confirmation(request)
    else:
        form = RegistrationForm(
            request=request, initial=initial, hide_captcha=hide_captcha
        )

    # Redirect if there is only one backend
    if len(backends) == 1 and "email" not in backends and not invitation:
        return redirect_single(request, backends.pop())

    return render(
        request,
        "accounts/register.html",
        {
            "registration_email": "email" in backends,
            "registration_backends": backends - {"email"},
            "title": gettext("User registration"),
            "form": form,
            "invitation": invitation,
        },
    )


@login_required
@require_sensitive_verification
@never_cache
def email_login(request: AuthenticatedHttpRequest):
    """Connect e-mail."""
    if request.method == "POST":
        form = EmailForm(request=request, data=request.POST)
        if form.is_valid():
            email_user = form.cleaned_data["email_user"]
            if email_user and email_user != request.user:
                audit = AuditLog.objects.create(
                    email_user, request, "connect", skip_notify=True
                )
                notify_email_conflict.delay_on_commit(
                    audit.pk, form.cleaned_data["email"], email_user.email
                )
                return fake_email_sent(request)
            store_userid(request)
            return send_email_confirmation(request)
    else:
        form = EmailForm(request=request)

    return render(
        request,
        "accounts/email.html",
        {"title": gettext("Add and verify e-mail address"), "form": form},
    )


@require_GET
@login_required
@never_cache
def verify_second_factor(request: AuthenticatedHttpRequest):
    """Return to a local page after a fresh second-factor challenge."""
    next_url = reverse("profile")
    requested_url = request.GET.get("next", "")
    if requested_url.startswith("/") and not requested_url.startswith("//"):
        try:
            match = resolve(requested_url)
        except Resolver404:
            pass
        else:
            if match.view_name == "data_project":
                next_url = reverse(
                    "data_project", kwargs={"project": match.kwargs["project"]}
                )
            elif match.view_name == "manage-access":
                next_url = reverse(
                    "manage-access", kwargs={"project": match.kwargs["project"]}
                )
    if has_recent_sensitive_verification(request):
        return HttpResponseRedirect(next_url)
    return sensitive_verification_redirect(request, next_url)


@login_required
@session_ratelimit_post("password")
@never_cache
def password(request: AuthenticatedHttpRequest):
    """Password change / set form."""
    user = request.user
    check_account_edit_access(user)
    do_change = True
    change_form = None
    usable = user.has_usable_password()
    if not has_recent_sensitive_verification(request):
        return sensitive_verification_redirect(request, request.path)

    invitation_setup = (
        not usable
        and user.is_superuser
        and has_recent_first_factor_verification(request, invitation=True)
    )
    if "email" not in get_auth_keys() and not usable and not invitation_setup:
        messages.error(
            request,
            gettext("Cannot reset password, e-mail authentication is turned off."),
        )
        return redirect("profile")

    if usable:
        if request.method == "POST":
            change_form = PasswordConfirmForm(request, request.POST)
            do_change = change_form.is_valid()
        else:
            change_form = PasswordConfirmForm(request)
            do_change = False

    if request.method == "POST":
        form = SetPasswordForm(
            request.user,
            request.POST if do_change else None,
            initial={"regenerate_api_key": "regenerate_api_key" in request.POST},
        )
        if do_change and form.is_valid():
            # Clear flag forcing user to set password
            redirect_page = "#security"
            if "show_set_password" in request.session:
                del request.session["show_set_password"]
                redirect_page = ""

            # Change the password
            form.save(request)
            if invitation_setup:
                request.session.pop(SESSION_SENSITIVE_FACTOR_GRANT, None)

            return redirect_profile(redirect_page)
    else:
        form = SetPasswordForm(request.user)

    return render(
        request,
        "accounts/password.html",
        {
            "title": gettext("Change password") if usable else gettext("Set password"),
            "change_form": change_form,
            "form": form,
        },
    )


def reset_password_set(request: AuthenticatedHttpRequest):
    """Perform actual password reset."""
    user = User.objects.get(pk=request.session["perform_reset"])
    session_auth_hash = request.session.get(PASSWORD_RESET_AUTH_HASH_SESSION)

    def is_current_reset(current_user: User) -> bool:
        return (
            not current_user.has_usable_password()
            and isinstance(session_auth_hash, str)
            and constant_time_compare(
                session_auth_hash, current_user.get_session_auth_hash()
            )
        )

    # An unusable password does not prove that this reset is still pending.
    if not is_current_reset(user):
        request.session.flush()
        request.session.set_expiry(None)
        messages.error(request, gettext("Password reset has been already completed."))
        return redirect("login")
    if request.method == "POST":
        if not check_rate_limit("password_reset", request, user=user):
            rotate_token(request)
            messages.error(
                request,
                gettext("Too many password reset attempts. Please try again later."),
            )
            return redirect("password_reset")
        form = SetPasswordForm(user, request.POST)
        if form.is_valid():
            # Validation can take time. Lock and recheck the account state in
            # the same transaction that writes the new password.
            with transaction.atomic():
                locked_user = User.objects.select_for_update().get(pk=user.pk)
                if not is_current_reset(locked_user):
                    request.session.flush()
                    request.session.set_expiry(None)
                    messages.error(
                        request, gettext("Password reset has been already completed.")
                    )
                    return redirect("login")
                form.user = locked_user
                request.session.set_expiry(None)
                form.save(request, delete_session=True)
            return redirect("login")
    else:
        form = SetPasswordForm(user)
    return render(
        request,
        "accounts/reset.html",
        {
            "title": gettext("Password reset"),
            "form": form,
            "second_stage": True,
        },
    )


def remember_password_reset_scope_token(request: AuthenticatedHttpRequest) -> None:
    token = request.POST.get(PASSWORD_RESET_SCOPE_TOKEN_PARAM) or request.GET.get(
        PASSWORD_RESET_SCOPE_TOKEN_PARAM, ""
    )
    if not token:
        return
    if get_signed_password_reset_scope(token):
        request.session[PASSWORD_RESET_SCOPE_TOKEN_SESSION] = token
    else:
        request.session.pop(PASSWORD_RESET_SCOPE_TOKEN_SESSION, None)


def get_password_reset_scope(request: AuthenticatedHttpRequest, email: str) -> str:
    token = request.session.get(PASSWORD_RESET_SCOPE_TOKEN_SESSION, "")
    if token:
        return get_signed_password_reset_scope(token, email)
    return ""


@transaction.atomic
def send_password_reset_email(
    request: AuthenticatedHttpRequest, user: User, *, email: str, scope: str = ""
) -> HttpResponse | None:
    """Start the existing e-mail password reset flow for a known user."""
    locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
    if locked_user is None:
        return None
    user = locked_user
    owner = ResetForm.get_email_owner(email)
    if owner is None or owner[0].pk != user.pk:
        return None
    audit = AuditLog.objects.create(user, request, "reset-request")
    if audit.check_rate_limit(request):
        return None
    request.session[PASSWORD_RESET_EMAIL_SESSION] = email
    request.session[PASSWORD_RESET_USER_SESSION] = user.pk
    store_userid(request, reset=True, reset_scope=scope)
    return send_email_confirmation(request)


def get_registration_hint(email: str) -> str | None:
    domain = email.rsplit("@", 1)[-1]
    return settings.REGISTRATION_HINTS.get(domain)


@never_cache
@login_not_required
def reset_password(request: AuthenticatedHttpRequest):
    """Password reset handling."""
    remember_password_reset_scope_token(request)
    if request.user.is_authenticated:
        return redirect_profile()
    if "email" not in get_auth_keys():
        messages.error(
            request,
            gettext("Cannot reset password, e-mail authentication is turned off."),
        )
        return redirect("login")

    # We're already in the reset phase
    if "perform_reset" in request.session:
        return reset_password_set(request)
    if request.method == "POST":
        form = ResetForm(request=request, data=request.POST)
        if form.is_valid():
            if not check_rate_limit("password_reset", request):
                return fake_email_sent(request, True)
            email = form.cleaned_data["email"]
            email_owner = form.get_email_owner(email)
            if email_owner:
                email_user, stored_email = email_owner
                response = send_password_reset_email(
                    request,
                    email_user,
                    email=stored_email,
                    scope=get_password_reset_scope(request, email),
                )
                if response is not None:
                    return response
            else:
                send_notification_email(
                    None,
                    [email],
                    "reset-nonexisting",
                    context={
                        "address": get_ip_address(request),
                        "user_agent": get_user_agent(request),
                        "registration_hint": get_registration_hint(email),
                    },
                )
            return fake_email_sent(request, True)
    else:
        form = ResetForm(request=request)

    return render(
        request,
        "accounts/reset.html",
        {
            "title": gettext("Password reset"),
            "form": form,
            "second_stage": False,
        },
    )


@require_POST
@login_required
@session_ratelimit_post("reset_api")
def reset_api_key(request: AuthenticatedHttpRequest):
    """Reset user API key."""
    check_account_edit_access(request.user)
    if not has_recent_sensitive_verification(request):
        return stage_sensitive_submission(
            request, "reset-api-key", f"{reverse('profile')}#api"
        )
    return submit_reset_api_key(request, Submission(request.POST, request.GET))


@sensitive_operation("edit-user")
def submit_user_edit(
    request: AuthenticatedHttpRequest, submission: Submission, user_id: int
):
    user = get_object_or_404(User, pk=user_id)
    view = UserPage()
    view.setup(request, user=user.username)
    return view.submit(request, submission)


@sensitive_operation("reset-api-key")
def submit_reset_api_key(request: AuthenticatedHttpRequest, _submission: Submission):
    with transaction.atomic():
        reset_api_token(request.user)

    return redirect_profile("#api")


@require_POST
@login_required
@session_ratelimit_post("userdata")
@never_cache
def userdata(request: AuthenticatedHttpRequest):
    if not has_recent_sensitive_verification(request):
        messages.info(request, gettext("Request the export again after verification."))
        return sensitive_verification_redirect(request, reverse("profile") + "#account")
    response = JsonResponse(request.user.profile.dump_data())
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True, filename="weblate.json"
    )
    return response


@require_POST
@login_required
@session_ratelimit_post("userdata")
def import_userdata(request: AuthenticatedHttpRequest):
    check_account_edit_access(request.user)
    form = UserDataImportForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(
            request,
            " ".join(str(error) for errors in form.errors.values() for error in errors),
        )
        return redirect_profile("#account")
    skipped = import_user_settings(
        request.user,
        form.userdata_data,
        request=request,
        notifications=form.cleaned_data["notifications"],
        commit_identity=form.cleaned_data["commit_identity"],
    )
    if skipped:
        summary = ", ".join(skipped[:20])
        if len(skipped) > 20:
            summary += gettext(" and %s more") % (len(skipped) - 20)
        messages.warning(
            request,
            gettext("Some settings could not be imported: %s") % summary,
        )
    else:
        messages.success(request, gettext("Your settings have been imported."))
    return redirect_profile("#account")


@require_POST
@login_required
async def watch(request: AuthenticatedHttpRequest, path):
    user = await request.auser()
    check_account_edit_access(user)
    redirect_obj = obj = await aparse_path(request, path, (Component, Project))
    if isinstance(obj, Component):
        project = obj.project

        # Mute project level subscriptions
        await amute_real(
            user, scope=NotificationScope.SCOPE_PROJECT, component=None, project=project
        )
        # Manually enable component level subscriptions
        async for default_subscription in user.subscription_set.filter(
            scope=NotificationScope.SCOPE_WATCHED
        ):
            subscription, created = await user.subscription_set.aget_or_create(
                notification=default_subscription.notification,
                scope=NotificationScope.SCOPE_COMPONENT,
                component=obj,
                project=None,
                defaults={"frequency": default_subscription.frequency},
            )
            if not created and subscription.frequency != default_subscription.frequency:
                subscription.frequency = default_subscription.frequency
                await subscription.asave(update_fields=["frequency"])

        # Watch project
        obj = project
    await user.profile.watched.aadd(obj)  # codespell:ignore aadd
    return redirect_next(request.GET.get("next"), redirect_obj)


@require_POST
@login_required
async def unwatch(request: AuthenticatedHttpRequest, path):
    user = await request.auser()
    check_account_edit_access(user)
    obj = await aparse_path(request, path, (Project,))
    await user.profile.watched.aremove(obj)
    await user.subscription_set.filter(
        Q(project=obj) | Q(component__project=obj)
    ).adelete()
    return redirect_next(request.GET.get("next"), obj)


async def amute_real(user: User, **kwargs) -> None:
    for notification_cls in NOTIFICATIONS:
        if notification_cls.ignore_watched:
            continue
        try:
            subscription = (
                await user.subscription_set.aget_or_create(
                    notification=notification_cls.get_name(),
                    defaults={"frequency": NotificationFrequency.FREQ_NONE},
                    **kwargs,
                )
            )[0]
        except Subscription.MultipleObjectsReturned:
            subscriptions = [
                subscription
                async for subscription in user.subscription_set.filter(
                    notification=notification_cls.get_name(), **kwargs
                )
            ]
            # Remove extra subscriptions
            for subscription in subscriptions[1:]:
                await subscription.adelete()
            subscription = subscriptions[0]
        if subscription.frequency != NotificationFrequency.FREQ_NONE:
            subscription.frequency = NotificationFrequency.FREQ_NONE
            await subscription.asave(update_fields=["frequency"])


@require_POST
@login_required
async def mute(request: AuthenticatedHttpRequest, path):
    user = await request.auser()
    check_account_edit_access(user)
    obj = await aparse_path(request, path, (Component, Project))
    if isinstance(obj, Component):
        await amute_real(
            user,
            scope=NotificationScope.SCOPE_COMPONENT,
            component=obj,
            project=None,
        )
        return redirect(f"{reverse('profile')}?notify_component={obj.pk}#notifications")
    await amute_real(
        user, scope=NotificationScope.SCOPE_PROJECT, component=None, project=obj
    )
    return redirect(f"{reverse('profile')}?notify_project={obj.pk}#notifications")


@method_decorator(profile_response, name="dispatch")
class SuggestionView(ListView):
    paginate_by = 25
    model = Suggestion

    def get_queryset(self):
        if self.kwargs["user"] == "-":
            user = None
        else:
            user = get_object_or_404(User, username=self.kwargs["user"])
        check_profile_access(
            self.request.user,
            user or User.objects.get(username=settings.ANONYMOUS_USER_NAME),
        )
        return (
            Suggestion.objects.filter_access(self.request.user)
            .filter(
                user=user,
                unit__translation_id__in=contributor_translations(
                    self.request.user
                ).values("pk"),
            )
            .select_related("unit__translation__component__project", "user")
            .order()
        )

    def get_context_data(self, *, object_list=None, **kwargs):
        result = super().get_context_data(object_list=object_list, **kwargs)
        if self.kwargs["user"] == "-":
            user = User.objects.get(username=settings.ANONYMOUS_USER_NAME)
        else:
            user = get_object_or_404(User, username=self.kwargs["user"])
        result["page_user"] = user
        result["page_profile"] = user.profile
        return result


def store_userid(
    request: AuthenticatedHttpRequest,
    *,
    reset: bool = False,
    remove: bool = False,
    reset_scope: str = "",
) -> None:
    """Store user ID in the session."""
    request.session["social_auth_user"] = request.user.pk
    request.session["password_reset"] = reset
    request.session["account_remove"] = remove
    if reset and reset_scope:
        request.session[PASSWORD_RESET_SCOPE_SESSION] = reset_scope
    else:
        request.session.pop(PASSWORD_RESET_SCOPE_SESSION, None)
    request.session.pop(PASSWORD_RESET_SCOPE_TOKEN_SESSION, None)
    if not reset:
        request.session.pop(PASSWORD_RESET_EMAIL_SESSION, None)
        request.session.pop(PASSWORD_RESET_USER_SESSION, None)


@require_POST
@login_required
@csrf_protect
def terminate_sessions(
    request: AuthenticatedHttpRequest, identifier: UUID | None = None
):
    """Authorize a browser session action before staging verification."""
    if identifier is not None and (
        identifier == session_id(request)
        or not active_sessions(request.user).filter(pk=identifier).exists()
    ):
        raise Http404
    if not has_recent_sensitive_verification(request):
        return stage_sensitive_submission(
            request,
            "terminate-sessions",
            f"{reverse('profile')}#security",
            identifier=identifier,
        )
    return submit_termination(
        request, Submission(request.POST, request.GET), identifier
    )


@sensitive_operation("terminate-sessions")
def submit_termination(
    request: AuthenticatedHttpRequest,
    _submission: Submission,
    identifier: UUID | str | None,
):
    def terminate(user: User) -> None:
        request.user = user
        if not has_recent_sensitive_verification(request):
            raise PermissionDenied
        if identifier is None:
            AuditLog.objects.create(user, request, "sessions-end")
            return
        deleted, _ = (
            active_sessions(user)
            .exclude(pk=session_id(request))
            .filter(pk=identifier)
            .delete()
        )
        if not deleted:
            raise Http404
        AuditLog.objects.create(user, request, "session-end")

    if identifier is None:
        revoke_other_sessions(request, terminate)
        messages.success(request, gettext("All other sessions have been signed out."))
    else:
        with transaction.atomic():
            terminate(lock_session_user(request))
        messages.success(request, gettext("The session has been signed out."))
    return redirect_profile("#security")


class DisconnectRejectedError(Exception):
    """Abort the whole disconnect transaction without rotating the session."""


@require_POST
@login_required
@csrf_protect
def social_disconnect(
    request: AuthenticatedHttpRequest, backend: str, association_id: int | None = None
):
    """Remove identities and revoke other sessions as one account change."""
    if not has_recent_sensitive_verification(request):
        return sensitive_verification_redirect(
            request, f"{reverse('profile')}#security"
        )
    configured = True
    try:
        get_backend(settings.AUTHENTICATION_BACKENDS, backend)
    except AuthConfigurationError as error:
        if error.code != "backend_missing":
            raise
        if association_id is None:
            msg = "Association not found"
            raise Http404(msg) from error
        configured = False

    def remove(user: User) -> HttpResponse:
        request.user = user
        if not has_recent_sensitive_verification(request):
            raise PermissionDenied
        selected = user.social_auth.select_for_update().filter(provider=backend)
        if association_id is not None:
            selected = selected.filter(pk=association_id)
        entries = list(selected.order_by("pk"))
        if not entries:
            raise Http404
        ids = [entry.pk for entry in entries]
        if not user.social_auth.exclude(pk__in=ids).exists():
            messages.error(request, gettext("Could not remove user identity"))
            raise DisconnectRejectedError
        if (
            not VerifiedEmail.objects.filter(social__user=user)
            .exclude(social_id__in=ids)
            .exists()
        ):
            messages.error(
                request,
                gettext(
                    "Add another identity by confirming your e-mail address first."
                ),
            )
            raise DisconnectRejectedError

        if configured:
            response = disconnect(request, backend, association_id)
            if user.social_auth.filter(pk__in=ids).exists():
                raise DisconnectRejectedError
            return response

        adjust_primary_mail(load_strategy(request), entries, user)
        for entry in entries:
            AuditLog.objects.create(
                user, request, "auth-disconnect", method=backend, name=entry.uid
            )
            entry.delete()
        return redirect_profile("#security")

    try:
        return revoke_other_sessions(request, remove)
    except DisconnectRejectedError:
        return redirect_profile("#security")


@never_cache
@login_not_required
@require_POST
def social_auth(request: AuthenticatedHttpRequest, backend: str):
    """
    Social authentication endpoint.

    Wrapper around social_django.views.auth:

    - Incorporates modified social_djang.utils.psa
    - Requires POST (to avoid CSRF on auth)
    - Stores current user in session (to avoid CSRF upon completion)
    - Stores session ID in the request URL if needed
    """
    if IDP_LAUNCH_FIELD in request.POST and is_launch_bridge_enabled(LaunchBridge.IDP):
        request.session.pop(IDP_LAUNCH_SESSION, None)
        if request.user.is_authenticated:
            # Let the bridge validate the redirect without starting association.
            return social_django_auth(request, backend)

    pending_proof = request.session.get(SESSION_FIRST_FACTOR_SSO)
    provider_proof = valid_first_factor_sso_intent(request, pending_proof, backend)
    if (
        request.user.is_authenticated
        and not provider_proof
        and not has_recent_sensitive_verification(request)
    ):
        return sensitive_verification_redirect(
            request, f"{reverse('profile')}#security"
        )
    if response := prepare_oidc_login(
        request,
        request.POST.get(REDIRECT_FIELD_NAME, request.GET.get(REDIRECT_FIELD_NAME)),
    ):
        return response
    # Fill in idp in case it is not provided
    if backend == "saml" and "idp" not in request.GET:
        request.GET = request.GET.copy()  # type: ignore[assignment]
        request.GET["idp"] = "weblate"  # type: ignore[misc]
    store_userid(request)
    uri = reverse("social:complete", args=(backend,))
    request.social_strategy = load_strategy(request)
    try:
        request.backend = load_backend(request.social_strategy, backend, uri)
    except AuthConfigurationError as error:
        if error.code != "backend_missing":
            return handle_auth_error(request, backend, error)
        msg = "Backend not found"
        raise Http404(msg) from error

    if not request.user.is_authenticated:
        # A new sign-in supersedes any unfinished second-factor challenge.
        clear_second_factor_session(request)
        request.session.pop(DEVICE_ID_SESSION_KEY, None)
        request.session.pop(SESSION_SECOND_FACTOR_TIMESTAMP, None)

    try:
        return do_auth(request.backend, redirect_name=REDIRECT_FIELD_NAME)
    except SocialAuthBaseException as error:
        return handle_auth_error(request, backend, error)


def auth_fail(request: AuthenticatedHttpRequest, message: str):
    messages.error(request, message)
    return redirect(reverse("login"))


def registration_fail(request: AuthenticatedHttpRequest, message: str):
    messages.error(request, f"{gettext('Could not complete registration.')} {message}")
    messages.info(
        request,
        f"{gettext('Please check if you have already registered an account.')} {gettext('You can also request a new password, if you have lost your credentials.')}",
    )

    return redirect(reverse("login"))


def auth_token_error_message(error: SocialAuthBaseException) -> str:
    """Select recovery guidance from stable failure codes."""
    match error.code:
        case "reauthentication_required" | "token_revoked" | "credential_rejected":
            return gettext("Please authenticate with the provider again.")
        case "nonce_mismatch":
            return gettext(
                "The authentication response could not be verified. Please try signing in again."
            )
        case "response_expired":
            return gettext(
                "The authentication response has expired. Please try signing in again."
            )
        case "authorization_code_rejected":
            return gettext(
                "The authorization code was rejected. Please try signing in again."
            )
        case _:
            return gettext(
                "Authentication could not be completed. Please try signing in again. If the problem persists, contact the administrator."
            )


def auth_redirect_token(request: AuthenticatedHttpRequest):
    if request.session.get("password_reset"):
        return auth_fail(
            request,
            gettext(
                "Try resetting your password again to verify your identity, "
                "the confirmation link probably expired."
            ),
        )
    return auth_fail(
        request,
        gettext(
            "Try registering again to verify your identity, "
            "the confirmation link probably expired."
        ),
    )


def auth_redirect_state(request: AuthenticatedHttpRequest):
    return auth_fail(
        request, gettext("Could not authenticate due to invalid session state.")
    )


# Custom backends can supply arbitrary strings, including identifying data.
AUTH_LOG_CLAIMS = {
    "_claim_names",
    "acr",
    "at_hash",
    "aud",
    "auth_time",
    "azp",
    "email",
    "email_verified",
    "exp",
    "groups",
    "iat",
    "iss",
    "kid",
    "nonce",
    "roles",
    "sub",
}
AUTH_LOG_PARAMETERS = {
    "EMAIL_VERIFIED_KEY",
    "GROUPS_KEY",
    "GROUPS_MAP",
    "GROUPS_MISSING_AS_EMPTY",
    "ID_KEY",
    "KEY",
    "LEGACY_ID_KEYS",
    "NONCE_LIFETIME",
    "OIDC_ENDPOINT",
    "SECRET",
    "code",
    "redirect_state",
    "state",
}


def get_auth_failure_log_details(
    request: AuthenticatedHttpRequest, backend: str, error: Exception
) -> list[str]:
    action = "activation"
    if request.session.get("password_reset"):
        action = "reset"
    elif request.session.get("account_remove"):
        action = "remove"
    elif request.session.get("reauthenticate"):
        action = "connect"
    details = [f"backend={backend}", f"action={action}", f"path={request.path}"]
    if isinstance(error, SocialAuthBaseException):
        details.extend(
            [f"code={error.code}", f"source={error.source}", f"stage={error.stage}"]
        )
        if error.claim in AUTH_LOG_CLAIMS:
            details.append(f"claim={error.claim}")
        if error.parameter in AUTH_LOG_PARAMETERS:
            details.append(f"parameter={error.parameter}")
        if error.context.get("reason") == "userinfo_subject_mismatch":
            details.append("reason=userinfo_subject_mismatch")
        if error.status_code is not None:
            details.append(f"status_code={error.status_code}")
        if error.__cause__ is not None:
            details.append(f"cause={type(error.__cause__).__name__}")
    return details


def log_handled_auth_failure(
    request: AuthenticatedHttpRequest, backend: str, error: Exception
) -> None:
    log_handled_exception(
        "Handled auth failure",
        extra_log=", ".join(get_auth_failure_log_details(request, backend, error)),
    )


def get_registration_error_policy(
    request: AuthenticatedHttpRequest, backend: str, error: SocialAuthBaseException
) -> AuthErrorPolicy | None:
    """Preserve local registration and email confirmation recovery flows."""
    match error.code:
        case (
            "email_verification_rejected"
            | "weblate.confirmation_expired"
            | "weblate.confirmation_not_requested"
            | "weblate.invitation_invalid"
        ):
            response = auth_redirect_token(request)
            reportable = False
        case "missing_parameter" if (
            backend == "email"
            and error.stage == "callback"
            and error.parameter == "email"
        ):
            response = auth_redirect_token(request)
            reportable = False
        case "weblate.confirmation_user_mismatch":
            if request.user.is_authenticated and request.session.get("password_reset"):
                response = redirect("login")
            else:
                response = auth_redirect_token(request)
            reportable = False
        case "weblate.registration_disabled":
            response = auth_fail(request, gettext("New registrations are turned off."))
            reportable = False
        case "profile_email_missing":
            text = gettext(
                "Got no e-mail address from third party authentication service."
            )
            if "email" in get_auth_keys():
                text += " " + gettext("Please register using e-mail instead.")
            response = auth_fail(request, text)
            reportable = False
        case _:
            return None
    return AuthErrorPolicy(
        response=response, reportable=reportable, cause="Could not authenticate"
    )


def get_auth_error_policy(
    request: AuthenticatedHttpRequest, backend: str, error: Exception
) -> AuthErrorPolicy:
    if isinstance(error, ValidationError):
        return AuthErrorPolicy(
            response=registration_fail(request, str(error)),
            reportable=True,
            cause="Could not register",
        )
    if not isinstance(error, SocialAuthBaseException):
        return AuthErrorPolicy(
            response=None,
            reportable=True,
            cause="Could not authenticate",
            handled=False,
        )
    registration_policy = get_registration_error_policy(request, backend, error)
    if registration_policy is not None:
        return registration_policy
    match error.code:
        case "session_context_missing" | "state_mismatch" | "user_mismatch":
            response = auth_redirect_state(request)
            reportable = False
        case "missing_parameter" | "invalid_parameter" if (
            error.stage == "callback"
            and error.parameter in {"state", "code", "RelayState"}
        ):
            response = auth_redirect_state(request)
            reportable = False
        case "missing_parameter" | "invalid_parameter" if (
            error.parameter == "RelayState.idp"
        ):
            response = auth_fail(
                request,
                gettext("Could not parse RelayState from SAML Identity Provider."),
            )
            reportable = False
        case "authorization_declined":
            response = auth_fail(request, gettext("Authentication cancelled."))
            reportable = False
        case "authentication_disallowed" | "membership_required":
            response = auth_fail(
                request, gettext("The server does not allow authentication.")
            )
            reportable = False
        case "identity_in_use" | "email_in_use" | "username_in_use":
            text = {
                "identity_in_use": gettext(
                    "The supplied user identity is already in use for another account."
                ),
                "email_in_use": gettext(
                    "The supplied e-mail address is already in use for another account."
                ),
                "username_in_use": gettext(
                    "The supplied username is already in use for another account."
                ),
            }[error.code]
            response = registration_fail(request, text)
            reportable = False
        case "authorization_code_rejected":
            response = auth_fail(request, auth_token_error_message(error))
            reportable = False
        case (
            "response_expired"
            | "nonce_mismatch"
            | "token_revoked"
            | "reauthentication_required"
            | "credential_rejected"
        ):
            response = auth_fail(request, auth_token_error_message(error))
            reportable = True
        case "connection_failed" | "timeout" | "rate_limited" | "unavailable":
            response = auth_fail(
                request,
                gettext(
                    "The authentication provider is temporarily unavailable. Please try again later."
                ),
            )
            reportable = True
        case (
            "missing_setting"
            | "invalid_setting"
            | "unsupported_feature"
            | "backend_missing"
            | "tls_error"
        ):
            response = auth_fail(
                request,
                gettext(
                    "Authentication needs an administrator to check its configuration."
                ),
            )
            reportable = True
        case _:
            response = auth_fail(
                request,
                gettext(
                    "Authentication could not be completed. Please contact the administrator."
                ),
            )
            reportable = True
    return AuthErrorPolicy(
        response=response, reportable=reportable, cause="Could not authenticate"
    )


def handle_auth_error(
    request: AuthenticatedHttpRequest, backend: str, error: Exception
):
    # Record rejected links outside the rolled-back authentication transaction.
    if (
        isinstance(error, SocialAuthBaseException)
        and error.code == "email_in_use"
        and (owner := error.context.get("weblate_owner"))
        and (user := User.objects.filter(pk=owner).first())
    ):
        AuditLog.objects.create(user, request, "connect")
    policy = get_auth_error_policy(request, backend, error)
    if policy.reportable:
        details = get_auth_failure_log_details(request, backend, error)
        report_error(policy.cause, extra_log=", ".join(details))
    else:
        log_handled_auth_failure(request, backend, error)
    if policy.handled:
        return policy.response
    raise error


INVITATION_PARTIAL_SESSION = "invitation_registration_partial"


@transaction.atomic
def register_invited_superuser(
    request: AuthenticatedHttpRequest,
    invitation: Invitation | None = None,
    *,
    username: str = "",
    full_name: str = "",
) -> HttpResponseBase:
    """Complete invitation-bound email registration, including a paused pipeline."""
    if request.user.is_authenticated:
        raise PermissionDenied
    strategy = InvitationStrategy(Storage, request)
    request.social_strategy = strategy
    if invitation is not None:
        store_userid(request)
        request.weblate_email_confirmation = True
        strategy.invitation_id = str(invitation.pk)
        strategy.email_data = {
            "email": invitation.email,
            "username": username,
            "fullname": full_name,
        }
        request.session.pop(INVITATION_PARTIAL_SESSION, None)
        request.session.pop(PARTIAL_TOKEN_SESSION_NAME, None)
    backend = strategy.get_backend(
        "email", redirect_uri=reverse("social:complete", args=("email",))
    )
    request.backend = backend
    if invitation is not None:
        result = backend.complete(user=None)
    else:
        pending = request.session.pop(INVITATION_PARTIAL_SESSION)
        partial = partial_pipeline_result(backend).partial
        if not partial or partial.token != pending["token"]:
            raise Http404
        user = partial.kwargs.get("user")
        if (
            not user
            or user.pk != pending["user"]
            or not constant_time_compare(user.get_session_auth_hash(), pending["hash"])
        ):
            raise Http404
        strategy.accepted_user = user
        result = backend.continue_pipeline(partial)
        strategy.clean_partial_pipeline(partial.token)

    accepted = strategy.accepted_user
    if accepted is None:
        raise Http404
    if isinstance(result, HttpResponseBase):
        token = request.session.get(PARTIAL_TOKEN_SESSION_NAME)
        if not token:
            raise Http404
        request.session[INVITATION_PARTIAL_SESSION] = {
            "token": token,
            "user": accepted.pk,
            "hash": accepted.get_session_auth_hash(),
        }
        return result

    if not isinstance(result, User) or result.pk != accepted.pk:
        raise Http404
    result.refresh_from_db(from_queryset=User.objects.select_for_update())
    if not result.is_active or not result.is_superuser or result.has_usable_password():
        raise Http404
    result.backend = "weblate.accounts.auth.WeblateUserBackend"
    auth_login(request, result, backend=result.backend)
    grant_sensitive_verification(request, user=result, invitation=True)
    adjust_session_expiry(request=request, user=result, is_login=False, force=True)
    return redirect("password")


def confirm_removal_email(request: AuthenticatedHttpRequest) -> HttpResponseBase:
    """Run only the removal challenge when email sign-in is disabled."""
    strategy = RemovalStrategy(Storage, request)
    request.social_strategy = strategy
    if getattr(request, "weblate_email_confirmation", False):
        if not request.session.get("account_remove"):
            raise Http404
        # user_remove supplies the account address. Ignore any submitted fields.
        strategy.email_data = {"email": request.GET["email"]}
    backend = strategy.get_backend(
        "email", redirect_uri=reverse("social:complete", args=("email",))
    )
    request.backend = backend
    if strategy.email_data is not None:
        result = backend.complete(user=request.user)
    else:
        resume = partial_pipeline_result(backend, request.user)
        if resume.response is not None:
            return resume.response
        if resume.halt:
            return redirect("login")
        if not resume.partial:
            raise Http404
        result = backend.continue_pipeline(resume.partial)
        strategy.clean_partial_pipeline(resume.partial.token)
    if not isinstance(result, HttpResponseBase):
        raise Http404
    return result


def send_email_confirmation(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Start e-mail authentication after a Weblate form has validated the request."""
    request.weblate_email_confirmation = True
    return social_complete(request, "email")


@csrf_exempt
@login_not_required
@never_cache
def social_complete(request: AuthenticatedHttpRequest, backend: str):
    """
    Social authentication completion endpoint.

    Wrapper around social_django.views.complete:

    - Handles backend errors gracefully
    """
    if response := prepare_oidc_login(
        request, request.session.get(REDIRECT_FIELD_NAME)
    ):
        return response
    try:
        pending = request.session.get(INVITATION_PARTIAL_SESSION)
        if (
            backend == "email"
            and pending
            and request.GET.get("partial_token") == pending["token"]
            and request.session.get(PARTIAL_TOKEN_SESSION_NAME) == pending["token"]
        ):
            return register_invited_superuser(request)
        # Keep recovery ownership checks locked through identity association
        # and password reset, including resumed e-mail pipelines.
        with transaction.atomic() if backend == "email" else nullcontext():
            if (
                backend == "email"
                and request.user.is_authenticated
                and "email" not in get_auth_keys()
            ):
                return confirm_removal_email(request)
            response = complete(request, backend)
    except (SocialAuthBaseException, ValidationError) as error:
        strategy = getattr(request, "social_strategy", None)
        if isinstance(strategy, WeblateStrategy) and strategy.invalid_partial_token:
            strategy.clean_partial_pipeline(strategy.invalid_partial_token)
        return handle_auth_error(request, backend, error)

    next_url = getattr(request, "sensitive_provider_proof", "")
    if pending_destination(request, next_url):
        return HttpResponseRedirect(complete_sensitive_submission(request, next_url))

    # Finish second factor authentication
    if persistent_id := request.session.pop(DEVICE_ID_SESSION_KEY, None):
        device = Device.from_persistent_id(persistent_id)
        otp_login(request, device)

    if request.user.is_authenticated and request.session.get("oidc_only"):
        # social-auth sets its own timeout after the pipeline and login signal.
        adjust_session_expiry(
            request=request, user=request.user, is_login=False, force=True
        )

    return response


@login_required
@require_POST
async def subscribe(request: AuthenticatedHttpRequest):
    if "onetime" in request.POST:
        await request.user.aprepare_permissions()
        component = await Component.objects.select_related("project").aget(
            pk=request.POST["component"]
        )
        request.user.check_access_component(component)
        subscription = Subscription(
            user=request.user,
            notification=request.POST["onetime"],
            scope=NotificationScope.SCOPE_COMPONENT,
            frequency=NotificationFrequency.FREQ_INSTANT,
            project=component.project,
            component=component,
            onetime=True,
        )
        try:
            subscription.full_clean(
                exclude={"user", "project", "component"},
                validate_unique=False,
                validate_constraints=False,
            )
        except ValidationError:
            pass
        else:
            await Subscription.objects.aupdate_or_create(
                user=subscription.user,
                notification=subscription.notification,
                scope=subscription.scope,
                project=subscription.project,
                component=subscription.component,
                defaults={
                    "frequency": subscription.frequency,
                    "onetime": subscription.onetime,
                },
            )
        messages.success(request, gettext("Notification settings adjusted."))
    return redirect_profile("#notifications")


@login_not_required
async def unsubscribe(request: AuthenticatedHttpRequest):
    if "i" in request.GET:
        try:
            subscription = await Subscription.aget_by_signed_id(request.GET["i"])
        except (BadSignature, SignatureExpired, Subscription.DoesNotExist):
            messages.error(
                request,
                gettext(
                    "The notification change link is no longer valid, "
                    "please sign in to configure notifications."
                ),
            )
        else:
            subscription.frequency = NotificationFrequency.FREQ_NONE
            await subscription.asave(update_fields=["frequency"])
            messages.success(request, gettext("Notification settings adjusted."))

    return redirect_profile("#notifications")


@csrf_exempt
@login_not_required
@never_cache
def saml_metadata(request: AuthenticatedHttpRequest):
    if "social_core.backends.saml.SAMLAuth" not in settings.AUTHENTICATION_BACKENDS:
        raise Http404

    # Generate metadata
    complete_url = reverse("social:complete", args=("saml",))
    saml_backend = load_backend(load_strategy(request), "saml", complete_url)
    metadata, errors = saml_backend.generate_metadata_xml()

    # Handle errors
    if errors:
        add_breadcrumb(
            category="auth", message="SAML errors", errors=errors, metadata=metadata
        )
        msg = "Invalid SAML metadata"
        raise ImproperlyConfigured(msg)

    return HttpResponse(content=metadata, content_type="text/xml")


@method_decorator(login_required, name="dispatch")
@method_decorator(profile_response, name="dispatch")
class UserList(ListView):
    paginate_by = 50
    model = User
    form_class = UserSearchForm
    initial_query = ""

    def get_base_queryset(self):
        return User.objects.filter(is_active=True)

    def get_queryset(self):
        users = self.get_base_queryset().filter_search_access(self.request.user)
        form = self.form
        unrestricted = can_browse_users(self.request.user)
        if not unrestricted and not can_search_scoped_users(self.request.user):
            raise Http404
        if form.is_valid():
            search = form.cleaned_data.get("q", "")
            if not unrestricted:
                try:
                    search_filters, annotations = parse_query(
                        search, parser="user", user=self.request.user
                    )
                except SearchQueryError as error:
                    raise Http404 from error
                if not is_resource_bounded(search_filters):
                    raise Http404
                users = users.annotate(**annotations).filter(search_filters).distinct()
            elif search:
                users = users.search(
                    search, parser=form.fields["q"].parser, user=self.request.user
                )
        elif not unrestricted:
            raise Http404
        else:
            users = users.order()

        return users.order_by(self.sort_query)

    def setup(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:  # type: ignore[override]
        super().setup(request, *args, **kwargs)
        if "q" in request.GET:
            form = self.form_class(request.GET)
        else:
            form = self.form_class({"q": self.initial_query})
        self.form = form
        self.sort_query = ""
        if form.is_valid():
            self.sort_query = form.cleaned_data.get("sort_by", "")
        if not self.sort_query:
            self.sort_query = "-date_joined"

    def get_context_data(self, **kwargs):
        """Create context for rendering page."""
        context = super().get_context_data(**kwargs)
        context["form"] = self.form
        context["sort_query"] = self.sort_query
        context["sort_name"] = self.form.sort_choices[self.sort_query.strip("-")]
        context["sort_choices"] = self.form.sort_choices
        context["query_params"] = QueryDict(mutable=True)
        context["query_params"].update(
            q=self.form.cleaned_data.get("q", "").strip(), sort_by=self.sort_query
        )
        return context


@method_decorator(login_required, name="dispatch")
class RecoveryCodesView(TemplateView):
    template_name = "accounts/recovery-codes.html"

    def post(self, request, *args, **kwargs):
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(
                request, "generate-recovery-codes", request.path
            )
        return generate_recovery_codes(request, Submission(request.POST, request.GET))

    def get(self, request, *args, **kwargs):
        if not has_recent_sensitive_verification(request):
            return sensitive_verification_redirect(request, request.path)
        user = request.user
        AuditLog.objects.create(user, request, "recovery-show")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        user = self.request.user
        recovery_codes = StaticToken.objects.filter(device__user=user).values_list(
            "token", flat=True
        )
        result["recovery_codes"] = recovery_codes
        result["recovery_codes_str"] = "\n".join(recovery_codes)
        return result


@sensitive_operation("generate-recovery-codes")
@transaction.atomic
def generate_recovery_codes(request: AuthenticatedHttpRequest, _submission: Submission):
    user = request.user
    User.objects.select_for_update().get(pk=user.pk)
    # Delete all existing tokens
    StaticToken.objects.filter(device__user=user).delete()

    # Get device
    device = StaticDevice.objects.filter(user=user).first()
    if device is None:
        device = StaticDevice.objects.create(user=user, name="Backup Code")

    # Generate tokens
    for _i in range(16):
        token = StaticToken.random_token()
        device.token_set.create(token=token)

    AuditLog.objects.create(user, request, "recovery-generate")

    return redirect("recovery-codes")


FIRST_FACTOR_TARGETS = {
    "totp": "totp",
    "webauthn": "webauthn-register",
    "sensitive": "profile",
}


def first_factor_redirect(request: AuthenticatedHttpRequest, target: str):
    return redirect(f"{reverse('first-factor-verify')}?{urlencode({'target': target})}")


@login_required
@session_ratelimit_post("confirm", logout_user=False)
@never_cache
@sensitive_post_parameters()
def first_factor_verify(request: AuthenticatedHttpRequest):
    """Verify an existing credential before binding the first authenticator."""
    target = request.POST.get("target", request.GET.get("target", "totp"))
    if target not in FIRST_FACTOR_TARGETS:
        return HttpResponseBadRequest("Invalid enrollment target")
    next_url = request.POST.get("next", request.GET.get("next", ""))
    if not (
        next_url.startswith("/")
        and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}
        )
    ):
        next_url = reverse("profile")
    if target == "sensitive" and request.user.profile.has_2fa:
        return start_pending_verification(request, next_url)
    if target != "sensitive" and request.user.profile.has_2fa:
        return redirect(FIRST_FACTOR_TARGETS[target])
    if (
        target == "sensitive"
        and has_recent_sensitive_verification(request)
        and not pending_destination(request, next_url)
    ):
        return HttpResponseRedirect(next_url)
    if target != "sensitive" and has_first_factor_grant(request):
        return redirect(FIRST_FACTOR_TARGETS[target])

    user = request.user
    form = FirstFactorPasswordForm(
        request, request.POST if request.method == "POST" else None
    )
    associations = [
        (association, get_auth_name(association.provider))
        for association in user.social_auth.filter(provider__in=get_auth_keys())
        if association.provider != "email"
    ]
    backend_path = request.session.get("_auth_user_backend")
    has_password_method = user.has_usable_password() or (
        isinstance(backend_path, str)
        and backend_path in settings.AUTHENTICATION_BACKENDS
        and not backend_path.startswith("social_core.")
        and backend_path != "weblate.accounts.auth.WeblateUserBackend"
    )
    can_recover_by_email = (
        not has_password_method and not associations and "email" in get_auth_keys()
    )
    if request.method == "POST":
        if "password" in request.POST:
            if form.is_valid():
                request.session.cycle_key()
                rotate_token(request)
                if target == "sensitive":
                    grant_sensitive_verification(request)
                    return HttpResponseRedirect(
                        complete_sensitive_submission(request, next_url)
                    )
                clear_pending_first_factor(request)
                grant_first_factor(request)
                return redirect(FIRST_FACTOR_TARGETS[target])
            rotate_token(request)
        elif "association" in request.POST:
            association = next(
                (
                    item
                    for item, _name in associations
                    if str(item.pk) == request.POST["association"]
                ),
                None,
            )
            if association is None:
                return HttpResponseBadRequest("Invalid authentication provider")
            request.session[SESSION_FIRST_FACTOR_SSO] = {
                "user": user.pk,
                "hash": user.get_session_auth_hash(),
                "association": association.pk,
                "provider": association.provider,
                "target": target,
                "next": next_url,
                "time": int(time.time()),
            }
            return social_auth(request, association.provider)
        elif "email_recovery" in request.POST and can_recover_by_email:
            auth_logout(request)
            return redirect("password_reset")

    return render(
        request,
        "accounts/first-factor-verify.html",
        {
            "target": target,
            "next_url": next_url,
            "confirm_form": form,
            "has_password_method": has_password_method,
            "associations": associations,
            "can_recover_by_email": can_recover_by_email,
        },
    )


def require_enrollment_verification(
    target: str,
) -> Callable[[Callable[..., HttpResponseBase]], Callable[..., HttpResponseBase]]:
    """Require a fresh factor, or independent proof for the first one."""

    def decorate(
        view: Callable[..., HttpResponseBase],
    ) -> Callable[..., HttpResponseBase]:
        @wraps(view)
        def wrapped(
            request: AuthenticatedHttpRequest, *args: object, **kwargs: object
        ) -> HttpResponseBase:
            if not request.user.profile.has_2fa and not has_first_factor_grant(request):
                return first_factor_redirect(request, target)
            if not has_recent_second_factor(request):
                return second_factor_verification_redirect(request, request.path)
            return view(request, *args, **kwargs)

        return wrapped

    return decorate


@method_decorator(login_required, name="dispatch")
@method_decorator(require_enrollment_verification("webauthn"), name="dispatch")
class WebAuthnRegistrationView(TemplateView):
    template_name = "accounts/webauthn-register.html"


class RecentSecondFactorRequiredError(OTPWebAuthnApiError):
    status_code = 403
    default_detail = (
        "Verify your identity with a second factor before registering a security key."
    )
    default_code = "recent_second_factor_required"


class FirstFactorVerificationRequiredError(OTPWebAuthnApiError):
    status_code = 403
    default_detail = (
        "Verify your existing sign-in method before registering a security key."
    )
    default_code = "first_factor_verification_required"


def check_webauthn_registration(request):
    if not request.user.is_authenticated:
        raise FirstFactorVerificationRequiredError
    if not request.user.profile.has_2fa and not has_first_factor_grant(request):
        raise FirstFactorVerificationRequiredError
    if not has_recent_second_factor(request):
        raise RecentSecondFactorRequiredError


class WeblateBeginCredentialRegistrationView(BeginCredentialRegistrationView):
    def user_is_mfa_enrolled(self, user):
        # Recovery codes alone are not a configured second factor in Weblate.
        return user.profile.has_2fa

    def initial(self, request, *args, **kwargs):
        check_webauthn_registration(request)
        return super().initial(request, *args, **kwargs)


class WeblateCompleteCredentialRegistrationView(CompleteCredentialRegistrationView):
    def user_is_mfa_enrolled(self, user):
        return user.profile.has_2fa

    def initial(self, request, *args, **kwargs):
        check_webauthn_registration(request)
        return super().initial(request, *args, **kwargs)

    def post(self, *args, **kwargs):
        first_enrollment = not self.request.user.profile.has_2fa
        response = super().post(*args, **kwargs)
        if first_enrollment and response.status_code == 200:
            credential_id = json.loads(response.content).get("id")
            if WebAuthnCredential.objects.filter(
                pk=credential_id, user=self.request.user
            ).exists():
                self.request.session.pop(SESSION_FIRST_FACTOR_GRANT, None)
                self.request.session[SESSION_FIRST_WEBAUTHN_NAME] = {
                    "user": self.request.user.pk,
                    "hash": self.request.user.get_session_auth_hash(),
                    "credential": credential_id,
                    "time": int(time.time()),
                }
        return response


@method_decorator(login_required, name="dispatch")
class WebAuthnCredentialView(DetailView):
    model = WebAuthnCredential

    message_remove = gettext_lazy("The security key was removed.")
    message_add = gettext_lazy("The security key %s was registered.")

    def get_queryset(self):
        return super().get_queryset().filter(user=self.request.user)

    def get(self, request, *args, **kwargs):
        if not has_recent_second_factor(request):
            return second_factor_verification_redirect(request, request.path)
        return redirect_profile("#security")

    def post(self, request, *args, **kwargs):
        return self.submit(request, Submission(request.POST, request.GET))

    @transaction.atomic
    def submit(self, request: AuthenticatedHttpRequest, submission: Submission):
        if self.model is TOTPDevice:
            User.objects.select_for_update().get(pk=request.user.pk)
        obj = self.get_object()
        data = submission.data
        naming = request.session.get(SESSION_FIRST_WEBAUTHN_NAME)
        first_name = (
            isinstance(obj, WebAuthnCredential)
            and isinstance(naming, dict)
            and isinstance(naming.get("time"), int)
            and not isinstance(naming.get("time"), bool)
            and naming["time"] <= int(time.time())
            and naming["time"] + FIRST_FACTOR_VERIFY_SECONDS >= int(time.time())
            and naming.get("user") == request.user.pk
            and naming.get("hash") == request.user.get_session_auth_hash()
            and naming.get("credential") == obj.pk
            and "name" in data
            and "delete" not in data
        )
        if not has_recent_second_factor(request) and not first_name:
            return stage_sensitive_submission(
                request,
                "edit-authenticator",
                f"{reverse('profile')}#security",
                device_id=obj.pk,
                is_totp=self.model is TOTPDevice,
            )
        if "delete" in data:
            key_name = get_key_name(obj)
            obj.delete()
            AuditLog.objects.create(
                request.user, request, "twofactor-remove", device=key_name
            )
            messages.success(request, self.message_remove)
        elif "name" in data:
            obj.name = data["name"]
            obj.save(update_fields=["name"])
            if first_name:
                request.session.pop(SESSION_FIRST_WEBAUTHN_NAME, None)
            key_name = get_key_name(obj)
            audit_pk = request.session.pop(SESSION_WEBAUTHN_AUDIT, None)
            if isinstance(obj, WebAuthnCredential) and audit_pk is not None:
                audit = AuditLog.objects.get(pk=audit_pk)
                audit.params = {"device": key_name}
                audit.save(update_fields=["params"])
            messages.success(
                request,
                self.message_add % key_name,
            )
        return redirect_profile("#security")


class TOTPDetailView(WebAuthnCredentialView):
    model = TOTPDevice

    message_remove = gettext_lazy("The authentication app was removed.")
    message_add = gettext_lazy("The authentication app %s was registered.")

    def get_queryset(self):
        return super().get_queryset().filter(confirmed=True)


@sensitive_operation("edit-authenticator")
def submit_authenticator(
    request: AuthenticatedHttpRequest,
    submission: Submission,
    device_id: int,
    is_totp: bool,
):
    view = TOTPDetailView() if is_totp else WebAuthnCredentialView()
    view.setup(request, pk=device_id)
    return view.submit(request, submission)


@method_decorator(login_required, name="dispatch")
@method_decorator(require_enrollment_verification("totp"), name="dispatch")
class TOTPView(FormView):
    template_name = "accounts/totp.html"
    form_class = TOTPDeviceForm
    session_key = SESSION_SECOND_FACTOR_TOTP

    request: AuthenticatedHttpRequest
    device: TOTPDevice

    def get(self, request, *args, **kwargs):
        # Session-only enrollments from older versions must start with a new key.
        request.session.pop("weblate:second_factor:totp_key", None)
        with transaction.atomic():
            # Share one pending enrollment across sessions. Use the same lock
            # as confirmation and cleanup so concurrent GETs cannot exceed it.
            User.objects.select_for_update().get(pk=request.user.pk)
            pending = TOTPDevice.objects.filter(user=request.user, confirmed=False)
            device = (
                pending.filter(
                    created_at__gt=timezone.now()
                    - timedelta(seconds=TOTP_ENROLLMENT_SECONDS)
                )
                .order_by("pk")
                .first()
            )
            if device is None:
                device = TOTPDevice.objects.create(user=request.user, confirmed=False)
            pending.exclude(pk=device.pk).delete()
        request.session[self.session_key] = device.pk
        self.device = device
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        device_id = request.session.get(self.session_key)
        if not isinstance(device_id, int) or request.POST.get("enrollment") != str(
            device_id
        ):
            return self.invalid_enrollment()

        with transaction.atomic():
            # Serialize enrollments and removals, including when no confirmed
            # device exists yet. Session data alone cannot prevent replay.
            User.objects.select_for_update().get(pk=request.user.pk)
            device = (
                TOTPDevice.objects.select_for_update()
                .filter(pk=device_id, user=request.user, confirmed=False)
                .first()
            )
            if (
                device is None
                or device.created_at is None
                or device.created_at
                <= timezone.now() - timedelta(seconds=TOTP_ENROLLMENT_SECONDS)
            ):
                return self.invalid_enrollment()
            self.device = device
            form = self.get_form()
            if not form.is_valid():
                return self.form_invalid(form)
            if not device.verify_token(form.cleaned_data["token"]):
                form.add_error("token", form.error_messages["invalid_token"])
                # Commit failed verification so throttling is preserved.
                return self.form_invalid(form)
            return self.form_valid(form)

    @staticmethod
    def invalid_enrollment() -> HttpResponseBadRequest:
        return HttpResponseBadRequest(
            gettext(
                "This authentication app registration is no longer valid. "
                "Start a new registration."
            ),
            content_type="text/plain; charset=utf-8",
        )

    @cached_property
    def totp_key(self) -> str:
        return self.device.key

    @cached_property
    def totp_key_b32(self) -> str:
        key = self.totp_key
        rawkey = unhexlify(key.encode("ascii"))
        return b32encode(rawkey).decode("utf-8")

    @cached_property
    def totp_url(self) -> str:
        # For a complete run-through of all the parameters, have a look at the
        # specs at:
        # https://github.com/google/google-authenticator/wiki/Key-Uri-Format

        accountname = self.request.user.username
        issuer = settings.SITE_TITLE
        label = f"{issuer}: {accountname}"

        # Ensure that the secret parameter is the FIRST parameter of the URI, this
        # allows Microsoft Authenticator to work.
        query = (
            ("secret", self.totp_key_b32),
            ("digits", "6"),
            ("issuer", issuer),
        )

        return f"otpauth://totp/{quote(label)}?{urlencode(query)}"

    @property
    def totp_svg(self):
        image = qrcode.make(self.totp_url, image_factory=qrcode.image.svg.SvgPathImage)
        # ruff: ignore[suspicious-mark-safe-usage]
        return mark_safe(image.to_string(encoding="unicode"))

    def get_context_data(self, **kwargs):
        """Create context for rendering page."""
        context = super().get_context_data(**kwargs)
        context["totp_key_b32"] = self.totp_key_b32
        context["totp_url"] = self.totp_url
        context["totp_svg"] = self.totp_svg
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["device"] = self.device
        return kwargs

    def form_valid(self, form: TOTPDeviceForm):
        user = self.request.user
        device = self.device
        device.name = form.cleaned_data["name"]
        device.confirmed = True
        device.save(update_fields=["name", "confirmed"])
        self.request.session.pop(SESSION_FIRST_FACTOR_GRANT, None)
        AuditLog.objects.create(
            user,
            self.request,
            "twofactor-add",
            device=get_key_name(device),
        )
        if form.cleaned_data["remove_previous"]:
            for old in user.totpdevice_set.filter(confirmed=True).exclude(pk=device.pk):
                key_name = get_key_name(old)
                old.delete()
                AuditLog.objects.create(
                    user, self.request, "twofactor-remove", device=key_name
                )

        self.request.session.pop(self.session_key, None)
        return redirect_profile("#security")


SECOND_FACTOR_LOCKED_MESSAGE = gettext_lazy(
    "Too many failed authentication attempts. Please reset your password to "
    "regain access to your account."
)


class SecondFactorLockedError(OTPWebAuthnApiError):
    status_code = 403
    default_detail = SECOND_FACTOR_LOCKED_MESSAGE
    default_code = "account_locked"


class SecondFactorMixin(View):
    request: AuthenticatedHttpRequest
    locked_user: User | None = None

    def second_factor_completed(self, device: Device) -> User:
        # Store audit log entry about used device and update last used device type
        user = self.get_user()
        user.profile.log_2fa(self.request, device)
        clear_second_factor_session(self.request, preserve_social=True)
        # Signing in cycles the key in auth_login, but confirming an already
        # signed-in session does not; copies of it must not gain verification
        self.request.session.cycle_key()
        rotate_token(self.request)
        self.request.session[SESSION_SECOND_FACTOR_TIMESTAMP] = {
            "user": user.pk,
            "time": int(time.time()),
        }

        if not self.request.session.get(SESSION_SECOND_FACTOR_SOCIAL):
            # Keep login on social pipeline if we got here from it
            auth_login(self.request, user)
            # Perform OTP login
            otp_login(self.request, device)
            adjust_session_expiry(
                request=self.request,
                user=user,
                is_login=False,
                force=True,
            )
        else:
            self.request.session[DEVICE_ID_SESSION_KEY] = device.persistent_id
            # This is completed in social_complete after completing social login
        return user

    def second_factor_failed(self) -> bool:
        user = self.get_user()
        audit = user.profile.log_2fa_failed(self.request, self.get_backend())
        if not audit.check_rate_limit(self.request):
            return False
        clear_second_factor_session(self.request)
        return True

    def get_user(self) -> User:
        if self.locked_user is not None:
            return self.locked_user
        return self.get_pending_user()

    def get_pending_user(self, *, for_update: bool = False) -> User:
        try:
            user_id, backend = self.request.session[SESSION_SECOND_FACTOR_USER]
            session_auth_hash = self.request.session[SESSION_SECOND_FACTOR_HASH]
        except (KeyError, TypeError, ValueError) as error:
            clear_second_factor_session(self.request)
            raise Http404 from error
        users = User.objects.all()
        if for_update:
            users = users.select_for_update()
        try:
            user = users.get(pk=user_id)
        except (TypeError, ValueError, User.DoesNotExist) as error:
            clear_second_factor_session(self.request)
            raise Http404 from error
        if not isinstance(session_auth_hash, str) or not constant_time_compare(
            session_auth_hash, user.get_session_auth_hash()
        ):
            clear_second_factor_session(self.request)
            raise Http404
        user.backend = backend
        return user

    def get_backend(self) -> DeviceType:
        raise NotImplementedError


@method_decorator(login_not_required, name="dispatch")
class SecondFactorLoginView(SecondFactorMixin, RedirectURLMixin, FormView):
    template_name = "accounts/2fa.html"
    next_page = settings.LOGIN_REDIRECT_URL
    forms: ClassVar[dict[str, type[Form]]] = {
        "totp": TOTPTokenForm,
        "webauthn": WebAuthnTokenForm,
        "recovery": OTPTokenForm,
    }
    request: AuthenticatedHttpRequest
    continuation_url: str | None = None

    def get_backend(self) -> DeviceType:
        backend = self.kwargs["backend"]
        if backend not in self.forms:
            raise Http404
        return backend

    def get_form_class(self):
        return self.forms[self.get_backend()]

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.user
        kwargs["request"] = self.request
        return kwargs

    def get_context_data(self, **kwargs):
        """Create context for rendering page."""
        context = super().get_context_data(**kwargs)
        context["second_factor_types"] = self.user.profile.second_factor_types - {
            self.get_backend()
        }
        context["next"] = self.request.GET.get("next", "")
        context["title"] = gettext("Second factor sign in")
        return context

    @method_decorator(session_ratelimit_post("second_factor"))
    @method_decorator(login_not_required)
    def dispatch(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        if request.method != "POST":
            self.user = self.get_user()
        return super().dispatch(request, *args, **kwargs)

    def post(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        with transaction.atomic():
            self.user = self.locked_user = self.get_pending_user(for_update=True)
            response = super().post(request, *args, **kwargs)
        if self.continuation_url is not None:
            return HttpResponseRedirect(
                complete_sensitive_submission(request, self.continuation_url)
            )
        return response

    def form_valid(self, form):
        next_url = self.get_success_url()
        if matches_second_factor_continuation(self.request, next_url):
            self.continuation_url = next_url
        self.second_factor_completed(form.user.otp_device)
        return HttpResponseRedirect(next_url)

    def form_invalid(self, form):
        if self.second_factor_failed():
            messages.error(self.request, force_str(SECOND_FACTOR_LOCKED_MESSAGE))
            return redirect("login")
        return super().form_invalid(form)


class WebAuthnMixin(SecondFactorMixin):
    def get_backend(self) -> DeviceType:
        return "webauthn"


@method_decorator(login_not_required, name="dispatch")
class WeblateBeginCredentialAuthenticationView(
    WebAuthnMixin, BeginCredentialAuthenticationView
):
    pass


@method_decorator(session_ratelimit_post("second_factor"), name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class WeblateCompleteCredentialAuthenticationView(
    WebAuthnMixin, CompleteCredentialAuthenticationView
):
    continuation: tuple[WebAuthnCredential, str] | None = None

    def complete_auth(self, device: WebAuthnCredential) -> User:
        next_url = self.get_success_url()
        if matches_second_factor_continuation(self.request, next_url):
            self.continuation = device, next_url
        return self.second_factor_completed(device)

    def post(self, *args, **kwargs):
        result = self.verify_assertion(*args, **kwargs)
        if isinstance(result, OTPWebAuthnApiError):
            raise result
        if self.continuation is not None:
            device, next_url = self.continuation
            data = self.get_success_data(device)
            data["redirect_url"] = complete_sensitive_submission(self.request, next_url)
            return JsonResponse(data)
        return result

    @transaction.atomic
    def verify_assertion(self, *args, **kwargs):
        self.locked_user = self.get_pending_user(for_update=True)
        try:
            return super().post(*args, **kwargs)
        except OTPWebAuthnApiError as error:
            if self.second_factor_failed():
                return SecondFactorLockedError()
            # The base view converts this error after the failure is committed.
            return error
