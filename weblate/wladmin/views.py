# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import timedelta
from shutil import disk_usage

# pylint: disable-next=unused-import
from typing import TYPE_CHECKING, Any, Literal, cast, get_args
from urllib.parse import quote, urlencode

import httpx2
from django.conf import settings
from django.core.cache import cache
from django.core.checks import run_checks
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count, F, Max, Prefetch
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import ListView
from django.views.generic.edit import CreateView, FormMixin

from weblate.accounts.continuation import (
    Submission,
    sensitive_operation,
    stage_sensitive_submission,
)
from weblate.accounts.forms import AdminUserSearchForm, ContactForm
from weblate.accounts.utils import (
    delete_api_tokens,
    get_site_api_tokens,
    has_recent_sensitive_verification,
    remove_user,
    require_sensitive_verification,
    sensitive_verification_redirect,
)
from weblate.accounts.views import UserList, get_initial_contact
from weblate.auth.audit import audit_team_changes
from weblate.auth.decorators import (
    check_management_access,
    management_access,
    management_permission_required,
)
from weblate.auth.forms import (
    AdminBulkInviteForm,
    AdminInviteUserForm,
    SitewideTeamForm,
)
from weblate.auth.models import Group, Invitation, TeamMembership, User
from weblate.auth.utils import (
    format_membership_limit_language_codes,
    prefetch_membership_limit_languages,
)
from weblate.configuration.models import Setting, SettingCategory
from weblate.configuration.views import CustomCSSView
from weblate.lang.forms import get_language_code_choices
from weblate.lang.models import Language
from weblate.memory.models import Memory, MemoryScopeMigrationState
from weblate.memory.tasks import MEMORY_SCOPE_COMPACTION_STATE
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.base import AlertSeverity
from weblate.trans.forms import AnnouncementForm
from weblate.trans.models import Alert, Announcement, Change, Component, Project
from weblate.trans.util import redirect_param
from weblate.utils import messages
from weblate.utils.bot_protection import option, verification_stats
from weblate.utils.cache import measure_cache_latency
from weblate.utils.celery import get_queue_stats
from weblate.utils.const import SUPPORT_STATUS_CACHE_KEY
from weblate.utils.db import (
    get_database_disk_usage,
    get_database_size,
    measure_database_latency,
)
from weblate.utils.encoding import get_encoding_list
from weblate.utils.errors import report_error, report_message
from weblate.utils.filesystem import filesystem_latency_snapshot
from weblate.utils.requests import fetch_url
from weblate.utils.site import get_site_url
from weblate.utils.stats import prefetch_stats
from weblate.utils.token import get_token
from weblate.utils.version import GIT_LINK, GIT_REVISION
from weblate.utils.views import show_form_errors
from weblate.utils.zammad import ZammadError, submit_zammad_ticket
from weblate.vcs.ssh import (
    KeyType,
    add_host_key,
    can_generate_key,
    generate_ssh_key,
    get_all_key_data,
    get_host_key_entries,
    get_key_data_raw,
    remove_host_key,
)
from weblate.wladmin.forms import (
    ActivateForm,
    AppearanceForm,
    BackupForm,
    BackupSelectionForm,
    SiteTokenCreateForm,
    SiteTokenGroupForm,
    SiteTokenManageForm,
    SSHAddForm,
    TestMailForm,
    WorkspaceCreateForm,
    apply_site_token_groups,
    sitewide_teams_queryset,
)
from weblate.wladmin.middleware import (
    claim_configuration_health_check,
    perform_configuration_health_check,
)
from weblate.wladmin.models import (
    BackupService,
    ConfigurationError,
    SecurityFinding,
    SecurityScan,
    SupportStatus,
    get_support_url,
)
from weblate.wladmin.tasks import backup, support_status_update
from weblate.workspaces.models import Workspace
from weblate.workspaces.views import WorkspaceListBase

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.forms import ModelForm
    from django.http import HttpRequest
    from django.http.request import QueryDict
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import AuthenticatedHttpRequest, GroupQuerySet

MENU: tuple[tuple[str, str, StrOrPromise], ...] = (
    ("index", "manage", gettext_lazy("Weblate status")),
    ("backups", "manage-backups", gettext_lazy("Backups")),
    ("memory", "manage-memory", gettext_lazy("Translation memory")),
    ("performance", "manage-performance", gettext_lazy("Performance report")),
    ("ssh", "manage-ssh", gettext_lazy("SSH keys")),
    ("alerts", "manage-alerts", gettext_lazy("Diagnostics")),
    ("repos", "manage-repos", gettext_lazy("Repositories")),
    ("workspaces", "manage-workspaces", gettext_lazy("Workspaces")),
    ("users", "manage-users", gettext_lazy("Users")),
    ("teams", "manage-teams", gettext_lazy("Teams")),
    ("api-tokens", "manage-api-tokens", gettext_lazy("API tokens")),
    ("appearance", "manage-appearance", gettext_lazy("Appearance")),
    ("tools", "manage-tools", gettext_lazy("Tools")),
    ("machinery", "manage-machinery", gettext_lazy("Translation services")),
    ("addons", "manage-addons", gettext_lazy("Add-ons")),
    ("github", "manage-github-accounts", gettext_lazy("Code-hosting connections")),
)
if "weblate.billing" in settings.INSTALLED_APPS:
    MENU += (("billing", "manage-billing", gettext_lazy("Billing")),)

DISCOVERY_REGISTRATION_SESSION = "discovery_registration"
DISCOVERY_REGISTRATION_STATE_AGE = timedelta(minutes=10)
DISCOVERY_ACTIVATION_CODE_MAX_LENGTH = 100
DISCOVERY_CALLBACK_PATH = "/manage/discovery/callback/"


