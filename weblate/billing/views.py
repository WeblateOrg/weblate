# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import re
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch, prefetch_related_objects
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from weblate.accounts.utils import (
    has_recent_sensitive_verification,
    sensitive_verification_redirect,
)
from weblate.accounts.views import mail_admins_contact
from weblate.auth.models import TeamMembership
from weblate.trans.backups import PROJECTBACKUP_PREFIX
from weblate.trans.models import Project
from weblate.trans.models.project import prefetch_project_flags
from weblate.utils import messages
from weblate.utils.data import data_path
from weblate.utils.errors import report_error
from weblate.utils.responses import IncrementalFileResponse
from weblate.utils.views import get_paginator, show_form_errors

from . import policy
from .defines import REMOVAL_EXTENSION_DAYS, TRIAL_DAYS
from .forms import (
    BillingMergeConfirmForm,
    BillingMergeForm,
    BillingPlanChangeForm,
    HostingForm,
)
from .models import (
    Billing,
    BillingEvent,
    Invoice,
    Plan,
    get_plan_change_log_details,
)

if TYPE_CHECKING:
    from django.http import HttpResponse, HttpResponseBase

    from weblate.auth.models import AuthenticatedHttpRequest, User

    from .models import BillingLog

HOSTING_TEMPLATE = """
%(name)s <%(email)s> wants to host %(project)s

Project:    %(project)s
Website:    %(url)s

Message:

%(message)s

Please review at https://hosted.weblate.org%(billing_url)s
"""


def merge_workspace_access(billing: Billing, other: Billing) -> None:
    target_groups = other.workspace.setup_groups()
    billing.workspace.setup_groups()
    for source_group in billing.workspace.defined_groups.prefetch_related("roles"):
        target_group = target_groups.get(source_group.name)
        if target_group is None:
            target_group, _created = other.workspace.defined_groups.get_or_create(
                name=source_group.name,
                defaults={
                    "internal": source_group.internal,
                    "project_selection": source_group.project_selection,
                    "language_selection": source_group.language_selection,
                    "enforced_2fa": source_group.enforced_2fa,
                },
            )
            target_groups[source_group.name] = target_group
        if not target_group.roles.exists():
            target_group.roles.set(source_group.roles.all())
        existing_user_ids = set(
            target_group.memberships.values_list("user_id", flat=True)
        )
        for membership in (
            source_group.memberships.select_related("user")
            .prefetch_related("limit_languages")
            .exclude(user_id__in=existing_user_ids)
        ):
            target_membership = TeamMembership.objects.create(
                user=membership.user, group=target_group
            )
            target_membership.limit_languages.set(membership.limit_languages.all())


@login_required
def download_invoice(
    request: AuthenticatedHttpRequest, pk: int
) -> IncrementalFileResponse:
    """Download invoice PDF."""
    invoice = get_object_or_404(Invoice, pk=pk)

    filename = invoice.full_filename

    if not filename:
        msg = "No reference!"
        raise Http404(msg)

    if not request.user.has_perm("meta:billing.view", invoice.billing):
        raise PermissionDenied

    if not invoice.filename_valid or not invoice.filename_exists:
        msg = f"File {invoice.filename} does not exist!"
        raise Http404(msg)

    return IncrementalFileResponse(
        open(filename, "rb"),
        as_attachment=True,
        filename=invoice.filename or "",
        content_type="application/pdf",
    )


BACKUP_RE = re.compile(r"^[0-9]+/[0-9]+.zip$")


@login_required
@never_cache
def restore_backup(request: AuthenticatedHttpRequest) -> HttpResponseBase:
    if not request.user.is_superuser:
        raise PermissionDenied
    path = request.GET.get("path")
    if not path or not BACKUP_RE.match(path):
        msg = "Invalid backup path!"
        raise Http404(msg)
    if not has_recent_sensitive_verification(request):
        return sensitive_verification_redirect(
            request, reverse("restore_backup", query={"path": path})
        )
    backup_path = data_path(PROJECTBACKUP_PREFIX) / path
    if not backup_path.exists():
        msg = "File not found!"
        raise Http404(msg)
    return IncrementalFileResponse(
        backup_path.open("rb"),
        as_attachment=True,
        filename=backup_path.name,
        content_type="application/zip",
    )


