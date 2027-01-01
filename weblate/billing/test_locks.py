# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from queue import Queue
from smtplib import SMTPException
from threading import Event
from time import monotonic, sleep
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from weblate.billing.models import Billing, BillingEvent, BillingLog, Plan
from weblate.billing.tasks import (
    inactive_recurring_check,
    notify_expired,
    schedule_removal,
)
from weblate.billing.views import record_libre_delivery_failure
from weblate.trans.models import Project
from weblate.trans.tests.utils import (
    clear_users_cache,
    create_test_billing,
    create_test_user,
)
from weblate.utils.zammad import ZammadError

if TYPE_CHECKING:
    from collections.abc import Callable


@override_settings(
    OFFER_HOSTING=True,
    ADMINS=["admin@example.org"],
    ADMINS_HOSTING=["hosting@weblate.org"],
    ZAMMAD_URL="",
)
class LibreDeliveryTest(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_users_cache()
        self.addCleanup(clear_users_cache)
        user = create_test_user()
        self.client.force_login(user)
        self.billing = create_test_billing(user, invoice=False)
        self.billing.add_project(Project.objects.create(name="Libre", slug="libre"))
        Plan.objects.filter(pk=self.billing.plan_id).update(price=0, yearly_price=0)
        Billing.objects.filter(pk=self.billing.pk).update(state=Billing.STATE_TRIAL)
        self.requests = self.billing.billinglog_set.filter(
            event=BillingEvent.LIBRE_REQUEST
        )

    def submit(self) -> None:
        with patch.object(Billing, "valid_libre", True):
            response = self.client.post(
                self.billing.get_absolute_url(),
                {"request": "1", "message": "Please review"},
            )
        self.assertEqual(response.status_code, 302)
        self.billing.refresh_from_db()

    def test_smtp_failure_and_retry(self) -> None:
        def fail(**_kwargs: object) -> None:
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(self.requests.count(), 1)
            self.submit()
            self.assertTrue(self.billing.libre_request_pending)
            msg = "Delivery failed"
            raise SMTPException(msg)

        with (
            patch("weblate.accounts.views.EmailMessage.send", side_effect=fail) as send,
            patch("weblate.billing.views.report_error"),
        ):
            self.submit()
            send.assert_called_once()
        self.assertFalse(self.billing.libre_request_pending)
        failed = self.requests.get()
        self.assertTrue(failed.details["delivery_failed"])
        with patch("weblate.accounts.views.EmailMessage.send", return_value=1) as send:
            self.submit()
            self.submit()
            send.assert_called_once()
        self.assertTrue(self.billing.libre_request_pending)
        record_libre_delivery_failure(failed)
        self.billing.refresh_from_db()
        self.assertTrue(self.billing.libre_request_pending)
        self.assertEqual(self.requests.count(), 2)

    @override_settings(ZAMMAD_URL="https://support.example.org")
    def test_zammad_failure_and_retry(self) -> None:
        def fail(**_kwargs: object) -> None:
            self.assertFalse(connection.in_atomic_block)
            msg = "Unavailable"
            raise ZammadError(msg)

        with patch("weblate.accounts.views.submit_zammad_ticket", side_effect=fail):
            self.submit()
        self.assertFalse(self.billing.libre_request_pending)
        self.assertTrue(self.requests.get().details["delivery_failed"])
        with patch("weblate.accounts.views.submit_zammad_ticket") as submit:
            self.submit()
            submit.assert_called_once()
        self.assertTrue(self.billing.libre_request_pending)

    def test_approval_during_delivery(self) -> None:
        def approve(**_kwargs: object) -> int:
            self.billing.refresh_from_db()
            self.billing.state = Billing.STATE_ACTIVE
            self.billing.save(update_fields=["state"])
            return 0

        with patch("weblate.accounts.views.EmailMessage.send", side_effect=approve):
            self.submit()
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertFalse(self.billing.libre_request_pending)
        self.assertTrue(self.requests.get().details["delivery_failed"])


class BillingLockTest(TransactionTestCase):
    def setUp(self) -> None:
        clear_users_cache()
        self.addCleanup(clear_users_cache)
        super().setUp()
        self.billing = create_test_billing(create_test_user(), invoice=False)

    def connected(
        self, action: Callable[[], None], pids: Queue[int] | None = None
    ) -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '10s'")
                if pids is not None:
                    cursor.execute("SELECT pg_backend_pid()")
                    pids.put(cursor.fetchone()[0])
            action()
        finally:
            connection.close()

    def wait_for_blocked(self, pid: int) -> None:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [pid])
                if cursor.fetchone()[0]:
                    return
            sleep(0.01)
        self.fail("The scheduler did not wait for the billing lock")

    def test_failed_move_rolls_back_on_billing_database(self) -> None:
        project = Project.objects.create(name="Move", slug="move")
        self.billing.add_project(project)
        target = Billing.objects.create(plan=self.billing.plan)
        alias = "billing_move"
        other_connection = connection.copy(alias=alias)
        connections[alias] = other_connection
        self.addCleanup(connections.__delitem__, alias)
        self.addCleanup(other_connection.close)
        project = Project.objects.using(alias).get(pk=project.pk)
        target = Billing.objects.using(alias).get(pk=target.pk)
        with (
            patch("weblate.utils.tasks.update_workspace_stats.delay") as update_stats,
            patch.object(
                target, "reset_libre_cleanup", side_effect=RuntimeError("cancel move")
            ),
            self.assertRaisesMessage(RuntimeError, "cancel move"),
        ):
            target.transfer_project(project)
        project.refresh_from_db(using=alias)
        self.assertEqual(project.workspace_id, self.billing.workspace_id)
        update_stats.assert_not_called()

    def assert_only_billing_locked(self) -> None:
        def probe() -> None:
            with transaction.atomic():
                Plan.objects.select_for_update(nowait=True).get(pk=self.billing.plan_id)
            with (
                self.assertRaisesMessage(OperationalError, "could not obtain lock"),
                transaction.atomic(),
            ):
                Billing.objects.select_for_update(nowait=True).get(pk=self.billing.pk)

        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(self.connected, probe).result(timeout=10)

    @override_settings(BILLING_POLICY="weblate.billing.test_policy")
    def test_pending_extension_does_not_lock_shared_plan(self) -> None:
        Plan.objects.filter(pk=self.billing.plan_id).update(price=0)
        Billing.objects.filter(pk=self.billing.pk).update(
            state=Billing.STATE_TRIAL, libre_request_pending=True
        )

        def check_policy(billing: Billing) -> bool:
            self.assertEqual(billing.pk, self.billing.pk)
            self.assert_only_billing_locked()
            return True

        with patch(
            "weblate.billing.test_policy.allows_local", side_effect=check_policy
        ) as check:
            call_command("extend_pending")
        check.assert_called_once()

    @override_settings(BILLING_POLICY="weblate.billing.test_policy")
    def test_expiry_rechecks_after_lock_wait(self) -> None:
        self.billing.add_project(Project.objects.create(name="Due", slug="due"))
        for change in ("reserved", "paid"):
            with self.subTest(change=change):
                Billing.objects.filter(pk=self.billing.pk).update(customer_name="")
                pids: Queue[int] = Queue()
                with (
                    patch("weblate.billing.tasks.send_notification_email") as send,
                    ThreadPoolExecutor(max_workers=1) as executor,
                ):
                    with transaction.atomic():
                        bill = Billing.objects.select_for_update().get(
                            pk=self.billing.pk
                        )
                        future = executor.submit(self.connected, notify_expired, pids)
                        self.wait_for_blocked(pids.get(timeout=5))
                        if change == "reserved":
                            Billing.objects.filter(pk=bill.pk).update(
                                customer_name="reserved"
                            )
                        else:
                            bill.invoice_set.create(
                                start=timezone.now().date(),
                                end=timezone.now().date() + timedelta(days=1),
                                amount=19,
                            )
                    future.result(timeout=10)
                    send.assert_not_called()
                self.assertFalse(
                    bill.billinglog_set.filter(event=BillingEvent.EMAIL).exists()
                )

    @override_settings(BILLING_POLICY="weblate.billing.test_policy")
    def test_reservation_during_inactivity_scan(self) -> None:
        """A queued local scan must preserve consent after the checkout handoff."""
        deadline = timezone.now() - timedelta(days=1)
        payment = {"recurring": "original"}
        Billing.objects.filter(pk=self.billing.pk).update(
            payment=payment, inactive_recurring_disable=deadline, customer_name=""
        )
        pids: Queue[int] = Queue()
        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                bill = Billing.objects.select_for_update().get(pk=self.billing.pk)
                future = executor.submit(self.connected, inactive_recurring_check, pids)
                self.wait_for_blocked(pids.get(timeout=5))
                Billing.objects.filter(pk=bill.pk).update(customer_name="reserved")
            future.result(timeout=10)
        bill.refresh_from_db()
        self.assertEqual(bill.payment, payment)
        self.assertEqual(bill.inactive_recurring_disable, deadline)

    def test_recurring_check_does_not_lock_shared_plan(self) -> None:
        Billing.objects.filter(pk=self.billing.pk).update(
            payment={"recurring": "payment"}
        )
        original = Billing.get_inactive_recurring_status

        def status(
            bill: Billing, now: datetime | None = None
        ) -> dict[str, datetime] | None:
            self.assert_only_billing_locked()
            return original(bill, now)

        with patch.object(Billing, "get_inactive_recurring_status", status):
            inactive_recurring_check()

    def test_scheduler_releases_previous_account_lock(self) -> None:
        second = Billing.objects.create(plan=self.billing.plan)
        original = Billing.check_payment_status
        probed = False

        def probe() -> None:
            with transaction.atomic():
                Billing.objects.select_for_update(nowait=True).get(pk=self.billing.pk)
            with (
                self.assertRaisesMessage(OperationalError, "could not obtain lock"),
                transaction.atomic(),
            ):
                Billing.objects.select_for_update(nowait=True).get(pk=second.pk)

        def paid(bill: Billing, now: bool = False) -> bool:
            nonlocal probed
            if bill.pk == second.pk and not probed:
                probed = True
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(self.connected, probe).result(timeout=10)
            return original(bill, now)

        with patch.object(Billing, "check_payment_status", paid):
            schedule_removal()
        self.assertTrue(probed)
        for bill in (self.billing, second):
            bill.refresh_from_db()
            self.assertIsNotNone(bill.removal)
            self.assertEqual(
                bill.billinglog_set.filter(event=BillingEvent.UNPAID).count(), 1
            )
        self.assertEqual(self.billing.removal, second.removal)

    def test_overlapping_schedulers_do_not_duplicate_events(self) -> None:
        entered = Event()
        release = Event()
        pids: Queue[int] = Queue()
        original = Billing.check_payment_status

        def paid(bill: Billing, now: bool = False) -> bool:
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    msg = "Scheduler was not released"
                    raise TimeoutError(msg)
            return original(bill, now)

        with (
            patch.object(Billing, "check_payment_status", paid),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(self.connected, schedule_removal)
            try:
                self.assertTrue(entered.wait(5))
                second = executor.submit(self.connected, schedule_removal, pids)
                self.wait_for_blocked(pids.get(timeout=5))
            finally:
                release.set()
                first.result(timeout=10)
            second.result(timeout=10)
        self.assertEqual(
            self.billing.billinglog_set.filter(event=BillingEvent.UNPAID).count(), 1
        )

    def test_scheduler_rechecks_candidates_after_lock_wait(self) -> None:
        for change in ("state", "removal", "paid", "deleted"):
            with self.subTest(change=change):
                bill = Billing.objects.create(plan=self.billing.plan)
                billing_id = bill.pk
                pids: Queue[int] = Queue()
                with ThreadPoolExecutor(max_workers=1) as executor:
                    with transaction.atomic():
                        Billing.objects.select_for_update().get(pk=bill.pk)
                        future = executor.submit(self.connected, schedule_removal, pids)
                        self.wait_for_blocked(pids.get(timeout=5))
                        if change == "state":
                            Billing.objects.filter(pk=bill.pk).update(
                                state=Billing.STATE_TERMINATED
                            )
                        elif change == "removal":
                            Billing.objects.filter(pk=bill.pk).update(
                                removal=timezone.now()
                            )
                        elif change == "paid":
                            Billing.objects.filter(pk=bill.pk).update(
                                payment_mode=Billing.PaymentMode.EXTERNAL,
                                external_paid_until=timezone.now() + timedelta(days=30),
                            )
                        else:
                            bill.delete()
                    future.result(timeout=10)
                self.assertFalse(
                    BillingLog.objects.filter(
                        billing_id=billing_id, event=BillingEvent.UNPAID
                    ).exists()
                )