def get_discovery_registration_url() -> str:
    return get_support_url("subscription/discovery/register/")


def get_discovery_activation_url() -> str:
    return get_support_url("api/support/activation/")


def get_discovery_site_url(callback_path: str) -> str:
    return get_site_url(callback_path.removesuffix(DISCOVERY_CALLBACK_PATH)).rstrip("/")


def store_discovery_registration_state(request: AuthenticatedHttpRequest) -> str:
    state = get_token("discovery")
    request.session[DISCOVERY_REGISTRATION_SESSION] = {
        "state": state,
        "expires": (timezone.now() + DISCOVERY_REGISTRATION_STATE_AGE).timestamp(),
    }
    return state


def validate_discovery_registration_state(
    request: AuthenticatedHttpRequest, state: str
) -> bool:
    stored = request.session.get(DISCOVERY_REGISTRATION_SESSION)
    if not stored:
        return False
    if stored.get("expires", 0) < timezone.now().timestamp():
        request.session.pop(DISCOVERY_REGISTRATION_SESSION, None)
        return False
    if stored.get("state") != state:
        return False
    request.session.pop(DISCOVERY_REGISTRATION_SESSION, None)
    return True


def get_discovery_unavailable_reason() -> str:
    if settings.SITE_TITLE == "Weblate":
        return gettext(
            "Please change SITE_TITLE in settings to make your Weblate easy "
            "to recognize in Discover Weblate."
        )
    return ""


def unlink_support_status() -> None:
    SupportStatus.objects.select_for_update().filter(enabled=True).update(
        discoverable=False, enabled=False
    )
    cache.delete(SUPPORT_STATUS_CACHE_KEY)


@management_access
def manage(request: AuthenticatedHttpRequest) -> HttpResponse:
    support = SupportStatus.objects.get_current()
    initial = None
    activation_code = request.GET.get("activation")
    if activation_code and len(activation_code) < 400:
        initial = {"secret": activation_code}
    form = None
    if support.name != "community":
        form = ContactForm(
            request=request,
            hide_captcha=request.user.is_authenticated,
            initial=get_initial_contact(request),
        )

    return render(
        request,
        "manage/index.html",
        {
            "menu_items": MENU,
            "menu_page": "index",
            "support": support,
            "activate_form": ActivateForm(initial=initial),
            "support_form": form,
            "git_revision_link": GIT_LINK,
            "git_revision": GIT_REVISION,
            "discovery_unavailable_reason": get_discovery_unavailable_reason(),
        },
    )


@management_access
@require_POST
def support_form(request: AuthenticatedHttpRequest) -> HttpResponse:
    support = SupportStatus.objects.get_current()
    if support.name == "community":
        raise PermissionDenied
    form = ContactForm(
        request=request,
        hide_captcha=request.user.is_authenticated,
        data=request.POST,
    )
    if not form.is_valid():
        show_form_errors(request, form)
    else:
        try:
            url, number = submit_zammad_ticket(
                title=form.cleaned_data["subject"],
                body=form.cleaned_data["message"],
                name=form.cleaned_data["name"],
                email=form.cleaned_data["email"],
                zammad_url="https://care.weblate.org",
            )
            messages.success(
                request,
                format_html(
                    """{} <a href="{}">{}</a>""",
                    gettext("Customer care ticket created:"),
                    url,
                    number,
                ),
            )
        except ZammadError as error:
            messages.error(request, str(error))
    return redirect("manage")


def send_test_mail(email: str) -> None:
    send_mail(
        subject=f"Test e-mail from Weblate on {timezone.now()}",
        message="It works.",
        recipient_list=[email],
        from_email=None,
    )


@management_access
def tools(request: AuthenticatedHttpRequest) -> HttpResponse:
    can_configure = request.user.has_perm("management.configure")
    email_form = (
        TestMailForm(initial={"email": request.user.email}) if can_configure else None
    )
    can_post_announcement = request.user.has_perm("announcement.edit")
    announce_form = AnnouncementForm() if can_post_announcement else None

    if request.method == "POST":
        if "email" in request.POST:
            if not can_configure:
                raise PermissionDenied
            email_form = TestMailForm(request.POST)
            if email_form.is_valid():
                try:
                    send_test_mail(**email_form.cleaned_data)
                    messages.success(request, gettext("Test e-mail sent."))
                except Exception as error:
                    report_error("E-mail sending failed")
                    messages.error(
                        request, gettext("Could not send test e-mail: %s") % error
                    )
                return redirect("manage-tools")

        if "sentry" in request.POST:
            if not can_configure:
                raise PermissionDenied
            report_message("Test message", level="info")
            return redirect("manage-tools")

        if "message" in request.POST:
            if not can_post_announcement:
                raise PermissionDenied
            announce_form = AnnouncementForm(request.POST)
            if announce_form.is_valid():
                Announcement.objects.create(
                    user=request.user, **announce_form.cleaned_data
                )

    return render(
        request,
        "manage/tools.html",
        {
            "menu_items": MENU,
            "menu_page": "tools",
            "email_form": email_form,
            "announce_form": announce_form,
            "can_configure": can_configure,
            "can_post_announcement": can_post_announcement,
        },
    )