@transaction.atomic
def handle_termination(request: AuthenticatedHttpRequest, billing: Billing) -> None:
    billing = Billing.objects.select_for_update().get(pk=billing.pk)
    if not billing.can_terminate:
        messages.error(
            request,
            gettext("To terminate billing you have to remove all projects first."),
        )
        return
    billing.state = Billing.STATE_TERMINATED
    billing.expiry = None
    billing.removal = None
    billing.save(termination_user=request.user)
    billing.billinglog_set.create(event=BillingEvent.TERMINATED, user=request.user)


@transaction.atomic
def record_libre_delivery_failure(log: BillingLog) -> None:
    billing = Billing.objects.select_for_update().filter(pk=log.billing_id).first()
    if billing is None:
        return
    requests = billing.billinglog_set.filter(event=BillingEvent.LIBRE_REQUEST)
    if not requests.filter(pk=log.pk).update(
        details={**log.details, "delivery_failed": True}
    ):
        return
    # Approval or a new submission can race with the external delivery.
    if billing.libre_request_pending and not requests.filter(pk__gt=log.pk).exists():
        billing.libre_request_pending = False
        billing.save(update_fields=["libre_request_pending"], skip_limits=True)


def deliver_libre_request(
    request: AuthenticatedHttpRequest, log: BillingLog, project: Project, message: str
) -> None:
    delivered = False
    try:
        delivered = mail_admins_contact(
            request,
            subject=log.summary,
            message=HOSTING_TEMPLATE,
            context={
                "billing": log.billing,
                "name": request.user.full_name,
                "email": request.user.email,
                "project": project,
                "url": project.web,
                "message": message,
                "billing_url": log.billing.get_absolute_url(),
            },
            name=request.user.get_visible_name(),
            email=request.user.email,
            to=settings.ADMINS_HOSTING,
        )
    except OSError:
        report_error("Could not deliver Libre hosting request")
        messages.error(request, gettext("Could not send message to administrator."))
    finally:
        if not delivered:
            record_libre_delivery_failure(log)


