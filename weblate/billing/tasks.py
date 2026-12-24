# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING

from celery.schedules import crontab
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, Min, OuterRef, Q
from django.utils import timezone
from django.utils.translation import gettext

from weblate.accounts.notifications import (
    get_notification_emails,
    send_notification_email,
)
from weblate.accounts.tasks import queue_mails
from weblate.auth.bots import InternalBot
from weblate.billing import policy
from weblate.billing.defines import (
    LIBRE_CLEANUP_TRIAL_PERIOD,
    LIBRE_PROBLEM_PERIOD,
)
from weblate.billing.models import Billing, BillingEvent, Invoice
from weblate.trans.models import Component, Project
from weblate.trans.tasks import create_project_backup, project_removal
from weblate.utils.celery import app
from weblate.utils.change_origin import acting_user_context

if TYPE_CHECKING:
    from datetime import datetime

    from celery import Celery

    from weblate.billing.models import BillingQuerySet


def filter_with_projects(queryset: BillingQuerySet) -> BillingQuerySet:
    db = queryset.db
    return queryset.filter(
        Exists(Project.objects.using(db).filter(workspace_id=OuterRef("workspace_id")))
    )


@app.task(trail=False)
def billing_check(billing_id: int | None = None) -> None:
    if billing_id is None:
        Billing.objects.check_limits()
    else:
        Billing.objects.get(pk=billing_id).check_limits()


@app.task(trail=False)
def billing_notify() -> None:
    billing_check()

    limit = Billing.objects.get_out_of_limits()
    due = Billing.objects.get_unpaid()
    inactive_recurring = list(
        Billing.objects.filter(state=Billing.STATE_ACTIVE)
        .filter(payment__has_key="recurring")
        .filter(inactive_recurring_disable__isnull=False)
        .prefetch()
    )

    if policy.configured():
        # A billing can appear in both sections of this read-only report.
        decisions: dict[int, bool] = {}

        def report_local(bill: Billing) -> bool:
            if bill.pk not in decisions:
                decisions[bill.pk] = policy.allows_local(bill)
            return decisions[bill.pk]

        due = [bill for bill in due.prefetch() if report_local(bill)]
        inactive_recurring = [bill for bill in inactive_recurring if report_local(bill)]

    with_project = filter_with_projects(Billing.objects.all())
    toremove = with_project.exclude(removal=None).order_by("removal")
    trial = with_project.filter(removal=None, state=Billing.STATE_TRIAL).order_by(
        "expiry"
    )

    if limit or due or toremove or trial or inactive_recurring:
        send_notification_email(
            "en",
            [*settings.ADMINS, *settings.ADMINS_BILLING],
            "billing_check",
            context={
                "limit": limit,
                "due": due,
                "toremove": toremove,
                "trial": trial,
                "inactive_recurring": inactive_recurring,
            },
        )


@app.task(trail=False)
def notify_expired() -> None:
    # Notify about expired billings
    possible_billings = filter_with_projects(
        Billing.objects.filter(
            # Active without payment (checked later)
            Q(state=Billing.STATE_ACTIVE)
            # Scheduled removal
            | Q(removal__isnull=False)
            # Trials expiring soon
            | Q(
                state=Billing.STATE_TRIAL,
                expiry__lte=timezone.now() + timedelta(days=7),
            ),
        )
    )
    if not policy.configured():
        for bill in possible_billings:
            notify_expired_billing(bill)
        return

    # Mirror check_payment_status(now=True). The stored paid flag includes grace.
    now = timezone.now()
    invoiced = Invoice.objects.using(possible_billings.db).filter(
        billing_id=OuterRef("pk"), end__gte=now
    )
    external = Q(payment_mode=Billing.PaymentMode.EXTERNAL)
    candidates = possible_billings.exclude(
        Q(state=Billing.STATE_ACTIVE)
        & (
            Q(plan__price=0, plan__yearly_price=0)
            | (external & Q(external_paid_until__gte=now))
            | (~external & Exists(invoiced))
        )
    )
    for pk in candidates.values_list("pk", flat=True).iterator(chunk_size=1000):
        with transaction.atomic():
            current = (
                possible_billings.select_for_update(of=("self",))
                .select_related("plan")
                .filter(pk=pk)
                .first()
            )
            if current is not None:
                notify_expired_billing(current)


def notify_expired_billing(bill: Billing) -> None:
    if bill.state == Billing.STATE_ACTIVE and bill.check_payment_status(now=True):
        return
    if not policy.allows_local(bill):
        return
    if bill.plan.price:
        note = gettext(
            "You will stop receiving this notification once "
            "you pay the bills or the project is removed."
        )
    else:
        note = gettext(
            "You will stop receiving this notification once "
            "you change to regular subscription or the project is removed."
        )

    for user in bill.get_notify_users():
        bill.billinglog_set.create(
            event=BillingEvent.EMAIL, summary="Billing expired", user=user
        )
        send_notification_email(
            user.profile.language,
            [user.email],
            "billing_expired",
            context={
                "billing": bill,
                "payment_enabled": getattr(settings, "PAYMENT_ENABLED", False),
                "unsubscribe_note": note,
            },
            info=str(bill),
            user=user,
        )


