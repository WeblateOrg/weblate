# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import importlib
import os.path
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from django.apps import apps
from django.contrib import admin
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, models, transaction
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django_otp.plugins.otp_totp.models import TOTPDevice
from lxml import html
from rest_framework.authtoken.models import Token

from weblate.accounts.models import TeamAuditLog
from weblate.auth.bots import InternalBot
from weblate.auth.models import Group, Permission, Role, TeamMembership, User, UserBlock
from weblate.billing.admin import BillingAdmin
from weblate.billing.defines import TRIAL_DAYS
from weblate.billing.models import (
    Billing,
    BillingEvent,
    BillingLog,
    Invoice,
    Plan,
    get_component_billing_alerts,
    get_payment_log_details,
    record_project_billing_workspace,
    refresh_libre_warning,
)
from weblate.billing.tasks import (
    billing_check,
    billing_notify,
    filter_with_projects,
    inactive_recurring_check,
    libre_cleanup_check,
    notify_expired,
    perform_removal,
    remove_single_billing,
    schedule_removal,
)
from weblate.billing.views import merge_billings
from weblate.lang.models import Language
from weblate.machinery.models import MachineryInstallation
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.community import (
    MissingTranslationInstructions,
)
from weblate.trans.backups import PROJECTBACKUP_PREFIX
from weblate.trans.forms import ProjectTokenCreateForm
from weblate.trans.models import (
    Change,
    Component,
    PendingUnitChange,
    Project,
    Translation,
    Unit,
)
from weblate.trans.tasks import project_removal
from weblate.trans.tests.test_models import BaseTestCase, RepoTestCase
from weblate.trans.tests.utils import (
    create_another_user,
    create_test_billing,
    create_test_user,
)
from weblate.utils.change_origin import acting_user_context
from weblate.workspaces.models import (
    WORKSPACE_NAME_LENGTH,
    WORKSPACE_PROJECT_CREATORS_GROUP,
    Workspace,
)

if TYPE_CHECKING:
    from django.http import FileResponse

TEST_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test-data")