def handle_post(request: AuthenticatedHttpRequest, billing: Billing) -> None:
    if "extend" in request.POST and request.user.has_perm("billing.manage"):
        now = timezone.now()
        if billing.is_trial:
            billing.state = Billing.STATE_TRIAL
            if billing.expiry and billing.expiry > now:
                billing.expiry += timedelta(days=TRIAL_DAYS)
            else:
                billing.expiry = now + timedelta(days=TRIAL_DAYS)
            billing.removal = None
            billing.save(update_fields=["expiry", "removal", "state"])
        elif billing.removal:
            billing.removal = now + timedelta(days=REMOVAL_EXTENSION_DAYS)
            billing.save(update_fields=["removal"])
        billing.billinglog_set.create(
            event=BillingEvent.EXTENDED_TRIAL, user=request.user
        )
    elif "change_plan" in request.POST:
        if not request.user.has_perm("billing.manage"):
            raise PermissionDenied
        old_plan = billing.plan
        form = BillingPlanChangeForm(request.POST)
        if not form.is_valid():
            show_form_errors(request, form)
            return
        new_plan = form.cleaned_data["plan"]
        billing.plan = new_plan
        update_fields = ["plan"]
        if form.cleaned_data["trial"]:
            billing.state = Billing.STATE_TRIAL
            billing.expiry = timezone.now() + timedelta(days=TRIAL_DAYS)
            billing.removal = None
            update_fields.extend(("state", "expiry", "removal"))
        billing.save(update_fields=update_fields)
        billing.billinglog_set.create(
            event=BillingEvent.PLAN_CHANGED,
            summary=f"Changed to {new_plan}",
            details=get_plan_change_log_details(old_plan, new_plan),
            user=request.user,
        )
    elif "recurring" in request.POST:
        if "recurring" in billing.payment:
            del billing.payment["recurring"]
        billing.clear_inactive_recurring_status(save=False, log=False)
        billing.save(
            update_fields=[
                "payment",
                *Billing.INACTIVE_RECURRING_FIELDS,
            ]
        )
        billing.billinglog_set.create(
            event=BillingEvent.DISABLED_RECURRING, user=request.user
        )
    elif "terminate" in request.POST:
        handle_termination(request, billing)
    elif billing.valid_libre:
        if "approve" in request.POST and request.user.has_perm("billing.manage"):
            billing.state = Billing.STATE_ACTIVE
            billing.plan = Plan.objects.get(slug="libre")
            billing.removal = None
            billing.save(update_fields=["state", "plan", "removal"])
            billing.billinglog_set.create(
                event=BillingEvent.LIBRE_APPROVED, user=request.user
            )
        elif (
            "request" in request.POST
            and billing.is_libre_trial
            and not billing.libre_request_pending
        ):
            form = HostingForm(request.POST)
            if form.is_valid():
                project = billing.get_projects_queryset().get()
                subject = f"Hosting request for {project}"
                billing.libre_request_pending = True
                billing.save(update_fields=["libre_request_pending"])
                log = billing.billinglog_set.create(
                    event=BillingEvent.LIBRE_REQUEST, summary=subject, user=request.user
                )
                transaction.on_commit(
                    partial(
                        deliver_libre_request,
                        request,
                        log,
                        project,
                        form.cleaned_data["message"],
                    )
                )
            else:
                show_form_errors(request, form)


@login_required
def overview(request: AuthenticatedHttpRequest) -> HttpResponse:
    billings = (
        Billing.objects.for_user(request.user)
        .prefetch()
        .prefetch_related("invoice_set")
    )
    if not request.user.has_perm("billing.manage") and len(billings) == 1:
        return redirect(billings[0])
    return render(
        request,
        "billing/overview.html",
        {
            "billings": billings,
            "policy_billing_list": policy.configured()
            and bool(billings)
            and not any(policy.allows_local(bill) for bill in billings),
            "active_billing_count": billings.filter(
                state__in=(Billing.STATE_ACTIVE, Billing.STATE_TRIAL)
            ).count(),
        },
    )


