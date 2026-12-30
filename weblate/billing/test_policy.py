# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from weblate.billing.admin import BillingAdmin, InvoiceAdmin
from weblate.billing.models import Billing, BillingEvent, Invoice, Plan
from weblate.billing.tasks import (
    billing_notify,
    inactive_recurring_check,
    notify_expired,
    remove_single_billing,
)
from weblate.billing.views import merge_billings
from weblate.trans.models import Project
from weblate.trans.tests.test_models import BaseTestCase
from weblate.trans.tests.utils import create_test_billing, create_test_user

if TYPE_CHECKING:
    from weblate.auth.models import User


def authority(billing: Billing) -> str:
    return billing.customer_name or "local"


def allows_local(billing: Billing) -> bool:
    return authority(billing) == "local"


def checkout_url(billing: Billing, user: User) -> str | None:
    if user.is_superuser:
        return f"https://example.org/subscription/{billing.pk}/"
    return None


@override_settings(BILLING_POLICY=__name__)
class BillingPolicyTest(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = create_test_user()
        self.billing = create_test_billing(self.user, invoice=False)
        self.billing.customer_name = "reserved"
        self.billing.payment = {"recurring": "original"}
        self.billing.save()
        self.client.force_login(self.user)

    def test_management(self) -> None:
        url = self.billing.get_absolute_url()
        self.assertContains(self.client.get(url), "temporarily unavailable")
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        response = self.client.get(url)
        self.assertContains(
            response, f"https://example.org/subscription/{self.billing.pk}/"
        )
        for button in ("change_plan", "recurring", "terminate", "approve", "extend"):
            self.assertNotContains(response, f'name="{button}"')
            self.assertEqual(self.client.post(url, {button: 1}).status_code, 403)
        self.billing.refresh_from_db()
        self.assertEqual(self.billing.payment, {"recurring": "original"})
        Billing.objects.filter(pk=self.billing.pk).update(customer_name="inconsistent")
        self.assertNotContains(
            self.client.get(url), "https://example.org/subscription/"
        )
        Billing.objects.filter(pk=self.billing.pk).update(customer_name="")
        self.assertContains(self.client.get(url), 'name="change_plan"')

        with patch(f"{__name__}.allows_local", return_value=False):
            response = self.client.get(url)
            self.assertContains(response, "temporarily unavailable")
            self.assertNotContains(response, 'name="change_plan"')
            self.assertEqual(self.client.post(url, {"change_plan": 1}).status_code, 403)

    def test_merge_and_admin(self) -> None:
        other = Billing.objects.create(plan=self.billing.plan)
        for source, target in ((self.billing, other), (other, self.billing)):
            with self.assertRaisesMessage(
                ValidationError, "Cannot merge such a billing."
            ):
                merge_billings(source, target, self.user)
        request = RequestFactory().post("/")
        request.user = self.user
        self.billing.customer_name = ""
        with self.assertRaises(PermissionDenied):
            BillingAdmin(Billing, admin.site).save_model(
                request, self.billing, None, True
            )
        with self.assertRaises(PermissionDenied):
            BillingAdmin(Billing, admin.site).delete_queryset(
                request, Billing.objects.all()
            )
        invoice = Invoice.objects.create(
            billing=self.billing,
            start=timezone.now().date(),
            end=timezone.now().date(),
            amount=20,
        )
        invoice.billing = other
        with self.assertRaises(PermissionDenied):
            InvoiceAdmin(Invoice, admin.site).save_model(request, invoice, None, True)
        with self.assertRaises(PermissionDenied):
            InvoiceAdmin(Invoice, admin.site).delete_model(request, invoice)

    def test_automation(self) -> None:
        self.billing.add_project(Project.objects.create(name="Project", slug="project"))
        self.billing.inactive_recurring_disable = timezone.now() - timedelta(days=1)
        self.billing.save(update_fields=["inactive_recurring_disable"])
        with patch("weblate.billing.tasks.send_notification_email") as send:
            notify_expired()
            inactive_recurring_check()
            remove_single_billing(self.billing.pk)
            send.assert_not_called()
        self.billing.refresh_from_db()
        self.assertIsNotNone(self.billing.inactive_recurring_disable)
        self.billing.state = Billing.STATE_TERMINATED
        self.billing.save(update_fields=["state"])
        self.billing.refresh_from_db()
        self.assertTrue(self.billing.is_terminated)
        self.assertEqual(self.billing.payment, {"recurring": "original"})
        self.assertFalse(
            self.billing.billinglog_set.filter(
                event=BillingEvent.DISABLED_RECURRING
            ).exists()
        )

    def invoiced_billing(self) -> Billing:
        bill = Billing.objects.create(plan=self.billing.plan)
        today = timezone.now().date()
        bill.invoice_set.create(
            start=today - timedelta(days=2), end=today + timedelta(days=1), amount=19
        )
        return bill

    def test_paid_expiry_scan(self) -> None:
        now = timezone.now()
        free = Billing.objects.create(
            plan=Plan.objects.create(name="Free", slug="free")
        )
        external = Billing.objects.create(
            plan=self.billing.plan,
            payment_mode=Billing.PaymentMode.EXTERNAL,
            external_paid_until=now + timedelta(days=1),
        )
        invoiced = [self.invoiced_billing() for _unused in range(3)]
        for index, bill in enumerate([free, external, *invoiced]):
            bill.add_project(
                Project.objects.create(name=f"Paid {index}", slug=f"paid-{index}")
            )
        Billing.objects.filter(pk=invoiced[0].pk).update(removal=now, paid=False)

        with (
            patch(f"{__name__}.allows_local") as check,
            patch("weblate.billing.tasks.send_notification_email") as send,
            self.assertNumQueries(1),
        ):
            notify_expired()
        check.assert_not_called()
        send.assert_not_called()

    def test_expired_payment_and_protected_reminders(self) -> None:
        now = timezone.now()
        local = self.invoiced_billing()
        local.workspace.add_owner(self.user)
        external = self.invoiced_billing()
        for index, bill in enumerate((local, external, self.billing)):
            bill.add_project(
                Project.objects.create(name=f"Due {index}", slug=f"due-{index}")
            )
        local.invoice_set.update(end=(now - timedelta(days=1)).date())
        Billing.objects.filter(pk=local.pk).update(paid=True)
        # A local invoice cannot extend an external entitlement.
        Billing.objects.filter(pk=external.pk).update(
            customer_name="external",
            payment_mode=Billing.PaymentMode.EXTERNAL,
            external_paid_until=now - timedelta(days=1),
        )
        with (
            patch(f"{__name__}.allows_local", wraps=allows_local) as check,
            patch("weblate.billing.tasks.send_notification_email") as send,
        ):
            notify_expired()
        self.assertCountEqual(
            [call.args[0] for call in check.call_args_list],
            [local, external, self.billing],
        )
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["context"]["billing"], local)
        for bill in (external, self.billing):
            self.assertFalse(
                bill.billinglog_set.filter(event=BillingEvent.EMAIL).exists()
            )

    def test_report_policy_queries(self) -> None:
        local = Billing.objects.create(plan=self.billing.plan)
        paid = self.invoiced_billing()
        Billing.objects.filter(pk__in=[local.pk, self.billing.pk]).update(paid=False)
        Billing.objects.filter(pk__in=[local.pk, paid.pk, self.billing.pk]).update(
            inactive_recurring_disable=timezone.now(), payment={"recurring": "test"}
        )

        def database_policy(bill: Billing) -> bool:
            return Billing.objects.filter(pk=bill.pk, customer_name="").exists()

        def report_queries() -> int:
            with (
                patch("weblate.billing.tasks.billing_check"),
                patch(f"{__name__}.allows_local", side_effect=database_policy),
                patch("weblate.billing.tasks.send_notification_email") as send,
                CaptureQueriesContext(connection) as queries,
            ):
                billing_notify()
            send.assert_called_once()
            context = send.call_args.kwargs["context"]
            self.assertEqual(context["due"], [local])
            self.assertCountEqual(context["inactive_recurring"], [local, paid])
            return len(queries)

        baseline = report_queries()
        for _unused in range(3):
            protected = Billing.objects.create(plan=self.billing.plan)
            Billing.objects.filter(pk=protected.pk).update(
                customer_name="reserved",
                paid=False,
                inactive_recurring_disable=timezone.now(),
                payment={"recurring": "test"},
            )
        self.assertEqual(report_queries(), baseline + 3)

    def test_pending_extension(self) -> None:
        expiry = timezone.now() + timedelta(days=1)
        self.billing.plan.price = 0
        self.billing.plan.save(update_fields=["price"])
        Billing.objects.filter(pk=self.billing.pk).update(
            state=Billing.STATE_TRIAL, libre_request_pending=True, expiry=expiry
        )
        call_command("extend_pending")
        self.billing.refresh_from_db()
        self.assertEqual(self.billing.expiry, expiry)