@management_permission_required("management.configure")
@require_POST
@transaction.atomic
def discovery(request: AuthenticatedHttpRequest) -> HttpResponse:
    support = SupportStatus.objects.get_current(for_update=True)
    discovery_unavailable_reason = get_discovery_unavailable_reason()

    if not support.discoverable and discovery_unavailable_reason:
        messages.error(request, discovery_unavailable_reason)
    elif support.secret and support.enabled:
        support.discoverable = not support.discoverable
        support.save(update_fields=["discoverable"])
        support_status_update.delay()

    return redirect("manage")


@management_permission_required("management.configure")
@require_POST
def discovery_register(request: AuthenticatedHttpRequest) -> HttpResponse:
    support = SupportStatus.objects.get_current()
    if support.secret:
        messages.error(
            request,
            gettext(
                "This installation is already linked to weblate.org. "
                "Use discovery settings to manage its listing."
            ),
        )
        return redirect("manage")

    discovery_unavailable_reason = get_discovery_unavailable_reason()
    if discovery_unavailable_reason:
        messages.error(request, discovery_unavailable_reason)
        return redirect("manage")

    state = store_discovery_registration_state(request)
    callback_path = reverse("manage-discovery-callback")
    query = urlencode(
        {
            "site_url": get_discovery_site_url(callback_path),
            "state": state,
        }
    )
    return redirect(f"{get_discovery_registration_url()}?{query}")


@management_permission_required("management.configure")
def discovery_callback(request: AuthenticatedHttpRequest) -> HttpResponse:
    state = request.GET.get("state", "")
    code = request.GET.get("code", "")
    if not validate_discovery_registration_state(request, state):
        messages.error(
            request,
            gettext("Could not enable Discover Weblate. Invalid activation state."),
        )
        return redirect("manage")
    if not code:
        messages.error(
            request,
            gettext("Could not enable Discover Weblate. Missing activation code."),
        )
        return redirect("manage")
    if len(code) > DISCOVERY_ACTIVATION_CODE_MAX_LENGTH:
        messages.error(
            request,
            gettext("Could not enable Discover Weblate. Invalid activation code."),
        )
        return redirect("manage")

    try:
        response = fetch_url(
            "post",
            get_discovery_activation_url(),
            data={"code": code},
            timeout=60,
        )
        payload = response.json()
        support = SupportStatus(secret=payload["secret"])
        support.refresh(
            site_url=get_discovery_site_url(reverse("manage-discovery-callback"))
        )
    except httpx2.TimeoutException:
        report_error("Activation timeout")
        messages.error(
            request,
            gettext("Could not enable Discover Weblate. Please try again later."),
        )
    except Exception:
        report_error("Activation error")
        messages.error(
            request,
            gettext("Could not enable Discover Weblate. Please try again later."),
        )
    else:
        with transaction.atomic():
            active_subscription = (
                SupportStatus.objects.select_for_update()
                .filter(enabled=True, has_subscription=True)
                .exists()
            )
            if active_subscription and not support.has_subscription:
                messages.error(
                    request,
                    gettext(
                        "Could not enable Discover Weblate because a support package "
                        "is already linked."
                    ),
                )
            else:
                support.discoverable = True
                SupportStatus.objects.select_for_update().filter(enabled=True).update(
                    enabled=False
                )
                support.save()
                transaction.on_commit(support_status_update.delay)
                messages.success(request, gettext("Discover Weblate enabled."))
    return redirect("manage")


@require_GET
@never_cache
def discovery_verification(request: HttpRequest, nonce: str) -> HttpResponse:
    support = SupportStatus.objects.get_current()
    if not support.discoverable or not support.secret:
        raise Http404
    proof = salted_hmac(
        "weblate.discovery", nonce, secret=support.secret, algorithm="sha256"
    ).hexdigest()
    return HttpResponse(proof, content_type="text/plain")


def _get_support_action_messages(*, refresh: bool) -> tuple[str, str, str, str]:
    if refresh:
        return (
            gettext("Support status refreshed."),
            gettext("Could not refresh support status. Please try again later."),
            gettext(
                "Could not refresh support status. The activation token is invalid."
            ),
            gettext("Could not refresh support status: %s"),
        )
    return (
        gettext("Support package activated."),
        gettext("Could not activate the support package. Please try again later."),
        gettext(
            "Could not activate the support package. Please ensure the activation "
            "token is correct."
        ),
        gettext("Could not activate the support package: %s"),
    )


@management_permission_required("management.configure")
@require_POST
@transaction.atomic
def activate(request: AuthenticatedHttpRequest) -> HttpResponse:
    support: SupportStatus | None = None
    refresh = "refresh" in request.POST
    unlink = False
    if refresh:
        success_message, retry_error, token_error, unexpected_error = (
            _get_support_action_messages(refresh=True)
        )
        support = SupportStatus.objects.get_current(for_update=True)
    elif "unlink" in request.POST:
        unlink = True
        success_message = gettext("Support package unlinked.")
        _, retry_error, token_error, unexpected_error = _get_support_action_messages(
            refresh=False
        )
        support = SupportStatus.objects.get_current(for_update=True)
        if support.secret and support.discoverable:
            support.discoverable = False
        else:
            support = None
            unlink_support_status()
            messages.success(request, success_message)
    else:
        success_message, retry_error, token_error, unexpected_error = (
            _get_support_action_messages(refresh=False)
        )
        form = ActivateForm(request.POST)
        if form.is_valid():
            support = SupportStatus(**form.cleaned_data)
        else:
            show_form_errors(request, form)

    if support is not None:
        activation_error = ""
        try:
            support.refresh()
        except httpx2.TimeoutException:
            report_error("Activation timeout")
            activation_error = retry_error
        except httpx2.HTTPStatusError as error:
            report_error("Activation error")
            if error.response is not None and error.response.status_code == 404:
                activation_error = token_error
            else:
                activation_error = retry_error
        except Exception as error:
            report_error("Activation error")
            activation_error = unexpected_error % error
        if activation_error:
            if unlink:
                unlink_support_status()
                messages.error(
                    request,
                    gettext(
                        "The support package was unlinked locally, but Discover "
                        "Weblate could not be disabled on weblate.org. The site "
                        "may remain listed."
                    ),
                )
            else:
                messages.error(request, activation_error)
        else:
            if unlink:
                support.save()
                unlink_support_status()
            elif not support.pk:
                unlink_support_status()
                support.save()
            else:
                support.save()
            messages.success(request, success_message)
    return redirect("manage")