def notify_inactive_recurring(bill: Billing, status: dict[str, datetime]) -> None:
    planned_disable = status["planned_disable"]
    for user in bill.get_notify_users():
        bill.billinglog_set.create(
            event=BillingEvent.EMAIL,
            summary="Inactive recurring payment warning",
            user=user,
            details=Billing.serialize_inactive_recurring_status(status),
        )
        send_notification_email(
            user.profile.language,
            [user.email],
            "billing_inactive_recurring",
            context={
                "billing": bill,
                "planned_disable": planned_disable,
                **status,
                "payment_enabled": getattr(settings, "PAYMENT_ENABLED", False),
            },
            info=str(bill),
            user=user,
        )


@app.task(trail=False)
def inactive_recurring_check() -> None:
    now = timezone.now()
    for billing_id in (
        Billing.objects.filter(
            Q(
                state=Billing.STATE_ACTIVE,
                payment__has_key="recurring",
                plan__yearly_price__gt=0,
            )
            | Q(inactive_recurring_notification__isnull=False)
            | Q(inactive_recurring_latest_commit__isnull=False)
            | Q(inactive_recurring_oldest_pending_change__isnull=False)
            | Q(inactive_recurring_repository_changes__isnull=False)
            | Q(inactive_recurring_push_failure__isnull=False)
            | Q(inactive_recurring_disable__isnull=False)
        )
        .values_list("pk", flat=True)
        .distinct()
    ):
        with transaction.atomic():
            bill = (
                Billing.objects.select_for_update(of=("self",))
                .select_related("plan")
                .prefetch_related("workspace__projects")
                .get(pk=billing_id)
            )
            if not policy.allows_local(bill):
                continue
            status = bill.get_inactive_recurring_status(now)
            if status is None:
                bill.clear_inactive_recurring_status()
                continue

            planned_disable = status["planned_disable"]
            if planned_disable <= now:
                bill.disable_inactive_recurring(status)
                continue

            if bill.inactive_recurring_notification is not None:
                continue

            bill.mark_inactive_recurring(status, now=now)
            notify_inactive_recurring(bill, status)


def check_libre_billing(bill: Billing, now: datetime) -> None:
    # Hosted Weblate's Libre plan allows one project. Cleanup follows the billing
    # even when a different plan allows several projects in its workspace.
    # The oldest surviving instance of each alert is enough to establish continuity.
    problems = dict(
        bill.libre_problem_alerts()
        .order_by()
        .values("name")
        .annotate(oldest=Min("timestamp"))
        .values_list("name", "oldest")
    )
    empty_since = None
    if (
        not problems
        and not Component.objects.filter(
            project__workspace_id=bill.workspace_id
        ).exists()
    ):
        empty_since = bill.libre_cleanup_empty_since or now
        problems["no_components"] = empty_since
    if empty_since != bill.libre_cleanup_empty_since:
        bill.libre_cleanup_empty_since = empty_since
        bill.save(update_fields=["libre_cleanup_empty_since"], skip_limits=True)

    if bill.libre_cleanup_warned_at is not None:
        cutoff = bill.libre_cleanup_warned_at - LIBRE_PROBLEM_PERIOD
        if any(start <= cutoff for start in problems.values()):
            trial_start = bill.libre_cleanup_trial_start
            if trial_start is not None and trial_start <= now:
                bill.state = Billing.STATE_TRIAL
                bill.expiry = now + LIBRE_CLEANUP_TRIAL_PERIOD
                bill.libre_request_pending = False
                bill.libre_cleanup_warned_at = bill.libre_cleanup_empty_since = None
                bill.save(
                    update_fields=[
                        "state",
                        "expiry",
                        "libre_request_pending",
                        "libre_cleanup_warned_at",
                        "libre_cleanup_empty_since",
                    ]
                )
                bill.billinglog_set.create(
                    event=BillingEvent.LIBRE_CLEANUP_TRIAL,
                    user=InternalBot.ALERTS.get_user(),
                )
            return
        bill.cancel_libre_warning()

    reasons = sorted(
        name for name, start in problems.items() if start <= now - LIBRE_PROBLEM_PERIOD
    )
    if not reasons:
        return
    bill.libre_cleanup_warned_at = now
    bill.save(update_fields=["libre_cleanup_warned_at"], skip_limits=True)
    alerts_bot = InternalBot.ALERTS.get_user()
    with acting_user_context(alerts_bot):
        for project in bill.ordered_projects:
            project.do_lock(user=alerts_bot)
    warning = bill.billinglog_set.create(
        event=BillingEvent.LIBRE_CLEANUP_WARNING,
        user=alerts_bot,
        timestamp=now,
        details={"reasons": reasons},
    )
    target = bill.libre_cleanup_target
    messages = []
    for user in bill.get_notify_users():
        messages.extend(
            get_notification_emails(
                user.profile.language,
                [user.email],
                "billing_libre_cleanup",
                context={
                    "billing": bill,
                    "project": target if isinstance(target, Project) else None,
                    "warning": warning,
                },
                user=user,
            )
        )
    transaction.on_commit(partial(queue_mails, messages))


