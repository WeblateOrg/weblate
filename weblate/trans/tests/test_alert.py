# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for alerts."""

from __future__ import annotations

import importlib
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.http import QueryDict
from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override as translation_override

from weblate.addons.gettext import MsgmergeAddon, SphinxAddon, XgettextAddon
from weblate.addons.models import Addon
from weblate.auth.bots import InternalBot
from weblate.auth.models import Group, Permission, Role, get_anonymous
from weblate.billing.models import LibreCheck, get_component_billing_alerts
from weblate.lang.models import Language
from weblate.machinery.models import MachineryInstallation
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.addons import AIEvaluationUnavailable
from weblate.trans.alerts.base import AlertSeverity, MultiAlert
from weblate.trans.alerts.config import BrokenBrowserURL
from weblate.trans.alerts.files import DuplicateString
from weblate.trans.alerts.registry import update_alerts
from weblate.trans.alerts.vcs import (
    REPOSITORY_DIVERGENCE_ALERTS,
    MergeFailure,
    PushFailure,
    RepositoryChanges,
    RepositoryErrorAlert,
    UpdateFailure,
)
from weblate.trans.diagnostics import DIAGNOSTICS_LINK_LIMIT, get_diagnostics_context
from weblate.trans.models import (
    Category,
    Change,
    Component,
    ComponentLink,
    Project,
    Translation,
    Unit,
)
from weblate.trans.models.alert import Alert
from weblate.trans.tasks import repository_alerts, update_repository_alerts
from weblate.trans.templatetags.translations import project_alerts
from weblate.trans.tests.test_views import ReusableViewTestCase, ViewTestCase
from weblate.trans.tests.utils import create_test_addon, get_test_actor
from weblate.utils.change_origin import acting_user_context
from weblate.utils.docs import get_doc_url
from weblate.utils.stats import ProjectLanguage
from weblate.utils.tests.network import mock_dns
from weblate.vcs.base import (
    RepositoryDiagnosis,
    RepositoryError,
    RepositoryInternalError,
    RepositoryStructuredError,
)
from weblate.vcs.git import GitRepository, LocalRepository, SubversionRepository
from weblate.vcs.github import GitHubAppCredentials
from weblate.vcs.mercurial import HgRepository
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from unittest.mock import Mock

    from weblate.auth.models import User
    from weblate.vcs.base import RepositoryConflicts


class WebsiteAlertSettingTest(ViewTestCase):
    """Test WEBSITE_ALERTS_ENABLED setting."""

    def create_component(self):
        return self._create_component("po", "po/*.po")

    @override_settings(WEBSITE_ALERTS_ENABLED=False)
    @patch("weblate.trans.alerts.config.get_uri_error", return_value="unreachable")
    def test_website_alerts_disabled(self, mocked_get_uri_error: Mock) -> None:
        """Test that website alerts are not created when setting is False."""
        self.project.web = "https://example.com/project"
        update_alerts(self.component, {"BrokenProjectURL"})
        self.assertFalse(
            self.component.alert_set.filter(name="BrokenProjectURL").exists()
        )
        mocked_get_uri_error.assert_not_called()

    @override_settings(WEBSITE_ALERTS_ENABLED=True)
    @patch("weblate.trans.alerts.config.get_uri_error", return_value="unreachable")
    @mock_dns("example.com")
    def test_website_alerts_enabled(self, mocked_get_uri_error: Mock) -> None:
        """Test that website alerts are created when setting is True."""
        self.project.web = "https://example.com/project"
        update_alerts(self.component, {"BrokenProjectURL"})
        self.assertTrue(
            self.component.alert_set.filter(name="BrokenProjectURL").exists()
        )
        mocked_get_uri_error.assert_called_once_with(
            "https://example.com/project", allow_private_targets=False
        )

    @override_settings(WEBSITE_ALERTS_ENABLED=True)
    @patch("weblate.trans.alerts.config.get_uri_error")
    def test_website_alert_uses_validator_error_without_fetch(
        self, mocked_get_uri_error: Mock
    ) -> None:
        self.project.web = "https://localhost/project"

        update_alerts(self.component, {"BrokenProjectURL"})

        self.assertTrue(
            self.component.alert_set.filter(name="BrokenProjectURL").exists()
        )
        self.assertEqual(
            self.component.alert_set.get(name="BrokenProjectURL").details["error"],
            "This URL is prohibited because it uses a restricted host.",
        )
        mocked_get_uri_error.assert_not_called()

    @override_settings(WEBSITE_ALERTS_ENABLED=True)
    @patch(
        "weblate.trans.alerts.config.validate_request_url",
        side_effect=ValidationError("URL domain is not allowed."),
    )
    @patch("weblate.trans.alerts.config.get_uri_error")
    def test_website_alert_uses_runtime_validation_without_fetch(
        self, mocked_get_uri_error: Mock, mocked_validate_request_url: Mock
    ) -> None:
        self.project.web = "https://public.example/project"

        update_alerts(self.component, {"BrokenProjectURL"})

        self.assertTrue(
            self.component.alert_set.filter(name="BrokenProjectURL").exists()
        )
        self.assertEqual(
            self.component.alert_set.get(name="BrokenProjectURL").details["error"],
            "URL domain is not allowed.",
        )
        mocked_validate_request_url.assert_called_once_with(
            "https://public.example/project", allow_private_targets=False
        )
        mocked_get_uri_error.assert_not_called()

    @override_settings(
        WEBSITE_ALERTS_ENABLED=True,
        PROJECT_WEB_RESTRICT_ALLOWLIST={"test"},
    )
    @patch("weblate.trans.alerts.config.get_uri_error", return_value=None)
    @patch("weblate.trans.alerts.config.validate_request_url")
    def test_website_alert_respects_project_allowlist(
        self, mocked_validate_request_url: Mock, mocked_get_uri_error: Mock
    ) -> None:
        self.project.web = "https://localhost/project"

        update_alerts(self.component, {"BrokenProjectURL"})

        self.assertFalse(
            self.component.alert_set.filter(name="BrokenProjectURL").exists()
        )
        mocked_validate_request_url.assert_called_once_with(
            "https://localhost/project", allow_private_targets=True
        )
        mocked_get_uri_error.assert_called_once_with(
            "https://localhost/project", allow_private_targets=True
        )