class BillingTest(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = create_test_user()
        self.billing = create_test_billing(self.user, invoice=False)
        self.plan = self.billing.plan
        self.invoice = Invoice.objects.create(
            billing=self.billing,
            start=timezone.now().date() - timedelta(days=2),
            end=timezone.now().date() + timedelta(days=2),
            amount=10,
            ref="00000",
        )
        self.projectnum = 0
        self.componentnum = 0

    def test_restore_backup_requires_recent_verification(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        path = "123/456.zip"
        url = reverse("restore_backup", query={"path": path})
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory):
            archive = Path(directory) / PROJECTBACKUP_PREFIX / path
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b"backup archive")

            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            destination = urlsplit(response["Location"])
            self.assertEqual(destination.path, reverse("first-factor-verify"))
            self.assertEqual(parse_qs(destination.query)["next"], [url])
            self.assertNotIn("Content-Disposition", response.headers)

            verified = self.client.post(
                response["Location"], {"password": "testpassword"}
            )
            self.assertRedirects(verified, url, fetch_redirect_response=False)
            download = self.client.get(url)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(
                download["Content-Disposition"], 'attachment; filename="456.zip"'
            )
            self.assertEqual(
                b"".join(cast("FileResponse", download).streaming_content),
                b"backup archive",
            )

    def refresh_from_db(self) -> None:
        self.billing = Billing.objects.get(pk=self.billing.pk)

    def add_project(self):
        name = f"test{self.projectnum}"
        self.projectnum += 1
        project = Project.objects.create(
            name=name, slug=name, access_control=Project.ACCESS_PROTECTED
        )
        self.billing.add_project(project)
        return project

    def add_component(
        self,
        project,
        remote_revision: str,
        *,
        linked_component=None,
        repo: str = "https://example.org/repo.git",
        vcs: str = "git",
    ):
        name = f"component{self.componentnum}"
        self.componentnum += 1
        [component] = Component.objects.bulk_create(
            [
                Component(
                    name=name,
                    slug=name,
                    project=project,
                    vcs=vcs,
                    repo=repo,
                    filemask="po/*.po",
                    file_format="po",
                    linked_component=linked_component,
                    remote_revision=remote_revision,
                )
            ]
        )
        return component

    @staticmethod
    def patch_remote_commit_dates(commit_dates):
        def get_last_remote_commit(component):
            commit_date = commit_dates.get(component.remote_revision)
            if commit_date is None:
                return None
            if isinstance(commit_date, dict):
                return commit_date
            return {"committerdate": commit_date}

        return patch.object(
            Component,
            "get_last_remote_commit",
            autospec=True,
            side_effect=get_last_remote_commit,
        )

    def add_pending_change(self, component, timestamp):
        source_language = component.source_language
        target_language = Language.objects.get(code="cs")
        source_translation = Translation.objects.create(
            component=component,
            language=source_language,
            language_code=source_language.code,
            plural=source_language.plural,
            filename="po/en.po",
        )
        target_translation = Translation.objects.create(
            component=component,
            language=target_language,
            language_code=target_language.code,
            plural=target_language.plural,
            filename="po/cs.po",
        )
        source_unit = Unit(
            translation=source_translation,
            id_hash=1,
            source="Hello",
            target="Hello",
            position=1,
        )
        source_unit.save(only_save=True, run_checks=False)
        target_unit = Unit(
            translation=target_translation,
            id_hash=1,
            source="Hello",
            target="Ahoj",
            position=1,
            source_unit=source_unit,
        )
        target_unit.save(only_save=True, run_checks=False)
        return PendingUnitChange.store_unit_change(
            target_unit,
            author=self.user,
            timestamp=timestamp,
            store_disk_state=False,
        )

    @staticmethod
    def set_alert_timestamp(component, name, timestamp) -> None:
        component.add_alert(name)
        component.alert_set.filter(name=name).update(timestamp=timestamp)

    def use_libre_plan(self) -> None:
        self.plan.price = self.plan.yearly_price = 0
        self.plan.slug = "libre"
        self.plan.save()

    @override_settings(OFFER_HOSTING=True)
    def test_empty_libre_cleanup_lifecycle(self) -> None:
        self.use_libre_plan()
        project = self.add_project()
        start = timezone.now()

        def run(day: int) -> None:
            with patch(
                "weblate.billing.tasks.timezone.now",
                return_value=start + timedelta(days=day),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    libre_cleanup_check()
                self.refresh_from_db()

        run(0)
        self.assertEqual(self.billing.libre_cleanup_empty_since, start)
        run(89)
        self.assertIsNone(self.billing.libre_cleanup_warned_at)
        run(90)
        run(119)
        self.assertEqual(
            self.billing.libre_cleanup_warned_at, start + timedelta(days=90)
        )
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Workspace has no components", mail.outbox[0].body)
        self.assertIn(
            f"{reverse('create-component')}?project={project.pk}", mail.outbox[0].body
        )
        self.assertNotIn("#diagnostics", mail.outbox[0].body)
        run(120)
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertEqual(self.billing.expiry, start + timedelta(days=150))
        self.assertIsNone(self.billing.removal)
        self.assertIsNone(self.billing.libre_cleanup_warned_at)
        run(121)
        self.assertEqual(len(mail.outbox), 1)
        with patch(
            "weblate.billing.models.timezone.now",
            return_value=start + timedelta(days=151),
        ):
            self.billing.check_limits()
        self.assertIsNotNone(self.billing.removal)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_cleanup_badge_identifies_affected_component(self) -> None:
        self.use_libre_plan()
        project = self.add_project()
        component = self.add_component(project, "revision")
        other = self.add_component(project, "other")
        component.add_alert("RepositoryChanges")
        other.add_alert("UnusedComponent")
        self.client.force_login(self.user)
        diagnostics = reverse("js-diagnostics", kwargs={"path": project.get_url_path()})
        response = self.client.get(diagnostics)
        self.assertContains(response, "May affect Libre hosting", count=1)
        [marked_group] = html.fromstring(response.content).xpath(
            "//div[contains(@class, 'card-header')][span[.='May affect Libre hosting']]/.."
        )
        self.assertEqual(
            marked_group.xpath(".//li/a/@href"),
            [f"{component.get_absolute_url()}?alerts=1#alerts"],
        )

    @override_settings(OFFER_HOSTING=True)
    def test_libre_cleanup_diagnostics_order(self) -> None:
        self.use_libre_plan()
        project = self.add_project()
        component = self.add_component(project, "revision")
        component.add_alert("RepositoryChanges")
        component.add_alert("MissingLicense")
        component.add_alert("ParseError", occurrences=[])
        component.add_alert("UnusedComponent")
        self.client.force_login(self.user)

        for obj in (project, self.billing.workspace):
            url = reverse("js-diagnostics", kwargs={"path": obj.get_url_path()})
            for hosting, expected in (
                (
                    True,
                    [
                        "MissingLicense",
                        "RepositoryChanges",
                        "ParseError",
                        "UnusedComponent",
                    ],
                ),
                (
                    False,
                    [
                        "ParseError",
                        "MissingLicense",
                        "RepositoryChanges",
                        "UnusedComponent",
                    ],
                ),
            ):
                with (
                    self.subTest(obj=obj, hosting=hosting),
                    self.settings(OFFER_HOSTING=hosting),
                ):
                    response = self.client.get(url)
                    self.assertEqual(
                        [group.name for group in response.context["diagnostics"]],
                        expected,
                    )

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_locks_current_components_once(self) -> None:
        self.use_libre_plan()
        project = self.add_project()
        component = self.add_component(project, "revision")
        already_locked = self.add_component(project, "other")
        already_locked.do_lock(self.user)
        translator = create_another_user()
        project.add_user(translator, "Translate")
        self.assertTrue(translator.has_perm("unit.edit", component))

        self.set_alert_timestamp(
            component, "RepositoryChanges", timezone.now() - timedelta(days=90)
        )
        libre_cleanup_check()
        component.refresh_from_db()
        self.assertTrue(component.locked)
        self.assertFalse(translator.has_perm("unit.edit", component))
        self.assertEqual(
            component.change_set.get(action=ActionEvents.LOCK).user,
            InternalBot.ALERTS.get_user(),
        )
        self.assertEqual(
            already_locked.change_set.get(action=ActionEvents.LOCK).user, self.user
        )

        component.do_lock(self.user, lock=False)
        libre_cleanup_check()
        component.refresh_from_db()
        self.assertFalse(component.locked)
        self.assertTrue(translator.has_perm("unit.edit", component))

    @override_settings(OFFER_HOSTING=True)
    def test_libre_cleanup_across_projects(self) -> None:
        self.use_libre_plan()
        affected = self.add_component(self.add_project(), "revision")
        healthy = self.add_component(self.add_project(), "other")
        now = timezone.now()
        self.set_alert_timestamp(
            affected, "RepositoryChanges", now - timedelta(days=90)
        )
        with self.captureOnCommitCallbacks(execute=True):
            libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNotNone(self.billing.libre_cleanup_warned_at)
        for component in (affected, healthy):
            component.refresh_from_db()
            self.assertTrue(component.locked)

        workspace = self.billing.workspace
        diagnostics_url = (
            f"{workspace.get_absolute_url()}?diagnostic_state=all#diagnostics"
        )
        self.assertIn(diagnostics_url, mail.outbox[0].body)
        self.client.force_login(self.user)
        self.assertContains(
            self.client.get(self.billing.get_absolute_url()), diagnostics_url
        )
        response = self.client.get(
            reverse("js-diagnostics", kwargs={"path": workspace.get_url_path()}),
            {"diagnostic_state": "all"},
        )
        self.assertContains(response, "May affect Libre hosting")
        self.assertContains(response, f"{affected.get_absolute_url()}?alerts=1#alerts")
        self.assertNotContains(
            response, f"{healthy.get_absolute_url()}?alerts=1#alerts"
        )
        with patch(
            "weblate.billing.tasks.timezone.now", return_value=now + timedelta(days=31)
        ):
            libre_cleanup_check()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_cleanup_without_projects(self) -> None:
        self.use_libre_plan()
        self.billing.libre_cleanup_empty_since = timezone.now() - timedelta(days=90)
        self.billing.save(update_fields=["libre_cleanup_empty_since"], skip_limits=True)
        with self.captureOnCommitCallbacks(execute=True):
            libre_cleanup_check()
        self.assertIn(
            f"{reverse('create-project')}?workspace={self.billing.workspace_id}",
            mail.outbox[0].body,
        )

    @override_settings(OFFER_HOSTING=True)
    def test_libre_cleanup_replaced_diagnostic(self) -> None:
        self.use_libre_plan()
        component = self.add_component(self.add_project(), "revision")
        now = timezone.now()
        self.set_alert_timestamp(
            component, "RepositoryChanges", now - timedelta(days=100)
        )
        component.alert_set.filter(name="RepositoryChanges").update(dismissed_at=now)
        self.set_alert_timestamp(component, "MissingLicense", now - timedelta(days=70))
        libre_cleanup_check()
        self.refresh_from_db()
        warning = self.billing.libre_cleanup_warning
        assert warning is not None
        self.assertEqual(warning.details["reasons"], ["RepositoryChanges"])
        component.delete_alert("RepositoryChanges")
        later = now + timedelta(days=31)
        with patch("weblate.billing.tasks.timezone.now", return_value=later):
            libre_cleanup_check()
        self.refresh_from_db()
        self.assertEqual(self.billing.libre_cleanup_warned_at, later)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        warning = self.billing.libre_cleanup_warning
        assert warning is not None
        self.assertEqual(warning.details["reasons"], ["MissingLicense"])
        component.delete_alert("MissingLicense")
        libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_warned_at)
        component.refresh_from_db()
        self.assertTrue(component.locked)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_survives_dismissed_issue_in_other_project(self) -> None:
        self.use_libre_plan()
        first = self.add_component(self.add_project(), "first")
        second = self.add_component(self.add_project(), "second")
        old = timezone.now() - timedelta(days=91)
        for component in (first, second):
            self.set_alert_timestamp(component, "RepositoryChanges", old)
        second.alert_set.filter(name="RepositoryChanges").update(dismissed_at=old)
        libre_cleanup_check()
        self.refresh_from_db()
        warned_at = self.billing.libre_cleanup_warned_at
        self.assertIsNotNone(warned_at)

        with self.captureOnCommitCallbacks(execute=True):
            first.delete_alert("RepositoryChanges")
        self.refresh_from_db()
        self.assertEqual(self.billing.libre_cleanup_warned_at, warned_at)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_clears_after_alert_resolution(self) -> None:
        self.use_libre_plan()
        component = self.add_component(self.add_project(), "first")
        self.set_alert_timestamp(
            component, "RepositoryChanges", timezone.now() - timedelta(days=91)
        )
        self.set_alert_timestamp(component, "MissingLicense", timezone.now())
        libre_cleanup_check()
        self.refresh_from_db()
        warned_at = self.billing.libre_cleanup_warned_at
        self.assertIsNotNone(warned_at)
        urls = (component.project.get_absolute_url(), self.billing.get_absolute_url())
        self.client.force_login(self.user)
        for url in urls:
            self.assertContains(self.client.get(url), "Resolve the issues below")

        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            component.delete_alert("RepositoryChanges")
            transaction.set_rollback(True)
        self.refresh_from_db()
        self.assertEqual(self.billing.libre_cleanup_warned_at, warned_at)
        component = Component.objects.get(pk=component.pk)
        with self.captureOnCommitCallbacks(execute=True):
            component.delete_alert("RepositoryChanges")
            self.refresh_from_db()
            self.assertEqual(self.billing.libre_cleanup_warned_at, warned_at)
        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_warned_at)
        refresh_libre_warning(self.billing.pk, connection.alias)
        self.assertEqual(
            self.billing.billinglog_set.get(
                event=BillingEvent.LIBRE_CLEANUP_CANCELED
            ).user,
            InternalBot.ALERTS.get_user(),
        )
        for url in urls:
            self.assertNotContains(self.client.get(url), "Resolve the issues below")

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_clears_on_switch_to_local(self) -> None:
        self.use_libre_plan()
        component = self.add_component(self.add_project(), "first")
        self.set_alert_timestamp(
            component, "RepositoryChanges", timezone.now() - timedelta(days=91)
        )
        libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNotNone(self.billing.libre_cleanup_warned_at)

        with (
            self.captureOnCommitCallbacks(execute=True),
            acting_user_context(self.user),
            patch.object(Component, "sync_git_repo", return_value=False),
        ):
            component.vcs = "local"
            component.repo = "local:"
            component.save(update_fields=["vcs", "repo"])

        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_warned_at)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_refresh_only_for_affected_billings(self) -> None:
        self.use_libre_plan()
        component = self.add_component(self.add_project(), "first")
        component.add_alert("MissingLicense")
        with (
            patch("weblate.billing.models.refresh_libre_warning") as refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component.delete_alert("MissingLicense")
        refresh.assert_not_called()

        old = timezone.now() - timedelta(days=91)
        for name in ("MissingLicense", "RepositoryChanges"):
            self.set_alert_timestamp(component, name, old)
        libre_cleanup_check()
        component.add_alert("MissingTranslationInstructions")
        with (
            patch("weblate.billing.models.refresh_libre_warning") as refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component.delete_alert("MissingTranslationInstructions")
        refresh.assert_not_called()

        with (
            patch(
                "weblate.billing.models.refresh_libre_warning",
                wraps=refresh_libre_warning,
            ) as refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component.alert_set.filter(
                name__in=["MissingLicense", "RepositoryChanges"]
            ).delete()
        refresh.assert_called_once_with(self.billing.pk, connection.alias)
        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_warned_at)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_refresh_on_project_removal(self) -> None:
        self.use_libre_plan()
        project = self.add_project()
        for revision in ("first", "second"):
            component = self.add_component(project, revision)
            self.set_alert_timestamp(
                component, "MissingLicense", timezone.now() - timedelta(days=91)
            )
        libre_cleanup_check()
        with (
            patch(
                "weblate.billing.models.refresh_libre_warning",
                wraps=refresh_libre_warning,
            ) as refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            project_removal.run(project.pk, self.user.pk, backup=False)
        refresh.assert_called_once_with(self.billing.pk, connection.alias)
        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_warned_at)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_warning_refresh_on_component_move(self) -> None:
        self.use_libre_plan()
        project = self.add_project()
        component = self.add_component(project, "first")
        destination = Project.objects.create(name="Destination", slug="destination")
        other = Billing.objects.create(plan=self.plan)
        other.add_project(destination)
        other.libre_cleanup_empty_since = timezone.now() - timedelta(days=91)
        other.save(update_fields=["libre_cleanup_empty_since"], skip_limits=True)
        self.set_alert_timestamp(
            component, "MissingLicense", timezone.now() - timedelta(days=91)
        )
        libre_cleanup_check()
        for billing in (self.billing, other):
            billing.refresh_from_db()
            self.assertIsNotNone(billing.libre_cleanup_warned_at)
        component = Component.objects.get(pk=component.pk)
        component.project = destination
        with (
            acting_user_context(self.user),
            patch.object(Component, "after_save"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            component.save(update_fields=["project"])
        for billing in (self.billing, other):
            billing.refresh_from_db()
            self.assertIsNone(billing.libre_cleanup_warned_at)
        self.assertIsNone(other.libre_cleanup_empty_since)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_cleanup_billing_scope(self) -> None:
        project = self.add_project()
        libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_empty_since)
        self.assertFalse(project.libre_cleanup_alerts)
        self.plan.price = 0
        self.plan.save(update_fields=["price"])
        libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNone(self.billing.libre_cleanup_empty_since)
        self.assertFalse(Project.objects.get(pk=project.pk).libre_cleanup_alerts)
        # A free plan qualifies regardless of its slug.
        self.plan.yearly_price = 0
        self.plan.save(update_fields=["yearly_price"])
        libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNotNone(self.billing.libre_cleanup_empty_since)
        self.add_project()
        libre_cleanup_check()
        self.refresh_from_db()
        self.assertIsNotNone(self.billing.libre_cleanup_empty_since)
        self.assertTrue(Project.objects.get(pk=project.pk).libre_cleanup_alerts)
        other = Billing.objects.create(plan=self.plan)
        now = timezone.now()
        Billing.objects.filter(pk__in=[other.pk, self.billing.pk]).update(
            libre_cleanup_warned_at=now, libre_cleanup_empty_since=now
        )
        with acting_user_context(self.user):
            other.transfer_project(project)
        for bill in (self.billing, other):
            cancellation = bill.billinglog_set.get(
                event=BillingEvent.LIBRE_CLEANUP_CANCELED
            )
            self.assertEqual(cancellation.user, self.user)
        self.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(other.libre_cleanup_warned_at)
        self.assertIsNone(self.billing.libre_cleanup_warned_at)
        libre_cleanup_check()
        other.refresh_from_db()
        self.assertIsNotNone(other.libre_cleanup_empty_since)
        merge_billings(self.billing, other, self.user)
        other.refresh_from_db()
        self.assertIsNone(other.libre_cleanup_empty_since)

    def test_view_billing(self) -> None:
        project = Project.objects.create(
            name="Public billing project", slug="public-billing"
        )
        self.billing.add_project(project)
        # Not authenticated
        response = self.client.get(reverse("billing"))
        self.assertEqual(302, response.status_code)

        # Random user
        User.objects.create_user("foo", "foo@example.org", "bar")
        self.client.login(username="foo", password="bar")
        response = self.client.get(reverse("billing"))
        self.assertNotContains(response, "Current plan")

        # Owner
        self.client.login(username=self.user.username, password="testpassword")
        response = self.client.get(reverse("billing"), follow=True)
        self.assertRedirects(response, self.billing.get_absolute_url())
        self.assertContains(response, "Current plan")
        self.assertNotContains(response, "Audit log")

        # Admin
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("billing"))
        self.assertContains(response, "Workspace")
        self.assertContains(
            response,
            f'<a href="{self.billing.workspace.get_absolute_url()}">{project.name}</a>',
        )
        response = self.client.get(self.billing.get_absolute_url())
        self.assertContains(response, "Audit log")

    def test_used_progress_fixed_widths(self) -> None:
        for context, expected_class in (
            ({"total": 0, "used": 0, "max": 0}, "progress-bar-success"),
            ({"total": 100, "used": 101, "max": 50}, "progress-bar-danger"),
            ({"total": 100, "used": 101, "max": 200}, "progress-bar-warning"),
        ):
            with self.subTest(expected_class=expected_class):
                content = render_to_string("billing/used.html", context)
                document = html.fromstring(f"<table><tr>{content}</tr></table>")
                bars = document.xpath(
                    '//div[contains(concat(" ", normalize-space(@class), " "), '
                    '" progress-bar ")]'
                )
                self.assertEqual(len(bars), 1)
                classes = bars[0].get("class").split()
                self.assertIn(expected_class, classes)
                self.assertIn("w-100", classes)
                self.assertIsNone(bars[0].get("style"))

    def test_payment_log_details_display(self) -> None:
        log = self.billing.billinglog_set.create(
            event=BillingEvent.PAYMENT_REJECTED,
            summary="Payment rejected",
            details=get_payment_log_details(
                "payment-1",
                self.plan,
                "y",
                automatic=False,
                outcome="rejected",
                reason='<script>alert("x")</script>\nCard declined',
            ),
            user=self.user,
        )

        self.assertEqual(log.details["outcome"], "rejected")
        self.assertEqual(
            log.details["reason"], '<script>alert("x")</script> Card declined'
        )
        display = str(log.get_details_display())
        self.assertIn("payment-1", display)
        self.assertIn("yearly", display)
        self.assertIn("&lt;script&gt;", display)
        self.assertNotIn("<script>", display)

    def test_admin_termination_recurring_actor(self) -> None:
        self.billing.payment = {"recurring": "original"}
        self.billing.save(update_fields=["payment"])
        request = RequestFactory().post("/")
        request.user = self.user
        self.billing.state = Billing.STATE_TERMINATED

        with acting_user_context(None):
            BillingAdmin(Billing, admin.site).save_model(
                request, self.billing, form=None, change=True
            )

        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertEqual(log.user, self.user)

    def test_admin_plan_change(self) -> None:
        new_plan = Plan.objects.create(
            name="Admin plan", slug="admin-plan", price=29, yearly_price=299
        )
        request = RequestFactory().post("/")
        request.user = self.user
        self.billing.plan = new_plan

        BillingAdmin(Billing, admin.site).save_model(
            request, self.billing, form=None, change=True
        )

        log = self.billing.billinglog_set.get(event=BillingEvent.PLAN_CHANGED)
        self.assertEqual(log.user, self.user)
        self.assertEqual(log.details["old_plan"]["id"], self.plan.pk)
        self.assertEqual(log.details["new_plan"]["id"], new_plan.pk)

        self.billing.customer_name = "Updated customer"
        BillingAdmin(Billing, admin.site).save_model(
            request, self.billing, form=None, change=True
        )
        self.assertEqual(
            self.billing.billinglog_set.filter(event=BillingEvent.PLAN_CHANGED).count(),
            1,
        )

    def test_customer_name(self) -> None:
        self.client.login(username=self.user.username, password="testpassword")
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        response = self.client.get(billing_url)
        self.assertNotContains(response, "Customer name")

        self.billing.customer_name = "Acme Billing LLC"
        workspace_id = self.billing.workspace_id
        self.billing.save(update_fields=["customer_name"])
        self.assertEqual(str(self.billing), f"Acme Billing LLC ({self.plan})")
        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace_id, workspace_id)
        self.assertEqual(self.billing.workspace.name, "Acme Billing LLC")

        response = self.client.get(billing_url)
        self.assertContains(response, "Customer name")
        self.assertContains(response, "Acme Billing LLC")

        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("billing"))
        self.assertContains(response, "Customer")
        self.assertContains(response, "Acme Billing LLC")

    def test_detail_breadcrumbs_include_workspace(self) -> None:
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.get(
            reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )

        self.assertContains(response, self.billing.workspace.get_absolute_url())
        self.assertContains(response, str(self.billing.workspace))
        self.assertNotContains(
            response,
            f'<a href="{reverse("profile")}">Your profile</a>',
            html=True,
            status_code=200,
        )
        self.assertNotContains(
            response,
            f'<a href="{reverse("billing")}">Billing</a>',
            html=True,
            status_code=200,
        )

    def test_detail_admin_link_is_button(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        self.client.login(username=self.user.username, password="testpassword")
        admin_url = reverse("admin:billing_billing_change", args=(self.billing.pk,))

        response = self.client.get(
            reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )

        self.assertContains(response, admin_url)
        self.assertContains(response, "Open in Django admin")
        self.assertContains(response, "btn btn-info")
        self.assertNotContains(response, 'title="Django admin"', status_code=200)
        self.assertNotContains(response, "cog.svg", status_code=200)

    def test_detail_prefetches_project_flags(self) -> None:
        projects = [self.add_project() for _unused in range(3)]
        self.add_component(projects[1], "000001")
        locked_component = self.add_component(projects[2], "000002")
        Component.objects.filter(pk=locked_component.pk).update(locked=True)
        self.client.login(username=self.user.username, password="testpassword")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.billing.get_absolute_url())

        rendered_projects = response.context["billing"].all_projects
        self.assertCountEqual(rendered_projects, projects)
        for project in rendered_projects:
            self.assertIn("has_alerts", project.__dict__)
            self.assertIn("locked", project.__dict__)
        self.assertFalse(rendered_projects[0].locked)
        self.assertFalse(rendered_projects[1].locked)
        self.assertTrue(rendered_projects[2].locked)

        component_lock_count_queries = [
            query["sql"]
            for query in queries.captured_queries
            if "COUNT(" in query["sql"] and '"trans_component"."locked"' in query["sql"]
        ]
        self.assertEqual(component_lock_count_queries, [])

    def test_detail_prefetches_invoices(self) -> None:
        Invoice.objects.create(
            billing=self.billing,
            start=self.invoice.start - timedelta(days=2),
            end=self.invoice.start - timedelta(days=1),
            amount=20,
            ref="00001",
        )
        self.client.login(username=self.user.username, password="testpassword")

        with (
            patch("weblate.billing.models.os.path.exists", return_value=False),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(self.billing.get_absolute_url())

        invoice_filename = self.invoice.filename
        assert invoice_filename is not None
        self.assertContains(response, invoice_filename)
        self.assertContains(
            response, reverse("invoice-download", kwargs={"pk": self.invoice.pk})
        )
        invoice_queries = [
            query["sql"]
            for query in queries.captured_queries
            if '"billing_invoice"' in query["sql"]
        ]
        self.assertEqual(len(invoice_queries), 1)

    def test_detail_prefetches_audit_log_users(self) -> None:
        users = [create_another_user(str(index)) for index in range(3)]
        for user in users:
            self.billing.billinglog_set.create(
                event=BillingEvent.EMAIL,
                summary="Test audit event",
                user=user,
            )
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.login(username=self.user.username, password="testpassword")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.billing.get_absolute_url())

        logs = list(response.context["billing_logs"])
        self.assertTrue(
            {user.pk for user in users}.issubset({log.user_id for log in logs})
        )
        # ruff: ignore[private-member-access]
        self.assertTrue(all("user" in log._state.fields_cache for log in logs))
        log_queries = [
            query["sql"]
            for query in queries.captured_queries
            if '"billing_billinglog"' in query["sql"]
        ]
        self.assertEqual(len(log_queries), 1)
        self.assertIn('JOIN "weblate_auth_user"', log_queries[0])

    def test_billing_logs_pagination(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        self.billing.billinglog_set.all().delete()
        timestamp = timezone.now()
        logs = [
            self.billing.billinglog_set.create(
                event=BillingEvent.EMAIL,
                summary=f"Audit entry {index}",
                timestamp=timestamp,
                user=self.user,
            )
            for index in range(25)
        ]
        other = Billing.objects.create(plan=self.plan)
        other.billinglog_set.create(
            event=BillingEvent.EMAIL, summary="Other billing entry"
        )
        logs_url = reverse("billing-logs", kwargs={"pk": self.billing.pk})

        response = self.client.get(self.billing.get_absolute_url())
        self.assertContains(response, f'href="{logs_url}"')
        footer_links = html.fromstring(response.content).xpath(
            '//div[contains(@class, "card-footer")]/a[@href=$url]', url=logs_url
        )
        self.assertEqual(len(footer_links), 1)
        self.assertEqual(list(response.context["billing_logs"]), logs[:4:-1])

        response = self.client.get(logs_url)
        self.assertEqual(list(response.context["billing_logs"]), logs[:4:-1])
        self.assertContains(response, 'rel="next"')
        self.assertNotContains(response, "Other billing entry")
        self.assertContains(response, f'href="{self.billing.get_absolute_url()}"')
        self.assertContains(
            response, f'href="{self.billing.workspace.get_absolute_url()}"'
        )

        response = self.client.get(logs_url, {"page": 2})
        self.assertEqual(list(response.context["billing_logs"]), logs[4::-1])
        self.assertContains(response, "Audit entry 0")
        self.assertNotContains(response, "Other billing entry")

        # Timestamp ordering takes precedence over the primary-key tie breaker.
        oldest = logs[-1]
        oldest.timestamp = timestamp - timedelta(days=1)
        oldest.save(update_fields=["timestamp"])
        response = self.client.get(logs_url, {"page": 2})
        self.assertEqual(list(response.context["billing_logs"])[-1], oldest)

    def test_billing_logs_page_parameters(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        self.billing.billinglog_set.all().delete()
        for index in range(25):
            self.billing.billinglog_set.create(
                event=BillingEvent.EMAIL, summary=f"Audit entry {index}"
            )
        logs_url = reverse("billing-logs", kwargs={"pk": self.billing.pk})
        for params, page, limit in (
            ({"page": "invalid", "limit": "invalid"}, 1, 20),
            ({"page": -1, "limit": -1}, 1, 10),
            ({"page": 999}, 2, 20),
            ({"limit": 9999}, 1, 2000),
            ({"page": 2, "limit": 10}, 2, 10),
        ):
            with self.subTest(params=params):
                response = self.client.get(logs_url, params)
                self.assertEqual(response.status_code, 200)
                billing_logs = response.context["billing_logs"]
                self.assertEqual(billing_logs.number, page)
                self.assertEqual(billing_logs.paginator.per_page, limit)

    def test_billing_logs_permissions(self) -> None:
        logs_url = reverse("billing-logs", kwargs={"pk": self.billing.pk})
        response = self.client.get(logs_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response["Location"])

        self.client.force_login(self.user)
        self.assertEqual(self.client.get(logs_url).status_code, 403)
        self.assertNotContains(
            self.client.get(self.billing.get_absolute_url()), logs_url
        )

        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.assertEqual(self.client.get(logs_url).status_code, 200)
        with patch.object(User, "has_perm", return_value=False):
            self.assertEqual(self.client.get(logs_url).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("billing-logs", kwargs={"pk": 0})).status_code,
            404,
        )
        self.assertEqual(self.client.post(logs_url).status_code, 405)

    def test_billing_logs_empty(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        self.billing.billinglog_set.all().delete()
        logs_url = reverse("billing-logs", kwargs={"pk": self.billing.pk})
        for url in (logs_url, self.billing.get_absolute_url()):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, "No audit log entries found.")
                if url != logs_url:
                    self.assertContains(response, f'href="{logs_url}"')

    def test_billing_logs_details_and_users(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        users = [create_another_user(str(index)) for index in range(3)]
        for user in users:
            self.billing.billinglog_set.create(
                event=BillingEvent.EMAIL,
                summary="Test audit event <script>",
                user=user,
                details={"backup_filename": "billing backups/test.zip"},
            )
        logs_url = reverse("billing-logs", kwargs={"pk": self.billing.pk})
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(logs_url)

        self.assertContains(response, "Test audit event &lt;script&gt;")
        self.assertContains(
            response,
            f"{reverse('restore_backup')}?path=billing%20backups/test.zip",
        )
        logs = list(response.context["billing_logs"])
        self.assertTrue(
            {user.pk for user in users}.issubset({log.user_id for log in logs})
        )
        # ruff: ignore[private-member-access]
        self.assertTrue(all("user" in log._state.fields_cache for log in logs))
        log_queries = [
            query["sql"]
            for query in queries.captured_queries
            if '"billing_billinglog"' in query["sql"]
        ]
        self.assertEqual(len(log_queries), 2)
        self.assertTrue(any('JOIN "weblate_auth_user"' in sql for sql in log_queries))

    def test_can_terminate(self) -> None:
        self.assertTrue(self.billing.can_terminate)

        self.billing.state = Billing.STATE_TRIAL
        self.billing.save(skip_limits=True)
        self.assertTrue(self.billing.can_terminate)

        self.billing.state = Billing.STATE_TERMINATED
        self.billing.save(skip_limits=True)
        self.assertFalse(self.billing.can_terminate)

        self.billing.state = Billing.STATE_ACTIVE
        self.billing.save(skip_limits=True)
        self.add_project()
        self.assertFalse(self.billing.can_terminate)

    def test_termination_button(self) -> None:
        self.client.login(username=self.user.username, password="testpassword")
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        response = self.client.get(billing_url)
        terminate = html.fromstring(response.content).xpath(
            '//button[@name="terminate"]'
        )
        self.assertEqual(len(terminate), 1)
        self.assertNotIn("disabled", terminate[0].attrib)

        self.add_project()
        response = self.client.get(billing_url)
        terminate = html.fromstring(response.content).xpath(
            '//button[@name="terminate"]'
        )
        self.assertEqual(len(terminate), 1)
        self.assertIn("disabled", terminate[0].attrib)
        self.assertContains(
            response, "To terminate billing you have to remove all projects first."
        )

    def test_terminate(self) -> None:
        workspace_editor = create_another_user(suffix="-editor")
        workspace_edit = Role.objects.create(name="Terminate billing")
        workspace_edit.permissions.add(
            Permission.objects.get(codename="workspace.edit")
        )
        workspace_editors = Group.objects.create(
            name="Billing editors",
            defining_workspace=self.billing.workspace,
        )
        workspace_editors.roles.add(workspace_edit)
        workspace_editor.add_team(None, workspace_editors)
        self.billing.expiry = timezone.now()
        self.billing.removal = timezone.now() + timedelta(days=1)
        self.billing.payment = {"all": ["original"], "recurring": "original"}
        self.billing.inactive_recurring_disable = timezone.now()
        self.billing.save(skip_limits=True)
        self.client.login(username=workspace_editor.username, password="testpassword")
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        response = self.client.post(billing_url, {"terminate": self.billing.pk})

        self.assertRedirects(response, billing_url)
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TERMINATED)
        self.assertIsNone(self.billing.expiry)
        self.assertIsNone(self.billing.removal)
        log = self.billing.billinglog_set.get(event=BillingEvent.TERMINATED)
        self.assertEqual(log.user, workspace_editor)

        self.assertEqual(self.billing.payment, {"all": ["original"]})
        self.assertIsNone(self.billing.inactive_recurring_disable)
        disabled = self.billing.billinglog_set.get(
            event=BillingEvent.DISABLED_RECURRING
        )
        self.assertEqual(disabled.user, workspace_editor)
        response = self.client.get(billing_url)
        self.assertNotContains(response, "Recurring payment")
        self.assertNotContains(response, "Terminate recurring payment")

    def test_terminated_recurring_state_save(self) -> None:
        self.billing.payment = {"recurring": "original"}
        self.billing.inactive_recurring_notification = timezone.now()
        self.billing.save()
        self.billing.state = Billing.STATE_TERMINATED
        with acting_user_context(None):
            self.billing.save(update_fields=["state"])
        self.refresh_from_db()
        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertEqual(log.user, InternalBot.ALERTS.get_user())
        self.assertEqual(self.billing.payment, {})
        self.assertIsNone(self.billing.inactive_recurring_notification)
        self.billing.state = Billing.STATE_ACTIVE
        self.billing.save(update_fields=["state"])
        self.refresh_from_db()
        self.assertNotIn("recurring", self.billing.payment)

    def test_terminated_recurring_migration(self) -> None:
        migration = importlib.import_module(
            "weblate.billing.migrations.0019_disable_terminated_recurring"
        )
        bot = InternalBot.ALERTS.get_user()
        history = {"all": ["original"], "other": "keep"}
        payment = {**history, "recurring": "original"}
        active = Billing.objects.create(
            plan=self.plan, state=Billing.STATE_ACTIVE, payment=payment
        )
        trial = Billing.objects.create(
            plan=self.plan, state=Billing.STATE_TRIAL, payment=payment
        )
        Billing.objects.filter(pk=self.billing.pk).update(
            state=Billing.STATE_TERMINATED,
            payment=payment,
            inactive_recurring_disable=timezone.now(),
        )
        migration.disable_terminated_recurring(apps, None)
        migration.disable_terminated_recurring(apps, None)
        self.refresh_from_db()
        self.assertEqual(self.billing.payment, history)
        self.assertIsNone(self.billing.inactive_recurring_disable)
        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertEqual(log.user, bot)
        for billing in (active, trial):
            billing.refresh_from_db()
            self.assertEqual(billing.payment, payment)

    def test_terminated_recurring_migration_creates_bot_only_when_needed(self) -> None:
        migration = importlib.import_module(
            "weblate.billing.migrations.0019_disable_terminated_recurring"
        )
        alerts = User.objects.filter(username="weblate:alerts")
        alerts.update(username="previous-alerts-bot")
        migration.disable_terminated_recurring(apps, None)
        self.assertFalse(alerts.exists())

        Billing.objects.filter(pk=self.billing.pk).update(
            state=Billing.STATE_TERMINATED, payment={"recurring": "original"}
        )
        migration.disable_terminated_recurring(apps, None)

        bot = alerts.get()
        self.assertTrue(bot.is_bot)
        self.assertFalse(bot.is_active)
        self.assertFalse(bot.has_usable_password())
        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertEqual(log.user, bot)

    def test_terminate_with_projects(self) -> None:
        self.add_project()
        removal = timezone.now() + timedelta(days=1)
        self.billing.removal = removal
        self.billing.save(skip_limits=True)
        self.client.login(username=self.user.username, password="testpassword")
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        response = self.client.post(billing_url, {"terminate": self.billing.pk})

        self.assertRedirects(response, billing_url)
        response_messages = [
            str(message) for message in get_messages(response.wsgi_request)
        ]
        self.assertEqual(
            response_messages,
            ["To terminate billing you have to remove all projects first."],
        )
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertEqual(self.billing.removal, removal)
        self.assertFalse(
            self.billing.billinglog_set.filter(event=BillingEvent.TERMINATED).exists()
        )

    def test_disable_recurring(self) -> None:
        self.billing.payment = {"recurring": "processor-token"}
        self.billing.inactive_recurring_notification = timezone.now()
        self.billing.inactive_recurring_disable = timezone.now() + timedelta(days=1)
        self.billing.save(
            update_fields=[
                "payment",
                "inactive_recurring_notification",
                "inactive_recurring_disable",
            ]
        )
        self.client.login(username=self.user.username, password="testpassword")
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        response = self.client.post(billing_url, {"recurring": self.billing.pk})

        self.assertRedirects(response, billing_url)
        self.refresh_from_db()
        self.assertNotIn("recurring", self.billing.payment)
        for field in Billing.INACTIVE_RECURRING_FIELDS:
            self.assertIsNone(getattr(self.billing, field))
        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertEqual(log.user, self.user)

    def test_billing_actions_require_access(self) -> None:
        other_user = create_another_user()
        self.billing.payment = {"recurring": "processor-token"}
        self.billing.save(update_fields=["payment"])
        self.client.login(username=other_user.username, password="testpassword")
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        for post in (
            {"recurring": self.billing.pk},
            {"terminate": self.billing.pk},
        ):
            with self.subTest(post=post):
                response = self.client.post(billing_url, post)
                self.assertEqual(response.status_code, 403)

        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertIn("recurring", self.billing.payment)
        self.assertFalse(
            self.billing.billinglog_set.filter(
                event__in=[
                    BillingEvent.DISABLED_RECURRING,
                    BillingEvent.TERMINATED,
                ]
            ).exists()
        )

    @override_settings(OFFER_HOSTING=True)
    def test_billing_overview_shows_component_alerts(self) -> None:
        self.plan.price = 0
        self.plan.save(update_fields=["price"])
        project = self.add_project()
        project.web = "https://example.org/"
        project.access_control = Project.ACCESS_PUBLIC
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["web", "access_control"])
        component = self.add_component(project, "000000")
        Component.objects.filter(pk=component.pk).update(
            license="GPL-3.0-or-later", inherit_license=False
        )
        component.add_alert("BillingLimit")
        component.add_alert("MissingTranslationInstructions")
        component.add_alert("RecommendedXgettextAddon")
        component.alert_set.filter(name="MissingTranslationInstructions").update(
            dismissed_at=timezone.now()
        )

        self.assertEqual(
            [item.alert.name for item in get_component_billing_alerts(component)],
            [
                "BillingLimit",
                "MissingTranslationInstructions",
                "RecommendedXgettextAddon",
            ],
        )

        self.refresh_from_db()
        self.assertTrue(self.billing.valid_libre)

        verbose = MissingTranslationInstructions.verbose
        MissingTranslationInstructions.verbose = "<strong>Escaped alert</strong>"
        self.client.login(username=self.user.username, password="testpassword")
        try:
            response = self.client.get(self.billing.get_absolute_url())
        finally:
            MissingTranslationInstructions.verbose = verbose

        self.assertContains(response, "Your billing plan has exceeded its limits.")
        self.assertContains(response, "&lt;strong&gt;Escaped alert&lt;/strong&gt;")
        self.assertNotContains(response, "<strong>Escaped alert</strong>")
        self.assertContains(response, "Enable add-on:")
        self.assertContains(response, "<br />")
        self.assertContains(response, f"{component.get_absolute_url()}?alerts=1#alerts")
        self.assertContains(response, "dismissed")

    @override_settings(OFFER_HOSTING=True)
    def test_no_libre_alert_omits_component_alerts(self) -> None:
        self.plan.price = 0
        self.plan.save(update_fields=["price"])
        project = self.add_project()
        project.web = "https://example.org/"
        project.access_control = Project.ACCESS_PUBLIC
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["web", "access_control"])
        component = self.add_component(project, "000000")
        Component.objects.filter(pk=component.pk).update(
            license="GPL-3.0-or-later", inherit_license=False
        )
        component.add_alert("BillingLimit")

        content = render_to_string(
            "trans/alert/nolibreconditions.html",
            {"component": component, "user": self.user},
        )

        self.assertIn(
            "This project does no longer fit into Libre hosting conditions.", content
        )
        self.assertNotIn("Your billing plan has exceeded its limits.", content)
        self.assertNotIn(f"{component.get_absolute_url()}?alerts=1#alerts", content)

    @override_settings(OFFER_HOSTING=True)
    def test_libre_checklist_redacts_repository_credentials(self) -> None:
        self.plan.price = 0
        self.plan.save(update_fields=["price"])
        project = self.add_project()
        project.web = "https://example.org/"
        project.access_control = Project.ACCESS_PUBLIC
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["web", "access_control"])
        token = "test-repository-token"
        component = self.add_component(
            project,
            "000000",
            repo=f"https://owner:{token}@example.org/repo.git",
        )
        component.add_alert("NoLibreConditions")
        self.refresh_from_db()

        check = next(
            item
            for item in self.billing.libre_component_checklist_without_alerts
            if item.component.pk == component.pk
        )
        safe_link = (
            '<a href="https://example.org/repo.git">https://example.org/repo.git</a>'
        )
        self.assertIn(safe_link, str(check.repository_url))
        self.assertNotIn(token, str(check))

        outsider = create_another_user()
        alert = render_to_string(
            "trans/alert/nolibreconditions.html",
            {"component": component, "user": outsider},
        )
        self.assertIn(safe_link, alert)
        self.assertNotIn(token, alert)

        self.client.force_login(outsider)
        response = self.client.get(component.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, token)

    @override_settings(OFFER_HOSTING=True)
    def test_no_libre_alert_hides_inaccessible_objects(self) -> None:
        self.plan.price = 0
        self.plan.change_access_control = False
        self.plan.save(update_fields=["price", "change_access_control"])
        project = self.add_project()
        private = self.add_project()
        Project.objects.filter(pk=project.pk).update(
            access_control=Project.ACCESS_PUBLIC
        )
        Project.objects.filter(pk=private.pk).update(
            name="Hidden project",
            web="https://hidden.example.org/",
            access_control=Project.ACCESS_PRIVATE,
        )
        component = self.add_component(project, "000000")
        restricted = self.add_component(
            project, "000001", repo="https://example.org/secret.git"
        )
        hidden = self.add_component(
            private, "000002", repo="https://example.org/hidden.git"
        )
        Component.objects.filter(pk=restricted.pk).update(
            name="Secret component", restricted=True
        )
        Component.objects.filter(pk=hidden.pk).update(name="Hidden component")
        component = Component.objects.get(pk=component.pk)
        leaks = (
            "Hidden project",
            "https://hidden.example.org/",
            "Secret component",
            "https://example.org/secret.git",
            "Hidden component",
            "https://example.org/hidden.git",
            private.get_absolute_url(),
            restricted.get_absolute_url(),
            hidden.get_absolute_url(),
        )

        content = render_to_string(
            "trans/alert/nolibreconditions.html",
            {"component": component, "user": create_another_user()},
        )
        self.assertIn(component.get_absolute_url(), content)
        self.assertNotIn("Only public projects are allowed", content)
        self.assertNotIn(
            "Restricted components are not allowed by this billing plan.", content
        )
        for leak in leaks:
            self.assertNotIn(leak, content)

        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        content = render_to_string(
            "trans/alert/nolibreconditions.html",
            {"component": component, "user": self.user},
        )
        self.assertIn("Only public projects are allowed", content)
        self.assertIn(
            "Restricted components are not allowed by this billing plan.", content
        )
        for leak in leaks:
            self.assertIn(leak, content)

    @override_settings(OFFER_HOSTING=True)
    def test_billing_overview_compacts_component_checklist(self) -> None:
        self.plan.price = 0
        self.plan.save(update_fields=["price"])
        project = self.add_project()
        project.web = "https://example.org/"
        project.access_control = Project.ACCESS_PUBLIC
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["web", "access_control"])
        passing_component = self.add_component(project, "000000")
        Component.objects.filter(pk=passing_component.pk).update(
            license="GPL-3.0-or-later", inherit_license=False
        )
        Component.objects.filter(pk=passing_component.pk).update(
            agreement="Contributor agreement", inherit_agreement=False
        )
        self.add_component(project, "000001")

        self.refresh_from_db()
        self.client.login(username=self.user.username, password="testpassword")
        response = self.client.get(self.billing.get_absolute_url())
        content = response.content.decode()

        self.assertContains(response, "Missing license")
        self.assertContains(
            response, '<span class="badge text-bg-danger">Missing license</span>'
        )
        self.assertContains(response, "Contributor license agreement")
        self.assertNotIn('data-bs-target="#libre-check-', content)
        self.assertNotIn("libre-check-", content)

    def test_libre_checklist_access_control(self) -> None:
        project = self.add_project()
        project.web = "https://example.org/"
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["web"])
        component = self.add_component(project, "000000")
        Component.objects.filter(pk=component.pk).update(
            license="GPL-3.0-or-later", inherit_license=False
        )

        for change_access_control in (False, True):
            self.plan.change_access_control = change_access_control
            self.plan.save(update_fields=["change_access_control"])
            for access_control, _label in Project.ACCESS_CHOICES:
                with self.subTest(
                    change_access_control=change_access_control,
                    access_control=access_control,
                ):
                    project.access_control = access_control
                    project.save(update_fields=["access_control"])
                    self.refresh_from_db()
                    expected = (
                        access_control == Project.ACCESS_PUBLIC or change_access_control
                    )
                    self.assertEqual(self.billing.valid_libre, expected)
                    self.assertEqual(self.billing.valid_libre_without_alerts, expected)
                    for checklist in (
                        self.billing.libre_checklist,
                        self.billing.libre_checklist_without_alerts,
                    ):
                        self.assertEqual(
                            "Only public projects are allowed"
                            in [str(check) for check in checklist],
                            not expected,
                        )

    def test_libre_checklist_reports_existing_restricted_components(self) -> None:
        project = self.add_project()
        Project.objects.filter(pk=project.pk).update(
            access_control=Project.ACCESS_PUBLIC, web="https://example.org/"
        )
        component = self.add_component(project, "000000")
        Component.objects.filter(pk=component.pk).update(
            license="GPL-3.0-or-later", inherit_license=False, restricted=True
        )
        self.plan.change_access_control = False
        self.plan.save(update_fields=["change_access_control"])
        self.refresh_from_db()
        self.assertFalse(self.billing.valid_libre)
        self.assertFalse(self.billing.valid_libre_without_alerts)
        self.assertIn(
            "Restricted components are not allowed by this billing plan.",
            [str(check) for check in self.billing.libre_checklist],
        )
        component.refresh_from_db()
        self.assertTrue(component.restricted)
        self.plan.change_access_control = True
        self.plan.save(update_fields=["change_access_control"])
        self.refresh_from_db()
        self.assertTrue(self.billing.valid_libre)

    def test_libre_checklist_translation_without_count_placeholder(self) -> None:
        project = self.add_project()
        self.add_component(project, "000000")

        with translation.override("he"):
            messages = [str(check) for check in self.billing.libre_general_checklist]

        self.assertIn("מכיל רכיב אחד", messages)

    @override_settings(BILLING_GRACE_PERIOD=15)
    def test_external_payment_validity(self) -> None:
        now = timezone.now()
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        with patch("weblate.billing.models.timezone.now", return_value=now):
            for delta, grace_valid, immediately_valid in (
                (timedelta(days=1), True, True),
                (timedelta(), True, True),
                (-timedelta(microseconds=1), True, False),
                (-timedelta(days=15), True, False),
                (-timedelta(days=15, microseconds=1), False, False),
            ):
                with self.subTest(delta=delta):
                    self.billing.external_paid_until = now + delta
                    # External validity must never consult local invoices.
                    with self.assertNumQueries(0):
                        self.assertEqual(
                            self.billing.check_payment_status(), grace_valid
                        )
                        self.assertEqual(
                            self.billing.check_payment_status(now=True),
                            immediately_valid,
                        )
            self.billing.external_paid_until = None
            self.assertFalse(self.billing.check_payment_status())
            self.assertFalse(self.billing.check_payment_status(now=True))

    def test_external_payment_mode_switches(self) -> None:
        plan_id = self.billing.plan_id
        workspace_id = self.billing.workspace_id
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.LOCAL)
        self.assertTrue(self.billing.check_payment_status(now=True))

        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.save(update_fields=["payment_mode"])
        self.refresh_from_db()
        self.assertFalse(self.billing.paid)

        until = timezone.now() + timedelta(days=30)
        self.billing.external_paid_until = until
        self.billing.save(update_fields=["external_paid_until"])
        self.refresh_from_db()
        self.assertTrue(self.billing.paid)

        # Shortening and clearing validity immediately recalculate persisted status.
        for shortened_until in (timezone.now() - timedelta(days=60), None):
            self.billing.external_paid_until = shortened_until
            self.billing.save(update_fields=["external_paid_until"])
            self.refresh_from_db()
            self.assertFalse(self.billing.paid)

        self.billing.payment_mode = Billing.PaymentMode.LOCAL
        self.billing.save(update_fields=["payment_mode"])
        self.refresh_from_db()
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.plan_id, plan_id)
        self.assertEqual(self.billing.workspace_id, workspace_id)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertEqual(self.billing.get_last_invoice_object(), self.invoice)

        # A stored external entitlement has no effect on local billing.
        self.billing.external_paid_until = timezone.now() + timedelta(days=60)
        self.billing.save(update_fields=["external_paid_until"])
        self.invoice.refresh_from_db()
        self.invoice.end -= timedelta(days=90)
        self.invoice.save()
        self.refresh_from_db()
        self.assertFalse(self.billing.paid)
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.save(update_fields=["payment_mode"])
        self.refresh_from_db()
        self.assertTrue(self.billing.paid)

    def test_external_payment_invoice_does_not_renew(self) -> None:
        # Keep the invoice's cached local billing while switching another instance.
        billing = Billing.objects.get(pk=self.billing.pk)
        billing.payment_mode = Billing.PaymentMode.EXTERNAL
        billing.save(update_fields=["payment_mode"])
        self.invoice.end += timedelta(days=365)
        self.invoice.save()
        self.refresh_from_db()
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.EXTERNAL)
        self.assertFalse(self.billing.paid)
        self.assertIsNone(self.billing.external_paid_until)

        Invoice.objects.create(
            billing=self.billing,
            start=timezone.now().date(),
            end=timezone.now().date() + timedelta(days=730),
            amount=10,
        )
        self.refresh_from_db()
        self.assertFalse(self.billing.paid)
        self.assertIsNone(self.billing.external_paid_until)

    def test_external_payment_creation(self) -> None:
        for until, paid in (
            (None, False),
            (timezone.now() - timedelta(days=60), False),
            (timezone.now() + timedelta(days=60), True),
        ):
            with self.subTest(until=until):
                billing = Billing.objects.create(
                    plan=self.plan,
                    payment_mode=Billing.PaymentMode.EXTERNAL,
                    external_paid_until=until,
                )
                billing.refresh_from_db()
                self.assertEqual(billing.paid, paid)
                self.assertFalse(billing.invoice_set.exists())

    def test_external_payment_free_and_trial(self) -> None:
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.state = Billing.STATE_TRIAL
        self.billing.save()
        self.test_trial()
        self.billing.state = Billing.STATE_ACTIVE
        self.plan.price = 0
        self.plan.yearly_price = 0
        self.plan.save()
        self.billing.save()
        self.refresh_from_db()
        self.assertTrue(self.billing.paid)
        self.assertTrue(self.billing.check_payment_status(now=True))

    def test_external_payment_limits(self) -> None:
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.external_paid_until = timezone.now() + timedelta(days=30)
        self.billing.save()
        self.test_limit_projects()
        self.assertTrue(self.billing.paid)

    @override_settings(EMAIL_SUBJECT_PREFIX="", BILLING_GRACE_PERIOD=15)
    def test_external_payment_expiry(self) -> None:
        self.add_project()
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        for days, paid, scheduled, notifications in (
            (1, True, False, 0),
            (-1, True, False, 1),
            (-30, False, True, 1),
        ):
            with self.subTest(days=days):
                mail.outbox.clear()
                self.billing.external_paid_until = timezone.now() + timedelta(days=days)
                self.billing.save(update_fields=["payment_mode", "external_paid_until"])
                billing_check()
                schedule_removal()
                notify_expired()
                perform_removal()
                self.refresh_from_db()
                self.assertEqual(self.billing.paid, paid)
                self.assertEqual(
                    Billing.objects.get_valid().filter(pk=self.billing.pk).exists(),
                    paid,
                )
                self.assertEqual(self.billing.removal is not None, scheduled)
                self.assertEqual(len(mail.outbox), notifications)
                self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
                self.assertEqual(self.billing.count_projects, 1)

        self.billing.removal = timezone.now() - timedelta(days=1)
        self.billing.save(update_fields=["removal"])
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TERMINATED)
        self.assertEqual(self.billing.count_projects, 0)

    def test_external_billing_hides_local_checkout(self) -> None:
        self.add_project()
        for state in (
            Billing.STATE_ACTIVE,
            Billing.STATE_TRIAL,
            Billing.STATE_TERMINATED,
        ):
            with self.subTest(state=state):
                self.billing.state = state
                self.billing.payment_mode = Billing.PaymentMode.LOCAL
                self.assertTrue(self.billing.can_be_paid)
                self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
                self.assertFalse(self.billing.can_be_paid)

    def test_external_removal_rechecks_deadline(self) -> None:
        self.add_project()
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        now = timezone.now()
        for state, deadline in (
            (Billing.STATE_ACTIVE, None),
            (Billing.STATE_ACTIVE, now + timedelta(days=1)),
            (Billing.STATE_TERMINATED, now - timedelta(days=1)),
        ):
            with self.subTest(state=state, deadline=deadline):
                self.billing.state = state
                self.billing.removal = deadline
                self.billing.save()
                log_count = self.billing.billinglog_set.count()
                with (
                    patch("weblate.billing.tasks.send_notification_email") as notify,
                    patch("weblate.billing.tasks.create_project_backup") as backup,
                    patch("weblate.billing.tasks.project_removal.delay") as remove,
                ):
                    remove_single_billing(self.billing.pk)
                notify.assert_not_called()
                backup.assert_not_called()
                remove.assert_not_called()
                self.refresh_from_db()
                self.assertEqual(self.billing.state, state)
                self.assertEqual(self.billing.removal, deadline)
                self.assertEqual(self.billing.billinglog_set.count(), log_count)

    def test_external_payment_renewal_cancels_removal(self) -> None:
        self.add_project()
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.save(update_fields=["payment_mode"])
        schedule_removal()
        self.refresh_from_db()
        self.assertIsNotNone(self.billing.removal)

        self.billing.external_paid_until = timezone.now() + timedelta(days=30)
        self.billing.save(update_fields=["external_paid_until"])
        self.refresh_from_db()
        self.assertTrue(self.billing.paid)
        self.assertIsNone(self.billing.removal)
        self.assertTrue(Billing.objects.get_valid().filter(pk=self.billing.pk).exists())

        # A removal task queued before renewal must also preserve the projects.
        with patch("weblate.billing.tasks.create_project_backup") as backup:
            remove_single_billing(self.billing.pk)
        backup.assert_not_called()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertEqual(self.billing.count_projects, 1)

    def test_external_payment_stale_check_preserves_renewal(self) -> None:
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.external_paid_until = timezone.now() - timedelta(days=60)
        # Model the hourly check loading an entitlement that has expired since
        # the previous check last calculated its persisted paid status.
        self.billing.paid = True
        self.billing.save(skip_limits=True)
        stale = Billing.objects.get(pk=self.billing.pk)

        renewed_until = timezone.now() + timedelta(days=30)
        self.billing.external_paid_until = renewed_until
        self.billing.save(update_fields=["external_paid_until"])

        stale.check_limits()

        self.refresh_from_db()
        self.assertEqual(self.billing.external_paid_until, renewed_until)
        self.assertTrue(self.billing.paid)
        self.assertEqual(stale.external_paid_until, renewed_until)
        self.assertTrue(stale.paid)
        schedule_removal()
        self.refresh_from_db()
        self.assertIsNone(self.billing.removal)

    def test_external_payment_stale_check_respects_revocation(self) -> None:
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        for until in (None, timezone.now() - timedelta(days=60)):
            with self.subTest(until=until):
                self.billing.external_paid_until = timezone.now() + timedelta(days=30)
                self.billing.save()
                stale = Billing.objects.get(pk=self.billing.pk)

                self.billing.external_paid_until = until
                self.billing.save(update_fields=["external_paid_until"])
                stale.check_limits()

                self.assertFalse(stale.paid)
                self.assertEqual(stale.external_paid_until, until)
                self.refresh_from_db()
                self.assertFalse(self.billing.paid)
                self.assertEqual(self.billing.external_paid_until, until)

    def test_external_payment_does_not_reactivate_terminated(self) -> None:
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.state = Billing.STATE_TERMINATED
        self.billing.external_paid_until = timezone.now() + timedelta(days=30)
        removal = timezone.now() + timedelta(days=1)
        self.billing.removal = removal
        self.billing.save()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TERMINATED)
        self.assertEqual(self.billing.removal, removal)

    def test_external_payment_skips_local_inactivity(self) -> None:
        self.billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.billing.payment = {"recurring": "local-payment"}
        self.billing.save()
        with patch.object(Billing, "get_latest_upstream_commit") as latest_commit:
            self.assertIsNone(self.billing.get_inactive_recurring_status())
        latest_commit.assert_not_called()
        self.assertEqual(self.billing.payment, {"recurring": "local-payment"})

    def test_limit_projects(self) -> None:
        self.assertTrue(self.billing.in_limits)
        self.add_project()
        self.refresh_from_db()
        self.assertTrue(self.billing.in_limits)
        project = self.add_project()
        self.refresh_from_db()
        self.assertFalse(self.billing.in_limits)
        with self.captureOnCommitCallbacks(execute=True):
            project.delete()
        self.refresh_from_db()
        self.assertTrue(self.billing.in_limits)

    def test_add_project_flushes_cached_properties(self) -> None:
        self.assertEqual(self.billing.count_projects, 0)
        self.assertTrue(self.billing.libre_checklist_without_alerts)
        self.assertIn("count_projects", self.billing.__dict__)
        self.assertIn("libre_checklist_without_alerts", self.billing.__dict__)

        self.add_project()

        self.assertNotIn("count_projects", self.billing.__dict__)
        self.assertNotIn("libre_checklist_without_alerts", self.billing.__dict__)
        self.assertEqual(self.billing.count_projects, 1)

    def test_add_project_updates_workspace_directly(self) -> None:
        project = Project.objects.create(
            name="direct-update",
            slug="direct-update",
            access_control=Project.ACCESS_PROTECTED,
        )

        with patch.object(Project, "save", side_effect=AssertionError):
            self.billing.add_project(project)

        project.refresh_from_db()
        self.assertEqual(project.workspace_id, self.billing.workspace_id)

    def test_billing_moves_validate_machinery(self) -> None:
        target = Billing.objects.create(plan=self.plan)
        MachineryInstallation.objects.filter(
            engine="weblate", project=None, workspace=None
        ).update(enabled=False)
        for transfer in (False, True):
            for engine, slug in (("openai", "move-shared"), ("weblate", "")):
                with self.subTest(transfer=transfer, engine=engine):
                    project = Project.objects.create(
                        name=f"Move {transfer} {engine}",
                        slug=f"move-{transfer}-{engine}",
                        access_control=Project.ACCESS_PROTECTED,
                    )
                    if transfer:
                        self.billing.add_project(project)
                    original_workspace_id = project.workspace_id
                    local = MachineryInstallation.objects.create(
                        project=project, engine=engine, slug=slug
                    )
                    inherited = MachineryInstallation.objects.create(
                        workspace=target.workspace, engine=engine, slug=slug
                    )
                    with (
                        patch(
                            "weblate.utils.tasks.update_workspace_stats.delay"
                        ) as schedule,
                        self.captureOnCommitCallbacks(execute=True),
                        self.assertRaisesMessage(
                            ValidationError, "conflict with the new workspace"
                        ),
                    ):
                        if transfer:
                            target.transfer_project(project)
                        else:
                            target.add_project(project)
                    schedule.assert_not_called()
                    self.assertEqual(project.workspace_id, original_workspace_id)
                    project.refresh_from_db()
                    self.assertEqual(project.workspace_id, original_workspace_id)
                    self.assertFalse(target.get_projects_queryset().exists())
                    local.delete()
                    inherited.delete()

    def test_add_project_updates_billing_instance(self) -> None:
        billing = Billing.objects.create(plan=self.plan)
        project = Project.objects.create(
            name="new-project",
            slug="new-project",
            access_control=Project.ACCESS_PROTECTED,
        )

        billing.add_project(project)

        self.assertFalse(billing.paid)
        billing.invoice_set.create(
            amount=10,
            start=timezone.now().date() - timedelta(days=1),
            end=timezone.now().date() + timedelta(days=1),
        )
        billing.refresh_from_db()
        self.assertTrue(billing.paid)

    def test_project_billings_uses_project_database(self) -> None:
        project = Project(
            name="database-project",
            slug="database-project",
            workspace_id=UUID("00000000-0000-0000-0000-000000000001"),
        )
        # ruff: ignore[private-member-access]
        project._state.db = "other"

        with patch.object(Billing.objects, "db_manager") as db_manager:
            manager = db_manager.return_value
            manager.filter.return_value.select_related.return_value = ["billing"]

            self.assertEqual(project.billings, ["billing"])

        db_manager.assert_called_once_with("other")
        manager.filter.assert_called_once_with(workspace_id=project.workspace_id)

    def test_add_project_rejects_unsaved_billing(self) -> None:
        billing = Billing(plan=self.plan)
        project = Project.objects.create(
            name="unsaved-billing",
            slug="unsaved-billing",
            access_control=Project.ACCESS_PROTECTED,
        )

        with self.assertRaisesRegex(ValidationError, "saved"):
            billing.add_project(project)

        project.refresh_from_db()
        self.assertIsNone(project.workspace_id)

    def test_workspace_can_not_be_changed(self) -> None:
        workspace = self.billing.workspace
        self.billing.workspace = None
        with self.assertRaises(ValidationError):
            self.billing.save()
        self.refresh_from_db()
        self.assertEqual(self.billing.workspace_id, workspace.pk)

        other = Billing.objects.create(plan=self.plan)
        self.billing.workspace = other.workspace
        with self.assertRaises(ValidationError):
            self.billing.save()
        self.refresh_from_db()
        self.assertEqual(self.billing.workspace_id, workspace.pk)

    def test_workspace_validation_uses_original_workspace(self) -> None:
        with self.assertNumQueries(0):
            self.billing.validate_workspace()

    def test_default_workspace_name_truncated(self) -> None:
        billing = Billing.objects.create(
            plan=self.plan, customer_name="x" * (WORKSPACE_NAME_LENGTH + 10)
        )

        self.assertEqual(billing.workspace.name, "x" * WORKSPACE_NAME_LENGTH)
        self.assertEqual(len(billing.workspace.name), WORKSPACE_NAME_LENGTH)
        self.assertIsInstance(billing.workspace_id, UUID)
        self.assertTrue(billing.workspace.name_managed)

    def test_customerless_workspace_hides_private_project_name(self) -> None:
        private = Project.objects.create(
            name="Private merger",
            slug="private-merger",
            access_control=Project.ACCESS_PRIVATE,
        )
        public = Project.objects.create(
            name="Public app", slug="public-app", access_control=Project.ACCESS_PUBLIC
        )
        self.billing.add_project(private)
        public.workspace = self.billing.workspace
        self.enterContext(acting_user_context(self.user))
        public.save(update_fields=["workspace"])

        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace.name, "")
        self.assertIn(str(self.billing.workspace.pk), str(self.billing))
        self.assertNotIn(private.name, str(self.billing))
        response = self.client.get(public.get_absolute_url())
        self.assertContains(response, str(self.billing.workspace.pk))
        self.assertNotContains(response, private.name)
        move = public.change_set.filter(action=ActionEvents.MOVE_PROJECT).latest("pk")
        self.assertEqual(move.details["workspace_name"], str(self.billing.workspace.pk))

    def test_customerless_name_migration_scrubs_move_history(self) -> None:
        migration = importlib.import_module(
            "weblate.billing.migrations.0018_clear_customerless_workspace_names"
        )
        workspace = self.billing.workspace
        Workspace.objects.filter(pk=workspace.pk).update(name="Private merger")
        workspace_id = str(workspace.pk)
        change = Change.objects.create(
            action=ActionEvents.MOVE_PROJECT,
            user=self.user,
            details={
                "workspace": workspace_id,
                "workspace_name": "Private merger",
                "old_workspace": workspace_id,
                "old_workspace_name": "Previous private name",
                "unrelated": "keep this",
            },
        )
        audit = TeamAuditLog.objects.create(
            team_name="Private team",
            scope="workspace",
            scope_label="Private merger",
            workspace=workspace,
            actor=self.user,
            event="created",
            details={
                "current": {
                    "workspace_id": workspace_id,
                    "workspace_name": "Private merger",
                }
            },
        )
        named = Billing.objects.create(plan=self.plan, customer_name="Named customer")
        named_change = Change.objects.create(
            action=ActionEvents.MOVE_PROJECT,
            user=self.user,
            details={
                "workspace": str(named.workspace_id),
                "workspace_name": "Former private project name",
                "old_workspace": str(named.workspace_id),
                "old_workspace_name": "Earlier private project name",
            },
        )
        manual_billing = Billing.objects.create(plan=self.plan)
        Workspace.objects.filter(pk=manual_billing.workspace_id).update(
            name="Customer chosen name", name_managed=False
        )
        manual_change = Change.objects.create(
            action=ActionEvents.MOVE_PROJECT,
            user=self.user,
            details={
                "workspace": str(manual_billing.workspace_id),
                "workspace_name": "Former private project name",
            },
        )
        manual = Workspace.objects.create(name="Manual workspace")
        unrelated = Change.objects.create(
            action=ActionEvents.MOVE_PROJECT,
            user=self.user,
            details={
                "workspace": str(manual.pk),
                "workspace_name": manual.name,
            },
        )

        migration.clear_customerless_workspace_names(apps, None)

        workspace.refresh_from_db()
        change.refresh_from_db()
        audit.refresh_from_db()
        named_change.refresh_from_db()
        manual_change.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(workspace.name, "")
        self.assertEqual(change.details["workspace_name"], workspace_id)
        self.assertEqual(change.details["old_workspace_name"], workspace_id)
        self.assertEqual(change.details["unrelated"], "keep this")
        self.assertEqual(audit.scope_label, workspace_id)
        self.assertEqual(audit.details["current"]["workspace_name"], workspace_id)
        named.workspace.refresh_from_db()
        self.assertEqual(named.workspace.name, "Named customer")
        self.assertEqual(
            named_change.details["workspace_name"], str(named.workspace_id)
        )
        self.assertEqual(
            named_change.details["old_workspace_name"], str(named.workspace_id)
        )
        manual_billing.workspace.refresh_from_db()
        self.assertEqual(manual_billing.workspace.name, "Customer chosen name")
        self.assertEqual(
            manual_change.details["workspace_name"], str(manual_billing.workspace_id)
        )
        self.assertEqual(unrelated.details["workspace_name"], manual.name)

    def test_default_workspace_name_uses_uuid_without_customer(self) -> None:
        with translation.override("de"):
            billing = Billing.objects.create(plan=self.plan)

        self.assertEqual(billing.workspace.name, "")
        self.assertEqual(str(billing.workspace), str(billing.workspace.pk))
        self.assertTrue(billing.workspace.name_managed)

    def test_customer_name_used_for_workspace(self) -> None:
        billing = Billing.objects.create(
            plan=self.plan, customer_name="Acme Billing LLC"
        )

        self.assertEqual(billing.workspace.name, "Acme Billing LLC")
        self.assertTrue(billing.workspace.name_managed)

    def test_first_project_updates_managed_workspace_name(self) -> None:
        project = Project.objects.create(
            name="Hosted app",
            slug="hosted-app",
            access_control=Project.ACCESS_PROTECTED,
        )

        self.billing.add_project(project)

        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace.name, "")
        self.assertTrue(self.billing.workspace.name_managed)

    def test_second_project_keeps_managed_workspace_name(self) -> None:
        first = Project.objects.create(
            name="Hosted app",
            slug="hosted-app",
            access_control=Project.ACCESS_PROTECTED,
        )
        second = Project.objects.create(
            name="Another hosted app",
            slug="another-hosted-app",
            access_control=Project.ACCESS_PROTECTED,
        )
        self.billing.add_project(first)

        self.billing.add_project(second)

        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace.name, "")

    def test_first_project_preserves_customer_workspace_name(self) -> None:
        billing = Billing.objects.create(
            plan=self.plan, customer_name="Acme Billing LLC"
        )
        project = Project.objects.create(
            name="Hosted app",
            slug="hosted-app",
            access_control=Project.ACCESS_PROTECTED,
        )

        billing.add_project(project)

        billing.workspace.refresh_from_db()
        self.assertEqual(billing.workspace.name, "Acme Billing LLC")

        billing.customer_name = ""
        billing.save(update_fields=["customer_name"])

        billing.workspace.refresh_from_db()
        self.assertEqual(billing.workspace.name, "")

    def test_first_project_preserves_manual_workspace_name(self) -> None:
        self.billing.workspace.name = "Manual workspace name"
        self.enterContext(acting_user_context(self.user))
        self.billing.workspace.save(update_fields=["name"])
        project = Project.objects.create(
            name="Hosted app",
            slug="hosted-app",
            access_control=Project.ACCESS_PROTECTED,
        )

        self.billing.add_project(project)

        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace.name, "Manual workspace name")
        self.assertFalse(self.billing.workspace.name_managed)

    def test_managed_workspace_project_name_migration(self) -> None:
        migration = importlib.import_module(
            "weblate.billing.migrations.0013_managed_workspace_project_names"
        )
        repaired = Billing.objects.create(plan=self.plan)
        Project.objects.create(
            name="Migration repaired project",
            slug="migration-repaired-project",
            workspace=repaired.workspace,
        )
        Workspace.objects.filter(pk=repaired.workspace_id).update(name="Abrechnung")
        manual = Billing.objects.create(plan=self.plan)
        Project.objects.create(
            name="Manual migration project",
            slug="manual-migration-project",
            workspace=manual.workspace,
        )
        Workspace.objects.filter(pk=manual.workspace_id).update(
            name="Manual workspace name", name_managed=False
        )
        customer = Billing.objects.create(
            plan=self.plan, customer_name="Acme Billing LLC"
        )
        Project.objects.create(
            name="Customer migration project",
            slug="customer-migration-project",
            workspace=customer.workspace,
        )
        multiple = Billing.objects.create(plan=self.plan)
        Project.objects.create(
            name="First migration project",
            slug="first-migration-project",
            workspace=multiple.workspace,
        )
        Project.objects.create(
            name="Second migration project",
            slug="second-migration-project",
            workspace=multiple.workspace,
        )
        Workspace.objects.filter(pk=multiple.workspace_id).update(name="Billing")
        empty = Billing.objects.create(plan=self.plan)

        migration.rename_single_project_billing_workspaces(apps, None)

        repaired.workspace.refresh_from_db()
        manual.workspace.refresh_from_db()
        customer.workspace.refresh_from_db()
        multiple.workspace.refresh_from_db()
        empty.workspace.refresh_from_db()
        self.assertEqual(repaired.workspace.name, "Migration repaired project")
        self.assertEqual(manual.workspace.name, "Manual workspace name")
        self.assertEqual(customer.workspace.name, "Acme Billing LLC")
        self.assertEqual(multiple.workspace.name, "Billing")
        self.assertEqual(empty.workspace.name, "")

    def test_customer_name_updates_workspace_after_plan_change(self) -> None:
        paid_plan = Plan.objects.create(
            name="Paid plan", slug="paid-plan", price=29, yearly_price=299
        )
        workspace_id = self.billing.workspace_id

        self.billing.plan = paid_plan
        self.billing.customer_name = "Acme Billing LLC"
        self.billing.save(update_fields=["plan", "customer_name"])

        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace_id, workspace_id)
        self.assertEqual(self.billing.workspace.name, "Acme Billing LLC")
        self.assertTrue(self.billing.workspace.name_managed)

    def test_customer_name_baseline_ignores_unsaved_field(self) -> None:
        billing = Billing.objects.create(plan=self.plan)

        billing.customer_name = "Acme Billing LLC"
        billing.payment = {"id": "payment-id"}
        billing.save(update_fields=["payment"])
        billing.save(update_fields=["customer_name"])

        billing.workspace.refresh_from_db()
        self.assertEqual(billing.workspace.name, "Acme Billing LLC")

    def test_customer_name_preserves_manual_workspace_name(self) -> None:
        paid_plan = Plan.objects.create(
            name="Manual paid plan",
            slug="manual-paid-plan",
            price=29,
            yearly_price=299,
        )
        self.billing.workspace.name = "Manual workspace name"
        self.enterContext(acting_user_context(self.user))
        self.billing.workspace.save(update_fields=["name"])

        self.billing.plan = paid_plan
        self.billing.customer_name = "Acme Billing LLC"
        self.billing.save(update_fields=["plan", "customer_name"])

        self.billing.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace.name, "Manual workspace name")
        self.assertFalse(self.billing.workspace.name_managed)

    def test_billing_demo_with_existing_workspace(self) -> None:
        workspace = Workspace.objects.create(name="Billing Demo")
        Project.objects.create(
            name="Billing Demo", slug="billing-demo", workspace=workspace
        )

        call_command("billing_demo")

        billing = Billing.objects.get(workspace=workspace)
        self.assertEqual(billing.plan.slug, "160k")

        call_command("billing_demo")

        self.assertEqual(Billing.objects.filter(workspace=workspace).count(), 1)

    def test_commands(self) -> None:
        billing_label = f"{self.billing.workspace_id} (Basic plan)"
        out = StringIO()
        call_command("billing_check", stdout=out)
        self.assertEqual(out.getvalue(), "")
        self.add_project()
        self.add_project()
        out = StringIO()
        call_command("billing_check", stdout=out)
        self.assertEqual(
            out.getvalue(),
            f"Following billings are over limit:\n * {billing_label}\n",
        )
        out = StringIO()
        call_command("billing_check", "--valid", stdout=out)
        self.assertEqual(out.getvalue(), "")
        self.invoice.delete()
        out = StringIO()
        call_command("billing_check", stdout=out)
        self.assertEqual(
            out.getvalue(),
            "Following billings are over limit:\n"
            f" * {billing_label}\n"
            "Following billings are past due date:\n"
            f" * {billing_label}\n",
        )
        call_command("billing_check", "--notify", stdout=out)
        self.assertEqual(len(mail.outbox), 1)

    def test_billing_notify(self) -> None:
        self.assertEqual(len(mail.outbox), 0)
        self.add_project()
        self.add_project()
        billing_notify()
        self.assertEqual(len(mail.outbox), 1)

    def test_billing_notify_users_are_workspace_admins(self) -> None:
        project_creator = create_another_user(suffix="-creator")
        workspace_groups = self.billing.workspace.setup_groups()
        project_creator.add_team(
            None, workspace_groups[WORKSPACE_PROJECT_CREATORS_GROUP]
        )

        notify_users = list(self.billing.get_notify_users())
        self.assertEqual(set(notify_users), {self.user})
        expected_language = self.user.profile.language
        with self.assertNumQueries(0):
            self.assertEqual(
                [user.profile.language for user in notify_users], [expected_language]
            )

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_inactive_recurring_warning_and_disable(self) -> None:
        project = self.add_project()
        self.add_component(project, "old")
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates(
            {"old": timezone.now() - timedelta(days=200)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNotNone(self.billing.inactive_recurring_notification)
        self.assertIsNotNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNotNone(self.billing.inactive_recurring_disable)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            "Recurring payment will be disabled for inactive projects",
        )
        self.assertIn("manually", mail.outbox[0].body)
        scheduled_log = self.billing.billinglog_set.get(
            event=BillingEvent.INACTIVE_RECURRING_SCHEDULED
        )
        self.assertTrue(scheduled_log.details["automatic"])
        self.assertIn("latest_commit", scheduled_log.details)
        self.assertIn("planned_disable", scheduled_log.details)

        self.billing.inactive_recurring_disable = timezone.now() - timedelta(days=1)
        self.billing.save(update_fields=["inactive_recurring_disable"])

        with self.patch_remote_commit_dates(
            {"old": timezone.now() - timedelta(days=200)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertNotIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_notification)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNone(self.billing.inactive_recurring_disable)
        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertTrue(log.details["automatic"])

    def test_inactive_recurring_keeps_active_projects(self) -> None:
        project = self.add_project()
        self.add_component(project, "new")
        self.billing.payment = {"recurring": "payment"}
        self.billing.inactive_recurring_latest_commit = timezone.now() - timedelta(
            days=200
        )
        self.billing.inactive_recurring_notification = timezone.now()
        self.billing.inactive_recurring_disable = timezone.now() + timedelta(days=30)
        self.billing.save(
            update_fields=[
                "payment",
                "inactive_recurring_latest_commit",
                "inactive_recurring_notification",
                "inactive_recurring_disable",
            ]
        )

        with self.patch_remote_commit_dates(
            {"new": timezone.now() - timedelta(days=10)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_notification)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNone(self.billing.inactive_recurring_disable)

    def test_inactive_recurring_uses_commit_date(self) -> None:
        project = self.add_project()
        self.add_component(project, "new-commit")
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates(
            {
                "new-commit": {
                    "authordate": timezone.now() - timedelta(days=200),
                    "commitdate": timezone.now() - timedelta(days=10),
                }
            }
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_notification)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNone(self.billing.inactive_recurring_disable)

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_inactive_recurring_uses_pending_weblate_changes(self) -> None:
        project = self.add_project()
        self.add_pending_change(
            self.add_component(project, "new-upstream"),
            timezone.now() - timedelta(days=200),
        )
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates(
            {"new-upstream": timezone.now() - timedelta(days=10)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNotNone(self.billing.inactive_recurring_oldest_pending_change)
        self.assertIsNotNone(self.billing.inactive_recurring_disable)
        self.assertIn("pending translation changes", mail.outbox[0].body)
        scheduled_log = self.billing.billinglog_set.get(
            event=BillingEvent.INACTIVE_RECURRING_SCHEDULED
        )
        self.assertIsNone(scheduled_log.details["latest_commit"])
        self.assertIn("oldest_pending_change", scheduled_log.details)

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_inactive_recurring_uses_repository_changes_alert(self) -> None:
        project = self.add_project()
        component = self.add_component(project, "new-upstream")
        self.set_alert_timestamp(
            component, "RepositoryChanges", timezone.now() - timedelta(days=200)
        )
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates(
            {"new-upstream": timezone.now() - timedelta(days=10)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNotNone(self.billing.inactive_recurring_repository_changes)
        self.assertIsNotNone(self.billing.inactive_recurring_disable)
        self.assertIn("repository changes waiting", mail.outbox[0].body)

    def test_repository_changes_dismissal_survives_until_backlog_clears(self) -> None:
        project = self.add_project()
        component = self.add_component(project, "new-upstream")
        details = {
            "backlog_fingerprint": "test-backlog",
            "repository_owner_id": component.pk,
        }
        old_timestamp = timezone.now() - timedelta(days=200)
        component.add_alert("RepositoryChanges", **details)
        component.alert_set.filter(name="RepositoryChanges").update(
            timestamp=old_timestamp
        )
        alert = component.alert_set.get(name="RepositoryChanges")
        self.assertTrue(alert.dismiss(self.user))

        component.local_revision = "new-local-revision"
        component.add_alert("RepositoryChanges", **details)
        self.assertIsNone(self.billing.get_oldest_active_alert("RepositoryChanges"))

        component.delete_alert("RepositoryChanges")
        component.add_alert("RepositoryChanges", **details)
        new_timestamp = self.billing.get_oldest_active_alert("RepositoryChanges")
        assert new_timestamp is not None
        self.assertGreater(new_timestamp, old_timestamp)

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_inactive_recurring_uses_push_failure_alert(self) -> None:
        project = self.add_project()
        component = self.add_component(project, "new-upstream")
        self.set_alert_timestamp(
            component, "PushFailure", timezone.now() - timedelta(days=200)
        )
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates(
            {"new-upstream": timezone.now() - timedelta(days=10)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNotNone(self.billing.inactive_recurring_push_failure)
        self.assertIsNotNone(self.billing.inactive_recurring_disable)
        self.assertIn("unable to push repository changes", mail.outbox[0].body)

    def test_inactive_recurring_skips_unknown_upstream_date(self) -> None:
        project = self.add_project()
        self.add_component(project, "unknown")
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates({}):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_notification)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNone(self.billing.inactive_recurring_disable)

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_inactive_recurring_uses_repo_components(self) -> None:
        project = self.add_project()
        old = self.add_component(project, "old")
        self.add_component(project, "local", vcs="local", repo="local:")
        self.add_component(
            project,
            "",
            linked_component=old,
            repo=old.get_repo_link_url(),
        )
        self.billing.payment = {"recurring": "payment"}
        self.billing.save(update_fields=["payment"])

        with self.patch_remote_commit_dates(
            {
                "old": timezone.now() - timedelta(days=200),
                "local": None,
                "": None,
            }
        ) as mocked:
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIsNotNone(self.billing.inactive_recurring_notification)
        self.assertIsNotNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNotNone(self.billing.inactive_recurring_disable)
        self.assertEqual(mocked.call_count, 1)

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_inactive_recurring_clears_stale_schedule(self) -> None:
        project = self.add_project()
        self.add_component(project, "old")
        self.billing.payment = {"recurring": "payment"}
        self.billing.inactive_recurring_notification = timezone.now() - timedelta(
            days=30
        )
        self.billing.inactive_recurring_latest_commit = timezone.now() - timedelta(
            days=200
        )
        self.billing.inactive_recurring_disable = timezone.now() - timedelta(days=1)
        self.plan.yearly_price = 0
        self.plan.save(update_fields=["yearly_price"])
        self.billing.save(
            update_fields=[
                "payment",
                "inactive_recurring_notification",
                "inactive_recurring_latest_commit",
                "inactive_recurring_disable",
            ]
        )

        with self.patch_remote_commit_dates(
            {"old": timezone.now() - timedelta(days=200)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNone(self.billing.inactive_recurring_notification)
        self.assertIsNone(self.billing.inactive_recurring_latest_commit)
        self.assertIsNone(self.billing.inactive_recurring_disable)
        cleared_log = self.billing.billinglog_set.get(
            event=BillingEvent.INACTIVE_RECURRING_CLEARED
        )
        self.assertTrue(cleared_log.details["automatic"])
        self.assertIn("planned_disable", cleared_log.details)

        self.plan.yearly_price = 199
        self.plan.save(update_fields=["yearly_price"])
        with self.patch_remote_commit_dates(
            {"old": timezone.now() - timedelta(days=200)}
        ):
            inactive_recurring_check()

        self.refresh_from_db()
        self.assertIn("recurring", self.billing.payment)
        self.assertIsNotNone(self.billing.inactive_recurring_notification)
        self.assertIsNotNone(self.billing.inactive_recurring_latest_commit)
        self.assertGreater(self.billing.inactive_recurring_disable, timezone.now())

    def test_invoice_validation(self) -> None:
        invoice = Invoice(
            billing=self.billing,
            start=self.invoice.start,
            end=self.invoice.end,
            amount=30,
        )
        # Full overlap
        with self.assertRaises(ValidationError):
            invoice.clean()

        # Start overlap
        invoice.start = self.invoice.end + timedelta(days=1)
        with self.assertRaises(ValidationError):
            invoice.clean()

        # Zero interval
        invoice.end = self.invoice.end + timedelta(days=1)
        with self.assertRaises(ValidationError):
            invoice.clean()

        # Valid after existing
        invoice.end = self.invoice.end + timedelta(days=2)
        invoice.clean()

        # End overlap
        invoice.start = self.invoice.start - timedelta(days=4)
        invoice.end = self.invoice.end
        with self.assertRaises(ValidationError):
            invoice.clean()

        # Valid before existing
        invoice.end = self.invoice.start - timedelta(days=1)
        invoice.clean()

        # Validation of existing
        self.invoice.clean()

    @override_settings(INVOICE_PATH_LEGACY=TEST_DATA)
    def test_download(self) -> None:
        self.add_project()
        # Unauthenticated
        response = self.client.get(
            reverse("invoice-download", kwargs={"pk": self.invoice.pk})
        )
        self.assertEqual(302, response.status_code)
        # Not owner
        User.objects.create_user("foo", "foo@example.org", "bar")
        self.client.login(username="foo", password="bar")
        response = self.client.get(
            reverse("invoice-download", kwargs={"pk": self.invoice.pk})
        )
        self.assertEqual(403, response.status_code)
        # Owner
        self.client.login(username=self.user.username, password="testpassword")
        response = self.client.get(
            reverse("invoice-download", kwargs={"pk": self.invoice.pk})
        )
        self.assertContains(response, "PDF-INVOICE")
        # Invoice without file
        invoice = Invoice.objects.create(
            billing=self.billing,
            start=timezone.now().date() - timedelta(days=2),
            end=timezone.now().date() + timedelta(days=2),
            amount=10,
        )
        self.assertFalse(invoice.filename_exists)
        response = self.client.get(
            reverse("invoice-download", kwargs={"pk": invoice.pk})
        )
        self.assertEqual(404, response.status_code)
        # Invoice with non existing file
        invoice.ref = "NON"
        invoice.save()
        response = self.client.get(
            reverse("invoice-download", kwargs={"pk": invoice.pk})
        )
        self.assertEqual(404, response.status_code)

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_expiry(self) -> None:
        self.add_project()

        # Paid
        schedule_removal()
        notify_expired()
        perform_removal()
        self.assertEqual(len(mail.outbox), 0)
        self.refresh_from_db()
        self.assertIsNone(self.billing.removal)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertEqual(self.billing.count_projects, 1)

        # Not paid
        self.invoice.start -= timedelta(days=14)
        self.invoice.end -= timedelta(days=14)
        self.invoice.save()
        schedule_removal()
        notify_expired()
        perform_removal()
        self.assertEqual(len(mail.outbox), 1)
        self.refresh_from_db()
        self.assertIsNone(self.billing.removal)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertEqual(mail.outbox.pop().subject, "Your billing plan has expired")

        # Not paid for long
        self.invoice.start -= timedelta(days=30)
        self.invoice.end -= timedelta(days=30)
        self.invoice.save()
        schedule_removal()
        notify_expired()
        perform_removal()
        self.assertEqual(len(mail.outbox), 1)
        self.refresh_from_db()
        self.assertIsNotNone(self.billing.removal)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertFalse(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertEqual(
            mail.outbox.pop().subject,
            "Your translation project is scheduled for removal",
        )

        # Final removal
        self.billing.payment = {"recurring": "original"}
        self.billing.removal = timezone.now() - timedelta(days=30)
        self.billing.save(skip_limits=True)
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TERMINATED)
        self.assertNotIn("recurring", self.billing.payment)
        log = self.billing.billinglog_set.get(event=BillingEvent.DISABLED_RECURRING)
        self.assertEqual(log.user, InternalBot.ALERTS.get_user())
        self.assertFalse(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox.pop().subject, "Your translation project was removed"
        )

    def test_removal_backup_failure_preserves_schedule(self) -> None:
        project = self.add_project()
        removal = timezone.now() - timedelta(days=1)
        self.billing.removal = removal
        self.billing.save(update_fields=["removal"])
        billing_log_count = self.billing.billinglog_set.count()

        with (
            patch(
                "weblate.billing.tasks.create_project_backup",
                side_effect=RuntimeError("backup failed"),
            ),
            patch(
                "weblate.billing.tasks.project_removal.delay"
            ) as project_removal_delay,
            patch("weblate.billing.tasks.send_notification_email"),
            self.assertRaisesRegex(RuntimeError, "backup failed"),
        ):
            remove_single_billing(self.billing.pk)

        project_removal_delay.assert_not_called()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertEqual(self.billing.removal, removal)
        self.assertEqual(self.billing.billinglog_set.count(), billing_log_count)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertTrue(Project.objects.filter(pk=project.pk).exists())

    @override_settings(EMAIL_SUBJECT_PREFIX="")
    def test_trial(self) -> None:
        self.billing.state = Billing.STATE_TRIAL
        self.billing.save(skip_limits=True)
        self.billing.invoice_set.all().delete()
        self.add_project()

        # No expiry set
        billing_check()
        notify_expired()
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertIsNone(self.billing.removal)
        self.assertEqual(len(mail.outbox), 0)

        # Future expiry
        self.billing.expiry = timezone.now() + timedelta(days=30)
        self.billing.save(skip_limits=True)
        billing_check()
        notify_expired()
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertIsNone(self.billing.removal)
        self.assertEqual(len(mail.outbox), 0)

        # Close expiry
        self.billing.expiry = timezone.now() + timedelta(days=1)
        self.billing.save(skip_limits=True)
        billing_check()
        notify_expired()
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertIsNone(self.billing.removal)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox.pop().subject, "Your trial period is about to expire"
        )

        # Past expiry
        self.billing.expiry = timezone.now() - timedelta(days=1)
        self.billing.save(skip_limits=True)
        billing_check()
        notify_expired()
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertIsNone(self.billing.expiry)
        self.assertIsNotNone(self.billing.removal)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox.pop().subject,
            "Your translation project is scheduled for removal",
        )

        # There should be notification sent when removal is scheduled
        billing_check()
        notify_expired()
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertIsNotNone(self.billing.removal)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox.pop().subject,
            "Your translation project is scheduled for removal",
        )

        # Removal
        self.billing.removal = timezone.now() - timedelta(days=1)
        self.billing.save(skip_limits=True)
        billing_check()
        perform_removal()
        self.refresh_from_db()
        self.assertEqual(self.billing.state, Billing.STATE_TERMINATED)
        self.assertFalse(self.billing.paid)
        self.assertEqual(self.billing.count_projects, 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox.pop().subject, "Your translation project was removed"
        )

    def test_free_trial(self) -> None:
        self.plan.price = 0
        self.plan.yearly_price = 0
        self.plan.save()
        self.test_trial()

    def test_remove_project(self) -> None:
        second_user = create_another_user()
        third_user = create_another_user(suffix="-3")
        project = self.add_project()
        project.add_user(second_user, "Administration")
        project.add_user(third_user, "Translate")
        project.delete()
        self.assertEqual(
            set(
                self.billing.workspace.get_owners_group().user_set.values_list(
                    "username", flat=True
                )
            ),
            {self.user.username},
        )

    def test_remove_project_without_workspace_owner(self) -> None:
        second_user = create_another_user()
        project = self.add_project()
        project.add_user(second_user, "Administration")
        self.billing.workspace.get_owners_group().user_set.remove(self.user)

        project.delete()

        self.assertEqual(
            set(
                self.billing.workspace.get_owners_group().user_set.values_list(
                    "pk", flat=True
                )
            ),
            {second_user.pk},
        )

    def test_project_workspace_change_updates_previous_billing(self) -> None:
        project = self.add_project()
        self.add_project()
        self.refresh_from_db()
        self.assertFalse(self.billing.in_limits)
        other = Billing.objects.create(plan=self.plan)

        project.workspace = other.workspace
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["workspace"])

        self.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.billing.count_projects, 1)
        self.assertTrue(self.billing.in_limits)
        self.assertEqual(other.count_projects, 1)
        self.assertTrue(other.in_limits)
        other.workspace.refresh_from_db()
        self.assertEqual(other.workspace.name, "")

    def test_project_workspace_change_can_retry_after_rollback(self) -> None:
        self.check_project_workspace_retry_after_rollback(deferred=False)

    def test_deferred_project_workspace_change_can_retry_after_rollback(self) -> None:
        self.check_project_workspace_retry_after_rollback(deferred=True)

    def check_project_workspace_retry_after_rollback(self, *, deferred: bool) -> None:
        project = self.add_project()
        if deferred:
            project = Project.objects.defer("workspace").get(pk=project.pk)
        self.add_project()
        self.refresh_from_db()
        self.assertFalse(self.billing.in_limits)
        other = Billing.objects.create(plan=self.plan)
        original_tracker = project.billing_original_workspace_id
        original_workspace_id = self.billing.workspace_id

        project.workspace = other.workspace
        with (
            patch.object(
                Project,
                "update_memory_scope_changes",
                side_effect=RuntimeError("memory cleanup failed"),
            ),
            self.assertRaisesMessage(RuntimeError, "memory cleanup failed"),
        ):
            self.enterContext(acting_user_context(self.user))
            project.save(update_fields=["workspace"])

        self.assertEqual(project.billing_original_workspace_id, original_tracker)
        self.assertEqual(
            Project.objects.get(pk=project.pk).workspace_id, original_workspace_id
        )
        self.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.billing.count_projects, 2)
        self.assertFalse(self.billing.in_limits)
        self.assertEqual(other.count_projects, 0)

        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["workspace"])
        self.refresh_from_db()
        other = Billing.objects.get(pk=other.pk)
        self.assertEqual(self.billing.count_projects, 1)
        self.assertTrue(self.billing.in_limits)
        self.assertEqual(other.count_projects, 1)
        self.assertTrue(other.in_limits)
        self.assertEqual(project.billing_original_workspace_id, other.workspace_id)

    def test_project_workspace_change_preserves_previous_billing_name(self) -> None:
        project = self.add_project()
        remaining = self.add_project()
        previous_name = self.billing.workspace.name
        other = Billing.objects.create(plan=self.plan)

        project.workspace = other.workspace
        self.enterContext(acting_user_context(self.user))
        project.save(update_fields=["workspace"])

        self.billing.workspace.refresh_from_db()
        other.workspace.refresh_from_db()
        self.assertEqual(self.billing.workspace.name, previous_name)
        self.assertEqual(other.workspace.name, "")
        self.assertEqual(self.billing.get_projects_queryset().get(), remaining)

    def test_project_billing_workspace_recording_ignores_unrelated_updates(
        self,
    ) -> None:
        project = self.add_project()
        project.billing_previous_workspace_id = self.billing.workspace_id

        with self.assertNumQueries(0):
            record_project_billing_workspace(Project, project, update_fields={"name"})

        self.assertIsNone(project.billing_previous_workspace_id)

        project.billing_previous_workspace_id = self.billing.workspace_id
        with self.assertNumQueries(0):
            record_project_billing_workspace(Project, project)

        self.assertIsNone(project.billing_previous_workspace_id)

    def test_project_billing_workspace_recording_tracks_workspace_change(self) -> None:
        project = self.add_project()
        other = Billing.objects.create(plan=self.plan)
        project.workspace = other.workspace

        with self.assertNumQueries(0):
            record_project_billing_workspace(Project, project)

        self.assertEqual(
            project.billing_previous_workspace_id,
            self.billing.workspace_id,
        )

    def test_project_billing_workspace_recording_tracks_deferred_workspace_change(
        self,
    ) -> None:
        project = Project.objects.defer("workspace").get(pk=self.add_project().pk)
        other = Billing.objects.create(plan=self.plan)
        project.workspace_id = other.workspace_id

        self.assertIs(project.billing_original_workspace_id, models.DEFERRED)
        with self.assertNumQueries(1):
            record_project_billing_workspace(Project, project)

        self.assertEqual(
            project.billing_previous_workspace_id,
            self.billing.workspace_id,
        )

    def test_filter_with_projects_uses_exists(self) -> None:
        queryset = filter_with_projects(Billing.objects.all())
        query = str(queryset.query).upper()

        self.assertIn("EXISTS", query)
        self.assertNotIn("DISTINCT", query)

    def test_transfer_project_updates_previous_billing(self) -> None:
        project = self.add_project()
        self.add_project()
        self.refresh_from_db()
        self.assertFalse(self.billing.in_limits)
        other = Billing.objects.create(plan=self.plan)

        other.transfer_project(project)

        self.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.billing.count_projects, 1)
        self.assertTrue(self.billing.in_limits)
        self.assertEqual(other.count_projects, 1)
        self.assertTrue(other.in_limits)

    def test_merge_head(self) -> None:
        other = Billing.objects.create(plan=self.billing.plan)
        project = self.add_project()
        original_workspace = project.workspace_id
        self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        url = reverse(
            "billing-merge", kwargs={"pk": self.billing.pk}, query={"other": other.pk}
        )
        get_response = self.client.get(url)
        self.assertEqual(get_response.status_code, 200)
        log_count = other.billinglog_set.count()
        for body in ("", f"other={other.pk}&confirm=1"):
            with self.subTest(body=body):
                response = self.client.generic(
                    "HEAD", url, body, content_type="application/x-www-form-urlencoded"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"")
                self.assertEqual(response["Content-Type"], get_response["Content-Type"])
                self.assertTrue(Billing.objects.filter(pk=self.billing.pk).exists())
                project.refresh_from_db()
                self.assertEqual(project.workspace_id, original_workspace)
                self.assertEqual(other.billinglog_set.count(), log_count)
        for method in ("PUT", "PATCH", "DELETE", "OPTIONS"):
            with self.subTest(method=method):
                response = self.client.generic(method, url)
                self.assertEqual(response.status_code, 405)

    def test_merge(self) -> None:
        other = Billing.objects.create(plan=self.billing.plan)
        project = self.add_project()
        project2 = self.add_project()
        limited_user = create_another_user("-limited")
        custom_user = create_another_user("-custom")
        source_group = self.billing.workspace.setup_groups()[
            WORKSPACE_PROJECT_CREATORS_GROUP
        ]
        limited_user.add_team(None, source_group)
        source_membership = TeamMembership.objects.get(
            group=source_group, user=limited_user
        )
        source_membership.limit_languages.add(Language.objects.get(code="cs"))
        custom_role = Role.objects.create(name="Custom workspace editor")
        custom_role.permissions.add(Permission.objects.get(codename="workspace.edit"))
        custom_group = Group.objects.create(
            name="Custom workspace team", defining_workspace=self.billing.workspace
        )
        custom_group.roles.add(custom_role)
        custom_user.add_team(None, custom_group)
        self.refresh_from_db()
        self.assertFalse(self.billing.in_limits)
        self.billing.payment = {"all": [{"charge": "source-payment"}]}
        self.billing.save()
        Invoice.objects.create(
            billing=other,
            start=timezone.now().date() - timedelta(days=2),
            end=timezone.now().date() + timedelta(days=2),
            amount=10,
            ref="00001",
        )

        self.user.is_superuser = True
        self.user.save()
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.get(
            reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )
        self.assertContains(response, "Merge with billing")
        self.assertContains(response, "Merge billing")
        self.assertContains(response, "Change billing plan")
        self.assertContains(response, "Reset trial period")
        self.assertNotContains(response, "Manage billing")
        self.assertContains(
            response,
            reverse("admin:billing_billing_change", args=(self.billing.pk,)),
        )

        response = self.client.get(
            reverse("billing-merge", kwargs={"pk": self.billing.pk}),
            {"other": other.pk},
        )
        self.assertContains(response, "Confirm merge")
        merge_url = reverse("billing-merge", kwargs={"pk": self.billing.pk})
        forms = html.fromstring(response.content).xpath(
            f'//form[@method="post" and @action="{merge_url}"]'
        )
        self.assertEqual(len(forms), 1)
        form = forms[0]
        self.assertEqual(form.xpath('.//input[@name="other"]/@value'), [str(other.pk)])
        self.assertTrue(form.xpath('.//input[@name="csrfmiddlewaretoken"]'))
        self.assertTrue(form.xpath('.//input[@name="confirm"]'))
        self.assertTrue(
            form.xpath('.//input[@type="submit" and @value="Confirm merge"]')
        )

        response = self.client.post(
            reverse("billing-merge", kwargs={"pk": self.billing.pk}),
            {"other": other.pk},
        )
        self.assertRedirects(
            response, reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )

        with patch.object(Billing, "transfer_project", side_effect=AssertionError):
            response = self.client.post(
                reverse("billing-merge", kwargs={"pk": self.billing.pk}),
                {"other": other.pk, "confirm": 1},
            )
        self.assertRedirects(
            response, reverse("billing-detail", kwargs={"pk": other.pk})
        )

        self.assertEqual(other.invoice_set.count(), 2)
        other.refresh_from_db()
        self.assertEqual(other.payment["all"], [{"charge": "source-payment"}])
        project.refresh_from_db()
        project2.refresh_from_db()
        self.assertEqual(project.workspace_id, other.workspace_id)
        self.assertEqual(project2.workspace_id, other.workspace_id)
        self.refresh_from_db()
        other = Billing.objects.get(pk=other.pk)
        self.assertEqual(self.billing.count_projects, 0)
        self.assertTrue(self.billing.in_limits)
        self.assertEqual(other.count_projects, 2)
        self.assertFalse(other.in_limits)
        target_group = other.workspace.setup_groups()[WORKSPACE_PROJECT_CREATORS_GROUP]
        target_membership = TeamMembership.objects.get(
            group=target_group, user=limited_user
        )
        self.assertEqual(
            list(target_membership.limit_languages.values_list("code", flat=True)),
            ["cs"],
        )
        target_custom_group = other.workspace.defined_groups.get(name=custom_group.name)
        self.assertEqual(set(target_custom_group.roles.all()), {custom_role})
        self.assertTrue(target_custom_group.user_set.filter(pk=custom_user.pk).exists())
        merge_log = other.billinglog_set.get(event=BillingEvent.MERGED)
        self.assertEqual(merge_log.user, self.user)
        self.assertEqual(merge_log.details["source_billing"]["id"], self.billing.pk)
        self.assertEqual(merge_log.details["target_billing"]["id"], other.pk)
        self.assertIn("Merged billing", merge_log.get_details_display())

    def test_merge_rejects_external_billings_without_changes(self) -> None:
        other = Billing.objects.create(plan=self.plan)
        project = self.add_project()
        source_group = Group.objects.create(
            name="Source team", defining_workspace=self.billing.workspace
        )
        source_group.user_set.add(self.user)
        self.billing.payment = {"recurring": "source", "all": ["source"]}
        self.billing.save()
        other.payment = {"recurring": "target", "all": ["target"]}
        other.save()
        self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        billings = Billing.objects.filter(pk__in=(self.billing.pk, other.pk))
        groups = Group.objects.filter(
            defining_workspace__in=(self.billing.workspace_id, other.workspace_id)
        )

        def snapshot():
            return {
                "billings": list(billings.order_by("pk").values()),
                "projects": list(Project.objects.filter(pk=project.pk).values()),
                "invoices": list(
                    Invoice.objects.filter(billing__in=billings).order_by("pk").values()
                ),
                "logs": list(
                    BillingLog.objects.filter(billing__in=billings)
                    .order_by("pk")
                    .values()
                ),
                "groups": list(groups.order_by("pk").values()),
                "memberships": list(
                    TeamMembership.objects.filter(group__in=groups)
                    .order_by("pk")
                    .values()
                ),
            }

        for source_mode, target_mode in (
            (Billing.PaymentMode.EXTERNAL, Billing.PaymentMode.LOCAL),
            (Billing.PaymentMode.LOCAL, Billing.PaymentMode.EXTERNAL),
            (Billing.PaymentMode.EXTERNAL, Billing.PaymentMode.EXTERNAL),
        ):
            for until in (
                None,
                timezone.now() - timedelta(days=60),
                timezone.now() + timedelta(days=60),
            ):
                for state in (
                    Billing.STATE_ACTIVE,
                    Billing.STATE_TRIAL,
                    Billing.STATE_TERMINATED,
                ):
                    with self.subTest(
                        source=source_mode, target=target_mode, until=until, state=state
                    ):
                        self.billing.payment_mode = source_mode
                        other.payment_mode = target_mode
                        for billing in (self.billing, other):
                            billing.external_paid_until = until
                            billing.state = state
                            billing.save()
                        before = snapshot()
                        response = self.client.post(
                            reverse("billing-merge", kwargs={"pk": self.billing.pk}),
                            {"other": other.pk, "confirm": 1},
                        )
                        self.assertRedirects(
                            response,
                            self.billing.get_absolute_url(),
                            fetch_redirect_response=False,
                        )
                        self.assertIn(
                            "Externally managed billings cannot be merged.",
                            [
                                str(message)
                                for message in get_messages(response.wsgi_request)
                            ],
                        )
                        self.assertEqual(snapshot(), before)

    def test_merge_rechecks_payment_modes(self) -> None:
        other = Billing.objects.create(plan=self.plan)
        for stale_billing in (self.billing, other):
            with self.subTest(billing=stale_billing.pk):
                current = Billing.objects.get(pk=stale_billing.pk)
                current.payment_mode = Billing.PaymentMode.EXTERNAL
                current.save(update_fields=["payment_mode"])
                self.assertEqual(stale_billing.payment_mode, Billing.PaymentMode.LOCAL)
                with self.assertRaisesMessage(
                    ValidationError, "Externally managed billings cannot be merged."
                ):
                    merge_billings(self.billing, other, self.user)
                current.payment_mode = Billing.PaymentMode.LOCAL
                current.save(update_fields=["payment_mode"])

    def test_merge_rejects_machinery_conflicts_without_changes(self) -> None:
        other = Billing.objects.create(plan=self.plan)
        first = self.add_project()
        conflicting = self.add_project()
        self.billing.payment = {"all": [{"charge": "source-payment"}]}
        other.payment = {"all": [{"charge": "target-payment"}]}
        self.billing.save()
        other.save()
        source_payment = self.billing.payment
        target_payment = other.payment
        source_group = Group.objects.create(
            name="Source team", defining_workspace=self.billing.workspace
        )
        source_group.user_set.add(self.user)
        source_log_ids = set(self.billing.billinglog_set.values_list("pk", flat=True))
        target_log_ids = set(other.billinglog_set.values_list("pk", flat=True))
        self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        MachineryInstallation.objects.filter(
            engine="weblate", project=None, workspace=None
        ).update(enabled=False)
        for engine, slug in (("openai", "move-shared"), ("weblate", "")):
            with self.subTest(engine=engine):
                local = MachineryInstallation.objects.create(
                    project=conflicting, engine=engine, slug=slug
                )
                inherited = MachineryInstallation.objects.create(
                    workspace=other.workspace, engine=engine, slug=slug
                )
                response = self.client.post(
                    reverse("billing-merge", kwargs={"pk": self.billing.pk}),
                    {"other": other.pk, "confirm": 1},
                )
                self.assertRedirects(
                    response,
                    self.billing.get_absolute_url(),
                    fetch_redirect_response=False,
                )
                self.assertIn(
                    "conflict with the new workspace",
                    " ".join(
                        str(message) for message in get_messages(response.wsgi_request)
                    ),
                )
                first.refresh_from_db()
                conflicting.refresh_from_db()
                self.assertEqual(first.workspace_id, self.billing.workspace_id)
                self.assertEqual(conflicting.workspace_id, self.billing.workspace_id)
                self.billing.refresh_from_db()
                other.refresh_from_db()
                self.assertEqual(self.billing.payment, source_payment)
                self.assertEqual(other.payment, target_payment)
                self.invoice.refresh_from_db()
                self.assertEqual(self.invoice.billing_id, self.billing.pk)
                self.assertEqual(
                    set(self.billing.billinglog_set.values_list("pk", flat=True)),
                    source_log_ids,
                )
                self.assertEqual(
                    set(other.billinglog_set.values_list("pk", flat=True)),
                    target_log_ids,
                )
                source_group.refresh_from_db()
                self.assertEqual(
                    source_group.defining_workspace_id, self.billing.workspace_id
                )
                self.assertTrue(source_group.user_set.filter(pk=self.user.pk).exists())
                self.assertFalse(
                    other.workspace.defined_groups.filter(name="Source team").exists()
                )
                local.delete()
                inherited.delete()

    def test_merge_updates_single_project_target_workspace_name(self) -> None:
        other = Billing.objects.create(plan=self.billing.plan)
        project = self.add_project()
        self.user.is_superuser = True
        self.user.save()
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.post(
            reverse("billing-merge", kwargs={"pk": self.billing.pk}),
            {"other": other.pk, "confirm": 1},
        )

        self.assertRedirects(
            response, reverse("billing-detail", kwargs={"pk": other.pk})
        )
        project.refresh_from_db()
        other.workspace.refresh_from_db()
        self.assertEqual(project.workspace_id, other.workspace_id)
        self.assertEqual(other.workspace.name, "")

    def test_plan_change_requires_billing_manage(self) -> None:
        plan = Plan.objects.create(
            name="Managed plan", slug="managed-plan", price=29, yearly_price=299
        )
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.get(
            reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )

        self.assertContains(response, "Billing plan")
        self.assertNotContains(response, "Change billing plan")

        response = self.client.post(
            reverse("billing-detail", kwargs={"pk": self.billing.pk}),
            {"change_plan": self.billing.pk, "plan": plan.pk},
        )

        self.assertEqual(response.status_code, 403)
        self.refresh_from_db()
        self.assertEqual(self.billing.plan, self.plan)
        self.assertFalse(
            self.billing.billinglog_set.filter(event=BillingEvent.PLAN_CHANGED).exists()
        )

    def test_plan_change(self) -> None:
        plan = Plan.objects.create(
            name="Managed plan", slug="managed-plan", price=29, yearly_price=299
        )
        self.user.is_superuser = True
        self.user.save()
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.post(
            reverse("billing-detail", kwargs={"pk": self.billing.pk}),
            {"change_plan": self.billing.pk, "plan": plan.pk},
        )

        self.assertRedirects(
            response, reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )
        self.refresh_from_db()
        self.assertEqual(self.billing.plan, plan)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        log = self.billing.billinglog_set.get(event=BillingEvent.PLAN_CHANGED)
        self.assertEqual(log.summary, f"Changed to {plan}")
        self.assertEqual(
            log.details,
            {
                "old_plan": {"id": self.plan.pk, "name": self.plan.name},
                "new_plan": {"id": plan.pk, "name": plan.name},
            },
        )
        self.assertEqual(
            log.get_details_display(),
            f'Changed from "{self.plan}" to "{plan}".',
        )
        self.assertEqual(log.user, self.user)

        response = self.client.get(
            reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )

        self.assertContains(response, f'Changed from "{self.plan}" to "{plan}".')

    def test_plan_change_with_long_plan_names(self) -> None:
        old_plan = Plan.objects.create(
            name="o" * 100, slug="old-long-plan", price=19, yearly_price=199
        )
        plan = Plan.objects.create(
            name="n" * 100, slug="new-long-plan", price=29, yearly_price=299
        )
        self.billing.plan = old_plan
        self.billing.save(update_fields=["plan"])
        self.user.is_superuser = True
        self.user.save()
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.post(
            reverse("billing-detail", kwargs={"pk": self.billing.pk}),
            {"change_plan": self.billing.pk, "plan": plan.pk},
        )

        self.assertRedirects(
            response, reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )
        self.refresh_from_db()
        self.assertEqual(self.billing.plan, plan)
        log = self.billing.billinglog_set.get(event=BillingEvent.PLAN_CHANGED)
        self.assertEqual(log.summary, f"Changed to {plan}")
        self.assertEqual(
            log.details,
            {
                "old_plan": {"id": old_plan.pk, "name": old_plan.name},
                "new_plan": {"id": plan.pk, "name": plan.name},
            },
        )
        self.assertIn(str(old_plan), log.get_details_display())
        self.assertIn(str(plan), log.get_details_display())
        self.assertLessEqual(len(log.summary), 200)

    def test_plan_change_resets_trial(self) -> None:
        plan = Plan.objects.create(
            name="Trial reset plan",
            slug="trial-reset-plan",
            price=29,
            yearly_price=299,
        )
        self.billing.state = Billing.STATE_ACTIVE
        self.billing.expiry = None
        self.billing.removal = timezone.now() + timedelta(days=3)
        self.billing.save(skip_limits=True)
        before = timezone.now()
        self.user.is_superuser = True
        self.user.save()
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.post(
            reverse("billing-detail", kwargs={"pk": self.billing.pk}),
            {"change_plan": self.billing.pk, "plan": plan.pk, "trial": "on"},
        )

        self.assertRedirects(
            response, reverse("billing-detail", kwargs={"pk": self.billing.pk})
        )
        self.refresh_from_db()
        self.assertEqual(self.billing.plan, plan)
        self.assertEqual(self.billing.state, Billing.STATE_TRIAL)
        self.assertIsNone(self.billing.removal)
        self.assertGreaterEqual(
            self.billing.expiry, before + timedelta(days=TRIAL_DAYS)
        )
        self.assertLessEqual(
            self.billing.expiry,
            timezone.now() + timedelta(days=TRIAL_DAYS),
        )

    def test_workspace_access_controls_billing_view(self) -> None:
        second_user = create_another_user()
        project_creator = create_another_user(suffix="-creator")
        workspace_editor = create_another_user(suffix="-editor")
        workspace_groups = self.billing.workspace.setup_groups()
        project_creator.add_team(
            None, workspace_groups[WORKSPACE_PROJECT_CREATORS_GROUP]
        )
        workspace_edit = Role.objects.create(name="Workspace edit")
        workspace_edit.permissions.set(
            Permission.objects.filter(codename="workspace.edit")
        )
        workspace_editors = Group.objects.create(
            name="Workspace editors",
            defining_workspace=self.billing.workspace,
        )
        workspace_editors.roles.add(workspace_edit)
        workspace_editor.add_team(None, workspace_editors)
        billing_url = reverse("billing-detail", kwargs={"pk": self.billing.pk})

        # No access for different user
        self.client.login(username=second_user.username, password="testpassword")

        response = self.client.get(billing_url)
        self.assertEqual(response.status_code, 403)

        # Project creation access does not grant billing access
        self.client.login(username=project_creator.username, password="testpassword")

        response = self.client.get(billing_url)
        self.assertEqual(response.status_code, 403)

        # Workspace edit access grants billing access
        self.client.login(username=workspace_editor.username, password="testpassword")

        response = self.client.get(billing_url)
        self.assertContains(response, "Billing plan")

        # Access for workspace owner
        self.client.login(username=self.user.username, password="testpassword")

        response = self.client.get(billing_url)
        self.assertContains(response, "Billing plan")
        self.assertNotContains(response, "Billing admins", status_code=200)
        self.assertNotContains(
            response,
            reverse("admin:billing_billing_change", args=(self.billing.pk,)),
            status_code=200,
        )


class BillingRemovalTest(RepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = create_test_user()
        self.admin = create_another_user()
        self.component = self.create_component()
        self.project = self.component.project
        self.billing = create_test_billing(self.owner)
        self.billing.add_project(self.project)
        self.project.add_user(self.admin, "Administration")
        self.client.force_login(self.admin)

    def age_owner_activity(self) -> None:
        from weblate.accounts.models import AccountActivity  # ruff: ignore[import-outside-top-level]

        old = timezone.now() - timedelta(days=91)
        User.objects.filter(pk=self.owner.pk).update(last_login=old, date_joined=old)
        AccountActivity.objects.filter(user=self.owner).update(last_activity=old)
        Change.objects.filter(user=self.owner).update(timestamp=old)

    def assert_no_workspace_access(self) -> None:
        self.assertEqual(
            set(
                self.billing.workspace.get_owners_group().user_set.values_list(
                    "pk", flat=True
                )
            ),
            {self.owner.pk},
        )
        self.assertEqual(
            self.client.get(self.billing.get_absolute_url()).status_code, 403
        )
        self.assertEqual(
            self.client.get(
                reverse("workspace-access", kwargs={"pk": self.billing.workspace_id})
            ).status_code,
            404,
        )
        self.assertFalse(
            self.billing.billinglog_set.filter(
                event=BillingEvent.ADMIN_ADDED_PROJECT
            ).exists()
        )

    def test_remove_translation_preserves_workspace_access(self) -> None:
        self.assert_no_workspace_access()
        translation_instance = self.component.translation_set.get(language_code="cs")
        translation_pk = translation_instance.pk
        path = translation_instance.get_url_path()
        response = self.client.post(
            reverse("remove", kwargs={"path": path}), {"confirm": "/".join(path)}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Translation.objects.filter(pk=translation_pk).exists())
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        self.assert_no_workspace_access()

    def test_remove_component_preserves_workspace_access(self) -> None:
        self.assert_no_workspace_access()
        component_pk = self.component.pk
        self.component.delete()
        self.assertFalse(Component.objects.filter(pk=component_pk).exists())
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        self.assert_no_workspace_access()

    def test_remove_one_of_two_projects_preserves_workspace_access(self) -> None:
        Project.objects.create(
            name="Other", slug="other", workspace=self.billing.workspace
        )
        self.project.delete()
        self.assert_no_workspace_access()

    def test_remove_last_project_keeps_billing_access(self) -> None:
        self.billing.workspace.get_owners_group().user_set.remove(self.owner)
        self.project.delete()
        self.assertFalse(self.billing.get_projects_queryset().exists())
        self.assertTrue(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )
        self.assertEqual(
            self.client.get(self.billing.get_absolute_url()).status_code, 200
        )

    def test_project_creator_does_not_gain_workspace_access(self) -> None:
        creator = create_another_user(suffix="-creator")
        creator.add_team(
            None,
            self.billing.workspace.setup_groups()[WORKSPACE_PROJECT_CREATORS_GROUP],
        )
        self.assertTrue(
            creator.has_perm("workspace.add_project", self.billing.workspace)
        )
        # Project.post_create gives project creators the Administration role.
        self.project.add_user(creator, "Administration")
        creator.clear_permissions_cache()
        self.assertTrue(creator.has_perm("project.edit", self.project))
        self.assertFalse(creator.has_perm("workspace.edit", self.billing.workspace))

        self.project.delete()

        self.assertEqual(
            set(
                self.billing.workspace.get_owners_group().user_set.values_list(
                    "pk", flat=True
                )
            ),
            {self.owner.pk},
        )
        self.client.force_login(creator)
        self.assertEqual(
            self.client.get(self.billing.get_absolute_url()).status_code, 403
        )

    def test_inactive_workspace_owner_allows_fallback(self) -> None:
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])

        self.project.delete()

        self.assertTrue(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )

    def test_owner_without_recent_activity_allows_fallback(self) -> None:
        self.age_owner_activity()

        self.project.delete()

        self.assertTrue(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )

    def test_recent_owner_sign_in_prevents_fallback(self) -> None:
        self.age_owner_activity()
        User.objects.filter(pk=self.owner.pk).update(last_login=timezone.now())

        self.project.delete()

        self.assert_no_workspace_access()

    def test_recent_owner_account_use_prevents_fallback(self) -> None:
        from weblate.accounts.models import AccountActivity  # ruff: ignore[import-outside-top-level]

        self.age_owner_activity()
        AccountActivity.objects.update_or_create(
            user=self.owner, defaults={"last_activity": timezone.now()}
        )

        self.project.delete()

        self.assert_no_workspace_access()

    @override_settings(INACTIVE_ACCOUNT_EXPIRY=0)
    def test_owner_session_records_activity_without_account_expiry(self) -> None:
        from weblate.accounts.models import AccountActivity  # ruff: ignore[import-outside-top-level]

        self.client.force_login(self.owner)
        self.age_owner_activity()
        cache.delete(f"account-activity:{self.owner.pk}")
        self.addCleanup(cache.delete, f"account-activity:{self.owner.pk}")

        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        last_activity = AccountActivity.objects.get(user=self.owner).last_activity
        assert last_activity is not None
        self.assertGreater(
            last_activity,
            timezone.now() - timedelta(minutes=1),
        )

        self.client.force_login(self.admin)
        self.project.delete()
        self.assert_no_workspace_access()

    def test_recent_owner_change_prevents_fallback(self) -> None:
        self.age_owner_activity()
        Change.objects.create(user=self.owner)

        self.project.delete()

        self.assert_no_workspace_access()

    def test_active_workspace_owner_without_2fa_prevents_fallback(self) -> None:
        owners_group = self.billing.workspace.get_owners_group()
        owners_group.enforced_2fa = True
        owners_group.save(update_fields=["enforced_2fa"])
        self.assertFalse(self.owner.has_perm("workspace.edit", self.billing.workspace))

        self.project.delete()

        self.assertFalse(owners_group.user_set.filter(pk=self.admin.pk).exists())

    def test_active_workspace_manager_does_not_suppress_owner_handoff(self) -> None:
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        manager = create_another_user(suffix="-workspace-manager")
        role = Role.objects.create(name="Workspace billing manager")
        role.permissions.add(Permission.objects.get(codename="workspace.edit"))
        group = Group.objects.create(
            name="Workspace billing managers",
            defining_workspace=self.billing.workspace,
        )
        group.roles.add(role)
        manager.add_team(None, group)
        self.assertTrue(manager.has_perm("workspace.edit", self.billing.workspace))

        self.project.delete()

        self.assertTrue(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )

    def test_global_manager_does_not_suppress_owner_handoff(self) -> None:
        self.billing.workspace.get_owners_group().user_set.remove(self.owner)
        manager = create_another_user(suffix="-global-manager")
        role = Role.objects.create(name="Two-factor billing manager")
        role.permissions.add(Permission.objects.get(codename="billing.manage"))
        group = Group.objects.create(name="Two-factor global billing managers")
        group.roles.add(role)
        group.enforced_2fa = True
        group.save(update_fields=["enforced_2fa"])
        manager.add_team(None, group)
        TOTPDevice.objects.create(user=manager, confirmed=True)
        manager.clear_permissions_cache()
        self.assertTrue(manager.has_perm("billing.manage"))

        self.project.delete()

        self.assertTrue(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )

    def test_active_superuser_does_not_suppress_owner_handoff(self) -> None:
        self.billing.workspace.get_owners_group().user_set.remove(self.owner)
        superuser = User.objects.create_user(
            username="billing-superuser", is_superuser=True
        )

        self.project.delete()

        self.assertTrue(superuser.is_active)
        self.assertTrue(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )

    def test_remove_last_project_does_not_promote_blocked_admin(self) -> None:
        self.billing.workspace.get_owners_group().user_set.remove(self.owner)
        UserBlock.objects.create(user=self.admin, project=self.project)
        self.assertFalse(self.admin.has_perm("project.edit", self.project))
        self.project.delete()
        self.assertFalse(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=self.admin.pk)
            .exists()
        )

    def test_remove_last_project_does_not_promote_bot(self) -> None:
        self.billing.workspace.get_owners_group().user_set.remove(self.owner)
        bot = User.objects.create_user(
            username="custom-billing-bot", is_bot=True, full_name="Billing bot"
        )
        self.project.add_user(bot, "Administration", allow_bot=True)
        self.assertTrue(bot.has_perm("project.edit", self.project))

        # Bypass task cleanup to verify the billing boundary independently.
        self.project.delete()

        self.assertFalse(
            self.billing.workspace.get_owners_group()
            .user_set.filter(pk=bot.pk)
            .exists()
        )
        self.assertFalse(
            self.billing.billinglog_set.filter(
                event=BillingEvent.ADMIN_ADDED_PROJECT, summary=bot.username
            ).exists()
        )

    def test_token_deleting_last_project_is_revoked(self) -> None:
        self.billing.workspace.get_owners_group().user_set.remove(self.owner)
        form = ProjectTokenCreateForm(
            self.project, {"full_name": "Billing token", "date_expires": ""}
        )
        self.assertTrue(form.is_valid(), form.errors)
        bot = form.save(acting_user=self.admin)
        # Cover tokens whose display name already matches a removed account.
        bot.full_name = "Deleted User"
        bot.save(update_fields=["full_name"])
        token = Token.objects.get(user=bot)
        headers = {"authorization": f"Token {token.key}"}
        original_username = bot.username
        self.client.logout()

        with patch("weblate.api.views.project_removal.delay") as removal:
            removal.return_value.id = "token-project-removal"
            response = self.client.delete(
                reverse("api:project-detail", kwargs={"slug": self.project.slug}),
                headers=headers,
            )
        self.assertEqual(response.status_code, 202)
        removal.assert_called_once_with(self.project.pk, bot.pk)
        project_removal.run(self.project.pk, bot.pk, backup=False)

        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())
        bot.refresh_from_db()
        self.assertFalse(bot.is_active)
        self.assertFalse(Token.objects.filter(pk=token.pk).exists())
        self.assertFalse(bot.groups.exists())
        self.assertEqual(
            set(
                self.billing.workspace.get_owners_group().user_set.values_list(
                    "pk", flat=True
                )
            ),
            {self.admin.pk},
        )
        audit = bot.auditlog_set.get(activity="token-removed")
        self.assertEqual(audit.params["username"], original_username)
        self.assertEqual(
            self.client.get(reverse("api:user-list"), headers=headers).status_code, 401
        )