@app.task(trail=False)
def libre_cleanup_check() -> None:
    criteria = Q(libre_cleanup_empty_since__isnull=False) | Q(
        libre_cleanup_warned_at__isnull=False
    )
    if settings.OFFER_HOSTING:
        criteria |= Q(
            state=Billing.STATE_ACTIVE,
            plan__price=0,
            plan__yearly_price=0,
            removal=None,
        )
    candidates = Billing.objects.filter(criteria)
    for pk in candidates.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            bill = (
                Billing.objects.select_for_update(of=("self",))
                .select_related("plan")
                .filter(pk=pk)
                .first()
            )
            if bill is None:
                continue
            if (
                bill.is_libre
                and bill.state == Billing.STATE_ACTIVE
                and bill.removal is None
            ):
                check_libre_billing(bill, timezone.now())
            else:
                bill.reset_libre_cleanup()


@app.task(trail=False)
def schedule_removal() -> None:
    removal = timezone.now() + timedelta(days=settings.BILLING_REMOVAL_PERIOD)
    candidates = Billing.objects.filter(
        state=Billing.STATE_ACTIVE, removal=None
    ).order_by("pk")
    for billing_id in candidates.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            bill = (
                Billing.objects.select_for_update(of=("self",))
                .filter(pk=billing_id)
                .first()
            )
            if (
                bill is None
                or bill.state != Billing.STATE_ACTIVE
                or bill.removal is not None
                or bill.check_payment_status()
            ):
                continue
            bill.billinglog_set.create(
                event=BillingEvent.UNPAID,
                summary=f"Scheduled removal at {removal.isoformat()}",
            )
            bill.removal = removal
            bill.save(update_fields=["removal"])


@app.task(trail=False)
@transaction.atomic
def remove_single_billing(billing_id: int) -> None:
    bill = Billing.objects.select_for_update().get(pk=billing_id)
    if bill.payment_mode == Billing.PaymentMode.EXTERNAL or not policy.allows_local(
        bill
    ):
        # A newer entitlement can cancel or postpone a queued removal.
        if bill.is_terminated or bill.removal is None or bill.removal > timezone.now():
            return
        if bill.state == Billing.STATE_ACTIVE and bill.check_payment_status():
            bill.check_limits()
            return
    for user in bill.get_notify_users():
        bill.billinglog_set.create(
            event=BillingEvent.EMAIL, summary="Billing removed", user=user
        )
        send_notification_email(
            user.profile.language,
            [user.email],
            "billing_expired",
            context={"billing": bill, "final_removal": True},
            info=str(bill),
            user=user,
        )
    for prj in bill.get_projects_queryset().iterator():
        bill.billinglog_set.create(
            event=BillingEvent.REMOVED, summary=f"Removed project {prj}"
        )
        prj.log_warning("removing due to unpaid billing")
        create_project_backup(prj.id)
        project_removal.delay(prj.id, None, backup=False)
    bill.removal = None
    bill.state = Billing.STATE_TERMINATED
    bill.save(termination_user=InternalBot.ALERTS.get_user())
    bill.billinglog_set.create(event=BillingEvent.REMOVED, summary="Terminated billing")


@app.task(trail=False)
def perform_removal() -> None:
    for bill in Billing.objects.filter(removal__lte=timezone.now()).iterator():
        remove_single_billing.delay(bill.pk)


@app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs: object) -> None:
    sender.add_periodic_task(
        crontab(hour=3, minute=15), libre_cleanup_check.s(), name="libre-cleanup-check"
    )
    sender.add_periodic_task(3600, billing_check.s(), name="billing-check")
    sender.add_periodic_task(
        crontab(hour=3, minute=0, day_of_week="mon,thu"),
        billing_notify.s(),
        name="billing-notify",
    )
    sender.add_periodic_task(
        crontab(hour=1, minute=0),
        perform_removal.s(),
        name="perform-removal",
    )
    sender.add_periodic_task(
        crontab(hour=2, minute=0, day_of_week="mon,thu"),
        schedule_removal.s(),
        name="schedule-removal",
    )
    sender.add_periodic_task(
        crontab(hour=2, minute=30, day_of_week="mon,thu"),
        notify_expired.s(),
        name="notify-expired",
    )
    sender.add_periodic_task(
        crontab(hour=2, minute=45),
        inactive_recurring_check.s(),
        name="inactive-recurring-check",
    )