class AlertTest(ReusableViewTestCase):
    def create_component(self):
        return self._create_component("po", "po-duplicates/*.dpo", manage_units=True)

    def update_component_alerts(self, component: Component | None = None) -> Component:
        component = Component.objects.get(pk=(component or self.component).pk)
        with self.captureOnCommitCallbacks(execute=True):
            component.update_alerts()
        return component

    def get_problem_alert_names(self) -> set[str]:
        self.update_component_alerts()
        return set(
            self.component.alert_set.filter(
                severity__gte=AlertSeverity.ERROR
            ).values_list("name", flat=True)
        )

    @staticmethod
    def get_diagnostics_group(response, name: str):
        return next(
            group for group in response.context["diagnostics"] if group.name == name
        )

    def get_diagnostics_response(self, obj=None, data=None):
        obj = obj or self.project
        return self.client.get(
            reverse("js-diagnostics", kwargs={"path": obj.get_url_path()}), data
        )

    @patch("weblate.trans.alerts.config._get_validated_uri_error")
    def test_broken_translation_browser_url(self, mocked_uri_error: Mock) -> None:
        self.component.repoweb = "https://source.example.com/{{filename}}"
        self.component.repoweb_translations = (
            "https://translations.example.com/{{filename}}"
        )
        translation = (
            self.component.translation_set.exclude(
                language_id=self.component.source_language_id
            )
            .exclude(filename="")
            .first()
        )
        self.assertIsNotNone(translation)
        assert translation is not None
        self.assertEqual(self.component.source_translation.filename, "")
        mocked_uri_error.side_effect = (None, "translation browser failure")

        result = BrokenBrowserURL.check_component(self.component)

        assert isinstance(result, dict)
        self.assertEqual(result["error"], "translation browser failure")
        self.assertEqual(
            result["link"],
            f"https://translations.example.com/{translation.filename}",
        )
        self.assertEqual(mocked_uri_error.call_count, 2)

    @patch(
        "weblate.trans.alerts.config._get_validated_uri_error",
        return_value="translation browser failure",
    )
    def test_broken_translation_browser_url_without_source_browser(
        self, mocked_uri_error: Mock
    ) -> None:
        self.component.repoweb = ""
        self.component.repoweb_translations = (
            "https://translations.example.com/{{filename}}"
        )
        translation = (
            self.component.translation_set.exclude(
                language_id=self.component.source_language_id
            )
            .exclude(filename="")
            .first()
        )
        self.assertIsNotNone(translation)
        assert translation is not None
        self.assertEqual(self.component.source_translation.filename, "")

        result = BrokenBrowserURL.check_component(self.component)

        assert isinstance(result, dict)
        self.assertEqual(result["error"], "translation browser failure")
        self.assertEqual(
            result["link"],
            f"https://translations.example.com/{translation.filename}",
        )
        mocked_uri_error.assert_called_once()

    @patch("weblate.trans.alerts.config._get_validated_uri_error", return_value=None)
    def test_working_translation_browser_url(self, mocked_uri_error: Mock) -> None:
        self.component.repoweb = ""
        self.component.repoweb_translations = (
            "https://translations.example.com/{{filename}}"
        )
        translation = (
            self.component.translation_set.exclude(
                language_id=self.component.source_language_id
            )
            .exclude(filename="")
            .first()
        )
        self.assertIsNotNone(translation)
        assert translation is not None

        result = BrokenBrowserURL.check_component(self.component)

        self.assertIs(result, False)
        mocked_uri_error.assert_called_once()
        self.assertEqual(
            mocked_uri_error.call_args.args[0],
            f"https://translations.example.com/{translation.filename}",
        )

    @patch("weblate.trans.alerts.config._get_validated_uri_error")
    def test_translation_browser_url_without_non_source_translation(
        self, mocked_uri_error: Mock
    ) -> None:
        self.component.repoweb = ""
        self.component.repoweb_translations = (
            "https://translations.example.com/{{filename}}"
        )
        self.component.translation_set.exclude(
            language_id=self.component.source_language_id
        ).delete()

        result = BrokenBrowserURL.check_component(self.component)

        self.assertIs(result, False)
        mocked_uri_error.assert_not_called()

    @patch("weblate.trans.alerts.config._get_validated_uri_error")
    def test_browser_url_locations_share_render_budget(
        self, mocked_uri_error: Mock
    ) -> None:
        self.component.repoweb = "https://source.example.com/{{filename}}"
        self.component.repoweb_translations = (
            "https://translations.example.com/{{filename}}"
        )
        Unit.objects.filter(translation__component=self.component).update(
            location="first.c:1, second.c:2, third.c:3"
        )

        with (
            patch("weblate.utils.render_policy.WORK_LIMIT", 1),
            patch("weblate.trans.models.component.log_handled_exception") as log,
        ):
            result = BrokenBrowserURL.check_component(self.component)

        self.assertIs(result, False)
        log.assert_called_once()
        mocked_uri_error.assert_not_called()

    def test_alert_class_metadata_does_not_initialize_alert_object(self) -> None:
        details = {"occurrences": [{"language_code": "cs"}]}
        self.component.add_alert("UnusedGlossaryLanguage", **details)
        alert = self.component.alert_set.get(name="UnusedGlossaryLanguage")

        self.assertNotIn("alert_class", alert.__dict__)
        alert_class = alert.alert_class

        self.assertIn("alert_class", alert.__dict__)
        self.assertIs(alert.alert_class, alert_class)
        self.assertEqual(alert.category, "configuration")
        self.assertNotIn("obj", alert.__dict__)
        self.assertEqual(alert.details, details)

    def test_project_diagnostics_loads_lazily_for_authenticated_users(self) -> None:
        with patch("weblate.trans.views.js.get_diagnostics_context") as get_diagnostics:
            response = self.client.get(
                self.project.get_absolute_url(),
                {"diagnostic_state": "dismissed"},
            )

        self.assertContains(response, 'data-bs-target="#diagnostics"')
        self.assertContains(
            response,
            f"{reverse('js-diagnostics', kwargs={'path': self.project.get_url_path()})}?diagnostic_state=dismissed",
        )
        get_diagnostics.assert_not_called()

    def test_project_diagnostics_requires_authentication(self) -> None:
        url = reverse("js-diagnostics", kwargs={"path": self.project.get_url_path()})
        self.client.logout()

        response = self.client.get(self.project.get_absolute_url())
        self.assertNotContains(response, 'data-bs-target="#diagnostics"')
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('login')}?next={url}")

    def test_project_diagnostics_group_by_type(self) -> None:
        other = self._create_component(
            "po", "other/*.po", project=self.project, name="Other"
        )
        self.component.add_alert(
            "ParseError", occurrences=[{"filename": "first.po", "error": "first"}]
        )
        other.add_alert(
            "ParseError", occurrences=[{"filename": "second.po", "error": "second"}]
        )
        self.component.add_alert("MissingTranslationInstructions")
        other.add_alert("MissingTranslationInstructions")

        response = self.get_diagnostics_response()

        parse_group = self.get_diagnostics_group(response, "ParseError")
        self.assertEqual(parse_group.components, [other, self.component])
        instructions_group = self.get_diagnostics_group(
            response, "MissingTranslationInstructions"
        )
        self.assertEqual(instructions_group.projects, [self.project])
        self.assertEqual(instructions_group.active_count, 2)
        self.assertEqual(instructions_group.project_components, [(self.project, other)])
        self.assertContains(
            response,
            f"{other.get_absolute_url()}?alerts=1#alerts",
        )

    def test_project_diagnostics_caps_component_links(self) -> None:
        components = Component.objects.bulk_create(
            [
                Component(
                    name=f"Component {index:02}",
                    slug=f"component-{index:02}",
                    project=self.project,
                    repo="local:",
                    filemask=f"component-{index:02}/*.po",
                    file_format="po",
                )
                for index in range(DIAGNOSTICS_LINK_LIMIT + 2)
            ]
        )
        Alert.objects.bulk_create(
            [
                Alert(
                    component=component,
                    name="ParseError",
                    severity=AlertSeverity.ERROR,
                    details={"occurrences": []},
                )
                for component in components
            ]
        )

        response = self.get_diagnostics_response()
        group = self.get_diagnostics_group(response, "ParseError")

        self.assertEqual(len(group.components), DIAGNOSTICS_LINK_LIMIT)
        self.assertEqual(group.affected_count, DIAGNOSTICS_LINK_LIMIT + 2)
        self.assertEqual(group.hidden_count, 2)
        self.assertContains(response, "2 more affected components.")

    def test_workspace_diagnostics_caps_project_links(self) -> None:
        workspace = Workspace.objects.create(name="Large diagnostics workspace")
        projects = Project.objects.bulk_create(
            [
                Project(
                    name=f"Project {index:02}",
                    slug=f"project-{index:02}",
                    web="https://example.com/",
                    workspace=workspace,
                )
                for index in range(DIAGNOSTICS_LINK_LIMIT + 2)
            ]
        )
        components = Component.objects.bulk_create(
            [
                Component(
                    name="Component",
                    slug="component",
                    project=project,
                    repo="local:",
                    filemask="*.po",
                    file_format="po",
                )
                for project in projects
            ]
        )
        Alert.objects.bulk_create(
            [
                Alert(
                    component=component,
                    name="MissingTranslationInstructions",
                    severity=AlertSeverity.INFO,
                )
                for component in components
            ]
        )

        with CaptureQueriesContext(connection) as queries:
            context = get_diagnostics_context(
                QueryDict(),
                self.user,
                Component.objects.filter(project__in=projects),
            )
        group = next(
            item
            for item in context["diagnostics"]
            if item.name == "MissingTranslationInstructions"
        )

        self.assertEqual(len(group.projects), DIAGNOSTICS_LINK_LIMIT)
        self.assertEqual(group.affected_count, DIAGNOSTICS_LINK_LIMIT + 2)
        self.assertEqual(group.hidden_count, 2)
        self.assertTrue(
            any(
                "ROW_NUMBER()" in query["sql"] and "<= 20" in query["sql"]
                for query in queries
            )
        )

    def test_project_diagnostics_prefetch_category_ancestors(self) -> None:
        root = Category.objects.create(name="Root", slug="root", project=self.project)
        parent = Category.objects.create(
            name="Parent", slug="parent", project=self.project, category=root
        )
        category = Category.objects.create(
            name="Category", slug="category", project=self.project, category=parent
        )
        component = self._create_component(
            "po",
            "categorized/*.po",
            project=self.project,
            category=category,
            name="Categorized",
        )
        component.add_alert("ParseError", occurrences=[])

        response = self.get_diagnostics_response()
        group = self.get_diagnostics_group(response, "ParseError")
        categorized = next(
            current for current in group.components if current.pk == component.pk
        )

        with self.assertNumQueries(0):
            self.assertEqual(
                categorized.get_absolute_url(),
                "/projects/test/root/parent/category/categorized/",
            )
        self.assertContains(response, "Test/Root/Parent/Category/Categorized")
        with self.assertNumQueries(0):
            self.assertEqual(str(categorized), "Test/Root/Parent/Category/Categorized")
        self.assertIn("commit_message", categorized.get_deferred_fields())
        self.assertIn("instructions", categorized.project.get_deferred_fields())

    def test_project_diagnostics_actionable_does_not_construct_multi_alert(
        self,
    ) -> None:
        self.component.add_alert("DuplicateString", occurrences=[])
        self.make_manager()
        self.user.clear_permissions_cache()

        with patch.object(
            MultiAlert,
            "process_occurrences",
            side_effect=AssertionError("MultiAlert was constructed"),
        ):
            context = get_diagnostics_context(
                QueryDict("diagnostic_actionable=on"),
                self.user,
                Component.objects.filter(pk=self.component.pk),
            )

        self.assertIn(
            "DuplicateString", {group.name for group in context["diagnostics"]}
        )

    def test_ai_evaluation_slug_availability(self) -> None:
        installation = MachineryInstallation.objects.create(
            project=self.project, engine="openai", slug="review"
        )
        replacement = MachineryInstallation.objects.create(
            project=self.project, engine="openai"
        )
        addon = SimpleNamespace(
            is_valid=True,
            name="weblate.ai.quality",
            pk=1,
            addon=SimpleNamespace(
                get_configuration=lambda: {"service": "openai:review"}
            ),
        )
        with patch("weblate.addons.ai.effective_evaluator", return_value=addon):
            self.assertFalse(AIEvaluationUnavailable.check_component(self.component))
            installation.slug = ""
            installation.save(update_fields=["slug"])
            self.assertTrue(AIEvaluationUnavailable.check_component(self.component))
            replacement.slug = "review"
            replacement.save(update_fields=["slug"])
            self.assertFalse(AIEvaluationUnavailable.check_component(self.component))

    @override_settings(
        WEBLATE_ADDONS=(
            *settings.WEBLATE_ADDONS,
            "weblate.addons.example_pre.ExamplePreAddon",
        )
    )
    def test_addon_error_configuration_links(self) -> None:
        category = Category.objects.create(
            project=self.project, name="Category", slug="category"
        )
        self.component.category = category
        self.component.save(update_fields=["category"])
        self.user.is_superuser = True
        for name, addon_name in (
            ("AddonScriptError", "weblate.example.pre"),
            ("MsgmergeAddonError", "weblate.gettext.msgmerge"),
            ("ExtractPotAddonError", "weblate.gettext.xgettext"),
            ("CDNAddonError", "weblate.cdn.cdnjs"),
            ("AIEvaluationUnavailable", "weblate.ai.quality"),
        ):
            for scope in (
                {"component": self.component},
                {"category": category},
                {"project": self.project},
                {},
            ):
                with self.subTest(name=name, scope=scope):
                    addon = create_test_addon(
                        acting_user=self.user, name=addon_name, **scope
                    )
                    self.component.drop_addons_cache()
                    for identity in (
                        {},
                        {"addon": addon.name, "addon_id": str(addon.pk)},
                    ):
                        occurrence = {
                            "command": "test",
                            "error": "failure",
                            "output": "",
                            "filename": "test.html",
                            **identity,
                        }
                        self.component.add_alert(name, occurrences=[occurrence])
                        alert = self.component.alert_set.get(name=name)
                        self.assertIn(addon.get_absolute_url(), alert.render(self.user))
                        self.assertNotIn(
                            addon.get_absolute_url(), alert.render(get_anonymous())
                        )
                    self.component.add_alert(
                        name, occurrences=[{**occurrence, "addon_id": "-1"}]
                    )
                    self.assertNotIn(
                        addon.get_absolute_url(),
                        self.component.alert_set.get(name=name).render(self.user),
                    )
                    url = addon.get_absolute_url()
                    Addon.objects.filter(pk=addon.pk).delete()
                    self.component.drop_addons_cache()
                    self.assertNotIn(url, alert.render(self.user))

    @patch.object(MsgmergeAddon, "repo_scope", True)
    def test_repository_addon_error_configuration_link(self) -> None:
        owner = self._create_component(
            "po", "other/*.po", project=self.project, name="Other"
        )
        Component.objects.filter(pk=self.component.pk).update(linked_component=owner)
        self.component.refresh_from_db()
        addon = create_test_addon(
            acting_user=get_test_actor(self),
            name="weblate.gettext.msgmerge",
            component=owner,
            repo_scope=True,
        )
        self.component.drop_addons_cache()
        self.component.add_alert(
            "MsgmergeAddonError",
            occurrences=[
                {
                    "addon": addon.name,
                    "addon_id": str(addon.pk),
                    "command": "msgmerge",
                    "error": "failure",
                    "output": "",
                }
            ],
        )
        self.user.is_superuser = True
        alert = self.component.alert_set.get(name="MsgmergeAddonError")
        self.assertIn(addon.get_absolute_url(), alert.render(self.user))

    def test_project_diagnostics_bulk_loads_actionable_addons(self) -> None:
        other = self._create_component(
            "po", "other/*.po", project=self.project, name="Other"
        )
        role = Role.objects.create(name="Diagnostics add-on manager")
        role.permissions.add(Permission.objects.get(codename="management.addons"))
        group = Group.objects.create(name="Diagnostics add-on managers")
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("management.addons"))
        addon = create_test_addon(
            acting_user=get_test_actor(self), name="weblate.gettext.msgmerge"
        )
        details = {
            "occurrences": [
                {
                    "addon": addon.name,
                    "addon_id": str(addon.pk),
                    "command": "msgmerge",
                    "error": "failure",
                }
            ]
        }
        self.component.add_alert("MsgmergeAddonError", **details)
        other.add_alert("MsgmergeAddonError", **details)

        with (
            patch.object(
                MultiAlert,
                "process_occurrences",
                side_effect=AssertionError("MultiAlert was constructed"),
            ),
            # Includes repository-owner loading and two component-visibility
            # scope checks for repository-conflict filtering.
            self.assertNumQueries(14),
        ):
            context = get_diagnostics_context(
                QueryDict("diagnostic_actionable=on"),
                self.user,
                Component.objects.filter(project=self.project),
            )

        group = next(
            item for item in context["diagnostics"] if item.name == "MsgmergeAddonError"
        )
        self.assertEqual(group.components, [other, self.component])

    def test_project_diagnostics_filters(self) -> None:
        self.component.add_alert("ParseError", occurrences=[])
        self.component.add_alert("UnusedScreenshot")
        dismissed = self.component.alert_set.get(name="UnusedScreenshot")
        dismissed.dismiss(self.user)

        response = self.get_diagnostics_response()
        names = {group.name for group in response.context["diagnostics"]}
        self.assertIn("ParseError", names)
        self.assertNotIn("UnusedScreenshot", names)

        response = self.get_diagnostics_response(
            data={
                "diagnostic_state": "dismissed",
                "diagnostic_severity": AlertSeverity.WARNING,
                "diagnostic_category": "configuration",
            },
        )
        self.assertEqual(
            {group.name for group in response.context["diagnostics"]},
            {"UnusedScreenshot"},
        )

        other = self._create_component(
            "po", "other/*.po", project=self.project, name="Other"
        )
        other.add_alert("UnusedScreenshot")
        response = self.get_diagnostics_response(
            data={
                "diagnostic_state": "all",
                "diagnostic_severity": AlertSeverity.WARNING,
                "diagnostic_category": "configuration",
            },
        )
        group = self.get_diagnostics_group(response, "UnusedScreenshot")
        self.assertEqual(group.active_count, 1)
        self.assertEqual(group.dismissed_count, 1)

    def test_project_diagnostics_actionable_filter(self) -> None:
        self.component.add_alert("MissingTranslationInstructions")
        self.component.add_alert("MissingScreenshots")
        query = {"diagnostic_actionable": "on"}

        response = self.get_diagnostics_response(data=query)
        self.assertEqual(response.context["diagnostics"], [])

        self.make_manager()
        self.client.login(username="testuser", password="testpassword")
        response = self.get_diagnostics_response(data=query)
        self.assertIn(
            "MissingTranslationInstructions",
            {group.name for group in response.context["diagnostics"]},
        )
        response = self.get_diagnostics_response(
            data={
                **query,
                "diagnostic_severity": AlertSeverity.INFO,
            }
        )
        self.assertEqual(
            {group.name for group in response.context["diagnostics"]},
            {"MissingScreenshots"},
        )

    def test_project_diagnostics_excludes_shared_and_restricted_components(
        self,
    ) -> None:
        target = Project.objects.create(
            name="Shared target", slug="shared-target", web="https://example.com/"
        )
        ComponentLink.objects.create(component=self.component, project=target)
        self.component.add_alert("ParseError", occurrences=[])

        response = self.get_diagnostics_response(target)
        self.assertEqual(response.context["diagnostics"], [])

        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        response = self.get_diagnostics_response()
        self.assertEqual(response.context["diagnostics"], [])

    def test_workspace_diagnostics_group_across_projects(self) -> None:
        workspace = Workspace.objects.create(name="Diagnostics workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        other_project = self.create_project(
            name="Other project", slug="other-project", workspace=workspace
        )
        other = self._create_component(
            "po", "other/*.po", project=other_project, name="Other"
        )
        self.component.add_alert("ParseError", occurrences=[])
        other.add_alert("ParseError", occurrences=[])
        self.component.add_alert("MissingTranslationInstructions")
        other.add_alert("MissingTranslationInstructions")

        with patch("weblate.trans.views.js.get_diagnostics_context") as get_diagnostics:
            page_response = self.client.get(workspace.get_absolute_url())
        self.assertContains(page_response, 'data-bs-target="#diagnostics"')
        self.assertContains(
            page_response,
            reverse("js-diagnostics", kwargs={"path": workspace.get_url_path()}),
        )
        get_diagnostics.assert_not_called()

        response = self.get_diagnostics_response(workspace)

        parse_group = self.get_diagnostics_group(response, "ParseError")
        self.assertEqual(parse_group.components, [other, self.component])
        instructions_group = self.get_diagnostics_group(
            response, "MissingTranslationInstructions"
        )
        self.assertEqual(
            instructions_group.projects,
            [other_project, self.project],
        )

    def test_duplicates(self) -> None:
        self.assertEqual(
            self.get_problem_alert_names(),
            {
                "DuplicateLanguage",
                "DuplicateString",
                "BrokenBrowserURL",
                "BrokenProjectURL",
            },
        )
        alert = self.component.alert_set.get(name="DuplicateLanguage")
        self.assertEqual(alert.details["occurrences"][0]["language_code"], "cs")
        alert = self.component.alert_set.get(name="DuplicateString")
        self.assertIn("1 occurrence found.", alert.render(self.user))
        occurrences = alert.details["occurrences"]
        self.assertEqual(len(occurrences), 1)
        self.assertEqual(occurrences[0]["source"], "Thank you for using Weblate.")
        # There should be single unit
        unit = Unit.objects.filter(
            pk__in={item["unit_pk"] for item in occurrences}
        ).get()
        # Remove the unit
        with self.captureOnCommitCallbacks(execute=True):
            unit.translation.delete_unit(None, unit)

        # The alert should have been removed now
        self.assertEqual(
            self.get_problem_alert_names(),
            {
                "DuplicateLanguage",
                "BrokenBrowserURL",
                "BrokenProjectURL",
            },
        )

    def test_truncated_occurrence_summary(self) -> None:
        self.component.add_alert(
            "ParseError",
            occurrences=[
                {"filename": f"file-{number}.po", "error": "Parse failed"}
                for number in range(101)
            ],
        )
        rendered = self.component.alert_set.get(name="ParseError").render(self.user)
        self.assertIn("Showing the first 100 of 101 occurrences.", rendered)
        self.assertIn("file-99.po", rendered)
        self.assertNotIn("file-100.po", rendered)

    def test_duplicate_cleanup_groups(self) -> None:
        component = self._create_component(
            "po", "po/*.po", name="Grouped", project=self.project
        )
        translations = list(
            component.translation_set.exclude(filename="").order_by("pk")[:2]
        )
        self.assertEqual(len(translations), 2)
        first, second = [translation.unit_set.first() for translation in translations]
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        assert first is not None
        assert second is not None
        occurrences = [
            {"unit_pk": first.pk, "language_code": first.translation.language.code},
            {"unit_pk": second.pk, "language_code": second.translation.language.code},
            {"unit_pk": first.pk, "language_code": first.translation.language.code},
            {"unit_pk": -1, "language_code": "cs", "source": "Missing unit source"},
        ]
        component.add_alert("DuplicateString", occurrences=occurrences)
        instance = component.alert_set.get(name="DuplicateString")
        self.assertIn("4 occurrences found.", instance.render(self.user))
        all_translations = {translation.pk for translation in translations}
        for supported, allowed in (
            (True, all_translations),
            (True, {translations[0].pk}),
            (False, all_translations),
            (True, set()),
        ):
            with (
                self.subTest(supported=supported, allowed=allowed),
                patch.object(
                    Translation,
                    "supports_remove_duplicate_units",
                    return_value=supported,
                ),
                translation_override("en"),
            ):
                user = SimpleNamespace(
                    has_perm=lambda permission, obj, allowed=allowed: (
                        permission == "vcs.reset" and obj.pk in allowed
                    )
                )
                alert = DuplicateString(instance, instance.details["occurrences"])
                rendered = render_to_string(
                    "trans/alert/duplicatestring.html",
                    alert.get_context(cast("User", user)),
                )
                rows = (
                    rendered.split("<tbody>")[1].split("</tbody>")[0].split("<tr>")[1:]
                )
                self.assertEqual(len(rows), 3)
                for row, translation, unit, count in zip(
                    rows, translations, (first, second), (2, 1), strict=False
                ):
                    self.assertIn(translation.filename, row)
                    self.assertIn(str(translation.language), row)
                    self.assertEqual(
                        row.count(f'href="{unit.get_absolute_url()}"'), count
                    )
                    cleanup_url = reverse(
                        "remove_duplicate_units",
                        kwargs={"path": translation.get_url_path()},
                    )
                    if supported and translation.pk in allowed:
                        self.assertIn(f'data-href="{cleanup_url}"', row)
                        self.assertIn(
                            '<span aria-hidden="true">Remove duplicate strings</span>',
                            row,
                        )
                        self.assertIn(
                            f'<span class="visually-hidden">Remove duplicate strings from {translation.language} ({translation.filename})</span>',
                            row,
                        )
                        self.assertEqual(
                            row.count('class="btn btn-danger link-post"'), 1
                        )
                    else:
                        self.assertNotIn("link-post", row)
                self.assertIn("Missing unit source", rows[2])
                self.assertNotIn("link-post", rows[2])

    def test_duplicate_cleanup_missing_filename(self) -> None:
        instance = self.component.alert_set.get(name="DuplicateString")
        alert = DuplicateString(instance, instance.details["occurrences"])
        alert.occurrences[0]["unit"].translation.filename = ""
        group = alert.get_analysis()["translation_groups"][0]
        self.assertFalse(group["can_cleanup"])
        self.assertEqual(len(group["occurrences"]), 1)

    def test_unused_enforced(self) -> None:
        self.assertEqual(
            self.get_problem_alert_names(),
            {
                "DuplicateLanguage",
                "DuplicateString",
                "BrokenBrowserURL",
                "BrokenProjectURL",
            },
        )
        self.component.enforced_checks = ["es_format"]
        with self.captureOnCommitCallbacks(execute=True):
            self.component.save()
        self.assertEqual(
            self.get_problem_alert_names(),
            {
                "DuplicateLanguage",
                "DuplicateString",
                "BrokenBrowserURL",
                "BrokenProjectURL",
                "UnusedEnforcedCheck",
            },
        )

    def test_dismiss(self) -> None:
        self.update_component_alerts()
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "BrokenBrowserURL", "reason": "Expected authentication"},
        )
        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        alert = self.component.alert_set.get(name="BrokenBrowserURL")
        self.assertIsNotNone(alert.dismissed_at)
        self.assertEqual(alert.dismissed_by, self.user)
        self.assertEqual(alert.dismissal_reason, "Expected authentication")
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_DISMISSED, alert=alert, user=self.user
            ).exists()
        )
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Expected authentication")

        self.client.logout()
        response = self.client.get(self.component.get_absolute_url())
        self.assertNotContains(response, "Expected authentication")

    def test_project_maintainer_can_dismiss_project_wide_alert(self) -> None:
        role = Role.objects.create(name="Project alert maintainer")
        role.permissions.add(Permission.objects.get(codename="project.edit"))
        group = Group.objects.create(name="Project alert maintainers")
        group.roles.add(role)
        group.projects.add(self.component.project)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("project.edit", self.component.project))
        self.assertTrue(self.user.has_perm("component.edit", self.component))
        self.component.add_alert("BrokenProjectURL", error="failure")

        response = self.client.get(f"{self.component.get_absolute_url()}?alerts=1")
        self.assertContains(response, "Optional dismissal reason")
        self.assertContains(response, "alert-dismiss-reason")
        self.assertNotContains(response, 'style="max-width: 24rem"')
        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "BrokenProjectURL", "reason": "Expected failure"},
        )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        alert = self.component.alert_set.get(name="BrokenProjectURL")
        self.assertEqual(alert.dismissed_by, self.user)
        self.assertEqual(alert.dismissal_reason, "Expected failure")

    def test_user_without_action_permission_cannot_dismiss_alert(self) -> None:
        self.component.add_alert(
            "BrokenBrowserURL", link="https://example.com", error="failure"
        )

        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "BrokenBrowserURL"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertIsNone(
            self.component.alert_set.get(name="BrokenBrowserURL").dismissed_at
        )

    def test_repository_maintainer_can_dismiss_repository_alert(self) -> None:
        role = Role.objects.create(name="Repository alert maintainer")
        role.permissions.add(Permission.objects.get(codename="vcs.push"))
        group = Group.objects.create(name="Repository alert maintainers")
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        self.assertTrue(self.user.has_perm("meta:vcs.status", self.component))
        self.component.add_alert("RepositoryChanges")

        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "RepositoryChanges"},
        )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        self.assertEqual(
            self.component.alert_set.get(name="RepositoryChanges").dismissed_by,
            self.user,
        )

    @patch("weblate.trans.alerts.vcs.now")
    def test_repository_backlog_ages_across_rebases(self, clock: Mock) -> None:
        self.make_manager()
        self.user.clear_permissions_cache()
        component = self.component
        linked = self.create_link_existing()
        cache_key = RepositoryChanges.cache_key(component)
        self.addCleanup(cache.delete, cache_key)
        started = timezone.now()
        clock.return_value = started

        with (
            patch.object(
                component.repository, "count_missing", return_value=1
            ) as missing_count,
            patch.object(
                component.repository,
                "get_push_revisions",
                return_value=[str(index) for index in range(140)],
            ) as pending,
            patch.object(
                component.repository,
                "get_tracked_outgoing_revisions",
                return_value=["first", "second", "third", "fourth"],
            ) as tracked_outgoing,
        ):
            update_repository_alerts(component, threshold=0)
            missing_count.assert_called_once_with()
            pending.assert_called_once_with(component.push_branch)
            incoming = component.alert_set.get(name="RepositoryOutdated")
            self.assertIn("missing 1 commit from", incoming.render(self.user))
            self.assertFalse(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )

            pending.return_value = ["rebased"]
            clock.return_value = started + timedelta(days=3, seconds=-1)
            update_repository_alerts(component, threshold=1)
            self.assertFalse(
                component.alert_set.filter(name="RepositoryOutdated").exists()
            )
            self.assertFalse(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )
            tracked_outgoing.assert_not_called()

            clock.return_value += timedelta(seconds=1)
            update_repository_alerts(component, threshold=1)
            outgoing = component.alert_set.get(name="RepositoryChanges")
            self.assertIn("at least three days", outgoing.render(self.user))
            self.assertIn("4 outgoing commits", outgoing.render(self.user))
            self.assertTrue(linked.alert_set.filter(name="RepositoryChanges").exists())
            self.assertTrue(outgoing.dismiss(self.user))

            component.local_revision = "new-head"
            tracked_outgoing.return_value.append("fifth")
            cache.delete(cache_key)
            clock.return_value += timedelta(days=1)
            update_repository_alerts(component, threshold=1)
            outgoing.refresh_from_db()
            self.assertTrue(outgoing.is_dismissed)
            self.assertIn("5 outgoing commits", outgoing.render(self.user))
            self.assertIsNotNone(cache.get(cache_key))

    @patch("weblate.trans.alerts.vcs.now")
    def test_repository_backlog_restarts_after_cache_loss_or_drain(
        self, clock: Mock
    ) -> None:
        component = self.component
        linked = self.create_link_existing()
        cache_key = RepositoryChanges.cache_key(component)
        self.addCleanup(cache.delete, cache_key)
        clock.return_value = timezone.now()
        component.add_alert("RepositoryChanges", commit_count=140)

        with (
            patch.object(
                component.repository, "get_push_revisions", return_value=["a"]
            ) as pending,
            patch.object(component.repository, "push", return_value=None),
        ):
            update_repository_alerts(component, threshold=25)
            self.assertFalse(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )
            cache.delete(cache_key)
            clock.return_value += timedelta(days=3)
            update_repository_alerts(component, threshold=25)
            self.assertFalse(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )

            pending.side_effect = RepositoryError(1, "Status check failed")
            with self.assertRaises(RepositoryError):
                update_repository_alerts(component, threshold=25)
            pending.side_effect = None

            clock.return_value += timedelta(days=3)
            update_repository_alerts(component, threshold=25)
            self.assertTrue(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )

            # A push that leaves work queued keeps the current diagnostic.
            self.assertTrue(component.push_repo(None, self.user))
            self.assertTrue(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )
            pending.return_value = []
            self.assertTrue(component.push_repo(None, self.user))
            self.assertIsNone(cache.get(cache_key))
            self.assertFalse(linked.alert_set.filter(name="RepositoryChanges").exists())

            pending.return_value = ["b"]
            update_repository_alerts(component, threshold=25)
            self.assertFalse(
                component.alert_set.filter(name="RepositoryChanges").exists()
            )

    @patch("weblate.trans.alerts.vcs.now")
    def test_repository_backlog_clears_after_destination_change(
        self, clock: Mock
    ) -> None:
        component = self.component
        cache_key = RepositoryChanges.cache_key(component)
        self.addCleanup(cache.delete, cache_key)
        clock.return_value = timezone.now()

        with patch.object(
            component.repository, "get_push_revisions", return_value=["a"]
        ):
            update_repository_alerts(component, threshold=25)
            clock.return_value += timedelta(days=3)
            update_repository_alerts(component, threshold=25)
        self.assertTrue(component.alert_set.filter(name="RepositoryChanges").exists())

        with acting_user_context(self.user):
            component.push_branch = "translations"
            component.save(update_fields=["push_branch"])
        self.assertIsNone(cache.get(cache_key))
        self.assertFalse(component.alert_set.filter(name="RepositoryChanges").exists())

    @patch("weblate.trans.alerts.vcs.now")
    def test_repository_backlog_ignores_commits_on_push_branch(
        self, clock: Mock
    ) -> None:
        component = self.component
        cache_key = RepositoryChanges.cache_key(component)
        self.addCleanup(cache.delete, cache_key)
        clock.return_value = timezone.now()
        with acting_user_context(self.user):
            component.push_branch = "translations"
            component.save(update_fields=["push_branch"])
        repository = component.repository
        with repository.lock:
            repository.execute(
                ["commit", "--allow-empty", "-m", "New translation commit"],
                remote_op="none",
            )
        self.assertTrue(repository.needs_push(component.push_branch))
        update_repository_alerts(component, threshold=25)
        self.assertIsNotNone(cache.get(cache_key))

        with repository.lock:
            repository.execute(
                ["update-ref", "refs/remotes/origin/translations", "HEAD"],
                remote_op="none",
            )
        self.assertEqual(len(repository.get_tracked_outgoing_revisions()), 1)
        clock.return_value += timedelta(days=3)
        update_repository_alerts(component, threshold=25)
        self.assertIsNone(cache.get(cache_key))
        self.assertFalse(component.alert_set.filter(name="RepositoryChanges").exists())

    def test_repository_divergence_alerts_clear_on_switch_to_local(self) -> None:
        component = self.component
        linked = self.create_link_existing()
        for name in REPOSITORY_DIVERGENCE_ALERTS:
            component.add_alert(name)
        alerts = Alert.objects.filter(
            component__in=[component, linked], name__in=REPOSITORY_DIVERGENCE_ALERTS
        )
        self.assertEqual(alerts.count(), 4)

        with (
            self.captureOnCommitCallbacks(execute=True),
            acting_user_context(self.user),
        ):
            component.vcs = "local"
            component.repo = "local:"
            component.save(update_fields=["vcs", "repo"])

        self.assertFalse(alerts.exists())

    def test_repository_divergence_check_clears_stale_local_alerts(self) -> None:
        component = self.component
        for name in REPOSITORY_DIVERGENCE_ALERTS:
            component.add_alert(name)
        Component.objects.filter(pk=component.pk).update(vcs="local", repo="local:")

        with (
            patch.object(LocalRepository, "count_missing") as count_missing,
            patch.object(LocalRepository, "count_outgoing") as count_outgoing,
        ):
            repository_alerts(threshold=0)

        count_missing.assert_not_called()
        count_outgoing.assert_not_called()
        self.assertFalse(
            component.alert_set.filter(name__in=REPOSITORY_DIVERGENCE_ALERTS).exists()
        )

    def test_repository_failure_without_owner_hides_legacy_diagnostics(self) -> None:
        alert = Alert.objects.create(
            component=self.component,
            name="UpdateFailure",
            details={"error": "Old diagnostic"},
        )
        self.assertEqual(alert.render(self.user), "")
        self.component.add_alert("UpdateFailure", error="New diagnostic")
        refreshed = self.component.alert_set.get(name="UpdateFailure")
        self.assertIn("New diagnostic", refreshed.render(self.user))

    def test_linked_repository_failure_requires_owner_permission(self) -> None:
        linked = self.create_link_existing()
        self.component.add_alert(
            "MergeFailure",
            error="Owner diagnostic",
            conflicts={"paths": ["private.po"], "total": 1},
        )
        alert = linked.alert_set.get(name="MergeFailure")
        role = Role.objects.create(name="Repository alert maintainer")
        role.permissions.add(Permission.objects.get(codename="vcs.push"))
        group = Group.objects.create(name="Repository alert maintainers")
        group.roles.add(role)
        group.components.add(linked)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertEqual(alert.render(self.user), "")

        group.components.add(self.component)
        self.user.clear_permissions_cache()
        rendered = alert.render(self.user)
        self.assertIn("Owner diagnostic", rendered)
        self.assertIn("private.po", rendered)

        alert.component.linked_component_id = None
        self.assertEqual(alert.render(self.user), "")

    def test_linked_repository_diagnostic_counts_require_owner_permission(self) -> None:
        linked = self.create_link_existing()
        self.component.add_alert(
            "RepositoryChanges", commit_count=26, repository_owner_id=self.component.pk
        )
        alert = linked.alert_set.get(name="RepositoryChanges")
        role = Role.objects.create(name="Linked repository alert maintainer")
        role.permissions.add(Permission.objects.get(codename="vcs.push"))
        group = Group.objects.create(name="Linked repository alert maintainers")
        group.roles.add(role)
        group.components.add(linked)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertIn("has many changes", alert.render(self.user))
        self.assertNotIn("26", alert.render(self.user))

        group.components.add(self.component)
        self.user.clear_permissions_cache()
        self.assertIn("26 outgoing commits", alert.render(self.user))

        # A persisted alert can still carry the previous owner's count after relinking.
        alert.component.linked_component_id = None
        self.assertNotIn("26", alert.render(self.user))

    def test_commit_permission_cannot_act_on_outdated_repository(self) -> None:
        role = Role.objects.create(name="Repository commit maintainer")
        role.permissions.add(Permission.objects.get(codename="vcs.commit"))
        group = Group.objects.create(name="Repository commit maintainers")
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.component.add_alert("RepositoryOutdated")

        alert = self.component.alert_set.get(name="RepositoryOutdated")
        self.assertTrue(self.user.has_perm("meta:vcs.status", self.component))
        self.assertFalse(alert.obj.can_user_act(self.user, self.component))

    def test_screenshot_maintainer_can_dismiss_unused_screenshot(self) -> None:
        role = Role.objects.create(name="Unused screenshot alert maintainer")
        role.permissions.add(Permission.objects.get(codename="screenshot.delete"))
        group = Group.objects.create(name="Unused screenshot alert maintainers")
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        self.assertTrue(self.user.has_perm("screenshot.delete", self.component))
        self.component.add_alert("UnusedScreenshot")

        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "UnusedScreenshot"},
        )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        self.assertEqual(
            self.component.alert_set.get(name="UnusedScreenshot").dismissed_by,
            self.user,
        )

    def test_language_manager_can_dismiss_ambiguous_language(self) -> None:
        role = Role.objects.create(name="Ambiguous language alert maintainer")
        role.permissions.add(Permission.objects.get(codename="language.edit"))
        group = Group.objects.create(name="Ambiguous language alert maintainers")
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("language.edit"))
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        self.component.add_alert("AmbiguousLanguage")

        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "AmbiguousLanguage"},
        )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        self.assertEqual(
            self.component.alert_set.get(name="AmbiguousLanguage").dismissed_by,
            self.user,
        )

    def test_source_editor_can_dismiss_safe_html_alert(self) -> None:
        role = Role.objects.create(name="Safe HTML alert maintainer")
        role.permissions.add(Permission.objects.get(codename="source.edit"))
        group = Group.objects.create(name="Safe HTML alert maintainers")
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        self.assertTrue(self.user.has_perm("source.edit", self.component))
        self.component.add_alert("MissingSafeHTMLFlag")

        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "MissingSafeHTMLFlag"},
        )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        self.assertEqual(
            self.component.alert_set.get(name="MissingSafeHTMLFlag").dismissed_by,
            self.user,
        )

    def test_reopen_dismissed_alert_on_details_change(self) -> None:
        self.component.add_alert("BrokenProjectURL", error="first failure")
        alert = self.component.alert_set.get(name="BrokenProjectURL")
        created = self.component.change_set.get(action=ActionEvents.ALERT, alert=alert)
        self.assertEqual(created.user, InternalBot.ALERTS.get_user())
        old_timestamp = timezone.now() - timedelta(days=30)
        self.component.alert_set.filter(pk=alert.pk).update(timestamp=old_timestamp)
        alert.refresh_from_db()
        self.assertTrue(alert.dismiss(self.user, "Known issue"))

        self.component.add_alert("BrokenProjectURL", error="different failure")

        alert.refresh_from_db()
        self.assertIsNone(alert.dismissed_at)
        self.assertIsNone(alert.dismissed_by)
        self.assertEqual(alert.dismissal_reason, "")
        self.assertEqual(alert.dismissal_fingerprint, "")
        self.assertGreater(alert.timestamp, old_timestamp)
        reopened = self.component.change_set.get(
            action=ActionEvents.ALERT_REOPENED, alert=alert
        )
        self.assertEqual(reopened.user, InternalBot.ALERTS.get_user())
        self.assertEqual(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).count(),
            1,
        )

        self.component.add_alert("BrokenProjectURL", error="different failure")
        self.assertEqual(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).count(),
            1,
        )

    def test_repository_diagnoses_do_not_reopen_dismissed_alert(self) -> None:
        error = "Repository not found."
        self.component.add_alert("UpdateFailure", error=error)
        alert = self.component.alert_set.get(name="UpdateFailure")
        alert.dismissed_at = timezone.now()
        alert.dismissed_by = self.user
        alert.dismissal_fingerprint = alert.obj.get_dismissal_fingerprint(
            self.component, alert.details
        )
        alert.save(
            update_fields=(
                "dismissed_at",
                "dismissed_by",
                "dismissal_fingerprint",
            )
        )

        self.component.add_alert(
            "UpdateFailure",
            error=error,
            diagnoses=[{"code": "repository_not_found"}],
        )

        alert.refresh_from_db()
        self.assertIsNotNone(alert.dismissed_at)
        self.assertEqual(alert.details["diagnoses"], [{"code": "repository_not_found"}])
        self.assertFalse(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    def test_repository_url_redaction_does_not_reopen_dismissed_alert(self) -> None:
        self.component.add_alert(
            "UpdateFailure", error="fatal: failed to access repository URL (128)"
        )
        alert = self.component.alert_set.get(name="UpdateFailure")
        alert.dismissed_at = timezone.now()
        alert.dismissed_by = self.user
        alert.dismissal_fingerprint = alert.obj.get_dismissal_fingerprint(
            self.component, alert.details
        )
        alert.save(
            update_fields=(
                "dismissed_at",
                "dismissed_by",
                "dismissal_fingerprint",
            )
        )

        self.component.add_alert(
            "UpdateFailure", error="fatal: failed to access ... (128)", diagnoses=[]
        )

        alert.refresh_from_db()
        self.assertIsNotNone(alert.dismissed_at)
        self.assertFalse(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    def test_repository_url_failures_use_troubleshooting_documentation(self) -> None:
        expected = get_doc_url(
            "vcs", "vcs-repository-url-troubleshooting", user=self.user
        )

        for alert_name in ("MergeFailure", "UpdateFailure", "PushFailure"):
            with self.subTest(alert_name=alert_name):
                self.component.add_alert(
                    alert_name,
                    error={
                        "code": "repository_url_backend_unsupported",
                        "retcode": 0,
                    },
                    diagnoses=[],
                )
                alert = self.component.alert_set.get(name=alert_name)

                self.assertEqual(alert.get_documentation_url(self.user), expected)

                alert.delete()

    def test_azure_devops_expired_key_guidance(self) -> None:
        remote_url = "https://example.com/private-guidance"
        error = RepositoryError(
            128,
            "remote: Authentication failed: your SSH key has expired. To restore "
            f"access, visit {remote_url} for guidance.\n"
            "remote: Public key authentication failed.",
        )
        details = self.component.get_repository_alert_details(error)
        self.assertIn({"code": "azure_devops_ssh_key_expired"}, details["diagnoses"])
        self.assertIn("visit ... for guidance.", details["error"])
        self.component.add_alert("PushFailure", **details)
        self.component.add_alert("UpdateFailure", error=details["error"], diagnoses=[])
        for name in ("PushFailure", "UpdateFailure"):
            with self.subTest(name=name):
                alert = self.component.alert_set.get(name=name)
                rendered = alert.render(self.user)
                self.assertIn(
                    'href="https://aka.ms/ado-ssh-public-key-expired"', rendered
                )
                self.assertNotIn(remote_url, rendered)

    def test_generic_public_key_failure_has_no_azure_guidance(self) -> None:
        self.component.add_alert(
            "UpdateFailure", error="remote: Public key authentication failed."
        )
        alert = self.component.alert_set.get(name="UpdateFailure")
        self.assertNotIn("ado-ssh-public-key-expired", alert.render(self.user))

    def test_repository_failures_keep_operation_documentation(self) -> None:
        expected = {
            "MergeFailure": get_doc_url("faq", "merge", user=self.user),
            "UpdateFailure": get_doc_url(
                "admin/projects", "component-repo", user=self.user
            ),
            "PushFailure": "",
        }

        for alert_name, documentation_url in expected.items():
            with self.subTest(alert_name=alert_name):
                self.component.add_alert(
                    alert_name, error="Repository operation failed", diagnoses=[]
                )
                alert = self.component.alert_set.get(name=alert_name)

                self.assertEqual(
                    alert.get_documentation_url(self.user), documentation_url
                )

                alert.delete()

    def test_repository_error_is_stored_structured_and_rendered_for_user(
        self,
    ) -> None:
        error = RepositoryInternalError(0, "repository_url_invalid")

        with translation_override("fr"):
            # spellchecker:off
            self.assertEqual(
                self.component.error_text(error),
                "Saisissez une URL valide.",  # codespell:ignore valide
            )
            # spellchecker:on
            details = self.component.get_repository_alert_details(error)
            self.component.add_alert("UpdateFailure", **details)

        alert = self.component.alert_set.get(name="UpdateFailure")
        self.assertEqual(
            alert.details["error"],
            {"code": "repository_url_invalid", "retcode": 0},
        )
        with translation_override("fr"):
            # spellchecker:off
            self.assertEqual(
                alert.obj.get_context(self.user)["error"],
                "Saisissez une URL valide.",  # codespell:ignore valide
            )
            # spellchecker:on

    def test_legacy_dismissal_reopens_on_first_refresh(self) -> None:
        self.component.add_alert("BrokenProjectURL", error="failure")
        alert = self.component.alert_set.get(name="BrokenProjectURL")
        alert.dismissed_at = timezone.now()
        alert.save(update_fields=["dismissed_at"])

        self.component.add_alert("BrokenProjectURL", error="failure")

        alert.refresh_from_db()
        self.assertIsNone(alert.dismissed_at)
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    def test_migrated_dismissal_stays_dismissed_on_unchanged_refresh(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0094_alert_lifecycle"
        )
        self.component.project.web = "https://example.com/first"
        self.component.project.save(update_fields=["web"])
        self.component.add_alert("BrokenProjectURL", error="failure")
        alert = self.component.alert_set.get(name="BrokenProjectURL")

        migration.backfill_dismissals(
            apps, self.component.alert_set.filter(pk=alert.pk)
        )
        self.component.add_alert("BrokenProjectURL", error="failure")

        alert.refresh_from_db()
        self.assertIsNotNone(alert.dismissed_at)
        self.assertNotEqual(alert.dismissal_fingerprint, "")
        self.assertFalse(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

        self.component.project.web = "https://example.com/second"
        self.component.project.save(update_fields=["web"])
        self.component.add_alert("BrokenProjectURL", error="failure")

        alert.refresh_from_db()
        self.assertIsNone(alert.dismissed_at)
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    def test_migrated_addon_dismissal_ignores_new_addon_id(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0094_alert_lifecycle"
        )
        occurrence = {
            "addon": "weblate.gettext.msgmerge",
            "error": "failure",
        }
        self.component.add_alert("MsgmergeAddonError", occurrences=[occurrence])
        alert = self.component.alert_set.get(name="MsgmergeAddonError")

        migration.backfill_dismissals(
            apps, self.component.alert_set.filter(pk=alert.pk)
        )
        self.component.add_alert(
            "MsgmergeAddonError",
            occurrences=[{**occurrence, "addon_id": "123"}],
        )

        alert.refresh_from_db()
        self.assertIsNotNone(alert.dismissed_at)
        self.assertNotEqual(alert.dismissal_fingerprint, "")
        self.assertFalse(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

        self.component.add_alert(
            "MsgmergeAddonError",
            occurrences=[
                {**occurrence, "addon_id": "123", "error": "different failure"}
            ],
        )

        alert.refresh_from_db()
        self.assertIsNone(alert.dismissed_at)
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    def test_legacy_dismissal_reopens_on_details_change(self) -> None:
        self.component.add_alert("BrokenProjectURL", error="original failure")
        alert = self.component.alert_set.get(name="BrokenProjectURL")
        alert.dismissed_at = timezone.now()
        alert.save(update_fields=["dismissed_at"])

        self.component.add_alert("BrokenProjectURL", error="different failure")

        alert.refresh_from_db()
        self.assertIsNone(alert.dismissed_at)
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    def test_existing_alert_updates_last_seen(self) -> None:
        self.component.add_alert("MissingLicense")
        alert = self.component.alert_set.get(name="MissingLicense")
        old_updated = timezone.now() - timedelta(days=1)
        self.component.alert_set.filter(pk=alert.pk).update(updated=old_updated)

        self.component.add_alert("MissingLicense")

        alert.refresh_from_db()
        self.assertGreater(alert.updated, old_updated)

    def test_automerge_failure_alert(self) -> None:
        self.component.vcs_params = {"merge_request_automerge": True}
        self.component.save(update_fields=["vcs_params"])
        self.component.handle_automerge_failure(
            "GitHub API request failed while merging a pull request (405): "
            "Auto-merge is not allowed for this repository"
        )
        alert = self.component.alert_set.get(name="AutomergeFailure")

        rendered = alert.render(self.user)
        self.assertIn("Auto-merge is not allowed", rendered)
        self.assertIn("could not merge it automatically", rendered)

        # Reporting a later success clears it
        self.component.handle_automerge_success()
        self.assertFalse(
            self.component.alert_set.filter(name="AutomergeFailure").exists()
        )

    def test_automerge_failure_alert_cleared_when_turned_off(self) -> None:
        self.component.vcs_params = {"merge_request_automerge": True}
        self.component.save(update_fields=["vcs_params"])
        self.component.handle_automerge_failure("boom")
        self.assertIn("AutomergeFailure", self.get_problem_alert_names())

        self.component.vcs_params = {}
        self.component.save(update_fields=["vcs_params"])
        self.assertNotIn("AutomergeFailure", self.get_problem_alert_names())

    def set_pull_request_customization(self, **vcs_params) -> None:
        self.component.vcs = "github"
        self.component.vcs_params = vcs_params
        self.component.save(update_fields=["vcs", "vcs_params"])

    @override_settings(
        GITHUB_CREDENTIALS={"api.github.com": {"username": "test", "token": "token"}}
    )
    def test_pull_request_update_failure_alert(self) -> None:
        self.set_pull_request_customization(merge_request_labels="translations")
        self.component.handle_pull_request_update_failure(
            "GitHub API request failed while customizing a pull request (403): "
            "Resource not accessible by integration"
        )
        alert = self.component.alert_set.get(name="PullRequestUpdateFailure")

        rendered = alert.render(self.user)
        self.assertIn("Resource not accessible", rendered)
        self.assertIn("could not apply the configured labels or assignees", rendered)

        self.component.handle_pull_request_update_success()
        self.assertFalse(
            self.component.alert_set.filter(name="PullRequestUpdateFailure").exists()
        )

    def assert_pull_request_update_failure_cleared(self, **vcs_params) -> None:
        self.set_pull_request_customization(merge_request_assignee="octocat")
        self.component.handle_pull_request_update_failure("boom")
        self.assertIn("PullRequestUpdateFailure", self.get_problem_alert_names())

        self.set_pull_request_customization(**vcs_params)
        self.assertNotIn("PullRequestUpdateFailure", self.get_problem_alert_names())

    @override_settings(
        GITHUB_CREDENTIALS={"api.github.com": {"username": "test", "token": "token"}}
    )
    def test_pull_request_update_failure_alert_cleared_when_turned_off(self) -> None:
        self.assert_pull_request_update_failure_cleared()

    @override_settings(
        GITHUB_CREDENTIALS={"api.github.com": {"username": "test", "token": "token"}}
    )
    def test_pull_request_update_failure_alert_cleared_without_merge_request(
        self,
    ) -> None:
        self.assert_pull_request_update_failure_cleared(
            merge_request_assignee="octocat", create_merge_request=False
        )

    def test_view(self) -> None:
        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "Duplicated translation")

    @override_settings(LICENSE_REQUIRED=True)
    def test_license(self) -> None:
        def has_license_alert(component):
            return component.alert_set.filter(name="MissingLicense").exists()

        # No license and public project
        component = self.component
        update_alerts(component)
        self.assertTrue(has_license_alert(component))

        # Private project
        component.project.access_control = component.project.ACCESS_PRIVATE
        update_alerts(component)
        self.assertFalse(has_license_alert(component))

        # Public, but login required
        component.project.access_control = component.project.ACCESS_PUBLIC
        with override_settings(REQUIRE_LOGIN=True):
            update_alerts(component)
            self.assertFalse(has_license_alert(component))

        # Filtered licenses
        with override_settings(LICENSE_FILTER=set()):
            update_alerts(component)
            self.assertFalse(has_license_alert(component))

        # Filtered licenses
        with override_settings(LICENSE_FILTER={"proprietary"}):
            update_alerts(component)
            self.assertTrue(has_license_alert(component))

        # Set license
        component.license = "license"
        update_alerts(component)
        self.assertFalse(has_license_alert(component))

    def test_monolingual(self) -> None:
        component = self.component
        component.update_alerts()
        self.assertFalse(
            component.alert_set.filter(name="MonolingualTranslation").exists()
        )

    def test_duplicate_mask(self) -> None:
        component = self.component
        self.assertFalse(component.alert_set.filter(name="DuplicateFilemask").exists())
        response = self.client.get(component.get_absolute_url())
        self.assertNotContains(
            response, "The following files were found multiple times"
        )

        other = self.create_link_existing()

        self.update_component_alerts(component)
        self.assertTrue(component.alert_set.filter(name="DuplicateFilemask").exists())
        response = self.client.get(component.get_absolute_url())
        self.assertContains(response, "The following files were found multiple times")

        with self.captureOnCommitCallbacks(execute=True):
            other.delete()
        self.update_component_alerts(component)

        self.assertFalse(component.alert_set.filter(name="DuplicateFilemask").exists())

    def test_duplicate_mask_hides_inaccessible_translations(self) -> None:
        component = self.component
        restricted = self.create_link_existing(
            name="Restricted duplicate", slug="restricted-duplicate", restricted=True
        )
        private = self.create_link_existing(
            name="Private duplicate",
            slug="private-duplicate",
            project=self.create_project(
                name="Hidden peers",
                slug="hidden-peers",
                access_control=Project.ACCESS_PRIVATE,
            ),
        )
        hidden_filename = "embargo-only.po"
        Translation.objects.filter(
            component__in=(restricted, private), language_code="cs"
        ).update(filename=hidden_filename)
        self.update_component_alerts(component)
        self.user.clear_permissions_cache()
        alert = component.alert_set.get(name="DuplicateFilemask")
        self.assertIn(hidden_filename, alert.details["duplicates"])
        visible_url = component.translation_set.get(
            language_code="de"
        ).get_absolute_url()
        hidden_urls = [
            linked.translation_set.get(language_code="cs").get_absolute_url()
            for linked in (restricted, private)
        ]

        for content in (
            alert.render(self.user),
            self.client.get(component.get_absolute_url()).content.decode(),
        ):
            self.assertIn("The following files were found multiple times", content)
            self.assertIn(visible_url, content)
            self.assertNotIn(private.project.name, content)
            self.assertNotIn(hidden_filename, content)
            for linked, url in zip((restricted, private), hidden_urls, strict=True):
                self.assertNotIn(url, content)
                self.assertNotIn(linked.name, content)

        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        content = alert.render(self.user)
        self.assertIn(hidden_filename, content)
        for url in (visible_url, *hidden_urls):
            self.assertIn(url, content)

    def test_inexistent_files_reject_symlinked_auxiliary_file(self) -> None:
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b"outside repository")
        self.addCleanup(os.unlink, handle.name)

        self.component.new_base = "alert-base.pot"
        self.component.save(update_fields=["new_base"])
        os.symlink(
            handle.name, os.path.join(self.component.full_path, "alert-base.pot")
        )

        update_alerts(self.component, {"InexistantFiles"})

        alert = self.component.alert_set.get(name="InexistantFiles")
        self.assertEqual(alert.details["files"], ["alert-base.pot"])


class NoMaskMatchesAlertTest(ViewTestCase):
    def create_component(self):
        return self.create_po_new_base(new_lang="add")

    def test_rescan_adds_alert_when_mask_and_new_base_missing(self) -> None:
        self.assertFalse(self.component.alert_set.filter(name="NoMaskMatches").exists())

        for filename in Path(self.component.full_path, "po").glob("*.po"):
            filename.unlink(missing_ok=True)
        Path(cast("str", self.component.get_new_base_filename())).unlink(
            missing_ok=True
        )

        self.component.create_translations_immediate(force=True)

        translations = list(
            self.component.translation_set.values_list("language_code", "filename")
        )
        self.assertEqual(translations, [("en", "po/hello.pot")])
        self.assertTrue(self.component.alert_set.filter(name="NoMaskMatches").exists())


class AlertQueryPrefetchTest(ViewTestCase):
    def test_project_repo_components_prefetch_all_alerts(self) -> None:
        self._create_component(
            "po",
            "po-link/*.po",
            project=self.project,
            name="LinkedRepo",
        )
        self.create_json(project=self.project, name="JSONRepo")

        project = Project.objects.get(pk=self.project.pk)
        components = project.all_repo_components

        self.assertEqual(len(components), 3)
        with self.assertNumQueries(0):
            alert_maps = [component.all_alerts for component in components]

        self.assertEqual(len(alert_maps), 3)

    def test_linked_children_prefetch_all_alerts(self) -> None:
        self.create_link_existing(name="Linked A", slug="linked-a")
        self.create_link_existing(name="Linked B", slug="linked-b")

        component = Component.objects.get(pk=self.component.pk)
        children = list(component.linked_children)

        self.assertEqual(len(children), 2)
        with self.assertNumQueries(0):
            alert_maps = [child.all_alerts for child in children]

        self.assertEqual(len(alert_maps), 2)


class GitHubAppMigrationAlertTest(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = Workspace.objects.create(name="Migration alert")
        self.project.workspace = self.workspace
        self.project.save(update_fields=["workspace"])
        GitHubAppCredentials.objects.create(
            hostname="github.com",
            app_id="123",
            app_slug="weblate",
            private_key="test",
            client_id="client",
            client_secret="secret",
            webhook_secret="webhook",
        )

    def get_forking_disabled_alert(
        self, repo: str = "https://github.com/test-org/repo1.git"
    ) -> Alert:
        Component.objects.filter(pk=self.component.pk).update(
            vcs="github",
            repo=repo,
        )
        self.component.refresh_from_db()
        self.component.add_alert(
            "PushFailure",
            error={
                "code": "repository_fork_failed_with_error",
                "retcode": 0,
                "params": {
                    "hostname": "api.github.com",
                    "error": "The repository exists, but forking is disabled.",
                },
            },
            diagnoses=[{"code": "repository_permission"}],
        )
        return self.component.alert_set.get(name="PushFailure")

    def test_migration_alert_lifecycle(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            vcs="git",
            repo="git@github.com:WeblateOrg/weblate.git",
        )
        self.component.refresh_from_db()

        update_alerts(self.component, {"GitHubAppMigration"})

        alert = self.component.alert_set.get(name="GitHubAppMigration")
        self.assertEqual(alert.severity, AlertSeverity.INFO)
        self.assertTrue(alert.obj.dismissible)
        self.assertEqual(
            alert.obj.get_url(self.component),
            reverse(
                "github-app-migration",
                kwargs={"workspace_id": self.workspace.pk},
            ),
        )

        self.component.vcs = "github-app"
        update_alerts(self.component, {"GitHubAppMigration"})
        self.assertFalse(
            self.component.alert_set.filter(name="GitHubAppMigration").exists()
        )

    def test_migration_alert_requires_workspace_and_configured_host(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            vcs="github",
            repo="https://github.example.com/WeblateOrg/weblate.git",
        )
        self.component.refresh_from_db()

        update_alerts(self.component, {"GitHubAppMigration"})

        self.assertFalse(
            self.component.alert_set.filter(name="GitHubAppMigration").exists()
        )

    def test_migration_alert_link_needs_workspace_access(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            vcs="git",
            repo="git@github.com:WeblateOrg/weblate.git",
        )
        self.component.refresh_from_db()
        update_alerts(self.component, {"GitHubAppMigration"})
        alert = self.component.alert_set.get(name="GitHubAppMigration")

        # Editing the component is not enough; the migration view is scoped to
        # the workspace.
        role = Role.objects.create(name="Component editor")
        role.permissions.add(Permission.objects.get(codename="component.edit"))
        group = Group.objects.create(name="Component editors")
        group.roles.add(role)
        group.projects.add(self.project)
        self.anotheruser.groups.add(group)
        self.assertTrue(
            self.anotheruser.has_perm("component.edit", self.component),
        )
        self.assertEqual(alert.obj.get_context(self.anotheruser)["migration_url"], "")

        self.make_manager()
        self.assertEqual(
            alert.obj.get_context(self.user)["migration_url"],
            alert.obj.get_url(self.component),
        )

    def test_forking_disabled_push_failure_suggests_app_migration(self) -> None:
        alert = self.get_forking_disabled_alert()

        rendered = alert.render(self.user)
        self.assertIn(
            "Ensure the Weblate GitHub App is connected to this workspace", rendered
        )
        self.assertIn(
            "Ask a workspace owner to complete the GitHub App setup and migration",
            rendered,
        )
        self.assertNotIn("Migrate to GitHub App</a>", rendered)

        self.make_manager()

        context = alert.obj.get_context(self.user)
        self.assertTrue(context["analysis"]["github_app_migration_available"])
        self.assertEqual(
            context["github_app_migration_url"],
            reverse(
                "github-app-migration",
                kwargs={"workspace_id": self.workspace.pk},
            ),
        )
        rendered = alert.render(self.user)
        self.assertIn("Migrate to GitHub App</a>", rendered)
        self.assertNotIn("Ask a workspace owner", rendered)

    def test_forking_disabled_hint_requires_configured_app_host(self) -> None:
        alert = self.get_forking_disabled_alert(
            "https://github.example.com/test-org/repo1.git"
        )

        context = alert.obj.get_context(self.user)
        self.assertTrue(context["analysis"]["github_forking_disabled"])
        self.assertNotIn("github_app_migration_available", context["analysis"])
        self.assertNotIn("GitHub App", alert.render(self.user))

    def test_other_push_failure_does_not_suggest_migration(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            vcs="github",
            repo="https://github.com/test-org/repo1.git",
        )
        self.component.refresh_from_db()
        self.component.add_alert(
            "PushFailure",
            error="Push denied to user",
            diagnoses=[{"code": "repository_permission"}],
        )
        alert = self.component.alert_set.get(name="PushFailure")

        context = alert.obj.get_context(self.user)
        self.assertFalse(context["analysis"]["github_forking_disabled"])
        self.assertNotIn("github_app_migration_available", context["analysis"])
        self.assertNotIn("GitHub App", alert.render(self.user))


@override_settings(
    GITHUB_CREDENTIALS={
        "api.github.com": {
            "username": "test",
            "token": "token",
        }
    }
)
class ConflictingRepositorySetupAlertTest(ViewTestCase):
    def test_project_language_indicators_use_prefetched_visibility(self) -> None:
        hidden = self.create_po(
            project=self.create_project(
                name="Hidden peers",
                slug="hidden-peers",
                access_control=Project.ACCESS_PRIVATE,
            ),
            name="Hidden peer",
        )
        languages = [
            Language.objects.get(code=code)
            for code in ("en", "cs", "de", "fr", "es", "it", "pt", "pl")
        ]
        for name, peers, superuser, expected in (
            (None, [], False, False),
            ("ConflictingRepositorySetup", [hidden.pk], False, False),
            ("ConflictingRepositorySetup", [self.component.pk], False, True),
            ("PushFailure", [], False, True),
            ("ConflictingRepositorySetup", [hidden.pk], True, True),
        ):
            with self.subTest(name=name, peers=peers, superuser=superuser):
                Alert.objects.filter(component__project=self.project).delete()
                if name is not None:
                    Alert.objects.create(
                        component=self.component,
                        name=name,
                        details={"component_ids": peers},
                        severity=AlertSeverity.ERROR,
                    )
                self.user.is_superuser = superuser
                self.user.save(update_fields=["is_superuser"])
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(self.project.get_absolute_url())
                self.assertEqual(response.status_code, 200)
                project = response.context["project"]
                self.assertIs(project.__dict__["visible_has_alerts"], expected)
                self.assertFalse(
                    any(
                        query["sql"].startswith('SELECT 1 AS "a" FROM "trans_alert"')
                        for query in queries
                    )
                )
                for count in (1, 8):
                    rows = [
                        ProjectLanguage(project, language)
                        for language in languages[:count]
                    ]
                    with self.assertNumQueries(0):
                        for row in rows:
                            icons = list(
                                project_alerts(row.project, response.wsgi_request.user)
                            )
                            self.assertEqual(
                                any(icon[0] == "state/alert.svg" for icon in icons),
                                expected,
                            )

    def test_profile_project_indicators_use_batched_visibility(self) -> None:
        counts = []
        projects = []
        for count in (1, 8):
            for index in range(len(projects), count):
                project = self.create_project(
                    name=f"Profile {index}", slug=f"profile-{index}"
                )
                project.add_user(self.user, "Administration")
                self.user.profile.watched.add(project)
                projects.append(project)
            self.client.get(self.user.get_absolute_url())
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.user.get_absolute_url())
            self.assertEqual(response.status_code, 200)
            for key in ("page_owned_projects", "page_watched_projects"):
                self.assertEqual(len(response.context[key]), count)
                self.assertTrue(
                    all(
                        "visible_has_alerts" in project.__dict__
                        for project in response.context[key]
                    )
                )
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_hidden_only_conflict_has_no_visible_signal(self) -> None:
        hidden = self.create_po(
            project=self.create_project(
                name="Hidden peers",
                slug="hidden-peers",
                access_control=Project.ACCESS_PRIVATE,
            ),
            name="Hidden peer",
        )
        Alert.objects.filter(component__project=self.project).delete()
        alert = Alert.objects.create(
            component=self.component,
            name="ConflictingRepositorySetup",
            details={"component_ids": [hidden.pk]},
        )
        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": alert.name},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(Alert.objects.get(pk=alert.pk).dismissed_at)
        self.assertFalse(
            Alert.objects.filter(pk=alert.pk)
            .filter_visible_conflicts(self.user)
            .exists()
        )
        self.assertEqual(alert.render(self.user), "")
        self.assertNotIn(
            alert.pk,
            self.component.alert_set.filter_visible_conflicts(self.user).values_list(
                "pk", flat=True
            ),
        )
        self.assertFalse(
            Change.objects.last_changes(self.user, component=self.component)
            .filter(alert=alert)
            .exists()
        )
        response = self.client.get(self.component.get_absolute_url())
        self.assertEqual(response.context["problem_alerts_count"], 0)
        self.assertNotContains(response, "Conflicting repository setup.")
        context = get_diagnostics_context(
            QueryDict(), self.user, Component.objects.filter(project=self.project)
        )
        self.assertFalse(
            any(group.name == alert.name for group in context["diagnostics"])
        )
        response = self.client.get(reverse("projects"))
        self.assertNotContains(
            response, "Some of the components within this project have diagnostics."
        )
        self.component.__dict__.pop("all_alerts", None)
        self.component.clear_prefetched_alerts()
        checklist_context = {
            "user": self.user,
            "show_alerts": True,
            "libre_component_checklist": [
                LibreCheck(
                    True,
                    "",
                    component=self.component,
                    alerts=get_component_billing_alerts(self.component),
                )
            ],
        }
        self.assertNotIn(
            "Conflicting repository setup.",
            render_to_string("snippets/libre-checklist.html", checklist_context),
        )
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.assertTrue(
            Alert.objects.filter(pk=alert.pk)
            .filter_visible_conflicts(self.user)
            .exists()
        )
        response = self.client.get(self.component.get_absolute_url())
        self.assertEqual(response.context["problem_alerts_count"], 1)
        self.assertContains(response, "Conflicting repository setup.")
        self.assertIn(
            "Conflicting repository setup.",
            render_to_string("snippets/libre-checklist.html", checklist_context),
        )

    def create_component(self):
        return self.create_po()

    def create_conflicting_component(self, **kwargs) -> Component:
        name = kwargs.pop("name", "Test2")
        push = kwargs.pop("push", None)
        component = self._create_component(
            "po",
            "po/*.po",
            project=self.project,
            name=name,
            **kwargs,
        )
        config_kwargs = {}
        if push is not None:
            config_kwargs["push"] = push
        self.configure_merge_request_component(component, **config_kwargs)
        return component

    def configure_merge_request_component(self, component: Component, **kwargs) -> None:
        defaults = {"vcs": "github", "push_branch": "weblate-test"}
        defaults.update(kwargs)
        Component.objects.filter(pk=component.pk).update(**defaults)
        component.refresh_from_db()

    def test_conflicting_repository_setup_for_git_push_branch(self) -> None:
        other = self._create_component(
            "po",
            "po/*.po",
            project=self.project,
            name="Test2",
        )
        Component.objects.filter(pk__in=(self.component.pk, other.pk)).update(
            push_branch="weblate-test"
        )
        self.component.refresh_from_db()
        other.refresh_from_db()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        alert = self.component.alert_set.get(name="ConflictingRepositorySetup")
        self.assertEqual(alert.details["component_ids"], [other.pk])
        self.assertTrue(
            other.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_ignored_for_git_default_push_branch(
        self,
    ) -> None:
        other = self._create_component(
            "po",
            "po/*.po",
            project=self.project,
            name="Test2",
        )

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )
        self.assertFalse(
            other.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_for_mixed_git_push_branch(self) -> None:
        other = self._create_component(
            "po",
            "po/*.po",
            project=self.project,
            name="Test2",
        )
        Component.objects.filter(pk=self.component.pk).update(
            push_branch="weblate-test"
        )
        Component.objects.filter(pk=other.pk).update(branch="weblate-test")
        self.component.refresh_from_db()
        other.refresh_from_db()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        alert = self.component.alert_set.get(name="ConflictingRepositorySetup")
        self.assertEqual(alert.details["component_ids"], [other.pk])
        alert = other.alert_set.get(name="ConflictingRepositorySetup")
        self.assertEqual(alert.details["component_ids"], [self.component.pk])

    def test_conflicting_repository_setup_ignored_for_different_git_branch(
        self,
    ) -> None:
        other = self._create_component(
            "po",
            "po/*.po",
            project=self.project,
            name="Test2",
        )
        Component.objects.filter(pk=other.pk).update(branch="weblate-test-2")
        other.refresh_from_db()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )
        self.assertFalse(
            other.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_removed_from_peer_on_git_branch_save(
        self,
    ) -> None:
        other = self._create_component(
            "po",
            "po/*.po",
            project=self.project,
            name="Test2",
        )
        Component.objects.filter(pk=self.component.pk).update(
            push_branch="weblate-test"
        )
        Component.objects.filter(pk=other.pk).update(branch="weblate-test")
        self.component.refresh_from_db()
        other.refresh_from_db()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})
        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

        other.branch = "translations"
        other.filemask = "translations/*.po"
        with (
            patch.object(Component, "queue_background_task", return_value=None),
            self.captureOnCommitCallbacks(execute=True),
        ):
            other.save()

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup(self) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        alert = self.component.alert_set.get(name="ConflictingRepositorySetup")
        self.assertEqual(alert.details["component_ids"], [other.pk])
        self.assertTrue(
            other.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

        response = self.client.get(self.component.get_absolute_url())
        self.assertContains(response, "same repository and push branch")
        self.assertContains(response, self.component.get_repo_link_url())

    def test_conflicting_repository_setup_ignored_for_forks(self) -> None:
        self.configure_merge_request_component(self.component, push="")
        other = self.create_conflicting_component(push="")

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )
        self.assertFalse(
            other.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_removed_after_branch_change(self) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

        Component.objects.filter(pk=other.pk).update(push_branch="weblate-test-2")
        other.refresh_from_db()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_removed_from_peer_on_save(self) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})
        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

        other.push_branch = "weblate-test-2"
        with (
            patch.object(Component, "queue_background_task", return_value=None),
            self.captureOnCommitCallbacks(execute=True),
        ):
            other.save()

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_removed_from_peer_on_delete(self) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})
        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

        other.delete()

        self.assertFalse(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_not_removed_from_peer_on_unrelated_save(
        self,
    ) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        other.name = "Renamed"
        with patch.object(Component, "queue_background_task", return_value=None):
            other.save()

        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_not_removed_from_peer_on_pull_branch_save(
        self,
    ) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()

        update_alerts(self.component, {"ConflictingRepositorySetup"})
        update_alerts(other, {"ConflictingRepositorySetup"})

        other.branch = "translations"
        with patch.object(Component, "queue_background_task", return_value=None):
            other.save()

        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )

    def test_conflicting_repository_setup_kept_for_remaining_peers_on_delete(
        self,
    ) -> None:
        self.configure_merge_request_component(self.component)
        other = self.create_conflicting_component()
        third = self.create_conflicting_component(name="Test3")

        for component in (self.component, other, third):
            update_alerts(component, {"ConflictingRepositorySetup"})

        other.delete()

        self.assertTrue(
            self.component.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )
        self.assertTrue(
            third.alert_set.filter(name="ConflictingRepositorySetup").exists()
        )


