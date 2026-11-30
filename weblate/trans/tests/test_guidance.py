# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for component guidance alerts."""

from __future__ import annotations

import os
import shutil
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property

from weblate.accounts.data import NotificationFrequency, NotificationScope
from weblate.addons.gettext import XgettextAddon
from weblate.auth.data import SELECTION_ALL
from weblate.auth.models import Group, Permission, Role, User
from weblate.screenshots.models import Screenshot
from weblate.screenshots.tasks import check_unused_screenshots
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.base import AlertSeverity, BaseAlert
from weblate.trans.alerts.community import (
    AddonRecommendationAlert,
    ChecklistAlert,
    MissingPushURL,
    MissingRepositoryErrorNotifications,
    MissingRepositoryHook,
    MissingSafeHTMLFlag,
    MissingScreenshots,
    MissingTranslationFlags,
    MissingTranslationInstructions,
    RecommendedConfigureAddon,
    RecommendedDjangoAddon,
    RecommendedGenerateMoAddon,
    RecommendedLinguasAddon,
    RecommendedMesonAddon,
    RecommendedSphinxAddon,
    RecommendedXgettextAddon,
)
from weblate.trans.alerts.config import MissingLicense, UnusedScreenshot
from weblate.trans.alerts.registry import get_alert_class, update_alerts
from weblate.trans.alerts.vcs import RepositoryOutdated
from weblate.trans.models import Project
from weblate.trans.templatetags.translations import component_alerts
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.trans.tests.utils import get_test_actor
from weblate.utils.docs import get_doc_url

if TYPE_CHECKING:
    from weblate.trans.models import Component


class RecommendedGenerateMoAddonTest(SimpleTestCase):
    def test_recommendation_ignores_invalid_translation_file(self) -> None:
        component = Mock()
        component.source_translation.id = 1
        translation = Mock()
        translation.get_filename.side_effect = ValidationError(
            "Invalid symbolic link in a repository."
        )
        component.translation_set.exclude.return_value = [translation]

        with patch.object(AddonRecommendationAlert, "is_relevant", return_value=True):
            self.assertFalse(RecommendedGenerateMoAddon.is_relevant(component))