@transaction.atomic
def merge_billings(billing: Billing, other: Billing, user: User) -> None:
    locked_billings = {
        item.pk: item
        for item in Billing.objects.filter(pk__in=(billing.pk, other.pk))
        .order_by("pk")
        .select_related("plan", "workspace")
        .select_for_update(of=("self",))
    }
    billing = locked_billings[billing.pk]
    other = locked_billings[other.pk]
    if Billing.PaymentMode.EXTERNAL in {billing.payment_mode, other.payment_mode}:
        msg = gettext("Externally managed billings cannot be merged.")
        raise ValidationError(msg)
    if not policy.allows_local(billing) or not policy.allows_local(other):
        msg = gettext("Cannot merge such a billing.")
        raise ValidationError(msg)

    source_details = {"id": billing.pk, "name": str(billing)}
    target_details = {"id": other.pk, "name": str(other)}
    moved_projects = billing.get_projects_queryset()
    for project in moved_projects:
        other.validate_project_workspace_change(project)
    if "recurring" in billing.payment:
        other.payment["recurring"] = billing.payment["recurring"]
    if "all" in billing.payment:
        other.payment.setdefault("all", []).extend(billing.payment["all"])
    other.save()
    projects_moved = moved_projects.update(workspace=other.workspace)
    if projects_moved:
        billing.reset_libre_cleanup(user=user)
        other.reset_libre_cleanup(user=user)
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.tasks import update_workspace_stats

        update_workspace_stats.delay_on_commit(
            [str(billing.workspace_id), str(other.workspace_id)]
        )
    other.update_workspace_name()
    merge_workspace_access(billing, other)
    billing.invoice_set.update(billing=other)
    billing.billinglog_set.update(billing=other)
    billing.payment = {}
    billing.save()
    billing.check_limits()
    other.check_limits()
    other.billinglog_set.create(
        event=BillingEvent.MERGED,
        summary=f"Merged billing {billing.pk} into {other.pk}",
        details={"source_billing": source_details, "target_billing": target_details},
        user=user,
    )


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def merge(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    if not request.user.has_perm("billing.manage"):
        raise PermissionDenied

    billing = get_object_or_404(Billing, pk=pk)

    if request.method != "POST":
        merge_form = BillingMergeForm(request.GET)
        if (
            not merge_form.is_valid()
            or merge_form.cleaned_data["other"].pk == billing.pk
            or not policy.allows_local(billing)
            or not policy.allows_local(merge_form.cleaned_data["other"])
        ):
            messages.error(request, gettext("Cannot merge such a billing."))
            return redirect(billing)

        confirm_form = BillingMergeConfirmForm(initial=merge_form.cleaned_data)
        return render(
            request,
            "billing/merge.html",
            {
                "billing": billing,
                "other": merge_form.cleaned_data["other"],
                "merge_form": confirm_form,
            },
        )

    confirm_form = BillingMergeConfirmForm(request.POST)
    if (
        not confirm_form.is_valid()
        or confirm_form.cleaned_data["other"].pk == billing.pk
    ):
        messages.error(request, gettext("Cannot merge such a billing."))
        return redirect(billing)

    other = confirm_form.cleaned_data["other"]
    try:
        merge_billings(billing, other, request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
        return redirect(billing)

    return redirect(confirm_form.cleaned_data["other"])


@login_required
@require_http_methods(["GET"])
def logs(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    billing = get_object_or_404(
        Billing.objects.select_related("plan", "workspace"), pk=pk
    )
    if not request.user.is_superuser or not request.user.has_perm(
        "meta:billing.view", billing
    ):
        raise PermissionDenied

    billing_logs = get_paginator(
        request,
        billing.billinglog_set.order().select_related("user"),
        page_limit=20,
    )
    return render(
        request,
        "billing/logs.html",
        {"billing": billing, "billing_logs": billing_logs},
    )


@login_required
@transaction.atomic
def detail(request: AuthenticatedHttpRequest, pk: int) -> HttpResponse:
    queryset = Billing.objects.select_related("plan", "workspace")
    if request.method == "POST":
        queryset = queryset.select_for_update(of=("self",))
    billing = get_object_or_404(queryset, pk=pk)

    if not request.user.has_perm("meta:billing.view", billing):
        raise PermissionDenied

    if request.method == "POST":
        policy.require_local(billing)
        handle_post(request, billing)
        return redirect(billing)

    prefetch_related_objects(
        [billing],
        Prefetch(
            "workspace__projects",
            queryset=Project.objects.order(),
            to_attr="ordered_projects",
        ),
        Prefetch(
            "invoice_set",
            queryset=Invoice.objects.order(),
            to_attr="ordered_invoices",
        ),
    )
    prefetch_project_flags(billing.all_projects, user=request.user)

    user_can_manage_billing = request.user.has_perm("billing.manage")
    context: dict[str, object] = {
        **policy.presentation(billing, request.user),
        "billing": billing,
        "billing_logs": (
            billing.billinglog_set.recent().select_related("user")
            if request.user.is_superuser
            else ()
        ),
        "hosting_form": HostingForm(),
        "invoices": billing.ordered_invoices,
        "user_can_manage_billing": user_can_manage_billing,
    }
    if user_can_manage_billing:
        context.update(
            {
                "merge_form": BillingMergeForm(),
                "plan_change_form": BillingPlanChangeForm(
                    initial={"plan": billing.plan}
                ),
            }
        )

    return render(
        request,
        "billing/detail.html",
        context,
    )