@management_access
def repos(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Provide report about Git status of all repos."""
    return render(
        request,
        "manage/repos.html",
        {
            "components": Component.objects.order_project(),
            "menu_items": MENU,
            "menu_page": "repos",
        },
    )


@management_permission_required("management.configure")
def backups(request: AuthenticatedHttpRequest) -> HttpResponse:
    if request.method == "POST":
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(request, "site-backup", request.path)
        return submit_site_backup(
            request, Submission(request.POST, request.GET), render_result=True
        )
    return render_backups(request, BackupForm())


def render_backups(request: AuthenticatedHttpRequest, form: BackupForm) -> HttpResponse:
    context = {
        "services": BackupService.objects.all(),
        "menu_items": MENU,
        "menu_page": "backups",
        "form": form,
        "activate_form": ActivateForm(),
    }
    return render(request, "manage/backups.html", context)


@sensitive_operation("site-backup")
def submit_site_backup(
    request: AuthenticatedHttpRequest,
    submission: Submission,
    *,
    render_result: bool = False,
) -> HttpResponse:
    check_management_access(request, "management.configure")
    data = submission.data
    if "repository" in data:
        form = BackupForm(data)
        if form.is_valid():
            form.save()
        elif render_result:
            return render_backups(request, form)
        else:
            show_form_errors(request, form)
    else:
        selection = BackupSelectionForm(data)
        if selection.is_valid():
            service = cast("BackupService", selection.cleaned_data["service"])
            if "remove" in data:
                service.delete()
            elif "toggle" in data:
                BackupService.objects.filter(pk=service.pk).update(
                    enabled=~F("enabled")
                )
            elif "trigger" in data:
                backup.delay([service.pk])
                messages.success(request, gettext("Backup process triggered"))
        else:
            show_form_errors(request, selection)
            if render_result:
                return render_backups(request, BackupForm())
    return redirect("manage-backups")


@management_permission_required("management.configure")
@require_GET
@never_cache
@require_sensitive_verification
def backup_credentials(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    return render(
        request,
        "manage/backup-credentials.html",
        {
            "service": get_object_or_404(BackupService, pk=pk),
            "menu_items": MENU,
            "menu_page": "backups",
        },
    )


def get_memory_migration_status() -> dict[str, Any]:
    # TODO(2028.1): Remove this migration status helper once Weblate no longer
    # supports direct upgrades from 2026 releases.
    """Return translation memory background migration status."""
    state = MemoryScopeMigrationState.objects.filter(
        name="memory-scope-backfill"
    ).first()
    compaction_state = MemoryScopeMigrationState.objects.filter(
        name=MEMORY_SCOPE_COMPACTION_STATE
    ).first()
    max_memory_id = Memory.objects.aggregate(max_id=Max("id"))["max_id"] or 0
    last_memory_id = state.last_memory_id if state is not None else 0
    compaction_last_memory_id = (
        compaction_state.last_memory_id if compaction_state is not None else 0
    )
    needs_backfill = state is not None and not state.completed
    if state is None and max_memory_id:
        needs_backfill = (
            Memory.objects.alias(memory_has_scope=Memory.objects.get_has_scope_exists())
            .filter(memory_has_scope=False)
            .exists()
        )
    backfill_completed = max_memory_id == 0 or not needs_backfill

    if backfill_completed:
        backfill_percent = 100
        processed = max_memory_id
    else:
        processed = last_memory_id
        backfill_percent = (
            min(round(processed * 100 / max_memory_id), 100) if max_memory_id else 0
        )

    compaction_completed = (
        backfill_completed
        and compaction_state is not None
        and compaction_state.completed
    )
    compaction_active = (
        backfill_completed and max_memory_id > 0 and not compaction_completed
    )
    compaction_percent = (
        min(round(compaction_last_memory_id * 100 / max_memory_id), 100)
        if max_memory_id and compaction_active
        else 100
        if compaction_completed or not max_memory_id
        else 0
    )
    return {
        "backfill_completed": backfill_completed,
        "backfill_percent": backfill_percent,
        "completed": backfill_completed and not compaction_active,
        "compaction_active": compaction_active,
        "compaction_completed": compaction_completed,
        "compaction_last_memory_id": compaction_last_memory_id,
        "compaction_max_memory_id": max_memory_id,
        "compaction_percent": compaction_percent,
        "last_memory_id": last_memory_id,
        "processed": processed,
        "state": state,
        "total": max_memory_id,
        "updated": (
            compaction_state.updated
            if backfill_completed and compaction_state is not None
            else state.updated
            if state is not None
            else None
        ),
    }


def handle_dismiss(request: AuthenticatedHttpRequest) -> HttpResponse:
    try:
        error = ConfigurationError.objects.get(pk=int(request.POST["pk"]))
    except (ValueError, KeyError, ConfigurationError.DoesNotExist):
        messages.error(request, gettext("Could not dismiss the configuration error!"))
    else:
        if "ignore" in request.POST:
            error.ignored = True
            error.save(update_fields=["ignored"])
        else:
            error.delete()
    return redirect("manage-performance")


@management_access
def performance(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show performance tuning tips."""
    if request.method == "POST":
        if not request.user.has_perm("management.configure"):
            raise PermissionDenied
        return handle_dismiss(request)
    with filesystem_latency_snapshot() as filesystem_latencies:
        all_checks = run_checks(include_deployment_checks=True)
    if settings.BACKGROUND_ADMIN_CHECKS and claim_configuration_health_check():
        perform_configuration_health_check(all_checks)
    checks = sorted(
        (check for check in all_checks if not check.is_silenced()),
        key=lambda check: (check.id, check.msg),
    )

    try:
        disk_usage_bytes = disk_usage(settings.DATA_DIR)
    except OSError:
        disk_usage_bytes = None

    if disk_usage_bytes is None:
        disk_usage_percent = 0
    else:
        disk_usage_percent = round(disk_usage_bytes.used * 100 / disk_usage_bytes.total)

    database_size = get_database_size()
    database_disk_usage = get_database_disk_usage()

    context = {
        "checks": checks,
        "errors": ConfigurationError.objects.filter(ignored=False),
        "queues": sorted(get_queue_stats().items()),
        "menu_items": MENU,
        "menu_page": "performance",
        "web_encoding": get_encoding_list(),
        "celery_encoding": cache.get("celery_encoding"),
        "celery_latency": cache.get("celery_latency"),
        "database_latency": measure_database_latency(),
        "cache_latency": measure_cache_latency(),
        "data_dir_latency": filesystem_latencies.get("DATA_DIR"),
        "cache_dir_latency": filesystem_latencies.get("CACHE_DIR"),
        "disk_usage": disk_usage_bytes,
        "disk_usage_percent": disk_usage_percent,
        "database_size": database_size,
        "database_disk_usage": database_disk_usage,
        "memory_migration_status": get_memory_migration_status(),
        "bot_protection_enabled": option("ENABLED", False),
        "bot_protection_stats": verification_stats()
        if option("ENABLED", False)
        else None,
    }

    return render(request, "manage/performance.html", context)


def get_key_type(data: QueryDict) -> KeyType:
    value = data.get("type", "rsa")
    if value not in get_args(KeyType):
        raise Http404
    return cast("KeyType", value)


@management_permission_required("management.configure")
@require_GET
@never_cache
def ssh_key(request: AuthenticatedHttpRequest) -> HttpResponse:
    key_type = get_key_type(request.GET)
    if not has_recent_sensitive_verification(request):
        return sensitive_verification_redirect(
            request, reverse("manage-ssh-key", query={"type": key_type})
        )
    filename, data = get_key_data_raw(key_type=key_type, kind="private")
    if data is None:
        raise Http404

    response = HttpResponse(data, content_type="text/plain")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True, filename=filename
    )
    response["Content-Length"] = len(data)
    return response