class LanguageAlertTest(ViewTestCase):
    def create_component(self):
        return self.create_po_new_base(new_lang="add")

    def test_ambiguous_language(self) -> None:
        component = self.component
        self.assertFalse(component.alert_set.filter(name="AmbiguousLanguage").exists())
        with self.captureOnCommitCallbacks(execute=True):
            component.add_new_language(
                Language.objects.get(code="ku"), self.get_request()
            )
        update_alerts(component)
        self.assertTrue(component.alert_set.filter(name="AmbiguousLanguage").exists())


class ExtractPotAlertTest(ViewTestCase):
    def create_component(self):
        return self.create_po_new_base(new_lang="add")

    def test_missing_msgmerge_alert(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        with self.captureOnCommitCallbacks(execute=True):
            XgettextAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                run=False,
                configuration={
                    "interval": "weekly",
                    "update_po_files": False,
                    "language": "Python",
                    "source_patterns": ["src/*.py"],
                },
            )
        update_alerts(self.component)

        self.assertTrue(
            self.component.alert_set.filter(name="ExtractPotMissingMsgmerge").exists()
        )

    def test_missing_msgmerge_alert_cleared_by_project_msgmerge(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        self.component.update_alerts()
        MsgmergeAddon.create(
            acting_user=get_test_actor(self), project=self.component.project, run=False
        )
        self.component.refresh_from_db()

        self.assertFalse(
            self.component.alert_set.filter(name="ExtractPotMissingMsgmerge").exists()
        )

    def test_missing_msgmerge_alert_ignores_inherited_incompatible_extractor(
        self,
    ) -> None:
        SphinxAddon.create(
            acting_user=get_test_actor(self),
            project=self.component.project,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "filter_mode": "none",
            },
        )

        self.component.update_alerts()

        self.assertFalse(
            self.component.alert_set.filter(name="ExtractPotMissingMsgmerge").exists()
        )

    def test_missing_msgmerge_alert_ignores_invalid_addon(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        with self.captureOnCommitCallbacks(execute=True):
            XgettextAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                run=False,
                configuration={
                    "interval": "weekly",
                    "language": "Python",
                    "source_patterns": ["src/*.py"],
                },
            )
        Addon.objects.bulk_create(
            [Addon(component=self.component, name="weblate.addon.nonexisting")]
        )

        update_alerts(self.component)

        self.assertTrue(
            self.component.alert_set.filter(name="ExtractPotMissingMsgmerge").exists()
        )

    def test_unrelated_addon_does_not_reopen_missing_msgmerge_alert(self) -> None:
        XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        update_alerts(self.component, {"ExtractPotMissingMsgmerge"})
        alert = self.component.alert_set.get(name="ExtractPotMissingMsgmerge")
        self.assertTrue(alert.dismiss(self.user))

        create_test_addon(
            acting_user=get_test_actor(self),
            component=self.component,
            name="weblate.cleanup.generic",
        )
        update_alerts(self.component, {"ExtractPotMissingMsgmerge"})

        alert.refresh_from_db()
        self.assertIsNotNone(alert.dismissed_at)
        self.assertFalse(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED,
                alert=alert,
            ).exists()
        )