class HostingTest(RepoTestCase):
    def get_user(self):
        user = User.objects.create_user(
            username="testuser", password="testpassword", full_name="Test User"
        )
        user.full_name = "First Second"
        user.email = "noreply@example.com"
        user.save()
        return user

    @override_settings(
        OFFER_HOSTING=True,
        ADMINS_HOSTING=["noreply@example.com"],
    )
    def test_hosting(self) -> None:
        """Test for hosting form with enabled hosting."""
        Plan.objects.create(price=0, slug="libre", name="Libre")
        user = self.get_user()
        self.client.login(username="testuser", password="testpassword")
        response = self.client.get(reverse("hosting"))
        self.assertContains(response, "trial")

        # Creating a trial
        response = self.client.post(reverse("trial"), {"plan": "libre"}, follow=True)
        self.assertContains(response, "Create project")
        # Flush outbox
        mail.outbox = []

        # Add component to a trial
        component = self.create_component()
        billing = Billing.objects.get(workspace__defined_groups__memberships__user=user)
        billing.add_project(component.project)

        # Not valid for libre
        self.assertFalse(billing.valid_libre)
        response = self.client.post(
            billing.get_absolute_url(),
            {"request": "1", "message": "msg"},
            follow=True,
        )
        self.assertNotContains(response, "Pending approval")

        # Add missing license info
        component.project.component_set.update(
            license="GPL-3.0-or-later", inherit_license=False
        )
        billing = Billing.objects.get(workspace__defined_groups__memberships__user=user)

        # Valid for libre
        self.assertTrue(billing.valid_libre)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                billing.get_absolute_url(),
                {"request": "1", "message": "msg"},
                follow=True,
            )
            self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, "Pending approval")

        # Verify message
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "[Weblate] Hosting request for Test")
        self.assertIn("testuser", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["noreply@example.com"])

        # Non-admin approval
        response = self.client.post(
            billing.get_absolute_url(),
            {"approve": "1"},
            follow=True,
        )
        self.assertContains(response, "Pending approval")

        # Admin extension
        user.is_superuser = True
        user.save()
        response = self.client.post(
            billing.get_absolute_url(),
            {"extend": "1"},
            follow=True,
        )
        self.assertContains(response, "Pending approval")

        # Admin approval
        user.is_superuser = True
        user.save()
        response = self.client.post(
            billing.get_absolute_url(),
            {"approve": "1"},
            follow=True,
        )
        self.assertNotContains(response, "Pending approval")

        billing.refresh_from_db()
        self.assertFalse(billing.libre_request_pending)
        component.add_alert("RepositoryChanges")
        component.alert_set.filter(name="RepositoryChanges").update(
            timestamp=timezone.now() - timedelta(days=100), dismissed_at=timezone.now()
        )
        response = self.client.get(component.get_absolute_url(), {"alerts": "1"})
        self.assertContains(response, "May affect Libre hosting")
        diagnostics_url = (
            f"{component.project.get_absolute_url()}?diagnostic_state=all#diagnostics"
        )
        with self.captureOnCommitCallbacks(execute=True):
            libre_cleanup_check()
        self.assertIn(diagnostics_url, mail.outbox[-1].body)
        response = self.client.get(
            reverse(
                "js-diagnostics", kwargs={"path": component.project.get_url_path()}
            ),
            {"diagnostic_state": "all"},
        )
        self.assertContains(response, "May affect Libre hosting")
        for url in (
            component.project.get_absolute_url(),
            billing.get_absolute_url(),
        ):
            response = self.client.get(url)
            self.assertContains(response, "Scheduled removal")
            self.assertContains(response, "Repository has changes.")
            self.assertContains(response, f'href="{diagnostics_url}"')
        response = self.client.get(reverse("manage-alerts"))
        self.assertContains(response, "Scheduled removal")
        self.assertContains(
            response,
            f'<a href="{component.project.get_absolute_url()}" class="btn btn-link">{component.project}</a>',
            html=True,
        )
        self.assertNotContains(response, "Resolve the issues below")
        billing.refresh_from_db()
        with patch(
            "weblate.billing.tasks.timezone.now",
            return_value=billing.libre_cleanup_trial_start,
        ):
            libre_cleanup_check()
        component.refresh_from_db()
        self.assertTrue(component.locked)
        component.delete_alert("RepositoryChanges")
        user.is_superuser = False
        user.save()
        response = self.client.get(billing.get_absolute_url())
        self.assertContains(response, "Request approval for Libre hosting")
        response = self.client.post(
            billing.get_absolute_url(),
            {"request": "1", "message": "Fixed"},
            follow=True,
        )
        self.assertContains(response, "Pending approval")
        call_command("extend_pending")
        billing.refresh_from_db()
        assert billing.expiry is not None
        self.assertGreater(billing.expiry, timezone.now() + timedelta(weeks=8))
        user.is_superuser = True
        user.save()
        response = self.client.get(reverse("manage-billing"))
        self.assertIn(billing, response.context["pending"])
        self.client.post(billing.get_absolute_url(), {"approve": "1"})
        billing.refresh_from_db()
        self.assertFalse(billing.libre_request_pending)
        self.assertEqual(billing.state, Billing.STATE_ACTIVE)