class ExtractorGuidanceAlertTest(ReusableViewTestCase):
    @cached_property
    def git_repo_path(self) -> str:
        path = self.get_repo_path("test-guidance-repo.git")
        if os.path.exists(path):
            shutil.rmtree(path)
        shutil.copytree(self.git_base_repo_path, path)
        return path

    def create_component(self) -> Component:
        return self.create_po_new_base(new_lang="add")

    def test_xgettext_recommendation(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        alert_class = RecommendedXgettextAddon

        self.assertTrue(alert_class.is_relevant(self.component))

    def test_django_recommendation(self) -> None:
        self.component.new_base = "locale/django.pot"
        self.component.save(update_fields=["new_base"])

        alert_class = RecommendedDjangoAddon

        self.assertTrue(alert_class.is_relevant(self.component))

    def test_sphinx_recommendation(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        self.component.save(update_fields=["new_base"])
        docs_dir = Path(self.component.full_path) / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "conf.py").write_text("extensions = []\n", encoding="utf-8")
        (docs_dir / "index.rst").write_text("Heading\n=======\n", encoding="utf-8")

        alert_class = RecommendedSphinxAddon

        self.assertTrue(alert_class.is_relevant(self.component))

    def test_meson_recommendation(self) -> None:
        self.component.new_base = "po/messages.pot"
        self.component.save(update_fields=["new_base"])
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/main.c\n", encoding="utf-8")

        alert_class = RecommendedMesonAddon

        self.assertTrue(alert_class.is_relevant(self.component))

    def test_guidance_alert_severity(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        update_alerts(
            self.component,
            {
                MissingTranslationInstructions.__name__,
                RecommendedXgettextAddon.__name__,
            },
        )

        self.assertEqual(
            self.component.alert_set.get(
                name=MissingTranslationInstructions.__name__
            ).severity,
            AlertSeverity.WARNING,
        )
        self.assertEqual(
            self.component.alert_set.get(
                name=RecommendedXgettextAddon.__name__
            ).severity,
            AlertSeverity.INFO,
        )

    def test_guidance_alert_severity_and_dismissibility(self) -> None:
        expected = (
            (MissingSafeHTMLFlag, AlertSeverity.WARNING),
            (MissingScreenshots, AlertSeverity.INFO),
            (MissingTranslationFlags, AlertSeverity.INFO),
            (RecommendedConfigureAddon, AlertSeverity.INFO),
            (RecommendedDjangoAddon, AlertSeverity.INFO),
            (RecommendedGenerateMoAddon, AlertSeverity.INFO),
            (RecommendedLinguasAddon, AlertSeverity.INFO),
            (RecommendedMesonAddon, AlertSeverity.INFO),
            (RecommendedSphinxAddon, AlertSeverity.INFO),
            (RecommendedXgettextAddon, AlertSeverity.INFO),
            (UnusedScreenshot, AlertSeverity.WARNING),
        )

        for alert_class, severity in expected:
            with self.subTest(alert=alert_class.__name__):
                self.assertEqual(alert_class.severity, severity)
                self.assertTrue(alert_class.dismissible)

    def test_guidance_base_requires_passing_implementation(self) -> None:
        with self.assertRaises(NotImplementedError):
            ChecklistAlert.is_passing(self.component)

    def test_base_alert_empty_details_are_not_passing(self) -> None:
        class EmptyDetailsAlert(BaseAlert):
            @staticmethod
            def check_component(_component: object) -> dict[str, object]:
                return {}

        self.assertFalse(EmptyDetailsAlert.is_passing(self.component))

    def test_project_configure_uses_project_permission(self) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.add_alert(alert_name)
        alert = self.component.alert_set.get(name=alert_name)
        user = Mock(is_authenticated=True)
        user.has_perm.return_value = True

        context = MissingTranslationInstructions(alert).get_context(user)

        user.has_perm.assert_called_once_with("project.edit", self.component.project)
        self.assertTrue(context["can_configure"])
        self.assertEqual(
            context["configure_url"],
            reverse("settings", kwargs={"path": self.component.project.get_url_path()}),
        )

    def test_duplicate_configure_url_is_documentation_only(self) -> None:
        alert_name = MissingRepositoryHook.__name__
        self.component.add_alert(alert_name)
        alert = self.component.alert_set.get(name=alert_name)
        self.make_manager()

        rendered = MissingRepositoryHook(alert).render(self.user)
        doc_url = MissingRepositoryHook.get_doc_url(self.component, self.user)

        self.assertNotIn("btn btn-primary", rendered)
        self.assertNotIn(doc_url, rendered)
        self.assertEqual(alert.get_documentation_url(self.user), doc_url)

        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, doc_url, count=1)

    def test_repository_guidance_distinguishes_manual_directions(self) -> None:
        self.component.add_alert(MissingRepositoryHook.__name__)
        self.component.add_alert(MissingPushURL.__name__)

        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(response, "Repository updates are pulled manually.")
        self.assertContains(response, "Outbound translation delivery is manual.")
        self.assertContains(response, "pull or merge request integration")

    def test_repository_guidance_remote_owner(self) -> None:
        hook = MissingRepositoryHook.__name__
        push = MissingPushURL.__name__
        names = {hook, push}
        alerts = self.component.alert_set.filter(name__in=names).values_list(
            "name", flat=True
        )
        self.component.push = ""
        update_alerts(self.component, names)
        self.assertCountEqual(alerts, names)

        self.component.push = self.component.repo
        update_alerts(self.component, names)
        self.assertCountEqual(alerts.all(), [hook])

        self.component.push = ""
        self.component.change_set.create(action=ActionEvents.HOOK, user=self.user)
        update_alerts(self.component, names)
        self.assertCountEqual(alerts.all(), [push])

    def test_repository_guidance_clears_for_local_and_linked_components(self) -> None:
        local = self.project.scratch_create_component(
            "Local",
            "local",
            self.component.source_language,
            "po",
            acting_user=self.user,
        )
        remote_link = self.create_link_existing()
        local_link = self.create_link_existing(
            "Local link", "local-link", repo=local.get_repo_link_url()
        )
        names = {MissingRepositoryHook.__name__, MissingPushURL.__name__}
        for component in (local, local_link, remote_link):
            with self.subTest(component=component.slug):
                for name in names:
                    component.add_alert(name)
                update_alerts(component, names)
                self.assertFalse(component.alert_set.filter(name__in=names).exists())

    def test_unused_screenshot_does_not_make_component_problem(self) -> None:
        alert_name = UnusedScreenshot.__name__
        problem_alerts = {alert.name for alert in self.component.all_problem_alerts}
        self.component.add_alert(alert_name)

        alert = self.component.alert_set.get(name=alert_name)

        self.assertEqual(alert.severity, AlertSeverity.WARNING)
        self.assertEqual(
            {alert.name for alert in self.component.all_problem_alerts},
            problem_alerts,
        )

    def test_dismissed_unused_screenshot_visible_with_all_alerts(self) -> None:
        alert_name = UnusedScreenshot.__name__
        self.component.add_alert(alert_name)
        alert = self.component.alert_set.get(name=alert_name)
        alert.dismissed_at = timezone.now()
        alert.save(update_fields=["dismissed_at"])
        self.component.__dict__.pop("all_active_alerts", None)

        self.assertNotIn(
            alert_name, {alert.name for alert in self.component.all_active_alerts}
        )
        response = self.client.get(f"{self.component.get_absolute_url()}?alerts=1")
        self.assertContains(response, "Unused screenshot")

    def test_component_diagnostics_are_ordered(self) -> None:
        self.component.add_alert(RepositoryOutdated.__name__)
        self.component.add_alert(UnusedScreenshot.__name__)
        self.component.add_alert(MissingLicense.__name__)
        self.component.add_alert(MissingScreenshots.__name__)

        alert = self.component.alert_set.get(name=UnusedScreenshot.__name__)
        alert.dismissed_at = timezone.now()
        alert.save(update_fields=["dismissed_at"])

        response = self.client.get(self.component.get_absolute_url())
        alert_names = [alert.name for alert in response.context["alerts"]]
        content = response.content.decode()
        repository_alert = self.component.alert_set.get(
            name=RepositoryOutdated.__name__
        )
        license_alert = self.component.alert_set.get(name=MissingLicense.__name__)
        license_doc_url = get_doc_url(
            "admin/projects", "component-license", user=self.user
        )

        self.assertContains(response, "License info missing.")
        self.assertContains(response, "Repository outdated.")
        self.assertContains(
            response, repository_alert.get_documentation_url(self.user), count=1
        )
        self.assertEqual(
            license_alert.get_documentation_url(self.user), license_doc_url
        )
        self.assertEqual(
            MissingLicense.get_doc_url(self.component), "https://choosealicense.com/"
        )
        self.assertContains(response, license_doc_url, count=1)
        self.assertContains(response, "Improve source string screenshot coverage.")
        self.assertNotIn(UnusedScreenshot.__name__, alert_names)
        self.assertContains(
            response,
            '<span class="badge text-bg-danger">2'
            '<span class="visually-hidden">errors</span></span>',
            html=True,
        )
        self.assertContains(
            response, '<span class="badge text-bg-info">Information</span>', html=True
        )
        self.assertEqual(response.context["problem_alerts_count"], 2)
        self.assertLess(
            content.index("License info missing."),
            content.index("Repository outdated."),
        )
        self.assertLess(
            content.index("Repository outdated."),
            content.index("Improve source string screenshot coverage."),
        )
        self.assertEqual(
            alert_names,
            [
                MissingLicense.__name__,
                RepositoryOutdated.__name__,
                MissingScreenshots.__name__,
            ],
        )

        response = self.client.get(f"{self.component.get_absolute_url()}?alerts=1")
        alert_names = [alert.name for alert in response.context["alerts"]]
        content = response.content.decode()

        self.assertContains(
            response, '<span class="badge text-bg-warning">Warning</span>', html=True
        )
        self.assertLess(
            content.index("Repository outdated."),
            content.index("Unused screenshot"),
        )
        self.assertLess(
            content.index("Unused screenshot"),
            content.index("Improve source string screenshot coverage."),
        )
        self.assertEqual(
            alert_names,
            [
                MissingLicense.__name__,
                RepositoryOutdated.__name__,
                UnusedScreenshot.__name__,
                MissingScreenshots.__name__,
            ],
        )

    def assert_repository_error_notifications_alert(self, expected: bool) -> None:
        alert_name = MissingRepositoryErrorNotifications.__name__
        update_alerts(self.component, {alert_name})
        self.assertEqual(
            self.component.alert_set.filter(name=alert_name).exists(), expected
        )

    def test_repository_error_notifications_missing_without_maintainer(
        self,
    ) -> None:
        # The default administered-projects subscription does not reach anybody
        self.assert_repository_error_notifications_alert(True)

    def test_repository_error_notifications_reach_maintainer(self) -> None:
        self.make_manager()
        self.assert_repository_error_notifications_alert(False)

    def test_repository_error_notifications_muted_component(self) -> None:
        self.make_manager()
        for notification in ("NewAlertNotificaton", "MergeFailureNotification"):
            self.user.subscription_set.create(
                notification=notification,
                scope=NotificationScope.SCOPE_COMPONENT,
                component=self.component,
                frequency=NotificationFrequency.FREQ_NONE,
            )
        self.assert_repository_error_notifications_alert(True)

    def test_repository_error_notifications_need_permission(self) -> None:
        self.user.subscription_set.create(
            notification="MergeFailureNotification",
            scope=NotificationScope.SCOPE_ALL,
            frequency=NotificationFrequency.FREQ_INSTANT,
        )
        self.assert_repository_error_notifications_alert(True)

        self.project.add_user(self.user, "Administration")
        self.assert_repository_error_notifications_alert(False)

    def test_repository_error_notifications_query_count(self) -> None:
        for index in range(5):
            user = User.objects.create_user(
                f"watcher{index}", f"watcher{index}@example.org", "x"
            )
            user.profile.watched.add(self.project)
            for notification in ("NewAlertNotificaton", "MergeFailureNotification"):
                user.subscription_set.create(
                    notification=notification,
                    scope=NotificationScope.SCOPE_WATCHED,
                    frequency=NotificationFrequency.FREQ_INSTANT,
                )
        component = self.project.component_set.get(pk=self.component.pk)

        # The number of queries must not grow with subscribers who cannot act
        with self.assertNumQueries(9):
            self.assertFalse(MissingRepositoryErrorNotifications.is_passing(component))

    def subscribe_watchers(self, count: int, notifications: tuple[str, ...]) -> None:
        start = User.objects.filter(username__startswith="subscriber").count()
        for index in range(start, start + count):
            user = User.objects.create_user(
                f"subscriber{index}", f"subscriber{index}@example.org", "x"
            )
            for notification in notifications:
                user.subscription_set.create(
                    notification=notification,
                    scope=NotificationScope.SCOPE_ALL,
                    frequency=NotificationFrequency.FREQ_INSTANT,
                )

    def count_repository_error_notification_queries(self) -> int:
        component = self.project.component_set.get(pk=self.component.pk)
        with CaptureQueriesContext(connection) as context:
            self.assertFalse(MissingRepositoryErrorNotifications.is_passing(component))
        return len(context.captured_queries)

    def test_repository_error_notifications_linked_query_count(self) -> None:
        self.subscribe_watchers(3, ("NewAlertNotificaton",))
        self.create_link_existing()
        single = self.count_repository_error_notification_queries()

        self.create_link_existing(name="Test3", slug="test3")
        self.create_link_existing(name="Test4", slug="test4")
        # The repository owner permissions are shared by all linked components
        self.assertEqual(self.count_repository_error_notification_queries(), single)

    def test_repository_error_notifications_enforced_2fa_query_count(self) -> None:
        self.project.enforced_2fa = True
        self.project.save(update_fields=["enforced_2fa"])
        notifications = ("NewAlertNotificaton", "MergeFailureNotification")
        self.subscribe_watchers(2, notifications)
        for user in User.objects.filter(username__startswith="subscriber"):
            self.project.add_user(user, "Administration")
        few = self.count_repository_error_notification_queries()

        self.subscribe_watchers(6, notifications)
        for user in User.objects.filter(username__startswith="subscriber"):
            self.project.add_user(user, "Administration")
        # Second factors of maintainers are loaded together
        self.assertEqual(self.count_repository_error_notification_queries(), few)

    def test_repository_error_notifications_owner_checked_first(self) -> None:
        self.make_manager()
        component = self.project.component_set.get(pk=self.component.pk)
        with CaptureQueriesContext(connection) as context:
            self.assertTrue(MissingRepositoryErrorNotifications.is_passing(component))

        # Linked components are not inspected when the owner already passes
        self.create_link_existing()
        component = self.project.component_set.get(pk=self.component.pk)
        with self.assertNumQueries(len(context.captured_queries)):
            self.assertTrue(MissingRepositoryErrorNotifications.is_passing(component))

    def mute_repository_error_notifications(self, component: Component) -> None:
        for notification in ("NewAlertNotificaton", "MergeFailureNotification"):
            self.user.subscription_set.create(
                notification=notification,
                scope=NotificationScope.SCOPE_COMPONENT,
                component=component,
                frequency=NotificationFrequency.FREQ_NONE,
            )

    def test_repository_error_notifications_reach_linked_component(self) -> None:
        self.make_manager()
        self.mute_repository_error_notifications(self.component)
        self.assert_repository_error_notifications_alert(True)

        # Alerts are propagated to the linked component, which still notifies
        linked = self.create_link_existing()
        self.assert_repository_error_notifications_alert(False)

        self.mute_repository_error_notifications(linked)
        self.assert_repository_error_notifications_alert(True)

    def test_repository_error_notifications_repository_maintainer(self) -> None:
        self.assert_repository_error_notifications_alert(True)
        group = Group.objects.create(
            name="Repository maintainers", language_selection=SELECTION_ALL
        )
        group.components.add(self.component)
        role = Role.objects.create(name="Repository maintainer")
        role.permissions.add(Permission.objects.get(codename="vcs.update"))
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.has_perm("component.edit", self.component))

        alert = self.component.alert_set.get(
            name=MissingRepositoryErrorNotifications.__name__
        )
        context = alert.obj.get_context(self.user)
        self.assertTrue(context["can_configure"])
        self.assertEqual(
            context["configure_url"],
            MissingRepositoryErrorNotifications.get_url(self.component),
        )

    def test_repository_error_notifications_ignored_for_linked_component(
        self,
    ) -> None:
        linked = self.create_link_existing()
        alert_name = MissingRepositoryErrorNotifications.__name__
        update_alerts(linked, {alert_name})
        self.assertFalse(linked.alert_set.filter(name=alert_name).exists())

    def test_repository_error_notifications_configure_url(self) -> None:
        self.assertEqual(
            MissingRepositoryErrorNotifications.get_url(self.component),
            f"{reverse('profile')}?notify_component={self.component.pk}#notifications",
        )

    def test_guidance_alert_removed_when_passing(self) -> None:
        alert_name = MissingTranslationInstructions.__name__
        update_alerts(self.component, {alert_name})
        self.assertTrue(self.component.alert_set.filter(name=alert_name).exists())

        self.component.project.instructions = "Translate clearly."
        self.component.project.save(update_fields=["instructions"])

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_translation_instructions_recommend_topics(self) -> None:
        alert_name = MissingTranslationInstructions.__name__
        update_alerts(self.component, {alert_name})

        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(response, "How contributors should submit translations.")
        self.assertContains(response, "What review translators should expect.")
        self.assertContains(response, "How to report problems with source strings.")
        self.assertContains(
            response,
            "Where translations can be tested or when they are released.",
        )

    def test_translation_instructions_content_is_not_analyzed(self) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.project.instructions = "Brief project guidance."
        self.component.project.save(update_fields=["instructions"])

        update_alerts(self.component, {alert_name})

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_translation_instructions_guidance_not_created_on_project_save(
        self,
    ) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.project.instructions = "Translate clearly."
        self.component.project.save(update_fields=["instructions"])
        self.component.project.instructions = ""
        self.component.project.save(update_fields=["instructions"])

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_translation_instructions_guidance_not_created_when_access_opens(
        self,
    ) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.project.access_control = Project.ACCESS_PRIVATE
        self.component.project.save(update_fields=["access_control"])
        self.component.project.access_control = Project.ACCESS_PUBLIC
        self.component.project.save(update_fields=["access_control"])

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    @override_settings(REQUIRE_LOGIN=True)
    def test_translation_instructions_cleanup_not_run_on_unrelated_project_save(
        self,
    ) -> None:
        self.component.project.name = "Renamed project"

        with patch.object(
            Project, "_clear_translation_instructions_guidance_alert"
        ) as clear_alert:
            self.component.project.save(update_fields=["name"])

        clear_alert.assert_not_called()

    def test_translation_instructions_guidance_removed_when_access_closes(
        self,
    ) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.add_alert(alert_name)

        self.component.project.access_control = Project.ACCESS_PRIVATE
        self.component.project.save(update_fields=["access_control"])

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_translation_instructions_relevant_for_protected_project(self) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.project.access_control = Project.ACCESS_PROTECTED
        self.component.project.save(update_fields=["access_control"])

        update_alerts(self.component, {alert_name})

        self.assertTrue(self.component.alert_set.filter(name=alert_name).exists())

    def test_translation_instructions_ignored_for_private_project(self) -> None:
        alert_name = MissingTranslationInstructions.__name__
        self.component.project.access_control = Project.ACCESS_PRIVATE
        self.component.project.save(update_fields=["access_control"])

        update_alerts(self.component, {alert_name})

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    @override_settings(REQUIRE_LOGIN=True)
    def test_translation_instructions_ignored_when_login_required(self) -> None:
        alert_name = MissingTranslationInstructions.__name__

        update_alerts(self.component, {alert_name})

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_screenshot_guidance_clears_for_glossary(self) -> None:
        name = MissingScreenshots.__name__
        update_alerts(self.component, {name})
        self.assertTrue(self.component.alert_set.filter(name=name).exists())

        self.component.is_glossary = True
        with patch.object(MissingScreenshots, "get_coverage") as coverage:
            update_alerts(self.component, {name})
        coverage.assert_not_called()
        self.assertFalse(self.component.alert_set.filter(name=name).exists())

    def test_screenshot_guidance_still_relevant_for_private_project(self) -> None:
        alert_name = MissingScreenshots.__name__
        self.component.project.access_control = Project.ACCESS_PRIVATE
        self.component.project.save(update_fields=["access_control"])

        update_alerts(self.component, {alert_name})

        self.assertTrue(self.component.alert_set.filter(name=alert_name).exists())

    def test_translation_flags_guidance_still_relevant_for_private_project(
        self,
    ) -> None:
        alert_name = MissingTranslationFlags.__name__
        self.component.check_flags = ""
        self.component.save(update_fields=["check_flags"])
        self.component.source_translation.unit_set.update(extra_flags="")
        self.component.project.access_control = Project.ACCESS_PRIVATE
        self.component.project.save(update_fields=["access_control"])

        update_alerts(self.component, {alert_name})

        self.assertTrue(self.component.alert_set.filter(name=alert_name).exists())

    def test_screenshot_guidance_reports_distinct_source_coverage(self) -> None:
        alert_name = MissingScreenshots.__name__
        source_units = list(self.component.source_translation.unit_set.order_by("pk"))

        first = Screenshot.objects.create(
            name="First screenshot",
            image="screenshots/test.png",
            translation=self.component.source_translation,
        )
        first.units.add(source_units[0])
        second = Screenshot.objects.create(
            name="Second screenshot",
            image="screenshots/test-2.png",
            translation=self.component.source_translation,
        )
        second.units.add(source_units[0])

        alert = self.component.alert_set.get(name=alert_name)
        self.assertEqual(
            alert.details,
            {
                "with_screenshots": 1,
                "without_screenshots": len(source_units) - 1,
            },
        )

        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Source strings with screenshots")
        self.assertContains(response, "Source strings without screenshots")
        self.assertContains(response, "?q=has%3Ascreenshot")
        self.assertContains(response, "?q=NOT%20has%3Ascreenshot")

    def test_screenshot_guidance_removed_at_complete_coverage(self) -> None:
        alert_name = MissingScreenshots.__name__
        screenshot = Screenshot.objects.create(
            name="Screenshot",
            image="screenshots/test.png",
            translation=self.component.source_translation,
        )

        screenshot.units.add(*self.component.source_translation.unit_set.all())

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_source_import_refreshes_screenshot_coverage(self) -> None:
        alert_name = MissingScreenshots.__name__
        screenshot = Screenshot.objects.create(
            name="Screenshot",
            image="screenshots/test.png",
            translation=self.component.source_translation,
        )
        source_units = self.component.source_translation.unit_set.all()
        original_count = source_units.count()
        screenshot.units.add(*source_units)
        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

        source_filename = self.component.get_new_base_filename()
        self.assertIsNotNone(source_filename)
        source_path = Path(source_filename)
        source_path.write_text(
            source_path.read_text(encoding="utf-8")
            + '\n#: new.py:1\nmsgid "New source string"\nmsgstr ""\n',
            encoding="utf-8",
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.component.create_translations_immediate(force=True)

        updated_source_units = self.component.source_translation.unit_set
        with_screenshots = (
            updated_source_units.filter(screenshots__isnull=False).distinct().count()
        )
        updated_count = updated_source_units.count()
        self.assertEqual(updated_count, original_count + 1)
        alert = self.component.alert_set.get(name=alert_name)
        self.assertEqual(
            alert.details,
            {
                "with_screenshots": with_screenshots,
                "without_screenshots": updated_count - with_screenshots,
            },
        )

    def test_source_unit_deletion_refreshes_screenshot_coverage(self) -> None:
        alert_name = MissingScreenshots.__name__
        source_translation = self.component.source_translation
        source_units = list(source_translation.unit_set.order_by("pk"))
        self.assertGreaterEqual(len(source_units), 2)
        uncovered_units = source_units[-2:]
        screenshot = Screenshot.objects.create(
            name="Screenshot",
            image="screenshots/test.png",
            translation=source_translation,
        )
        screenshot.units.add(*source_units[:-2])

        alert = self.component.alert_set.get(name=alert_name)
        self.assertEqual(
            alert.details,
            {
                "with_screenshots": len(source_units) - 2,
                "without_screenshots": 2,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            source_translation.delete_unit(None, uncovered_units[0])

        alert.refresh_from_db()
        self.assertEqual(
            alert.details,
            {
                "with_screenshots": len(source_units) - 2,
                "without_screenshots": 1,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            source_translation.delete_unit(None, uncovered_units[1])

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_screenshot_coverage_change_reopens_dismissed_guidance(self) -> None:
        alert_name = MissingScreenshots.__name__
        update_alerts(self.component, {alert_name})
        alert = self.component.alert_set.get(name=alert_name)
        self.assertTrue(alert.dismiss(self.user))

        screenshot = Screenshot.objects.create(
            name="Screenshot",
            image="screenshots/test.png",
            translation=self.component.source_translation,
        )
        alert.refresh_from_db()
        self.assertTrue(alert.is_dismissed)

        screenshot.units.add(self.component.source_translation.unit_set.first())

        alert.refresh_from_db()
        self.assertFalse(alert.is_dismissed)

    def test_screenshot_guidance_created_when_covering_screenshot_is_deleted(
        self,
    ) -> None:
        alert_name = MissingScreenshots.__name__
        screenshot = Screenshot.objects.create(
            name="Screenshot",
            image="screenshots/test.png",
            translation=self.component.source_translation,
        )
        screenshot.units.add(*self.component.source_translation.unit_set.all())
        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

        screenshot.delete()

        self.assertTrue(self.component.alert_set.filter(name=alert_name).exists())

    def create_old_screenshot(self, name: str) -> Screenshot:
        screenshot = Screenshot.objects.create(
            name=name,
            image="screenshots/test.png",
            translation=self.component.source_translation,
        )
        Screenshot.objects.filter(pk=screenshot.pk).update(
            timestamp=timezone.now() - timedelta(minutes=5)
        )
        update_alerts(self.component, {UnusedScreenshot.__name__})
        return screenshot

    def test_delayed_check_skips_linked_and_deleted_screenshots(self) -> None:
        translation = self.component.source_translation
        linked = Screenshot.objects.create(name="Linked", translation=translation)
        deleted = Screenshot.objects.create(name="Deleted", translation=translation)
        linked.units.add(self.get_unit(translation=translation))
        deleted.delete()

        with patch(
            "django.utils.timezone.now",
            return_value=timezone.now() + timedelta(minutes=5),
        ):
            check_unused_screenshots(self.component.pk)

        self.assertFalse(
            self.component.alert_set.filter(name="UnusedScreenshot").exists()
        )

    def test_unassigned_screenshot_uses_separate_warning(self) -> None:
        screenshot = self.create_old_screenshot("Unassigned screenshot")

        self.assertTrue(
            self.component.alert_set.filter(name=UnusedScreenshot.__name__).exists()
        )
        unused = self.component.alert_set.get(name=UnusedScreenshot.__name__)
        self.assertEqual(unused.details, {"unassigned": 1})
        coverage = self.component.alert_set.get(name=MissingScreenshots.__name__)
        self.assertNotIn("unassigned", coverage.details)

        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "One screenshot has no string assigned to it.")
        self.assertContains(response, f'href="{screenshot.get_absolute_url()}"')

        unit = self.get_unit(translation=self.component.source_translation)
        screenshot.units.add(unit)

        self.assertFalse(
            self.component.alert_set.filter(name=UnusedScreenshot.__name__).exists()
        )

        screenshot.units.remove(unit)
        self.assertTrue(self.component.alert_set.filter(name=unused.name).exists())

    def test_unassigned_screenshot_legacy_alert_links_to_screenshot(self) -> None:
        screenshot = self.create_old_screenshot("Unassigned screenshot")
        alert = self.component.alert_set.get(name=UnusedScreenshot.__name__)
        alert.details = {"unassigned": 1}
        alert.save(update_fields=["details"])

        Screenshot.objects.create(
            name="Fresh", translation=self.component.source_translation
        )
        response = self.client.get(self.component.get_absolute_url())

        self.assertContains(response, f'href="{screenshot.get_absolute_url()}"')

    def test_unassigned_screenshot_keeps_legacy_dismissal(self) -> None:
        self.create_old_screenshot("Unassigned screenshot")
        alert = self.component.alert_set.get(name=UnusedScreenshot.__name__)
        alert.details = {"unassigned": 1}
        alert.save(update_fields=["details"])
        self.assertTrue(alert.dismiss(self.user))

        Screenshot.objects.create(
            name="Fresh", translation=self.component.source_translation
        )
        update_alerts(self.component, {UnusedScreenshot.__name__})
        alert.refresh_from_db()

        self.assertTrue(alert.is_dismissed)

    def test_multiple_unassigned_screenshots_link_to_filtered_list(self) -> None:
        self.create_old_screenshot("First unassigned screenshot")
        self.create_old_screenshot("Second unassigned screenshot")
        alert = self.component.alert_set.get(name=UnusedScreenshot.__name__)

        response = self.client.get(self.component.get_absolute_url())

        self.assertEqual(alert.details, {"unassigned": 2})
        self.assertContains(response, "2 screenshots have no string assigned to them.")
        self.assertContains(
            response,
            f"{reverse('screenshots', kwargs={'path': self.component.get_url_path()})}"
            "?q=NOT%20has%3Astring",
        )

    def test_addon_guidance_removed_when_addon_is_added(self) -> None:
        alert_name = RecommendedXgettextAddon.__name__
        self.component.add_alert(alert_name)

        XgettextAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_addon_guidance_not_created_when_addon_is_removed(self) -> None:
        alert_name = RecommendedXgettextAddon.__name__
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        addon.instance.delete()

        self.assertFalse(self.component.alert_set.filter(name=alert_name).exists())

    def test_existing_component_alert_removed_from_registry(self) -> None:
        with self.assertRaises(KeyError):
            get_alert_class("ExistingComponentAlerts")

    def test_guidance_alert_shows_tab_without_problem_indicator(self) -> None:
        self.component.alert_set.all().delete()
        self.component.__dict__.pop("all_alerts", None)
        self.component.__dict__.pop("all_active_alerts", None)
        self.component.__dict__.pop("all_problem_alerts", None)

        update_alerts(self.component, {MissingTranslationInstructions.__name__})

        self.assertTrue(self.component.all_active_alerts)
        self.assertFalse(self.component.all_problem_alerts)
        self.assertFalse(list(component_alerts(self.component, self.user)))
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, 'data-bs-target="#alerts"')
        self.assertEqual(response.context["problem_alerts_count"], 0)
        self.assertNotContains(response, "text-bg-danger")