class AdvisoryAlertDismissalTest(ViewTestCase):
    def create_component(self):
        return self._create_component("po", "po/*.po")

    @staticmethod
    def advisory_alerts() -> dict[str, dict]:
        return {
            "UnusedComponent": {},
            "UnusedGlossaryLanguage": {
                "occurrences": [
                    {"language_code": "cs", "translation_pk": 1},
                    {"language_code": "de", "translation_pk": 2},
                ]
            },
            "MonolingualTranslation": {},
            "BilingualPOConfiguredAsMonolingual": {},
        }

    def test_dismiss_advisory_alerts(self) -> None:
        self.make_manager()
        for name, details in self.advisory_alerts().items():
            with self.subTest(alert=name):
                self.component.add_alert(name, **details)
                response = self.client.post(
                    reverse("dismiss-alert", kwargs=self.kw_component),
                    {"dismiss": name, "reason": "Intentional setup"},
                )
                self.assertRedirects(
                    response, f"{self.component.get_absolute_url()}#alerts"
                )
                alert = self.component.alert_set.get(name=name)
                self.assertEqual(alert.dismissed_by, self.user)
                self.assertEqual(alert.dismissal_reason, "Intentional setup")
                self.assertTrue(
                    self.component.change_set.filter(
                        action=ActionEvents.ALERT_DISMISSED,
                        alert=alert,
                        user=self.user,
                    ).exists()
                )
                component = Component.objects.get(pk=self.component.pk)
                self.assertNotIn(
                    name, {item.name for item in component.all_problem_alerts}
                )
                self.assertNotIn(
                    name, {item.name for item in component.all_active_alerts}
                )
                self.component.add_alert(name, **details)
                alert.refresh_from_db()
                self.assertTrue(alert.is_dismissed)

    def test_advisory_dismissal_requires_action_permission(self) -> None:
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        for name, details in self.advisory_alerts().items():
            with self.subTest(alert=name):
                self.component.add_alert(name, **details)
                response = self.client.post(
                    reverse("dismiss-alert", kwargs=self.kw_component),
                    {"dismiss": name},
                )
                self.assertEqual(response.status_code, 404)
                self.assertFalse(self.component.alert_set.get(name=name).is_dismissed)

    def test_translation_deleter_can_dismiss_unused_glossary_language(self) -> None:
        role = Role.objects.create(name="Glossary language maintainer")
        role.permissions.add(Permission.objects.get(codename="translation.delete"))
        group = Group.objects.create(name="Glossary language maintainers")
        group.roles.add(role)
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        self.component.add_alert("UnusedGlossaryLanguage", occurrences=[])

        response = self.client.post(
            reverse("dismiss-alert", kwargs=self.kw_component),
            {"dismiss": "UnusedGlossaryLanguage"},
        )

        self.assertRedirects(response, f"{self.component.get_absolute_url()}#alerts")
        self.assertEqual(
            self.component.alert_set.get(name="UnusedGlossaryLanguage").dismissed_by,
            self.user,
        )

    def test_unused_alert_severity_updates_on_refresh(self) -> None:
        for name in ("UnusedComponent", "UnusedGlossaryLanguage"):
            with self.subTest(alert=name):
                details = self.advisory_alerts()[name]
                self.component.add_alert(name, **details)
                self.component.alert_set.filter(name=name).update(
                    severity=AlertSeverity.ERROR
                )
                self.component.add_alert(name, **details)
                self.assertEqual(
                    self.component.alert_set.get(name=name).severity,
                    AlertSeverity.WARNING,
                )
                self.assertNotIn(
                    name, {item.name for item in self.component.all_problem_alerts}
                )

    @override_settings(UNUSED_ALERT_DAYS=365)
    def test_unused_component_threshold_reopens_dismissal(self) -> None:
        self.component.add_alert("UnusedComponent")
        alert = self.component.alert_set.get(name="UnusedComponent")
        self.assertTrue(alert.dismiss(self.user))
        with override_settings(UNUSED_ALERT_DAYS=180):
            self.component.add_alert("UnusedComponent")
        alert.refresh_from_db()
        self.assertFalse(alert.is_dismissed)
        self.assertTrue(
            self.component.change_set.filter(
                action=ActionEvents.ALERT_REOPENED, alert=alert
            ).exists()
        )

    @override_settings(UNUSED_ALERT_DAYS=365)
    def test_unused_component_resolution_and_recurrence(self) -> None:
        old_activity = timezone.now() - timedelta(days=366)
        with patch.object(
            self.component,
            "stats",
            SimpleNamespace(all=10, translated=5, last_changed=old_activity),
        ) as stats:
            update_alerts(self.component, {"UnusedComponent"})
            alert = self.component.alert_set.get(name="UnusedComponent")
            self.assertEqual(
                alert.details["last_translation_change"], old_activity.isoformat()
            )
            self.assertIn(
                "Most recent recorded translation change was on",
                alert.render(self.user),
            )
            self.assertTrue(alert.dismiss(self.user))
            update_alerts(self.component, {"UnusedComponent"})
            alert.refresh_from_db()
            self.assertTrue(alert.is_dismissed)
            stats.last_changed = timezone.now()
            update_alerts(self.component, {"UnusedComponent"})
            self.assertFalse(
                self.component.alert_set.filter(name="UnusedComponent").exists()
            )
            stats.last_changed = old_activity
            update_alerts(self.component, {"UnusedComponent"})
            current = self.component.alert_set.get(name="UnusedComponent")
            self.assertNotEqual(current.pk, alert.pk)
            self.assertFalse(current.is_dismissed)
            with override_settings(UNUSED_ALERT_DAYS=0):
                update_alerts(self.component, {"UnusedComponent"})
            self.assertFalse(
                self.component.alert_set.filter(name="UnusedComponent").exists()
            )

    @override_settings(UNUSED_ALERT_DAYS=365)
    def test_unused_component_with_no_recorded_translation(self) -> None:
        self.component.add_alert("UnusedComponent")
        alert = self.component.alert_set.get(name="UnusedComponent")
        self.assertNotIn(
            "No translation changes have been recorded.", alert.render(self.user)
        )
        self.assertTrue(alert.dismiss(self.user))
        self.component.change_set.update(timestamp=timezone.now() - timedelta(days=366))
        with patch.object(
            self.component,
            "stats",
            SimpleNamespace(all=10, translated=5, last_changed=None),
        ):
            update_alerts(self.component, {"UnusedComponent"})
        alert.refresh_from_db()
        self.assertTrue(alert.is_dismissed)
        self.assertIn(
            "No translation changes have been recorded.", alert.render(self.user)
        )

    def test_glossary_occurrences_reopen_only_when_affected_set_changes(self) -> None:
        details = self.advisory_alerts()["UnusedGlossaryLanguage"]
        self.component.add_alert("UnusedGlossaryLanguage", **details)
        alert = self.component.alert_set.get(name="UnusedGlossaryLanguage")
        self.assertTrue(alert.dismiss(self.user))
        self.component.add_alert(
            "UnusedGlossaryLanguage", occurrences=list(reversed(details["occurrences"]))
        )
        alert.refresh_from_db()
        self.assertTrue(alert.is_dismissed)
        self.component.add_alert(
            "UnusedGlossaryLanguage", occurrences=details["occurrences"][:1]
        )
        alert.refresh_from_db()
        self.assertFalse(alert.is_dismissed)

    def test_format_configuration_changes_reopen_dismissal(self) -> None:
        for name in ("MonolingualTranslation", "BilingualPOConfiguredAsMonolingual"):
            for field, value in (
                ("file_format", "po-mono"),
                ("file_format_params", {"test": True}),
                ("template", "po/hello.pot"),
                ("source_language_id", Language.objects.get(code="cs").pk),
            ):
                with self.subTest(alert=name, field=field):
                    self.component.add_alert(name)
                    alert = self.component.alert_set.get(name=name)
                    self.assertEqual(alert.severity, AlertSeverity.ERROR)
                    self.assertTrue(alert.dismiss(self.user))
                    original = getattr(self.component, field)
                    setattr(self.component, field, value)
                    self.component.add_alert(name)
                    setattr(self.component, field, original)
                    alert.refresh_from_db()
                    self.assertFalse(alert.is_dismissed)

    def test_operational_alerts_remain_non_dismissible(self) -> None:
        self.make_manager()
        for name, details in (
            ("ParseError", {"occurrences": []}),
            ("UnusedEnforcedCheck", {}),
            ("AutomergeFailure", {"error": "Merge failed"}),
            ("BillingLimit", {}),
        ):
            with self.subTest(alert=name):
                self.component.add_alert(name, **details)
                alert = self.component.alert_set.get(name=name)
                self.assertFalse(alert.can_user_dismiss(self.user))
                self.assertFalse(alert.dismiss(self.user))