@management_permission_required("management.configure")
def ssh(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show information and manipulate with SSH key."""
    if request.method == "POST" and request.POST.get("action") in {
        "generate",
        "add-host",
        "remove-host",
    }:
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(request, "site-ssh", request.path)
        return submit_site_ssh(
            request, Submission(request.POST, request.GET), render_result=True
        )
    return render_ssh(request, SSHAddForm())


def render_ssh(request: AuthenticatedHttpRequest, form: SSHAddForm) -> HttpResponse:
    can_generate = can_generate_key()
    keys = get_all_key_data()
    return render(
        request,
        "manage/ssh.html",
        {
            "public_ssh_keys": keys,
            "can_generate": can_generate,
            "missing_ssh_keys": [
                keydata for keydata in keys.values() if keydata["key"] is None
            ],
            "host_keys": get_host_key_entries(),
            "menu_items": MENU,
            "menu_page": "ssh",
            "add_form": form,
        },
    )


@sensitive_operation("site-ssh")
def submit_site_ssh(
    request: AuthenticatedHttpRequest,
    submission: Submission,
    *,
    render_result: bool = False,
) -> HttpResponse:
    check_management_access(request, "management.configure")
    data = submission.data
    action = data.get("action")
    if action == "generate" and can_generate_key():
        generate_ssh_key(request, key_type=get_key_type(data))
        return redirect("manage-ssh")
    form = SSHAddForm()
    if action == "add-host":
        form = SSHAddForm(data)
        if form.is_valid():
            add_host_key(
                request,
                form.cleaned_data["host"],
                form.cleaned_data["port"],
                accept_fingerprint=form.cleaned_data["fingerprint"],
                restrict_private=True,
            )
        elif not render_result:
            show_form_errors(request, form)
    elif action == "remove-host":
        remove_host_key(request, data.get("host_key", ""))
    if render_result:
        return render_ssh(request, form)
    return redirect("manage-ssh")


@management_access
def alerts(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show component alerts."""
    context = {
        "alerts": Alert.objects.filter(severity__gte=AlertSeverity.ERROR)
        .order()
        .select_related("component", "component__project"),
        "no_components": Project.objects.filter(component__isnull=True),
        "menu_items": MENU,
        "menu_page": "alerts",
    }

    if "weblate.billing" in settings.INSTALLED_APPS:
        context["cleanup_warnings"] = Project.objects.filter(
            workspace__billing__libre_cleanup_warned_at__isnull=False
        ).order()

    return render(request, "manage/alerts.html", context)


@method_decorator(management_access, name="dispatch")
class AdminUserList(UserList):
    template_name = "manage/users.html"
    form_class = AdminUserSearchForm
    initial_query = "is:active"

    def get_base_queryset(self) -> QuerySet[User]:
        return User.objects.all()

    @staticmethod
    def get_invite_form(data=None) -> AdminInviteUserForm:
        return AdminInviteUserForm(data, auto_id="id_admin_invite_%s")

    @staticmethod
    def get_bulk_invite_form(data=None) -> AdminBulkInviteForm:
        return AdminBulkInviteForm(data, auto_id="id_admin_bulk_invite_%s")

    def dispatch(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        if request.method == "POST":
            if not request.user.has_perm("user.edit"):
                raise PermissionDenied
        elif not (
            request.user.has_perm("user.view") or request.user.has_perm("user.edit")
        ):
            raise PermissionDenied
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(
                request, "invite-site-users", request.get_full_path()
            )
        return super().dispatch(request, *args, **kwargs)

    def post(self, request: AuthenticatedHttpRequest, **kwargs) -> HttpResponse:
        return self.submit(request, Submission(request.POST, request.GET))

    def submit(self, request: AuthenticatedHttpRequest, submission: Submission):
        check_management_access(request, "user.edit")
        if "emails" in submission.data:
            bulk_invite_form = self.get_bulk_invite_form(submission.data)
            if bulk_invite_form.is_valid():
                bulk_invite_form.save(request)
                return redirect("manage-users")
            show_form_errors(request, bulk_invite_form)
        elif "email" in submission.data:
            invite_form = self.get_invite_form(submission.data)
            if invite_form.is_valid():
                invite_form.save(request)
                return redirect("manage-users")
            show_form_errors(request, invite_form)
        return super().get(request)

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        result = super().get_context_data(**kwargs)
        can_edit_users = self.request.user.has_perm("user.edit")

        posted_invite = self.request.method == "POST" and "email" in self.request.POST
        if can_edit_users and posted_invite:
            invite_form = self.get_invite_form(self.request.POST)
            invite_form.is_valid()
        elif can_edit_users:
            invite_form = self.get_invite_form()
        else:
            invite_form = None

        posted_bulk_invite = (
            self.request.method == "POST" and "emails" in self.request.POST
        )
        if can_edit_users and posted_bulk_invite:
            bulk_invite_form = self.get_bulk_invite_form(self.request.POST)
            bulk_invite_form.is_valid()
        elif can_edit_users:
            bulk_invite_form = self.get_bulk_invite_form()
        else:
            bulk_invite_form = None

        result["menu_items"] = MENU
        result["menu_page"] = "users"
        result["security_report_available"] = can_edit_users and (
            SecurityFinding.objects.exists()
            or SecurityScan.objects.filter(operation="validate", total__gt=0)
            .exclude(state="configuring")
            .exists()
        )
        result["security_findings_open"] = (
            SecurityFinding.objects.filter(status="open").count()
            if can_edit_users
            else 0
        )
        result["can_edit_users"] = can_edit_users
        result["invite_form"] = invite_form
        result["bulk_invite_form"] = bulk_invite_form
        result["search_form"] = self.form
        result["invitations"] = Invitation.objects.select_related(
            "user",
            "group",
            "group__defining_project",
            "group__defining_workspace",
        )
        return result


def check_site_token_view_access(request: AuthenticatedHttpRequest) -> None:
    """Require site-wide tokens to be available and user.view or user.edit."""
    if settings.OFFER_HOSTING:
        raise Http404
    if not (request.user.has_perm("user.view") or request.user.has_perm("user.edit")):
        raise PermissionDenied


def site_token_verification_redirect(
    request: AuthenticatedHttpRequest, operation: str
) -> HttpResponseRedirect | None:
    if has_recent_sensitive_verification(request):
        return None
    return stage_sensitive_submission(request, operation, reverse("manage-api-tokens"))


def get_site_token_memberships_prefetch(groups):
    return Prefetch(
        "team_memberships",
        queryset=TeamMembership.objects.filter(group__in=groups)
        .select_related("group")
        .prefetch_related(prefetch_membership_limit_languages())
        .order_by("group__name"),
        to_attr="site_group_memberships",
    )


def setup_site_token_membership_badges(user) -> None:
    for membership in user.site_group_memberships:
        membership.limit_language_codes = format_membership_limit_language_codes(
            membership
        )


def setup_site_token_group_edit_form(
    user, groups, limit_language_choices
) -> SiteTokenGroupForm:
    initial = {"user": user.username, "groups": user.site_groups}
    setup_site_token_membership_badges(user)
    for membership in user.site_group_memberships:
        initial[SiteTokenGroupForm.get_limit_languages_field(membership.group)] = (
            membership.limit_languages.all()
        )
    return SiteTokenGroupForm(
        initial=initial,
        auto_id=f"id_site_token_{user.id}_%s",
        group_queryset=groups,
        limit_language_choices=limit_language_choices,
    )


@management_access
def api_tokens(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Manage site-wide API tokens."""
    check_site_token_view_access(request)
    can_edit_users = request.user.has_perm("user.edit")
    groups = sitewide_teams_queryset()
    site_tokens = list(
        get_site_api_tokens()
        .order()  # type: ignore[attr-defined]
        .prefetch_related(get_site_token_memberships_prefetch(groups))
    )
    for token_user in site_tokens:
        setup_site_token_membership_badges(token_user)

    create_form = (
        SiteTokenCreateForm(auto_id="id_site_token_%s") if can_edit_users else None
    )

    return render(
        request,
        "manage/api_tokens.html",
        {
            "menu_items": MENU,
            "menu_page": "api-tokens",
            "site_tokens": site_tokens,
            "can_edit_users": can_edit_users,
            "create_site_token_form": create_form,
        },
    )


@require_POST
@management_permission_required("user.edit")
def create_site_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Create a site-wide API token."""
    check_site_token_view_access(request)
    if redirect_ := site_token_verification_redirect(request, "create-site-token"):
        return redirect_
    return submit_site_token(request, Submission(request.POST, request.GET))


@sensitive_operation("create-site-token")
@transaction.atomic
def submit_site_token(
    request: AuthenticatedHttpRequest, submission: Submission
) -> HttpResponse:
    check_management_access(request, "user.edit")
    check_site_token_view_access(request)
    form = SiteTokenCreateForm(submission.data)
    if form.is_valid():
        token = form.save(acting_user=request.user, request=request)
        messages.info(
            request,
            render_to_string(
                "trans/projecttoken-created.html", {"token": token.auth_token.key}
            ),
        )
    else:
        show_form_errors(request, form)
    return redirect("manage-api-tokens")


@require_POST
@management_permission_required("user.edit")
def delete_site_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Revoke a site-wide API token by deleting its bot user."""
    check_site_token_view_access(request)
    if redirect_ := site_token_verification_redirect(request, "delete-site-token"):
        return redirect_
    return submit_site_token_removal(request, Submission(request.POST, request.GET))


@sensitive_operation("delete-site-token")
def submit_site_token_removal(
    request: AuthenticatedHttpRequest, submission: Submission
) -> HttpResponse:
    check_management_access(request, "user.edit")
    check_site_token_view_access(request)
    form = SiteTokenManageForm(submission.data)
    if form.is_valid():
        user = form.cleaned_data["user"]
        # Revoke the key before remove_user commits pending edits. A commit or
        # lock failure must not roll this back with the account cleanup.
        delete_api_tokens(user)
        try:
            with transaction.atomic():
                remove_user(
                    user,
                    request,
                    activity="token-removed",
                    method="site",
                    username=request.user.username,
                )
        except Exception:
            report_error("Could not remove site-wide API token")
            messages.error(
                request,
                gettext(
                    "The API token was revoked, but the account could not be removed. "
                    "Please try again."
                ),
            )
        else:
            messages.success(request, gettext("Site-wide API token has been removed."))
    else:
        show_form_errors(request, form)
    return redirect("manage-api-tokens")


@require_POST
@management_permission_required("user.edit")
def set_site_token_groups(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Change team membership for a site-wide API token."""
    check_site_token_view_access(request)
    if redirect_ := site_token_verification_redirect(request, "set-site-token-groups"):
        return redirect_
    return submit_site_token_groups(request, Submission(request.POST, request.GET))


@sensitive_operation("set-site-token-groups")
@transaction.atomic
def submit_site_token_groups(
    request: AuthenticatedHttpRequest, submission: Submission
) -> HttpResponse:
    check_management_access(request, "user.edit")
    check_site_token_view_access(request)
    form = SiteTokenGroupForm(submission.data)
    if form.is_valid():
        apply_site_token_groups(request, form.cleaned_data["user"], form)
    else:
        show_form_errors(request, form)
    return redirect("manage-api-tokens")


@management_access
def site_token_groups(request: AuthenticatedHttpRequest, user_id: int) -> HttpResponse:
    """Render team assignment form for a site-wide API token."""
    check_site_token_view_access(request)
    if not request.user.has_perm("user.edit"):
        raise PermissionDenied

    groups = sitewide_teams_queryset().prefetch_related("languages")
    user = get_object_or_404(
        get_site_api_tokens()
        .filter(pk=user_id)
        .prefetch_related(
            Prefetch(
                "groups",
                queryset=groups,
                to_attr="site_groups",
            ),
            get_site_token_memberships_prefetch(groups),
        )
    )
    group_edit_form = setup_site_token_group_edit_form(
        user, groups, get_language_code_choices(Language.objects.order())
    )
    return render(
        request,
        "trans/project-access-team-form.html",
        {"form": group_edit_form},
    )


@management_permission_required("user.edit")
def users_check(request: AuthenticatedHttpRequest) -> HttpResponse:
    data: QueryDict = request.GET
    # Legacy links for care.weblate.org integration
    if "email" in data and "q" not in data:
        data = data.copy()
        data.setlist("q", data.getlist("email"))
    form = AdminUserSearchForm(data)

    user_list = None
    if form.is_valid():
        query = form.cleaned_data.get("q", "")
        parser = cast(
            "Literal['user', 'superuser']", getattr(form.fields["q"], "parser", "user")
        )
        user_list = User.objects.search(query, parser=parser, user=request.user)[:2]
        if user_list.count() != 1:
            return redirect_param("manage-users", f"?q={quote(form.cleaned_data['q'])}")
        return redirect(user_list[0])
    return redirect("manage-users")


@management_permission_required("management.configure")
def appearance(request: AuthenticatedHttpRequest) -> HttpResponse:
    current = Setting.objects.get_settings_dict(SettingCategory.UI)
    form = AppearanceForm(initial=current)

    if request.method == "POST":
        if "reset" in request.POST:
            Setting.objects.filter(category=SettingCategory.UI).delete()
            CustomCSSView.drop_cache()
            return redirect("manage-appearance")
        form = AppearanceForm(request.POST)
        if form.is_valid():
            for name, value in form.cleaned_data.items():
                if name not in current:
                    # New setting previously not set
                    Setting.objects.create(
                        category=SettingCategory.UI, name=name, value=value
                    )
                else:
                    if value != current[name]:
                        # Update setting
                        Setting.objects.filter(
                            category=SettingCategory.UI, name=name
                        ).update(value=value)
                    current.pop(name)
            # Drop stale settings
            if current:
                Setting.objects.filter(
                    category=SettingCategory.UI, name__in=current.keys()
                ).delete()

            # Flush cache
            CustomCSSView.drop_cache()
            return redirect("manage-appearance")

    return render(
        request,
        "manage/appearance.html",
        {
            "menu_items": MENU,
            "menu_page": "appearance",
            "form": form,
        },
    )


@management_permission_required("billing.manage")
def billing(request: AuthenticatedHttpRequest) -> HttpResponse:
    # ruff: ignore[import-outside-top-level]
    from weblate.billing.models import Billing

    trial = []
    pending = []
    removal = []
    free = []
    paid = []
    terminated = []

    # We will list all billings anyway, so fetch  them at once
    billings = Billing.objects.prefetch().order_by("expiry", "removal", "id")
    projects = []

    for current in billings:
        if current.removal:
            removal.append(current)
        if current.state == Billing.STATE_TRIAL:
            if (
                current.plan
                and current.plan.price == 0
                and current.libre_request_pending
            ):
                pending.append(current)
            trial.append(current)
        elif current.state == Billing.STATE_TERMINATED:
            terminated.append(current)
        elif current.plan.price:
            paid.append(current)
        else:
            free.append(current)
        projects.extend(current.ordered_projects)
    prefetch_stats(projects)

    return render(
        request,
        "manage/billing.html",
        {
            "menu_items": MENU,
            "menu_page": "billing",
            "trial": trial,
            "removal": removal,
            "free": free,
            "paid": paid,
            "terminated": terminated,
            "pending": pending,
        },
    )


@sensitive_operation("invite-site-users")
def submit_site_invitations(request: AuthenticatedHttpRequest, submission: Submission):
    view = AdminUserList()
    view.setup(request)
    return view.submit(request, submission)


@method_decorator(management_access, name="dispatch")
class TeamListView(FormMixin, ListView):
    request: AuthenticatedHttpRequest

    template_name = "manage/teams.html"
    paginate_by = 50
    model = Group
    form_class = SitewideTeamForm

    def dispatch(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        if request.method == "POST":
            if not request.user.has_perm("group.edit"):
                raise PermissionDenied
        elif not (
            request.user.has_perm("group.view") or request.user.has_perm("group.edit")
        ):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self) -> QuerySet[Group]:
        return (
            cast("GroupQuerySet", super().get_queryset())
            .prefetch_related("languages", "projects", "components")
            .filter(defining_project=None, defining_workspace=None)
            .annotate(Count("user"), Count("autogroup"))
            .order()
        )

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        result = super().get_context_data(**kwargs)
        result["menu_items"] = MENU
        result["menu_page"] = "teams"
        result["can_edit_teams"] = self.request.user.has_perm("group.edit")
        return result

    def get_success_url(self) -> str:
        return reverse("manage-teams")

    def post(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> HttpResponse:
        if not has_recent_sensitive_verification(request):
            return stage_sensitive_submission(request, "create-site-team", request.path)
        return self.submit(Submission(request.POST, request.GET))

    def submit(self, submission: Submission) -> HttpResponse:
        check_management_access(self.request, "group.edit")
        kwargs = self.get_form_kwargs()
        kwargs.update(data=submission.data, files=submission.files)
        form = self.get_form_class()(**kwargs)
        if form.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form: SitewideTeamForm) -> HttpResponse:
        with audit_team_changes(form.instance, self.request.user, self.request):
            form.save()
        return super().form_valid(form)


@sensitive_operation("create-site-team")
def submit_site_team(request: AuthenticatedHttpRequest, submission: Submission):
    view = TeamListView()
    view.setup(request)
    return view.submit(submission)


@method_decorator(management_access, name="dispatch")
class WorkspaceListView(WorkspaceListBase):
    template_name = "manage/workspaces.html"

    def include_billing(self) -> bool:
        return "weblate.billing" in settings.INSTALLED_APPS

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        result = super().get_context_data(**kwargs)
        result["menu_items"] = MENU
        result["menu_page"] = "workspaces"
        return result


class WorkspaceCreateView(CreateView):
    template_name = "manage/workspace_form.html"
    model = Workspace
    form_class = WorkspaceCreateForm
    request: AuthenticatedHttpRequest
    object: Workspace

    def dispatch(self, request: AuthenticatedHttpRequest, *args, **kwargs):  # type: ignore[override]
        if "weblate.billing" in settings.INSTALLED_APPS:
            raise Http404
        if not request.user.has_perm("workspace.add"):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    @transaction.atomic
    def form_valid(self, form: ModelForm[Workspace]) -> HttpResponse:
        self.object = form.save(commit=False)
        self.object.save()
        self.object.add_owner(self.request.user, self.request)
        self.request.user.clear_permissions_cache()
        Change.objects.create(
            action=ActionEvents.CREATE_WORKSPACE,
            workspace=self.object,
            user=self.request.user,
            author=self.request.user,
        )
        messages.success(self.request, gettext("Workspace created."))
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        result = super().get_context_data(**kwargs)
        result["user_can_manage"] = self.request.user.has_perm("management.use")
        if result["user_can_manage"]:
            result["menu_items"] = MENU
            result["menu_page"] = "workspaces"
        return result

    def get_success_url(self) -> str:
        return self.object.get_absolute_url()