class MonolingualAlertTest(ViewTestCase):
    def create_component(self):
        return self.create_po_mono()

    def test_monolingual(self) -> None:
        self.assertFalse(
            self.component.alert_set.filter(name="MonolingualTranslation").exists()
        )
        self.assertFalse(
            self.component.alert_set.filter(
                name="BilingualPOConfiguredAsMonolingual"
            ).exists()
        )

    def test_false_bilingual(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            component = self._create_component(
                "po-mono", "po-mono/*.po", project=self.project, name="bimono"
            )
        update_alerts(component)
        alert = component.alert_set.get(name="MonolingualTranslation")
        filename = alert.details["example_filename"]
        self.assertTrue(component.translation_set.filter(filename=filename).exists())
        self.assertIn(
            f"In <code>{filename}</code>, none of the source strings contain spaces",
            alert.render(self.user),
        )
        self.assertFalse(
            component.alert_set.filter(
                name="BilingualPOConfiguredAsMonolingual"
            ).exists()
        )

    def test_bilingual_po_configured_as_monolingual(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            component = self._create_component(
                "po-mono",
                "po/*.po",
                "po/hello.pot",
                project=self.project,
                name="bilingual-po-as-mono",
            )
        update_alerts(component)
        alert = component.alert_set.get(name="BilingualPOConfiguredAsMonolingual")
        self.assertEqual(alert.details["sampled_template"], "po/hello.pot")
        self.assertIn(
            f"<code>po/hello.pot</code>, {alert.details['matching_sample_count']} entries",
            alert.render(self.user),
        )

    def test_bilingual_po_configured_as_monolingual_ignores_glossary(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            component = self._create_component(
                "po-mono",
                "po/*.po",
                "po/hello.pot",
                project=self.project,
                name="glossary-po-as-mono",
            )
        component.is_glossary = True
        update_alerts(component, {"BilingualPOConfiguredAsMonolingual"})
        self.assertFalse(
            component.alert_set.filter(
                name="BilingualPOConfiguredAsMonolingual"
            ).exists()
        )


class RepositoryAlertTemplateTest(SimpleTestCase):
    def test_merge_guidance_links_to_maintenance_only_with_permission(self) -> None:
        for export_url in ("", "https://example.com/git/test/linked/"):
            component = SimpleNamespace(
                get_export_url=export_url,
                get_absolute_url=lambda: "/projects/test/linked/",
            )
            for allowed in (True, False):
                with self.subTest(allowed=allowed, export_url=export_url):
                    user = SimpleNamespace(
                        has_perm=lambda permission, obj, allowed=allowed, component=component: (
                            allowed
                            and permission == "meta:vcs.maintenance"
                            and obj is component
                        ),
                    )
                    rendered = render_to_string(
                        "trans/alert/mergefailure.html",
                        {
                            "component": component,
                            "error": "CONFLICT",
                            "user": user,
                        },
                    )
                    self.assertEqual(
                        "Merge the Weblate commits" in rendered, bool(export_url)
                    )
                    self.assertIn("How to resolve merge conflicts", rendered)
                    self.assertIn("How to avoid merge conflicts", rendered)
                    self.assertEqual(
                        "/projects/test/linked/#repository" in rendered, allowed
                    )

    def test_merge_failure_renders_legacy_conflict_summary(self) -> None:
        component = SimpleNamespace(get_export_url="", pk=1, linked_component_id=None)
        user = cast("User", SimpleNamespace(has_perm=lambda *_args: False))
        paths = [
            "<conflict>.json",
            *(f"conflict-{index:02}.json" for index in range(21)),
        ]
        for count in (0, 20, 21, 22):
            with self.subTest(count=count):
                error = "\n".join(
                    (
                        "Automatic merge failed.",
                        "Changes to be committed:",
                        "modified: staged.json",
                        "Unmerged paths:",
                        '(use "git add <file>..." to mark resolution)',
                        *(f"both modified: {path}" for path in reversed(paths[:count])),
                        "Untracked files:",
                        "untracked.json",
                    )
                )
                instance = cast(
                    "Alert",
                    SimpleNamespace(component=component, details={}, timestamp=None),
                )
                alert = MergeFailure(instance, error, repository_owner_id=component.pk)
                rendered = alert.render(user)
                summary, details = rendered.split('<details class="mb-3">', 1)
                self.assertIn("<summary>Repository details</summary>", details)
                self.assertIn("modified: staged.json", details)
                self.assertIn("untracked.json", details)
                self.assertNotIn("staged.json", summary)
                self.assertNotIn("untracked.json", summary)
                self.assertEqual("Conflicting files" in summary, bool(count))
                self.assertEqual(summary.count("<li>"), min(count, 20))
                if count:
                    self.assertIn("&lt;conflict&gt;.json", summary)
                    self.assertNotIn("<conflict>.json", summary)
                if count > 20:
                    self.assertNotIn(paths[20], summary)
                    label = (
                        "1 more conflicting file"
                        if count == 21
                        else "2 more conflicting files"
                    )
                    self.assertIn(label, summary)
                else:
                    self.assertNotIn("more conflicting file", summary)

    def test_merge_failure_prefers_captured_conflicts(self) -> None:
        component = SimpleNamespace(get_export_url="", pk=1, linked_component_id=None)
        user = cast("User", SimpleNamespace(has_perm=lambda *_args: False))
        error = "Unmerged paths:\nboth modified: from-status.json"
        instance = cast(
            "Alert", SimpleNamespace(component=component, details={}, timestamp=None)
        )
        for paths in ([], ["from-index.json"]):
            with self.subTest(paths=paths):
                conflicts: RepositoryConflicts = {"paths": paths, "total": len(paths)}
                alert = MergeFailure(
                    instance,
                    error,
                    conflicts=conflicts,
                    repository_owner_id=component.pk,
                )
                summary = alert.render(user).split("<details", 1)[0]
                self.assertNotIn("from-status.json", summary)
                self.assertEqual("from-index.json" in summary, bool(paths))
                self.assertEqual(
                    MergeFailure.get_dismissal_fingerprint(
                        component, {"error": error, "conflicts": conflicts}
                    ),
                    MergeFailure.get_dismissal_fingerprint(component, {"error": error}),
                )

    def test_checkout_recovery_guidance_requires_git_backend(self) -> None:
        error = RepositoryInternalError(
            2,
            "repository_checkout_missing",
            diagnoses=[{"code": "checkout_missing"}],
        )
        for repository_class, expected in (
            (GitRepository, True),
            (SubversionRepository, False),
            (HgRepository, False),
        ):
            with self.subTest(repository_class=repository_class):
                component = SimpleNamespace(repository_class=repository_class)
                alert = RepositoryErrorAlert(
                    cast("Alert", SimpleNamespace(component=component)),
                    error.get_stored_error(),
                    diagnoses=error.diagnoses,
                )
                self.assertIs(alert.get_analysis()["checkout_unavailable"], expected)
                self.assertIs(alert.get_analysis()["checkout_missing"], expected)

    def test_checkout_guidance_handles_unavailable_backend(self) -> None:
        class UnavailableComponent:
            @property
            def repository_class(self) -> type[GitRepository]:
                msg = "Backend unavailable"
                raise ImproperlyConfigured(msg)

        instance = cast("Alert", SimpleNamespace(component=UnavailableComponent()))
        for error in (
            "Push denied",
            RepositoryInternalError(
                2,
                "repository_checkout_missing",
                diagnoses=[{"code": "checkout_missing"}],
            ).get_stored_error(),
        ):
            with self.subTest(error=error):
                alert = RepositoryErrorAlert(instance, error)
                self.assertFalse(alert.get_analysis()["checkout_unavailable"])

    def test_unusable_checkout_guidance_replaces_operation_actions(self) -> None:
        for name in (
            "mergefailure",
            "pushfailure",
            "updatefailure",
            "repositoryoperationfailure",
        ):
            with self.subTest(name=name):
                rendered = render_to_string(
                    f"trans/alert/{name}.html",
                    {
                        "analysis": {
                            "checkout_unavailable": True,
                            "checkout_missing": True,
                        },
                        "can_recover_checkout": True,
                        "repository_maintenance_url": "/projects/test/owner/#repository",
                        "error": "fatal: not a git repository: '.../.git'",
                    },
                )
                self.assertIn("Reset and reapply translations", rendered)
                self.assertIn('href="/projects/test/owner/#repository"', rendered)
                self.assertNotIn("git merge", rendered)
                self.assertNotIn("data-href=", rendered)
                self.assertNotIn("Weblate will retry", rendered)

    def test_checkout_recovery_requires_maintainer(self) -> None:
        rendered = render_to_string(
            "trans/alert/common-repo.html",
            {
                "analysis": {
                    "checkout_unavailable": True,
                    "checkout_missing": True,
                },
                "repository_maintenance_url": "/projects/test/owner/#repository",
            },
        )
        self.assertIn("Ask a maintainer", rendered)

    def test_checkout_alert_hides_inaccessible_repository_owner(self) -> None:
        private_url = "/projects/private/owner/"
        owner = SimpleNamespace(
            repository_class=GitRepository,
            get_absolute_url=lambda: private_url,
        )
        child = SimpleNamespace(effective_repo_component=owner)
        instance = cast(
            "Alert", SimpleNamespace(component=child, details={}, timestamp=None)
        )
        user = cast(
            "User",
            SimpleNamespace(
                can_access_component=lambda _component: False,
                has_perm=lambda _permission, _component: True,
            ),
        )
        for error in (
            RepositoryInternalError(
                2,
                "repository_checkout_missing",
                diagnoses=[{"code": "checkout_missing"}],
            ),
            RepositoryInternalError(
                2,
                "repository_checkout_invalid",
                diagnoses=[{"code": "checkout_invalid"}],
            ),
        ):
            with self.subTest(code=error.code):
                alert = RepositoryErrorAlert(
                    instance, error.get_stored_error(), diagnoses=error.diagnoses
                )
                context = alert.get_context(user)
                self.assertNotIn("repository_maintenance_url", context)
                self.assertFalse(context.get("can_recover_checkout", False))
                rendered = render_to_string("trans/alert/common-repo.html", context)
                self.assertNotIn(private_url, rendered)
                self.assertNotIn('href=""', rendered)

    def test_checkout_alert_links_to_accessible_repository_owner(self) -> None:
        owner = SimpleNamespace(
            repository_class=GitRepository,
            get_absolute_url=lambda: "/projects/visible/owner/",
        )
        child = SimpleNamespace(effective_repo_component=owner)
        instance = cast(
            "Alert", SimpleNamespace(component=child, details={}, timestamp=None)
        )
        user = cast(
            "User",
            SimpleNamespace(
                can_access_component=lambda component: component is owner,
                has_perm=lambda _permission, _component: True,
            ),
        )
        error = RepositoryInternalError(
            2, "repository_checkout_missing", diagnoses=[{"code": "checkout_missing"}]
        )
        alert = RepositoryErrorAlert(
            instance, error.get_stored_error(), diagnoses=error.diagnoses
        )
        context = alert.get_context(user)
        self.assertEqual(
            context["repository_maintenance_url"],
            "/projects/visible/owner/#repository",
        )
        self.assertTrue(context["can_recover_checkout"])

    def test_invalid_checkout_requires_manual_repair(self) -> None:
        rendered = render_to_string(
            "trans/alert/common-repo.html",
            {
                "analysis": {"checkout_unavailable": True, "checkout_invalid": True},
                "repository_maintenance_url": "/projects/test/owner/#repository",
            },
        )
        self.assertIn("instance administrator", rendered)
        self.assertNotIn("use Reset and reapply", rendered)

    def test_raw_git_error_does_not_assert_local_checkout_damage(self) -> None:
        component = SimpleNamespace(repository_class=GitRepository)
        for error in (
            "fatal: not a git repository: '.../.git'",
            "fatal: not a git repository (or any of the parent directories): .git",
        ):
            with self.subTest(error=error):
                alert = RepositoryErrorAlert(
                    cast("Alert", SimpleNamespace(component=component)), error
                )
                analysis = alert.get_analysis()
                self.assertFalse(analysis["checkout_invalid"])
                self.assertFalse(analysis["checkout_missing"])

    @staticmethod
    def render_failure_alert(
        template_name: str,
        permissions: set[str],
        *,
        analysis: dict | None = None,
        error: str = "Repository operation failed",
    ) -> str:
        component = SimpleNamespace(get_url_path=lambda: ("test", "component"))
        user = SimpleNamespace(
            has_perm=lambda permission, _obj: permission in permissions
        )
        return render_to_string(
            template_name,
            {
                "analysis": analysis or {},
                "component": component,
                "error": error,
                "user": user,
            },
        )

    def test_repository_redirect_failure_hides_raw_git_error(self) -> None:
        raw_error = (
            "fatal: unable to access repository URL: "
            "The requested URL returned error: 301 (128)"
        )
        rendered = self.render_failure_alert(
            "trans/alert/updatefailure.html",
            set(),
            analysis={"redirect": True},
            error=raw_error,
        )

        self.assertIn("permanent HTTP redirect", rendered)
        self.assertNotIn(raw_error, rendered)

    def test_merge_url_failure_shows_url_guidance(self) -> None:
        error = (
            "This VCS backend cannot safely connect to this URL while private "
            "address restrictions are enabled."
        )
        rendered = self.render_failure_alert(
            "trans/alert/mergefailure.html",
            set(),
            analysis={
                "repository_url_backend_unsupported": True,
                "repository_url_failure": True,
            },
            error=error,
        )

        self.assertIn(error, rendered)
        self.assertIn("cannot enforce private-address restrictions", rendered)
        self.assertIn("VCS_ALLOW_HOSTS", rendered)
        self.assertNotIn("Git HTTPS or SSH", rendered)
        self.assertNotIn("Check the FAQ for info on how to resolve this", rendered)
        self.assertNotIn("alert might disappear for the temporary issues", rendered)

    def test_repository_url_failure_guidance(self) -> None:
        cases = (
            ("repository_url_private", "destination is not permitted"),
            ("repository_url_invalid", "repository URL is not valid"),
            ("repository_url_scheme", "protocol which is not permitted"),
            ("repository_url_resolution", "could not resolve"),
            ("repository_url_redirect", "redirect could not be safely followed"),
        )

        for analysis_key, expected in cases:
            with self.subTest(analysis_key=analysis_key):
                rendered = render_to_string(
                    "trans/alert/common-repo.html",
                    {"analysis": {analysis_key: True}},
                )

                self.assertIn(expected, rendered)

    def test_repository_url_error_codes_are_classified(self) -> None:
        cases: tuple[tuple[RepositoryStructuredError, str], ...] = (
            (
                {"code": "repository_url_backend_unsupported", "retcode": 0},
                "repository_url_private",
            ),
            (
                {"code": "repository_url_private_target", "retcode": 0},
                "repository_url_private",
            ),
            (
                {"code": "repository_url_parse_invalid", "retcode": 0},
                "repository_url_invalid",
            ),
            (
                {
                    "code": "repository_url_scheme_not_allowed",
                    "retcode": 0,
                    "params": {"scheme": "file"},
                },
                "repository_url_scheme",
            ),
            (
                {"code": "repository_url_unresolved", "retcode": 0},
                "repository_url_resolution",
            ),
            (
                {"code": "repository_ssh_destination_unresolved", "retcode": 0},
                "repository_url_resolution",
            ),
            (
                {"code": "repository_redirect_insecure", "retcode": 0},
                "repository_url_redirect",
            ),
        )
        expected_doc_url = get_doc_url("vcs", "vcs-repository-url-troubleshooting")

        for error, analysis_key in cases:
            with self.subTest(error_code=error["code"]):
                alert = RepositoryErrorAlert(
                    cast("Alert", SimpleNamespace(component=SimpleNamespace())),
                    error,
                    diagnoses=[],
                )
                analysis = alert.get_analysis()

                self.assertTrue(analysis["repository_url_failure"])
                self.assertTrue(analysis[analysis_key])
                self.assertEqual(
                    alert.get_instance_documentation_url(), expected_doc_url
                )

    def test_repository_redirect_errors_are_classified(self) -> None:
        errors = (
            "The repository URL permanently redirects to a canonical URL.",
            "The repository returned a permanent HTTP redirect without a target URL.",
            "The repository returned an HTTP redirect with an invalid hostname.",
            "The repository returned too many HTTP redirects.",
        )

        for error in errors:
            with self.subTest(error=error):
                alert = RepositoryErrorAlert(
                    cast("Alert", SimpleNamespace()),
                    error,
                )
                self.assertTrue(alert.get_analysis()["redirect"])

    def test_repository_failure_settings_action_permissions(self) -> None:
        settings_url = (
            reverse(
                "settings",
                kwargs={"path": ("test", "component")},
            )
            + "#vcs"
        )
        cases = (
            (
                "trans/alert/repositoryoperationfailure.html",
                "vcs.reset",
                "Reset the repository",
            ),
            (
                "trans/alert/updatefailure.html",
                "vcs.update",
                "Update the repository",
            ),
            (
                "trans/alert/pushfailure.html",
                "vcs.push",
                "Push the repository",
            ),
        )

        for template_name, retry_permission, retry_label in cases:
            with self.subTest(template_name=template_name, permission="component.edit"):
                rendered = self.render_failure_alert(template_name, {"component.edit"})

                self.assertIn("Edit component settings", rendered)
                self.assertIn(f'href="{settings_url}"', rendered)
                self.assertNotIn(retry_label, rendered)

            with self.subTest(template_name=template_name, permission=retry_permission):
                rendered = self.render_failure_alert(template_name, {retry_permission})

                self.assertNotIn("Edit component settings", rendered)
                self.assertIn(retry_label, rendered)

    def test_repository_guidance_uses_header_documentation_link(self) -> None:
        for template_name in (
            "trans/alert/repositoryoutdated.html",
            "trans/alert/repositorychanges.html",
        ):
            with self.subTest(template_name=template_name):
                rendered = render_to_string(template_name)

                self.assertNotIn("Documentation", rendered)
                self.assertNotIn("btn btn-primary", rendered)

    def test_bilingual_po_configured_as_monolingual_guidance(self) -> None:
        rendered = render_to_string(
            "trans/alert/bilingualpoconfiguredasmonolingual.html",
        )

        self.assertIn(
            "regular gettext PO files, but it is configured as monolingual",
            rendered,
        )
        self.assertIn("change the file format to gettext PO file", rendered)

    def test_no_mask_matches_explains_empty_repository_state(self) -> None:
        rendered = render_to_string(
            "trans/alert/nomaskmatches.html",
            {
                "analysis": {"can_add": True},
                "component": SimpleNamespace(filemask="po/*.po"),
            },
        )

        self.assertIn(
            "This is okay when the repository does not contain translations yet.",
            rendered,
        )
        self.assertIn(
            "The alert will disappear once translations are added in Weblate or "
            "committed to the repository.",
            rendered,
        )
        self.assertIn("If translations already exist", rendered)

    def test_broken_project_url_renders_validation_error_as_main_message(
        self,
    ) -> None:
        rendered = render_to_string(
            "trans/alert/brokenprojecturl.html",
            {
                "component": SimpleNamespace(
                    project=SimpleNamespace(web="https://weblate.contact.de")
                ),
                "error": (
                    "This URL is prohibited because it points to an internal or "
                    "non-public address."
                ),
            },
        )

        self.assertIn(
            "Weblate could not validate the project website URL:",
            rendered,
        )
        self.assertIn(
            "This URL is prohibited because it points to an internal or non-public "
            "address.",
            rendered,
        )
        self.assertNotIn("non-existing location", rendered)

    def test_broken_browser_url_renders_validation_error_as_main_message(
        self,
    ) -> None:
        rendered = render_to_string(
            "trans/alert/brokenbrowserurl.html",
            {
                "link": "https://weblate.contact.de/source/file.po",
                "error": (
                    "This URL is prohibited because it points to an internal or "
                    "non-public address."
                ),
            },
        )

        self.assertIn(
            "Weblate could not validate the repository browser URL:",
            rendered,
        )
        self.assertIn(
            "This URL is prohibited because it points to an internal or non-public "
            "address.",
            rendered,
        )
        self.assertNotIn("non-existing location", rendered)

    def test_ssh_host_key_guidance(self) -> None:
        instance = cast(
            "Alert",
            SimpleNamespace(
                component=SimpleNamespace(vcs="git", pk=1, linked_component_id=None),
                details={},
                timestamp=None,
            ),
        )
        for error, instruction, advice in (
            (
                "REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.",
                "Verify the new fingerprint, remove the stored host key",
                "Ask the server administrators to verify the new fingerprint",
            ),
            (
                "Host key verification failed.",
                "Verify the fingerprint and add the host key.",
                "Ask the server administrators to verify the fingerprint and add the host key.",
            ),
        ):
            alert = UpdateFailure(instance, error, repository_owner_id=1)
            for permissions, contact_form, can_manage in (
                ({"management.use", "management.configure"}, "reply-to", True),
                ({"management.use"}, "reply-to", False),
                ({"management.configure"}, "reply-to", False),
                (set(), "reply-to", False),
                (set(), "disabled", False),
            ):
                user = cast(
                    "User",
                    SimpleNamespace(
                        has_perm=lambda perm, _obj=None, permissions=permissions: (
                            perm in permissions
                        )
                    ),
                )
                with (
                    self.subTest(
                        error=error, permissions=permissions, contact_form=contact_form
                    ),
                    override_settings(CONTACT_FORM=contact_form),
                ):
                    rendered = alert.render(user)
                    self.assertEqual(instruction in rendered, can_manage)
                    self.assertEqual(advice in rendered, not can_manage)
                    self.assertEqual(reverse("manage-ssh") in rendered, can_manage)
                    self.assertEqual(
                        f"{reverse('contact')}?t=ssh" in rendered,
                        not can_manage and contact_form != "disabled",
                    )

    def test_repository_alert_uses_structured_diagnoses(self) -> None:
        component = SimpleNamespace(
            push="",
            repo="",
            vcs="git",
            merge_style="merge",
            push_branch="",
        )
        alert = UpdateFailure(
            cast("Alert", SimpleNamespace(component=component)),
            "Repository not found.",
            diagnoses=[],
        )

        self.assertFalse(alert.get_analysis()["not_found"])

    def test_repository_alert_legacy_diagnosis_fallback(self) -> None:
        component = SimpleNamespace(
            push="",
            repo="",
            vcs="git",
            merge_style="merge",
            push_branch="",
        )
        alert = UpdateFailure(
            cast("Alert", SimpleNamespace(component=component)),
            "Repository not found.",
        )

        self.assertTrue(alert.get_analysis()["not_found"])

    def test_repository_diagnosis_is_localized_when_rendered(self) -> None:
        analysis = {
            "not_found": True,
            "github_pull_request_creation_restricted": False,
            "github_pull_request_creation_restricted_username": None,
        }

        with translation_override("fr"):
            rendered = render_to_string(
                "trans/alert/common-repo.html", {"analysis": analysis}
            )

        self.assertIn("n’a pas été trouvé. Veuillez vérifier", rendered)

    def test_git_lfs_diagnosis_links_documentation(self) -> None:
        component = SimpleNamespace(
            push="",
            repo="",
            vcs="git",
            merge_style="merge",
            push_branch="",
        )
        instance = cast("Alert", SimpleNamespace(component=component))
        alerts = (
            UpdateFailure(
                instance,
                "remote rejected the push",
                diagnoses=[{"code": "git_lfs_missing_objects"}],
            ),
            UpdateFailure(
                instance,
                "remote: GitLab: LFS objects are missing.",
            ),
        )

        for alert in alerts:
            with self.subTest(diagnoses=alert.diagnoses):
                rendered = render_to_string(
                    "trans/alert/common-repo.html",
                    {"analysis": alert.get_analysis()},
                )

                self.assertIn(
                    "Weblate does not download or upload Git LFS objects", rendered
                )
                self.assertIn("vcs.html#git-lfs", rendered)

    def test_github_pull_request_diagnosis_renders_username(self) -> None:
        rendered = render_to_string(
            "trans/alert/common-repo.html",
            {
                "analysis": {
                    "github_pull_request_creation_restricted": True,
                    "github_pull_request_creation_restricted_username": (
                        "<integration>"
                    ),
                }
            },
        )

        self.assertIn(
            "allow pull requests from all users or add "
            "<code>&lt;integration&gt;</code> as a collaborator",
            rendered,
        )

    def test_github_pull_request_access_diagnoses(self) -> None:
        component = SimpleNamespace(
            push="", repo="", vcs="github", merge_style="merge", push_branch=""
        )
        diagnoses: list[RepositoryDiagnosis] = [
            {"code": "github_api_credentials_rejected"},
            {
                "code": "github_pull_request_account_mismatch",
                "params": {"username": "<fork>", "authenticated_user": "<account>"},
            },
            {
                "code": "github_pull_request_access_unexplained",
                "params": {"github_app": "no"},
            },
        ]
        error = RepositoryInternalError(
            0,
            "api_request_failed",
            params={"service": "GitHub", "status": "404 Not Found"},
            diagnoses=diagnoses,
        )
        component.full_path = Path.cwd()
        details = Component.get_repository_alert_details(
            cast("Component", component), error
        )
        self.assertEqual(details["diagnoses"], diagnoses)
        alert = PushFailure(
            cast("Alert", SimpleNamespace(component=component)),
            "Not Found",
            diagnoses=details["diagnoses"],
        )
        rendered = render_to_string(
            "trans/alert/common-repo.html", {"analysis": alert.get_analysis()}
        )
        self.assertIn("GitHub rejected the API credentials", rendered)
        self.assertIn("&lt;account&gt;", rendered)
        self.assertIn("&lt;fork&gt;", rendered)
        self.assertIn("successful Git push does not verify API access", rendered)
        self.assertIn("code-hosting-github-pull-requests", rendered)
        analysis = alert.get_analysis()
        analysis["github_pull_request_access_unexplained"]["github_app"] = "yes"
        rendered = render_to_string(
            "trans/alert/common-repo.html", {"analysis": analysis}
        )
        self.assertIn("installation's repository access", rendered)

    def test_github_app_pull_request_diagnosis_omits_username(self) -> None:
        rendered = render_to_string(
            "trans/alert/common-repo.html",
            {
                "analysis": {
                    "github_pull_request_creation_restricted": True,
                    "github_pull_request_creation_restricted_username": None,
                }
            },
        )

        self.assertIn(
            "Ask a repository maintainer to allow pull requests from all users",
            rendered,
        )
        self.assertNotIn("x-access-token", rendered)

    def test_repository_alert_details_store_structured_error_and_diagnoses(
        self,
    ) -> None:
        component = SimpleNamespace(
            repo="https://example.com/repository",
            push="",
            full_path=Path.cwd() / "repository",
        )
        error = RepositoryInternalError(
            1,
            "repository_fork_not_found",
            params={"hostname": "example.com", "username": "weblate"},
            diagnoses=(
                {
                    "code": "github_pull_request_creation_restricted",
                    "params": {"username": "weblate"},
                },
            ),
        )

        details = Component.get_repository_alert_details(  # type: ignore[arg-type]
            component, error
        )

        self.assertEqual(
            details["error"],
            {
                "code": "repository_fork_not_found",
                "retcode": 1,
                "params": {"hostname": "example.com", "username": "weblate"},
            },
        )
        self.assertEqual(
            details["diagnoses"],
            [
                {
                    "code": "github_pull_request_creation_restricted",
                    "params": {"username": "weblate"},
                },
                {"code": "repository_not_found"},
            ],
        )

    def test_repository_alert_details_keep_external_error_text(self) -> None:
        component = SimpleNamespace(
            repo="https://user:super-secret-token@example.com/repository",
            push="",
            full_path=Path.cwd() / "repository",
        )

        with translation_override("fr"):
            details = Component.get_repository_alert_details(  # type: ignore[arg-type]
                component,
                RepositoryError(128, f"fatal: failed to access {component.repo}"),
            )

        self.assertEqual(details["error"], "fatal: failed to access ... (128)")

    def test_repository_alert_details_distinguish_missing_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            checkout.mkdir()
            component = SimpleNamespace(
                repo="local:",
                push="",
                full_path=checkout,
                repository=GitRepository(str(checkout)),
            )
            for message in (
                f"fatal: not a git repository: '{checkout}/.git'",
                "fatal: not a git repository (or any of the parent directories): .git",
            ):
                with self.subTest(message=message):
                    error = RepositoryError(128, message)
                    missing = Component.get_repository_alert_details(  # type: ignore[arg-type]
                        component, error
                    )
                    self.assertIn({"code": "checkout_missing"}, missing["diagnoses"])
                    self.assertNotIn({"code": "checkout_invalid"}, missing["diagnoses"])

                    (checkout / ".git").mkdir()
                    invalid = Component.get_repository_alert_details(  # type: ignore[arg-type]
                        component, error
                    )
                    self.assertIn({"code": "checkout_invalid"}, invalid["diagnoses"])
                    self.assertNotIn({"code": "checkout_missing"}, invalid["diagnoses"])
                    (checkout / ".git").rmdir()

    def test_repository_alert_does_not_treat_remote_git_error_as_local_damage(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            GitRepository.create_blank_repository(str(checkout))
            component = SimpleNamespace(
                repo="https://example.com/repository",
                push="",
                full_path=checkout,
                repository=GitRepository(str(checkout)),
            )
            global_config = Path(temporary) / "bad-gitconfig"
            global_config.write_text("[broken\n")
            with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
                details = Component.get_repository_alert_details(
                    cast("Component", component),
                    RepositoryError(128, "remote: fatal: not a git repository"),
                )
            self.assertNotIn({"code": "checkout_invalid"}, details["diagnoses"])
            self.assertNotIn({"code": "checkout_missing"}, details["diagnoses"])

    def test_repository_alert_details_sanitize_structured_params(self) -> None:
        component = SimpleNamespace(
            repo="https://user:super-secret-token@example.com/repository",
            push="",
            full_path=Path.cwd() / "repository",
        )
        error = RepositoryInternalError(
            0,
            "repository_redirect_probe_failed",
            params={
                "error": (
                    f"Failed to access {component.repo} from "
                    f"{component.full_path}/private"
                )
            },
        )

        with translation_override("fr"):
            details = Component.get_repository_alert_details(  # type: ignore[arg-type]
                component, error
            )

        assert isinstance(details["error"], dict)
        stored_detail = details["error"]["params"]["error"]
        self.assertEqual(stored_detail, "Failed to access ... from .../private")
        self.assertNotIn("super-secret-token", stored_detail)

    def test_structured_repository_alert_error_is_localized_when_rendered(
        self,
    ) -> None:
        details = {
            "error": {"code": "repository_url_invalid", "retcode": 0},
            "diagnoses": [],
        }
        instance = SimpleNamespace(
            component=SimpleNamespace(), details=details, timestamp=None
        )
        alert = RepositoryErrorAlert(cast("Alert", instance), **details)
        user = SimpleNamespace()

        self.assertEqual(alert.get_context(user)["error"], "Enter a valid URL.")
        with translation_override("fr"):
            # spellchecker:off
            self.assertEqual(
                alert.get_context(user)["error"],
                "Saisissez une URL valide.",  # codespell:ignore valide
            )
            # spellchecker:on

    def test_structured_repository_error_preserves_legacy_fingerprint(self) -> None:
        legacy_details = {"error": "Enter a valid URL.", "diagnoses": []}
        structured_details = {
            "error": {"code": "repository_url_invalid", "retcode": 0},
            "diagnoses": [],
        }

        self.assertEqual(
            RepositoryErrorAlert.get_dismissal_fingerprint(
                SimpleNamespace(), legacy_details
            ),
            RepositoryErrorAlert.get_dismissal_fingerprint(
                SimpleNamespace(), structured_details
            ),
        )

    def test_repository_url_redaction_preserves_legacy_fingerprint(self) -> None:
        legacy_details = {
            "error": "fatal: failed to access repository URL (128)",
            "diagnoses": [],
        }
        current_details = {
            "error": "fatal: failed to access ... (128)",
            "diagnoses": [],
        }

        self.assertEqual(
            RepositoryErrorAlert.get_dismissal_fingerprint(
                SimpleNamespace(), legacy_details
            ),
            RepositoryErrorAlert.get_dismissal_fingerprint(
                SimpleNamespace(), current_details
            ),
        )
