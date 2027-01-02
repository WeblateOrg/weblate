# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import gzip
import hashlib
import importlib
import json
import os
import re
import shutil
import stat
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from glob import glob
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, ClassVar, TypedDict, cast
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import httpx2
import jsonschema.exceptions
from celery.exceptions import Retry
from crispy_forms.helper import FormHelper
from crispy_forms.utils import render_crispy_form
from django import forms
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.commands.makemessages import (
    Command as DjangoMakemessagesCommand,
)
from django.core.management.utils import find_command
from django.db import connection, connections
from django.template import Context, Template, TemplateSyntaxError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language, override
from django_celery_beat.models import IntervalSchedule, PeriodicTask, PeriodicTasks
from rest_framework.test import APIClient
from standardwebhooks.webhooks import Webhook, WebhookVerificationError
from translate.storage.po import pofile
from translation_finder import DiscoveryLimit, DiscoveryResult, DiscoveryResults
from weblate_schemas import validate_schema

from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
from weblate.addons.extractors.django.command import (
    Command as WeblateDjangoMakemessagesCommand,
)
from weblate.addons.fedora_messaging import (
    FedoraMessagingConfigurationError,
    WeblateMessage,
)
from weblate.addons.forms import (
    AutoAddonForm,
    DjangoExtractPotForm,
    FedoraMessagingAddonForm,
    MesonExtractPotForm,
    SphinxExtractPotForm,
    XgettextExtractPotForm,
)
from weblate.auth.models import Group, Permission, Role, User
from weblate.formats.base import UpdateError
from weblate.formats.helpers import NamedBytesIO
from weblate.lang.models import Language
from weblate.memory.models import Memory, MemoryScope
from weblate.screenshots.models import Screenshot
from weblate.trans.actions import ACTIONS_CONTENT, ActionEvents
from weblate.trans.component_copy import copy_component_addons
from weblate.trans.defaults import DEFAULT_ADDON_MESSAGE
from weblate.trans.discovery import DetectedDiscoveryPresets
from weblate.trans.exceptions import FileParseError
from weblate.trans.file_format_params import get_default_params_for_file_format
from weblate.trans.models import (
    Announcement,
    Category,
    Change,
    Comment,
    Component,
    PendingUnitChange,
    Project,
    Suggestion,
    Translation,
    Unit,
    Vote,
    WorkflowSetting,
)
from weblate.trans.tasks import BackgroundTaskRequest
from weblate.trans.tests.test_views import (
    ComponentTestCase,
    ReusableViewTestCase,
    ViewTestCase,
)
from weblate.trans.tests.utils import (
    TEST_DATA,
    RepoTestMixin,
    create_another_user,
    create_test_addon,
    get_optional_path,
    get_test_actor,
)
from weblate.trans.validators import MAX_NEW_TEXT_LENGTH
from weblate.utils.celery import handle_task_failure
from weblate.utils.change_origin import acting_user_context, get_acting_user
from weblate.utils.commands import CommandOutputLimitError
from weblate.utils.forms import FormFieldGroup
from weblate.utils.lock import LockScope, WeblateLock, WeblateLockTimeoutError
from weblate.utils.render import render_template
from weblate.utils.rst import FullWidthRow
from weblate.utils.site import get_site_url
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.task_log import get_visible_task_log
from weblate.utils.tests import http_mock
from weblate.utils.tests.network import mock_dns
from weblate.utils.unittest import tempdir_setting
from weblate.vcs.base import Repository, RepositoryError
from weblate.vcs.git import GitRepository

from .autotranslate import DEFAULT_AUTO_TRANSLATE_THRESHOLD, AutoTranslateAddon
from .base import (
    ADDON_CHANGE_DETAILS_SCHEMA,
    CHANGE_EVENT_FILTER_ALL,
    CHANGE_EVENT_FILTER_CONTENT,
    CHANGE_EVENT_FILTER_CUSTOM,
    BaseAddon,
    UpdateBaseAddon,
)
from .cdn import CDNFilesAddon, CDNJSAddon
from .cleanup import CleanupAddon, RemoveBlankAddon, ResetAddon
from .consistency import LanguageConsistencyAddon
from .defaults import (
    DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
    DEFAULT_FEDORA_MESSAGING_CONNECTION_TIMEOUT,
    DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
    DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
)
from .discovery import DISCOVERY_LIMIT_ERROR, DISCOVERY_TEMPLATE_ERROR, DiscoveryAddon
from .events import (
    AddonActivityLogReason,
    AddonActivityLogStatus,
    AddonEvent,
    AddonEventOutcome,
)
from .example import ExampleAddon
from .example_pre import ExamplePreAddon
from .fedora_messaging import (
    TOPIC_PREFIX_MAX_LENGTH,
    FedoraMessagingAddon,
)
from .flags import (
    BulkEditAddon,
    SameEditAddon,
    SourceEditAddon,
    TargetEditAddon,
    TargetRepoUpdateAddon,
)
from .forms import (
    BaseAddonForm,
    DiscoveryForm,
    GenerateForm,
    GitSquashForm,
    PropertiesSortAddonForm,
)
from .generate import (
    FillReadOnlyAddon,
    GenerateFileAddon,
    PrefillAddon,
    PseudolocaleAddon,
)
from .gettext import (
    DJANGO_EXTRACT_RUNNER,
    DjangoAddon,
    GenerateMoAddon,
    MesonAddon,
    MsgmergeAddon,
    SphinxAddon,
    UpdateConfigureAddon,
    UpdateLinguasAddon,
    XgettextAddon,
    is_xgettext_placeholder_comment,
)
from .git import GitSquashAddon
from .management.commands.list_addons import Command as ListAddonsCommand
from .models import (
    ADDONS,
    Addon,
    AddonActivityLog,
    Event,
    handle_addon_event,
    handle_daily_addon_event,
)
from .properties import PropertiesSortAddon, format_file, format_unicode
from .removal import RemoveComments, RemoveSuggestions
from .resx import ResxUpdateAddon
from .scripts import BaseScriptAddon
from .tasks import (
    CDNProcessingLimitError,
    addon_change,
    cdn_input_limit,
    cdn_parse_html,
    cleanup_addon_activity_log,
    daily_addons,
    extract_cdn_strings,
    language_consistency,
    parse_cdn_html,
    publish_cdn_files,
    read_cdn_file,
    read_component_file,
    run_addon_manually,
    update_addon_activity_log,
)
from .webhooks import (
    MAX_WEBHOOK_RESPONSE_BODY,
    MAX_WEBHOOK_RESPONSE_HEADERS,
    MessageNotDeliveredError,
    SlackWebhookAddon,
    WebhookAddon,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from unittest.mock import Mock

    from weblate.trans.discovery import DetectedDiscoveryPreset
    from weblate.trans.file_format_params import FileFormatParams


def get_webhook_request_data(
    request: httpx2.Request,
) -> tuple[bytes, dict[str, str]]:
    """Return the concrete body and string headers prepared by the HTTP client."""
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        assert isinstance(value, str)
        headers[key] = value
    return request.content, headers


class AddonCommitContextTest(SimpleTestCase):
    def test_english_commit_labels(self) -> None:
        for addon_class, expected_name in (
            (GenerateMoAddon, "Generate MO files"),
            (GitSquashAddon, "Squash Git commits"),
        ):
            addon = addon_class(Addon(configuration={"squash": "all"}))
            component = MagicMock()
            component.linked_component = None
            component.repo_needs_merge.return_value = False
            component.effective_addon_message = DEFAULT_ADDON_MESSAGE
            with self.subTest(addon=addon_class.name), override("cs"):
                if isinstance(addon, GitSquashAddon):
                    with (
                        patch.object(addon, "ensure_repository_clean"),
                        patch.object(addon, "squash_all"),
                    ):
                        addon.post_commit(component, True)
                else:
                    self.assertTrue(addon.commit_and_push(component, files=["file.po"]))
                extra_context = component.commit_files.call_args.kwargs["extra_context"]
                self.assertIs(type(extra_context["addon_name"]), str)
                self.assertEqual(extra_context["addon_name"], expected_name)
                rendered = render_template(
                    DEFAULT_ADDON_MESSAGE,
                    component_full_name="project/component",
                    url="https://example.org/",
                    **extra_context,
                )
                self.assertIn(f"Add-on: {expected_name}", rendered)
                self.assertEqual(get_language(), "cs")


class GettextUtilityTest(SimpleTestCase):
    def test_xgettext_placeholder_comment(self) -> None:
        self.assertTrue(is_xgettext_placeholder_comment("# SOME DESCRIPTIVE TITLE.\n"))
        self.assertTrue(is_xgettext_placeholder_comment("# Copyright (C)\n"))
        self.assertTrue(is_xgettext_placeholder_comment("# Copyright (C) \n"))
        self.assertTrue(is_xgettext_placeholder_comment("# Copyright (C) 2026\n"))
        self.assertFalse(
            is_xgettext_placeholder_comment("# Copyright (C) 2026 Example Corp.\n")
        )


class AddonRepoFileTest(SimpleTestCase):
    def test_existing_permissions_are_preserved_before_replacement(self) -> None:
        replace = os.replace
        for content in ("updated", b"updated"):
            for mode in (0o640, 0o644, 0o755):
                with (
                    self.subTest(content=content, mode=mode),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    filename = Path(directory) / "configure"
                    filename.write_bytes(b"original")
                    filename.chmod(mode)

                    def replace_file(source, destination, filename=filename, mode=mode):
                        self.assertEqual(filename.read_bytes(), b"original")
                        self.assertEqual(
                            stat.S_IMODE(Path(source).stat().st_mode), mode
                        )
                        return replace(source, destination)

                    with patch(
                        "weblate.addons.base.os.replace", side_effect=replace_file
                    ):
                        BaseAddon.write_repo_file(str(filename), content)

                    self.assertEqual(filename.read_bytes(), b"updated")
                    self.assertEqual(stat.S_IMODE(filename.stat().st_mode), mode)
                    self.assertEqual(list(Path(directory).iterdir()), [filename])

    def test_permission_copy_failure_preserves_destination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "configure"
            filename.write_bytes(b"original")
            filename.chmod(0o755)

            with (
                patch(
                    "weblate.addons.base.shutil.copymode", side_effect=PermissionError
                ),
                patch("weblate.addons.base.os.replace") as replace,
                self.assertRaises(PermissionError),
            ):
                BaseAddon.write_repo_file(str(filename), "updated")

            replace.assert_not_called()
            self.assertEqual(filename.read_bytes(), b"original")
            self.assertEqual(stat.S_IMODE(filename.stat().st_mode), 0o755)
            self.assertEqual(list(Path(directory).iterdir()), [filename])

    def test_new_file_keeps_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "generated"
            BaseAddon.write_repo_file(str(filename), "new content")
            self.assertEqual(filename.read_text(encoding="utf-8"), "new content")
            self.assertEqual(stat.S_IMODE(filename.stat().st_mode), 0o600)


class PropertiesUtilityTest(SimpleTestCase):
    def test_format_unicode_only_rewrites_matching_lines(self) -> None:
        lines = MagicMock(spec=list)
        lines.__iter__.return_value = iter(
            ["plain=value\n", "escaped=\\U00e1 and \\u00f3\n"]
        )

        format_unicode(lines)

        lines.__setitem__.assert_called_once_with(1, "escaped=\\u00E1 and \\u00F3\n")


class NoOpAddon(BaseAddon):
    """Testing add-on doing nothing."""

    settings_form = BaseAddonForm
    name = "weblate.base.test"
    verbose = "Test add-on"
    description = "Test add-on"


class PreviewAddonForm(BaseAddonForm):
    workflow = forms.JSONField()
    preview_component = forms.IntegerField(min_value=1, required=False)
    preview_change = forms.IntegerField(min_value=1, required=False)

    def __init__(
        self,
        user: User | None,
        addon: PreviewAddon,
        instance: Addon | None = None,
        *args: object,
        **kwargs: object,
    ) -> None:
        super().__init__(user, addon, instance, *args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.form_tag = False


class PreviewAddon(NoOpAddon):
    settings_form = PreviewAddonForm
    name = "weblate.base.preview"
    has_preview = True

    def get_settings_form_data(self) -> dict[str, str]:
        return {"workflow": json.dumps(self.instance.configuration["workflow"])}

    def preview(
        self,
        workflow: object,
        component_id: int | None,
        change_id: int | None = None,
        actor: User | None = None,
    ) -> dict[str, object]:
        return {
            "workflow": workflow,
            "component": component_id,
            "change": change_id,
            "actor": actor.pk if actor else None,
        }


class CrashAddonError(Exception):
    pass


class CrashAddon(UpdateBaseAddon):
    """Testing add-on doing nothing."""

    name = "weblate.base.crash"
    verbose = "Crash test add-on"
    description = "Crash test add-on"

    def update_translations(
        self, component: Component, previous_head: str, changed_files: list[str]
    ) -> None:
        if previous_head:
            msg = "Test error"
            raise CrashAddonError(msg)

    @classmethod
    def can_install(
        cls,
        *,
        # ruff: ignore[unused-class-method-parameter]
        component: Component | None = None,
        # ruff: ignore[unused-class-method-parameter]
        category: Category | None = None,
        # ruff: ignore[unused-class-method-parameter]
        project: Project | None = None,
    ) -> bool:
        return False


class TypedConfigAddonStoredConfiguration(TypedDict, total=False):
    count: int | str


class TypedConfigAddonConfiguration(TypedDict):
    count: int


class TLSConfiguration(TypedDict):
    amqp_url: str
    ca_cert: str
    client_key: str
    client_cert: str


class TypedConfigAddon(
    BaseAddon[TypedConfigAddonStoredConfiguration, TypedConfigAddonConfiguration]
):
    """Testing add-on with typed configuration normalization."""

    name = "weblate.base.typed"
    verbose = "Typed test add-on"
    description = "Typed test add-on"

    def normalize_configuration(
        self, configuration: TypedConfigAddonStoredConfiguration
    ) -> TypedConfigAddonConfiguration:
        raw_count = configuration.get("count", 0)
        if isinstance(raw_count, str):
            raw_count = int(raw_count)
        return {"count": raw_count}


class ManualResultAddon(BaseAddon):
    events: ClassVar[set[AddonEvent]] = {AddonEvent.EVENT_MANUAL}
    name = "weblate.base.manual-result"
    verbose = "Manual result add-on"
    description = "Manual result add-on"

    def manual_component(
        self,
        component: Component,
        activity_log_id: int | None = None,
    ) -> dict | None:
        return {"component": component.slug}


class TestAddonMixin:
    def setUp(self) -> None:
        super().setUp()
        addons_override = override_settings(
            WEBLATE_ADDONS=(
                *settings.WEBLATE_ADDONS,
                "weblate.addons.tests.NoOpAddon",
                "weblate.addons.tests.ExampleAddon",
                "weblate.addons.tests.CrashAddon",
                "weblate.addons.tests.ExamplePreAddon",
                "weblate.addons.tests.ManualResultAddon",
            )
        )
        addons_override.enable()
        self.addCleanup(addons_override.disable)


class AddonBaseTest(TestAddonMixin, ComponentTestCase):
    def test_safe_template_warning_is_visible_to_task_readers(self) -> None:
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "scope": "component",
                "filename": "stats.txt",
                "template": "Header\n{% /private/repo %}",
            },
        )
        task_id = "addon-safe-template-warning"
        task = SimpleNamespace(request=SimpleNamespace(id=task_id))
        with patch("weblate.trans.models.component.current_task", task):
            handle_addon_event(
                AddonEvent.EVENT_COMPONENT_UPDATE,
                "component_update",
                args=(self.component,),
                component=self.component,
                addon_queryset=[addon.instance],
            )
        with patch.object(self.user, "has_perm", return_value=False):
            public = "\n".join(get_visible_task_log(task_id, self.user))
        self.assertIn("Line 2: Unsupported template tag", public)
        self.assertNotIn("/private/repo", public)

    def test_template_warning_details_require_repository_permission(self) -> None:
        for scope in ("component", "translation"):
            with self.subTest(scope=scope):
                addon = GenerateFileAddon.create(
                    acting_user=get_test_actor(self),
                    component=self.component,
                    run=False,
                    configuration={
                        "scope": scope,
                        "filename": "stats.txt",
                        "template": "{% invalid %}",
                    },
                )
                task_id = f"addon-template-warning-{scope}"
                task = SimpleNamespace(request=SimpleNamespace(id=task_id))
                diagnostic = (
                    f"Template diagnostic at {self.component.full_path}/stats.txt"
                )
                translation = self.get_translation() if scope == "translation" else None
                with (
                    patch("weblate.trans.models.component.current_task", task),
                    patch(
                        "weblate.addons.generate.render_template",
                        side_effect=TemplateSyntaxError(diagnostic),
                    ),
                ):
                    handle_addon_event(
                        AddonEvent.EVENT_PRE_COMMIT
                        if translation
                        else AddonEvent.EVENT_COMPONENT_UPDATE,
                        "pre_commit" if translation else "component_update",
                        args=(translation, "Author", False)
                        if translation
                        else (self.component,),
                        component=self.component,
                        translation=translation,
                        addon_queryset=[addon.instance],
                    )
                with patch.object(self.user, "has_perm", return_value=False):
                    public = "\n".join(get_visible_task_log(task_id, self.user))
                self.assertIn("An operation reported a warning.", public)
                self.assertNotIn("Template diagnostic", public)
                with patch.object(self.user, "has_perm", return_value=True):
                    private = "\n".join(get_visible_task_log(task_id, self.user))
                self.assertIn("Template diagnostic", private)
                self.assertNotIn(self.component.full_path, private)

    def test_script_template_failure_prevents_execution(self) -> None:
        addon = BaseScriptAddon(Addon())
        addon.add_file = "{% invalid %}"
        translation = self.get_translation()
        with (
            patch.object(addon, "run_script") as script,
            self.assertRaises(TemplateSyntaxError),
        ):
            addon.pre_commit(translation, "Author", False)
        script.assert_not_called()
        self.assertEqual(translation.addon_commit_files, [])

    def test_generate_template_failure_preserves_file_and_records_error(self) -> None:
        for setting in ("filename", "template"):
            with self.subTest(setting=setting):
                configuration = {
                    "scope": "component",
                    "filename": "stats.txt",
                    "template": "New content",
                }
                configuration[setting] = "{% invalid %}"
                addon = GenerateFileAddon.create(
                    acting_user=get_test_actor(self),
                    component=self.component,
                    configuration=configuration,
                    run=False,
                )
                output = Path(self.component.full_path, "stats.txt")
                output.write_text("Original content", encoding="utf-8")
                with patch("weblate.addons.models.report_error") as report:
                    handle_addon_event(
                        AddonEvent.EVENT_COMPONENT_UPDATE,
                        "component_update",
                        kwargs={"component": self.component},
                        component=self.component,
                        addon_queryset=[addon.instance],
                    )
                activity = AddonActivityLog.objects.filter(addon=addon.instance).latest(
                    "pk"
                )
                self.assertEqual(activity.status, AddonActivityLogStatus.ERROR)
                self.assertEqual(output.read_text(encoding="utf-8"), "Original content")
                report.assert_not_called()

    def test_template_failure_is_logged_without_error_reporting(self) -> None:
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        for error in (TemplateSyntaxError("Invalid template"), RuntimeError("bug")):
            with (
                self.subTest(error=error),
                patch.object(NoOpAddon, "post_update", side_effect=error),
                patch("weblate.addons.models.report_error") as report,
            ):
                handle_addon_event(
                    AddonEvent.EVENT_POST_UPDATE,
                    "post_update",
                    kwargs={"component": self.component},
                    component=self.component,
                    addon_queryset=[addon.instance],
                )
                activity = AddonActivityLog.objects.filter(addon=addon.instance).latest(
                    "pk"
                )
                self.assertEqual(activity.status, AddonActivityLogStatus.ERROR)
                self.assertIn(str(error), str(activity.details))
                self.assertEqual(report.called, isinstance(error, RuntimeError))

    def test_pending_commit_reuses_unit_addon_cache(self) -> None:
        self.check_pending_commit_unit_addon_cache(self.component)

    def test_pending_linked_commit_reuses_unit_addon_cache(self) -> None:
        self.check_pending_commit_unit_addon_cache(self.create_link_existing())

    def check_pending_commit_unit_addon_cache(self, component: Component) -> None:
        callback = self.enterContext(
            patch.object(NoOpAddon, "unit_post_save", create=True)
        )
        with patch.object(NoOpAddon, "events", {AddonEvent.EVENT_UNIT_POST_SAVE}):
            NoOpAddon.create(acting_user=self.user, component=component, run=False)
        translation = component.translation_set.get(language_code="cs")
        units = list(translation.unit_set.order_by("pk"))
        for unit in units:
            unit.translate(self.user, "Pending add-on test", STATE_TRANSLATED)

        translation = Translation.objects.get(pk=translation.pk)
        callback.reset_mock()
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(translation.commit_pending("test", self.user))

        self.assertEqual(callback.call_count, len(units))
        self.assertCountEqual(
            [call.args[0].pk for call in callback.call_args_list],
            [unit.pk for unit in units],
        )
        commit_translation = callback.call_args_list[0].args[0].translation
        self.assertEqual(commit_translation, translation)
        for call in callback.call_args_list:
            self.assertIs(call.args[0].translation, commit_translation)
            self.assertEqual(call.args[0].translation.component_id, component.pk)
            self.assertFalse(call.args[1])
        self.assertEqual(
            sum(
                query["sql"].startswith("SELECT")
                and 'FROM "addons_addon"' in query["sql"]
                for query in queries.captured_queries
            ),
            2 if component.linked_component_id else 1,
        )
        self.assertFalse(
            PendingUnitChange.objects.for_translation(
                translation, apply_filters=False
            ).exists()
        )

    def test_postconfigure_task_preserves_actor(self) -> None:
        from weblate.addons.tasks import postconfigure_addon  # ruff: ignore[import-outside-top-level]

        addon = NoOpAddon.create(
            component=self.component, acting_user=self.user, run=False
        )
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch.object(postconfigure_addon, "delay_on_commit") as delay,
        ):
            addon.post_configure()
        delay.assert_called_once_with(addon.instance.pk)

        actors = []
        with (
            acting_user_context(self.user),
            patch.object(
                NoOpAddon,
                "post_configure_run",
                side_effect=lambda: actors.append(get_acting_user()),
            ),
        ):
            postconfigure_addon(addon.instance.pk)
        self.assertEqual(actors, [self.user])

    def test_configuration_requires_actor(self) -> None:
        with (
            acting_user_context(None),
            patch("weblate.trans.models.change.report_message") as report,
            self.assertRaisesRegex(
                RuntimeWarning, "History entry created without a user"
            ),
        ):
            Addon.objects.create(name=NoOpAddon.name, component=self.component)
        report.assert_called_once()

    def create_change_addon(self, **kwargs) -> Addon:
        actor = kwargs.pop("acting_user", self.user)
        with (
            acting_user_context(actor),
            patch("weblate.addons.tasks.addon_change.delay_on_commit"),
        ):
            addon = Addon.objects.create(name=NoOpAddon.name, **kwargs)
        Event.objects.create(addon=addon, event=AddonEvent.EVENT_CHANGE)
        return addon

    def create_addon_change(self, component: Component | None = None) -> Change:
        component = component or self.component
        with patch("weblate.addons.tasks.addon_change.delay_on_commit"):
            return Change.objects.create(
                user=get_test_actor(self),
                action=ActionEvents.CHANGE,
                category=component.category,
                component=component,
                project=component.project,
            )

    def test_can_install(self) -> None:
        self.assertTrue(NoOpAddon.can_install(component=self.component))

    def test_needs_component_blocks_non_component_install(self) -> None:
        """Addons with needs_component=True cannot be installed at category/project/site level."""
        self.assertFalse(DiscoveryAddon.can_install(project=self.project))
        category = self.create_category(self.project)
        self.assertFalse(DiscoveryAddon.can_install(category=category))
        self.assertFalse(DiscoveryAddon.can_install())

    def test_example(self) -> None:
        self.assertTrue(ExampleAddon.can_install(component=self.component))
        addon = ExampleAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        addon.pre_commit(None, "", True)

    def test_create(self) -> None:
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertEqual(addon.name, "weblate.base.test")
        self.assertEqual(self.component.addon_set.count(), 1)

    def test_addon_change_history_redacts_credentials(self) -> None:
        configuration = {
            "event_filter": CHANGE_EVENT_FILTER_CONTENT,
            "events": [],
            "secret": "first-secret",
            "webhook_url": "https://example.com/private-hook",
        }
        addon = WebhookAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration=configuration,
            run=False,
        ).instance

        created = self.component.change_set.get(action=ActionEvents.ADDON_CREATE)
        self.assertEqual(created.details["schema"], ADDON_CHANGE_DETAILS_SCHEMA)
        self.assertEqual(
            created.details["configuration"],
            {
                "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                "events": [],
                "secret": None,
                "webhook_url": None,
            },
        )
        self.assertEqual(created.details["redacted_fields"], ["secret", "webhook_url"])

        addon.configuration["secret"] = "rotated-secret"
        addon.save()

        changed = self.component.change_set.get(action=ActionEvents.ADDON_CHANGE)
        self.assertEqual(changed.details["changed_fields"], ["secret"])
        self.assertIn("<code>secret</code> (redacted)", changed.get_details_display())
        self.assertNotIn("first-secret", str(changed.details))
        self.assertNotIn("rotated-secret", str(changed.details))

        addon.delete()

        removed = self.component.change_set.get(action=ActionEvents.ADDON_REMOVE)
        self.assertEqual(
            removed.details["changed_fields"],
            ["event_filter", "events", "secret", "webhook_url"],
        )
        self.assertNotIn("rotated-secret", str(removed.details))

    def test_create_category_addon(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save()
        addon = NoOpAddon.create(category=category, acting_user=self.user)
        self.assertEqual(addon.name, "weblate.base.test")
        self.assertEqual(category.addon_set.count(), 1)
        self.assertIn("Test category", str(addon.instance))
        self.component.drop_addons_cache()
        self.assertIn("weblate.base.test", self.component.addons_cache.names)

        sitewide = Addon.objects.filter_sitewide()
        self.assertEqual(sitewide.count(), 0)

    def test_create_project_addon(self) -> None:
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), project=self.component.project
        )
        self.assertEqual(addon.name, "weblate.base.test")
        self.assertEqual(self.component.project.addon_set.count(), 1)
        self.assertEqual("Test add-on: Test", str(addon.instance))

    def test_create_site_wide_addon(self) -> None:
        addon = NoOpAddon.create(acting_user=self.user)
        self.assertEqual(addon.name, "weblate.base.test")
        addon_object = Addon.objects.filter(name="weblate.base.test")
        self.assertEqual(addon_object.count(), 1)
        self.assertEqual("Test add-on: site-wide", str(addon.instance))

    def test_daily_addons_prefetches_component_projects(self) -> None:
        second_component = self.create_po_new_base(
            name="Other component",
            slug="other-component",
            project=self.project,
        )
        for component in (self.component, second_component):
            addon = NoOpAddon.create(
                acting_user=get_test_actor(self), component=component, run=False
            ).instance
            Event.objects.create(addon=addon, event=AddonEvent.EVENT_DAILY)

        with CaptureQueriesContext(connection) as queries:
            daily_addons(modulo=False)

        project_queries = [
            query["sql"]
            for query in queries
            if 'FROM "trans_project" WHERE' in query["sql"]
        ]
        self.assertEqual(project_queries, [])

    def test_addon_change_does_not_prefetch_all_addon_components(self) -> None:
        other_component = self.create_po_new_base(
            name="Other component",
            slug="other-component",
            project=self.project,
        )
        skipped_addon = self.create_change_addon(component=other_component)
        project_addon = self.create_change_addon(project=self.project)
        change = self.create_addon_change()
        AddonActivityLog.objects.all().delete()

        with CaptureQueriesContext(connection) as queries:
            addon_change.run([change.pk])

        # Includes prefetching the history actor and current component project.
        self.assertEqual(13, len(queries), [query["sql"] for query in queries])
        component_queries = [
            query["sql"]
            for query in queries
            if 'FROM "trans_component"' in query["sql"]
        ]
        self.assertEqual(1, len(component_queries), component_queries)
        activity_log_select_queries = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('SELECT "addons_addonactivitylog"')
        ]
        self.assertEqual([], activity_log_select_queries)
        self.assertFalse(AddonActivityLog.objects.filter(addon=skipped_addon).exists())
        self.assertTrue(AddonActivityLog.objects.filter(addon=project_addon).exists())

    def test_addon_change_matches_ancestor_category_addon(self) -> None:
        parent = self.create_category(self.project)
        child = Category.objects.create(
            category=parent,
            name="Child category",
            project=self.project,
            slug="child-category",
        )
        self.component.category = child
        self.component.save()
        addon = self.create_change_addon(category=parent)
        change = self.create_addon_change()
        AddonActivityLog.objects.all().delete()

        with CaptureQueriesContext(connection) as queries:
            addon_change.run([change.pk])

        # Includes the history actor, current project and category paths.
        self.assertEqual(17, len(queries), [query["sql"] for query in queries])
        activity_log_select_queries = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('SELECT "addons_addonactivitylog"')
        ]
        self.assertEqual([], activity_log_select_queries)
        self.assertTrue(AddonActivityLog.objects.filter(addon=addon).exists())

    def test_manual_returns_component_result(self) -> None:
        addon = ManualResultAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        self.assertEqual(addon.manual(component=self.component), {"component": "test"})

    def test_manual_aggregates_multiple_component_results(self) -> None:
        component2 = self.create_po_new_base(
            name="Test 2",
            slug="test-2",
            project=self.project,
        )
        addon = ManualResultAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        )

        self.assertEqual(
            addon.manual(project=self.project),
            {
                "components": {
                    self.component.full_slug: {"component": "test"},
                    component2.full_slug: {"component": component2.slug},
                }
            },
        )

    def test_scoped_outcome_preserves_implicit_success(self) -> None:
        self.create_po_new_base(
            name="Test 2",
            slug="test-2",
            project=self.project,
        )
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        )
        handler = MagicMock(
            side_effect=[
                None,
                AddonEventOutcome.skipped(AddonActivityLogReason.REQUIRED_FILE_MISSING),
            ]
        )

        result = addon.handle_scoped_component_event(
            handler,
            project=self.project,
        )

        self.assertIsNone(result)
        self.assertEqual(handler.call_count, 2)

    def test_can_run_manually_for_manual_addon(self) -> None:
        addon = ManualResultAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        self.assertTrue(addon.instance.can_run_manually)

    @patch("weblate.addons.tasks.run_addon_manually.delay_on_commit")
    def test_schedule_manual_run(self, mocked_delay: Mock) -> None:
        addon = ManualResultAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        addon.instance.schedule_manual_run()

        mocked_delay.assert_called_once_with(addon.instance.pk, user_id=None)

    def test_run_addon_manually(self) -> None:
        addon = ManualResultAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        run_addon_manually(addon.instance.pk)

        activity = AddonActivityLog.objects.get(addon=addon.instance)
        self.assertEqual(activity.event, AddonEvent.EVENT_MANUAL)
        self.assertEqual(activity.details["result"], {"component": "test"})
        self.assertEqual(activity.status, AddonActivityLog.Status.SUCCESS)

    def test_addon_event_records_skipped_outcome(self) -> None:
        addon = self.create_change_addon(component=self.component)
        change = self.create_addon_change()

        with patch.object(
            NoOpAddon,
            "change_event",
            return_value=AddonEventOutcome.skipped(
                AddonActivityLogReason.NO_RELEVANT_CHANGES
            ),
        ):
            handle_addon_event(
                AddonEvent.EVENT_CHANGE,
                "change_event",
                (change,),
                component=self.component,
                addon_queryset=[addon],
            )

        activity = AddonActivityLog.objects.get(addon=addon)
        self.assertEqual(activity.status, AddonActivityLog.Status.SKIPPED)
        self.assertEqual(
            activity.details["reason"],
            AddonActivityLogReason.NO_RELEVANT_CHANGES,
        )
        self.assertEqual(
            activity.get_details_display(),
            "There are no relevant changes to process.",
        )

    def test_addon_event_preserves_pending_outcome(self) -> None:
        addon = self.create_change_addon(component=self.component)
        change = self.create_addon_change()

        with patch.object(
            NoOpAddon,
            "change_event",
            return_value=AddonEventOutcome.pending(),
        ):
            handle_addon_event(
                AddonEvent.EVENT_CHANGE,
                "change_event",
                (change,),
                component=self.component,
                addon_queryset=[addon],
            )

        activity = AddonActivityLog.objects.get(addon=addon)
        self.assertEqual(activity.status, AddonActivityLog.Status.PENDING)

    def test_no_log_event_does_not_create_activity(self) -> None:
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        ).instance
        unit = self.get_unit()

        handle_addon_event(
            AddonEvent.EVENT_UNIT_PRE_CREATE,
            "unit_pre_create",
            (unit,),
            component=self.component,
            addon_queryset=[addon],
        )

        self.assertFalse(AddonActivityLog.objects.filter(addon=addon).exists())

    def test_add_form(self) -> None:
        form = NoOpAddon.get_add_form(self.user, component=self.component, data={})
        assert form is not None
        self.assertTrue(form.is_valid())
        form.save()
        self.assertEqual(self.component.addon_set.count(), 1)

        addon = self.component.addon_set.all()[0]
        self.assertEqual(addon.name, "weblate.base.test")

    def test_add_form_category_addon(self) -> None:
        category = self.create_category(self.project)
        form = NoOpAddon.get_add_form(self.user, category=category, data={})
        assert form is not None
        self.assertTrue(form.is_valid())
        form.save()
        self.assertEqual(category.addon_set.count(), 1)

        addon = category.addon_set.all()[0]
        self.assertEqual(addon.name, "weblate.base.test")

    def test_add_form_project_addon(self) -> None:
        form = NoOpAddon.get_add_form(
            self.user, project=self.component.project, data={}
        )
        assert form is not None
        self.assertTrue(form.is_valid())
        form.save()
        self.assertEqual(self.component.project.addon_set.count(), 1)

        addon = self.component.project.addon_set.all()[0]
        self.assertEqual(addon.name, "weblate.base.test")

    def test_add_form_site_wide_addon(self) -> None:
        form = NoOpAddon.get_add_form(self.user, data={})
        assert form is not None
        self.assertTrue(form.is_valid())
        form.save()
        addon_object = Addon.objects.filter(name="weblate.base.test")
        self.assertEqual(addon_object.count(), 1)

        addon = addon_object[0]
        self.assertEqual("Test add-on: site-wide", str(addon))

    def test_nested_category_addon_in_component_cache(self) -> None:
        """Addon on a parent category should appear in child component's cache."""
        parent = self.create_category(self.project)
        child = Category.objects.create(
            name="Child", slug="child", project=self.project, category=parent
        )
        self.component.category = child
        self.component.save()
        NoOpAddon.create(category=parent, acting_user=self.user)
        self.component.drop_addons_cache()
        self.assertIn("weblate.base.test", self.component.addons_cache.names)


class DjangoExtractPotFormTest(SimpleTestCase):
    def test_excluded_source_directories(self) -> None:
        addon = SimpleNamespace(
            instance=SimpleNamespace(component=None, pk=None),
            documentation_build=False,
        )
        form = DjangoExtractPotForm(
            None,
            addon,
            data={
                "interval": "weekly",
                "excluded_source_directories": " crm \n\napps/billing\ncrm",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["excluded_source_directories"], "crm\napps/billing"
        )
        for directory in ("/crm", "../crm", "apps/../crm", ".", "C:/crm"):
            with self.subTest(directory=directory):
                form = DjangoExtractPotForm(
                    None,
                    addon,
                    data={
                        "interval": "weekly",
                        "excluded_source_directories": directory,
                    },
                )
                self.assertFalse(form.is_valid())
                self.assertIn("excluded_source_directories", form.errors)

    @override_settings(LOCALE_FILTER_FILES=False)
    def test_template_intermediate_cannot_replace_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / "page.html").touch()
            (source / "page.html.py").touch()
            command = WeblateDjangoMakemessagesCommand()
            command.domain = "django"
            command.source_prefix = "."
            command.excluded_directories = []
            command.symlinks = False
            command.ignore_patterns = []
            command.extensions = {".html"}
            command.settings_available = False
            command.locale_paths = [directory]
            command.default_locale_path = directory
            command.verbosity = 0
            with self.assertRaisesRegex(
                CommandError, "preprocessing path already exists"
            ):
                command.find_files(directory)

    @override_settings(LOCALE_FILTER_FILES=False)
    def test_rejects_newline_source_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / "ordinary.py").write_text("", encoding="utf-8")
            (source / "crafted\npath.py").write_text("", encoding="utf-8")
            for exclusions in ([], [str(source / "excluded")]):
                with self.subTest(exclusions=exclusions):
                    command = WeblateDjangoMakemessagesCommand()
                    command.domain = "django"
                    command.source_prefix = "."
                    command.excluded_directories = exclusions
                    command.symlinks = False
                    command.ignore_patterns = []
                    command.extensions = {".py"}
                    command.settings_available = False
                    command.locale_paths = [directory]
                    command.default_locale_path = directory
                    command.verbosity = 0
                    with self.assertRaisesRegex(
                        CommandError, "Unsupported newline in source file path"
                    ):
                        command.find_files(directory)


class XgettextExtractPotFormTest(SimpleTestCase):
    def test_rejects_potfiles_symlink_outside_repository_before_stat(self) -> None:
        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.symlink(outside_dir, Path(repository_dir) / "po")

        component = SimpleNamespace(
            full_path=repository_dir,
            check_file_is_valid=lambda filename: filename,
        )
        addon = SimpleNamespace(
            instance=SimpleNamespace(component=component, pk=None),
            documentation_build=False,
        )
        form = XgettextExtractPotForm(
            None,
            addon,
            data={
                "interval": "weekly",
                "update_po_files": True,
                "input_mode": "potfiles",
                "language": "Python",
                "source_patterns": "",
                "potfiles_path": "po/POTFILES.in",
            },
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["potfiles_path"],
            ["Invalid symbolic link in a repository."],
        )

    def test_rejects_potfiles_symlink_outside_repository(self) -> None:
        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.symlink(outside_dir, Path(repository_dir) / "po")

        repository = SimpleNamespace(path=repository_dir, metadata_dir_name=None)
        repository.resolve_symlinks = lambda path: Repository.resolve_symlinks(
            repository, path
        )
        component = SimpleNamespace(
            full_path=repository_dir,
            check_file_is_valid=lambda filename: Component.check_file_is_valid(
                SimpleNamespace(repository=repository), filename
            ),
        )
        addon = SimpleNamespace(
            instance=SimpleNamespace(component=component, pk=None),
            documentation_build=False,
        )
        form = XgettextExtractPotForm(
            None,
            addon,
            data={
                "interval": "weekly",
                "update_po_files": True,
                "input_mode": "potfiles",
                "language": "Python",
                "source_patterns": "",
                "potfiles_path": "po/POTFILES.in",
            },
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["potfiles_path"],
            ["Invalid symbolic link in a repository."],
        )


class GettextRepositoryPathValidationTest(SimpleTestCase):
    @staticmethod
    def build_fake_component(repository_dir: str, *, new_base: str) -> Component:
        repository = SimpleNamespace(path=repository_dir, metadata_dir_name=None)
        repository.resolve_symlinks = lambda path: Repository.resolve_symlinks(
            repository, path
        )
        component = Component(
            file_format="po",
            filemask="*.po",
            new_base=new_base,
            source_language_id=1,
        )
        component.__dict__["full_path"] = repository_dir
        component.__dict__["repository"] = repository
        component.log_error = lambda *_args, **_kwargs: None
        component.check_file_is_valid = lambda filename: Component.check_file_is_valid(
            component, filename
        )
        component.get_new_base_filename = lambda: component.check_file_is_valid(
            os.path.join(repository_dir, new_base)
        )
        return component

    @staticmethod
    def build_fake_addon(addon_class, component: Component):
        addon = addon_class.__new__(addon_class)
        addon.instance = SimpleNamespace(component=component, pk=None, configuration={})
        addon.documentation_build = False
        addon.alerts = []
        addon.extra_files = []
        return addon

    def test_text_updates_preserve_destination_on_failure(self) -> None:
        for kind, original in (
            ("properties", "z=last\na=first\n"),
            ("linguas", "de\n"),
            ("configure", 'ALL_LINGUAS="de"\n'),
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                filename = Path(directory) / "metadata"
                filename.write_text(original, encoding="utf-8")
                component = MagicMock()
                component.translation_set.exclude.return_value.values_list.return_value = MagicMock(
                    __iter__=lambda _self: iter(["cs"]),
                    order_by=lambda *_args: ["cs"],
                )
                addon_class = (
                    UpdateLinguasAddon if kind == "linguas" else UpdateConfigureAddon
                )
                addon = self.build_fake_addon(addon_class, component)

                def fail_replace(
                    source, destination, filename=filename, original=original
                ) -> None:
                    self.assertEqual(Path(destination), filename)
                    self.assertNotEqual(
                        Path(source).read_text(encoding="utf-8"), original
                    )
                    self.assertEqual(filename.read_text(encoding="utf-8"), original)
                    msg = "replacement failed"
                    raise OSError(msg)

                with (
                    patch("weblate.addons.base.os.replace", side_effect=fail_replace),
                    self.assertRaisesMessage(OSError, "replacement failed"),
                ):
                    if kind == "properties":
                        format_file(str(filename), case_sensitive=True)
                    elif kind == "linguas":
                        addon.sync_linguas(component, str(filename))
                    else:
                        addon.sync_linguas(component, [str(filename)])
                self.assertEqual(filename.read_text(encoding="utf-8"), original)
                self.assertEqual(list(Path(directory).iterdir()), [filename])

    def test_xgettext_stages_output(self) -> None:
        for result in ("success", "failure", "no output"):
            with (
                self.subTest(result=result),
                tempfile.TemporaryDirectory() as directory,
            ):
                component = self.build_fake_component(
                    directory, new_base="messages.pot"
                )
                template = Path(directory) / "messages.pot"
                template.write_bytes(b"original")
                addon = self.build_fake_addon(XgettextAddon, component)
                generated = None

                def run_process(
                    component, command, *, template=template, result=result, **kwargs
                ):
                    nonlocal generated
                    generated = Path(command[command.index("--output") + 1])
                    self.assertNotEqual(generated, template)
                    if result != "no output":
                        generated.write_bytes(b"generated")
                    self.assertEqual(template.read_bytes(), b"original")
                    return None if result == "failure" else ""

                with (
                    patch.object(
                        XgettextAddon, "has_relevant_changes", return_value=True
                    ),
                    patch.object(
                        XgettextAddon, "resolve_input_files", return_value=["source.py"]
                    ),
                    patch.object(
                        XgettextAddon, "get_gettext_format_args", return_value=[]
                    ),
                    patch.object(XgettextAddon, "run_process", side_effect=run_process),
                ):
                    self.assertEqual(
                        addon.execute_update(component, "", []), result != "failure"
                    )
                assert generated is not None
                self.assertFalse(generated.parent.exists())
                self.assertEqual(
                    template.read_bytes(),
                    b"generated" if result == "success" else b"original",
                )
                self.assertEqual(list(Path(directory).iterdir()), [template])

    def test_generated_templates_preserve_destination_on_replace_failure(self) -> None:
        for addon_class in (DjangoAddon, SphinxAddon):
            with (
                self.subTest(addon=addon_class.name),
                tempfile.TemporaryDirectory() as directory,
            ):
                component = self.build_fake_component(
                    directory, new_base="locale/django.pot"
                )
                template_filename = component.get_new_base_filename()
                assert template_filename is not None
                template = Path(template_filename)
                template.parent.mkdir(parents=True)
                template.write_bytes(b"original")
                addon = self.build_fake_addon(addon_class, component)

                def run_process(component, command, env=None, **kwargs):
                    output = (
                        Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
                        if env
                        else Path(command[-1])
                    )
                    output.mkdir(parents=True, exist_ok=True)
                    (output / "django.pot").write_bytes(b"generated")
                    return ""

                def fail_replace(source, destination, template=template) -> None:
                    self.assertEqual(Path(destination), template)
                    self.assertEqual(Path(source).read_bytes(), b"generated")
                    self.assertEqual(template.read_bytes(), b"original")
                    msg = "replacement failed"
                    raise OSError(msg)

                with (
                    patch.object(
                        DjangoAddon, "get_source_dir", return_value=Path(directory)
                    ),
                    patch.object(
                        DjangoAddon,
                        "validate_django_repository_tree",
                        return_value=True,
                    ),
                    patch.object(
                        SphinxAddon,
                        "get_sphinx_source_dir",
                        return_value=Path(directory),
                    ),
                    patch.object(
                        SphinxAddon, "validate_repository_tree", return_value=True
                    ),
                    patch.object(SphinxAddon, "postprocess_sphinx_template"),
                    patch.object(
                        addon_class, "get_gettext_format_args", return_value=[]
                    ),
                    patch.object(addon_class, "run_process", side_effect=run_process),
                    patch("weblate.addons.base.os.replace", side_effect=fail_replace),
                    self.assertRaisesMessage(OSError, "replacement failed"),
                ):
                    addon.execute_update(component, "", [])
                self.assertEqual(template.read_bytes(), b"original")
                self.assertEqual(list(template.parent.iterdir()), [template])

    def test_render_repo_filename_rejects_broken_leaf_symlink_outside_repository(
        self,
    ) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        target = Path(repository_dir) / "stats" / "cs.json"
        outside_target = Path(outside_dir) / "cs.json"
        target.parent.mkdir(parents=True)
        target.symlink_to(outside_target)

        component = self.build_fake_component(repository_dir, new_base="messages.pot")
        addon = self.build_fake_addon(BaseAddon, component)
        translation = SimpleNamespace(component=component)

        for scope in ({"translation": translation}, {"component": component}):
            with (
                self.subTest(scope=next(iter(scope))),
                patch(
                    "weblate.addons.base.render_template", return_value="stats/cs.json"
                ),
            ):
                self.assertIsNone(addon.render_repo_filename("stats/cs.json", **scope))
        self.assertFalse(outside_target.exists())

    def test_render_repo_filename_rejects_symlinked_parent_outside_repository(
        self,
    ) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.symlink(outside_dir, Path(repository_dir) / "stats")

        component = self.build_fake_component(repository_dir, new_base="messages.pot")
        addon = self.build_fake_addon(BaseAddon, component)
        translation = SimpleNamespace(component=component)

        for scope in ({"translation": translation}, {"component": component}):
            with (
                self.subTest(scope=next(iter(scope))),
                patch(
                    "weblate.addons.base.render_template",
                    return_value="stats/new/cs.json",
                ),
            ):
                self.assertIsNone(
                    addon.render_repo_filename("stats/new/cs.json", **scope)
                )
        self.assertFalse((Path(outside_dir) / "new").exists())

    def test_meson_form_rejects_gettext_symlink_outside_repository(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        (Path(repository_dir) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (Path(outside_dir) / "meson.build").write_text("", encoding="utf-8")
        (Path(outside_dir) / "POTFILES").write_text("src/main.c\n", encoding="utf-8")
        os.symlink(outside_dir, Path(repository_dir) / "po")

        component = self.build_fake_component(
            repository_dir, new_base="po/messages.pot"
        )
        addon = self.build_fake_addon(MesonAddon, component)
        form = MesonExtractPotForm(
            None,
            addon,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
                "preset": "glib",
            },
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.non_field_errors(),
            [
                "The Meson add-on expects a Meson gettext directory with meson.build and POTFILES or POTFILES.in."
            ],
        )

    def test_django_validates_excluded_file_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "page.html.py").symlink_to(root.parent / "outside")
            component = self.build_fake_component(
                directory, new_base="locale/django.pot"
            )
            addon = self.build_fake_addon(DjangoAddon, component)
            self.assertFalse(
                addon.validate_repository_tree(
                    component, root, excluded_directories=frozenset({"page.html.py"})
                )
            )

    def test_django_directory_alias_does_not_hide_unexcluded_tree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "real" / "nested").mkdir(parents=True)
            (root / "alias").symlink_to(root / "real")
            (root / "real" / "nested" / "source.py").symlink_to(root.parent / "outside")
            component = self.build_fake_component(
                directory, new_base="locale/django.pot"
            )
            addon = self.build_fake_addon(DjangoAddon, component)
            iterdir = Path.iterdir

            def ordered_entries(path: Path):
                if path == root:
                    return iter([root / "real", root / "alias"])
                return iterdir(path)

            with (
                patch.object(Path, "iterdir", ordered_entries),
                patch.object(
                    addon,
                    "get_excluded_source_directories",
                    return_value=["alias/nested"],
                ),
            ):
                self.assertFalse(addon.validate_django_repository_tree(component, root))

    def test_django_execute_update_rejects_source_symlink_outside_repository(
        self,
    ) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.symlink(outside_dir, Path(repository_dir) / "src")

        component = self.build_fake_component(
            repository_dir, new_base="src/locale/django.pot"
        )
        addon = self.build_fake_addon(DjangoAddon, component)

        result = addon.execute_update(component, "", [])

        self.assertFalse(result)
        self.assertEqual(
            addon.alerts[-1]["error"],
            "Repository contains symlink outside repository",
        )

    def test_django_execute_update_skips_repository_locale_tree_validation(
        self,
    ) -> None:
        repository_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        repository_locale_dir = Path(repository_dir) / "locale" / "cs" / "LC_MESSAGES"
        repository_locale_dir.mkdir(parents=True, exist_ok=True)
        (repository_locale_dir / "django.po").write_text("", encoding="utf-8")

        component = self.build_fake_component(
            repository_dir, new_base="locale/django.pot"
        )
        addon = self.build_fake_addon(DjangoAddon, component)
        original_resolve_symlinks = component.repository.resolve_symlinks

        def resolve_symlinks(path: str) -> str:
            if os.fspath(path).startswith(
                os.fspath(Path(repository_dir) / "locale" / "cs")
            ):
                self.fail("Django validation should skip repository locale trees")
            return original_resolve_symlinks(path)

        component.repository.resolve_symlinks = resolve_symlinks

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(DjangoAddon, "get_gettext_format_args", return_value=[]),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            result = addon.execute_update(component, "", [])

        self.assertTrue(result, addon.alerts)
        self.assertEqual(
            mocked.call_args.kwargs["env"]["WEBLATE_EXTRACT_REPOSITORY_PATH"],
            repository_dir,
        )
        self.assertEqual(
            (Path(repository_dir) / "locale" / "django.pot").read_text(
                encoding="utf-8"
            ),
            'msgid ""\nmsgstr ""\n',
        )

    def test_django_execute_update_rejects_symlinked_locale_output_directory(
        self,
    ) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.symlink(outside_dir, Path(repository_dir) / "locale")

        component = self.build_fake_component(
            repository_dir, new_base="locale/django.pot"
        )
        addon = self.build_fake_addon(DjangoAddon, component)

        with patch.object(DjangoAddon, "run_process", return_value="") as mocked:
            result = addon.execute_update(component, "", [])

        self.assertFalse(result)
        mocked.assert_not_called()
        self.assertEqual(
            addon.alerts[-1]["error"],
            "Repository contains symlink outside repository",
        )

    def test_django_execute_update_skips_nested_ignored_directories(self) -> None:
        repository_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        source_dir = Path(repository_dir) / "src"
        (source_dir / "locale").mkdir(parents=True, exist_ok=True)
        (source_dir / "node_modules").mkdir(parents=True, exist_ok=True)

        component = self.build_fake_component(
            repository_dir, new_base="src/locale/django.pot"
        )
        addon = self.build_fake_addon(DjangoAddon, component)
        original_resolve_symlinks = component.repository.resolve_symlinks

        def resolve_symlinks(path: str) -> str:
            if os.fspath(path).startswith(os.fspath(source_dir / "node_modules")):
                self.fail("Django validation should skip ignored source directories")
            return original_resolve_symlinks(path)

        component.repository.resolve_symlinks = resolve_symlinks

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(DjangoAddon, "get_gettext_format_args", return_value=[]),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            result = addon.execute_update(component, "", [])

        self.assertTrue(result, addon.alerts)
        self.assertEqual(
            mocked.call_args.kwargs["env"]["WEBLATE_EXTRACT_REPOSITORY_PATH"],
            repository_dir,
        )
        self.assertEqual(
            (source_dir / "locale" / "django.pot").read_text(encoding="utf-8"),
            'msgid ""\nmsgstr ""\n',
        )

    def test_sphinx_form_rejects_source_symlink_outside_repository(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        repository_dir = tempfile.mkdtemp()
        outside_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_dir, True)
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.symlink(outside_dir, Path(repository_dir) / "docs")

        component = self.build_fake_component(
            repository_dir, new_base="docs/locales/docs.pot"
        )
        addon = self.build_fake_addon(SphinxAddon, component)
        form = SphinxExtractPotForm(
            None,
            addon,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
                "filter_mode": "none",
            },
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.non_field_errors(),
            ["Could not determine Sphinx source directory."],
        )


class IntegrationTest(TestAddonMixin, ViewTestCase):
    def create_component(self):
        return self.create_po_new_base(new_lang="add")

    def test_registry(self) -> None:
        GenerateMoAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        addon = self.component.addon_set.all()[0]
        self.assertIsInstance(addon.addon, GenerateMoAddon)

    def test_commit(self) -> None:
        GenerateMoAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        NoOpAddon.create(acting_user=get_test_actor(self), component=self.component)
        rev = self.component.repository.last_revision
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.get_translation().commit_pending("test", None)
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("po/cs.mo", commit)

    def test_add(self) -> None:
        UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        UpdateConfigureAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        NoOpAddon.create(acting_user=get_test_actor(self), component=self.component)
        rev = self.component.repository.last_revision
        self.component.add_new_language(Language.objects.get(code="sk"), None)
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("po/LINGUAS", commit)
        self.assertIn("configure", commit)

    def test_remove(self) -> None:
        UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        UpdateConfigureAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        NoOpAddon.create(acting_user=get_test_actor(self), component=self.component)
        translation = self.component.translation_set.get(language_code="cs")
        rev = self.component.repository.last_revision
        translation.remove(self.user)
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("po/LINGUAS", commit)
        self.assertIn("configure", commit)

    def test_update(self) -> None:
        rev = self.component.repository.last_revision
        MsgmergeAddon.create(acting_user=get_test_actor(self), component=self.component)
        NoOpAddon.create(acting_user=get_test_actor(self), component=self.component)
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        self.component.trigger_post_update(
            previous_head=self.component.repository.last_revision,
            skip_push=False,
            user=None,
        )
        self.assertEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("po/cs.po", commit)

    def test_update_passes_changed_files(self) -> None:
        changed_files = ["po/cs.po"]
        MsgmergeAddon.create(acting_user=get_test_actor(self), component=self.component)

        with (
            patch.object(
                self.component.repository,
                "get_changed_files",
                return_value=changed_files,
            ),
            patch.object(
                MsgmergeAddon, "post_update", autospec=True, return_value=None
            ) as post_update,
        ):
            self.component.trigger_post_update(
                previous_head=self.component.repository.last_revision,
                skip_push=False,
                user=None,
            )

        post_update.assert_called_once()
        self.assertEqual(post_update.call_args.kwargs["changed_files"], changed_files)

    def test_crash(self) -> None:
        self.assertEqual([], self.component.addons_cache.names)

        addon = CrashAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertEqual(["weblate.base.crash"], self.component.addons_cache.names)
        self.assertTrue(Addon.objects.filter(name=CrashAddon.name).exists())

        with self.assertRaises(CrashAddonError):
            addon.post_update(self.component, "head", False, [])

        # The crash should be handled here and addon uninstalled
        self.component.trigger_post_update(
            previous_head=self.component.repository.last_revision,
            skip_push=False,
            user=None,
        )

        self.assertEqual([], self.component.addons_cache.names)
        self.assertFalse(Addon.objects.filter(name=CrashAddon.name).exists())
        change = self.component.change_set.get(action=ActionEvents.ADDON_REMOVE)
        self.assertEqual(change.user, self.component.get_update_user(None))

    def test_scoped_addon_survives_component_handler_failure(self) -> None:
        for scope in ("project", "sitewide"):
            with self.subTest(scope=scope):
                addon = NoOpAddon.create(
                    acting_user=get_test_actor(self),
                    project=self.project if scope == "project" else None,
                    run=False,
                ).instance
                with (
                    patch.object(NoOpAddon, "post_update", side_effect=RuntimeError),
                    patch.object(NoOpAddon, "can_process", side_effect=(True, False)),
                ):
                    handle_addon_event(
                        AddonEvent.EVENT_POST_UPDATE,
                        "post_update",
                        args=(self.component, "head", False, []),
                        component=self.component,
                        addon_queryset=[addon],
                    )
                self.assertTrue(Addon.objects.filter(pk=addon.pk).exists())
                addon.delete()

    def test_process_error(self) -> None:
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        addon.execute_process(self.component, ["false"])
        self.assertEqual(len(addon.alerts), 1)


class GettextAddonTest(ReusableViewTestCase):
    def create_component(self):
        return self.create_po_new_base(new_lang="add")

    def test_msgmerge_refreshes_language_team_header(self) -> None:
        translation = self.get_translation()
        path = translation.get_filename()
        assert path is not None
        filename = Path(path)
        filename.chmod(0o755)
        with filename.open("rb") as handle:
            original = pofile(handle).parseheader()
        language_team = f"Czech <{get_site_url(translation.get_absolute_url())}>"
        self.assertNotEqual(original.get("Language-Team"), language_team)

        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.component.file_format_params["po_set_language_team"] = enabled
                addon.update_translations(self.component, "", [])
                with filename.open("rb") as handle:
                    headers = pofile(handle).parseheader()
                self.assertEqual(
                    headers.get("Language-Team"),
                    language_team if enabled else original.get("Language-Team"),
                )
                self.assertEqual(
                    headers["Last-Translator"], original["Last-Translator"]
                )
                self.assertEqual(
                    headers["PO-Revision-Date"], original["PO-Revision-Date"]
                )
                self.assertEqual(stat.S_IMODE(filename.stat().st_mode), 0o755)

    def test_alerts_include_addon_id(self) -> None:
        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self),
            project=self.component.project,
            run=False,
        )
        addon.alerts.append(
            {
                "command": "msgmerge",
                "output": "output",
                "error": "failure",
            }
        )

        addon.trigger_alerts(self.component)

        occurrence = self.component.alert_set.get(name="MsgmergeAddonError").details[
            "occurrences"
        ][0]
        self.assertEqual(occurrence["addon"], addon.name)
        self.assertEqual(occurrence["addon_id"], str(addon.instance.pk))

    def test_msgmerge_alert_uses_relative_template_path(self) -> None:
        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        self.component.new_base = "po/missing.pot"
        addon.update_translations(self.component, "", [])
        occurrence = self.component.alert_set.get(name="MsgmergeAddonError").details[
            "occurrences"
        ][0]
        self.assertEqual(occurrence["output"], "po/missing.pot")

    def test_msgmerge_failure_omits_command_and_output(self) -> None:
        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        with patch.object(
            self.component.file_format_cls,
            "update_bilingual",
            side_effect=UpdateError(
                "msgmerge /private/command-path", "/private/output-path"
            ),
        ):
            addon.update_translations(self.component, "", [])
        alert = self.component.alert_set.get(name="MsgmergeAddonError")
        self.assertNotIn("/private/", str(alert.details))
        change = Change.objects.get(alert=alert, action=ActionEvents.ALERT)
        for url in (
            self.component.get_absolute_url(),
            reverse("api:change-detail", kwargs={"pk": change.pk}),
        ):
            response = self.client.get(url)
            self.assertContains(response, "Could not update translation")
            self.assertNotContains(response, "/private/")

    def test_msgmerge_deadline_stops_after_first_timeout(self) -> None:
        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        with (
            patch("weblate.addons.gettext.monotonic", side_effect=[0, 0, 301]),
            patch.object(
                self.component.file_format_cls,
                "update_bilingual",
                side_effect=UpdateError("msgmerge", "timed out"),
            ) as update,
        ):
            result = addon.update_translations(self.component, "", [])

        update.assert_called_once()
        self.assertEqual(update.call_args.kwargs["timeout"], 300)
        self.assertEqual(result, AddonEventOutcome.error())

    def test_gettext_mo(self) -> None:
        translation = self.get_translation()
        self.assertTrue(GenerateMoAddon.can_install(component=translation.component))
        addon = GenerateMoAddon.create(
            acting_user=get_test_actor(self), component=translation.component
        )
        addon.pre_commit(translation, "", True)
        self.assertTrue(os.path.exists(translation.addon_commit_files[0]))

    def test_gettext_mo_rejects_broken_leaf_symlink(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        translation = self.get_translation()
        translation.addon_commit_files = []
        output = Path(self.component.full_path) / "po" / "broken.mo"
        outside_dir = tempfile.mkdtemp()
        outside_target = Path(outside_dir) / "broken.mo"
        self.addCleanup(shutil.rmtree, outside_dir, True)
        output.symlink_to(outside_target)
        addon = GenerateMoAddon.create(
            acting_user=get_test_actor(self),
            component=translation.component,
            run=False,
            configuration={"path": "po/broken.mo"},
        )

        handle_addon_event(
            AddonEvent.EVENT_PRE_COMMIT,
            "pre_commit",
            (translation, "", True),
            translation=translation,
            addon_queryset=[addon.instance],
        )

        self.assertEqual(translation.addon_commit_files, [])
        self.assertFalse(outside_target.exists())
        activity = AddonActivityLog.objects.get(addon=addon.instance)
        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(
            activity.details["reason"], AddonActivityLogReason.INVALID_OUTPUT
        )

    def test_update_linguas(self) -> None:
        translation = self.get_translation()
        self.assertTrue(UpdateLinguasAddon.can_install(component=translation.component))
        addon = UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=translation.component
        )
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("LINGUAS", commit)
        self.assertIn("\n+cs\n", commit)
        addon.post_add(translation)
        self.assertEqual(translation.addon_commit_files, [])

        other = self._create_component(
            "po", "po-duplicates/*.dpo", name="Other", project=self.project
        )
        self.assertTrue(UpdateLinguasAddon.can_install(component=other))
        UpdateLinguasAddon.create(acting_user=get_test_actor(self), component=other)
        commit = other.repository.show(other.repository.last_revision)
        self.assertIn("LINGUAS", commit)
        self.assertIn("\n+cs de it", commit)

    def test_update_linguas_uses_po_path_when_new_base_elsewhere(self) -> None:
        translation = self.get_translation()
        pot_path = Path(self.component.full_path) / "pot" / "hello.pot"
        pot_path.parent.mkdir()
        source_path = cast("str", self.component.get_new_base_filename())
        shutil.copy(source_path, pot_path)
        self.component.new_base = "pot/hello.pot"
        self.component.save(update_fields=["new_base"])

        self.assertTrue(UpdateLinguasAddon.can_install(component=self.component))
        addon = UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("po/LINGUAS", commit)
        self.assertIn("\n+cs\n", commit)

        addon.post_add(translation)
        self.assertEqual(translation.addon_commit_files, [])

    def test_update_linguas_rejects_symlink(self) -> None:
        translation = self.get_translation()
        addon = UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=translation.component
        )

        with tempfile.NamedTemporaryFile(
            delete=False, mode="w", encoding="utf-8"
        ) as handle:
            handle.write("outside repository\n")
        self.addCleanup(os.unlink, handle.name)

        linguas_path = os.path.join(self.component.full_path, "po", "LINGUAS")
        os.unlink(linguas_path)
        os.symlink(handle.name, linguas_path)

        self.assertFalse(
            UpdateLinguasAddon.can_install(component=translation.component)
        )

        addon.post_add(translation)
        self.assertEqual(translation.addon_commit_files, [])
        self.assertEqual(
            Path(handle.name).read_text(encoding="utf-8"), "outside repository\n"
        )

    def test_update_linguas_invalid_new_base_uses_po_path(self) -> None:
        translation = self.get_translation()
        addon = UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )

        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b"outside repository")
        self.addCleanup(os.unlink, handle.name)

        new_base_path = os.path.join(self.component.full_path, self.component.new_base)
        os.unlink(new_base_path)
        os.symlink(handle.name, new_base_path)

        linguas_path = os.path.join(self.component.full_path, "po", "LINGUAS")
        self.assertEqual(
            UpdateLinguasAddon.get_validated_linguas_path(self.component),
            linguas_path,
        )
        self.assertTrue(UpdateLinguasAddon.can_install(component=self.component))
        addon.post_add(translation)
        self.assertEqual(translation.addon_commit_files, [])

    def test_update_linguas_post_add_propagates_validation_error(self) -> None:
        translation = self.get_translation()
        addon = UpdateLinguasAddon.create(
            acting_user=get_test_actor(self), component=translation.component
        )

        with (
            patch.object(
                UpdateLinguasAddon,
                "update_linguas",
                side_effect=ValidationError("unexpected validation"),
            ),
            self.assertRaisesMessage(ValidationError, "unexpected validation"),
        ):
            addon.post_add(translation)

    def assert_linguas(self, source, expected_add, expected_remove) -> None:
        # Test no-op
        self.assertEqual(
            UpdateLinguasAddon.update_linguas(source, {"de", "it"}), (False, source)
        )
        # Test adding cs
        self.assertEqual(
            UpdateLinguasAddon.update_linguas(source, {"cs", "de", "it"}),
            (True, expected_add),
        )
        # Test adding cs and removing de
        self.assertEqual(
            UpdateLinguasAddon.update_linguas(source, {"cs", "it"}),
            (True, expected_remove),
        )

    def test_linguas_files_oneline(self) -> None:
        self.assert_linguas(["de it\n"], ["cs de it\n"], ["cs it\n"])

    def test_linguas_files_line(self) -> None:
        self.assert_linguas(
            ["de\n", "it\n"], ["de\n", "it\n", "cs\n"], ["it\n", "cs\n"]
        )

    def test_linguas_files_line_comment(self) -> None:
        self.assert_linguas(
            ["# Linguas list\n", "de\n", "it\n"],
            ["# Linguas list\n", "de\n", "it\n", "cs\n"],
            ["# Linguas list\n", "it\n", "cs\n"],
        )

    def test_linguas_files_inline_comment(self) -> None:
        self.assert_linguas(
            ["de # German\n", "it # Italian\n"],
            ["de # German\n", "it # Italian\n", "cs\n"],
            ["it # Italian\n", "cs\n"],
        )

    def test_linguas_many_removed_entries_keep_comments(self) -> None:
        lines = ["obsolete\n"] * 4096 + ["# keep\n"] * 4096

        changed, result = UpdateLinguasAddon.update_linguas(lines, {"de"})

        self.assertTrue(changed)
        self.assertIs(result, lines)
        self.assertEqual(lines, ["# keep\n"] * 4096 + ["de\n"])

    def test_update_configure(self) -> None:
        translation = self.get_translation()
        configure = Path(self.component.full_path) / "configure"
        configure.chmod(0o755)
        self.assertTrue(
            UpdateConfigureAddon.can_install(component=translation.component)
        )
        addon = UpdateConfigureAddon.create(
            acting_user=get_test_actor(self), component=translation.component
        )
        self.assertEqual(stat.S_IMODE(configure.stat().st_mode), 0o755)
        self.assertIn('ALL_LINGUAS="cs de it"', configure.read_text(encoding="utf-8"))
        addon.post_add(translation)
        self.assertEqual(translation.addon_commit_files, [])

    def test_update_configure_rejects_symlink(self) -> None:
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b'ALL_LINGUAS="cs"\n')
        self.addCleanup(os.unlink, handle.name)

        configure_path = os.path.join(self.component.full_path, "configure")
        os.unlink(configure_path)
        os.symlink(handle.name, configure_path)

        self.assertFalse(UpdateConfigureAddon.can_install(component=self.component))

    def test_update_configure_ignores_directory(self) -> None:
        configure_path = os.path.join(self.component.full_path, "configure")
        os.unlink(configure_path)
        os.mkdir(configure_path)

        self.assertEqual(
            list(UpdateConfigureAddon.get_configure_paths(self.component)), []
        )
        self.assertFalse(UpdateConfigureAddon.can_install(component=self.component))

    def test_update_configure_ignores_unreadable_file(self) -> None:
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertFalse(UpdateConfigureAddon.can_install(component=self.component))

    def test_update_configure_skips_unreadable_candidate_during_sync(self) -> None:
        configure = Path(self.component.full_path) / "configure"
        configure.write_bytes(b"\xff")
        configure_ac = configure.with_name("configure.ac")
        configure_ac.write_text('ALL_LINGUAS="old"\n', encoding="utf-8")
        self.assertTrue(UpdateConfigureAddon.can_install(component=self.component))
        addon = UpdateConfigureAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        paths = list(addon.get_configure_paths(self.component))
        with self.component.repository.lock:
            self.assertTrue(addon.sync_linguas(self.component, paths))
        self.assertEqual(paths, [str(configure_ac)])
        self.assertIn(
            'ALL_LINGUAS="cs de it"', configure_ac.read_text(encoding="utf-8")
        )

    def test_xgettext_form(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": "src/*.py\ntemplates/*.html\n",
                "potfiles_path": "",
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())
        self.assertEqual(
            form.cleaned_data["source_patterns"],
            ["src/*.py", "templates/*.html"],
        )
        self.assertEqual(form.cleaned_data["comment_mode"], "off")
        self.assertEqual(form.cleaned_data["comment_tag"], "")
        self.assertEqual(form.cleaned_data["checks"], [])
        self.assertEqual(form.cleaned_data["keyword"], [])
        self.assertEqual(form.cleaned_data["location_mode"], "file")

    def test_xgettext_form_accepts_blank_language(self) -> None:
        form = XgettextAddon.get_add_form(None, component=self.component)
        assert form is not None

        self.assertFalse(form.fields["language"].required)
        self.assertEqual(form.fields["language"].initial, "")

        for language in ("", "   "):
            with self.subTest(language=language):
                form = XgettextAddon.get_add_form(
                    None,
                    component=self.component,
                    data={
                        "interval": "weekly",
                        "normalize_header": True,
                        "update_po_files": True,
                        "input_mode": "patterns",
                        "language": language,
                        "source_patterns": "src/*.py\n",
                        "potfiles_path": "",
                    },
                )
                assert form is not None
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["language"], "")
                self.assertEqual(form.serialize_form()["language"], "")

    def test_xgettext_form_tagged_comments_require_tag(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": "src/*.py\n",
                "potfiles_path": "",
                "comment_mode": "tagged",
                "comment_tag": "",
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_xgettext_form_roundtrips_parameters(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": "src/*.py\n",
                "potfiles_path": "",
                "comment_mode": "tagged",
                "comment_tag": "TRANSLATORS",
                "checks": ["ellipsis-unicode", "bullet-unicode"],
                "keyword": "tr",
                "location_mode": "keep",
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["comment_mode"], "tagged")
        self.assertEqual(form.cleaned_data["comment_tag"], "TRANSLATORS")
        self.assertEqual(
            form.cleaned_data["checks"], ["ellipsis-unicode", "bullet-unicode"]
        )
        self.assertEqual(form.cleaned_data["keyword"], ["tr"])
        self.assertEqual(form.cleaned_data["location_mode"], "keep")

    def test_xgettext_form_keyword_exclusive(self) -> None:
        # keyword_exclusive=True with a keyword set is valid.
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Java",
                "source_patterns": "src/*.java\n",
                "potfiles_path": "",
                "keyword": "tr",
                "keyword_exclusive": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["keyword"], ["tr"])
        self.assertTrue(form.cleaned_data["keyword_exclusive"])

        # keyword_exclusive=True without a keyword is invalid.
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Java",
                "source_patterns": "src/*.java\n",
                "potfiles_path": "",
                "keyword": "",
                "keyword_exclusive": True,
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())
        self.assertIn("keyword_exclusive", form.errors)

    def test_xgettext_form_multiple_keywords(self) -> None:
        # Multiple newline-separated keywords are accepted.
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Java",
                "source_patterns": "src/*.java\n",
                "potfiles_path": "",
                "keyword": "tr\nN_\nC_:1c,2",
                "keyword_exclusive": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["keyword"], ["tr", "N_", "C_:1c,2"])

        # Serialized form round-trips the keyword list.
        self.assertEqual(form.serialize_form()["keyword"], ["tr", "N_", "C_:1c,2"])

    def test_xgettext_form_keyword_list_roundtrip(self) -> None:
        # A stored keyword list is rendered as newline-separated text.
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Java",
                "source_patterns": "src/*.java\n",
                "potfiles_path": "",
                "keyword": ["tr", "N_"],
                "keyword_exclusive": False,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["keyword"], ["tr", "N_"])
        self.assertEqual(form["keyword"].value(), "tr\nN_")

    def test_xgettext_form_rejects_non_string_keyword_entries(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Java",
                "source_patterns": "src/*.java\n",
                "potfiles_path": "",
                "keyword": ["tr", 1],
                "keyword_exclusive": False,
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["keyword"], ["Keyword entries have to be strings."]
        )

    def test_xgettext_form_potfiles(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
                "input_mode": "potfiles",
                "language": "Python",
                "source_patterns": "",
                "potfiles_path": "po/POTFILES.in",
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["source_patterns"], [])
        self.assertEqual(form.cleaned_data["potfiles_path"], "po/POTFILES.in")

    def test_xgettext_form_missing_files(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": "",
                "potfiles_path": "",
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_xgettext_form_missing_potfiles_path(self) -> None:
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "update_po_files": True,
                "input_mode": "potfiles",
                "language": "Python",
                "source_patterns": "",
                "potfiles_path": "",
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_xgettext_form_rejects_potfiles_directory(self) -> None:
        (Path(self.component.full_path) / "po").mkdir(parents=True, exist_ok=True)
        form = XgettextAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "update_po_files": True,
                "input_mode": "potfiles",
                "language": "Python",
                "source_patterns": "",
                "potfiles_path": "po",
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_extract_pot_settings_form_hides_install_msgmerge(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )

        form = addon.get_settings_form(None)

        assert form is not None
        self.assertIn("update_po_files", form.fields)
        self.assertTrue(form.fields["update_po_files"].widget.is_hidden)

    def test_extract_pot_settings_form_ignores_posted_install_msgmerge(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )

        form = addon.get_settings_form(
            None,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": "src/*.py",
                "potfiles_path": "",
            },
        )

        assert form is not None
        self.assertTrue(form.is_valid())
        self.assertNotIn("_install_msgmerge", form.serialize_form())

    def test_xgettext_settings_form_roundtrips_source_patterns(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": ["src/*.py", "templates/*.html"],
            },
        )

        form = addon.get_settings_form(None)

        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.serialize_form()["source_patterns"],
            ["src/*.py", "templates/*.html"],
        )

    def test_xgettext_settings_form_roundtrips_potfiles_path(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "input_mode": "potfiles",
                "language": "Python",
                "source_patterns": [],
                "potfiles_path": "po/POTFILES.in",
            },
        )

        form = addon.get_settings_form(None)

        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.serialize_form()["input_mode"], "potfiles")
        self.assertEqual(form.serialize_form()["potfiles_path"], "po/POTFILES.in")

    def test_xgettext_settings_form_roundtrips_parameters(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "comment_mode": "tagged",
                "comment_tag": "TRANSLATORS",
                "checks": ["ellipsis-unicode", "quote-unicode"],
                "keyword": "tr",
                "location_mode": "omit",
            },
        )

        form = addon.get_settings_form(None)

        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.serialize_form()["comment_mode"], "tagged")
        self.assertEqual(form.serialize_form()["comment_tag"], "TRANSLATORS")
        self.assertEqual(
            form.serialize_form()["checks"], ["ellipsis-unicode", "quote-unicode"]
        )
        self.assertEqual(form.serialize_form()["keyword"], ["tr"])
        self.assertEqual(form.serialize_form()["location_mode"], "omit")

    def test_django_form(self) -> None:
        self.component.new_base = "locale/django.pot"
        form = DjangoAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["location_mode"], "file")

    def test_django_form_po_template(self) -> None:
        self.component.filemask = "locale/*/LC_MESSAGES/django.po"
        self.component.new_base = "locale/en/LC_MESSAGES/django.po"
        self.component.language_regex = "^(?!en$).+$"
        form = DjangoAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())

    def test_django_form_po_template_not_excluded(self) -> None:
        self.component.filemask = "locale/*/LC_MESSAGES/django.po"
        self.component.new_base = "locale/en/LC_MESSAGES/django.po"
        form = DjangoAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_django_form_invalid_domain(self) -> None:
        self.component.new_base = "locale/website.pot"
        form = DjangoAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_django_form_project_scope(self) -> None:
        form = DjangoAddon.get_add_form(
            None,
            project=self.project,
            data={
                "interval": "weekly",
                "normalize_header": True,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())

    def test_django_can_install_is_component_specific(self) -> None:
        self.component.new_base = "locale/django.pot"
        self.assertTrue(DjangoAddon.can_install(component=self.component))

        self.component.filemask = "locale/*/LC_MESSAGES/django.po"
        self.component.new_base = "locale/en/LC_MESSAGES/django.po"
        self.component.language_regex = "^(?!en$).+$"
        self.assertTrue(DjangoAddon.can_install(component=self.component))

        self.component.language_regex = "^[^.]+$"
        self.assertFalse(DjangoAddon.can_install(component=self.component))

        self.component.new_base = "po/hello.pot"
        self.assertFalse(DjangoAddon.can_install(component=self.component))

    def test_sphinx_form_invalid_component(self) -> None:
        form = SphinxAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_sphinx_form_valid_component(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        (Path(self.component.full_path) / "docs").mkdir(parents=True, exist_ok=True)
        form = SphinxAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["location_mode"], "file")

    def test_sphinx_form_valid_root_component(self) -> None:
        self.component.new_base = "locales/docs.pot"
        form = SphinxAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())

    def test_sphinx_form_project_scope(self) -> None:
        form = SphinxAddon.get_add_form(
            None,
            project=self.project,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid())

    def test_sphinx_can_install_is_component_specific(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        docs_dir = Path(self.component.full_path) / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "conf.py").write_text("", encoding="utf-8")
        self.assertTrue(SphinxAddon.can_install(component=self.component))

        self.component.new_base = "weblate/locale/django.pot"
        self.assertFalse(SphinxAddon.can_install(component=self.component))

    def test_meson_form_valid_component(self) -> None:
        self.component.new_base = "po/messages.pot"
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/main.c\n", encoding="utf-8")
        form = MesonAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
                "preset": "glib",
            },
        )
        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)

    def test_meson_form_tagged_comments_require_tag(self) -> None:
        self.component.new_base = "po/messages.pot"
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/main.c\n", encoding="utf-8")
        form = MesonAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
                "preset": "glib",
                "comment_mode": "tagged",
                "comment_tag": "",
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_meson_can_install_is_component_specific(self) -> None:
        self.component.new_base = "po/messages.pot"
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES").write_text("src/main.c\n", encoding="utf-8")
        self.assertTrue(MesonAddon.can_install(component=self.component))

        (gettext_dir / "POTFILES").unlink()
        self.assertFalse(MesonAddon.can_install(component=self.component))

    def test_meson_can_install_requires_parent_meson_project(self) -> None:
        self.component.new_base = "po/messages.pot"
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES").write_text("src/main.c\n", encoding="utf-8")

        self.assertFalse(MesonAddon.can_install(component=self.component))

    def test_meson_can_install_allows_root_gettext_layout(self) -> None:
        self.component.new_base = "messages.pot"
        root = Path(self.component.full_path)
        (root / "meson.build").write_text("project('test', 'c')\n", encoding="utf-8")
        (root / "POTFILES").write_text("src/main.c\n", encoding="utf-8")

        self.assertTrue(MesonAddon.can_install(component=self.component))

    def test_sphinx_can_install_uses_runtime_venv_bin(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        docs_dir = Path(self.component.full_path) / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "conf.py").write_text("", encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="weblate-sphinx-venv-") as tempdir:
            venv_bin = Path(tempdir) / "bin"
            venv_bin.mkdir(parents=True, exist_ok=True)
            fake_python = venv_bin / "python"
            fake_python.write_text("", encoding="utf-8")
            fake_python.chmod(0o755)
            sphinx_build = venv_bin / "sphinx-build"
            sphinx_build.write_text("", encoding="utf-8")
            sphinx_build.chmod(0o755)

            with patch("weblate.utils.commands.sys.executable", os.fspath(fake_python)):
                self.assertTrue(SphinxAddon.can_install(component=self.component))

    def test_sphinx_can_install_uses_symlinked_runtime_venv_bin(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        docs_dir = Path(self.component.full_path) / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "conf.py").write_text("", encoding="utf-8")
        with tempfile.TemporaryDirectory(
            prefix="weblate-sphinx-symlinked-venv-"
        ) as tempdir:
            venv_bin = Path(tempdir) / "bin"
            venv_bin.mkdir(parents=True, exist_ok=True)
            fake_python_target = Path(tempdir) / "python3"
            fake_python_target.write_text("", encoding="utf-8")
            fake_python_target.chmod(0o755)
            fake_python = venv_bin / "python"
            fake_python.symlink_to(fake_python_target)
            sphinx_build = venv_bin / "sphinx-build"
            sphinx_build.write_text("", encoding="utf-8")
            sphinx_build.chmod(0o755)

            with patch("weblate.utils.commands.sys.executable", os.fspath(fake_python)):
                self.assertTrue(SphinxAddon.can_install(component=self.component))

    def test_sphinx_can_install_ignores_relative_runtime_executable(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        docs_dir = Path(self.component.full_path) / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "conf.py").write_text("", encoding="utf-8")

        with (
            patch("weblate.utils.commands.which", return_value=None),
            patch("weblate.utils.commands.sys.executable", "python"),
        ):
            self.assertFalse(SphinxAddon.can_install(component=self.component))

    def test_sphinx_form_missing_source_dir(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        form = SphinxAddon.get_add_form(
            None,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": False,
                "update_po_files": True,
            },
        )
        assert form is not None
        self.assertFalse(form.is_valid())

    def test_extract_pot_requires_component_new_base(self) -> None:
        self.component.new_base = ""
        self.component.save(update_fields=["new_base"])

        self.assertFalse(XgettextAddon.can_install(component=self.component))
        self.assertFalse(MesonAddon.can_install(component=self.component))
        self.assertFalse(DjangoAddon.can_install(component=self.component))
        self.assertFalse(SphinxAddon.can_install(component=self.component))

    def test_xgettext(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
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
        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        mocked.assert_called_once()
        command = mocked.call_args.args[1]
        self.assertEqual(command[:2], ["xgettext", "--output"])
        self.assertEqual(Path(command[2]).name, "hello.pot")
        self.assertNotEqual(
            Path(command[2]).parent, Path(self.component.full_path) / "po"
        )
        self.assertEqual(command[3:5], ["--language", "Python"])
        self.assertIn("--from-code=UTF-8", command)
        self.assertIn("src/messages.py", command)
        self.assertIn("--", command)
        self.assertIn(
            os.path.join(self.component.full_path, "po/hello.pot"),
            addon.extra_files,
        )

    def test_xgettext_without_language_omits_language_argument(self) -> None:
        for configuration in (
            {
                "interval": "weekly",
                "update_po_files": False,
                "language": "",
                "source_patterns": ["src/*.py"],
            },
            {
                "interval": "weekly",
                "update_po_files": False,
                "source_patterns": ["src/*.py"],
            },
        ):
            with self.subTest(configuration=configuration):
                source = Path(self.component.full_path) / "src" / "messages.py"
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(
                    'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
                )
                addon = XgettextAddon.create(
                    acting_user=get_test_actor(self),
                    component=self.component,
                    run=False,
                    configuration=configuration,
                )

                with (
                    patch.object(
                        XgettextAddon, "run_process", return_value=""
                    ) as mocked,
                    patch.object(
                        XgettextAddon, "validate_repository_tree", return_value=True
                    ),
                ):
                    addon.update_translations(self.component, "", [])

                mocked.assert_called_once()
                command = mocked.call_args.args[1]
                self.assertEqual(command[:2], ["xgettext", "--output"])
                self.assertEqual(Path(command[2]).name, "hello.pot")
                self.assertNotIn("--language", command)
                self.assertIn("--from-code=UTF-8", command)
                self.assertIn("src/messages.py", command)
                addon.instance.delete()

    def test_xgettext_uses_potfiles_manifest(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        manifest = Path(self.component.full_path) / "po" / "POTFILES.in"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("src/messages.py\n", encoding="utf-8")
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po/POTFILES.in",
                "language": "Python",
                "source_patterns": [],
            },
        )

        with patch.object(XgettextAddon, "run_process", return_value="") as mocked:
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("src/messages.py", command)
        self.assertIn("--", command)

    def test_xgettext_potfiles_skip_excludes_entries(self) -> None:
        source = Path(self.component.full_path) / "src"
        source.mkdir(parents=True, exist_ok=True)
        (source / "messages.py").write_text("", encoding="utf-8")
        (source / "skip.py").write_text("", encoding="utf-8")
        manifest = Path(self.component.full_path) / "po" / "POTFILES.in"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("src/messages.py\nsrc/skip.py\n", encoding="utf-8")
        (manifest.parent / "POTFILES.skip").write_text(
            "src/skip.py\n", encoding="utf-8"
        )
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po/POTFILES.in",
                "language": "Python",
                "source_patterns": [],
            },
        )

        self.assertEqual(
            addon.resolve_potfiles_entries(self.component), ["src/messages.py"]
        )

    def test_xgettext_rejects_oversized_manifest_entries(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po/POTFILES.in",
                "language": "Python",
                "source_patterns": [],
            },
        )
        manifest_dir = Path(self.component.full_path) / "po"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        manifest = manifest_dir / "POTFILES.in"
        manifest.write_text("src/messages.py\n", encoding="utf-8")
        skip_manifest = manifest_dir / "POTFILES.skip"

        for invalid_manifest in (manifest, skip_manifest):
            invalid_manifest.write_text("a/" * 2049 + "file.py\n", encoding="utf-8")
            with self.subTest(manifest=invalid_manifest.name):
                self.assertIsNone(
                    addon.resolve_manifest_entries(
                        self.component,
                        invalid_manifest,
                        require_exists=False,
                    )
                )
                self.assertEqual(
                    addon.alerts[-1]["error"], "POTFILES entry exceeds 4096 bytes"
                )
            invalid_manifest.write_text("", encoding="utf-8")

        manifest.write_bytes(b"#" + b"x" * (1024 * 1024))
        self.assertIsNone(
            addon.resolve_manifest_entries(
                self.component, manifest, require_exists=False
            )
        )
        self.assertEqual(addon.alerts[-1]["error"], "POTFILES manifest exceeds 1 MiB")

        manifest.write_text(
            "\u2003# comment\n\u2003src/messages.py\u2003\n", encoding="utf-8"
        )
        self.assertEqual(
            addon.resolve_manifest_entries(
                self.component, manifest, require_exists=False
            ),
            {"src/messages.py"},
        )

    def test_xgettext_rejects_potfiles_directory_at_runtime(self) -> None:
        manifest = Path(self.component.full_path) / "po"
        manifest.mkdir(parents=True, exist_ok=True)
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po",
                "language": "Python",
                "source_patterns": [],
            },
        )

        with patch.object(XgettextAddon, "run_process", return_value="") as mocked:
            result = addon.execute_update(self.component, "", [])

        self.assertFalse(result)
        mocked.assert_not_called()
        self.assertEqual(
            addon.alerts[-1]["error"],
            "POTFILES path has to point to a file",
        )

    def test_xgettext_invalid_potfiles_surfaces_alert_without_relevant_diff(
        self,
    ) -> None:
        manifest = Path(self.component.full_path) / "po"
        manifest.mkdir(parents=True, exist_ok=True)
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po",
                "language": "Python",
                "source_patterns": [],
            },
        )
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["README.md"],
        ):
            addon.update_translations(self.component, "old-revision", [])

        self.assertTrue(self.component.alert_set.filter(name=addon.alert).exists())

    def test_xgettext_uses_delimiter_before_filenames(self) -> None:
        source = Path(self.component.full_path) / "src" / "--help.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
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

        with patch.object(XgettextAddon, "run_process", return_value="") as mocked:
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--", command)
        self.assertLess(command.index("--"), command.index("src/--help.py"))

    def test_xgettext_runs_on_install(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
        ):
            XgettextAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                configuration={
                    "interval": "weekly",
                    "update_po_files": False,
                    "language": "Python",
                    "source_patterns": ["src/*.py"],
                },
            )

        mocked.assert_called_once()

    def test_xgettext_form_save_runs_on_install(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        form = XgettextAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "interval": "weekly",
                "normalize_header": "",
                "update_po_files": "",
                "language": "Python",
                "source_patterns": "src/*.py",
            },
        )

        assert form is not None
        self.assertTrue(form.is_valid(), form.errors)

        with patch.object(XgettextAddon, "run_process", return_value="") as mocked:
            form.save()

        mocked.assert_called_once()

    def test_xgettext_uses_file_format_gettext_flags(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        params = get_default_params_for_file_format(self.component.file_format)
        params.update({"po_no_location": True, "po_line_wrap": -1})
        self.component.file_format_params = params
        self.component.save(update_fields=["file_format_params"])
        addon = XgettextAddon.create(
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

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--no-location", command)
        self.assertIn("--no-wrap", command)

    def test_xgettext_can_keep_pot_locations_with_po_no_location(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        params = get_default_params_for_file_format(self.component.file_format)
        params.update({"po_no_location": True})
        self.component.file_format_params = params
        self.component.save(update_fields=["file_format_params"])
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "location_mode": "keep",
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertNotIn("--no-location", command)

    def test_xgettext_can_omit_pot_locations(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "location_mode": "omit",
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--no-location", command)

    def test_xgettext_uses_parametrized_arguments(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "comment_mode": "tagged",
                "comment_tag": "TRANSLATORS",
                "checks": ["ellipsis-unicode", "bullet-unicode"],
                "keyword": "tr",
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--from-code=UTF-8", command)
        self.assertIn("--add-comments=TRANSLATORS", command)
        self.assertIn("--check=ellipsis-unicode", command)
        self.assertIn("--check=bullet-unicode", command)
        self.assertIn("--keyword=tr", command)

    def test_xgettext_uses_multiple_keywords(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('tr("Hello")\nN_("World")\n', encoding="utf-8")
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "keyword": ["tr", "N_"],
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--keyword=tr", command)
        self.assertIn("--keyword=N_", command)
        self.assertEqual(
            [arg for arg in command if arg.startswith("--keyword=")],
            ["--keyword=tr", "--keyword=N_"],
        )
        # Multiple keywords with exclusivity disabled must not emit bare --keyword.
        self.assertNotIn("--keyword", command)

    def test_xgettext_uses_multiple_exclusive_keywords(self) -> None:
        source = Path(self.component.full_path) / "src" / "Main.java"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('tr("Hello")\nN_("World")\n', encoding="utf-8")
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Java",
                "source_patterns": ["src/*.java"],
                "keyword": ["tr", "N_"],
                "keyword_exclusive": True,
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        # Bare --keyword must appear once, before the named keywords.
        bare_idx = command.index("--keyword")
        named_indices = [command.index(f"--keyword={kw}") for kw in ("tr", "N_")]
        self.assertLess(bare_idx, min(named_indices))
        self.assertEqual(
            [arg for arg in command if arg.startswith("--keyword=")],
            ["--keyword=tr", "--keyword=N_"],
        )

    def test_xgettext_uses_exclusive_keywords(self) -> None:
        source = Path(self.component.full_path) / "src" / "Main.java"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('tr("Hello");\n', encoding="utf-8")
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Java",
                "source_patterns": ["src/*.java"],
                "keyword": "tr",
                "keyword_exclusive": True,
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        # Bare --keyword must appear to disable default keywords.
        self.assertIn("--keyword", command)
        bare_idx = command.index("--keyword")
        named_idx = command.index("--keyword=tr")
        self.assertLess(bare_idx, named_idx)
        # Only the custom keyword should be present; no default keywords.
        self.assertNotIn("--keyword=gettext", command)

    def test_xgettext_keyword_without_exclusive_emits_no_bare_keyword(self) -> None:
        """Keyword set but keyword_exclusive=False must not emit bare --keyword."""
        source = Path(self.component.full_path) / "src" / "Main.java"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('tr("Hello");\n', encoding="utf-8")
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Java",
                "source_patterns": ["src/*.java"],
                "keyword": "tr",
                "keyword_exclusive": False,
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        # Named keyword must be present.
        self.assertIn("--keyword=tr", command)
        # Bare --keyword must NOT be present when exclusivity is disabled.
        self.assertNotIn("--keyword", command)

    def test_xgettext_keyword_string_backward_compatibility(self) -> None:
        """Keyword stored as string (old format) should work after migration to list."""
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('tr("Hello")\n', encoding="utf-8")
        # Simulate old configuration where keyword was stored as a string
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "keyword": "tr",  # String format (old)
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--keyword=tr", command)

    def test_xgettext_multiple_keywords_string_backward_compatibility(self) -> None:
        """Multiple newline-separated keywords stored as string (old format) should work."""
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('tr("Hello")\nN_("World")\n', encoding="utf-8")
        # Simulate old configuration with newline-separated keywords
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
                "keyword": "tr\nN_",  # Newline-separated string format (old)
            },
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--keyword=tr", command)
        self.assertIn("--keyword=N_", command)
        self.assertEqual(
            [arg for arg in command if arg.startswith("--keyword=")],
            ["--keyword=tr", "--keyword=N_"],
        )

    def test_xgettext_no_keyword_emits_no_keyword_args(self) -> None:
        """When no keyword is set, no --keyword args at all should appear."""
        source = Path(self.component.full_path) / "src" / "main.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('_("Hello")\n', encoding="utf-8")
        addon = XgettextAddon.create(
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

        with (
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        # No --keyword args of any kind should appear.
        keyword_args = [
            a for a in command if a == "--keyword" or a.startswith("--keyword=")
        ]
        self.assertEqual(keyword_args, [])

    def test_meson_uses_glib_preset_and_potfiles(self) -> None:
        source = Path(self.component.full_path) / "src" / "main.c"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('_("Hello");\n', encoding="utf-8")
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        self.component.new_base = "po/messages.pot"
        self.component.save(update_fields=["new_base"])
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/main.c\n", encoding="utf-8")
        addon = MesonAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "preset": "glib",
            },
        )

        with patch.object(MesonAddon, "run_process", return_value="") as mocked:
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertEqual(command[:2], ["xgettext", "--output"])
        self.assertEqual(Path(command[2]).name, "messages.pot")
        self.assertNotIn("--language", command)
        self.assertIn("--keyword=g_dcgettext:2", command)
        self.assertIn("--keyword=g_dpgettext2:2c,3", command)
        self.assertIn("--flag=g_snprintf:3:c-format", command)
        self.assertIn("src/main.c", command)
        self.assertEqual(addon.get_effective_input_mode(self.component), "potfiles")
        self.assertEqual(
            addon.get_effective_potfiles_path(self.component), "po/POTFILES.in"
        )

    def test_meson_uses_shared_xgettext_parameters(self) -> None:
        source = Path(self.component.full_path) / "src" / "main.c"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('_("Hello");\n', encoding="utf-8")
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        self.component.new_base = "po/messages.pot"
        self.component.save(update_fields=["new_base"])
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/main.c\n", encoding="utf-8")
        addon = MesonAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "preset": "glib",
                "comment_mode": "tagged",
                "comment_tag": "TRANSLATORS",
                "checks": ["ellipsis-unicode"],
                "keyword": "custom_tr",
            },
        )

        with patch.object(MesonAddon, "run_process", return_value="") as mocked:
            addon.update_translations(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--from-code=UTF-8", command)
        self.assertIn("--add-comments", command)
        self.assertIn("--add-comments=TRANSLATORS", command)
        self.assertIn("--check=ellipsis-unicode", command)
        self.assertIn("--keyword=custom_tr", command)
        # Preset keywords must also still be present (non-exclusive mode).
        self.assertIn("--keyword=_", command)
        self.assertIn("--keyword=N_", command)
        # No bare --keyword should appear.
        self.assertNotIn("--keyword", command)

    def test_meson_prefers_potfiles_over_potfiles_in(self) -> None:
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        self.component.new_base = "po/messages.pot"
        self.component.save(update_fields=["new_base"])
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES").write_text("src/main.c\n", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/other.c\n", encoding="utf-8")
        addon = MesonAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "preset": "glib",
            },
        )

        self.assertEqual(
            addon.get_effective_potfiles_path(self.component), "po/POTFILES"
        )

    def test_meson_change_detection_tracks_manifest_transition(self) -> None:
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        source = Path(self.component.full_path) / "src" / "main.c"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("", encoding="utf-8")
        self.component.new_base = "po/messages.pot"
        self.component.save(update_fields=["new_base"])
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text("src/main.c\n", encoding="utf-8")
        addon = MesonAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "preset": "glib",
            },
        )
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["po/POTFILES"],
        ):
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

    def test_meson_potfiles_skip_excludes_entries(self) -> None:
        gettext_dir = Path(self.component.full_path) / "po"
        gettext_dir.mkdir(parents=True, exist_ok=True)
        source = Path(self.component.full_path) / "src"
        source.mkdir(parents=True, exist_ok=True)
        (source / "main.c").write_text("", encoding="utf-8")
        (source / "skip.c").write_text("", encoding="utf-8")
        self.component.new_base = "po/messages.pot"
        self.component.save(update_fields=["new_base"])
        (Path(self.component.full_path) / "meson.build").write_text(
            "project('test', 'c')\n", encoding="utf-8"
        )
        (gettext_dir / "meson.build").write_text("", encoding="utf-8")
        (gettext_dir / "POTFILES.in").write_text(
            "src/main.c\nsrc/skip.c\n", encoding="utf-8"
        )
        (gettext_dir / "POTFILES.skip").write_text("src/skip.c\n", encoding="utf-8")
        addon = MesonAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "preset": "glib",
            },
        )

        self.assertEqual(addon.resolve_potfiles_entries(self.component), ["src/main.c"])

    def test_xgettext_skip_without_relevant_change(self) -> None:
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with (
            patch.object(
                self.component.repository,
                "list_changed_files",
                return_value=["README.md"],
            ),
            patch.object(XgettextAddon, "run_process", return_value="") as mocked,
        ):
            outcome = addon.update_translations(self.component, "old-revision", [])

        mocked.assert_not_called()
        self.assertEqual(
            outcome,
            AddonEventOutcome.skipped(AddonActivityLogReason.NO_RELEVANT_CHANGES),
        )

    def test_xgettext_potfiles_change_detection_tracks_manifest(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po/POTFILES.in",
                "language": "Python",
                "source_patterns": [],
            },
        )
        manifest = Path(self.component.full_path) / "po" / "POTFILES.in"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("src/messages.py\n", encoding="utf-8")
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("", encoding="utf-8")
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["po/POTFILES.in"],
        ):
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

    def test_xgettext_potfiles_change_detection_tracks_manifest_entries(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po/POTFILES.in",
                "language": "Python",
                "source_patterns": [],
            },
        )
        manifest = Path(self.component.full_path) / "po" / "POTFILES.in"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("src/messages.py\n", encoding="utf-8")
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("", encoding="utf-8")
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["src/messages.py"],
        ):
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

    def test_xgettext_potfiles_change_detection_tracks_skip_manifest(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "potfiles",
                "potfiles_path": "po/POTFILES.in",
                "language": "Python",
                "source_patterns": [],
            },
        )
        manifest = Path(self.component.full_path) / "po" / "POTFILES.in"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("src/messages.py\n", encoding="utf-8")
        (manifest.parent / "POTFILES.skip").write_text("", encoding="utf-8")
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("", encoding="utf-8")
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["po/POTFILES.skip"],
        ):
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

    def test_xgettext_ignores_symlinked_source_directory(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/**/*.py"],
            },
        )

        with tempfile.TemporaryDirectory(prefix="weblate-xgettext-outside-") as tempdir:
            outside_dir = Path(tempdir)
            (outside_dir / "messages.py").write_text(
                'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
            )
            (Path(self.component.full_path) / "src").symlink_to(
                outside_dir, target_is_directory=True
            )

            with patch.object(XgettextAddon, "run_process", return_value="") as mocked:
                result = addon.execute_update(self.component, "", [])

        self.assertFalse(result)
        mocked.assert_not_called()
        self.assertEqual(
            addon.alerts[-1]["error"],
            "No source files matched configured patterns",
        )

    def test_xgettext_source_patterns_repeated_wildcards(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["*?" * 20 + "Z", "src/*.py"],
            },
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("", encoding="utf-8")
        (source.parent / ("a" * 50 + ".txt")).write_text("", encoding="utf-8")
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        # The checkout walk includes long file names, which used to take
        # exponential time to reject with repeated wildcards.
        self.assertEqual(addon.resolve_input_files(self.component), ["src/messages.py"])
        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["src/" + "a" * 50 + ".txt"],
        ):
            self.assertFalse(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

    def test_extract_pot_weekly_schedule(self) -> None:
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_run"] = (
            timezone.now().date().isoformat()
        )

        self.assertFalse(addon.is_schedule_due(self.component))
        self.assertEqual(
            addon.update_translations(self.component, "old-revision", []),
            AddonEventOutcome.skipped(AddonActivityLogReason.NOT_SCHEDULED),
        )

    def test_extract_pot_monthly_schedule(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "monthly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        addon.get_component_state(self.component)["last_run"] = (
            timezone.now().date() - timedelta(days=29)
        ).isoformat()

        self.assertFalse(addon.is_schedule_due(self.component))

        addon.get_component_state(self.component)["last_run"] = (
            timezone.now().date() - timedelta(days=30)
        ).isoformat()

        self.assertTrue(addon.is_schedule_due(self.component))

    def test_extract_pot_post_configure_bypasses_schedule(self) -> None:
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_run"] = (
            timezone.now().date().isoformat()
        )
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )
        addon.save_state()

        with patch.object(
            XgettextAddon, "execute_update", return_value=False
        ) as mocked:
            addon.post_configure_run_component(self.component)

        mocked.assert_called_once_with(self.component, "", [])

    def test_extract_pot_manual_bypasses_schedule(self) -> None:
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_run"] = (
            timezone.now().date().isoformat()
        )
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )
        addon.save_state()

        with patch.object(
            XgettextAddon, "execute_update", return_value=False
        ) as mocked:
            addon.manual_component(self.component)

        mocked.assert_called_once_with(self.component, "", [])
        self.assertNotIn("_force_run", addon.get_component_state(self.component))

    def test_extract_pot_manual_commits_pending_changes(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": True,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )

        with (
            patch.object(
                self.component, "commit_pending", return_value=False
            ) as mocked_commit,
            patch.object(XgettextAddon, "execute_update", return_value=False),
        ):
            addon.manual_component(self.component)

        mocked_commit.assert_called_once_with("add-on", None)

    def test_extract_pot_commit_parses_without_followup_parse(self) -> None:
        addon = XgettextAddon.create(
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
        addon.pending_successful_revisions[self.component.pk] = (
            self.component.repository.last_revision
        )

        with (
            patch.object(self.component.repository, "needs_commit", return_value=True),
            patch.object(self.component, "commit_files") as mocked_commit,
            patch.object(self.component, "create_translations") as mocked_parse,
        ):
            committed = addon.commit_and_push(
                self.component, files=["po/hello.pot"], skip_push=True
            )

        self.assertTrue(committed)
        mocked_commit.assert_called_once()
        mocked_parse.assert_called_once_with()

    def test_extract_pot_commit_uses_followup_parse(self) -> None:
        addon = XgettextAddon.create(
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
        addon.pending_successful_revisions[self.component.pk] = (
            self.component.repository.last_revision
        )

        with (
            patch.object(self.component.repository, "needs_commit", return_value=True),
            patch.object(self.component, "commit_files") as mocked_commit,
            patch.object(self.component, "create_translations") as mocked_parse,
        ):
            committed = addon.commit_and_push(
                self.component,
                files=["po/hello.pot"],
                skip_push=True,
                parse_after_update=True,
            )

        self.assertTrue(committed)
        mocked_commit.assert_called_once()
        mocked_parse.assert_not_called()

    def test_extract_pot_post_configure_parses_once_after_commit(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Thank you for using Weblate!")\n',
            encoding="utf-8",
        )
        addon = XgettextAddon.create(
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
        template = get_optional_path(self.component.get_new_base_filename())
        template_content = template.read_text(encoding="utf-8").replace(
            "Thank you for using Weblate.",
            "Thank you for using Weblate!",
        )

        def run_process(component: Component, command: list[str], **kwargs) -> str:
            template.write_text(template_content, encoding="utf-8")
            return ""

        with (
            patch.object(XgettextAddon, "run_process", side_effect=run_process),
            patch.object(self.component, "create_translations") as mocked_parse,
        ):
            addon.post_configure_run_component(self.component)

        mocked_parse.assert_called_once_with()

    def test_extract_pot_manual_parses_once_after_commit(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Thank you for using Weblate!")\n',
            encoding="utf-8",
        )
        addon = XgettextAddon.create(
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
        template = get_optional_path(self.component.get_new_base_filename())
        template_content = template.read_text(encoding="utf-8").replace(
            "Thank you for using Weblate.",
            "Thank you for using Weblate!",
        )

        def run_process(component: Component, command: list[str], **kwargs) -> str:
            template.write_text(template_content, encoding="utf-8")
            return ""

        with (
            patch.object(XgettextAddon, "run_process", side_effect=run_process),
            patch.object(self.component, "create_translations") as mocked_parse,
        ):
            addon.manual_component(self.component)

        mocked_parse.assert_called_once_with()

    def test_extract_pot_manual_does_not_parse_without_commit(self) -> None:
        addon = XgettextAddon.create(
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

        with (
            patch.object(XgettextAddon, "execute_update", return_value=False),
            patch.object(self.component, "create_translations") as mocked_parse,
        ):
            addon.manual_component(self.component)

        mocked_parse.assert_not_called()

    def test_xgettext_uses_last_successful_revision_for_change_detection(self) -> None:
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["src/messages.py"],
        ) as mocked:
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

        mocked.assert_called_once_with(
            self.component.repository.ref_to_remote.format("stored-revision")
        )

    def test_xgettext_falls_back_to_full_run_on_missing_last_revision(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "input_mode": "patterns",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            side_effect=RepositoryError(1, "bad revision"),
        ) as mocked:
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

        mocked.assert_called_once_with(
            self.component.repository.ref_to_remote.format("stored-revision")
        )

    def test_xgettext_change_detection_uses_same_glob_semantics(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/**/*.py"],
            },
        )
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["src/nested/messages.py"],
        ):
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

    def test_xgettext_change_detection_is_evaluated_once_per_refresh(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )

        with (
            patch.object(
                self.component.repository,
                "list_changed_files",
                return_value=["src/messages.py"],
            ) as mocked,
            patch.object(XgettextAddon, "run_process", return_value=""),
        ):
            addon.update_translations(self.component, "previous-head", [])

        mocked.assert_called_once_with(
            self.component.repository.ref_to_remote.format("stored-revision")
        )

    def test_xgettext_updates_last_revision_after_commit(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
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

        revision_before = self.component.repository.last_revision

        def run_process(component, command, env=None, cwd=None, extra_path=None) -> str:
            template = Path(command[command.index("--output") + 1])
            template.parent.mkdir(parents=True, exist_ok=True)
            template.write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
            return ""

        with patch.object(XgettextAddon, "run_process", side_effect=run_process):
            addon.post_update(
                self.component, revision_before, True, ["src/messages.py"]
            )

        revision_after = self.component.repository.last_revision
        self.assertNotEqual(revision_before, revision_after)
        self.assertEqual(
            addon.get_component_state(self.component)["last_revision"], revision_after
        )

    def test_xgettext_does_not_mark_success_before_failed_commit(self) -> None:
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        addon = XgettextAddon.create(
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
        revision_before = self.component.repository.last_revision

        def run_process(component, command, env=None, cwd=None, extra_path=None) -> str:
            template = Path(command[command.index("--output") + 1])
            template.parent.mkdir(parents=True, exist_ok=True)
            template.write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
            return ""

        with (
            patch.object(XgettextAddon, "run_process", side_effect=run_process),
            patch.object(
                self.component, "commit_files", side_effect=RuntimeError("push failed")
            ),
            self.assertRaisesRegex(RuntimeError, "push failed"),
        ):
            addon.post_update(
                self.component, revision_before, True, ["src/messages.py"]
            )

        self.assertNotIn(
            "last_revision",
            addon.get_component_state(self.component),
        )

    def test_xgettext_configuration_change_is_relevant(self) -> None:
        addon = XgettextAddon.create(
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
        addon.get_component_state(self.component)["last_revision"] = "stored-revision"
        addon.get_component_state(self.component)["configuration_signature"] = (
            addon.get_configuration_signature()
        )
        addon.instance.configuration["language"] = "C"

        with patch.object(
            self.component.repository,
            "list_changed_files",
            return_value=["README.md"],
        ) as mocked:
            self.assertTrue(
                addon.has_relevant_changes(self.component, "previous-head", [])
            )

        mocked.assert_not_called()

    def test_extract_pot_state_is_per_component_for_project_addon(self) -> None:
        project_component = self.create_po_new_base(
            project=self.component.project,
            name="Project scoped",
            slug="project-scoped",
        )
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            project=self.component.project,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        addon.get_component_state(self.component)["last_run"] = (
            timezone.now().date().isoformat()
        )

        self.assertFalse(addon.is_schedule_due(self.component))
        self.assertTrue(addon.is_schedule_due(project_component))

    def test_extract_pot_component_state_updates_merge_for_project_addon(self) -> None:
        project_component = self.create_po_new_base(
            project=self.component.project,
            name="Project scoped",
            slug="project-scoped-merge",
        )
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            project=self.component.project,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        addon_other = XgettextAddon(Addon.objects.get(pk=addon.instance.pk))

        addon.mark_successful_run(self.component, "revision-one")
        addon_other.mark_successful_run(project_component, "revision-two")

        addon.instance.refresh_from_db()
        self.assertEqual(
            addon.get_component_state(self.component)["last_revision"],
            "revision-one",
        )
        self.assertEqual(
            addon.get_component_state(project_component)["last_revision"],
            "revision-two",
        )

    def test_extract_pot_commit_not_blocked_by_alerts(self) -> None:
        addon = XgettextAddon.create(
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
        addon.alerts.append(
            {
                "addon": addon.name,
                "command": "xgettext",
                "output": "po/hello.pot",
                "error": "partial failure",
            }
        )

        with (
            patch.object(self.component.repository, "needs_commit", return_value=True),
            patch.object(self.component, "commit_files") as mocked_commit,
        ):
            committed = addon.commit_and_push(
                self.component, files=["po/hello.pot"], skip_push=True
            )

        self.assertTrue(committed)
        mocked_commit.assert_called_once()

    def test_extract_pot_normalize_header(
        self, expect_report_bugs_to: bool = True
    ) -> None:
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": True},
        )
        self.component.project.name = 'Test "Project"'
        self.component.name = r"Test\Component"
        self.component.report_source_bugs = "bugs@example.com"
        template = Path(self.component.full_path) / "po" / "hello.pot"
        template.write_text(
            """# FIRST AUTHOR <EMAIL@ADDRESS>, YEAR.\n# Copyright (C) YEAR THE PACKAGE'S COPYRIGHT HOLDER\n# This file is distributed under the same license as the PACKAGE package.\nmsgid ""\nmsgstr ""\n"Project-Id-Version: PACKAGE VERSION\\n"\n"Report-Msgid-Bugs-To: EMAIL@ADDRESS\\n"\n"SOME DESCRIPTIVE TITLE.\\n"\n""",
            encoding="utf-8",
        )

        addon.normalize_header(self.component, os.fspath(template))
        content = template.read_text(encoding="utf-8")
        self.assertIn(
            '"Project-Id-Version: Test \\"Project\\" / Test\\\\Component\\n"', content
        )
        if expect_report_bugs_to:
            self.assertIn('"Report-Msgid-Bugs-To: bugs@example.com\\n"', content)
        else:
            self.assertNotIn('"Report-Msgid-Bugs-To: bugs@example.com\\n"', content)

        self.assertIn(
            '"Translations for Test \\"Project\\" / Test\\\\Component.\\n"',
            content,
        )
        self.assertIn(
            '# Generated translation template for Test "Project" / Test\\Component.',
            content,
        )
        self.assertIn("# Generated by Weblate.", content)
        self.assertNotIn("FIRST AUTHOR", content)
        self.assertNotIn("YEAR THE PACKAGE'S COPYRIGHT HOLDER", content)

    def test_extract_pot_category_header(self) -> None:
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": True},
        )
        parent = None
        for index in range(3):
            parent = Category(
                name=f"Category {index}",
                slug=f"category-{index}",
                project=self.project,
                category=parent,
            )
        template = Path(self.component.full_path) / "po" / "hello.pot"
        self.component.category = parent
        self.assertEqual(
            addon.get_component_full_name(self.component),
            f"{self.project.name} / Category 0 / Category 1 / Category 2 / {self.component.name}",
        )
        addon.normalize_header(self.component, os.fspath(template))
        self.assertIn(
            f"# Generated translation template for {addon.get_component_full_name(self.component)}.",
            template.read_text(encoding="utf-8"),
        )

    def test_extract_pot_normalize_header_no_report_bugs_to(self) -> None:
        self.component.file_format_params["po_report_msgid_bugs_to"] = False
        self.component.save(update_fields=["file_format_params"])
        self.test_extract_pot_normalize_header(expect_report_bugs_to=False)

    def test_extract_pot_normalize_header_uses_component_url_for_bugs(self) -> None:
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": True},
        )
        self.component.report_source_bugs = ""
        template = Path(self.component.full_path) / "po" / "hello.pot"
        template.write_text(
            """# FIRST AUTHOR <EMAIL@ADDRESS>, YEAR.\n# Copyright (C) YEAR THE PACKAGE'S COPYRIGHT HOLDER\n# This file is distributed under the same license as the PACKAGE package.\nmsgid ""\nmsgstr ""\n"Project-Id-Version: PACKAGE VERSION\\n"\n"Report-Msgid-Bugs-To: EMAIL@ADDRESS\\n"\n""",
            encoding="utf-8",
        )

        addon.normalize_header(self.component, os.fspath(template))
        content = template.read_text(encoding="utf-8")

        self.assertIn(
            f'"Report-Msgid-Bugs-To: {get_site_url(self.component.get_absolute_url())}\\n"',
            content,
        )
        self.assertIn(
            f"# Generated translation template for {self.component.project.name} / {self.component.name}.",
            content,
        )
        self.assertIn("# Generated by Weblate.", content)
        self.assertNotIn("FIRST AUTHOR", content)
        self.assertNotIn("YEAR THE PACKAGE'S COPYRIGHT HOLDER", content)
        self.assertNotIn("This file is distributed under the same license", content)

    def test_extract_pot_normalize_header_is_idempotent(self) -> None:
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": True},
        )
        template = Path(self.component.full_path) / "po" / "hello.pot"
        template.write_text(
            """# FIRST AUTHOR <EMAIL@ADDRESS>, YEAR.\n# Copyright (C) YEAR THE PACKAGE'S COPYRIGHT HOLDER\n# This file is distributed under the same license as the PACKAGE package.\nmsgid ""\nmsgstr ""\n"Project-Id-Version: PACKAGE VERSION\\n"\n"Report-Msgid-Bugs-To: EMAIL@ADDRESS\\n"\n"SOME DESCRIPTIVE TITLE.\\n"\n""",
            encoding="utf-8",
        )

        addon.normalize_header(self.component, os.fspath(template))
        addon.normalize_header(self.component, os.fspath(template))
        content = template.read_text(encoding="utf-8")
        generated_comment = f"# Generated translation template for {self.component.project.name} / {self.component.name}."

        self.assertEqual(content.count(generated_comment), 1)
        self.assertEqual(content.count("# Generated by Weblate."), 1)
        self.assertNotIn("FIRST AUTHOR", content)
        self.assertNotIn("YEAR THE PACKAGE'S COPYRIGHT HOLDER", content)
        self.assertNotIn("This file is distributed under the same license", content)

    def test_extract_pot_normalize_header_removes_blank_copyright(self) -> None:
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": True},
        )
        template = Path(self.component.full_path) / "po" / "hello.pot"
        template.write_text(
            """# SOME DESCRIPTIVE TITLE.
# Copyright (C)
#
msgid ""
msgstr ""
"Project-Id-Version: PACKAGE VERSION\\n"
"Report-Msgid-Bugs-To: EMAIL@ADDRESS\\n"
""",
            encoding="utf-8",
        )

        addon.normalize_header(self.component, os.fspath(template))
        content = template.read_text(encoding="utf-8")
        generated_comment = f"# Generated translation template for {self.component.project.name} / {self.component.name}."

        self.assertEqual(content.count(generated_comment), 1)
        self.assertEqual(content.count("# Generated by Weblate."), 1)
        self.assertNotIn("# SOME DESCRIPTIVE TITLE.\n", content)
        self.assertNotIn("# Copyright (C)\n", content)
        self.assertNotIn("# Copyright (C) \n", content)

    def test_django_command(self) -> None:
        self.component.new_base = "locale/django.pot"
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertEqual(
            command[:3], [sys.executable, "-I", os.fspath(DJANGO_EXTRACT_RUNNER)]
        )
        self.assertIn("django", command)
        self.assertIn("--source-prefix", command)
        self.assertIn(".", command)
        self.assertNotIn("--keep-pot", command)
        self.assertNotIn("-a", command)
        self.assertIn("WEBLATE_EXTRACT_LOCALE_PATH", mocked.call_args.kwargs["env"])
        self.assertEqual(
            mocked.call_args.kwargs["cwd"], os.fspath(DJANGO_EXTRACT_RUNNER.parent)
        )
        self.assertEqual(
            mocked.call_args.kwargs["env"]["WEBLATE_EXTRACT_REPOSITORY_PATH"],
            self.component.full_path,
        )

    def test_django_command_po_template(self) -> None:
        self.component.filemask = "locale/*/LC_MESSAGES/django.po"
        self.component.new_base = "locale/en/LC_MESSAGES/django.po"
        self.component.language_regex = "^(?!en$).+$"
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        template = Path(self.component.full_path) / self.component.new_base
        self.assertTrue(template.exists())
        self.assertEqual(template.read_text(encoding="utf-8"), 'msgid ""\nmsgstr ""\n')
        command = mocked.call_args.args[1]
        self.assertIn("django", command)
        self.assertIn("WEBLATE_EXTRACT_LOCALE_PATH", mocked.call_args.kwargs["env"])

    def test_django_scopes_to_pot_parent_tree(self) -> None:
        self.component.new_base = "weblate/locale/django.pot"
        source_dir = Path(self.component.full_path) / "weblate"
        source_dir.mkdir(parents=True, exist_ok=True)
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertEqual(
            mocked.call_args.kwargs["env"]["WEBLATE_EXTRACT_REPOSITORY_PATH"],
            self.component.full_path,
        )
        self.assertIn("--source-prefix", command)
        self.assertIn("weblate", command)

    def test_django_conf_locale_scopes_to_repo_root(self) -> None:
        self.component.new_base = "conf/locale/django.pot"
        conf_dir = Path(self.component.full_path) / "conf"
        conf_dir.mkdir(parents=True, exist_ok=True)
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertEqual(
            mocked.call_args.kwargs["env"]["WEBLATE_EXTRACT_REPOSITORY_PATH"],
            self.component.full_path,
        )
        self.assertIn("--source-prefix", command)
        self.assertIn(".", command)

    def test_django_conf_locale_po_scopes_to_package_root(self) -> None:
        self.component.filemask = "django/conf/locale/*/LC_MESSAGES/django.po"
        self.component.new_base = "django/conf/locale/en/LC_MESSAGES/django.po"
        self.component.language_regex = "^(?!en$).+$"
        source_dir = Path(self.component.full_path) / "django"
        source_dir.mkdir(parents=True, exist_ok=True)
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertEqual(
            mocked.call_args.kwargs["env"]["WEBLATE_EXTRACT_REPOSITORY_PATH"],
            self.component.full_path,
        )
        prefix_index = command.index("--source-prefix")
        self.assertEqual(command[prefix_index + 1], "django")

    def test_django_uses_file_format_gettext_flags(self) -> None:
        self.component.new_base = "locale/django.pot"
        params = get_default_params_for_file_format(self.component.file_format)
        params.update({"po_no_location": True, "po_line_wrap": -1})
        self.component.file_format_params = params
        self.component.save(update_fields=["file_format_params"])
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--no-location", command)
        self.assertIn("--no-wrap", command)

    def test_django_can_keep_pot_locations_with_po_no_location(self) -> None:
        self.component.new_base = "locale/django.pot"
        params = get_default_params_for_file_format(self.component.file_format)
        params.update({"po_no_location": True})
        self.component.file_format_params = params
        self.component.save(update_fields=["file_format_params"])
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "location_mode": "keep",
            },
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertNotIn("--no-location", command)

    def test_django_can_omit_pot_locations(self) -> None:
        self.component.new_base = "locale/django.pot"
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "location_mode": "omit",
            },
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            locale_dir = Path(env["WEBLATE_EXTRACT_LOCALE_PATH"])
            locale_dir.mkdir(parents=True, exist_ok=True)
            (locale_dir / "django.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(
                DjangoAddon, "validate_django_repository_tree", return_value=True
            ),
            patch.object(DjangoAddon, "run_process", side_effect=run_process) as mocked,
        ):
            addon.execute_update(self.component, "", [])

        command = mocked.call_args.args[1]
        self.assertIn("--no-location", command)

    def test_sphinx_scopes_to_repo_root_locales(self) -> None:
        self.component.new_base = "locales/docs.pot"
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with (
            patch.object(SphinxAddon, "run_process", return_value="") as mocked,
            tempfile.TemporaryDirectory(prefix="weblate-sphinx-test-") as tempdir,
            patch("weblate.addons.gettext.tempfile.TemporaryDirectory") as mocked_tmp,
            patch.object(SphinxAddon, "validate_repository_tree", return_value=True),
        ):
            build_dir = Path(tempdir) / "build"
            (build_dir / "docs").mkdir(parents=True, exist_ok=True)
            (build_dir / "docs" / "docs.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            mocked_tmp.return_value.__enter__.return_value = tempdir
            mocked_tmp.return_value.__exit__.return_value = False
            addon.execute_update(self.component, "", [])

        self.assertEqual(mocked.call_args.args[1][-2], ".")
        self.assertEqual(mocked.call_args.kwargs["cwd"], self.component.full_path)

    def prepare_django_extraction_fixture(self) -> tuple[Path, Path, Path, Path, Path]:
        self.component.new_base = "extract-app/locale/django.pot"
        source_dir = Path(self.component.full_path) / "extract-app"
        module_one = source_dir / "module_one"
        module_two = source_dir / "module_two"
        top_level_locale = source_dir / "locale"
        module_one.mkdir(parents=True, exist_ok=True)
        (module_two / "templates" / "module_two").mkdir(parents=True, exist_ok=True)
        top_level_locale.mkdir(parents=True, exist_ok=True)

        (module_one / "views.py").write_text(
            "from django.utils.translation import gettext as _\n"
            '_("Module one string")\n',
            encoding="utf-8",
        )
        (module_two / "templates" / "module_two" / "page.html").write_text(
            '{% load i18n %}{% translate "Module two template" %}\n',
            encoding="utf-8",
        )

        module_one_po = module_one / "locale" / "cs" / "LC_MESSAGES" / "django.po"
        module_one_po.parent.mkdir(parents=True, exist_ok=True)
        module_one_po.write_text("module one sentinel\n", encoding="utf-8")

        module_two_po = module_two / "locale" / "de" / "LC_MESSAGES" / "django.po"
        module_two_po.parent.mkdir(parents=True, exist_ok=True)
        module_two_po.write_text("module two sentinel\n", encoding="utf-8")

        top_level_po = top_level_locale / "fr" / "LC_MESSAGES" / "django.po"
        top_level_po.parent.mkdir(parents=True, exist_ok=True)
        top_level_po.write_text("top level sentinel\n", encoding="utf-8")
        top_level_en_po = top_level_locale / "en" / "LC_MESSAGES" / "django.po"
        top_level_en_po.parent.mkdir(parents=True, exist_ok=True)
        top_level_en_po.write_text(
            'msgid ""\nmsgstr ""\n"Language: en\\n"\n\nmsgid "Old string"\nmsgstr ""\n',
            encoding="utf-8",
        )
        preexisting_top_level_pot = top_level_locale / "django.pot"
        preexisting_top_level_pot.write_text("stale pot\n", encoding="utf-8")
        return (
            source_dir,
            module_one_po,
            module_two_po,
            top_level_po,
            top_level_en_po,
        )

    def test_stock_django_uses_repository_locale_dir(self) -> None:
        source_dir, module_one_po, module_two_po, _top_level_po, top_level_en_po = (
            self.prepare_django_extraction_fixture()
        )

        with tempfile.TemporaryDirectory(prefix="weblate-django-stock-") as tempdir:
            original_cwd = os.getcwd()
            with (
                override_settings(
                    LOCALE_PATHS=[os.path.join(tempdir, "locale")],
                    LOCALE_FILTER_FILES=False,
                ),
                contextlib.ExitStack() as stack,
            ):
                stack.callback(os.chdir, original_cwd)
                os.chdir(source_dir)
                DjangoMakemessagesCommand().handle(
                    locale=["en"],
                    exclude=[],
                    domain="django",
                    verbosity=0,
                    all=False,
                    extensions=None,
                    symlinks=False,
                    ignore_patterns=[],
                    use_default_ignore_patterns=True,
                    no_wrap=False,
                    no_location=False,
                    add_location=None,
                    no_obsolete=False,
                    keep_pot=True,
                )

        module_one_en_po = module_one_po.parents[2] / "en" / "LC_MESSAGES" / "django.po"
        module_two_en_po = module_two_po.parents[2] / "en" / "LC_MESSAGES" / "django.po"
        self.assertEqual(
            top_level_en_po.read_text(encoding="utf-8"),
            'msgid ""\nmsgstr ""\n"Language: en\\n"\n\nmsgid "Old string"\nmsgstr ""\n',
        )
        self.assertTrue(module_one_en_po.exists())
        self.assertTrue(module_two_en_po.exists())
        self.assertIn(
            'msgid "Module one string"', module_one_en_po.read_text(encoding="utf-8")
        )
        self.assertIn(
            'msgid "Module two template"',
            module_two_en_po.read_text(encoding="utf-8"),
        )

    def test_django_excludes_exact_source_directory(self) -> None:
        source_dir, *_ = self.prepare_django_extraction_fixture()
        component_root = Path(self.component.full_path)
        included = source_dir / "nested" / "module_one"
        included.mkdir(parents=True)
        (included / "views.py").write_text(
            'gettext("Nested module with the same name")\n', encoding="utf-8"
        )
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "excluded_source_directories": "extract-app/module_one",
            },
        )

        self.assertTrue(addon.execute_update(self.component, "", []))
        content = (component_root / self.component.new_base).read_text(encoding="utf-8")
        self.assertIn('msgid "Nested module with the same name"', content)
        self.assertIn("extract-app/nested/module_one/views.py", content)
        self.assertNotIn(str(component_root), content)
        self.assertNotIn('msgid "Module one string"', content)
        self.assertIn('msgid "Module two template"', content)

        self.component.new_base = "extract-app/module_one/locale/django.pot"
        addon.instance.configuration.pop("excluded_source_directories")
        self.assertTrue(addon.execute_update(self.component, "", []))
        content = (component_root / self.component.new_base).read_text(encoding="utf-8")
        self.assertIn('msgid "Module one string"', content)
        self.assertNotIn('msgid "Module two template"', content)

    def test_django_excludes_source_root_and_its_descendants(self) -> None:
        source_dir, *_ = self.prepare_django_extraction_fixture()
        self.component.new_base = "extract-app/module_one/locale/django.pot"
        template = source_dir / "module_one" / "locale" / "django.pot"
        template.write_text("existing POT\n", encoding="utf-8")
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        for exclusion in ("extract-app/module_one", "extract-app"):
            with self.subTest(exclusion=exclusion):
                addon.instance.configuration["excluded_source_directories"] = exclusion
                self.assertFalse(addon.execute_update(self.component, "", []))
                self.assertEqual(template.read_text(encoding="utf-8"), "existing POT\n")

    def test_django_ignores_repository_locale_dirs_during_extraction(self) -> None:
        (
            _source_dir,
            module_one_po,
            module_two_po,
            top_level_po,
            top_level_en_po,
        ) = self.prepare_django_extraction_fixture()

        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with patch.object(
            DjangoAddon, "validate_django_repository_tree", return_value=True
        ):
            result = addon.execute_update(self.component, "", [])

        self.assertTrue(result)
        generated = (
            Path(self.component.full_path) / "extract-app" / "locale" / "django.pot"
        )
        content = generated.read_text(encoding="utf-8")
        self.assertIn('msgid "Module one string"', content)
        self.assertIn('msgid "Module two template"', content)
        self.assertNotEqual(content, "stale pot\n")
        self.assertEqual(
            top_level_po.read_text(encoding="utf-8"), "top level sentinel\n"
        )
        self.assertEqual(
            top_level_en_po.read_text(encoding="utf-8"),
            'msgid ""\nmsgstr ""\n"Language: en\\n"\n\nmsgid "Old string"\nmsgstr ""\n',
        )
        self.assertEqual(
            module_one_po.read_text(encoding="utf-8"), "module one sentinel\n"
        )
        self.assertEqual(
            module_two_po.read_text(encoding="utf-8"), "module two sentinel\n"
        )
        self.assertFalse((module_one_po.parent / "django.pot").exists())
        self.assertFalse((module_two_po.parent / "django.pot").exists())

    def test_django_does_not_import_repository_modules(self) -> None:
        self.prepare_django_extraction_fixture()
        repository = Path(self.component.full_path)
        marker = repository / "repository-module-imported"
        # Shadows a top-level module imported by the extraction runner
        (repository / "translation_finder.py").write_text(
            f"from pathlib import Path\n\nPath({os.fspath(marker)!r}).touch()\n",
            encoding="utf-8",
        )

        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with patch.object(
            DjangoAddon, "validate_django_repository_tree", return_value=True
        ):
            result = addon.execute_update(self.component, "", [])

        self.assertFalse(marker.exists())
        self.assertTrue(result)
        generated = repository / "extract-app" / "locale" / "django.pot"
        self.assertIn(
            'msgid "Module one string"', generated.read_text(encoding="utf-8")
        )

    def test_sphinx_command(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "index.rst").write_text("Heading\n=======\n", encoding="utf-8")
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            build_dir = Path(command[-1])
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "docs.pot").write_text(
                'msgid ""\nmsgstr ""\n', encoding="utf-8"
            )
            return ""

        with (
            patch.object(SphinxAddon, "validate_repository_tree", return_value=True),
            patch.object(SphinxAddon, "run_process", side_effect=run_process) as mocked,
        ):
            result = addon.execute_update(self.component, "", [])

        self.assertTrue(result)
        command = mocked.call_args.args[1]
        self.assertEqual(command[0], "sphinx-build")
        self.assertIn("-E", command)
        self.assertIn("-d", command)
        self.assertIn("-c", command)
        self.assertIn(".", command)
        self.assertEqual(mocked.call_args.kwargs["cwd"], os.fspath(source_dir))
        self.assertEqual(
            command[command.index("-c") + 1],
            os.fspath(
                Path(__file__).resolve().parent.parent
                / "addons"
                / "extractors"
                / "sphinx"
            ),
        )
        doctree_dir = Path(command[command.index("-d") + 1])
        self.assertEqual(doctree_dir.name, "doctrees")
        self.assertNotIn("env", mocked.call_args.kwargs)
        self.assertIn(
            os.path.join(self.component.full_path, "docs/locales/docs.pot"),
            addon.extra_files,
        )

    def test_sphinx_template_respects_po_line_wrap(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        build_dir = Path(self.component.full_path) / "build"
        source_dir.mkdir(parents=True, exist_ok=True)
        build_dir.mkdir(parents=True, exist_ok=True)
        template = source_dir / "locales" / "docs.pot"
        template.parent.mkdir(parents=True, exist_ok=True)
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )
        source = (
            "A long description with many words that clearly exceeds seventy seven "
            "characters and should wrap.\nAnother sentence."
        )
        long_line = source.splitlines()[0]
        escaped_source = source.replace("\n", "\\n")
        for width, expected in (
            (
                77,
                '"A long description with many words that clearly exceeds seventy seven "\n',
            ),
            (65535, f'"{long_line}\\n"\n"Another sentence."'),
            (-1, f'msgid "{escaped_source}"'),
        ):
            with self.subTest(width=width):
                params: FileFormatParams = (
                    {} if width == 77 else {"po_line_wrap": width}
                )
                self.component.file_format_params = params
                template.write_text(
                    f"#: {source_dir / 'index.rst'}:1\n"
                    f'msgid "{escaped_source}"\n'
                    'msgstr ""\n',
                    encoding="utf-8",
                )

                addon.postprocess_sphinx_template(
                    self.component, template, source_dir, build_dir
                )

                content = template.read_text(encoding="utf-8")
                self.assertIn(expected, content)
                self.assertIn("#: index.rst:1", content)
                parsed = self.component.file_format_cls(
                    template, file_format_params=params
                )
                self.assertEqual(parsed.content_units[0].source, source)

    def test_sphinx_can_keep_pot_locations_with_po_no_location(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        params = get_default_params_for_file_format(self.component.file_format)
        params.update({"po_no_location": True})
        self.component.file_format_params = params
        self.component.save(update_fields=["file_format_params"])
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "location_mode": "keep",
            },
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            build_dir = Path(command[-1])
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "docs.pot").write_text(
                f'#: {source_dir / "index.rst"}:1\nmsgid "Hello"\nmsgstr ""\n',
                encoding="utf-8",
            )
            return ""

        with (
            patch.object(SphinxAddon, "validate_repository_tree", return_value=True),
            patch.object(SphinxAddon, "run_process", side_effect=run_process),
        ):
            addon.execute_update(self.component, "", [])

        template = Path(self.component.full_path) / self.component.new_base
        self.assertIn("#: index.rst:1", template.read_text(encoding="utf-8"))

    def test_sphinx_uses_file_format_no_location_by_default(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        params = get_default_params_for_file_format(self.component.file_format)
        params.update({"po_no_location": True})
        self.component.file_format_params = params
        self.component.save(update_fields=["file_format_params"])
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            build_dir = Path(command[-1])
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "docs.pot").write_text(
                f'#: {source_dir / "index.rst"}:1\nmsgid "Hello"\nmsgstr ""\n',
                encoding="utf-8",
            )
            return ""

        with (
            patch.object(SphinxAddon, "validate_repository_tree", return_value=True),
            patch.object(SphinxAddon, "run_process", side_effect=run_process),
        ):
            addon.execute_update(self.component, "", [])

        template = Path(self.component.full_path) / self.component.new_base
        self.assertNotIn("#: index.rst:1", template.read_text(encoding="utf-8"))

    def test_sphinx_can_omit_pot_locations(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "location_mode": "omit",
            },
        )

        def run_process(component, command, env=None, cwd=None) -> str:
            build_dir = Path(command[-1])
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "docs.pot").write_text(
                f'#: {source_dir / "index.rst"}:1\nmsgid "Hello"\nmsgstr ""\n',
                encoding="utf-8",
            )
            return ""

        with (
            patch.object(SphinxAddon, "validate_repository_tree", return_value=True),
            patch.object(SphinxAddon, "run_process", side_effect=run_process),
        ):
            addon.execute_update(self.component, "", [])

        template = Path(self.component.full_path) / self.component.new_base
        self.assertNotIn("#: index.rst:1", template.read_text(encoding="utf-8"))

    def test_sphinx_refuses_out_of_tree_symlink(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.parent.mkdir(parents=True, exist_ok=True)
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with tempfile.TemporaryDirectory(prefix="weblate-sphinx-outside-") as tempdir:
            outside_dir = Path(tempdir)
            (outside_dir / "index.rst").write_text(
                "Heading\n=======\n", encoding="utf-8"
            )
            source_dir.symlink_to(outside_dir, target_is_directory=True)

            with patch.object(SphinxAddon, "run_process", return_value="") as mocked:
                result = addon.execute_update(self.component, "", [])

        self.assertFalse(result)
        mocked.assert_not_called()
        self.assertEqual(
            addon.alerts[-1]["error"],
            "Repository contains symlink outside repository",
        )

    def test_sphinx_disables_docutils_file_insertion(self) -> None:
        if find_command("sphinx-build") is None:
            self.skipTest("sphinx-build is not installed")

        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile(
            prefix="weblate-sphinx-include-",
            suffix=".txt",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as included:
            included.write("TOP SECRET INCLUDED CONTENT\n")
            include_path = included.name

        self.addCleanup(
            lambda: os.path.exists(include_path) and os.unlink(include_path)
        )

        (source_dir / "index.rst").write_text(
            f"Heading\n=======\n\n.. include:: {include_path}\n",
            encoding="utf-8",
        )

        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with patch.object(SphinxAddon, "validate_repository_tree", return_value=True):
            result = addon.execute_update(self.component, "", [])

        generated = Path(self.component.full_path) / "docs" / "locales" / "docs.pot"
        if result:
            self.assertTrue(generated.exists())
            self.assertNotIn(
                "TOP SECRET INCLUDED CONTENT",
                generated.read_text(encoding="utf-8"),
            )
        else:
            self.assertTrue(addon.alerts)
            self.assertNotIn(
                "TOP SECRET INCLUDED CONTENT",
                addon.alerts[-1].get("output", ""),
            )

    def test_sphinx_does_not_import_include_parser(self) -> None:
        if find_command("sphinx-build") is None:
            self.skipTest("sphinx-build is not installed")

        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)
        marker = source_dir / "imported.txt"
        (source_dir / "repository_parser.py").write_text(
            "from pathlib import Path\n\n"
            "from docutils.parsers.rst import Parser\n\n"
            'Path(__file__).with_name("imported.txt").touch()\n',
            encoding="utf-8",
        )
        # Importing Weblate adds the working directory to the Python path
        (source_dir / "index.rst").write_text(
            "Heading\n=======\n\n"
            ".. include:: missing.rst\n   :parser: weblate.missing\n\n"
            ".. include:: missing.rst\n   :parser: repository_parser\n",
            encoding="utf-8",
        )

        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with patch.object(SphinxAddon, "validate_repository_tree", return_value=True):
            result = addon.execute_update(self.component, "", [])

        self.assertTrue(result, addon.alerts)
        self.assertFalse(marker.exists())

    def test_sphinx_emits_relative_source_references(self) -> None:
        if find_command("sphinx-build") is None:
            self.skipTest("sphinx-build is not installed")

        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        admin_dir = source_dir / "admin"
        admin_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "conf.py").write_text(
            'project = "Documentation"\n', encoding="utf-8"
        )
        (source_dir / "index.rst").write_text(
            ".. toctree::\n   :maxdepth: 1\n\n   admin/access\n",
            encoding="utf-8",
        )
        (admin_dir / "access.rst").write_text(
            "Access\n======\n\nWelcome to the admin docs.\n",
            encoding="utf-8",
        )

        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with patch.object(SphinxAddon, "validate_repository_tree", return_value=True):
            result = addon.execute_update(self.component, "", [])

        self.assertTrue(result, addon.alerts)
        generated = Path(self.component.full_path) / "docs" / "locales" / "docs.pot"
        content = generated.read_text(encoding="utf-8")
        self.assertIn("#: admin/access.rst:", content)
        self.assertNotIn(self.component.full_path, content)

    def test_sphinx_postprocess_uses_build_temp_dir_on_cross_device_repo_temp(
        self,
    ) -> None:
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )
        source_dir = Path(self.component.full_path) / "docs"
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "index.rst").write_text(
            "Index\n=====\n\nHello\n", encoding="utf-8"
        )

        with tempfile.TemporaryDirectory(
            prefix="weblate-sphinx-postprocess-"
        ) as tempdir:
            build_dir = Path(tempdir) / "build"
            build_dir.mkdir()
            template = build_dir / "docs.pot"
            template.write_text(
                "\n".join(
                    (
                        'msgid ""',
                        'msgstr ""',
                        '"Content-Type: text/plain; charset=UTF-8\\n"',
                        "",
                        f"#: {source_dir / 'index.rst'}:1",
                        'msgid "Hello"',
                        'msgstr ""',
                        "",
                    )
                ),
                encoding="utf-8",
            )

            repo_temp_dir = self.component.repository.get_repo_temp_dir()
            self.assertIsNotNone(repo_temp_dir)
            if repo_temp_dir is None:
                self.fail("Repository temp dir should be configured for this test")
            build_root = build_dir.resolve()
            repo_temp_root = repo_temp_dir.resolve()
            temp_dirs: list[Path] = []
            original_named_temporary_file = tempfile.NamedTemporaryFile

            def fake_get_path_device_id(path: Path) -> int | None:
                resolved = path.resolve(strict=False)
                if resolved == build_root:
                    return 1
                if resolved == repo_temp_root:
                    return 2
                return 1

            def capture_named_temporary_file(*args, **kwargs):
                temp_dir = kwargs.get("dir")
                if temp_dir is None and len(args) > 6:
                    temp_dir = args[6]
                self.assertIsNotNone(temp_dir)
                if temp_dir is None:
                    self.fail("NamedTemporaryFile should be called with a temp dir")
                temp_dirs.append(Path(temp_dir).resolve(strict=False))
                return original_named_temporary_file(*args, **kwargs)

            with (
                patch(
                    "weblate.utils.files._get_path_device_id",
                    side_effect=fake_get_path_device_id,
                ),
                patch(
                    "weblate.formats.base.tempfile.NamedTemporaryFile",
                    side_effect=capture_named_temporary_file,
                ),
            ):
                addon.postprocess_sphinx_template(
                    self.component, template, source_dir, build_dir
                )
                content = template.read_text(encoding="utf-8")

        self.assertEqual(temp_dirs, [build_dir.resolve(strict=False)])
        self.assertIn("#: index.rst:1", content)

    def test_sphinx_weblate_docs_filter(self) -> None:
        if find_command("sphinx-build") is None:
            self.skipTest("sphinx-build is not installed")

        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        admin_dir = source_dir / "admin"
        admin_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "conf.py").write_text(
            'project = "Documentation"\n', encoding="utf-8"
        )
        (source_dir / "index.rst").write_text(
            ".. toctree::\n   :maxdepth: 1\n\n   admin/access\n   admin/management\n",
            encoding="utf-8",
        )
        (admin_dir / "access.rst").write_text(
            "Access\n======\n\nDjango\n\nWelcome to the admin docs.\n",
            encoding="utf-8",
        )
        (admin_dir / "management.rst").write_text(
            "Management\n==========\n\nfoo_bar\n",
            encoding="utf-8",
        )

        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "filter_mode": "weblate_docs",
            },
        )

        with patch.object(SphinxAddon, "validate_repository_tree", return_value=True):
            result = addon.execute_update(self.component, "", [])

        self.assertTrue(result, addon.alerts)
        generated = Path(self.component.full_path) / "docs" / "locales" / "docs.pot"
        content = generated.read_text(encoding="utf-8")
        self.assertIn("Welcome to the admin docs.", content)
        self.assertNotIn('\nmsgid "Django"\n', content)
        self.assertNotIn('\nmsgid "foo_bar"\n', content)

    def test_sphinx_weblate_docs_filter_runs_before_omitting_locations(self) -> None:
        self.component.new_base = "docs/locales/docs.pot"
        source_dir = Path(self.component.full_path) / "docs"
        build_dir = Path(self.component.full_path) / "build"
        source_dir.mkdir(parents=True, exist_ok=True)
        build_dir.mkdir(parents=True, exist_ok=True)
        template = Path(self.component.full_path) / self.component.new_base
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text(
            f"#: {source_dir / 'admin' / 'management.rst'}:1\n"
            'msgid "foo_bar"\n'
            'msgstr ""\n\n'
            f"#: {source_dir / 'admin' / 'access.rst'}:1\n"
            'msgid "Welcome"\n'
            'msgstr ""\n',
            encoding="utf-8",
        )
        addon = SphinxAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "normalize_header": False,
                "filter_mode": "weblate_docs",
                "location_mode": "omit",
            },
        )

        addon.postprocess_sphinx_template(
            self.component, template, source_dir, build_dir
        )

        content = template.read_text(encoding="utf-8")
        self.assertNotIn('msgid "foo_bar"', content)
        self.assertIn('msgid "Welcome"', content)
        self.assertNotIn("#:", content)

    def test_django_refuses_out_of_tree_symlinked_source_file(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        self.component.new_base = "locale/django.pot"
        addon = DjangoAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"interval": "weekly", "normalize_header": False},
        )

        with tempfile.TemporaryDirectory(prefix="weblate-django-outside-") as tempdir:
            outside_dir = Path(tempdir)
            (outside_dir / "messages.py").write_text(
                'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
            )
            (Path(self.component.full_path) / "src.py").symlink_to(
                outside_dir / "messages.py"
            )

            with patch.object(DjangoAddon, "run_process", return_value="") as mocked:
                result = addon.execute_update(self.component, "", [])

        self.assertFalse(result)
        mocked.assert_not_called()
        self.assertEqual(
            addon.alerts[-1]["error"],
            "Repository contains symlink outside repository",
        )

    def test_extract_pot_installs_msgmerge(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "_install_msgmerge": True,
                "interval": "weekly",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )

        with (
            patch.object(MsgmergeAddon, "can_install", return_value=True),
            patch.object(MsgmergeAddon, "create", autospec=True) as mocked_create,
            patch.object(XgettextAddon, "run_process", return_value=""),
        ):
            addon.post_configure_run()

        mocked_create.assert_called_once()

    def test_extract_pot_post_configure_triggers_newly_installed_msgmerge(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "_install_msgmerge": True,
                "interval": "weekly",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )
        self.component.drop_addons_cache()
        _ = self.component.addons_cache

        with (
            acting_user_context(get_test_actor(self)),
            patch.object(XgettextAddon, "run_process", return_value=""),
            patch.object(MsgmergeAddon, "update_translations", autospec=True) as mocked,
        ):
            addon.post_configure_run()

        mocked.assert_called_once()
        change = self.component.change_set.get(
            action=ActionEvents.ADDON_CREATE,
            target=MsgmergeAddon.name,
        )
        self.assertEqual(change.user, get_test_actor(self))

    def test_extract_pot_installs_msgmerge_for_project_scope(self) -> None:
        self.create_po_new_base(
            project=self.component.project,
            name="Project scoped",
            slug="project-scoped-msgmerge",
        )
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            project=self.component.project,
            run=False,
            configuration={
                "_install_msgmerge": True,
                "interval": "weekly",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )

        with (
            patch.object(MsgmergeAddon, "can_install", return_value=True),
            patch.object(MsgmergeAddon, "create", autospec=True) as mocked_create,
            patch.object(XgettextAddon, "run_process", return_value=""),
        ):
            addon.post_configure_run()

        mocked_create.assert_called_once()
        self.assertEqual(
            mocked_create.call_args.kwargs["project"], self.component.project
        )
        self.assertNotIn("component", mocked_create.call_args.kwargs)
        self.assertNotIn("_install_msgmerge", addon.instance.configuration)

    def test_extract_pot_reuses_inherited_msgmerge_on_install(self) -> None:
        MsgmergeAddon.create(
            acting_user=get_test_actor(self), project=self.component.project, run=False
        )
        self.component.drop_addons_cache()
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "_install_msgmerge": True,
                "interval": "weekly",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )

        with (
            patch.object(MsgmergeAddon, "can_install", return_value=True),
            patch.object(MsgmergeAddon, "create", autospec=True) as mocked_create,
            patch.object(XgettextAddon, "run_process", return_value=""),
        ):
            addon.post_configure_run()

        mocked_create.assert_not_called()

    def test_extract_pot_warns_without_msgmerge(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "_install_msgmerge": True,
                "interval": "weekly",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )

        with (
            patch.object(MsgmergeAddon, "can_install", return_value=False),
            patch.object(XgettextAddon, "run_process", return_value=""),
        ):
            addon.post_configure_run()

        self.assertFalse(addon.warnings)
        self.assertTrue(self.component.alert_set.filter(name=addon.alert).exists())

    def test_extract_pot_runtime_uses_existing_msgmerge_even_if_disabled(self) -> None:
        addon = XgettextAddon.create(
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
        msgmerge = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value=""),
            patch.object(MsgmergeAddon, "update_translations", autospec=True) as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        mocked.assert_called_once()
        self.assertEqual(mocked.call_args.args[0].instance.pk, msgmerge.instance.pk)
        self.assertIs(mocked.call_args.args[1], self.component)
        self.assertEqual(mocked.call_args.args[2], "")

    def test_extract_pot_forces_msgmerge_after_local_template_update(self) -> None:
        addon = XgettextAddon.create(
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
        msgmerge = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value=""),
            patch.object(MsgmergeAddon, "update_translations", autospec=True) as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
            patch.object(
                self.component.repository,
                "list_changed_files",
                return_value=["src/messages.py"],
            ),
        ):
            addon.update_translations(self.component, "old-revision", [])

        mocked.assert_called_once()
        self.assertEqual(mocked.call_args.args[0].instance.pk, msgmerge.instance.pk)
        self.assertIs(mocked.call_args.args[1], self.component)
        self.assertEqual(mocked.call_args.args[2], "")

    def test_extract_pot_uses_project_level_msgmerge(self) -> None:
        addon = XgettextAddon.create(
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
        msgmerge = MsgmergeAddon.create(
            acting_user=get_test_actor(self), project=self.component.project, run=False
        )
        self.component.drop_addons_cache()
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Hello")\n', encoding="utf-8"
        )

        with (
            patch.object(XgettextAddon, "run_process", return_value=""),
            patch.object(MsgmergeAddon, "update_translations", autospec=True) as mocked,
            patch.object(XgettextAddon, "validate_repository_tree", return_value=True),
        ):
            addon.update_translations(self.component, "", [])

        mocked.assert_called_once()
        self.assertEqual(mocked.call_args.args[0].instance.pk, msgmerge.instance.pk)
        self.assertIs(mocked.call_args.args[1], self.component)
        self.assertEqual(mocked.call_args.args[2], "")

    def test_extract_pot_msgmerge_imports_changed_source(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        )
        MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        source = Path(self.component.full_path) / "src" / "messages.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            'from gettext import gettext as _\n_("Thank you for using Weblate!")\n',
            encoding="utf-8",
        )
        template = get_optional_path(self.component.get_new_base_filename())
        template_content = template.read_text(encoding="utf-8").replace(
            "Thank you for using Weblate.",
            "Thank you for using Weblate!",
        )

        def run_process(component: Component, command: list[str], **kwargs) -> str:
            template.write_text(template_content, encoding="utf-8")
            return ""

        with patch.object(XgettextAddon, "run_process", side_effect=run_process):
            addon.manual_component(self.component)

        self.assertTrue(
            Unit.objects.filter(
                translation__component=self.component,
                translation__language__code="cs",
                source="Thank you for using Weblate!",
            ).exists()
        )
        self.assertFalse(
            Unit.objects.filter(
                translation__component=self.component,
                translation__language__code="cs",
                source="Thank you for using Weblate.",
            ).exists()
        )

    def test_extract_pot_timeout(self) -> None:
        addon = XgettextAddon.create(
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

        with patch(
            "weblate.addons.gettext.run_bounded_process_group",
            side_effect=subprocess.TimeoutExpired(
                ["/private/bin/xgettext"],
                timeout=addon.PROCESS_TIMEOUT,
                output=b"/private/temp/input",
            ),
        ):
            output = addon.run_process(
                self.component, ["/private/bin/xgettext", "/private/temp/input"]
            )

        self.assertNotIn("/private", str(addon.alerts))
        self.assertEqual(addon.alerts[0]["command"], "xgettext")
        self.assertIsNone(output)
        self.assertEqual(len(addon.alerts), 1)
        self.assertIn("timed out", addon.alerts[0]["error"].lower())

    def test_extract_pot_output_limit(self) -> None:
        addon = XgettextAddon.create(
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
        with patch(
            "weblate.addons.gettext.run_bounded_process_group",
            side_effect=CommandOutputLimitError(1024),
        ):
            output = addon.run_process(self.component, ["/usr/bin/xgettext"])

        self.assertIsNone(output)
        self.assertIn("1024", addon.alerts[0]["error"])

    def test_extract_pot_uses_runtime_interpreter_path_for_commands(self) -> None:
        addon = XgettextAddon.create(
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

        with tempfile.TemporaryDirectory(prefix="weblate-runtime-command-") as tempdir:
            runtime_bin = Path(tempdir) / "runtime-bin"
            runtime_bin.mkdir(parents=True, exist_ok=True)
            fake_python = runtime_bin / "python"
            fake_python.write_text("", encoding="utf-8")
            fake_python.chmod(0o755)
            xgettext = runtime_bin / "xgettext"
            xgettext.write_text("#!/bin/sh\necho runtime-xgettext\n", encoding="utf-8")
            xgettext.chmod(0o755)

            with (
                patch("weblate.utils.commands.sys.executable", os.fspath(fake_python)),
                patch(
                    "weblate.utils.commands.sys.exec_prefix",
                    os.fspath(Path(tempdir) / "other-prefix"),
                ),
                patch.dict(os.environ, {"PATH": "/usr/bin"}),
            ):
                output = addon.run_process(self.component, ["xgettext"])

        self.assertEqual(output, "runtime-xgettext\n")

    def test_django_can_install_requires_msguniq(self) -> None:
        self.component.new_base = "locale/django.pot"
        self.component.save(update_fields=["new_base"])

        def fake_which(name, path=None) -> str | None:
            if name == "xgettext":
                return "/usr/bin/xgettext"
            if name == "msguniq":
                return None
            return "/usr/bin/other"

        with patch("weblate.utils.commands.which", side_effect=fake_which):
            self.assertFalse(DjangoAddon.can_install(component=self.component))

    def test_generate(self) -> None:
        self.assertTrue(GenerateFileAddon.can_install(component=self.component))
        with self.captureOnCommitCallbacks(execute=True):
            GenerateFileAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                configuration={
                    "filename": "stats/{{ language_code }}.json",
                    "template": """{
    "translated": {{ stats.translated_percent }}
}""",
                },
            )
        commit = self.component.repository.show(self.component.repository.last_revision)
        # Verify file is created upon install
        self.assertIn("stats/cs.json", commit)
        # Verify that source language file is not there
        self.assertNotIn("stats/en.json", commit)
        self.assertIn('"translated": 0', commit)

        # Verify file is updated upon edit
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.get_translation().commit_pending("test", None)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("stats/cs.json", commit)
        self.assertIn('"translated": 25', commit)

    def test_generate_install_holds_repository_lock(self) -> None:
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "filename": "stats/{{ language_code }}.json",
                "template": "{{ stats.translated_percent }}",
            },
        )
        repository = self.component.repository
        locked: list[bool] = []
        render_repo_filename = addon.render_repo_filename
        write_repo_file = addon.write_repo_file

        def checked_render(*args, **kwargs):
            locked.append(repository.lock.is_locked)
            return render_repo_filename(*args, **kwargs)

        def checked_write(*args, **kwargs):
            locked.append(repository.lock.is_locked)
            return write_repo_file(*args, **kwargs)

        # The filename is validated against the checkout and then written, so
        # a concurrent repository update must not get in between.
        with (
            patch.object(addon, "render_repo_filename", side_effect=checked_render),
            patch.object(addon, "write_repo_file", side_effect=checked_write),
        ):
            self.assertIsNone(addon.post_install(self.component, True))
        self.assertTrue(locked)
        self.assertNotIn(False, locked)
        self.assertFalse(repository.lock.is_locked)
        self.assertTrue((Path(self.component.full_path) / "stats" / "cs.json").exists())

    def test_generate_render_failure_preserves_destination(self) -> None:
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "scope": "component",
                "filename": "locales.json",
                "template": '{{ project_name|center:"1048577" }}',
            },
        )
        output = Path(self.component.full_path) / "locales.json"
        output.write_text("original", encoding="utf-8")
        with self.assertRaises(TemplateSyntaxError):
            addon.generate_component(self.component)
        self.assertEqual(output.read_text(encoding="utf-8"), "original")

    def test_generate_translation_scope_skips_component_events(self) -> None:
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "filename": "stats/{{ language_code }}.json",
                "template": "{{ stats.translated_percent }}",
            },
        )
        translation = self.get_translation()
        for event, method, scope in (
            (AddonEvent.EVENT_COMPONENT_UPDATE, "component_update", self.component),
            (AddonEvent.EVENT_POST_ADD, "post_add", translation),
            (AddonEvent.EVENT_POST_REMOVE, "post_remove", translation),
        ):
            with self.subTest(event=event):
                handle_addon_event(
                    event,
                    method,
                    (scope,),
                    component=self.component,
                    addon_queryset=[addon.instance],
                )
                activity = AddonActivityLog.objects.filter(addon=addon.instance).latest(
                    "pk"
                )
                self.assertEqual(activity.status, AddonActivityLog.Status.SKIPPED)
                self.assertEqual(
                    activity.details["reason"], AddonActivityLogReason.NOT_APPLICABLE
                )
        self.assertFalse((Path(self.component.full_path) / "stats").exists())

    def test_generate_component(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            addon = GenerateFileAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                configuration={
                    "scope": "component",
                    "filename": "locales.json",
                    "template": "{{ translations|json }}",
                },
            )
        output = Path(self.component.full_path) / "locales.json"
        rows = json.loads(output.read_text())
        codes = [row["language_code"] for row in rows]
        self.assertEqual(codes, sorted(codes))
        czech = next(row for row in rows if row["language_code"] == "cs")
        self.assertEqual(czech["language_name"], "Czech")
        self.assertEqual(czech["language_native_name"], "Čeština")
        self.assertEqual(czech["language_direction"], "ltr")
        self.assertEqual(czech["stats"]["translated_percent"], 0)
        self.assertTrue(any(row["is_source"] for row in rows))
        revision = self.component.repository.last_revision
        addon.component_update(self.component)
        self.assertEqual(self.component.repository.last_revision, revision)

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.get_translation().commit_pending("test", None)
        rows = json.loads(output.read_text())
        self.assertEqual(
            next(row for row in rows if row["language_code"] == "cs")["stats"][
                "translated_percent"
            ],
            25,
        )
        self.assertIn(
            "locales.json",
            self.component.repository.show(self.component.repository.last_revision),
        )

        with self.captureOnCommitCallbacks(execute=True):
            translation = self.component.add_new_language(
                Language.objects.get(code="sk"), None
            )
        self.assertIsNotNone(translation)
        self.assertIn(
            "sk", [row["language_code"] for row in json.loads(output.read_text())]
        )
        self.get_translation().remove(self.user)
        self.assertNotIn(
            "cs", [row["language_code"] for row in json.loads(output.read_text())]
        )
        self.assertIn(
            "locales.json",
            self.component.repository.show(self.component.repository.last_revision),
        )

    def test_generate_component_python(self) -> None:
        GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "scope": "component",
                "filename": "languages.py",
                "template": "names = {\n{% for item in translations %}{{ item.language_code|python }}: {{ item.language_native_name|python }},\n{% endfor %}}\n",
            },
        )
        output = (Path(self.component.full_path) / "languages.py").read_text()
        statement = ast.parse(output).body[0]
        self.assertIsInstance(statement, ast.Assign)
        names = ast.literal_eval(cast("ast.Assign", statement).value)
        self.assertEqual(names["cs"], "Čeština")

    def test_generate_component_reconfigure(self) -> None:
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "scope": "component",
                "filename": "locales.json",
                "template": "{{ translations|json }}",
            },
        )
        addon.instance.configuration["template"] = (
            "{% for item in translations %}{% if not item.is_source %}{{ item.language_code }}\n{% endif %}{% endfor %}"
        )
        addon.instance.save()
        addon.post_configure_run()
        output = Path(self.component.full_path) / "locales.json"
        self.assertEqual(output.read_text().splitlines(), ["cs", "de", "it"])

    def test_generate_component_metadata_refresh(self) -> None:
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "scope": "component",
                "filename": "locales.json",
                "template": "{{ translations|json }}",
            },
        )
        language = self.get_translation().language
        language.name = "Custom language"
        language.direction = "rtl"
        language.save()
        addon.component_update(self.component)
        rows = json.loads((Path(self.component.full_path) / "locales.json").read_text())
        row = next(row for row in rows if row["language_code"] == "cs")
        self.assertEqual(row["language_native_name"], "Custom language")
        self.assertEqual(row["language_direction"], "rtl")

    def test_generate_rejects_broken_leaf_symlink(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        translation = self.get_translation()
        translation.addon_commit_files = []
        output = Path(self.component.full_path) / "stats" / "cs.json"
        outside_dir = tempfile.mkdtemp()
        outside_target = Path(outside_dir) / "cs.json"
        self.addCleanup(shutil.rmtree, outside_dir, True)
        output.parent.mkdir(parents=True)
        output.symlink_to(outside_target)
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "filename": "stats/{{ language_code }}.json",
                "template": "{{ language_code }}",
            },
        )

        handle_addon_event(
            AddonEvent.EVENT_INSTALL,
            "post_install",
            (self.component, True),
            component=self.component,
            addon_queryset=[addon.instance],
        )

        self.assertEqual(translation.addon_commit_files, [])
        self.assertFalse(outside_target.exists())
        activity = AddonActivityLog.objects.get(addon=addon.instance)
        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(
            activity.details["reason"], AddonActivityLogReason.INVALID_OUTPUT
        )

    def test_generate_component_rejects_broken_leaf_symlink(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks are not supported")

        translation = self.get_translation()
        translation.addon_commit_files = []
        output = Path(self.component.full_path) / "stats" / "cs.json"
        outside_dir = tempfile.mkdtemp()
        outside_target = Path(outside_dir) / "cs.json"
        self.addCleanup(shutil.rmtree, outside_dir, True)
        output.parent.mkdir(parents=True)
        output.symlink_to(outside_target)
        addon = GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "scope": "component",
                "filename": "stats/cs.json",
                "template": "{{ translations|json }}",
            },
        )

        handle_addon_event(
            AddonEvent.EVENT_INSTALL,
            "post_install",
            (self.component, True),
            component=self.component,
            addon_queryset=[addon.instance],
        )

        self.assertEqual(translation.addon_commit_files, [])
        self.assertFalse(outside_target.exists())
        activity = AddonActivityLog.objects.get(addon=addon.instance)
        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(
            activity.details["reason"], AddonActivityLogReason.INVALID_OUTPUT
        )

    def test_pseudolocale(self) -> None:
        self.assertTrue(PseudolocaleAddon.can_install(component=self.component))
        PseudolocaleAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "source": self.component.translation_set.get(language_code="en").pk,
                "target": self.component.translation_set.get(language_code="de").pk,
                "prefix": "@@@",
                "suffix": "!!!",
            },
        )
        translation = self.component.translation_set.get(language_code="de")
        self.assertEqual(translation.stats.translated, translation.stats.all)
        for unit in translation.unit_set.all():
            for text in unit.get_target_plurals():
                self.assertTrue(text.startswith("@@@"))
                # We need to deal with automated fixups
                self.assertTrue(text.endswith(("!!!", "!!!\n")))

    def test_pseudolocale_variable(self) -> None:
        self.assertTrue(PseudolocaleAddon.can_install(component=self.component))
        PseudolocaleAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "source": self.component.translation_set.get(language_code="en").pk,
                "target": self.component.translation_set.get(language_code="de").pk,
                "prefix": "@@@",
                "suffix": "!!!",
                "var_prefix": "_",
                "var_suffix": "_",
                "var_multiplier": 1,
            },
        )
        translation = self.component.translation_set.get(language_code="de")
        self.assertEqual(translation.check_flags, "ignore-all-checks")
        self.assertEqual(translation.stats.translated, translation.stats.all)
        for unit in translation.unit_set.all():
            for text in unit.get_target_plurals():
                self.assertTrue(text.startswith("@@@_"))
                # We need to deal with automated fixups
                self.assertTrue(text.endswith(("_!!!", "_!!!\n")))
        for addon in self.component.addon_set.all():
            self.enterContext(acting_user_context(get_test_actor(self)))
            addon.delete()
        translation = self.component.translation_set.get(language_code="de")
        self.assertEqual(translation.check_flags, "")

    def test_prefill(self) -> None:
        self.assertTrue(PrefillAddon.can_install(component=self.component))
        PrefillAddon.create(acting_user=get_test_actor(self), component=self.component)
        for translation in self.component.translation_set.prefetch():
            self.assertEqual(translation.stats.nottranslated, 0)
            for unit in translation.unit_set.all():
                sources = unit.get_source_plurals()
                for text in unit.get_target_plurals():
                    self.assertIn(text, sources)
        self.assertFalse(PendingUnitChange.objects.exists())

    @patch("weblate.checks.tasks.PROPAGATED_CHECK_REFRESH_BATCH_SIZE", 2)
    def test_prefill_batches_propagated_refreshes(self) -> None:
        translation = self.get_translation()
        units = [
            self.get_unit(source=source, translation=translation)
            for source in (
                "Hello, world!\n",
                "Try Weblate at <https://demo.weblate.org/>!\n",
                "Thank you for using Weblate.",
            )
        ]
        target_units = Unit.objects.filter(
            translation__component=self.component
        ).exclude(translation__language=self.component.source_language)
        target_units.exclude(pk__in=[unit.pk for unit in units]).update(
            state=STATE_NEEDS_REWRITING
        )
        target_units.filter(pk__in=[unit.pk for unit in units]).update(
            state=STATE_EMPTY, target=""
        )
        addon = PrefillAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        with (
            patch("weblate.checks.tasks.refresh_propagated_checks.delay") as delay,
            patch.object(self.component, "commit_pending") as commit,
            self.captureOnCommitCallbacks(execute=True),
        ):
            handle_addon_event(
                AddonEvent.EVENT_COMPONENT_UPDATE,
                "component_update",
                (self.component,),
                component=self.component,
                addon_queryset=[addon.instance],
            )
            delay.assert_not_called()

        commit.assert_called_once_with("add-on", None)
        self.assertEqual(delay.call_count, 2)
        sources_by_batch = []
        for call in delay.call_args_list:
            project_id, groups, unit_ids = call.args
            self.assertEqual(project_id, self.component.project_id)
            self.assertEqual(unit_ids, [])
            sources_by_batch.append(
                [
                    group["source"]
                    for group in groups
                    if group["check"] == "inconsistent"
                ]
            )
        self.assertEqual(list(map(len, sources_by_batch)), [2, 1])
        self.assertCountEqual(
            [source for batch in sources_by_batch for source in batch],
            [unit.source for unit in units],
        )
        for unit in units:
            unit.refresh_from_db()
            self.assertEqual(unit.target, unit.source)
            self.assertEqual(unit.state, STATE_NEEDS_REWRITING)
            self.assertEqual(
                unit.change_set.get(action=ActionEvents.AUTO).user, addon.user
            )

    def test_read_only(self) -> None:
        self.assertTrue(FillReadOnlyAddon.can_install(component=self.component))
        with self.captureOnCommitCallbacks(execute=True):
            addon = FillReadOnlyAddon.create(
                acting_user=get_test_actor(self), component=self.component
            )
        for translation in self.component.translation_set.prefetch():
            if translation.is_source:
                continue
            self.assertEqual(translation.stats.readonly, 0)
        unit = self.get_unit().source_unit
        unit.extra_flags = "read-only"
        with self.captureOnCommitCallbacks(execute=True):
            unit.save(same_content=True, update_fields=["extra_flags"])
        for translation in self.component.translation_set.prefetch():
            if translation.is_source:
                continue
            with self.captureOnCommitCallbacks(execute=True):
                translation.invalidate_cache()
            self.assertEqual(translation.stats.readonly, 1)
            unit = translation.unit_set.get(state=STATE_READONLY)
            self.assertEqual(unit.target, "")
        addon.daily(self.component)
        for translation in self.component.translation_set.prefetch():
            if translation.is_source:
                continue
            self.assertEqual(translation.stats.readonly, 1)
            unit = translation.unit_set.get(state=STATE_READONLY)
            self.assertEqual(unit.target, unit.source)

    def test_read_only_daily_reuses_prefetched_units(self) -> None:
        self.assertTrue(FillReadOnlyAddon.can_install(component=self.component))
        addon = FillReadOnlyAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        unit = self.get_unit().source_unit
        unit.extra_flags = "read-only"
        unit.save(same_content=True, update_fields=["extra_flags"])
        source_translation = self.component.source_translation

        with patch.object(
            addon, "fetch_strings", wraps=addon.fetch_strings
        ) as fetch_strings:
            addon.daily(self.component)

        self.assertEqual(fetch_strings.call_count, 1)
        self.assertEqual(fetch_strings.call_args.args[0].pk, source_translation.pk)


class GenerateComponentTransactionTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        self.clone_test_repos()
        super().setUp()

    def test_generate_component_repository_update(self) -> None:
        component = self.create_component()
        GenerateFileAddon.create(
            acting_user=get_test_actor(self),
            component=component,
            configuration={
                "scope": "component",
                "filename": "locales.json",
                "template": "{{ translations|json }}",
            },
        )
        translation = component.translation_set.get(language_code="cs")
        filename = Path(get_optional_path(translation.get_filename()))
        with filename.open("a", encoding="utf-8") as handle:
            handle.write('\nmsgid "Added upstream"\nmsgstr ""\n')
        component.create_translations_immediate(force=True)
        rows = json.loads((Path(component.full_path) / "locales.json").read_text())
        self.assertEqual(
            next(row for row in rows if row["language_code"] == "cs")["stats"]["all"], 5
        )


class AppStoreAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_appstore()

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        addon.post_update(self.component, "", False, [])
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("cs/changelogs/100000.txt", commit)


class AndroidAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_android(suffix="-not-synced", new_lang="add")

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        addon.post_update(self.component, "", False, [])
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("android-not-synced/values-cs/strings.xml", commit)
        self.assertIn('\n-    <string name="hello">Ahoj svete</string>', commit)


class WindowsRCAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_winrc()

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        addon.post_update(self.component, "", False, [])
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("winrc/cs-CZ.rc", commit)
        self.assertIn("\n-IDS_MSG5", commit)


class IntermediateAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_json_intermediate(new_lang="add")

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        addon.post_update(self.component, "", False, [])
        commit = self.component.repository.show(self.component.repository.last_revision)
        # It should remove string not present in the English file
        self.assertIn("intermediate/cs.json", commit)
        self.assertIn('-    "orangutan"', commit)


class ResxAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_resx()

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        # Unshallow the local repo
        with self.component.repository.lock:
            self.component.repository.execute(
                ["fetch", "--unshallow", "origin"],
                remote_op="pull",
            )
        addon.post_update(
            self.component, "da07dc0dc7052dc44eadfa8f3a2f2609ec634303", False, []
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("resx/cs.resx", commit)

    def test_update(self) -> None:
        self.assertTrue(ResxUpdateAddon.can_install(component=self.component))
        addon = ResxUpdateAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        rev = self.component.repository.last_revision
        # Unshallow the local repo
        with self.component.repository.lock:
            self.component.repository.execute(
                ["fetch", "--unshallow", "origin"],
                remote_op="pull",
            )
        addon.post_update(
            self.component, "da07dc0dc7052dc44eadfa8f3a2f2609ec634303", False, []
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("resx/cs.resx", commit)


class CSVAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_csv_mono()

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        addon.post_update(
            self.component, "da07dc0dc7052dc44eadfa8f3a2f2609ec634303", False, []
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("csv-mono/cs.csv", commit)

    def test_remove_blank(self) -> None:
        self.assertTrue(RemoveBlankAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = RemoveBlankAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        addon.post_update(
            self.component, "da07dc0dc7052dc44eadfa8f3a2f2609ec634303", False, []
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("csv-mono/cs.csv", commit)

    def test_remove_blank_post_commit_parse_error(self) -> None:
        addon = RemoveBlankAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        with patch.object(
            RemoveBlankAddon,
            "update_translations",
            side_effect=FileParseError("broken translation"),
        ):
            handle_addon_event(
                AddonEvent.EVENT_POST_COMMIT,
                "post_commit",
                (self.component, True),
                component=self.component,
                addon_queryset=[addon.instance],
            )

        activity = AddonActivityLog.objects.get(addon=addon.instance)
        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(activity.details["result"], "broken translation")


class JsonAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_json_mono(suffix="mono-sync")

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("json-mono-sync/cs.json", commit)

    def test_remove_blank(self) -> None:
        self.assertTrue(RemoveBlankAddon.can_install(component=self.component))
        rev = self.component.repository.last_revision
        addon = RemoveBlankAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("json-mono-sync/cs.json", commit)

    def test_unit_flags(self) -> None:
        self.assertTrue(SourceEditAddon.can_install(component=self.component))
        self.assertTrue(TargetEditAddon.can_install(component=self.component))
        self.assertTrue(SameEditAddon.can_install(component=self.component))
        SourceEditAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        TargetEditAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        SameEditAddon.create(acting_user=get_test_actor(self), component=self.component)

        Unit.objects.filter(translation__language__code="cs").delete()
        self.component.create_translations_immediate(force=True)
        self.assertFalse(
            Unit.objects.filter(translation__language__code="cs")
            .exclude(state__in=(*FUZZY_STATES, STATE_EMPTY))
            .exists()
        )

        Unit.objects.all().delete()
        self.component.create_translations_immediate(force=True)
        self.assertFalse(
            Unit.objects.exclude(
                state__in=(*FUZZY_STATES, STATE_EMPTY, STATE_READONLY)
            ).exists()
        )


class ViewTests(ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_manager()

    def setup_language_consistency_preview(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.component.project,
        )

    def assert_language_consistency_confirmation(
        self, url: str, data: dict[str, object], scope_text: str
    ) -> None:
        response = self.client.post(url, data, follow=True)
        self.assertContains(response, "Configure add-on")
        self.assertContains(response, "Review before installing")
        self.assertContains(response, scope_text)
        self.assertContains(response, "German")
        self.assertContains(response, "Italian")
        self.assertContains(response, "ts/de.ts")
        self.assertContains(response, "ts/it.ts")
        self.assertFalse(Addon.objects.filter(name=data["name"]).exists())

        response = self.client.post(
            url,
            {
                **data,
                "form": "1",
            },
            follow=True,
        )
        self.assertContains(
            response, "Please review and confirm the missing language changes."
        )
        self.assertFalse(Addon.objects.filter(name=data["name"]).exists())

        response = self.client.post(
            url,
            {
                **data,
                "form": "1",
                "confirm": True,
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")

    def test_list(self) -> None:
        response = self.client.get(reverse("addons", kwargs=self.kw_component))
        self.assertContains(response, "Generate MO files")
        self.assertNotContains(response, 'id="management-menu"')

    def test_nonexisting(self) -> None:
        identifier = "weblate.addon.nonexisting"
        # Use bulk_create to avoid hitting save() which relies on class existence
        Addon.objects.bulk_create([Addon(component=self.component, name=identifier)])

        # Listing of unknown add-on should not crash
        response = self.client.get(reverse("addons", kwargs=self.kw_component))
        self.assertContains(response, "Generate MO files")
        self.assertContains(response, identifier)

        # Deleting unknown add-on should work
        addon = Addon.objects.get(name=identifier)
        response = self.client.post(
            addon.get_absolute_url(), {"delete": "1"}, follow=True
        )
        self.assertContains(response, "No add-ons currently installed")
        self.assertContains(response, "Generate MO files")
        # History entry
        self.assertContains(response, identifier)

        self.assertFalse(Addon.objects.filter(name=identifier).exists())

    def test_addon_logs(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.gettext.msgmerge"},
            follow=True,
        )
        addon = self.component.addon_set.all()[0]
        AddonActivityLog.objects.create(
            addon=addon,
            component=self.component,
            event=AddonEvent.EVENT_PRE_COMMIT,
            status=AddonActivityLog.Status.SKIPPED,
            details={"reason": AddonActivityLogReason.NOT_APPLICABLE},
        )
        response = self.client.get(reverse("addon-logs", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "addons/addon_logs.html")
        self.assertEqual(response.context["instance"], addon)
        self.assertEqual(response.context["addon_page"], "logs")
        self.assertContains(response, 'class="nav-link active"')
        self.assertContains(response, 'aria-current="page"')
        self.assertContains(response, addon.get_absolute_url())
        self.assertContains(response, reverse("addon-logs", kwargs={"pk": addon.pk}))
        self.assertNotContains(
            response, reverse("addon-components", kwargs={"pk": addon.pk})
        )
        self.assertContains(response, "Skipped")
        self.assertContains(response, "The add-on does not apply to this event.")

    def test_addon_logs_cap_requested_page_size(self) -> None:
        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        ).instance
        AddonActivityLog.objects.bulk_create(
            [
                AddonActivityLog(
                    addon=addon,
                    component=self.component,
                    event=AddonEvent.EVENT_PRE_COMMIT,
                )
                for _ in range(30)
            ]
        )

        response = self.client.get(
            reverse("addon-logs", kwargs={"pk": addon.pk}), {"limit": "2000"}
        )

        self.assertEqual(response.status_code, 200)
        logs = response.context["addon_activity_log"]
        self.assertEqual(len(logs), 25)
        self.assertTrue(logs.has_next())

    def test_manual_run_button(self) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        ).instance

        response = self.client.get(reverse("addons", kwargs=self.kw_component))

        self.assertNotContains(response, "Run now")
        self.assertContains(response, addon.get_absolute_url())

        response = self.client.get(addon.get_absolute_url())
        self.assertContains(response, "Run now")
        self.assertContains(response, "Run add-on")
        self.assertContains(response, "Danger zone")
        self.assertContains(response, "Uninstall")

    def test_non_daily_addon_has_no_manual_run_button(self) -> None:
        MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        addon = self.component.addon_set.get()
        response = self.client.get(addon.get_absolute_url())

        self.assertNotContains(response, "Run now")

    @patch("weblate.addons.tasks.run_addon_manually.delay_on_commit")
    def test_manual_run(self, mocked_delay: Mock) -> None:
        addon = XgettextAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "interval": "weekly",
                "update_po_files": False,
                "language": "Python",
                "source_patterns": ["src/*.py"],
            },
        ).instance

        response = self.client.post(addon.get_absolute_url(), {"run": "1"})

        mocked_delay.assert_called_once_with(addon.pk, user_id=self.user.pk)
        self.assertRedirects(
            response, addon.get_absolute_url(), fetch_redirect_response=False
        )

        response = self.client.get(addon.get_absolute_url())
        self.assertContains(response, "Add-on run has been scheduled.")

    def test_nonexisting_detail(self) -> None:
        identifier = "weblate.addon.nonexisting"
        Addon.objects.bulk_create([Addon(component=self.component, name=identifier)])

        addon = Addon.objects.get(name=identifier)
        response = self.client.get(reverse("addon-detail", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "addons/addon_detail.html")
        self.assertContains(response, identifier)
        self.assertNotContains(response, 'name="form"')
        self.assertContains(response, "Configuration")
        self.assertContains(response, "Logs")
        self.assertNotContains(response, reverse("addon-api", kwargs={"pk": addon.pk}))
        self.assertEqual(
            self.client.get(reverse("addon-api", kwargs={"pk": addon.pk})).status_code,
            404,
        )
        self.assertNotContains(response, "Components")
        self.assertContains(response, "Danger zone")
        self.assertContains(response, "Uninstall")

    def test_nonexisting_logs(self) -> None:
        identifier = "weblate.addon.nonexisting"
        Addon.objects.bulk_create([Addon(component=self.component, name=identifier)])

        addon = Addon.objects.get(name=identifier)
        response = self.client.get(reverse("addon-logs", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "addons/addon_logs.html")
        self.assertContains(response, identifier)
        self.assertContains(response, "No add-on activity logs available.")

    def test_nonexisting_detail_post(self) -> None:
        identifier = "weblate.addon.nonexisting"
        Addon.objects.bulk_create([Addon(component=self.component, name=identifier)])

        addon = Addon.objects.get(name=identifier)
        response = self.client.post(
            reverse("addon-detail", kwargs={"pk": addon.pk}),
            {"form": "1"},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid add-on name:")
        self.assertContains(response, identifier)
        self.assertTrue(Addon.objects.filter(pk=addon.pk).exists())

    def test_addon_logs_without_authentication(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.gettext.msgmerge"},
            follow=True,
        )
        addon = self.component.addon_set.all()[0]

        self.client.logout()
        response = self.client.get(reverse("addon-logs", kwargs={"pk": addon.pk}))
        self.assertEqual(response.status_code, 403)

    def test_add_simple(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.gettext.msgmerge"},
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")
        change = self.component.change_set.get(action=ActionEvents.ADDON_CREATE)
        self.assertEqual(change.user, self.user)

    def test_no_settings_detail_shows_description(self) -> None:
        addon = MsgmergeAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        ).instance

        response = self.client.get(addon.get_absolute_url())

        self.assertContains(response, "Updates all PO files")
        self.assertContains(response, f"#{addon.addon.doc_anchor}")
        self.assertContains(response, "This add-on has no settings.")

    def test_add_simple_with_nonexisting_installed(self) -> None:
        Addon.objects.bulk_create(
            [Addon(component=self.component, name="weblate.addon.nonexisting")]
        )

        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.gettext.msgmerge"},
            follow=True,
        )

        self.assertContains(response, "Installed 2 add-ons")
        self.assertContains(response, "weblate.addon.nonexisting")
        self.assertContains(response, "Update PO files to match POT (msgmerge)")
        self.assertTrue(
            Addon.objects.filter(
                component=self.component, name="weblate.gettext.msgmerge"
            ).exists()
        )

    def test_add_simple_project_addon(self) -> None:
        self.setup_language_consistency_preview()
        self.assert_language_consistency_confirmation(
            reverse("addons", kwargs=self.kw_project_path),
            {"name": "weblate.consistency.languages"},
            "whole project",
        )

    def test_project_history_filters_project_addon_changes(self) -> None:
        project_target = "project.addon.visible"
        component_target = "component.addon.hidden"

        Change.objects.create(
            action=ActionEvents.ADDON_CREATE,
            project=self.project,
            target=project_target,
            user=self.user,
        )
        Change.objects.create(
            action=ActionEvents.ADDON_CREATE,
            component=self.component,
            target=component_target,
            user=self.user,
        )

        response = self.client.get(reverse("addons", kwargs=self.kw_project_path))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="management-menu"')
        targets = {change.target for change in response.context["last_changes"]}
        self.assertIn(project_target, targets)
        self.assertNotIn(component_target, targets)
        self.assertContains(response, project_target)
        self.assertNotContains(response, component_target)

    def test_add_simple_category_addon(self) -> None:
        self.setup_language_consistency_preview()
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save()
        addon_component = self.project.component_set.exclude(pk=self.component.pk).get()
        self.enterContext(acting_user_context(self.user))
        addon_component.category = category
        addon_component.save()
        self.assert_language_consistency_confirmation(
            reverse("addons", kwargs={"path": category.get_url_path()}),
            {"name": "weblate.consistency.languages"},
            "whole category",
        )

    def test_add_simple_site_wide_addon(self) -> None:
        self.setup_language_consistency_preview()
        response = self.client.post(
            reverse("manage-addons"),
            {"name": "weblate.consistency.languages"},
            follow=True,
        )
        self.assertEqual(response.status_code, 403)
        self.user.is_superuser = True
        self.user.save()
        self.assert_language_consistency_confirmation(
            reverse("manage-addons"),
            {"name": "weblate.consistency.languages"},
            "all projects",
        )

    def test_add_invalid(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "invalid"},
            follow=True,
        )
        self.assertContains(response, "Invalid add-on name:")

    def test_add_blank(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": ""},
            follow=True,
        )
        self.assertContains(response, "Invalid add-on name:")

    def test_add_incompatible(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.resx.update"},
            follow=True,
        )
        self.assertContains(response, "Add-on cannot be installed:")

    def test_add_config(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.generate.generate"},
            follow=True,
        )
        self.assertContains(response, "Configure add-on")
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.generate.generate",
                "form": "1",
                "filename": "stats/{{ language_code }}.json",
                "template": '{"code":"{{ language_code }}"}',
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")
        change = self.component.change_set.get(action=ActionEvents.ADDON_CREATE)
        self.assertEqual(change.user, self.user)

    def test_add_config_site_wide_addon(self) -> None:
        response = self.client.post(
            reverse("manage-addons"),
            {"name": "weblate.generate.generate"},
            follow=True,
        )
        self.assertEqual(response.status_code, 403)
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("manage-addons"),
            {"name": "weblate.generate.generate"},
            follow=True,
        )
        self.assertContains(response, "Configure add-on")
        response = self.client.post(
            reverse("manage-addons"),
            {
                "name": "weblate.generate.generate",
                "form": "1",
                "filename": "stats/{{ language_code }}.json",
                "template": '{"code":"{{ language_code }}"}',
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")

    def test_add_pseudolocale(self) -> None:
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.generate.pseudolocale"},
            follow=True,
        )
        self.assertContains(response, "Configure add-on")
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.generate.pseudolocale",
                "form": "1",
                "source": self.component.source_translation.pk,
                "target": self.component.translation_set.get(language__code="cs").pk,
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")

    def test_edit_config(self) -> None:
        self.test_add_config()
        addon = self.component.addon_set.all()[0]
        response = self.client.get(addon.get_absolute_url())
        self.assertContains(response, "Configure add-on")
        response = self.client.post(addon.get_absolute_url())
        self.assertContains(response, "Configure add-on")
        self.assertContains(response, "This field is required")

        response = self.client.post(
            addon.get_absolute_url(),
            {
                "filename": "stats/{{ language_code }}.json",
                "template": '{"code":"{{ language_code }}"}',
            },
        )
        self.assertRedirects(response, addon.get_absolute_url())

    def test_delete(self) -> None:
        addon = SourceEditAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        response = self.client.post(
            addon.instance.get_absolute_url(), {"delete": "1"}, follow=True
        )
        self.assertContains(response, "No add-ons currently installed")


@override_settings(
    WEBLATE_ADDONS=(*settings.WEBLATE_ADDONS, "weblate.addons.tests.PreviewAddon")
)
class AddonPreviewTests(ReusableViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_manager()

    def test_preview_without_manual_trigger(self) -> None:
        addon = PreviewAddon.create(
            acting_user=self.user,
            component=self.component,
            configuration={"workflow": {"saved": True}},
            run=False,
        ).instance
        response = self.client.get(addon.get_absolute_url())
        self.assertContains(response, 'name="preview"')
        self.assertNotContains(response, 'name="run"')
        self.assertNotIn("execution_form", response.context)

        response = self.client.post(
            addon.get_absolute_url(),
            {
                "preview": "1",
                "workflow": json.dumps({"edited": True}),
                "preview_change": "123",
            },
        )
        self.assertContains(response, 'id="addon-preview-title"')
        self.assertEqual(
            json.loads(response.context["preview_result"]),
            {
                "workflow": {"edited": True},
                "component": self.component.pk,
                "change": 123,
                "actor": self.user.pk,
            },
        )
        addon.refresh_from_db()
        self.assertEqual(addon.configuration, {"workflow": {"saved": True}})
        self.assertFalse(AddonActivityLog.objects.filter(addon=addon).exists())

    def test_preview_validation_errors(self) -> None:
        addon = PreviewAddon.create(
            acting_user=self.user,
            component=self.component,
            configuration={"workflow": {}},
            run=False,
        ).instance
        with patch.object(PreviewAddon, "preview") as preview:
            response = self.client.post(
                addon.get_absolute_url(), {"preview": "1", "workflow": "invalid JSON"}
            )
        preview.assert_not_called()
        self.assertTrue(response.context["form"].errors)
        self.assertContains(response, 'name="preview"')

    @patch("weblate.addons.tasks.run_addon_manually.delay_on_commit")
    def test_preview_capable_addon_uses_generic_manual_scheduling(
        self, schedule: MagicMock
    ) -> None:
        with patch.object(PreviewAddon, "events", {AddonEvent.EVENT_MANUAL}):
            addon = PreviewAddon.create(
                acting_user=self.user,
                component=self.component,
                configuration={"workflow": {}},
                run=False,
            ).instance
        response = self.client.get(addon.get_absolute_url())
        self.assertContains(response, 'name="preview"')
        self.assertContains(response, 'name="run"')
        self.assertNotIn("execution_form", response.context)
        response = self.client.post(addon.get_absolute_url(), {"run": "1"})
        self.assertRedirects(response, addon.get_absolute_url())
        schedule.assert_called_once_with(addon.pk, user_id=self.user.pk)
        schedule.reset_mock()

        client = APIClient()
        client.force_authenticate(self.user)
        api_response = client.post(
            reverse("api:addon-trigger", kwargs={"pk": addon.pk}), {}, format="json"
        )
        self.assertEqual(api_response.status_code, 202, api_response.data)
        schedule.assert_called_once_with(addon.pk, user_id=self.user.pk)

    def test_preview_capability_remains_available_through_api(self) -> None:
        addon = PreviewAddon.create(
            acting_user=self.user,
            component=self.component,
            configuration={"workflow": {}},
            run=False,
        ).instance
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.post(
            reverse("api:addon-preview", kwargs={"pk": addon.pk}),
            {"workflow": {"edited": True}, "component": self.component.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["workflow"], {"edited": True})
        self.assertEqual(response.data["component"], self.component.pk)
        self.assertFalse(AddonActivityLog.objects.filter(addon=addon).exists())

    def test_preview_api_requires_explicit_positive_component(self) -> None:
        addon = PreviewAddon.create(
            acting_user=self.user,
            component=self.component,
            configuration={"workflow": {}},
            run=False,
        ).instance
        client = APIClient()
        client.force_authenticate(self.user)
        url = reverse("api:addon-preview", kwargs={"pk": addon.pk})
        for component in (
            {},
            {"component": None},
            {"component": 0},
            {"component": -1},
            {"component": "invalid"},
        ):
            with (
                self.subTest(component=component),
                patch.object(PreviewAddon, "preview") as preview,
            ):
                response = client.post(
                    url, {"workflow": {"edited": True}, **component}, format="json"
                )
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data["errors"][0]["attr"], "component")
                preview.assert_not_called()

    def test_preview_api_requires_explicit_workflow(self) -> None:
        addon = PreviewAddon.create(
            acting_user=self.user,
            component=self.component,
            configuration={"workflow": {}},
            run=False,
        ).instance
        client = APIClient()
        client.force_authenticate(self.user)
        url = reverse("api:addon-preview", kwargs={"pk": addon.pk})
        for configuration in ({}, {"workflow": {"saved": True}}):
            with (
                self.subTest(configuration=configuration),
                patch.object(PreviewAddon, "preview") as preview,
            ):
                Addon.objects.filter(pk=addon.pk).update(configuration=configuration)
                response = client.post(
                    url, {"component": self.component.pk}, format="json"
                )
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data["errors"][0]["attr"], "workflow")
                preview.assert_not_called()


class AddonScopeViewTests(TestAddonMixin, ViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_manager()

    def test_component_lists_inherited_addons_as_view_only(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])

        manual_addon = ManualResultAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        ).instance
        category_addon = NoOpAddon.create(
            acting_user=get_test_actor(self), category=category, run=False
        ).instance
        sitewide_addon = NoOpAddon.create(
            acting_user=get_test_actor(self), run=False
        ).instance

        response = self.client.get(reverse("addons", kwargs=self.kw_component))

        self.assertContains(response, "Manual result add-on")
        self.assertContains(response, "Test add-on")
        self.assertContains(response, "Project")
        self.assertContains(response, "Category")
        self.assertContains(response, "Site")
        self.assertContains(response, "badge addon-scope")
        self.assertContains(response, "Inherited from")
        self.assertNotContains(response, "Installed at the current scope.")
        self.assertContains(
            response, reverse("addon-detail", kwargs={"pk": manual_addon.pk})
        )
        self.assertNotContains(
            response, reverse("addon-logs", kwargs={"pk": manual_addon.pk})
        )
        self.assertNotContains(
            response, reverse("addon-detail", kwargs={"pk": sitewide_addon.pk})
        )
        self.assertNotContains(
            response, reverse("addon-components", kwargs={"pk": category_addon.pk})
        )
        self.assertContains(response, "Managed at a scope you do not have access to.")
        self.assertNotContains(response, "Run now")
        self.assertNotContains(response, "Uninstall")
        self.assertNotContains(response, "Configure")

    def test_inherited_addon_does_not_block_local_install(self) -> None:
        NoOpAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        )

        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": NoOpAddon.name, "form": "1"},
            follow=True,
        )

        self.assertContains(response, "Installed 2 add-ons")
        self.assertTrue(
            Addon.objects.filter(component=self.component, name=NoOpAddon.name).exists()
        )
        self.assertTrue(
            Addon.objects.filter(project=self.project, name=NoOpAddon.name).exists()
        )

    def test_component_repo_scope_addon_keeps_repository_badge(self) -> None:
        GitSquashAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"squash": "all"},
        )

        response = self.client.get(reverse("addons", kwargs=self.kw_component))

        self.assertContains(response, "Repository")

    def test_repository_addon_requires_repository_owner(self) -> None:
        linked = self.create_link_existing(name="Linked", slug="linked")
        self.assertFalse(DiscoveryAddon.can_install(component=linked))
        self.assertTrue(GitSquashAddon.can_process(component=linked))
        with self.assertRaises(ValidationError):
            DiscoveryAddon.create(
                acting_user=get_test_actor(self), component=linked, run=False
            )

        response = self.client.get(
            reverse("addons", kwargs={"path": linked.get_url_path()})
        )
        self.assertContains(response, "Component discovery")
        self.assertContains(response, "Open repository add-ons")
        self.assertContains(
            response,
            reverse("addons", kwargs={"path": self.component.get_url_path()}),
        )
        self.assertNotContains(response, 'data-addon="weblate.discovery.discovery"')

        response = self.client.post(
            reverse("addons", kwargs={"path": linked.get_url_path()}),
            {"name": DiscoveryAddon.name},
            follow=True,
        )
        self.assertContains(response, "Add-on cannot be installed")
        self.assertFalse(Addon.objects.filter(name=DiscoveryAddon.name).exists())

        api = APIClient()
        api.force_authenticate(self.user)
        response = api.post(
            reverse(
                "api:component-addons",
                kwargs={"project__slug": linked.project.slug, "slug": linked.slug},
            ),
            {"name": DiscoveryAddon.name, "configuration": {}},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("not compatible", str(response.data))
        self.assertFalse(Addon.objects.filter(name=DiscoveryAddon.name).exists())

        installed = DiscoveryAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        ).instance
        response = self.client.get(
            reverse("addons", kwargs={"path": linked.get_url_path()})
        )
        self.assertContains(response, "Inherited from")
        self.assertContains(response, str(self.component))
        self.assertContains(response, installed.get_absolute_url())

    def test_copy_component_addons_without_api(self) -> None:
        target = self.create_link_existing(name="Linked", slug="linked")
        NoOpAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        copy_component_addons(
            target,
            self.component,
            same_project_only=True,
            acting_user=get_test_actor(self),
        )

        self.assertTrue(
            Addon.objects.filter(component=target, name=NoOpAddon.name).exists()
        )

    def test_component_editor_can_install_discovery_without_project_edit(self) -> None:
        editor = create_another_user("-repository-editor")
        team = Group.objects.create(name="Repository editor")
        team.components.add(self.component)
        team.roles.add(Role.objects.get(name="Administration"))
        editor.groups.add(team)
        editor.clear_permissions_cache()
        self.assertTrue(editor.has_perm("component.edit", self.component))
        self.assertFalse(editor.has_perm("project.edit", self.project))
        self.client.force_login(editor)

        response = self.client.get(reverse("addons", kwargs=self.kw_component))

        self.assertContains(response, 'data-addon="weblate.discovery.discovery"')

    def test_inherited_repository_addon_hides_inaccessible_owner(self) -> None:
        downstream = self.create_project(name="Downstream", slug="downstream")
        linked = self.create_link_existing(
            name="Linked", slug="linked", project=downstream
        )
        addon = DiscoveryAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        ).instance
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        limited_user = create_another_user("-downstream")
        downstream.add_user(limited_user, "Administration")
        self.client.force_login(limited_user)

        response = self.client.get(
            reverse("addons", kwargs={"path": linked.get_url_path()})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Component discovery")
        self.assertContains(response, "Inherited from")
        self.assertContains(response, "a component you cannot access")
        self.assertNotContains(response, str(self.component))
        self.assertNotContains(response, addon.get_absolute_url())
        self.assertContains(response, "Open repository add-ons", count=0)
        self.assertContains(response, "Unavailable")

        response = self.client.post(
            reverse("addons", kwargs={"path": linked.get_url_path()}),
            {"name": DiscoveryAddon.name},
            follow=True,
        )
        self.assertContains(response, "Add-on cannot be installed")
        self.assertEqual(Addon.objects.filter(name=DiscoveryAddon.name).count(), 1)

    def test_repository_scope_addon_components_view(self) -> None:
        linked_component = self.create_link_existing(name="Linked", slug="linked")
        addon = GitSquashAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={"squash": "all"},
        ).instance

        response = self.client.get(reverse("addons", kwargs=self.kw_component))

        self.assertContains(response, reverse("addon-detail", kwargs={"pk": addon.pk}))
        self.assertNotContains(
            response, reverse("addon-components", kwargs={"pk": addon.pk})
        )

        response = self.client.get(reverse("addon-detail", kwargs={"pk": addon.pk}))
        self.assertContains(response, "Squash Git commits prior to pushing changes.")
        self.assertContains(
            response, reverse("addon-components", kwargs={"pk": addon.pk})
        )

        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["addon_page"], "components")
        self.assertContains(response, addon.get_absolute_url())
        self.assertContains(response, reverse("addon-logs", kwargs={"pk": addon.pk}))
        self.assertContains(
            response, reverse("addon-components", kwargs={"pk": addon.pk})
        )
        self.assertContains(response, 'aria-current="page"')
        components = {row["component"] for row in response.context["component_rows"]}
        self.assertEqual(components, {self.component, linked_component})

    def test_project_addon_components_view(self) -> None:
        self.create_ts(project=self.project, name="TS")
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        ).instance

        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "addons/addon_components.html")
        self.assertContains(response, self.component.name)
        self.assertContains(response, "Compatible")
        self.assertEqual(
            len(response.context["component_rows"]),
            self.project.component_set.count(),
        )

    def test_category_addon_components_view(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save(update_fields=["category"])
        outside_component = self.create_ts(project=self.project, name="Outside")
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), category=category, run=False
        ).instance

        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{self.component.get_absolute_url()}"')
        self.assertContains(response, f'href="{category.get_absolute_url()}"')
        components = {row["component"] for row in response.context["component_rows"]}
        self.assertIn(self.component, components)
        self.assertNotIn(outside_component, components)

    def test_addon_components_view_shows_incompatible_components(self) -> None:
        addon = create_test_addon(
            acting_user=get_test_actor(self), project=self.project, name=CrashAddon.name
        )

        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not compatible")

    def test_component_addon_components_view_not_available(self) -> None:
        addon = NoOpAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        ).instance

        detail_response = self.client.get(addon.get_absolute_url())
        self.assertNotContains(
            detail_response, reverse("addon-components", kwargs={"pk": addon.pk})
        )

        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))

        self.assertEqual(response.status_code, 404)

    def test_sitewide_addon_components_view_requires_management_access(self) -> None:
        addon = NoOpAddon.create(acting_user=get_test_actor(self), run=False).instance

        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))
        self.assertEqual(response.status_code, 403)

        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("addon-components", kwargs={"pk": addon.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.component.name)


class PropertiesAddonTest(ViewTestCase):
    def create_component(self):
        return self.create_java()

    def test_sort(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.assertTrue(PropertiesSortAddon.can_install(component=self.component))
        PropertiesSortAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.get_translation().commit_pending("test", None)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("java/swing_messages_cs.properties", commit)

    def test_sort_case_sensitive(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.assertTrue(PropertiesSortAddon.can_install(component=self.component))
        PropertiesSortAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={"case_sensitive": True},
        )
        self.get_translation().commit_pending("test", None)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("java/swing_messages_cs.properties", commit)

    def test_cleanup(self) -> None:
        self.assertTrue(CleanupAddon.can_install(component=self.component))
        init_rev = self.component.repository.last_revision
        addon = CleanupAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.assertNotEqual(init_rev, self.component.repository.last_revision)
        rev = self.component.repository.last_revision
        addon.post_update(self.component, "", False, [])
        self.assertEqual(rev, self.component.repository.last_revision)
        addon.post_update(self.component, "", False, [])
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("java/swing_messages_cs.properties", commit)
        self.component.do_reset()
        self.assertNotEqual(init_rev, self.component.repository.last_revision)
        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn("java/swing_messages_cs.properties", commit)
        self.assertIn("-state=Stale", commit)


class ResetAddonTest(ComponentTestCase):
    def create_component(self):
        project = self.create_project(name="Sandbox", slug="sandbox")
        return self.create_po_new_base(project=project)

    def test_can_install(self) -> None:
        self.assertTrue(ResetAddon.can_install(component=self.component))
        other = self.create_po_new_base(
            project=self.create_project(name="Regular", slug="regular")
        )
        self.assertFalse(ResetAddon.can_install(component=other))

    def test_daily(self) -> None:
        addon = ResetAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        actors = []
        with (
            acting_user_context(self.user),
            patch.object(
                Component,
                "do_reset",
                autospec=True,
                side_effect=lambda _component: actors.append(get_acting_user()),
            ) as mocked_reset,
        ):
            daily_addons(modulo=False)
            self.assertEqual(get_acting_user(), self.user)

        mocked_reset.assert_called_once_with(self.component)
        self.assertEqual(actors, [addon.user])

    def test_daily_reset_history(self) -> None:
        addon = ResetAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )

        with acting_user_context(None):
            daily_addons(modulo=False)
            self.assertIsNone(get_acting_user())

        change = self.component.change_set.get(action=ActionEvents.RESET)
        self.assertEqual(change.user, addon.user)
        activity = AddonActivityLog.objects.get(
            addon=addon.instance, event=AddonEvent.EVENT_DAILY
        )
        self.assertEqual(activity.status, AddonActivityLog.Status.SUCCESS)


class CommandTest(ComponentTestCase):
    """Test for management commands."""

    def test_install_requires_actor(self) -> None:
        for options in ({}, {"user": "missing-actor"}):
            with self.subTest(options=options), self.assertRaises(CommandError):
                call_command(
                    "install_addon", "--all", addon="weblate.gettext.mo", **options
                )
        self.assertFalse(Addon.objects.filter(component=self.component).exists())

    def test_list_addons(self) -> None:
        output = StringIO()
        with patch(
            "weblate.addons.forms.get_component_detected_discovery_presets"
        ) as mocked:
            call_command("list_addons", stdout=output)
        generated = output.getvalue()
        self.assertIn("msgmerge", generated)
        self.assertNotIn("Guided preset", generated)
        self.assertIn(
            str(AutoAddonForm.base_fields["component"].help_text),
            generated,
        )
        # Hidden fields such as DiscoveryForm.confirm (HiddenInput) should not be documented
        self.assertNotIn("confirm", generated)
        self.assertNotIn("Update PO files using msgmerge", generated)
        mocked.assert_not_called()

    def test_install_not_supported(self) -> None:
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--addon",
            "weblate.flags.same_edit",
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Can not install on Test/Test", output.getvalue())

    def test_install_no_form(self) -> None:
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--addon",
            "weblate.gettext.msgmerge",
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Successfully installed on Test/Test", output.getvalue())

    def test_install_missing_form(self) -> None:
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--addon",
            "weblate.gettext.mo",
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Successfully installed on Test/Test", output.getvalue())

    def test_install_form(self) -> None:
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--addon",
            "weblate.gettext.mo",
            "--configuration",
            '{"fuzzy":true}',
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Successfully installed on Test/Test", output.getvalue())
        # Test when component is None
        addon_count = Addon.objects.filter_sitewide()
        self.assertEqual(addon_count.count(), 0)
        addon = Addon.objects.get(component=self.component)
        self.assertEqual(addon.configuration, {"fuzzy": True})
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--addon",
            "weblate.gettext.mo",
            "--configuration",
            '{"fuzzy":false}',
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Already installed on Test/Test", output.getvalue())
        addon = Addon.objects.get(component=self.component)
        self.assertEqual(addon.configuration, {"fuzzy": True})
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--update",
            "--addon",
            "weblate.gettext.mo",
            "--configuration",
            '{"fuzzy":false}',
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Successfully updated on Test/Test", output.getvalue())
        addon = Addon.objects.get(component=self.component)
        self.assertEqual(addon.configuration, {"fuzzy": False})
        self.assertFalse(
            self.component.change_set.filter(
                action__in=(ActionEvents.ADDON_CREATE, ActionEvents.ADDON_CHANGE)
            )
            .exclude(user=get_test_actor(self))
            .exists()
        )

    def test_install_addon_wrong(self) -> None:
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "install_addon",
                "--all",
                "--addon",
                "weblate.gettext.nonexisting",
                "--configuration",
                '{"width":77}',
                user=get_test_actor(self).username,
            )
        with self.assertRaises(CommandError):
            call_command(
                "install_addon",
                "--all",
                "--addon",
                "weblate.gettext.mo",
                "--configuration",
                "{",
                user=get_test_actor(self).username,
            )
        with self.assertRaises(CommandError):
            call_command(
                "install_addon",
                "--all",
                "--addon",
                "weblate.cdn.cdnjs",
                "--configuration",
                "{}",
                stdout=output,
                user=get_test_actor(self).username,
            )
        with self.assertRaises(CommandError):
            call_command(
                "install_addon",
                "--all",
                "--addon",
                "weblate.cdn.cdnjs",
                "--configuration",
                '{"width":-65535}',
                stderr=output,
                user=get_test_actor(self).username,
            )

    def test_install_pseudolocale(self) -> None:
        output = StringIO()
        call_command(
            "install_addon",
            "--all",
            "--addon",
            "weblate.generate.pseudolocale",
            "--configuration",
            json.dumps(
                {
                    "target": self.translation.id,
                    "source": self.component.source_translation.id,
                }
            ),
            stdout=output,
            stderr=output,
            user=get_test_actor(self).username,
        )
        self.assertIn("Successfully installed on Test/Test", output.getvalue())


class DiscoveryTest(ReusableViewTestCase):
    def prepare_linked_translation_update(self) -> tuple[Component, Component]:
        with self.captureOnCommitCallbacks(execute=True):
            DiscoveryAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                configuration={
                    "file_format": "po",
                    "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                    "name_template": "{{ component|title }}",
                    "language_regex": "^(?!xx).+$",
                    "base_file_template": "",
                    "remove": True,
                },
            )
        self.component.store_local_revision()
        self.component.create_translations(force=True)

        owner = Component.objects.get(pk=self.component.pk)
        child = owner.component_set.get(filemask="po-mono/*.po")
        translation = child.translation_set.get(language_code="cs")
        self.assertEqual(
            child.processed_revision, child.versioned_revision(owner.local_revision)
        )
        with tempfile.TemporaryDirectory() as workdir:
            upstream = GitRepository.clone(
                self.format_test_repo_url(self.git_repo_path), workdir, owner.branch
            )
            filename = translation.filename
            with Path(workdir, filename).open("a", encoding="utf-8") as handle:
                handle.write(
                    '\nmsgid "New linked source"\nmsgstr "New linked target"\n'
                )
            with upstream.lock:
                upstream.commit(
                    "Update linked translation",
                    "Test <test@example.com>",
                    timezone.now(),
                    [filename],
                )
                upstream.push("")
        return owner, child

    def assert_linked_translation_updated(
        self, owner: Component, child: Component
    ) -> None:
        child.refresh_from_db()
        revision = owner.repository.last_revision
        self.assertEqual(child.local_revision, revision)
        self.assertEqual(child.processed_revision, child.versioned_revision(revision))
        unit = child.translation_set.get(language_code="cs").unit_set.get(
            source="New linked source"
        )
        self.assertEqual(unit.target, "New linked target")

    def test_pull_imports_changed_discovered_component(self) -> None:
        owner, child = self.prepare_linked_translation_update()
        self.assertTrue(owner.do_update())
        self.assert_linked_translation_updated(owner, child)

    def test_pull_recovers_skipped_discovered_component(self) -> None:
        owner, child = self.prepare_linked_translation_update()
        previous_revision = child.processed_revision
        with patch.object(owner, "finish_update"):
            self.assertTrue(owner.do_update())

        # Simulate the former behavior where the owner completed the import and
        # left the linked component on its previous processed revision.
        revision = owner.repository.last_revision
        Component.objects.filter(pk=owner.pk).update(
            processed_revision=owner.versioned_revision(revision)
        )
        owner = Component.objects.get(pk=owner.pk)
        child.refresh_from_db()
        self.assertEqual(child.local_revision, revision)
        self.assertEqual(child.processed_revision, previous_revision)
        self.assertFalse(
            child.translation_set.get(language_code="cs")
            .unit_set.filter(source="New linked source")
            .exists()
        )

        with patch.object(owner, "push_if_needed") as push:
            self.assertTrue(owner.do_update())
        push.assert_not_called()
        self.assert_linked_translation_updated(owner, child)

        with self.assertNumQueries(1):
            self.assertFalse(owner.needs_branch_update_scan())

        with patch.object(owner, "finish_update") as finish_update:
            self.assertTrue(owner.do_update())
        finish_update.assert_not_called()

    def test_template_failure_is_reported(self) -> None:
        addon = DiscoveryAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "file_format": "po",
                "match": r"(?P<language>[^/]*)\.po",
                "name_template": "{% invalid %}",
                "language_regex": ".*",
                "remove": True,
            },
        )
        discovery = addon.get_discovery(self.component)
        discovery.__dict__["repository_paths"] = ["cs.po"]
        with patch.object(addon, "get_discovery", return_value=discovery):
            outcome = addon.post_update(self.component, "", False, [])
        self.assertEqual(
            outcome, AddonEventOutcome.error(result=DISCOVERY_TEMPLATE_ERROR)
        )

    def test_limit_failure_is_reported(self) -> None:
        addon = DiscoveryAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": "{{ component|title }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "remove": True,
            },
        )
        discovery = MagicMock()
        discovery.limit_exceeded = True
        with patch.object(addon, "get_discovery", return_value=discovery):
            outcome = addon.post_update(self.component, "", False, [])

        self.assertEqual(
            outcome,
            AddonEventOutcome.error(result=DISCOVERY_LIMIT_ERROR),
        )

    def test_creation(self) -> None:
        link = self.component.get_repo_link_url()
        self.assertEqual(Component.objects.filter(repo=link).count(), 0)
        with (
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
        ):
            addon = DiscoveryAddon.create(
                acting_user=get_test_actor(self),
                component=self.component,
                configuration={
                    "file_format": "po",
                    "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                    "name_template": "{{ component|title }}",
                    "language_regex": "^(?!xx).+$",
                    "base_file_template": "",
                    "remove": True,
                },
            )
        self.assertEqual(Component.objects.filter(repo=link).count(), 4)
        self.assertEqual(addon.user.username, "addon:discovery")
        history = Change.objects.filter(
            component__repo=link,
            action__in=(ActionEvents.CREATE_COMPONENT, ActionEvents.ADDON_CREATE),
        )
        self.assertTrue(history.exists())
        self.assertFalse(history.exclude(user=addon.user).exists())
        with (
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
        ):
            addon.post_update(self.component, "", False, [])
        self.assertEqual(Component.objects.filter(repo=link).count(), 4)

    def test_format_preview_and_exclusion(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        data = {
            "name": "weblate.discovery.discovery",
            "form": "1",
            "file_format": "po",
            "discovery_method": "format",
            "include": ".*/.*",
            "exclude": r"po-mono/\*\.po",
            "name_template": "{{ directory }}",
        }
        scan = DiscoveryResults(
            [
                DiscoveryResult({"file_format": "po", "filemask": mask})
                for mask in ("second-po/*.po", "po-mono/*.po")
            ]
        )
        url = reverse("addons", kwargs=self.kw_component)
        with patch("weblate.trans.discovery.discover", return_value=scan):
            response = self.client.post(url, data, follow=True)
            self.assertContains(response, 'data-exclude-path="second-po/*.po"')
            self.assertContains(response, "Excluded paths and matching expressions")
            self.assertContains(
                response, "Automatically discover new components of this file format."
            )
            self.assertContains(response, 'id="id_confirm"')
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(url, {**data, "confirm": "on"}, follow=True)
        addon = self.component.addon_set.get(name=data["name"])
        self.assertEqual(addon.configuration["exclude"], data["exclude"])
        self.assertEqual(addon.configuration["discovery_method"], "format")
        self.assertEqual(
            set(self.component.linked_children.values_list("filemask", flat=True)),
            {"second-po/*.po"},
        )

    def test_form(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        # Missing params
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.discovery.discovery", "form": "1"},
            follow=True,
        )
        self.assertNotContains(response, "Please review and confirm")
        # Wrong params
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.discovery.discovery",
                "name_template": "xxx",
                "form": "1",
            },
            follow=True,
        )
        self.assertContains(response, "This template must include component markup.")
        # Missing variable
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.discovery.discovery",
                "form": "1",
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": "{{ component|title }}.{{ ext }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "remove": True,
            },
            follow=True,
        )
        self.assertContains(response, "Undefined variable: &quot;ext&quot;")
        # Correct params for confirmation
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.discovery.discovery",
                "form": "1",
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.(?P<ext>po)",
                "name_template": "{{ component|title }}.{{ ext }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "remove": True,
            },
            follow=True,
        )
        self.assertContains(response, "Please review and confirm")
        content = response.content.decode()
        self.assertLess(
            content.index("po-mono/cs.po"),
            content.index("po-mono/de.po"),
        )
        self.assertLess(
            content.index("po-mono/de.po"),
            content.index("po-mono/en.po"),
        )
        self.assertLess(
            content.index("po-mono/en.po"),
            content.index("po-mono/it.po"),
        )
        # Discovery preview error
        with patch(
            "weblate.trans.discovery.regex_match",
            side_effect=TimeoutError,
        ):
            response = self.client.post(
                reverse("addons", kwargs=self.kw_component),
                {
                    "name": "weblate.discovery.discovery",
                    "form": "1",
                    "file_format": "po",
                    "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                    "name_template": "{{ component|title }}",
                    "language_regex": "^(?!xx).+$",
                    "base_file_template": "",
                    "remove": True,
                },
                follow=True,
            )
        self.assertContains(
            response,
            "The regular expression used to match discovered files is too complex and took too long to evaluate.",
        )
        # Confirmation
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            response = self.client.post(
                reverse("addons", kwargs=self.kw_component),
                {
                    "name": "weblate.discovery.discovery",
                    "form": "1",
                    "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.(?P<ext>po)",
                    "file_format": "po",
                    "name_template": "{{ component|title }}.{{ ext }}",
                    "language_regex": "^(?!xx).+$",
                    "base_file_template": "",
                    "remove": True,
                    "confirm": True,
                },
                follow=True,
            )
        self.assertContains(response, "Installed 1 add-on")

    def test_form_requires_component_template_markup(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": "{{ language }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "remove": True,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["name_template"],
            ["This template must include {{ component }}."],
        )

    def test_form_requires_component_markup_for_monolingual_paths(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po-mono",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": "{{ component }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "{{ language }}.pot",
                "new_base_template": "{{ language }}.pot",
                "intermediate_template": "{{ language }}.po",
                "remove": True,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        self.assertFalse(form.is_valid())
        self.assertIn(
            "This template must include {{ component }}.",
            form.errors["base_file_template"],
        )
        self.assertEqual(
            form.errors["new_base_template"],
            ["This template must include {{ component }}."],
        )
        self.assertEqual(
            form.errors["intermediate_template"],
            ["This template must include {{ component }}."],
        )

    def test_form_accepts_component_templates_with_colliding_probe_values(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": "{{ component|last }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "remove": True,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        self.assertTrue(form.is_valid(), form.errors)

    def test_form_rejects_empty_render_without_component_markup(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": '{{ language|slice:":0" }}',
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "remove": True,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["name_template"],
            ["This template must include {{ component }}."],
        )

    def test_form_match_help_text(self) -> None:
        form = DiscoveryAddon.get_add_form(self.user, component=self.component)
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        help_text = str(form.fields["match"].help_text)
        self.assertEqual(
            help_text,
            "The regular expression must define a named group for component. "
            "Also define a named group for language when matching translation files. "
            "When the file mask is set, omit language and match the "
            "monolingual base or new base file instead. "
            "An optional category named group places newly discovered "
            "components into that category path.",
        )

    def test_form_filemask_template_requires_new_base(self) -> None:
        data = {
            "file_format": "po",
            "match": r"locale/(?P<component>[^/]+)\.pot",
            "name_template": "{{ component }}",
            "language_regex": "^[^.]+$",
            "base_file_template": "",
            "new_base_template": "",
            "intermediate_template": "",
            "filemask_template": "locale/{{ component }}.po",
            "remove": False,
            "confirm": True,
        }
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data=data,
        )
        self.assertIsNotNone(form)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["new_base_template"],
            [
                "Define the base file for new translations when creating components from a template."
            ],
        )
        self.assertEqual(
            form.errors["filemask_template"],
            ["The file mask must include a language wildcard (*)."],
        )

    def test_form_classic_mode_requires_language_group(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"locale/(?P<component>[^/]+)\.pot",
                "name_template": "{{ component }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "filemask_template": "",
                "remove": False,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["match"],
            [
                (
                    'Regular expression is missing named group "language", '
                    "the simplest way to define it is (?P<language>.*)."
                ),
            ],
        )

    def test_form_whitespace_filemask_template_uses_classic_mode(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"locale/(?P<component>[^/]+)\.pot",
                "name_template": "{{ component }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "filemask_template": "   ",
                "remove": False,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["match"],
            [
                (
                    'Regular expression is missing named group "language", '
                    "the simplest way to define it is (?P<language>.*)."
                ),
            ],
        )

    def test_form_create_from_template_requires_wildcard(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"locale/(?P<component>[^/]+)\.pot",
                "name_template": "{{ component }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "locale/{{ component }}.pot",
                "intermediate_template": "",
                "filemask_template": "locale/{{ component }}.po",
                "remove": False,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["filemask_template"],
            ["The file mask must include a language wildcard (*)."],
        )

    def test_form_create_from_template_rejects_language_group(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"locale/(?P<language>[^/]+)/(?P<component>[^/]+)\.po",
                "name_template": "{{ component }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "locale/{{ component }}.pot",
                "intermediate_template": "",
                "filemask_template": "locale/*/{{ component }}.po",
                "remove": False,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form, "Expected discovery form to be created")
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["match"],
            [
                "Omit the language named group when creating components from a monolingual base or new base file."
            ],
        )

    def test_form_create_from_template_rejects_unknown_match_groups(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"locale/(?P<component>[^/]+)\.pot",
                "name_template": "{{ component }}.{{ extension }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "locale/{{ component }}.pot",
                "intermediate_template": "",
                "filemask_template": "locale/*/{{ component }}.po",
                "remove": False,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form, "Expected discovery form to be created")
        self.assertFalse(form.is_valid())
        self.assertTrue(form.errors["name_template"])

    def test_form_create_from_template_accepts_valid_configuration(self) -> None:
        pot_dir = Path(self.component.full_path) / "locale"
        pot_dir.mkdir(exist_ok=True)
        shutil.copy(
            os.path.join(TEST_DATA, "hello.pot"),
            pot_dir / "hello.pot",
        )
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"locale/(?P<component>[^/]+)\.pot",
                "name_template": "{{ component }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "locale/{{ component }}.pot",
                "intermediate_template": "",
                "filemask_template": "locale/*/{{ component }}.po",
                "remove": False,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form, "Expected discovery form to be created")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["filemask_template"],
            "locale/*/{{ component }}.po",
        )
        serialized = form.serialize_form()
        self.assertEqual(
            serialized["filemask_template"],
            "locale/*/{{ component }}.po",
        )
        self.assertNotIn("create_from_template", serialized)

    def test_ui_presets_are_not_part_of_form_configuration(self) -> None:
        form = DiscoveryAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "file_format": "po",
                "match": r"(?:(?P<path>.*/))?(?P<component>.+?)_(?P<language>[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]+)*)\.(?P<extension>[^/.]+)",
                "name_template": "{{ component }}",
                "language_regex": "^[^.]+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "remove": True,
                "confirm": True,
            },
        )
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("preset", form.fields)

        instance = form.save()
        self.assertEqual(
            instance.configuration["match"],
            r"(?:(?P<path>.*/))?(?P<component>.+?)_(?P<language>[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]+)*)\.(?P<extension>[^/.]+)",
        )
        self.assertNotIn("preset", instance.configuration)

    def test_discovery_page_renders_ui_presets(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        with patch(
            "weblate.addons.forms.get_component_detected_discovery_presets",
            return_value=DetectedDiscoveryPresets(),
        ) as mocked:
            response = self.client.post(
                reverse("addons", kwargs=self.kw_component),
                {"name": "weblate.discovery.discovery"},
                follow=True,
            )
        self.assertNotContains(response, 'id="addon-ui-preset"')
        self.assertContains(response, "Guided presets")
        self.assertContains(response, "Generic presets")
        self.assertContains(response, 'id="addon-discovery-presets"')
        self.assertContains(response, "row row-cols-1 row-cols-lg-2 g-3")
        self.assertContains(response, 'class="card h-100"')
        self.assertContains(
            response,
            'data-bs-target="#addon-discovery-section-generic"',
        )
        self.assertContains(response, 'data-addon-discovery-preset="filename-language"')
        self.assertContains(response, "Filename-based language variants")
        self.assertContains(response, "format not preset")
        self.assertContains(response, "Java Properties")
        self.assertContains(response, "no monolingual base")
        self.assertContains(response, "addon-ui-presets")
        self.assertNotContains(response, 'id="addon-discovery-feedback"')
        content = response.content.decode()
        self.assertRegex(
            content,
            re.compile(
                r'id="addon-discovery-section-generic"\s+'
                r'class="accordion-collapse collapse show"',
            ),
        )
        self.assertNotContains(response, 'id="addon-discovery-section-detected"')
        mocked.assert_called_once_with(self.component)

    def test_discovery_page_warns_about_incomplete_presets(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        discovered = [
            DiscoveryResult({"file_format": "po", "filemask": "first/*.po"}),
            DiscoveryResult({"file_format": "po", "filemask": "second/*.po"}),
        ]
        warning = "Translation discovery reached a resource limit."
        for results in ([], discovered):
            for truncated in (False, True):
                with (
                    self.subTest(results=results, truncated=truncated),
                    patch(
                        "weblate.trans.discovery.discover",
                        return_value=DiscoveryResults(
                            results,
                            limit_reasons=[DiscoveryLimit.RESULTS] if truncated else [],
                        ),
                    ) as mocked,
                ):
                    response = self.client.post(
                        reverse("addons", kwargs=self.kw_component),
                        {"name": "weblate.discovery.discovery"},
                        follow=True,
                    )
                    if truncated:
                        self.assertContains(response, warning, count=1)
                    else:
                        self.assertNotContains(response, warning)
                    self.assertContains(response, "Generic presets")
                    if results:
                        self.assertContains(
                            response, 'data-addon-discovery-preset="detected-1"'
                        )
                    self.assertEqual(mocked.call_count, 1 if results else 2)

    def test_discovery_page_warns_about_preset_analysis_limit(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        results = DiscoveryResults(
            [DiscoveryResult({"file_format": "po", "filemask": f"{'long' * 128}/*.po"})]
        )
        with patch("weblate.trans.discovery.discover", return_value=results):
            response = self.client.post(
                reverse("addons", kwargs=self.kw_component),
                {"name": "weblate.discovery.discovery"},
                follow=True,
            )

        self.assertContains(
            response, "Translation discovery reached a resource limit.", count=1
        )
        self.assertContains(response, "Generic presets")

    def test_discovery_page_renders_detected_ui_presets(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        detected: list[DetectedDiscoveryPreset] = [
            {
                "examples": (
                    "weblate/locale/*/LC_MESSAGES/django.po",
                    "weblate/locale/*/LC_MESSAGES/djangojs.po",
                ),
                "values": {
                    "match": r"weblate/locale/(?P<language>[^/.]*)/LC_MESSAGES/(?P<component>[^/]*)\.po",
                    "file_format": "po",
                    "name_template": "{{ component }}",
                    "language_regex": "^[^.]+$",
                    "base_file_template": "",
                    "new_base_template": "",
                    "intermediate_template": "",
                    "filemask_template": "",
                },
            }
        ]
        with patch(
            "weblate.addons.forms.get_component_detected_discovery_presets",
            return_value=DetectedDiscoveryPresets(presets=detected),
        ) as mocked:
            response = self.client.post(
                reverse("addons", kwargs=self.kw_component),
                {"name": "weblate.discovery.discovery"},
                follow=True,
            )

        self.assertContains(response, "Detected from repository")
        self.assertContains(
            response,
            'data-addon-discovery-preset="detected-1"',
        )
        self.assertContains(response, 'id="addon-discovery-presets"')
        self.assertContains(
            response,
            'data-bs-target="#addon-discovery-section-detected"',
        )
        self.assertContains(
            response,
            'data-bs-target="#addon-discovery-section-generic"',
        )
        self.assertContains(
            response,
            "weblate/locale/*/LC_MESSAGES/*.po",
        )
        self.assertContains(response, "gettext PO file")
        self.assertContains(response, "no monolingual base")
        self.assertContains(
            response,
            "One folder per language",
        )
        content = response.content.decode()
        self.assertLess(
            content.index("Detected from repository"),
            content.index("Generic presets"),
        )
        self.assertRegex(
            content,
            re.compile(
                r'id="addon-discovery-section-detected"\s+'
                r'class="accordion-collapse collapse show"',
            ),
        )
        self.assertRegex(
            content,
            re.compile(
                r'id="addon-discovery-section-generic"\s+'
                r'class="accordion-collapse collapse"',
            ),
        )
        self.assertNotContains(response, "Prefills component discovery")
        mocked.assert_called_once_with(self.component)

    def test_render_detected_ui_preset_uses_component_wildcard_in_filename(
        self,
    ) -> None:
        form = DiscoveryAddon.get_add_form(self.user, component=self.component)
        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        form = cast("DiscoveryForm", form)

        rendered = form.render_detected_ui_preset(
            {
                "examples": (
                    "docs/news_*.md",
                    "docs/guide_*.md",
                ),
                "values": {
                    "match": r"docs/(?P<component>[^/]*)_(?P<language>[^/.]*)\.md",
                    "file_format": "markdown",
                    "name_template": "{{ component }}",
                    "language_regex": "^[^.]+$",
                    "base_file_template": "docs/{{ component }}.md",
                    "new_base_template": "",
                    "intermediate_template": "",
                    "filemask_template": "",
                },
            },
            1,
        )

        self.assertEqual(
            rendered["label"],
            "Detected: docs/*_*.md [Markdown file; monolingual base: docs/*.md]",
        )
        self.assertEqual(rendered["file_format_label"], "Markdown file")
        self.assertEqual(rendered["base_file_label"], "monolingual base: docs/*.md")
        self.assertEqual(rendered["description"], "")
        self.assertEqual(rendered["examples"], ())

    def test_get_ui_presets_lists_detected_before_generic_presets(self) -> None:
        with patch(
            "weblate.addons.forms.get_component_detected_discovery_presets",
            return_value=DetectedDiscoveryPresets(
                presets=[
                    {
                        "examples": ("docs/news_*.md", "docs/guide_*.md"),
                        "values": {
                            "match": r"docs/(?P<component>[^/]*)_(?P<language>[^/.]*)\.md",
                            "file_format": "markdown",
                            "name_template": "{{ component }}",
                            "language_regex": "^[^.]+$",
                            "base_file_template": "",
                            "new_base_template": "",
                            "intermediate_template": "",
                            "filemask_template": "",
                        },
                    }
                ]
            ),
        ):
            form = DiscoveryAddon.get_add_form(self.user, component=self.component)
            self.assertIsNotNone(form)
            if form is None:
                self.fail("Expected discovery form to be created")
            form = cast("DiscoveryForm", form)
            presets = form.get_ui_presets()

        self.assertEqual(
            presets[0]["label"],
            "Detected: docs/*_*.md [Markdown file; no monolingual base]",
        )
        self.assertEqual(
            presets[1]["label"],
            "Generic preset: One folder per language [gettext PO file; no monolingual base]",
        )

    def test_ui_presets_are_not_shown_when_editing_existing_addon(
        self,
    ) -> None:
        self.user.is_superuser = True
        self.user.save()
        addon = DiscoveryAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "file_format": "po",
                "match": r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                "name_template": "{{ component|title }}",
                "language_regex": "^(?!xx).+$",
                "base_file_template": "",
                "new_base_template": "",
                "intermediate_template": "",
                "remove": True,
            },
            run=False,
        )
        with patch(
            "weblate.addons.forms.get_component_detected_discovery_presets"
        ) as mocked:
            form = addon.get_settings_form(self.user)

        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected discovery form to be created")
        form = cast("DiscoveryForm", form)
        self.assertEqual(form.detected_ui_presets, [])
        self.assertEqual(form.generic_ui_presets, [])
        self.assertEqual(form.guided_presets, [])
        self.assertEqual(form.guided_preset_sections, [])
        mocked.assert_not_called()

        response = self.client.get(
            reverse("addon-detail", kwargs={"pk": addon.instance.pk})
        )
        self.assertNotContains(response, "Guided presets")
        self.assertNotContains(response, 'id="addon-discovery-presets"')
        self.assertNotContains(response, "addon-ui-presets")

    def test_detected_ui_presets_skip_builtin_equivalent_matches(self) -> None:
        detected: list[DetectedDiscoveryPreset] = [
            {
                "examples": ("*/application.po", "*/other.po"),
                "values": {
                    "match": r"(?P<language>[^/.]*)/(?P<component>[^/]*)\.po",
                    "file_format": "po",
                    "name_template": "{{ component }}",
                    "language_regex": "^[^.]+$",
                    "base_file_template": "",
                    "new_base_template": "",
                    "intermediate_template": "",
                    "filemask_template": "",
                },
            }
        ]
        with patch(
            "weblate.addons.forms.get_component_detected_discovery_presets",
            return_value=DetectedDiscoveryPresets(presets=detected),
        ):
            form = DiscoveryAddon.get_add_form(self.user, component=self.component)
            self.assertIsNotNone(form)
            if form is None:
                self.fail("Expected discovery form to be created")
            form = cast("DiscoveryForm", form)
            presets = form.detected_ui_presets

        self.assertEqual(presets, [])

    def test_discovery_ui_presets_include_multiple_paths_template(self) -> None:
        presets = DiscoveryForm.get_builtin_ui_presets()
        multiple_paths = next(
            preset for preset in presets if preset["id"] == "multiple-paths"
        )
        self.assertEqual(
            multiple_paths["values"]["name_template"],
            "{{ originalHierarchy }}: {{ component }}",
        )

    def test_discovery_ui_presets_include_filename_language_file_format_clear(
        self,
    ) -> None:
        presets = DiscoveryForm.get_builtin_ui_presets()
        folder = next(
            preset for preset in presets if preset["id"] == "folder-per-language"
        )
        split_android = next(
            preset for preset in presets if preset["id"] == "split-android-strings"
        )
        filename_language = next(
            preset for preset in presets if preset["id"] == "filename-language"
        )

        self.assertEqual(folder["values"]["file_format"], "po")
        self.assertEqual(split_android["values"]["file_format"], "aresource")
        self.assertIn("file_format", filename_language["values"])
        self.assertEqual(filename_language["values"]["file_format"], "")

    def test_discovery_ui_presets_clear_filemask_template(self) -> None:
        presets = DiscoveryForm.get_builtin_ui_presets()
        for preset in presets:
            self.assertEqual(preset["values"]["filemask_template"], "")


class ScriptsTest(TestAddonMixin, ComponentTestCase):
    def test_failed_script_alert_omits_process_details(self) -> None:
        addon = ExamplePreAddon.create(
            acting_user=get_test_actor(self), component=self.component, run=False
        )
        with patch(
            "weblate.addons.base.subprocess.check_output",
            side_effect=subprocess.CalledProcessError(
                7, ["/private/bin/script"], output="/private/data"
            ),
        ):
            addon.pre_commit(self.get_translation(), "", True)
        alert = self.component.alert_set.get(name="AddonScriptError")
        self.assertEqual(
            alert.details["occurrences"][0]["error"], "Command exited with status 7"
        )
        self.assertNotIn("/private", str(alert.details))
        self.assertNotIn(self.component.full_path, str(alert.details))

    def test_example_pre(self) -> None:
        self.assertTrue(ExamplePreAddon.can_install(component=self.component))
        translation = self.get_translation()
        addon = ExamplePreAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        addon.pre_commit(translation, "", True)
        self.assertIn(
            os.path.join(
                self.component.full_path, f"po/{translation.language_code}.po"
            ),
            translation.addon_commit_files,
        )


class LanguageConsistencyTest(ComponentTestCase):
    CREATE_GLOSSARIES: bool = True

    def get_preview_addon(self, **kwargs) -> LanguageConsistencyAddon:
        return LanguageConsistencyAddon(
            LanguageConsistencyAddon.create_object(**kwargs)
        )

    def test_consistency_cannot_install_on_component(self) -> None:
        self.assertFalse(LanguageConsistencyAddon.can_install(component=self.component))

    def test_consistency_can_install_on_project(self) -> None:
        self.assertTrue(LanguageConsistencyAddon.can_install(project=self.project))

    def test_consistency_can_install_sitewide(self) -> None:
        self.assertTrue(LanguageConsistencyAddon.can_install())

    def test_consistency_preview_empty(self) -> None:
        preview = self.get_preview_addon(
            project=self.project
        ).get_installation_preview()

        self.assertEqual(preview.component_count, 0)
        self.assertEqual(preview.action_count, 0)
        self.assertEqual(preview.failure_count, 0)

    def test_consistency_installation_reports_busy_checkout(self) -> None:
        self.make_manager()
        self.client.force_login(self.user)
        error = WeblateLockTimeoutError(
            "repository locked", lock=self.component.repository.lock.lock_object
        )
        with patch.object(
            LanguageConsistencyAddon, "get_installation_preview", side_effect=error
        ):
            response = self.client.post(
                reverse("addons", kwargs={"path": self.project.get_url_path()}),
                {"name": LanguageConsistencyAddon.name},
            )

        self.assertContains(
            response, "Could not obtain the repository lock", status_code=423
        )

    def test_consistency_preview_lists_actions(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        restricted = self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )
        restricted.restricted = True
        restricted.save(update_fields=["restricted"])

        preview = self.get_preview_addon(
            project=self.project
        ).get_installation_preview()

        self.assertEqual(preview.component_count, 1)
        self.assertEqual(preview.action_count, 2)
        self.assertEqual(preview.failure_count, 0)
        self.assertEqual(preview.components[0].component.name, "TS")
        self.assertEqual(
            [
                (item.language.code, item.filename)
                for item in preview.components[0].actions
            ],
            [("de", "ts/de.ts"), ("it", "ts/it.ts")],
        )

    def test_consistency_preview_lists_failures(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        component = self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )
        component.language_regex = "^it$"
        component.save(update_fields=["language_regex"])

        preview = self.get_preview_addon(
            project=self.project
        ).get_installation_preview()

        self.assertEqual(preview.component_count, 1)
        self.assertEqual(preview.action_count, 1)
        self.assertEqual(preview.failure_count, 1)
        self.assertEqual(
            [
                (item.language.code, item.filename)
                for item in preview.components[0].actions
            ],
            [("it", "ts/it.ts")],
        )
        self.assertEqual(preview.components[0].failures[0].language.code, "de")
        self.assertEqual(
            preview.components[0].failures[0].reason,
            "The given language is filtered by the language filter.",
        )

    def test_consistency_preview_is_truncated(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        self.create_ts(
            name="TS",
            slug="ts",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )
        self.create_ts(
            name="TS 2",
            slug="ts-2",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )

        with (
            patch.object(LanguageConsistencyAddon, "preview_component_limit", 20),
            patch.object(LanguageConsistencyAddon, "preview_entry_limit", 2),
        ):
            preview = self.get_preview_addon(
                project=self.project
            ).get_installation_preview()

        self.assertEqual(preview.component_count, 1)
        self.assertEqual(preview.entry_count, 2)
        self.assertTrue(preview.is_truncated)

    def test_consistency_sitewide_preview_stops_after_project_limit(self) -> None:
        for index in range(3):
            self.create_ts(
                name=f"TS {index}",
                slug=f"ts-{index}",
                project=self.create_project(
                    slug=f"project-{index}", name=f"Project {index}"
                ),
            )

        with patch.object(LanguageConsistencyAddon, "preview_project_limit", 2):
            preview = self.get_preview_addon().get_installation_preview()

        self.assertEqual(preview.component_count, 0)
        self.assertEqual(preview.entry_count, 0)
        self.assertTrue(preview.is_truncated)

    def test_consistency_sitewide_preview_builds_language_cache_once(self) -> None:
        for index in range(2):
            self.create_ts(
                name=f"TS {index}",
                slug=f"ts-cache-{index}",
                project=self.create_project(
                    slug=f"project-cache-{index}", name=f"Project cache {index}"
                ),
            )

        with patch(
            "weblate.addons.consistency.Language.objects.build_fuzzy_get_cache",
            wraps=Language.objects.build_fuzzy_get_cache,
        ) as build_cache:
            self.get_preview_addon().get_installation_preview()

        self.assertEqual(build_cache.call_count, 1)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_consistency_post_add_not_skipped(self) -> None:
        """Project-level consistency addon must not be skipped on post_add."""
        LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), project=self.project
        )
        translation = self.component.translation_set.get(language__code="cs")

        self.component.drop_addons_cache()

        before = AddonActivityLog.objects.count()
        handle_addon_event(
            AddonEvent.EVENT_POST_ADD,
            "post_add",
            (translation,),
            translation=translation,
        )
        after = AddonActivityLog.objects.count()

        self.assertEqual(after - before, 1)

    def test_consistency_daily_project_level(self) -> None:
        """Test consistency addon at project level runs once via daily_addons."""
        self.create_po(new_base="po/project.pot", project=self.project, name="Second")
        LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), project=self.project
        )

        before = AddonActivityLog.objects.count()
        daily_addons(modulo=False)
        after = AddonActivityLog.objects.count()

        # Project-scope addon should produce exactly one activity log entry,
        # not one per component
        self.assertEqual(after - before, 1)

    def test_consistency_daily_category_level(self) -> None:
        """Test consistency addon at category level runs once via daily_addons."""
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save()
        self.create_po(new_base="po/project.pot", project=self.project, name="Second")
        LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), category=category
        )

        before = AddonActivityLog.objects.count()
        daily_addons(modulo=False)
        after = AddonActivityLog.objects.count()

        self.assertEqual(after - before, 1)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_consistency_post_configure_category(self) -> None:
        """Test post_configure_run fires daily event for category addons."""
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save()

        before = AddonActivityLog.objects.count()
        LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), category=category
        )
        after = AddonActivityLog.objects.count()

        self.assertEqual(after - before, 1)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_consistency_category_only_affects_category_components(self) -> None:
        """
        Category-level consistency addon should only affect components in that category.

        Hierarchy:
          top_category/
            comp_top (self.component) — PO, has cs + de + it + en (source)
            nested_category/
              comp_nested — TS, has cs + en (source) only
          outside_component — TS, has cs + en (source) only, no category
        """
        top_category = self.create_category(self.project)
        nested_category = Category.objects.create(
            name="Nested",
            slug="nested",
            project=self.project,
            category=top_category,
        )

        # comp_top: PO component in top_category
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.category = top_category
        self.component.save()

        # comp_nested: TS component in nested_category (fewer languages than comp_top)
        comp_nested = self.create_ts(
            name="Nested TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )
        comp_nested.category = nested_category
        comp_nested.save()

        # outside_component: TS component with no category
        outside_component = self.create_ts(
            name="Outside TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )

        # Snapshot languages before installing addon
        nested_langs_before = set(
            Translation.objects.filter(component=comp_nested).values_list(
                "language__code", flat=True
            )
        )
        outside_langs_before = set(
            Translation.objects.filter(component=outside_component).values_list(
                "language__code", flat=True
            )
        )

        # Install consistency addon at top_category level
        with self.captureOnCommitCallbacks(execute=True):
            LanguageConsistencyAddon.create(
                acting_user=get_test_actor(self), category=top_category
            )

        # comp_nested should gain languages from comp_top (they share the category tree)
        nested_langs_after = set(
            Translation.objects.filter(component=comp_nested).values_list(
                "language__code", flat=True
            )
        )
        top_langs = set(
            Translation.objects.filter(component=self.component).values_list(
                "language__code", flat=True
            )
        )
        self.assertEqual(nested_langs_after, top_langs)
        self.assertTrue(nested_langs_after - nested_langs_before)

        # outside_component should be completely untouched
        outside_langs_after = set(
            Translation.objects.filter(component=outside_component).values_list(
                "language__code", flat=True
            )
        )
        self.assertEqual(outside_langs_after, outside_langs_before)

        # Part 2: Simulate post_add by calling the task directly with a
        # single language that is missing from comp_nested, and verify it
        # propagates within the category but NOT to outside_component.
        addon_instance = Addon.objects.get(name="weblate.consistency.languages")
        new_lang = Language.objects.get(code="it")

        # Remove both the translation and its file so language creation can
        # legitimately re-add it. An occupied path must remain untouched.
        nested_italian = Translation.objects.get(
            component=comp_nested, language=new_lang
        )
        os.unlink(nested_italian.get_filename())
        nested_italian.delete()

        outside_langs_before_post_add = set(
            Translation.objects.filter(component=outside_component).values_list(
                "language__code", flat=True
            )
        )

        # Call the task directly (as post_add would, bypassing delay_on_commit)
        language_consistency(
            addon_instance.id,
            [new_lang.id],
            category_id=top_category.pk,
        )

        # comp_nested should have gained "it" back
        nested_langs_after_post_add = set(
            Translation.objects.filter(component=comp_nested).values_list(
                "language__code", flat=True
            )
        )
        self.assertIn("it", nested_langs_after_post_add)

        # outside_component still untouched
        outside_langs_final = set(
            Translation.objects.filter(component=outside_component).values_list(
                "language__code", flat=True
            )
        )
        self.assertEqual(outside_langs_final, outside_langs_before_post_add)

    def test_consistency_daily_sitewide(self) -> None:
        """Test sitewide consistency addon runs once per project."""
        project_b = self.create_project(name="Project B", slug="project-b")
        self.create_po(new_base="po/project.pot", project=project_b, name="Comp B")
        LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self),
        )

        before = AddonActivityLog.objects.count()
        daily_addons(modulo=False)
        after = AddonActivityLog.objects.count()

        self.assertEqual(after - before, 2)

    def test_language_consistency(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        ts_component = self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.component.project,
        )
        self.assertEqual(Translation.objects.count(), 10)

        # Installation should make languages consistent
        with self.captureOnCommitCallbacks(execute=True):
            addon = LanguageConsistencyAddon.create(
                acting_user=get_test_actor(self), project=self.project
            )
        self.component.drop_addons_cache()
        self.assertEqual(Translation.objects.count(), 12)

        # check that activity is correctly logged
        activity_logs = (
            AddonActivityLog.objects.filter(addon__name=addon.name)
            .order_by("created")
            .first()
        )
        assert activity_logs is not None
        self.assertIn(
            f"{ts_component.full_slug}: Add missing languages: Added German",
            activity_logs.details["result"],
        )
        self.assertIn(
            f"{ts_component.full_slug}: Add missing languages: Added Italian",
            activity_logs.details["result"],
        )

        # Add one language
        language = Language.objects.get(code="af")
        with self.captureOnCommitCallbacks(execute=True):
            self.component.add_new_language(language, None)
        self.assertEqual(
            Translation.objects.filter(
                language=language, component__project=self.component.project
            ).count(),
            3,
        )

        # Trigger post update signal, should do nothing
        addon.post_update(self.component, "", False, [])
        self.assertEqual(Translation.objects.count(), 15)

    def test_language_consistency_missing_activity_log_after_component_delete(
        self,
    ) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        ts_component = self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.component.project,
        )

        addon = LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), project=self.project
        )
        activity_log = AddonActivityLog.objects.create(
            addon=addon.instance,
            component=self.component,
            event=AddonEvent.EVENT_POST_ADD,
            status=AddonActivityLog.Status.PENDING,
        )

        self.component.delete()

        language_consistency(
            addon.instance.id,
            [
                Language.objects.get(code="de").id,
                Language.objects.get(code="it").id,
            ],
            project_id=self.project.id,
            activity_log_id=activity_log.id,
        )

        self.assertSetEqual(
            set(
                Translation.objects.filter(component=ts_component).values_list(
                    "language__code", flat=True
                )
            ),
            {"cs", "de", "en", "it"},
        )

    def test_language_consistency_failure_updates_activity_log(self) -> None:
        addon = LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        )
        activity_log = AddonActivityLog.objects.create(
            addon=addon.instance,
            event=AddonEvent.EVENT_DAILY,
            status=AddonActivityLog.Status.PENDING,
        )

        with (
            patch(
                "weblate.addons.tasks.enforce_language_consistency",
                side_effect=ValueError("consistency failed"),
            ),
            patch("weblate.utils.errors.report_error"),
        ):
            task_result = language_consistency.apply(
                args=(
                    addon.instance.id,
                    [self.component.source_language_id],
                ),
                kwargs={
                    "project_id": self.project.id,
                    "activity_log_id": activity_log.id,
                },
                throw=False,
            )

        self.assertTrue(task_result.failed())
        self.assertIsInstance(task_result.result, ValueError)
        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(activity_log.details["result"], "consistency failed")

    def test_language_consistency_handled_failure_updates_activity_log(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        ts_component = self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )
        addon = LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        )
        activity_log = AddonActivityLog.objects.create(
            addon=addon.instance,
            event=AddonEvent.EVENT_DAILY,
            status=AddonActivityLog.Status.PENDING,
        )
        language = Language.objects.get(code="de")

        with patch.object(Component, "add_new_language", return_value=None):
            language_consistency(
                addon.instance.id,
                [language.id],
                project_id=self.project.id,
                activity_log_id=activity_log.id,
            )

        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertIn(
            f"{ts_component.full_slug}: Add missing languages: Could not add German",
            activity_log.details["result"],
        )

    def test_language_consistency_parse_failure_updates_activity_log(self) -> None:
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        ts_component = self.create_ts(
            name="TS",
            new_lang="add",
            new_base="ts/cs.ts",
            project=self.project,
        )
        addon = LanguageConsistencyAddon.create(
            acting_user=get_test_actor(self), project=self.project, run=False
        )
        activity_log = AddonActivityLog.objects.create(
            addon=addon.instance,
            event=AddonEvent.EVENT_DAILY,
            status=AddonActivityLog.Status.PENDING,
        )
        language = Language.objects.get(code="de")

        with patch.object(
            Component,
            "create_translations_immediate",
            side_effect=FileParseError("broken translation"),
        ):
            language_consistency(
                addon.instance.id,
                [language.id],
                project_id=self.project.id,
                activity_log_id=activity_log.id,
            )

        activity_log.refresh_from_db()
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertIn(
            f"{ts_component.full_slug}: Add missing languages: Could not parse translation files: broken translation",
            activity_log.details["result"],
        )


class GitSquashAddonTest(ViewTestCase):
    def create(self, mode: str, sitewide: bool = False):
        self.assertTrue(GitSquashAddon.can_install(component=self.component))
        component = None if sitewide else self.component
        if sitewide:
            # This is not needed in real life as installation will happen
            # in a different request so local caching does not apply
            self.component.drop_addons_cache()
        return GitSquashAddon.create(
            acting_user=get_test_actor(self),
            component=component,
            configuration={"squash": mode},
        )

    def edit(self, *, repeated: bool = False) -> None:
        for lang in ("cs", "de"):
            self.change_unit("Nazdar svete!\n", "Hello, world!\n", language=lang)
            self.component.commit_pending("test", None)
            self.change_unit(
                "Diky za pouziti Weblate.",
                "Thank you for using Weblate.",
                lang,
                user=self.anotheruser,
            )
            self.component.commit_pending("test", None)

        # Add commit on the same unit, that is touched by anotheruser
        if repeated:
            self.change_unit(
                "Danke für die Benutzung von Weblate.",
                "Thank you for using Weblate.",
                language="de",
            )
            self.component.commit_pending("test", None)

    def test_squash(
        self,
        mode: str = "all",
        expected: int = 1,
        *,
        sitewide: bool = False,
        repeated: bool = False,
    ) -> None:
        addon = self.create(mode=mode, sitewide=sitewide)
        repo = self.component.repository
        self.assertEqual(repo.count_outgoing(), 0)
        # Test no-op behavior
        addon.post_commit(self.component, True)
        # Make some changes
        self.edit(repeated=repeated)
        self.assertEqual(repo.count_outgoing(), expected)

    def test_squash_sitewide(self) -> None:
        self.test_squash(sitewide=True)

    def test_squash_skips_interrupted_repository_operation(self) -> None:
        addon = self.create("all")
        repository = self.component.repository

        with (
            patch.object(
                repository,
                "ensure_no_interrupted_operation",
                side_effect=RepositoryError(
                    1, "Repository has an interrupted Git rebase operation."
                ),
            ),
            self.assertRaises(RepositoryError),
        ):
            addon.post_commit(self.component, True)

        alert = self.component.alert_set.get(name="RepositoryOperationFailure")
        self.assertIn("interrupted Git rebase operation", alert.details["error"])

    def test_author_squash_stops_on_interrupted_repository_operation(self) -> None:
        addon = self.create("author")
        repository = self.component.repository
        error = RepositoryError(
            1, "Repository has an interrupted Git cherry-pick operation."
        )

        with (
            patch.object(
                repository, "get_remote_branch_name", return_value="origin/main"
            ),
            patch.object(repository, "execute", return_value="") as execute,
            patch.object(repository, "get_gpg_sign_args", return_value=[]),
            patch.object(repository, "delete_branch"),
            patch.object(
                repository, "get_interrupted_operation", return_value="cherry-pick"
            ),
            patch.object(addon, "squash_author_commits", side_effect=error),
            self.assertRaises(RepositoryError) as context,
        ):
            addon.squash_author(self.component, repository)

        self.assertIs(context.exception, error)
        execute.assert_called_once_with(
            [
                "log",
                "-z",
                "--no-merges",
                "--format=%H%x00%an%x00%ae",
                "origin/main..HEAD",
            ],
            remote_op="none",
        )

    def test_languages(self) -> None:
        self.test_squash("language", 2)

    def test_files(self) -> None:
        self.test_squash("file", 2)

    def test_mo(self) -> None:
        GenerateMoAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        self.test_squash("file", 3)

    def test_author(self) -> None:
        self.test_squash("author", 2)
        # Add commit which can not be squashed
        self.change_unit("Diky za pouzivani Weblate.", "Thank you for using Weblate.")
        self.component.commit_pending("test", None)
        self.assertEqual(self.component.repository.count_outgoing(), 3)

    def assert_squash_preserves_full_identity(self, mode: str) -> None:
        author_email = self.user.profile.get_commit_email()
        self.anotheruser.full_name = author_email
        self.anotheruser.save(update_fields=["full_name"])
        self.create(mode)

        self.edit()

        repository = self.component.repository
        remote = repository.get_remote_branch_name()
        with repository.lock:
            fields = repository.execute(
                ["log", "-z", "--format=%aN%x00%aE", f"{remote}..HEAD"],
                remote_op="none",
            ).split("\0")[:-1]
        identities = set(zip(fields[::2], fields[1::2], strict=True))
        self.assertEqual(
            identities,
            {
                (self.user.profile.get_commit_name(), author_email),
                (
                    self.anotheruser.profile.get_commit_name(),
                    self.anotheruser.profile.get_commit_email(),
                ),
            },
        )

    def test_author_squash_preserves_full_identity(self) -> None:
        self.assert_squash_preserves_full_identity("author")

    def test_author_language_squash_preserves_full_identity(self) -> None:
        self.assert_squash_preserves_full_identity("author-language")

    def test_author_squash_preserves_backslash_in_name(self) -> None:
        self.user.full_name = r"A\B"
        self.user.save(update_fields=["full_name"])
        self.edit()
        repository = self.component.repository
        remote = repository.get_remote_branch_name()

        def outgoing_authors() -> set[tuple[str, str]]:
            with repository.lock:
                fields = repository.execute(
                    ["log", "-z", "--format=%aN%x00%aE", f"{remote}..HEAD"],
                    remote_op="none",
                ).split("\0")[:-1]
            return set(zip(fields[::2], fields[1::2], strict=True))

        before = outgoing_authors()
        self.create("author").post_commit(self.component, True)

        self.assertEqual(outgoing_authors(), before)

    def test_author_squash_preserves_email_when_name_has_angle_brackets(self) -> None:
        self.edit()
        repository = self.component.repository
        remote = repository.get_remote_branch_name()
        with repository.lock:
            repository.execute(
                ["commit", "--amend", "--no-edit", "--reset-author"],
                remote_op="none",
                environment={
                    "GIT_AUTHOR_NAME": "A <B> C",
                    "GIT_AUTHOR_EMAIL": "real@example.org",
                },
            )
            repository.clean_revision_cache()
            before = repository.execute(
                ["log", "-z", "--format=%aN%x00%aE", f"{remote}..HEAD"],
                remote_op="none",
            ).split("\0")[:-1]

        self.create("author").post_commit(self.component, True)

        with repository.lock:
            after = repository.execute(
                ["log", "-z", "--format=%aN%x00%aE", f"{remote}..HEAD"],
                remote_op="none",
            ).split("\0")[:-1]
        self.assertEqual(
            set(zip(before[::2], before[1::2], strict=True)),
            set(zip(after[::2], after[1::2], strict=True)),
        )
        self.assertIn("real@example.org", after)

    def test_author_squash_uses_raw_identity_with_mailmap(self) -> None:
        self.edit()
        repository = self.component.repository
        remote = repository.get_remote_branch_name()

        def raw_authors() -> set[tuple[str, str]]:
            with repository.lock:
                fields = repository.execute(
                    ["log", "-z", "--format=%an%x00%ae", f"{remote}..HEAD"],
                    remote_op="none",
                ).split("\0")[:-1]
            return set(zip(fields[::2], fields[1::2], strict=True))

        before = raw_authors()
        with tempfile.TemporaryDirectory() as directory:
            mailmap = Path(directory) / ".mailmap"
            mailmap.write_text(
                f"Mapped Author <mapped@example.org> <{self.user.profile.get_commit_email()}>\n"
            )
            with repository.lock:
                repository.execute(
                    ["config", "mailmap.file", str(mailmap)], remote_op="none"
                )
                mapped = repository.execute(
                    ["log", "--format=%aN", f"{remote}..HEAD"], remote_op="none"
                )
            self.assertIn("Mapped Author", mapped)
            try:
                self.create("author").post_commit(self.component, True)
                self.assertEqual(raw_authors(), before)
            finally:
                with repository.lock:
                    repository.execute(
                        ["config", "--unset", "mailmap.file"], remote_op="none"
                    )

    def test_author_language(self) -> None:
        self.test_squash("author-language", 4)

    def test_get_commit_language(self) -> None:
        addon = self.create("author-language")
        repository = self.component.repository
        filename_languages = {"cs.po": "cs", "de.po": "de"}

        cases = {
            # A commit touching a single language is grouped by that language.
            "cs.po": "cs",
            # A commit spanning multiple languages stays in its own group.
            "cs.po\nde.po": "commit-sha",
            # A translation file mixed with a non-translation file is not
            # attributed to the language and stays separate.
            "cs.po\nREADME.rst": "commit-sha",
            # A commit touching only non-translation files stays separate.
            "README.rst": "commit-sha",
            # An empty commit stays separate.
            "": "commit-sha",
        }
        for diff_output, expected in cases.items():
            with (
                self.subTest(diff_output=diff_output),
                patch.object(repository, "execute", return_value=diff_output),
            ):
                self.assertEqual(
                    addon.get_commit_language(
                        repository, "commit-sha", filename_languages
                    ),
                    expected,
                )

    def test_multiple_authors_on_same_file(self) -> None:
        self.test_squash("author", 3, repeated=True)

    def test_author_revert(self, *, partial: bool = False) -> None:
        self.create("author")
        repository = self.component.repository
        self.change_unit("Nazdar svete!\n")
        self.component.commit_pending("test", self.user)
        self.change_unit("Ahoj svete!\n", user=self.anotheruser)
        self.component.commit_pending("test", self.anotheruser)
        # Restore the translation changed by anotheruser
        self.change_unit("Nazdar svete!\n")
        if partial:
            self.change_unit("Diky za pouziti Weblate.", "Thank you for using Weblate.")
        self.component.commit_pending("test", self.user)
        # The restoring commit can not be squashed with the first one
        self.assertEqual(repository.count_outgoing(), 3)
        content = repository.get_file("po/cs.po", repository.last_revision)
        self.assertIn("Nazdar svete!", content)
        self.assertNotIn("Ahoj svete!", content)
        if partial:
            self.assertIn("Diky za pouziti Weblate.", content)

    def test_author_partial_revert(self) -> None:
        self.test_author_revert(partial=True)

    def test_commit_message(self) -> None:
        commit_message = "Squashed commit message"
        GitSquashAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={"squash": "all", "commit_message": commit_message},
        )

        self.edit()

        commit = self.component.repository.show(self.component.repository.last_revision)
        self.assertIn(commit_message, commit)
        self.assertEqual(self.component.repository.count_outgoing(), 1)

    def test_append_trailers(self) -> None:
        GitSquashAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={"squash": "all", "append_trailers": True},
        )

        self.edit()

        commit = self.component.repository.show(self.component.repository.last_revision)

        expected_trailers = (
            "    Translate-URL: http://example.com/projects/test/test/cs/\n"
            "    Translate-URL: http://example.com/projects/test/test/de/\n"
            "    Translation: Test/Test\n"
        )
        self.assertIn(expected_trailers, commit)
        self.assertEqual(self.component.repository.count_outgoing(), 1)


class CleanupPeriodicTaskMigrationTest(TestCase):
    def setUp(self) -> None:
        self.interval = IntervalSchedule.objects.create(
            every=1, period=IntervalSchedule.HOURS
        )

    def add_periodic_task(self, name: str, task: str) -> PeriodicTask:
        return PeriodicTask.objects.create(name=name, task=task, interval=self.interval)

    def test_obsolete_cleanup_periodic_tasks_are_removed(self) -> None:
        migration = importlib.import_module(
            "weblate.addons.migrations.0020_remove_obsolete_cleanup_tasks"
        )

        self.add_periodic_task(
            "cleanup-old-comments", "weblate.trans.tasks.cleanup_old_comments"
        )
        self.add_periodic_task(
            "renamed-old-suggestions",
            "weblate.trans.tasks.cleanup_old_suggestions",
        )
        self.add_periodic_task("heartbeat", "weblate.utils.tasks.heartbeat")
        PeriodicTasks.objects.all().delete()

        migration.remove_obsolete_cleanup_tasks(apps, None)

        self.assertEqual(
            list(PeriodicTask.objects.values_list("name", flat=True)), ["heartbeat"]
        )
        self.assertTrue(PeriodicTasks.objects.exists())


class FedoraMessagingAMQPUrlMigrationTest(TestCase):
    def test_legacy_amqp_settings_are_migrated(self) -> None:
        migration = importlib.import_module(
            "weblate.addons.migrations.0021_migrate_fedora_messaging_amqp_url"
        )
        addon = create_test_addon(
            acting_user=get_test_actor(self),
            name=FedoraMessagingAddon.name,
            configuration={
                "amqp_host": "broker.example",
                "amqp_ssl": True,
                "ca_cert": "ca",
                "events": [str(ActionEvents.NEW)],
            },
        )

        migration.migrate_fedora_messaging_amqp_url(apps, None)

        addon.refresh_from_db()
        self.assertEqual(
            addon.configuration,
            {
                "amqp_url": "amqps://broker.example",
                "publish_timeout": DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
                "connection_attempts": DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
                "retry_delay": DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
                "ca_cert": "ca",
                "events": [str(ActionEvents.NEW)],
            },
        )

    def test_existing_amqp_url_is_preserved(self) -> None:
        migration = importlib.import_module(
            "weblate.addons.migrations.0021_migrate_fedora_messaging_amqp_url"
        )
        addon = create_test_addon(
            acting_user=get_test_actor(self),
            name=FedoraMessagingAddon.name,
            configuration={
                "amqp_url": "amqp://broker.example/%2F",
                "amqp_host": "legacy.example",
                "amqp_ssl": False,
            },
        )

        migration.migrate_fedora_messaging_amqp_url(apps, None)

        addon.refresh_from_db()
        self.assertEqual(
            addon.configuration,
            {
                "amqp_url": "amqp://broker.example/%2F",
                "publish_timeout": DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
                "connection_attempts": DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
                "retry_delay": DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
            },
        )

    def test_existing_amqp_url_timing_params_are_migrated_to_fields(self) -> None:
        migration = importlib.import_module(
            "weblate.addons.migrations.0021_migrate_fedora_messaging_amqp_url"
        )
        addon = create_test_addon(
            acting_user=get_test_actor(self),
            name=FedoraMessagingAddon.name,
            configuration={
                "amqp_url": "amqp://broker.example/%2F?connection_attempts=4&retry_delay=6&heartbeat=30",
            },
        )

        migration.migrate_fedora_messaging_amqp_url(apps, None)

        addon.refresh_from_db()
        self.assertEqual(
            addon.configuration,
            {
                "amqp_url": "amqp://broker.example/%2F?heartbeat=30",
                "publish_timeout": DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
                "connection_attempts": 4,
                "retry_delay": 6,
            },
        )


class AddonChangeDetailsMigrationTest(TestCase):
    def create_historical_change(
        self, *, action: ActionEvents, target: str, details: dict[str, object]
    ) -> Change:
        """Seed the metadata as it existed before origin tracking."""
        change = Change.objects.create(
            user=get_test_actor(self), action=action, target=target, details=details
        )
        Change.objects.filter(pk=change.pk).update(details=details)
        return change

    def test_autotranslate_components_are_scrubbed(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0120_change_addon_redact_autotranslate_component"
        )
        target = AutoTranslateAddon.name
        versioned = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target=target,
            details={
                "schema": ADDON_CHANGE_DETAILS_SCHEMA,
                "configuration": {"component": 123, "mode": "suggest"},
                "changed_fields": ["component"],
                "redacted_fields": [],
            },
        )
        legacy = self.create_historical_change(
            action=ActionEvents.ADDON_CREATE,
            target=target,
            details={"component": 123, "mode": "suggest"},
        )
        unrelated = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target=WebhookAddon.name,
            details={"component": 123},
        )
        schema_editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

        migration.redact_autotranslate_components(apps, schema_editor)

        versioned.refresh_from_db()
        legacy.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(
            versioned.details,
            {
                "schema": ADDON_CHANGE_DETAILS_SCHEMA,
                "configuration": {"component": None, "mode": "suggest"},
                "changed_fields": ["component"],
                "redacted_fields": ["component"],
            },
        )
        self.assertEqual(legacy.details, {"component": None, "mode": "suggest"})
        self.assertEqual(unrelated.details, {"component": 123})

    def test_automation_workflows_are_scrubbed(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0117_change_addon_redact_automation_workflow"
        )
        workflow = {
            "version": 1,
            "triggers": [],
            "actions": [
                {
                    "action": "weblate.automatic_translation",
                    "settings": {"component": 123},
                }
            ],
        }
        versioned = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target="weblate.automation.automation",
            details={
                "schema": ADDON_CHANGE_DETAILS_SCHEMA,
                "configuration": {"workflow": workflow},
                "changed_fields": ["workflow"],
                "redacted_fields": [],
            },
        )
        legacy = self.create_historical_change(
            action=ActionEvents.ADDON_CREATE,
            target="weblate.automation.automation",
            details={"workflow": workflow},
        )
        unrelated = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target=WebhookAddon.name,
            details={"workflow": workflow},
        )
        schema_editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

        migration.redact_automation_workflows(apps, schema_editor)

        versioned.refresh_from_db()
        legacy.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(
            versioned.details,
            {
                "schema": ADDON_CHANGE_DETAILS_SCHEMA,
                "configuration": {"workflow": None},
                "changed_fields": ["workflow"],
                "redacted_fields": ["workflow"],
            },
        )
        self.assertEqual(legacy.details, {"workflow": None})
        self.assertEqual(unrelated.details, {"workflow": workflow})

    def test_sensitive_addon_details_are_scrubbed(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0098_scrub_addon_change_details"
        )
        webhook_changes = [
            self.create_historical_change(
                action=action,
                target=WebhookAddon.name,
                details={
                    "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                    "events": [str(ActionEvents.NEW)],
                    "secret": "private-secret",
                    "webhook_url": "https://example.com/private-hook",
                },
            )
            for action in (
                ActionEvents.ADDON_CREATE,
                ActionEvents.ADDON_CHANGE,
                ActionEvents.ADDON_REMOVE,
            )
        ]
        slack_change = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target=SlackWebhookAddon.name,
            details={
                "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                "webhook_url": "https://example.com/private-hook",
            },
        )
        fedora_change = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target=FedoraMessagingAddon.name,
            details={
                "amqp_url": "amqps://user:password@example.com/%2F",  # kingfisher:ignore
                "ca_cert": "private-ca",
                "client_cert": "private-certificate",
                "client_key": "private-key",
                "topic_prefix": "weblate",
            },
        )
        other_change = self.create_historical_change(
            action=ActionEvents.CHANGE,
            target=WebhookAddon.name,
            details={"key": "value"},
        )
        schema_editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

        migration.scrub_addon_change_details(apps, schema_editor)

        for stored_change in webhook_changes:
            stored_change.refresh_from_db()
            self.assertEqual(
                stored_change.details,
                {
                    "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                    "events": [str(ActionEvents.NEW)],
                    "secret": None,
                    "webhook_url": None,
                },
            )
        slack_change.refresh_from_db()
        self.assertEqual(
            slack_change.details,
            {
                "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                "webhook_url": None,
            },
        )
        fedora_change.refresh_from_db()
        self.assertEqual(
            fedora_change.details,
            {
                "amqp_url": None,
                "ca_cert": None,
                "client_cert": None,
                "client_key": None,
                "topic_prefix": "weblate",
            },
        )
        other_change.refresh_from_db()
        self.assertEqual(other_change.details, {"key": "value"})

    def test_unknown_addon_details_are_unchanged(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0098_scrub_addon_change_details"
        )
        change_object = self.create_historical_change(
            action=ActionEvents.ADDON_CHANGE,
            target="example.unknown.addon",
            details={"path": "private-path"},
        )
        schema_editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

        migration.scrub_addon_change_details(apps, schema_editor)

        change_object.refresh_from_db()
        self.assertEqual(change_object.details, {"path": "private-path"})


class TestRemoval(ComponentTestCase):
    def install(
        self,
        sitewide: bool = False,
        project: bool = False,
        category: Category | None = None,
    ):
        self.assertTrue(RemoveComments.can_install(component=self.component))
        self.assertTrue(RemoveSuggestions.can_install(component=self.component))
        addon_component: Component | None = None
        addon_project: Project | None = None
        addon_category: Category | None = None
        if sitewide:
            pass
        elif project:
            addon_project = self.project
        elif category is not None:
            addon_category = category
        else:
            addon_component = self.component
        return (
            RemoveSuggestions.create(
                acting_user=get_test_actor(self),
                configuration={"age": 7},
                component=addon_component,
                project=addon_project,
                category=addon_category,
            ),
            RemoveComments.create(
                acting_user=get_test_actor(self),
                configuration={"age": 7},
                component=addon_component,
                project=addon_project,
                category=addon_category,
            ),
        )

    def assert_count(self, comments=0, suggestions=0) -> None:
        self.assertEqual(Comment.objects.count(), comments)
        self.assertEqual(Suggestion.objects.count(), suggestions)

    def test_noop(self) -> None:
        suggestions, comments = self.install()
        suggestions.daily(self.component)
        comments.daily(self.component)
        self.assert_count()

    def add_content(self) -> None:
        unit = self.get_unit()
        unit.comment_set.create(user=None, comment="comment")
        unit.suggestion_set.create(user=None, target="suggestion")

    def test_current(self) -> None:
        suggestions, comments = self.install()
        self.add_content()
        suggestions.daily(self.component)
        comments.daily(self.component)
        self.assert_count(1, 1)

    @staticmethod
    def age_content() -> None:
        old = timezone.now() - timedelta(days=60)
        Comment.objects.all().update(timestamp=old)
        Suggestion.objects.all().update(timestamp=old)

    def test_old(self) -> None:
        suggestions, comments = self.install()
        self.add_content()
        self.age_content()
        suggestions.daily(self.component)
        comments.daily(self.component)
        self.assert_count()

    def test_votes(self) -> None:
        suggestions, comments = self.install()
        self.add_content()
        self.age_content()
        Vote.objects.create(
            user=self.user, suggestion=Suggestion.objects.all()[0], value=1
        )
        suggestions.daily(self.component)
        comments.daily(self.component)
        self.assert_count(suggestions=1)

    def test_ignores_votes(self) -> None:
        suggestions, comments = self.install()
        suggestions.instance.configuration["votes"] = None
        suggestions.instance.save(update_fields=["configuration"])
        self.add_content()
        self.age_content()
        Vote.objects.create(
            user=self.user, suggestion=Suggestion.objects.all()[0], value=1
        )
        suggestions.daily(self.component)
        comments.daily(self.component)
        self.assert_count()

    def test_settings_form_ignores_votes(self) -> None:
        suggestions, _comments = self.install()
        suggestions.instance.configuration["votes"] = None
        form = suggestions.get_settings_form(None)

        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected removal form to be created")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.serialize_form(), {"age": 7, "votes": None})

    def test_settings_form_empty_votes(self) -> None:
        suggestions, _comments = self.install()
        form = suggestions.get_settings_form(None, data={"age": "9", "votes": ""})

        self.assertIsNotNone(form)
        if form is None:
            self.fail("Expected removal form to be created")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.serialize_form(), {"age": 9, "votes": None})

    def test_daily(self) -> None:
        self.install()
        self.add_content()
        self.age_content()
        daily_addons()
        # Ensure the add-on is executed
        daily_addons(modulo=False)
        self.assert_count()

    def test_daily_project(self) -> None:
        self.install(project=True)
        self.add_content()
        self.age_content()
        daily_addons()
        daily_addons(modulo=False)
        self.assert_count()

    def test_daily_sitewide(self) -> None:
        self.install(sitewide=True)
        self.add_content()
        self.age_content()
        daily_addons()
        # Ensure the add-on is executed
        daily_addons(modulo=False)
        self.assert_count()

    def test_daily_category(self) -> None:
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save()
        self.install(category=category)
        self.add_content()
        self.age_content()
        daily_addons()
        daily_addons(modulo=False)
        self.assert_count()

    def test_daily_configure_directory(self) -> None:
        other = self.create_po(
            name="Other", project=self.create_project(name="Other", slug="other")
        )
        configure = UpdateConfigureAddon.create(
            acting_user=get_test_actor(self), project=other.project, run=False
        )
        configure_path = os.path.join(other.full_path, "configure")
        os.unlink(configure_path)
        os.mkdir(configure_path)
        suggestions, comments = self.install(project=True)
        self.add_content()
        self.age_content()

        handle_daily_addon_event(
            [configure.instance, suggestions.instance, comments.instance]
        )
        self.assert_count()

    def test_old_category_direct(self) -> None:
        """Test removal addon daily method works with category kwarg."""
        category = self.create_category(self.project)
        self.component.category = category
        self.component.save()
        suggestions, comments = self.install(category=category)
        self.add_content()
        self.age_content()
        suggestions.daily(category=category)
        comments.daily(category=category)
        self.assert_count()


class AutoTranslateAddonTest(ComponentTestCase):
    def test_source_edit_retranslates_previously_automatic_translation(self) -> None:
        self.make_manager()
        component = self.create_json_mono(name="SourceEdit", project=self.project)
        translation = component.translation_set.get(language_code="cs")
        unit = translation.unit_set.get(context="hello")
        source_unit = unit.source_unit
        new_source = "Updated source"
        with self.captureOnCommitCallbacks(execute=True):
            unit.translate(
                self.user,
                "Old translation",
                STATE_TRANSLATED,
                change_action=ActionEvents.AUTO,
            )
        unit.refresh_from_db()
        self.assertTrue(unit.automatically_translated)
        addon = AutoTranslateAddon.create(
            acting_user=self.user,
            project=self.project,
            run=False,
            configuration={
                "q": "state:needs-rewriting",
                "auto_source": "mt",
                "engines": ["weblate-translation-memory"],
                "mode": "translate",
            },
        )
        memory = Memory.objects.create(
            source_language=component.source_language,
            target_language=translation.language,
            source=new_source,
            target="New translation",
            origin="test",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory, scope=MemoryScope.SCOPE_USER, user=addon.user
        )
        client = APIClient()
        client.force_authenticate(user=self.user)
        with (
            patch.object(
                AutoTranslateAddon,
                "trigger_autotranslate",
                autospec=True,
                side_effect=AutoTranslateAddon.trigger_autotranslate,
            ) as trigger,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = client.post(
                reverse("api:unit-source", kwargs={"pk": source_unit.pk}),
                {"source": [new_source], "content_hash": source_unit.content_hash},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        queued_units = [
            unit_id
            for call in trigger.call_args_list
            for unit_id in call.kwargs["unit_ids"]
        ]
        self.assertEqual(queued_units.count(unit.pk), 1)
        unit.refresh_from_db()
        self.assertEqual(unit.state, STATE_TRANSLATED)
        self.assertEqual(unit.target, memory.target)

    def test_screenshot_change_event_scopes_strings(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": None,
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        first, second = self.component.source_translation.unit_set.order_by("pk")[:2]
        screenshot = Screenshot.objects.create(
            name="Example", translation=self.component.source_translation
        )
        screenshot.units.add(first, second)

        for action in (ActionEvents.SCREENSHOT_ADDED, ActionEvents.SCREENSHOT_REMOVED):
            with (
                self.subTest(action=action),
                patch.object(addon, "trigger_autotranslate") as trigger,
            ):
                addon.change_event(
                    Change(
                        action=action,
                        screenshot=screenshot,
                        unit=first,
                        user=self.user,
                    )
                )
                unit_ids = {
                    unit_id
                    for call in trigger.call_args_list
                    for unit_id in call.kwargs["unit_ids"]
                }
                self.assertIn(first.pk, unit_ids)
                self.assertNotIn(second.pk, unit_ids)

        with patch.object(addon, "trigger_autotranslate") as trigger:
            addon.change_event(
                Change(
                    action=ActionEvents.SCREENSHOT_UPLOADED,
                    screenshot=screenshot,
                    user=self.user,
                )
            )
        unit_ids = {
            unit_id
            for call in trigger.call_args_list
            for unit_id in call.kwargs["unit_ids"]
        }
        self.assertIn(first.pk, unit_ids)
        self.assertIn(second.pk, unit_ids)

    def test_change_history_redacts_source_component(self) -> None:
        source = self.create_link_existing(
            name="Restricted automatic translation source",
            slug="restricted-automatic-translation-source",
            restricted=True,
            allow_translation_propagation=False,
        )
        configuration = {
            "auto_source": "others",
            "component": source.pk,
            "engines": [],
            "mode": "suggest",
            "q": "state:<translated",
            "threshold": 80,
        }
        addon = AutoTranslateAddon.create(
            component=self.component,
            configuration=configuration,
            acting_user=self.user,
            run=False,
        )
        created = self.component.change_set.get(
            action=ActionEvents.ADDON_CREATE, target=AutoTranslateAddon.name
        )
        self.assertIsNone(created.details["configuration"]["component"])
        self.assertIn("component", created.details["changed_fields"])
        self.assertIn("component", created.details["redacted_fields"])
        self.assertIn(
            "<code>component</code> (redacted)", created.get_details_display()
        )

        addon.instance.configuration = configuration | {"component": None}
        addon.instance.save()
        changed = self.component.change_set.get(
            action=ActionEvents.ADDON_CHANGE, target=AutoTranslateAddon.name
        )
        self.assertIsNone(changed.details["configuration"]["component"])
        self.assertEqual(changed.details["changed_fields"], ["component"])
        self.assertIn("component", changed.details["redacted_fields"])

        addon.instance.configuration = configuration
        addon.instance.save()
        addon.instance.delete()
        removed = self.component.change_set.get(
            action=ActionEvents.ADDON_REMOVE, target=AutoTranslateAddon.name
        )
        self.assertIsNone(removed.details["configuration"]["component"])
        self.assertIn("component", removed.details["changed_fields"])
        self.assertIn("component", removed.details["redacted_fields"])

    def test_category_source_scope(self) -> None:
        category = self.create_category(self.project)
        outside_project = self.create_project(name="Outside", slug="outside")
        outside_project.contribute_shared_tm = False
        outside_project.save(update_fields=["contribute_shared_tm"])
        outside_component = self.create_po(
            name="Restricted outside source",
            slug="restricted-outside-source",
            project=outside_project,
            restricted=True,
        )
        addon = AutoTranslateAddon(Addon(category=category))
        configuration = {
            "component": outside_component.pk,
            "q": "state:empty",
            "auto_source": "others",
            "engines": [],
            "threshold": 80,
            "mode": "translated",
        }

        form = AutoAddonForm(self.user, addon, data=configuration)

        self.assertFalse(form.is_valid())
        self.assertIn("component", form.errors)
        self.assertIn(self.component, form.components)
        self.assertNotIn(outside_component, form.components)

    def test_approved_mode_configuration(self) -> None:
        configuration = {
            "component": "",
            "q": "state:<translated",
            "auto_source": "others",
            "engines": [],
            "threshold": 80,
            "mode": "approved",
        }
        for review_enabled in (False, True):
            self.project.translation_review = review_enabled
            self.project.save(update_fields=["translation_review"])
            for scope in ("component", "project", "site"):
                addon = AutoTranslateAddon(
                    Addon(
                        component=self.component if scope == "component" else None,
                        project=self.project if scope == "project" else None,
                    )
                )
                for user in (None, self.user):
                    with self.subTest(review=review_enabled, scope=scope, user=user):
                        form = AutoAddonForm(user, addon, data=configuration)
                        self.assertTrue(form.is_valid(), form.errors)
                        self.assertEqual(form.serialize_form()["mode"], "approved")

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_approved_mode_uses_effective_review_settings(self) -> None:
        target = self.create_po(
            name="Target",
            slug="target",
            project=self.project,
            allow_translation_propagation=False,
        )
        translation = target.translation_set.get(language_code="cs")
        unit = translation.unit_set.get(source="Hello, world!\n")
        source_unit = self.component.translation_set.get(
            language_code="cs"
        ).unit_set.get(source=unit.source)
        source_unit.translate(self.user, "Ahoj svete!\n", STATE_TRANSLATED)
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            project=self.project,
            run=False,
            configuration={
                "component": self.component.pk,
                "q": "state:empty",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "approved",
            },
        )

        for project_review, language_review, expected_state in (
            (True, None, STATE_APPROVED),
            (True, False, STATE_TRANSLATED),
            (True, True, STATE_APPROVED),
            (False, True, STATE_TRANSLATED),
            (True, True, STATE_APPROVED),
        ):
            with self.subTest(project=project_review, language=language_review):
                self.project.translation_review = project_review
                self.project.save(update_fields=["translation_review"])
                if language_review is not None:
                    WorkflowSetting.objects.update_or_create(
                        project=self.project,
                        language=translation.language,
                        defaults={"translation_review": language_review},
                    )
                for user_id in (None, self.user.pk):
                    with self.subTest(user_id=user_id):
                        Unit.objects.filter(pk=unit.pk).update(
                            target="", state=STATE_EMPTY
                        )
                        with self.captureOnCommitCallbacks(execute=True):
                            if user_id is None:
                                addon.component_update(target)
                            else:
                                addon.trigger_autotranslate(
                                    translation_id=translation.pk,
                                    unit_ids=[unit.pk],
                                    user_id=user_id,
                                )
                        unit.refresh_from_db()
                        self.assertEqual(unit.target, source_unit.target)
                        self.assertEqual(unit.state, expected_state)
                        self.assertEqual(addon.get_configuration()["mode"], "approved")

    def test_auto(self) -> None:
        self.assertTrue(AutoTranslateAddon.can_install(component=self.component))
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "mt",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        with patch(
            "weblate.addons.autotranslate.auto_translate_component.delay_on_commit"
        ) as mocked:
            outcome = addon.component_update(self.component)

        mocked.assert_called_once_with(
            self.component.pk,
            mode="translate",
            q="state:<translated",
            auto_source="mt",
            engines=[],
            threshold=80,
            source_component_id=None,
            user_id=addon.user.id,
            activity_log_id=None,
            enforce_permissions=False,
        )
        self.assertEqual(outcome, AddonEventOutcome.pending())

    @override_settings(BACKGROUND_TASKS="never")
    def test_daily_disabled_is_skipped(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "mt",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )

        self.assertEqual(
            addon.daily_component(self.component),
            AddonEventOutcome.skipped(AddonActivityLogReason.BACKGROUND_TASKS_DISABLED),
        )

    @override_settings(BACKGROUND_TASKS="always")
    def test_scoped_daily_uses_per_component_activity_logs(self) -> None:
        component_2 = self.create_po_new_base(
            name="Component 2",
            slug="component-2",
            project=self.project,
        )
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            project=self.project,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "mt",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )

        with patch(
            "weblate.addons.autotranslate.auto_translate_component.delay_on_commit"
        ) as mocked_delay:
            handle_daily_addon_event([addon.instance])

        activities = list(
            AddonActivityLog.objects.filter(
                addon=addon.instance,
                event=AddonEvent.EVENT_DAILY,
            ).order_by("component_id")
        )
        self.assertEqual(len(activities), 2)
        self.assertEqual(
            {activity.component_id for activity in activities},
            {self.component.id, component_2.id},
        )
        self.assertEqual(
            {activity.status for activity in activities},
            {AddonActivityLog.Status.PENDING},
        )
        self.assertEqual(mocked_delay.call_count, 2)
        self.assertEqual(
            {call.kwargs["activity_log_id"] for call in mocked_delay.call_args_list},
            {activity.id for activity in activities},
        )

    def test_auto_passes_activity_log_id(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "mt",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        with patch(
            "weblate.addons.autotranslate.auto_translate_component.delay_on_commit"
        ) as mocked:
            addon.component_update(self.component, activity_log_id=123)

        mocked.assert_called_once_with(
            self.component.pk,
            mode="translate",
            q="state:<translated",
            auto_source="mt",
            engines=[],
            threshold=80,
            source_component_id=None,
            user_id=addon.user.id,
            activity_log_id=123,
            enforce_permissions=False,
        )

    def test_auto_others_component_uses_addon_user(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        with patch(
            "weblate.addons.autotranslate.auto_translate_component.delay_on_commit"
        ) as mocked:
            addon.component_update(self.component)

        mocked.assert_called_once_with(
            self.component.pk,
            mode="translate",
            q="state:<translated",
            auto_source="others",
            engines=[],
            threshold=80,
            source_component_id=None,
            user_id=addon.user.id,
            activity_log_id=None,
            enforce_permissions=False,
        )

    def test_auto_change_event_normalizes_blank_component(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            project=self.project,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )

        with patch(
            "weblate.addons.autotranslate.auto_translate.delay_on_commit"
        ) as mocked:
            addon.trigger_autotranslate(
                user_id=self.user.id,
                translation_id=self.translation.id,
                unit_ids=[1, 2],
                activity_log_task_count=2,
            )

        mocked.assert_called_once_with(
            mode="translate",
            q="state:<translated",
            auto_source="others",
            engines=[],
            threshold=80,
            source_component_id=None,
            user_id=self.user.id,
            machinery_user_id=None,
            unit_ids=[1, 2],
            translation_id=self.translation.id,
            activity_log_id=None,
            activity_log_task_count=2,
            enforce_permissions=False,
        )

    def test_auto_change_event_passes_fanout_task_count(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            project=self.project,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        change = Change(
            action=ActionEvents.CHANGE,
            unit=self.component.source_translation.unit_set.first(),
            user=self.user,
        )

        with patch.object(
            addon,
            "trigger_autotranslate",
            return_value=AddonEventOutcome.pending(),
        ) as mocked_trigger:
            outcome = addon.change_event(change, activity_log_id=123)

        self.assertEqual(outcome, AddonEventOutcome.pending())
        self.assertGreater(mocked_trigger.call_count, 1)
        for call in mocked_trigger.call_args_list:
            self.assertEqual(
                call.kwargs["activity_log_task_count"],
                mocked_trigger.call_count,
            )
            self.assertEqual(call.kwargs["activity_log_id"], 123)

    def test_render_activity_log_formats_task_result(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        activity = AddonActivityLog(
            addon=addon.instance,
            component=self.component,
            event=AddonEvent.EVENT_COMPONENT_UPDATE,
            details={
                "result": {
                    "message": "Automatic translation completed.",
                    "warnings": ["<unsafe warning>"],
                    "errors": ["<private provider error>"],
                }
            },
        )

        rendered = str(addon.render_activity_log(activity))

        self.assertIn("Automatic translation completed.", rendered)
        self.assertIn('class="text-warning mt-2"', rendered)
        self.assertIn("&lt;unsafe warning&gt;", rendered)
        self.assertIn('class="text-danger mt-2"', rendered)
        self.assertIn("Error: Automatic translation reported an error.", rendered)
        self.assertNotIn("private provider error", rendered)

    def test_activity_log_keeps_repeated_task_results_structured(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        activity = AddonActivityLog.objects.create(
            addon=addon.instance,
            component=self.component,
            event=AddonEvent.EVENT_COMPONENT_UPDATE,
            status=AddonActivityLog.Status.PENDING,
        )

        update_addon_activity_log(
            activity.id,
            {"message": "First automatic translation completed.", "warnings": []},
        )
        update_addon_activity_log(
            activity.id,
            {
                "message": "Second automatic translation completed.",
                "warnings": ["<unsafe warning>"],
            },
            status=AddonActivityLog.Status.SUCCESS,
        )

        activity.refresh_from_db()
        result = activity.details["result"]
        self.assertIsInstance(result, dict)
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(
            result["results"][0]["message"],
            "First automatic translation completed.",
        )
        self.assertEqual(
            result["results"][1]["message"],
            "Second automatic translation completed.",
        )
        self.assertEqual(activity.status, AddonActivityLog.Status.SUCCESS)

        rendered = str(addon.render_activity_log(activity))

        self.assertIn("First automatic translation completed.", rendered)
        self.assertIn("Second automatic translation completed.", rendered)
        self.assertIn("&lt;unsafe warning&gt;", rendered)

    def test_activity_log_aggregates_fanout_status(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        cases = (
            (
                (AddonActivityLog.Status.ERROR, AddonActivityLog.Status.SUCCESS),
                AddonActivityLog.Status.ERROR,
            ),
            (
                (AddonActivityLog.Status.SUCCESS, AddonActivityLog.Status.SKIPPED),
                AddonActivityLog.Status.SUCCESS,
            ),
        )
        for statuses, expected in cases:
            with self.subTest(statuses=statuses):
                activity = AddonActivityLog.objects.create(
                    addon=addon.instance,
                    component=self.component,
                    event=AddonEvent.EVENT_CHANGE,
                    status=AddonActivityLog.Status.PENDING,
                )
                update_addon_activity_log(
                    activity.id,
                    {"message": "First task"},
                    status=statuses[0],
                    task_count=2,
                )
                activity.refresh_from_db()
                self.assertEqual(activity.status, AddonActivityLog.Status.PENDING)

                update_addon_activity_log(
                    activity.id,
                    {"message": "Second task"},
                    status=statuses[1],
                    reason=(
                        AddonActivityLogReason.TARGET_MISSING
                        if statuses[1] == AddonActivityLog.Status.SKIPPED
                        else None
                    ),
                    task_count=2,
                )
                activity.refresh_from_db()

                self.assertEqual(activity.status, expected)
                self.assertEqual(
                    activity.details["task_progress"]["completed"],
                    2,
                )
                self.assertEqual(
                    len(activity.details["result"]["results"]),
                    2,
                )

    def test_activity_log_aggregates_fanout_task_failure(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": "",
                "q": "state:<translated",
                "auto_source": "others",
                "engines": [],
                "threshold": 80,
                "mode": "translate",
            },
        )
        activity = AddonActivityLog.objects.create(
            addon=addon.instance,
            component=self.component,
            event=AddonEvent.EVENT_CHANGE,
            status=AddonActivityLog.Status.PENDING,
        )

        with patch("weblate.utils.errors.report_error"):
            handle_task_failure(
                exception=ValueError("First task failed"),
                kwargs={
                    "activity_log_id": activity.id,
                    "activity_log_task_count": 2,
                },
            )
        activity.refresh_from_db()
        self.assertEqual(activity.status, AddonActivityLog.Status.PENDING)

        update_addon_activity_log(
            activity.id,
            {"message": "Second task succeeded"},
            status=AddonActivityLog.Status.SUCCESS,
            task_count=2,
        )
        activity.refresh_from_db()

        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertEqual(activity.details["task_progress"]["completed"], 2)
        self.assertIn("First task failed", activity.details["result"]["results"])

        rendered = str(addon.render_activity_log(activity))
        self.assertIn("First task failed", rendered)
        self.assertIn("Second task succeeded", rendered)

    def assert_auto_change_event(self, change_user: User | None) -> None:
        component_1 = self.create_po_new_base(name="Component 1", project=self.project)
        component_1.allow_translation_propagation = False
        component_1.save()
        component_2 = self.create_po_new_base(name="Component 2", project=self.project)
        component_2.allow_translation_propagation = False
        component_2.save()
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            project=self.project,
            configuration={
                "component": None,
                "q": "has:comment AND state:<translated",
                "auto_source": "others",
                "engines": ["weblate"],
                "threshold": 80,
                "mode": "translate",
            },
        )
        for component in (component_1, component_2):
            with self.captureOnCommitCallbacks(execute=True):
                component.source_translation.add_unit(
                    None, context="", source="one", target=None, author=self.user
                )

        translation_1 = component_1.translation_set.get(language_code="cs")
        unit_1 = translation_1.unit_set.get(source="one")
        with self.captureOnCommitCallbacks(execute=True):
            unit_1.translate(self.user, "jeden", STATE_TRANSLATED)

        translation_2 = component_2.translation_set.get(language_code="cs")
        unit_2 = translation_2.unit_set.get(source="one")
        with self.captureOnCommitCallbacks(execute=True):
            Comment.objects.create(unit=unit_2, comment="Foo")
        change = unit_2.change_set.latest("timestamp")
        change.user = change_user
        change.author = change_user
        change.save(update_fields=["user", "author"])

        with self.captureOnCommitCallbacks(execute=True):
            addon_change.run([change.pk])

        unit_2 = translation_2.unit_set.get(source="one")
        self.assertEqual(unit_2.target, "jeden")
        expected_author = change_user or addon.user
        self.assertEqual(
            unit_2.change_set.get(action=ActionEvents.AUTO).author,
            expected_author,
        )
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit=unit_2,
                author=expected_author,
                automatically_translated=True,
            ).exists()
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_auto_change_event(self) -> None:
        self.assert_auto_change_event(None)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_auto_change_event_uses_triggering_user(self) -> None:
        self.assert_auto_change_event(self.user)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_auto_change_event_mt_uses_addon_access_and_keeps_actor(self) -> None:
        addon = AutoTranslateAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "component": None,
                "q": "state:<translated",
                "auto_source": "mt",
                "engines": ["weblate-translation-memory"],
                "threshold": 80,
                "mode": "translate",
            },
        )
        unit = self.get_unit()
        memory = Memory.objects.create(
            source_language=self.component.source_language,
            target_language=unit.translation.language,
            source=unit.source,
            target="Personal memory\n",
            origin="test",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory, scope=MemoryScope.SCOPE_USER, user=self.user
        )
        change = Change(action=ActionEvents.CHANGE, unit=unit, user=self.user)

        with self.captureOnCommitCallbacks(execute=True):
            addon.change_event(change)
        self.assertEqual(self.get_unit().target, "")

        MemoryScope.objects.create(
            memory=memory, scope=MemoryScope.SCOPE_USER, user=addon.user
        )
        with (
            patch.object(Unit, "update_translation_memory") as update_memory,
            self.captureOnCommitCallbacks(execute=True),
        ):
            addon.change_event(change)
        translated = self.get_unit()
        self.assertEqual(translated.target, memory.target)
        update_memory.assert_not_called()
        self.assertEqual(
            translated.change_set.get(action=ActionEvents.AUTO).user, self.user
        )
        self.assertNotEqual(
            translated.change_set.get(action=ActionEvents.AUTO).author, self.user
        )


class AddonConfigurationUnitTest(SimpleTestCase):
    def test_base_addon_configuration_normalizes_stored_values(self) -> None:
        addon = TypedConfigAddon(Addon(configuration={"count": "5"}))

        self.assertEqual(addon.stored_configuration["count"], "5")
        self.assertEqual(addon.get_configuration(), {"count": 5})
        self.assertEqual(addon.configuration, {"count": 5})

    def test_base_addon_configuration_defaults_missing_legacy_values(self) -> None:
        addon = TypedConfigAddon(Addon(configuration={}))

        self.assertEqual(addon.get_configuration(), {"count": 0})

    def test_public_configuration_is_fail_closed(self) -> None:
        addon = TypedConfigAddon(Addon(configuration={"count": "5"}))

        self.assertEqual(addon.get_public_configuration(), {"count": None})

    def test_webhook_public_configuration_preserves_safe_fields(self) -> None:
        addon = WebhookAddon(
            Addon(
                configuration={
                    "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                    "events": [],
                    "secret": "private-secret",
                    "webhook_url": "https://example.com/private-hook",
                }
            )
        )

        self.assertEqual(
            addon.get_public_configuration(),
            {
                "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                "events": [],
                "secret": None,
                "webhook_url": None,
            },
        )

    def test_fedora_public_configuration_redacts_credentials(self) -> None:
        addon = FedoraMessagingAddon(
            Addon(
                configuration={
                    "amqp_url": "amqps://user:password@example.com/%2F",  # kingfisher:ignore
                    "ca_cert": "private-ca",
                    "client_cert": "private-certificate",
                    "client_key": "private-key",
                    "connection_attempts": 3,
                    "connection_timeout": 7,
                    "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                    "events": [],
                    "publish_timeout": 30,
                    "retry_delay": 5,
                    "topic_prefix": "weblate",
                }
            )
        )

        self.assertEqual(
            addon.get_public_configuration(),
            {
                "amqp_url": None,
                "ca_cert": None,
                "client_cert": None,
                "client_key": None,
                "connection_attempts": 3,
                "connection_timeout": 7,
                "event_filter": CHANGE_EVENT_FILTER_CONTENT,
                "events": [],
                "publish_timeout": 30,
                "retry_delay": 5,
                "topic_prefix": "weblate",
            },
        )

    def test_trigger_autotranslate_normalizes_blank_component_for_translation_task(
        self,
    ) -> None:
        addon = AutoTranslateAddon(
            Addon(
                configuration={
                    "component": "",
                    "q": "state:<translated",
                    "auto_source": "others",
                    "engines": [],
                    "threshold": 80,
                    "mode": "translate",
                }
            )
        )

        with patch(
            "weblate.addons.autotranslate.auto_translate.delay_on_commit"
        ) as mocked:
            addon.trigger_autotranslate(user_id=1, translation_id=2, unit_ids=[3, 4])

        mocked.assert_called_once_with(
            mode="translate",
            q="state:<translated",
            auto_source="others",
            engines=[],
            threshold=80,
            source_component_id=None,
            user_id=1,
            machinery_user_id=None,
            unit_ids=[3, 4],
            translation_id=2,
            activity_log_id=None,
            activity_log_task_count=None,
            enforce_permissions=False,
        )

    def test_trigger_autotranslate_normalizes_blank_component_for_component_task(
        self,
    ) -> None:
        addon = AutoTranslateAddon(
            Addon(
                configuration={
                    "component": "",
                    "q": "state:<translated",
                    "auto_source": "mt",
                    "engines": [],
                    "threshold": 80,
                    "mode": "translate",
                }
            )
        )

        with (
            patch(
                "weblate.addons.autotranslate.auto_translate_component.delay_on_commit"
            ) as mocked,
            patch.object(AutoTranslateAddon, "get_task_user_id", return_value=42),
        ):
            addon.trigger_autotranslate(
                component=Component(pk=123, source_language_id=1)
            )

        mocked.assert_called_once_with(
            123,
            mode="translate",
            q="state:<translated",
            auto_source="mt",
            engines=[],
            threshold=80,
            source_component_id=None,
            user_id=42,
            activity_log_id=None,
            enforce_permissions=False,
        )

    def test_get_configuration_normalizes_legacy_filter_configuration(self) -> None:
        addon = AutoTranslateAddon(
            Addon(
                configuration={
                    "auto_source": "others",
                    "filter_type": "comments",
                    "mode": "translate",
                }
            )
        )

        self.assertEqual(
            addon.get_configuration(),
            {
                "auto_source": "others",
                "component": None,
                "engines": [],
                "mode": "translate",
                "q": "has:comment",
                "threshold": 80,
            },
        )

    def test_get_settings_form_data_normalizes_legacy_filter_configuration(
        self,
    ) -> None:
        addon = AutoTranslateAddon(
            Addon(
                configuration={
                    "auto_source": "others",
                    "filter_type": "comments",
                    "mode": "translate",
                }
            )
        )

        self.assertEqual(
            addon.get_settings_form_data(),
            {
                "auto_source": "others",
                "component": None,
                "engines": [],
                "mode": "translate",
                "q": "has:comment",
                "threshold": 80,
            },
        )

    def test_get_configuration_ignores_component_for_mt(self) -> None:
        addon = AutoTranslateAddon(
            Addon(
                configuration={
                    "component": 123,
                    "q": "state:<translated",
                    "auto_source": "mt",
                    "engines": ["weblate"],
                    "threshold": 80,
                    "mode": "translate",
                }
            )
        )

        self.assertEqual(
            addon.get_configuration(),
            {
                "auto_source": "mt",
                "component": None,
                "engines": ["weblate"],
                "mode": "translate",
                "q": "state:<translated",
                "threshold": 80,
            },
        )

    def test_get_configuration_ignores_threshold_for_others(self) -> None:
        addon = AutoTranslateAddon(
            Addon(
                configuration={
                    "component": "",
                    "q": "state:<translated",
                    "auto_source": "others",
                    "threshold": 50,
                    "mode": "translate",
                }
            )
        )

        self.assertEqual(
            addon.get_configuration(),
            {
                "auto_source": "others",
                "component": None,
                "engines": [],
                "mode": "translate",
                "q": "state:<translated",
                "threshold": DEFAULT_AUTO_TRANSLATE_THRESHOLD,
            },
        )

    def test_generate_file_form_serializes_configuration(self) -> None:
        addon = GenerateFileAddon(Addon(component=None, project=None))
        form = GenerateForm(
            None,
            addon,
            data={
                "filename": "stats-{{ language_code }}.txt",
                "template": "{{ language_code }}",
            },
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.serialize_form(),
            {
                "scope": "translation",
                "filename": "stats-{{ language_code }}.txt",
                "template": "{{ language_code }}",
            },
        )

    def test_generate_file_form_rejects_excessive_template(self) -> None:
        addon = GenerateFileAddon(Addon(component=None, project=None))
        form = GenerateForm(
            None,
            addon,
            data={
                "filename": "stats-{{ language_code }}.txt",
                "template": '{{ language_code|center:"1048577" }}',
            },
        )
        self.assertFalse(form.is_valid())
        self.assertIn("template", form.errors)

    def test_generate_file_runtime_configuration_is_normalized(self) -> None:
        addon = GenerateFileAddon(
            Addon(
                configuration={
                    "filename": "stats-{{ language_code }}.txt",
                    "template": "{{ language_code }}",
                }
            )
        )

        self.assertEqual(
            addon.configuration,
            {
                "scope": "translation",
                "filename": "stats-{{ language_code }}.txt",
                "template": "{{ language_code }}",
            },
        )

    def test_properties_sort_form_serializes_configuration(self) -> None:
        addon = PropertiesSortAddon(Addon())
        form = PropertiesSortAddonForm(
            None,
            addon,
            data={"case_sensitive": "on"},
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.serialize_form(), {"case_sensitive": True})

    def test_properties_sort_configuration_defaults_missing_values(self) -> None:
        addon = PropertiesSortAddon(Addon(configuration={}))

        self.assertEqual(addon.get_configuration(), {"case_sensitive": False})

    def test_git_squash_form_serializes_configuration(self) -> None:
        addon = GitSquashAddon(Addon())
        form = GitSquashForm(
            None,
            addon,
            data={
                "squash": "language",
                "append_trailers": "",
                "commit_message": "Squashed translations",
            },
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.serialize_form(),
            {
                "squash": "language",
                "append_trailers": False,
                "commit_message": "Squashed translations",
            },
        )

    def test_git_squash_configuration_defaults_missing_values(self) -> None:
        addon = GitSquashAddon(Addon(configuration={}))

        self.assertEqual(
            addon.get_configuration(),
            {
                "squash": "all",
                "append_trailers": True,
                "commit_message": "",
            },
        )


class BulkEditAddonTest(ViewTestCase):
    def test_author_query_retains_configured_authority(self) -> None:
        unit = self.get_unit()
        unit.translate(self.user, "Original target", STATE_TRANSLATED)
        addon = BulkEditAddon.create(
            acting_user=self.user,
            component=self.component,
            run=False,
            configuration={
                "q": f"id:{unit.pk} changed_by:{self.user.username}",
                "state": -1,
                "search": "Original",
                "replacement": "Updated",
                "search_type": "text",
                "add_labels": [],
                "remove_labels": [],
                "add_flags": "",
                "remove_flags": "",
            },
        )
        permission = Permission.objects.get(codename="contribution.view_author")
        for role in Role.objects.filter(permissions=permission):
            role.permissions.remove(permission)
        self.user.clear_permissions_cache()
        self.assertFalse(
            self.user.has_perm("contribution.view_author", unit.translation)
        )
        addon.component_update(self.component)
        unit.refresh_from_db()
        self.assertIn("Updated", unit.target)
        self.assertEqual(
            unit.change_set.filter(action=ActionEvents.REPLACE).latest("pk").user,
            addon.user,
        )

    def test_replacement_and_clearing(self) -> None:
        unit = self.get_unit()
        unit.translate(self.user, "Original target", STATE_TRANSLATED)
        addon = BulkEditAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            run=False,
            configuration={
                "q": f"id:{unit.pk}",
                "state": -1,
                "search_type": "regex",
                "search": "(Original) (target)",
                "replacement": r"\g<2> \g<1>",
                "add_labels": [],
                "remove_labels": [],
                "add_flags": "",
                "remove_flags": "",
            },
        )
        addon.component_update(self.component)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "target Original\n")
        change = unit.change_set.filter(action=ActionEvents.REPLACE).latest("pk")
        self.assertEqual(change.user, addon.user)
        addon.instance.configuration.update(
            state=STATE_EMPTY, search="", replacement=""
        )
        addon.component_update(self.component)
        unit.refresh_from_db()
        self.assertEqual((unit.target, unit.state), ("", STATE_EMPTY))
        change = unit.change_set.filter(action=ActionEvents.BULK_EDIT).latest("pk")
        self.assertEqual(change.user, addon.user)

    def test_bulk(self) -> None:
        label = self.project.label_set.create(name="test", color="navy")
        self.assertTrue(BulkEditAddon.can_install(component=self.component))
        addon = BulkEditAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "q": "state:translated",
                "state": -1,
                "add_labels": ["test"],
                "remove_labels": [],
                "add_flags": "",
                "remove_flags": "",
            },
        )
        addon.component_update(self.component)
        self.assertEqual(label.unit_set.count(), 1)
        change = Change.objects.get(
            action=ActionEvents.LABEL_ADD,
            unit=Unit.objects.get(labels=label),
            details__label=label.name,
        )
        self.assertEqual(change.user, addon.user)
        self.assertEqual(change.author, addon.user)

    def test_translation_flags(self) -> None:
        unit = self.get_unit()
        addon = BulkEditAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "q": f"language:{unit.translation.language.code}",
                "state": -1,
                "add_labels": [],
                "remove_labels": [],
                "add_flags": "",
                "remove_flags": "",
                "add_translation_flags": "read-only",
                "remove_translation_flags": "",
            },
        )
        addon.component_update(self.component)
        unit.refresh_from_db()
        self.assertTrue(unit.readonly)
        self.assertEqual(unit.source_unit.extra_flags, "")

    def test_flags_history(self) -> None:
        unit = self.get_unit()
        addon = BulkEditAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={
                "q": f"id:{unit.pk}",
                "state": -1,
                "add_labels": [],
                "remove_labels": [],
                "add_flags": "read-only",
                "remove_flags": "",
            },
        )
        addon.component_update(self.component)
        unit.refresh_from_db()
        self.assertTrue(unit.readonly)
        change = unit.change_set.get(action=ActionEvents.EXTRA_FLAGS)
        self.assertEqual(
            (change.user, change.author, change.old, change.target),
            (addon.user, addon.user, "", "read-only"),
        )
        self.assertEqual(
            list(
                unit.translation.unit_set.search(
                    "change_action:extra-flags-updated", user=self.user
                )
            ),
            [unit],
        )

    def test_create(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        label = self.project.label_set.create(name="test", color="navy")
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": "weblate.flags.bulk"},
            follow=True,
        )
        self.assertContains(response, "Configure add-on")
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.flags.bulk",
                "form": "1",
                "q": "state:translated",
                "state": -1,
                "add_labels": [label.pk],
                "remove_labels": [],
                "add_flags": "",
                "remove_flags": "",
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")


class CDNJSAddonTest(ViewTestCase):
    def create_component(self):
        return self.create_json_mono()

    def test_selector_is_bounded_in_worker(self) -> None:
        self.assertEqual(
            extract_cdn_strings("<p class='l10n'>Hello</p>", ".l10n", 5),
            ["Hello"],
        )
        with (
            patch(
                "weblate.addons.tasks.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["cdn_worker"], 5),
            ) as run,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            extract_cdn_strings("<p>Hello</p>", "p ~ p", 5)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        self.assertEqual(run.call_args.kwargs["env"], {"PYTHONUTF8": "1"})

    def test_macos_worker_rejects_large_input_before_parsing(self) -> None:
        with (
            patch("weblate.addons.tasks.cdn_input_limit", return_value=256 * 1024),
            patch("weblate.addons.tasks.subprocess.run") as run,
            patch("weblate.addons.tasks.json.dumps") as dumps,
            self.assertRaises(CDNProcessingLimitError),
        ):
            extract_cdn_strings("x" * (256 * 1024), ".l10n", 5)
        run.assert_not_called()
        dumps.assert_not_called()

    def test_macos_worker_uses_smaller_input_limit(self) -> None:
        with patch("weblate.addons.tasks.sys.platform", "darwin"):
            self.assertEqual(cdn_input_limit(), 256 * 1024)

    def test_large_local_html_is_rejected_before_reading(self) -> None:
        with (
            patch("weblate.addons.tasks.cdn_input_limit", return_value=1),
            patch.object(Path, "read_text") as read,
            self.assertRaises(CDNProcessingLimitError),
        ):
            read_component_file(self.component, "html/en.html")
        read.assert_not_called()

    @override_settings(ALLOWED_ASSET_SIZE=17)
    def test_remote_html_respects_asset_size_limit(self) -> None:
        with patch(
            "weblate.addons.tasks.fetch_restricted_asset_url",
            return_value=SimpleNamespace(text="<p>Hello</p>"),
        ) as fetch:
            self.assertEqual(
                read_cdn_file(self.component, "https://example.com/index.html"),
                "<p>Hello</p>",
            )
        self.assertEqual(fetch.call_args.kwargs["max_response_size"], 17)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_selector_timeout_records_alert(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "page.html",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
            run=False,
        )
        with (
            patch("weblate.addons.tasks.read_cdn_file", return_value="<p>Hello</p>"),
            patch(
                "weblate.addons.tasks.extract_cdn_strings",
                side_effect=subprocess.TimeoutExpired(["cdn_worker"], 20),
            ),
        ):
            errors = parse_cdn_html(addon.instance, self.component)

        self.assertEqual(len(errors), 1)
        self.assertIn("resource limit", errors[0]["error"])

    def test_sanitize_legacy_remote_alerts(self) -> None:
        migration = importlib.import_module(
            "weblate.trans.migrations.0127_sanitize_cdn_addon_alert_urls"
        )
        self.component.add_alert(
            "CDNAddonError",
            occurrences=[
                {
                    "filename": "HtTpS://deploy:secret@cdn.example.org/a.html?token=secret",
                    "error": "Could not fetch secret URL",
                },
                {
                    "filename": "https://cdn.example.org/long.html#secret",
                    "error": "Translation text too long",
                },
                {"filename": "docs/index.html", "error": "Local file missing"},
            ],
        )
        for _ in range(2):
            migration.sanitize_cdn_addon_alert_urls(
                apps, SimpleNamespace(connection=connection)
            )
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(
            alert.details["occurrences"],
            [
                {
                    "filename": "Remote source",
                    "error": "Could not read remote source",
                },
                {
                    "filename": "Remote source",
                    "error": "Translation text too long",
                },
                {"filename": "docs/index.html", "error": "Local file missing"},
            ],
        )

    def create_addon(
        self,
        *,
        component: Component,
        configuration: dict[str, object],
        run: bool = True,
    ) -> CDNJSAddon:
        with self.captureOnCommitCallbacks(execute=True):
            return CDNJSAddon.create(
                acting_user=get_test_actor(self),
                component=component,
                configuration=configuration,
                run=run,
            )

    @override_settings(LOCALIZE_CDN_URL=None)
    def test_noconfigured(self) -> None:
        self.assertFalse(CDNJSAddon.can_install(component=self.component))

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_integration_instructions_separate_from_settings(self) -> None:
        self.make_manager()
        url = reverse("addons", kwargs=self.kw_component)
        response = self.client.post(url, {"name": CDNJSAddon.name})
        self.assertContains(response, 'id="addon-form"')
        self.assertNotContains(response, "Integration instructions")

        response = self.client.post(
            url,
            {
                "name": CDNJSAddon.name,
                "form": "1",
                "threshold": 0,
                "css_selector": ".l10n",
                "files": "",
                "cookie_name": "",
            },
        )
        addon = self.component.addon_set.get(name=CDNJSAddon.name)
        self.assertRedirects(response, addon.get_absolute_url())
        response = self.client.post(addon.get_absolute_url(), {"threshold": 101})
        self.assertTrue(response.context["form"].errors)
        self.assertContains(response, CDNJSAddon(addon).cdn_js_url)
        self.assertContains(response, CDNJSAddon(addon).cdn_manifest_url)
        content = response.content.decode()
        self.assertLess(
            content.index('id="addon-integration-title"'),
            content.index('id="addon-form"'),
        )
        self.assertLess(content.index("</section>"), content.index('id="addon-form"'))
        addon.refresh_from_db()
        self.assertEqual(addon.configuration["threshold"], 0)

    def test_events(self) -> None:
        self.assertIn(AddonEvent.EVENT_POST_REMOVE, CDNJSAddon.events)
        self.assertIn(AddonEvent.EVENT_POST_UPDATE, CDNJSAddon.events)
        self.assertNotIn(AddonEvent.EVENT_COMPONENT_UPDATE, CDNJSAddon.events)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_is_queued_after_commit(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "html/en.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
            run=False,
        )

        with patch("weblate.addons.cdn.cdn_parse_html.delay_on_commit") as mocked_delay:
            outcome = addon.daily_component(self.component, activity_log_id=123)

        mocked_delay.assert_called_once_with(
            addon.instance.id,
            self.component.id,
            activity_log_id=123,
        )
        self.assertEqual(outcome, AddonEventOutcome.pending())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_exception_updates_activity_log(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "empty.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
            run=False,
        )
        activity = AddonActivityLog.objects.create(
            addon=addon.instance,
            component=self.component,
            event=AddonEvent.EVENT_DAILY,
            status=AddonActivityLog.Status.PENDING,
        )

        with (
            patch("weblate.addons.tasks.read_component_file", return_value=""),
            patch("weblate.utils.errors.report_error"),
        ):
            task_result = cdn_parse_html.apply(
                args=(addon.instance.id, self.component.id),
                kwargs={"activity_log_id": activity.id},
                throw=False,
            )

        self.assertTrue(task_result.successful())
        activity.refresh_from_db()
        self.assertEqual(activity.status, AddonActivityLog.Status.ERROR)
        self.assertIn("HTML processing failed", str(activity.details["result"]))

    @override_settings(
        ALLOWED_ASSET_DOMAINS=["*"],
        ASSET_RESTRICT_PRIVATE=True,
        ASSET_PRIVATE_ALLOWLIST=[],
    )
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    @http_mock.activate
    def test_form_rejects_private_remote_file_before_request(
        self, mocked_getaddrinfo
    ) -> None:
        form = CDNJSAddon.get_add_form(
            self.user,
            component=self.component,
            data={
                "threshold": 0,
                "files": "HTTPS://private.example.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
        )

        assert form is not None
        self.assertFalse(form.is_valid())

        mocked_getaddrinfo.assert_called_once_with("private.example.com", None, type=1)
        self.assertEqual(len(http_mock.calls), 0)
        self.assertIn("internal or non-public address", str(form.errors["files"]))

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn(self) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))

        # Install addon
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
        )

        # Check generated files
        self.assertTrue(os.path.isdir(addon.cdn_path("")))
        jsname = addon.cdn_path("weblate.js")
        self.assertTrue(os.path.isfile(jsname))

        # Translate some content
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.component.commit_pending("test", None)

        # Check translation files
        content = Path(jsname).read_text(encoding="utf-8")
        self.assertIn(".l10n", content)
        self.assertIn('"cs"', content)
        self.assertTrue(os.path.isfile(addon.cdn_path("cs.json")))
        manifest = json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())
        validate_schema(manifest, "weblate-cdn-manifest.schema.json")
        translation_bytes = Path(addon.cdn_path("cs.json")).read_bytes()
        self.assertEqual(manifest["schemaVersion"], 1)
        self.assertEqual(
            manifest["locales"]["cs"],
            [
                {
                    "url": "cs.json",
                    "sha256": hashlib.sha256(translation_bytes).hexdigest(),
                    "size": len(translation_bytes),
                }
            ],
        )

        translation = self.get_translation()
        with self.captureOnCommitCallbacks(execute=True):
            translation.remove(self.user)
        self.assertNotIn('"cs"', Path(jsname).read_text(encoding="utf-8"))
        self.assertFalse(os.path.isfile(addon.cdn_path("cs.json")))
        self.assertNotIn(
            "cs",
            json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())["locales"],
        )

        # Configuration
        response = self.client.get(addon.instance.get_absolute_url())
        self.assertContains(response, addon.cdn_js_url)
        self.assertContains(response, addon.cdn_manifest_url)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_empty_above_threshold(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 100,
                "files": "",
                "cookie_name": "",
                "css_selector": ".l10n",
            },
        )
        self.assertEqual(
            json.loads(Path(addon.cdn_path("manifest.json")).read_bytes()),
            {"schemaVersion": 1, "locales": {}},
        )

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_failure_preserves_previous_publication(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "",
                "cookie_name": "",
                "css_selector": ".l10n",
            },
        )
        manifest = Path(addon.cdn_path("manifest.json"))
        previous = manifest.read_bytes()
        stale = Path(addon.cdn_path("stale.json"))
        stale.write_bytes(b"stale")
        for method in ("write_cdn_bytes", "write_cdn_json"):
            with (
                self.subTest(method=method),
                patch.object(addon, method, side_effect=OSError("write failed")),
                self.assertRaisesMessage(OSError, "write failed"),
            ):
                addon.publish_localization(self.component)
            self.assertEqual(manifest.read_bytes(), previous)
            self.assertTrue(stale.exists())

        with (
            patch(
                "weblate.addons.cdn.content_metadata",
                return_value={"sha256": "invalid", "size": 1},
            ),
            self.assertRaises(jsonschema.exceptions.ValidationError),
        ):
            addon.publish_localization(self.component)
        self.assertEqual(manifest.read_bytes(), previous)
        self.assertTrue(stale.exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract(self) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )

        # Install addon
        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "html/en.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
        )

        # Verify strings
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 14
        )

    def test_extract_local_html_holds_checkout_lock(self) -> None:
        repository = self.component.repository
        resolve = repository.resolve_symlinks

        def check_resolution(filename):
            self.assertTrue(repository.lock.is_read_locked)
            return resolve(filename)

        def check_read(*args, **kwargs):
            self.assertTrue(repository.lock.is_read_locked)
            msg = "read failed"
            raise OSError(msg)

        with (
            patch.object(
                repository, "resolve_symlinks", side_effect=check_resolution
            ) as check,
            patch.object(Path, "read_text", side_effect=check_read) as read,
            self.assertRaisesMessage(OSError, "read failed"),
        ):
            read_component_file(self.component, "html/en.html")

        check.assert_called_once_with("html/en.html")
        read.assert_called_once()
        self.assertFalse(repository.lock.is_read_locked)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_reads_streamed_remote_html(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://cdn.example.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
            run=False,
        )
        response = httpx2.Response(
            200,
            request=httpx2.Request("GET", "https://cdn.example.com/messages.html"),
            content=b"<html><body><div class='l10n'>Remote string</div></body></html>",
        )

        def fetch_without_lock(*args, **kwargs):
            self.assertFalse(self.component.repository.lock.is_read_locked)
            return response

        with patch(
            "weblate.addons.tasks.fetch_restricted_asset_url",
            side_effect=fetch_without_lock,
        ):
            errors = parse_cdn_html(addon.instance, self.component)

        self.assertEqual(errors, [])
        self.assertTrue(
            self.component.source_translation.unit_set.filter(
                source="Remote string"
            ).exists()
        )

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_handles_remote_http_error(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "HtTpS://cdn-user:cdn-password@example.com/cdn-path?token=cdn-token",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
            run=False,
        )

        with patch(
            "weblate.addons.tasks.fetch_restricted_asset_url",
            side_effect=httpx2.ConnectError("cdn-exception"),
        ) as fetch:
            errors = parse_cdn_html(addon.instance, self.component)

        fetch.assert_called_once()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["error"], "Could not read remote source")
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(errors, alert.details["occurrences"])
        self.assertEqual(
            alert.details["occurrences"][0]["addon_id"], str(addon.instance.pk)
        )

        change = Change.objects.get(alert=alert, action=ActionEvents.ALERT)
        for url in (
            self.component.get_absolute_url(),
            reverse("api:change-detail", kwargs={"pk": change.pk}),
        ):
            response = self.client.get(url)
            self.assertContains(response, "Remote source (line 1)")
            for secret in (
                "cdn-user",
                "cdn-password",
                "cdn-path",
                "cdn-token",
                "cdn-exception",
            ):
                self.assertNotContains(response, secret)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_reports_oversized_string(self) -> None:
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://cdn-user:cdn-password@example.com/cdn-path?token=cdn-token",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
            run=False,
        )
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        response = httpx2.Response(
            200,
            content=(
                f"<html><body><div class='l10n'>Remote string</div>"
                f"<div class='l10n'>{oversized}</div></body></html>".encode()
            ),
        )

        with patch(
            "weblate.addons.tasks.fetch_restricted_asset_url",
            return_value=response,
        ):
            errors = parse_cdn_html(addon.instance, self.component)

        self.assertEqual(
            [(error["filename"], error["error"]) for error in errors],
            [("Remote source (line 1)", "Translation text too long")],
        )
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(errors, alert.details["occurrences"])
        self.assertEqual(
            alert.details["occurrences"][0]["addon_id"], str(addon.instance.pk)
        )
        units = self.component.source_translation.unit_set
        self.assertTrue(units.filter(source="Remote string").exists())
        self.assertFalse(units.filter(source=oversized).exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_post_update(self) -> None:
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        addon = self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "html/en.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
            run=False,
        )

        with self.captureOnCommitCallbacks(execute=True):
            addon.post_update(self.component, "", False, [])

        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 14
        )

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_broken(self) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )

        # Install addon
        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "html/missing.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
        )

        # Verify strings
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        # The error should be there
        self.assertTrue(self.component.alert_set.filter(name="CDNAddonError").exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_extract_refuses_outside_repository(self) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )

        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "../../../../../etc/hosts",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
        )

        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertIn("parent directory", alert.details["occurrences"][0]["error"])

    @http_mock.activate
    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(
        LOCALIZE_CDN_URL="http://localhost/",
        ALLOWED_ASSET_DOMAINS=[".allowed.com"],
        ASSET_RESTRICT_PRIVATE=False,
    )
    def test_extract_refuses_disallowed_remote_domain(self) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )

        http_mock.register(
            "GET",
            "https://blocked.example.com/messages.html",
            status_code=200,
            text="<html></html>",
        )
        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://blocked.example.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
        )

        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(
            alert.details["occurrences"][0]["error"], "Could not read remote source"
        )
        self.assertEqual(len(http_mock.calls), 0)

    @http_mock.activate
    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(
        LOCALIZE_CDN_URL="http://localhost/", ALLOWED_ASSET_DOMAINS=[".allowed.com"]
    )
    @patch("weblate.utils.requests._get_response_peer_ip", return_value="93.184.216.34")
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    def test_extract_refuses_disallowed_remote_redirect_domain(
        self, _mocked_getaddrinfo, _mocked_get_peer
    ) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )

        http_mock.register(
            "GET",
            "https://cdn.allowed.com/messages.html",
            status_code=302,
            headers={"Location": "https://blocked.example.com/messages.html"},
        )
        http_mock.register(
            "GET",
            "https://blocked.example.com/messages.html",
            status_code=200,
            text="<html><body><div class='l10n'>Blocked</div></body></html>",
        )

        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://cdn.allowed.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": "*",
            },
        )

        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(
            alert.details["occurrences"][0]["error"], "Could not read remote source"
        )
        self.assertNotIn(
            "https://blocked.example.com/messages.html",
            [call.request.url for call in http_mock.calls],
        )

    @http_mock.activate
    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    def test_extract_refuses_private_remote_url(self, mocked_getaddrinfo) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        http_mock.register(
            "GET",
            "https://private.example.com/messages.html",
            status_code=200,
            text="<html><body><div class='l10n'>Private</div></body></html>",
        )

        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://private.example.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
        )

        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        self.assertGreaterEqual(mocked_getaddrinfo.call_count, 1)
        self.assertEqual(len(http_mock.calls), 0)
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(
            alert.details["occurrences"][0]["error"], "Could not read remote source"
        )

    @http_mock.activate
    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    @patch("weblate.utils.requests._get_response_peer_ip", return_value="93.184.216.34")
    @patch("weblate.utils.outbound.socket.getaddrinfo")
    def test_extract_refuses_private_remote_redirect(
        self, mocked_getaddrinfo, mocked_get_peer
    ) -> None:
        def getaddrinfo(hostname, *_args, **_kwargs):
            address = (
                "127.0.0.1" if hostname == "private.example.com" else "93.184.216.34"
            )
            return [(0, 0, 0, "", (address, 443))]

        mocked_getaddrinfo.side_effect = getaddrinfo
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        http_mock.register(
            "GET",
            "https://public.example.com/messages.html",
            status_code=302,
            headers={"Location": "https://private.example.com/messages.html"},
        )
        http_mock.register(
            "GET",
            "https://private.example.com/messages.html",
            status_code=200,
            text="<html><body><div class='l10n'>Private</div></body></html>",
        )

        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://public.example.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
        )

        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        self.assertGreaterEqual(mocked_getaddrinfo.call_count, 2)
        self.assertGreaterEqual(mocked_get_peer.call_count, 1)
        alert = self.component.alert_set.get(name="CDNAddonError")
        self.assertEqual(
            alert.details["occurrences"][0]["error"], "Could not read remote source"
        )
        self.assertNotIn(
            "https://private.example.com/messages.html",
            [call.request.url for call in http_mock.calls],
        )

    @http_mock.activate
    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(
        LOCALIZE_CDN_URL="http://localhost/",
        ASSET_PRIVATE_ALLOWLIST=["private.example.com"],
    )
    @patch("weblate.utils.requests._get_response_peer_ip")
    @patch("weblate.utils.outbound.socket.getaddrinfo")
    def test_extract_allows_allowlisted_private_remote_url(
        self, mocked_getaddrinfo, mocked_get_peer
    ) -> None:
        self.make_manager()
        self.assertTrue(CDNJSAddon.can_install(component=self.component))
        self.assertEqual(
            Unit.objects.filter(translation__component=self.component).count(), 8
        )
        http_mock.register(
            "GET",
            "https://private.example.com/messages.html",
            status_code=200,
            text="<html><body><div class='l10n'>Allowed private</div></body></html>",
        )

        self.create_addon(
            component=self.component,
            configuration={
                "threshold": 0,
                "files": "https://private.example.com/messages.html",
                "cookie_name": "django_languages",
                "css_selector": ".l10n",
            },
        )

        self.assertTrue(
            Unit.objects.filter(
                translation__component=self.component, source="Allowed private"
            ).exists()
        )
        mocked_getaddrinfo.assert_not_called()
        mocked_get_peer.assert_not_called()
        self.assertFalse(self.component.alert_set.filter(name="CDNAddonError").exists())


class AddonIntegrationInstructionsTest(ViewTestCase):
    def test_instructions_during_installation(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        for addon_class, text in (
            (WebhookAddon, "JSON POST requests"),
            (SlackWebhookAddon, "incoming webhook in Slack"),
            (FedoraMessagingAddon, "AMQP broker connection"),
        ):
            with self.subTest(addon=addon_class.name):
                response = self.client.post(
                    reverse("manage-addons"), {"name": addon_class.name}
                )
                self.assertContains(response, text)
                self.assertContains(response, 'id="management-menu"')
                self.assertContains(response, "Integration instructions", count=1)
                content = response.content.decode()
                self.assertLess(
                    content.index('id="addon-integration-title"'),
                    content.index('id="addon-form"'),
                )

    @mock_dns("example.com")
    def test_instructions_with_invalid_settings(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        for addon_class in (WebhookAddon, SlackWebhookAddon, FedoraMessagingAddon):
            with self.subTest(addon=addon_class.name):
                addon = addon_class.create(
                    acting_user=self.user,
                    run=False,
                    configuration={"webhook_url": "https://example.com/secret-hook"}
                    if addon_class is not FedoraMessagingAddon
                    else {"amqp_url": "amqp://user:secret-password@example.com"},
                )
                for response in (
                    self.client.get(addon.instance.get_absolute_url()),
                    self.client.post(addon.instance.get_absolute_url(), {"form": "1"}),
                ):
                    self.assertContains(response, "Integration instructions", count=1)
                    content = response.content.decode()
                    instructions = content.split('id="addon-integration-title"', 1)[
                        1
                    ].split("</section>", 1)[0]
                    self.assertNotIn("secret-hook", instructions)
                    self.assertNotIn("secret-password", instructions)
                    self.assertLess(
                        content.index("</section>"), content.index('id="addon-form"')
                    )
                self.assertTrue(response.context["form"].errors)


class CDNFilePathValidationTest(SimpleTestCase):
    def test_rejects_unsafe_output_names(self) -> None:
        for filename in (
            "de/../../victim/title.txt",
            "/absolute/victim/title.txt",
            "C:\\victim\\title.txt",
        ):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                CDNFilesAddon.validate_output_filename(filename)


class CDNFilesAddonTest(ViewTestCase):
    def create_component(self):
        return self.create_json_mono()

    def assert_manifest(
        self, addon: CDNFilesAddon, locales: dict[str, list[str]]
    ) -> None:
        expected = {}
        for language, filenames in locales.items():
            entries = []
            for filename in sorted(filenames):
                content = Path(addon.cdn_path(filename)).read_bytes()
                entries.append(
                    {
                        "url": filename,
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "size": len(content),
                    }
                )
            expected[language] = entries
        manifest = json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())
        validate_schema(manifest, "weblate-cdn-manifest.schema.json")
        self.assertEqual(manifest, {"schemaVersion": 1, "locales": expected})

    @override_settings(LOCALIZE_CDN_URL=None)
    def test_noconfigured(self) -> None:
        self.assertFalse(CDNFilesAddon.can_install(component=self.component))

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_needs_component(self) -> None:
        self.assertFalse(CDNFilesAddon.can_install(project=self.project))

    def test_events(self) -> None:
        self.assertIn(AddonEvent.EVENT_COMPONENT_UPDATE, CDNFilesAddon.events)
        self.assertIn(AddonEvent.EVENT_POST_REMOVE, CDNFilesAddon.events)
        self.assertIn(AddonEvent.EVENT_POST_UPDATE, CDNFilesAddon.events)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_mono(self) -> None:
        self.make_manager()
        self.assertTrue(CDNFilesAddon.can_install(component=self.component))

        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )

        source = self.component.source_translation
        translation = self.get_translation()
        source_filename = source.get_filename()
        translation_filename = translation.get_filename()
        self.assertIsNotNone(source_filename)
        self.assertIsNotNone(translation_filename)

        self.assertEqual(
            Path(addon.cdn_path("en.json")).read_bytes(),
            get_optional_path(source_filename).read_bytes(),
        )
        self.assertEqual(
            Path(addon.cdn_path("cs.json")).read_bytes(),
            get_optional_path(translation_filename).read_bytes(),
        )

        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.component.commit_pending("test", None)

        self.assertEqual(
            Path(addon.cdn_path("cs.json")).read_bytes(),
            get_optional_path(translation_filename).read_bytes(),
        )
        self.assertIn(
            "Nazdar svete", Path(addon.cdn_path("cs.json")).read_text(encoding="utf-8")
        )
        self.assert_manifest(addon, {"en": ["en.json"], "cs": ["cs.json"]})

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_configuration(self) -> None:
        self.make_manager()
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )

        response = self.client.get(addon.instance.get_absolute_url())
        self.assertContains(response, addon.cdn_files_url)
        self.assertContains(response, addon.cdn_manifest_url)
        self.assertContains(response, "Integration instructions", count=1)
        self.assertNotContains(response, 'id="addon-form"')
        self.assertNotContains(response, 'value="Save"')
        self.assertNotContains(response, "This add-on has no settings.")

        before_changes = Change.objects.count()
        response = self.client.post(addon.instance.get_absolute_url(), {"form": "1"})
        self.assertRedirects(response, addon.instance.get_absolute_url())
        self.assertEqual(Change.objects.count(), before_changes)
        addon.instance.refresh_from_db()
        self.assertEqual(addon.instance.configuration, {})

        response = self.client.post(addon.instance.get_absolute_url(), {"delete": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Addon.objects.filter(pk=addon.instance.pk).exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_install_redirects_to_instructions(self) -> None:
        self.make_manager()
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {"name": CDNFilesAddon.name},
        )
        addon = self.component.addon_set.get(name=CDNFilesAddon.name)
        self.assertRedirects(
            response, addon.get_absolute_url(), fetch_redirect_response=False
        )
        response = self.client.get(addon.get_absolute_url())
        self.assertContains(
            response, "Add-on installed, please review integration instructions."
        )
        self.assertContains(response, CDNFilesAddon(addon).cdn_files_url)

        self.project.remove_user(self.user)
        self.user.groups.clear()
        self.assertEqual(self.client.get(addon.get_absolute_url()).status_code, 403)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_component_update_removes_stale_files(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        stale_file = Path(addon.cdn_path("de.json"))
        stale_file.write_text("stale", encoding="utf-8")

        with self.captureOnCommitCallbacks(execute=True):
            addon.component_update(self.component)

        self.assertFalse(stale_file.exists())
        self.assertTrue(os.path.isfile(addon.cdn_path("en.json")))
        self.assertTrue(os.path.isfile(addon.cdn_path("cs.json")))

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_removes_rejected_outputs(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        checkout = Path(self.component.full_path)
        target = checkout / self.get_translation().filename
        lstat = Path.lstat

        def simulate_symlink(path):
            if path == target:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return lstat(path)

        with patch.object(Path, "lstat", simulate_symlink):
            addon.post_update(self.component, "", False, [])
        self.assert_manifest(addon, {"en": ["en.json"]})
        self.assertFalse(Path(addon.cdn_path("cs.json")).exists())

        def simulate_symlinked_directory(path):
            if path == target.parent:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return lstat(path)

        with patch.object(Path, "lstat", simulate_symlinked_directory):
            addon.post_update(self.component, "", False, [])
        self.assert_manifest(addon, {})
        self.assertFalse(Path(addon.cdn_path("en.json")).exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_linked_cdn_files_holds_checkout_and_publication_locks(self) -> None:
        linked = self.create_link_existing(
            file_format=self.component.file_format,
            filemask=self.component.filemask,
            template=self.component.template,
        )
        repository_lock = linked.repository.lock
        self.assertEqual(repository_lock.name, self.component.repository.lock.name)
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self),
            component=linked,
            configuration={},
            run=False,
        )
        publication_lock = WeblateLock(scope=LockScope.CDN_FILES, key=addon.instance.pk)
        copy_file = addon.copy_cdn_file
        cleanup = addon.delete_stale_cdn_files

        def assert_copy_locked(source: str, filename: str) -> None:
            self.assertTrue(repository_lock.is_read_locked)
            self.assertTrue(publication_lock.is_locked)
            copy_file(source, filename)

        def assert_cleanup_locked(expected: set[str]) -> None:
            self.assertTrue(repository_lock.is_read_locked)
            self.assertTrue(publication_lock.is_locked)
            cleanup(expected)

        with (
            patch("weblate.addons.cdn.WeblateLock", return_value=publication_lock),
            patch.object(
                addon, "copy_cdn_file", side_effect=assert_copy_locked
            ) as copy,
            patch.object(
                addon, "delete_stale_cdn_files", side_effect=assert_cleanup_locked
            ) as remove,
        ):
            addon.publish_files(linked)

        self.assertGreater(copy.call_count, 0)
        remove.assert_called_once()
        self.assertFalse(repository_lock.is_read_locked)
        self.assertFalse(publication_lock.is_locked)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_post_update_refreshes_file_bytes(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        translation = self.get_translation()
        filename = translation.get_filename()
        self.assertIsNotNone(filename)

        get_optional_path(filename).write_bytes(b'{"hello": "updated"}\n')
        addon.post_update(self.component, "", False, [])

        self.assertEqual(
            Path(addon.cdn_path("cs.json")).read_bytes(),
            get_optional_path(filename).read_bytes(),
        )
        self.assert_manifest(addon, {"en": ["en.json"], "cs": ["cs.json"]})

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_write_failure_preserves_previous_publication(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        manifest = Path(addon.cdn_path("manifest.json"))
        previous = manifest.read_bytes()
        stale = Path(addon.cdn_path("stale.json"))
        stale.write_bytes(b"stale")
        for method in ("copy_cdn_file", "write_cdn_bytes"):
            with (
                self.subTest(method=method),
                patch.object(addon, method, side_effect=OSError("write failed")),
                self.assertRaisesMessage(OSError, "write failed"),
            ):
                addon.publish_files(self.component)
            self.assertEqual(manifest.read_bytes(), previous)
            self.assertTrue(stale.exists())

        with (
            patch(
                "weblate.addons.cdn.content_metadata",
                return_value={"sha256": "a" * 64, "size": -1},
            ),
            self.assertRaises(jsonschema.exceptions.ValidationError),
        ):
            addon.publish_files(self.component)
        self.assertEqual(manifest.read_bytes(), previous)
        self.assertTrue(stale.exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_skips_missing_files(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        with patch.object(
            addon,
            "get_translations",
            return_value=[
                SimpleNamespace(
                    language=self.translation.language,
                    component=self.component,
                    filename="missing.json",
                )
            ],
        ):
            addon.publish_files(self.component)
        self.assert_manifest(addon, {})
        self.assertFalse(Path(addon.cdn_path("cs.json")).exists())

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_encodes_file_urls(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        with (
            patch.object(addon, "get_translations", return_value=[self.translation]),
            patch.object(addon, "get_output_filename", return_value="cs/file #?.json"),
        ):
            addon.publish_files(self.component)
        manifest = json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())
        validate_schema(manifest, "weblate-cdn-manifest.schema.json")
        self.assertEqual(manifest["locales"]["cs"][0]["url"], "cs/file%20%23%3F.json")

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_empty_translation_file(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        translation = self.get_translation()
        get_optional_path(translation.get_filename()).write_bytes(b"")
        addon.publish_files(self.component)
        self.assert_manifest(addon, {"en": ["en.json"], "cs": ["cs.json"]})
        self.assertEqual(Path(addon.cdn_path("cs.json")).read_bytes(), b"")

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_manifest_filename_is_reserved(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        manifest = Path(addon.cdn_path("manifest.json"))
        previous = manifest.read_bytes()
        with (
            patch.object(addon, "get_output_filename", return_value="manifest.json"),
            patch.object(addon, "copy_cdn_file") as copy_file,
            self.assertRaisesRegex(ValueError, "manifest.json"),
        ):
            addon.publish_files(self.component)
        copy_file.assert_not_called()
        self.assertEqual(manifest.read_bytes(), previous)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_publish_rejects_unsafe_output_name(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        with (
            patch.object(
                addon,
                "get_output_filename",
                return_value="de/../../victim/title.txt",
            ),
            patch.object(addon, "copy_cdn_file") as copy_file,
            self.assertRaises(ValueError),
        ):
            addon.publish_files(self.component)
        copy_file.assert_not_called()

        addon.publish_files(self.component)
        self.assert_manifest(addon, {"en": ["en.json"], "cs": ["cs.json"]})

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_normalizes_file_permissions(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        translation = self.get_translation()
        filename = translation.get_filename()
        self.assertIsNotNone(filename)

        os.chmod(filename, 0o600)
        addon.publish_files(self.component)

        self.assertEqual(os.stat(addon.cdn_path("cs.json")).st_mode & 0o777, 0o644)

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_refuses_weblate_js(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={},
            run=False,
        )

        with (
            patch.object(addon, "get_output_filename", return_value="weblate.js"),
            self.assertRaisesRegex(ValueError, "weblate.js"),
        ):
            addon.publish_files(self.component)

        self.assertFalse(os.path.exists(addon.cdn_path("weblate.js")))

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_remove_translation_removes_stale_file(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        self.assertTrue(os.path.isfile(addon.cdn_path("cs.json")))

        self.translation.remove(self.user)

        self.assertFalse(os.path.exists(addon.cdn_path("cs.json")))
        self.assertTrue(os.path.isfile(addon.cdn_path("en.json")))
        self.assert_manifest(addon, {"en": ["en.json"]})


class CDNFilesBilingualAddonTest(ViewTestCase):
    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_bilingual_skips_source(self) -> None:
        self.make_manager()
        self.assertTrue(CDNFilesAddon.can_install(component=self.component))

        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        translation = self.get_translation()
        translation_filename = translation.get_filename()
        self.assertIsNotNone(translation_filename)

        self.assertTrue(os.path.isfile(addon.cdn_path("cs.po")))
        self.assertFalse(os.path.exists(addon.cdn_path("en.po")))
        self.assertEqual(
            Path(addon.cdn_path("cs.po")).read_bytes(),
            get_optional_path(translation_filename).read_bytes(),
        )
        manifest = json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())
        validate_schema(manifest, "weblate-cdn-manifest.schema.json")
        self.assertNotIn("en", manifest["locales"])
        self.assertEqual(manifest["locales"]["cs"][0]["url"], "cs.po")


class CDNFilesAppStoreAddonTest(ViewTestCase):
    def create_component(self):
        return self.create_appstore()

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_multifile_preserves_relative_paths(self) -> None:
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self), component=self.component, configuration={}
        )
        translation = self.get_translation()
        self.assertFalse(self.component.file_format_cls.simple_filename)

        filename = translation.filenames[0]
        expected = os.path.join(
            translation.language.code,
            get_optional_path(filename)
            .relative_to(Path(self.component.full_path, translation.filename))
            .as_posix(),
        )

        self.assertEqual(addon.get_output_filename(translation, filename), expected)
        self.assertTrue(os.path.isfile(addon.cdn_path(expected)))
        manifest = json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())
        validate_schema(manifest, "weblate-cdn-manifest.schema.json")
        entries = manifest["locales"][translation.language.code]
        self.assertEqual(
            [entry["url"] for entry in entries],
            sorted(
                f"{translation.language.code}/{Path(path).relative_to(Path(self.component.full_path, translation.filename)).as_posix()}"
                for path in translation.filenames
                if Path(path).is_file()
            ),
        )
        self.assertGreater(len(entries), 1)
        for entry in entries:
            content = Path(addon.cdn_path(entry["url"])).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(content).hexdigest())
            self.assertEqual(entry["size"], len(content))

    @tempdir_setting("LOCALIZE_CDN_PATH")
    @override_settings(LOCALIZE_CDN_URL="http://localhost/")
    def test_cdn_files_checks_appstore_paths_before_discovery_and_copy(self) -> None:
        translation = self.get_translation()
        base = Path(self.component.full_path, translation.filename)
        blocked_file = base / "title.txt"
        blocked_directory = base / "changelogs"
        blocked_file.write_text("Sample title", encoding="utf-8")
        blocked_directory.mkdir(exist_ok=True)
        (blocked_directory / "1.txt").write_text("Sample changelog", encoding="utf-8")
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={},
            run=False,
        )
        addon.publish_files(self.component)
        locale = translation.language.code
        self.assertTrue(Path(addon.cdn_path(f"{locale}/title.txt")).exists())
        self.assertTrue(Path(addon.cdn_path(f"{locale}/changelogs/1.txt")).exists())
        lstat = Path.lstat

        def simulate_symlinks(path):
            if path in {blocked_file, blocked_directory}:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return lstat(path)

        with (
            patch.object(Path, "lstat", simulate_symlinks),
            patch("weblate.formats.txt.glob", wraps=glob) as search_files,
            patch("weblate.formats.txt.TextParser") as parser,
        ):
            addon.publish_files(self.component)

        parser.assert_not_called()
        self.assertFalse(
            any(
                Path(args[0]).parent == blocked_directory
                for args, _ in search_files.call_args_list
            )
        )
        self.assertFalse(Path(addon.cdn_path(f"{locale}/title.txt")).exists())
        self.assertFalse(Path(addon.cdn_path(f"{locale}/changelogs/1.txt")).exists())
        manifest = json.loads(Path(addon.cdn_path("manifest.json")).read_bytes())
        urls = {entry["url"] for entry in manifest["locales"][locale]}
        self.assertTrue(urls)
        self.assertFalse({f"{locale}/title.txt", f"{locale}/changelogs/1.txt"} & urls)


@override_settings(LOCALIZE_CDN_URL="http://localhost/")
class CDNFilesPublicationTransactionTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        self.clone_test_repos()
        super().setUp()

    @tempdir_setting("LOCALIZE_CDN_PATH")
    def test_component_updates_publish_after_releasing_component_lock(self) -> None:
        component = self.create_json_mono()
        actor = get_test_actor(self)
        addon = CDNFilesAddon.create(
            acting_user=actor, component=component, configuration={}, run=False
        )
        source = component.source_translation
        publish = CDNFilesAddon.publish_files

        def check_publish(
            instance: CDNFilesAddon, published_component: Component
        ) -> None:
            self.assertFalse(component.lock.is_locked)
            publish(instance, published_component)

        activity = AddonActivityLog.objects.filter(
            addon=addon.instance, event=AddonEvent.EVENT_COMPONENT_UPDATE
        )
        with patch.object(
            CDNFilesAddon, "publish_files", autospec=True, side_effect=check_publish
        ) as run:
            source.add_unit(None, "new-key", "New source string", None, author=actor)
            run.assert_called_once()

            run.reset_mock()
            source.handle_upload(
                BackgroundTaskRequest(actor),
                NamedBytesIO("en.json", b'{"uploaded-key": "Uploaded source string"}'),
                conflicts="",
                method="add",
                author=actor,
            )
            run.assert_called()

        self.assertEqual(
            list(activity.values_list("status", flat=True)),
            [AddonActivityLogStatus.SUCCESS] * 2,
        )

    @tempdir_setting("LOCALIZE_CDN_PATH")
    def test_worker_retries_overlapping_publication(self) -> None:
        component = self.create_json_mono()
        addon = CDNFilesAddon.create(
            acting_user=get_test_actor(self),
            component=component,
            configuration={},
            run=False,
        )
        activity = AddonActivityLog.objects.create(
            addon=addon.instance,
            component=component,
            event=AddonEvent.EVENT_COMPONENT_UPDATE,
            status=AddonActivityLogStatus.PENDING,
        )

        def worker() -> None:
            try:
                publish_cdn_files.run(addon.instance.pk, component.pk, activity.pk)
            finally:
                connections.close_all()

        with (
            WeblateLock(scope=LockScope.CDN_FILES, key=addon.instance.pk),
            patch.object(publish_cdn_files, "retry", side_effect=Retry) as retry,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            with self.assertRaises(Retry):
                executor.submit(worker).result(timeout=10)
            retry.assert_called_once()
            activity.refresh_from_db()
            self.assertEqual(activity.status, AddonActivityLogStatus.PENDING)

        publish_cdn_files.run(addon.instance.pk, component.pk, activity.pk)
        activity.refresh_from_db()
        self.assertEqual(activity.status, AddonActivityLogStatus.SUCCESS)


class SiteWideAddonsTest(ViewTestCase):
    def create_component(self):
        return self.create_java()

    def grant_global_permissions(self, *permissions: str) -> None:
        role, _created = Role.objects.get_or_create(name="Test management role")
        permission_objects = list(Permission.objects.filter(codename__in=permissions))
        self.assertEqual(
            {permission.codename for permission in permission_objects},
            set(permissions),
        )
        role.permissions.add(*permission_objects)
        group, _created = Group.objects.get_or_create(name="Test management team")
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

    def test_history_filters_sitewide_changes(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        category = self.create_category(self.project)

        sitewide_target = "sitewide.addon.visible"
        project_target = "project.addon.hidden"
        category_target = "category.addon.hidden"
        component_target = "component.addon.hidden"

        Change.objects.create(
            action=ActionEvents.ADDON_CREATE,
            target=sitewide_target,
            user=self.user,
        )
        Change.objects.create(
            action=ActionEvents.ADDON_CREATE,
            project=self.project,
            target=project_target,
            user=self.user,
        )
        Change.objects.create(
            action=ActionEvents.ADDON_CREATE,
            category=category,
            target=category_target,
            user=self.user,
        )
        Change.objects.create(
            action=ActionEvents.ADDON_CREATE,
            component=self.component,
            target=component_target,
            user=self.user,
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("manage-addons"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="management-menu"')
        targets = {change.target for change in response.context["last_changes"]}
        self.assertIn(sitewide_target, targets)
        self.assertNotIn(project_target, targets)
        self.assertNotIn(category_target, targets)
        self.assertNotIn(component_target, targets)
        self.assertContains(response, sitewide_target)
        self.assertNotContains(response, project_target)
        self.assertNotContains(response, category_target)
        self.assertNotContains(response, component_target)
        self.assertLessEqual(len(queries), 50, [query["sql"] for query in queries])

    def test_sitewide_addon_detail_requires_management_access(self) -> None:
        identifier = "weblate.addon.nonexisting"
        Addon.objects.bulk_create([Addon(name=identifier)])
        addon = Addon.objects.get(name=identifier)
        detail_url = reverse("addon-detail", kwargs={"pk": addon.pk})
        logs_url = reverse("addon-logs", kwargs={"pk": addon.pk})

        self.grant_global_permissions("management.addons")

        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, 403)
        response = self.client.get(logs_url)
        self.assertEqual(response.status_code, 403)
        response = self.client.post(detail_url, {"delete": "1"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Addon.objects.filter(pk=addon.pk).exists())

        self.grant_global_permissions("management.use")

        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("manage"))
        self.assertContains(response, reverse("manage-addons"))
        self.assertContains(response, 'id="management-menu"')
        self.assertContains(response, detail_url)
        self.assertContains(response, logs_url)
        response = self.client.get(logs_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("manage"))
        self.assertContains(response, reverse("manage-addons"))
        self.assertContains(response, 'id="management-menu"')
        self.assertContains(response, detail_url)
        self.assertContains(response, logs_url)

    def test_gettext(self) -> None:
        MsgmergeAddon.create(
            acting_user=get_test_actor(self),
        )
        # This is not needed in real life as installation will happen
        # in a different request so local caching does not apply
        self.component.drop_addons_cache()
        rev = self.component.repository.last_revision

        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        self.get_translation().commit_pending("test", None)

        self.assertNotEqual(rev, self.component.repository.last_revision)


class TargetChangeAddonTest(ComponentTestCase):
    def create_component(self):
        return self.create_json_mono(suffix="mono-sync")

    def update_unit_from_repo(self) -> Unit:
        unit = self.get_unit("Hello, world!\n")
        unit.translate(self.user, ["Nazdar svete!"], STATE_TRANSLATED)

        request = self.get_request()
        self.component.do_push(request)

        translation = self.get_translation("cs")
        updated_json_content = """
        {
            "hello": "Nazdar svete! edit",
            "orangutan": "",
            "try": "",
            "thanks": ""
        }
        """

        # edit the translation on remote repo
        with tempfile.TemporaryDirectory() as tempdir:
            repo = self.component.repository.__class__.clone(
                self.format_test_repo_url(self.git_repo_path),
                tempdir,
                "main",
                component=self.component,
            )
            translation_remote_file = os.path.join(tempdir, translation.filename)
            Path(translation_remote_file).write_text(
                updated_json_content, encoding="utf-8"
            )
            with repo.lock:
                repo.commit(
                    "Simulate commit directly into remote repo",
                    "Toast <test@example.net>",
                    files=[translation_remote_file],
                )
                repo.push("")

        # pull changes from remote, check unit has been updated
        translation.do_update(request)
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Nazdar svete! edit")
        return unit

    def test_fuzzy_string_from_repo(self) -> None:
        self.assertTrue(TargetRepoUpdateAddon.can_install(component=self.component))
        TargetRepoUpdateAddon.create(
            acting_user=get_test_actor(self), component=self.component
        )
        unit = self.update_unit_from_repo()
        self.assertEqual(unit.state, STATE_NEEDS_REWRITING)

    def test_non_fuzzy_string_from_repo(self) -> None:
        unit = self.update_unit_from_repo()
        self.assertEqual(unit.state, STATE_TRANSLATED)


class TasksTest(TestCase):
    def test_cleanup_addon_activity_log(self) -> None:
        cleanup_addon_activity_log()


class WebhookActivityLogTest(SimpleTestCase):
    def render_result(self, addon_class: type[BaseAddon], details: dict) -> str:
        addon = addon_class(MagicMock())
        activity = AddonActivityLog(id=123, details=details)
        return Template("{{ result }}").render(
            Context({"result": addon.render_activity_log(activity)})
        )

    def test_success(self) -> None:
        for addon_class in (WebhookAddon, SlackWebhookAddon):
            for headers in ({}, {"X-Header": "<unsafe>"}):
                with self.subTest(addon_class=addon_class, headers=headers):
                    rendered = self.render_result(
                        addon_class,
                        {
                            "result": {
                                "request": {
                                    "headers": headers,
                                    "payload": {"message": "<payload>"},
                                },
                                "response": {
                                    "status_code": 201,
                                    "headers": headers,
                                    "content": "<content>",
                                },
                            }
                        },
                    )
                    self.assertIn('id="response-123"', rendered)
                    self.assertIn('id="request-123"', rendered)
                    self.assertIn("201", rendered)
                    self.assertIn("&lt;payload&gt;", rendered)
                    self.assertIn("&lt;content&gt;", rendered)
                    if headers:
                        self.assertIn("<b>X-Header</b>: &lt;unsafe&gt;", rendered)

    def test_long_response_is_truncated_before_escaping(self) -> None:
        rendered = self.render_result(
            WebhookAddon,
            {
                "result": {
                    "request": {"headers": {}, "payload": {}},
                    "response": {
                        "status_code": 200,
                        "headers": {},
                        "content": "<" * 100_000,
                    },
                }
            },
        )

        self.assertLess(len(rendered), 10_000)
        self.assertIn("Response content was truncated for display.", rendered)

    def test_pending_and_errors(self) -> None:
        for addon_class in (WebhookAddon, SlackWebhookAddon):
            for details, expected in (
                ({}, ""),
                ({"result": None}, ""),
                ({"result": ""}, ""),
                (
                    {"result": "Unable to deliver webhook: <unsafe>"},
                    "Unable to deliver webhook: &lt;unsafe&gt;",
                ),
                (
                    {"result": "Delivery failed\n<unsafe>"},
                    "Delivery failed<br>&lt;unsafe&gt;",
                ),
            ):
                with self.subTest(addon_class=addon_class, details=details):
                    self.assertEqual(self.render_result(addon_class, details), expected)

    def test_unstructured_results(self) -> None:
        for addon_class in (WebhookAddon, SlackWebhookAddon):
            for result in (
                {"results": ["<unsafe>", {"response": {"status_code": 200}}]},
                {"message": "<unsafe>"},
                {"request": {"headers": {}}, "message": "<unsafe>"},
                {"response": {"headers": {}}, "message": "<unsafe>"},
                *(
                    {
                        "request": {"headers": {}},
                        "response": {"headers": {}},
                        key: {"headers": headers},
                        "message": "<unsafe>",
                    }
                    for key in ("request", "response")
                    for headers in (None, "", "<unsafe>", [])
                ),
            ):
                with self.subTest(addon_class=addon_class, result=result):
                    rendered = self.render_result(addon_class, {"result": result})
                    self.assertIn("&lt;unsafe&gt;", rendered)
                    self.assertNotIn("<unsafe>", rendered)
                    self.assertNotIn('class="nav nav-pills"', rendered)
                    if "results" in result:
                        self.assertIn("200", rendered)
                        self.assertIn("results", rendered)


class WebhookDeliveryTest(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock_dns("example.com"))

    @http_mock.activate
    def test_response_charset(self) -> None:
        storage = MagicMock()
        storage.configuration = {"webhook_url": "https://example.com/webhooks"}
        for content_type, body, expected in (
            ("text/plain; charset=punycode", b"9" * 1024, "9" * 1024),
            ("text/plain; charset=iso-8859-2", "čaj".encode("iso-8859-2"), "čaj"),
        ):
            with self.subTest(content_type=content_type):
                http_mock.reset()
                http_mock.register(
                    "POST",
                    storage.configuration["webhook_url"],
                    content=body,
                    headers={"Content-Type": content_type},
                )
                result = WebhookAddon(storage).send_message(
                    MagicMock(spec=Change), {}, {}
                )
                self.assertEqual(result["content"], expected)

    def test_transport_errors(self) -> None:
        storage = MagicMock()
        storage.configuration = {"webhook_url": "https://example.com/webhooks"}
        addon = WebhookAddon(storage)
        request = httpx2.Request("POST", storage.configuration["webhook_url"])
        for error_class in (
            httpx2.ConnectError,
            httpx2.ConnectTimeout,
            httpx2.ProxyError,
            httpx2.ReadError,
            httpx2.ReadTimeout,
            httpx2.RemoteProtocolError,
        ):
            with self.subTest(error_class=error_class):
                error = error_class("Webhook delivery failed", request=request)
                with (
                    patch(
                        "weblate.addons.webhooks.async_open_validated_url",
                        side_effect=error,
                    ),
                    self.assertRaisesMessage(
                        MessageNotDeliveredError,
                        "Unable to deliver webhook: could not connect to the remote server.",
                    ) as raised,
                ):
                    addon.send_message(MagicMock(spec=Change), {}, {})

                self.assertIs(raised.exception.__cause__, error)

    @http_mock.activate
    def test_response_limits(self) -> None:
        storage = MagicMock()
        storage.configuration = {"webhook_url": "https://example.com/webhooks"}
        cases: tuple[tuple[bytes, list[tuple[str, str]], str | None], ...] = (
            (b"", [], None),
            (b"hello", [], None),
            (b"hello", [("Content-Encoding", "identity")], None),
            (b"hello", [("Content-Encoding", " IDENTITY ")], None),
            (b"x" * MAX_WEBHOOK_RESPONSE_BODY, [], None),
            (b"x" * (MAX_WEBHOOK_RESPONSE_BODY + 1), [], "body exceeds 1 MiB"),
            ("é".encode() * (MAX_WEBHOOK_RESPONSE_BODY // 2), [], None),
            (
                "é".encode() * (MAX_WEBHOOK_RESPONSE_BODY // 2 + 1),
                [],
                "body exceeds 1 MiB",
            ),
            (b"hello", [("Content-Length", "1")], None),
            (
                b"x" * (MAX_WEBHOOK_RESPONSE_BODY + 1),
                [("Content-Length", "1")],
                "body exceeds 1 MiB",
            ),
            (
                b"hello",
                [("X", "x" * (MAX_WEBHOOK_RESPONSE_HEADERS - 5))],
                None,
            ),
            (
                b"hello",
                [("X", "x" * (MAX_WEBHOOK_RESPONSE_HEADERS - 4))],
                "headers exceed 64 KiB",
            ),
            (
                b"hello",
                [("X", "x" * (MAX_WEBHOOK_RESPONSE_HEADERS // 2))] * 2,
                "headers exceed 64 KiB",
            ),
            (
                gzip.compress(b"hello"),
                [("Content-Encoding", "gzip")],
                "encoded response bodies are not supported",
            ),
            (
                gzip.compress(b"x" * (MAX_WEBHOOK_RESPONSE_BODY * 10)),
                [("Content-Encoding", "gzip")],
                "encoded response bodies are not supported",
            ),
            (
                "café".encode("iso-8859-1"),
                [("Content-Type", "text/plain; charset=iso-8859-1")],
                None,
            ),
            (b"invalid\xff", [], None),
        )
        for addon_class in (WebhookAddon, SlackWebhookAddon):
            for body, headers, error in cases:
                with self.subTest(
                    addon=addon_class.name, size=len(body), headers=headers
                ):
                    http_mock.reset()
                    stream = MagicMock(spec=httpx2.AsyncByteStream)

                    async def body_chunks(
                        body: bytes = body,
                    ) -> AsyncGenerator[bytes, None]:
                        await asyncio.sleep(0)
                        yield body

                    stream.__aiter__.side_effect = body_chunks
                    response = httpx2.Response(400, headers=headers, stream=stream)
                    http_mock.register_callback(
                        "POST",
                        storage.configuration["webhook_url"],
                        callback=MagicMock(return_value=response),
                    )
                    addon = addon_class(storage)
                    if error:
                        with self.assertRaisesMessage(MessageNotDeliveredError, error):
                            addon.send_message(MagicMock(spec=Change), {}, {})
                        if "headers" in error or "encoded" in error:
                            stream.__aiter__.assert_not_called()
                    else:
                        result = addon.send_message(MagicMock(spec=Change), {}, {})
                        expected = httpx2.Response(400, headers=headers, content=body)
                        self.assertEqual(result["content"], expected.text)
                        self.assertEqual(result["status_code"], 400)
                        self.assertEqual(result["headers"], dict(response.headers))
                    stream.aclose.assert_awaited_once()

    @http_mock.activate
    def test_encoded_response_is_rejected_before_decoding(self) -> None:
        storage = MagicMock()
        storage.configuration = {"webhook_url": "https://example.com/webhooks"}
        for addon_class in (WebhookAddon, SlackWebhookAddon):
            for encoding in (
                "gzip",
                "gzip, gzip",
                "identity, gzip",
                "gzip, identity",
                "deflate",
                "br",
                "zstd",
                "unknown",
                "",
            ):
                with self.subTest(addon=addon_class.name, encoding=encoding):
                    http_mock.reset()
                    stream = MagicMock(spec=httpx2.AsyncByteStream)
                    stream.__aiter__.side_effect = AssertionError("Body was consumed")
                    response = httpx2.Response(
                        200,
                        headers={"Content-Encoding": encoding},
                        stream=stream,
                    )
                    http_mock.register_callback(
                        "POST",
                        storage.configuration["webhook_url"],
                        callback=MagicMock(return_value=response),
                    )
                    headers = {"accept-encoding": "gzip"}
                    with (
                        patch.object(
                            response,
                            "aiter_bytes",
                            side_effect=AssertionError("Decoder was invoked"),
                        ) as decoder,
                        self.assertRaisesMessage(
                            MessageNotDeliveredError,
                            "encoded response bodies are not supported",
                        ),
                    ):
                        addon_class(storage).send_message(
                            MagicMock(spec=Change), headers, {}
                        )
                    decoder.assert_not_called()
                    stream.__aiter__.assert_not_called()
                    stream.aclose.assert_awaited_once()
                    self.assertEqual(
                        http_mock.calls[0].request.headers["Accept-Encoding"],
                        "identity",
                    )
                    self.assertEqual(headers, {"accept-encoding": "gzip"})

    @http_mock.activate
    def test_oversized_response_stops_reading(self) -> None:
        storage = MagicMock()
        storage.configuration = {"webhook_url": "https://example.com/webhooks"}
        stream = MagicMock(spec=httpx2.AsyncByteStream)

        async def chunks() -> AsyncGenerator[bytes, None]:
            for _ in range(MAX_WEBHOOK_RESPONSE_BODY // 1024 + 1):
                await asyncio.sleep(0)
                yield b"x" * 1024
            self.fail("Webhook consumed the stream after exceeding the limit")

        stream.__aiter__.side_effect = chunks
        response = httpx2.Response(200, stream=stream)
        http_mock.register_callback(
            "POST",
            storage.configuration["webhook_url"],
            callback=MagicMock(return_value=response),
        )
        with self.assertRaisesMessage(MessageNotDeliveredError, "body exceeds 1 MiB"):
            WebhookAddon(storage).send_message(MagicMock(spec=Change), {}, {})
        stream.aclose.assert_awaited_once()


if TYPE_CHECKING:

    class _WebhookTestsTypingBase(ViewTestCase):
        pass

else:

    class _WebhookTestsTypingBase:
        pass


class BaseWebhookTests(_WebhookTestsTypingBase):
    addon_configuration: ClassVar[dict]
    WEBHOOK_CLS: type[BaseAddon]
    WEBHOOK_URL: str

    def setUp(self) -> None:
        super().setUp()
        self.reset_addon_configuration()
        self.enterContext(mock_dns(cast("str", urlsplit(self.WEBHOOK_URL).hostname)))

    def reset_addon_configuration(self) -> None:
        self.addon_configuration["events"] = [str(ActionEvents.NEW)]
        self.addon_configuration["event_filter"] = CHANGE_EVENT_FILTER_CUSTOM

    def count_requests(self) -> int:
        return len(http_mock.calls)

    def reset_calls(self) -> None:
        http_mock.calls.clear()

    def do_translation_added_test(
        self,
        response_code: int = 200,
        expected_calls: int = 1,
        *,
        content: bytes | None = None,
        exception: BaseException | None = None,
    ) -> None:
        """Install addon, edit unit and assert outgoing calls."""
        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=self.addon_configuration
        )
        if exception is None:
            http_mock.register(
                "POST",
                self.WEBHOOK_URL,
                status_code=response_code,
                content=content,
            )
        else:
            http_mock.register_exception("POST", self.WEBHOOK_URL, exception)

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Hello, world!\n", "Nazdar svete!\n"
            )  # triggers ActionEvents.NEW event
        unit_to_delete = self.get_unit("Orangutan has %d banana")
        with self.captureOnCommitCallbacks(execute=True):
            self.translation.delete_unit(
                None, unit_to_delete
            )  # triggers ActionEvents.STRING_REMOVE event
        self.assertEqual(self.count_requests(), expected_calls)

    @http_mock.activate
    def test_bulk_changes(self) -> None:
        """Test bulk change create via the propagate() method."""
        # create another component in project with same units as self.component
        self.create_po(
            new_base="po/project.pot", project=self.project, name="Component B1"
        )
        # listen to propagate change event
        self.addon_configuration["events"].append(ActionEvents.PROPAGATED_EDIT)

        self.WEBHOOK_CLS.create(
            acting_user=self.user,
            configuration=self.addon_configuration,
            project=self.project,
        )
        self.component.drop_addons_cache()
        http_mock.register("POST", self.WEBHOOK_URL, status_code=200)

        # create translation for unit and similar units across project
        with self.captureOnCommitCallbacks(execute=True):
            self.change_unit("Nazdar svete!\n", "Hello, world!\n", "cs")
        self.assertEqual(self.count_requests(), 2)

    @http_mock.activate
    def test_translation_added(self) -> None:
        """Test translation added and translation edited action change."""
        self.addon_configuration["events"].append(ActionEvents.CHANGE)
        self.do_translation_added_test(response_code=200)
        self.reset_calls()
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete edit!\n")
        self.assertEqual(self.count_requests(), 1)

    @http_mock.activate
    def test_all_events(self) -> None:
        """Test processing every change action without event filtering."""
        self.addon_configuration["event_filter"] = CHANGE_EVENT_FILTER_ALL
        self.do_translation_added_test(response_code=200, expected_calls=2)

    @http_mock.activate
    def test_content_events(self) -> None:
        """Test processing translation content events preset."""
        self.assertIn(ActionEvents.NEW, ACTIONS_CONTENT)
        self.assertNotIn(ActionEvents.STRING_REMOVE, ACTIONS_CONTENT)
        self.addon_configuration["event_filter"] = CHANGE_EVENT_FILTER_CONTENT
        self.addon_configuration["events"] = []
        self.do_translation_added_test(response_code=200)

    @http_mock.activate
    def test_announcement(self) -> None:
        """Test project and site wide events."""
        self.addon_configuration["events"].append(ActionEvents.ANNOUNCEMENT)
        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=self.addon_configuration
        )
        self.WEBHOOK_CLS.create(
            acting_user=self.user,
            configuration=self.addon_configuration,
            project=self.project,
        )
        http_mock.register("POST", self.WEBHOOK_URL, status_code=200)

        self.reset_calls()
        with self.captureOnCommitCallbacks(execute=True):
            Announcement.objects.create(user=self.user, message="Site-wide")
        # Only site-wide add-on should receive this
        self.assertEqual(self.count_requests(), 1)

        self.reset_calls()
        with self.captureOnCommitCallbacks(execute=True):
            Announcement.objects.create(
                user=self.user, message="Project-wide", project=self.project
            )
        # Both site-wide and project-wide add-ons should receive this
        self.assertEqual(self.count_requests(), 2)

    @http_mock.activate
    def test_component_scopes(self) -> None:
        """Test webhook addon installed at component level."""
        secondary_url = f"{self.WEBHOOK_URL}-2"
        component1 = self.component
        component2 = self.create_po(
            new_base="po/project.pot", project=self.project, name="Secondary component"
        )
        config1 = self.addon_configuration.copy()
        config2 = self.addon_configuration.copy() | {"webhook_url": secondary_url}

        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=config1, component=component1
        )
        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=config2, component=component2
        )

        resp1 = http_mock.register("POST", self.WEBHOOK_URL, status_code=200)
        resp2 = http_mock.register("POST", secondary_url, status_code=200)
        translation1 = self.get_translation()
        translation2 = component2.translation_set.get(language__code="cs")

        # delete similar units to avoid propagation of changes
        translation1.unit_set.filter(source="Thank you for using Weblate.").delete()
        translation2.unit_set.filter(source="Hello, world!\n").delete()

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Hello, world!\n", "Nazdar svete!\n", translation=translation1
            )
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Thank you for using Weblate.",
                "Díky za používání Weblate.",
                translation=translation2,
            )

        self.assertEqual(len(resp1.calls), 1)
        self.assertEqual(len(resp2.calls), 1)

    @http_mock.activate
    def test_project_scopes(self) -> None:
        """Test webhook addon installed at project level."""
        secondary_url = f"{self.WEBHOOK_URL}-2"
        project_a = self.project
        component_a1 = self.component
        component_a2 = self.create_po(
            new_base="po/project.pot", project=project_a, name="Component A2"
        )

        project_b = self.create_project(name="Test 2", slug="project2")
        component_b1 = self.create_po(
            new_base="po/project.pot", project=project_b, name="Component B1"
        )

        config_a = self.addon_configuration.copy()
        config_b = self.addon_configuration.copy() | {"webhook_url": secondary_url}

        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=config_a, project=project_a
        )
        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=config_b, project=project_b
        )

        resp_a = http_mock.register("POST", self.WEBHOOK_URL, status_code=200)
        resp_b = http_mock.register("POST", secondary_url, status_code=200)

        translation_a1 = component_a1.translation_set.get(language__code="cs")
        translation_a2 = component_a2.translation_set.get(language__code="cs")
        translation_b1 = component_b1.translation_set.get(language__code="cs")

        # delete similar units between components to avoir propagation
        translation_a1.unit_set.filter(source="Thank you for using Weblate.").delete()
        translation_a2.unit_set.filter(source="Hello, world!\n").delete()

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Hello, world!\n", "Nazdar svete!\n", translation=translation_a1
            )
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Thank you for using Weblate.",
                "Díky za používání Weblate.",
                translation=translation_a2,
            )
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Hello, world!\n", "Nazdar svete!\n", translation=translation_b1
            )

        self.assertEqual(len(resp_a.calls), 2)
        self.assertEqual(len(resp_b.calls), 1)

    @http_mock.activate
    def test_site_wide_scope(self) -> None:
        """Test webhook addon installed site-wide."""
        project_b = self.create_project(name="Test 2", slug="project2")
        component_b1 = self.create_po(
            new_base="po/project.pot", project=project_b, name="Component B1"
        )

        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=self.addon_configuration
        )
        http_mock.register("POST", self.WEBHOOK_URL, status_code=200)

        translation_a1 = self.get_translation()
        translation_b1 = component_b1.translation_set.get(language__code="cs")
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Hello, world!\n", "Nazdar svete!\n", translation=translation_a1
            )
        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit(
                "Hello, world!\n", "Nazdar svete!\n", translation=translation_b1
            )

        self.assertEqual(self.count_requests(), 2)

    @http_mock.activate
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    def test_connection_error(self, _mocked_getaddrinfo) -> None:
        """Test connection error when during message delivery."""
        request = httpx2.Request("POST", self.WEBHOOK_URL)
        self.do_translation_added_test(
            exception=httpx2.ConnectError("Connection failed", request=request)
        )


class WebhooksAddonTest(BaseWebhookTests, ViewTestCase):
    """Test for Webhook Addon."""

    WEBHOOK_CLS = WebhookAddon
    WEBHOOK_URL = "https://example.com/webhooks"

    addon_configuration: ClassVar[dict] = {
        "webhook_url": WEBHOOK_URL,
        "events": [],
    }

    @http_mock.activate
    def test_repository_conflict_alert_is_not_sent(self) -> None:
        changes = [
            Change.objects.create(
                action=action,
                component=self.component,
                project=self.project,
                user=self.user,
                details={"alert": "ConflictingRepositorySetup"},
            )
            for action in (
                ActionEvents.ALERT,
                ActionEvents.ALERT_REOPENED,
                ActionEvents.ALERT_DISMISSED,
            )
        ]
        unrelated = Change.objects.create(
            action=ActionEvents.ALERT,
            component=self.component,
            project=self.project,
            user=self.user,
            details={"alert": "PushFailure"},
        )
        WebhookAddon.create(
            acting_user=self.user,
            configuration={
                "webhook_url": self.WEBHOOK_URL,
                "events": [],
                "event_filter": CHANGE_EVENT_FILTER_ALL,
            },
            component=self.component,
        )
        http_mock.register("POST", self.WEBHOOK_URL, status_code=200)
        addon_change.run([change.pk for change in changes])
        self.assertEqual(len(http_mock.calls), 0)

        addon_change.run([unrelated.pk])
        self.assertEqual(len(http_mock.calls), 1)

    @http_mock.activate
    def test_response_activity_log(self) -> None:
        for addon_class in (WebhookAddon, SlackWebhookAddon):
            for oversized in (False, True):
                with self.subTest(addon=addon_class.name, oversized=oversized):
                    http_mock.reset()
                    addon = addon_class.create(
                        acting_user=self.user,
                        configuration={
                            "webhook_url": self.WEBHOOK_URL,
                            "events": [str(ActionEvents.NEW)],
                            "event_filter": CHANGE_EVENT_FILTER_CUSTOM,
                        },
                        component=self.component,
                    ).instance
                    http_mock.register(
                        "POST",
                        self.WEBHOOK_URL,
                        status_code=200,
                        content=(
                            b"x" * (MAX_WEBHOOK_RESPONSE_BODY + 1)
                            if oversized
                            else b"accepted"
                        ),
                    )
                    change = Change.objects.create(
                        action=ActionEvents.NEW,
                        component=self.component,
                        project=self.project,
                        translation=self.translation,
                        user=self.user,
                    )
                    handle_addon_event(
                        AddonEvent.EVENT_CHANGE,
                        "change_event",
                        (change,),
                        addon_queryset=Addon.objects.filter(pk=addon.pk),
                        component=self.component,
                        project=self.project,
                    )
                    activity = AddonActivityLog.objects.get(addon=addon)
                    if oversized:
                        self.assertEqual(activity.status, AddonActivityLogStatus.ERROR)
                        self.assertEqual(
                            activity.details["result"],
                            "Unable to deliver webhook: response body exceeds 1 MiB.",
                        )
                    else:
                        self.assertEqual(
                            activity.status, AddonActivityLogStatus.SUCCESS
                        )
                        self.assertEqual(
                            activity.details["result"]["response"]["content"],
                            "accepted",
                        )
                    addon.delete()

    @http_mock.activate
    def test_invalid_response(self) -> None:
        """Test invalid response from client."""
        self.do_translation_added_test(response_code=301)

    @http_mock.activate
    def test_webhook_signature_prefix(self) -> None:
        """Test webhook signature features."""
        self.addon_configuration["secret"] = "whsec_secret-string"
        self.do_translation_added_test(response_code=200)

        wh_request = http_mock.calls[0].request
        body, headers = get_webhook_request_data(wh_request)
        wh_utils = Webhook("whsec_secret-string")
        wh_utils.verify(body, headers)

        # This should be equivalent
        wh_utils = Webhook("secret-string")
        wh_utils.verify(body, headers)

        # Verify that different secret fails
        with self.assertRaises(WebhookVerificationError):
            wh_utils = Webhook("public-string")
            wh_utils.verify(body, headers)

    @http_mock.activate
    def test_webhook_signature(self) -> None:
        """Test webhook signature features."""
        self.addon_configuration["secret"] = "secret-string"
        self.do_translation_added_test(response_code=200)

        wh_request = http_mock.calls[0].request
        body, wh_headers = get_webhook_request_data(wh_request)
        wh_utils = Webhook("secret-string")

        # valid request
        wh_utils.verify(body, wh_headers)

        # valid request with bytes
        Webhook(base64.b64decode("secret-string")).verify(body, wh_headers)

        # valid request with multiple signatures (space separated)
        new_headers = wh_headers.copy()
        new_headers["webhook-signature"] = (
            f"v1,Ceo5qEr07ixe2NLpvHk3FH9bwy/WavXrAFQ/9tdO6mc= v2,Gur4pLd03kjn8RYtBm5eJ1aZx/CbVfSdTq/2gNhA8= {new_headers['webhook-signature']}"
        )
        wh_utils.verify(body, new_headers)

        #  "Invalid Signature Headers"
        with self.assertRaises(WebhookVerificationError):
            new_headers = wh_headers.copy()
            new_headers["webhook-signature"] = (
                f"{new_headers['webhook-signature'][:-5]}xxxxx"
            )
            wh_utils.verify(body, new_headers)

        #  "Missing required headers"
        with self.assertRaises(WebhookVerificationError):
            new_headers = wh_headers.copy()
            del new_headers["webhook-signature"]
            wh_utils.verify(body, new_headers)

        #  "Invalid secret"
        with self.assertRaises(WebhookVerificationError):
            Webhook("xxxx-xxxx-xxxx").verify(body, wh_headers)

        #  "Invalid format of timestamp"
        with self.assertRaises(WebhookVerificationError):
            new_headers = wh_headers.copy()
            new_headers["webhook-timestamp"] = "NaN"
            wh_utils.verify(body, new_headers)

        #  "Outdated headers timestamp"
        with self.assertRaises(WebhookVerificationError):
            new_headers = wh_headers.copy()
            new_headers["webhook-timestamp"] = str(
                (timezone.now() - timedelta(minutes=6)).timestamp()
            )
            wh_utils.verify(body, new_headers)

        #  "Invalid future timestamp"
        with self.assertRaises(WebhookVerificationError):
            new_headers = wh_headers.copy()
            new_headers["webhook-timestamp"] = str(
                (timezone.now() + timedelta(minutes=6)).timestamp()
            )
            wh_utils.verify(body, new_headers)

    def test_form(self) -> None:
        """Test WebhooksAddonForm."""
        self.user.is_superuser = True
        self.user.save()
        # Missing url param
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
            },
            follow=True,
        )
        self.assertNotContains(response, "Installed 1 add-on")
        self.assertContains(response, "addon-events.js")
        self.assertContains(response, "id_event_filter")

        # empty secret
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "https://example.com/webhooks",
                "secret": "",
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")

        # delete addon
        addon_id = Addon.objects.get(component=self.component).id
        response = self.client.post(
            reverse("addon-detail", kwargs={"pk": addon_id}),
            {"delete": "weblate.webhook.webhook"},
            follow=True,
        )
        self.assertContains(response, "No add-ons currently installed")

        # all change events without individual event selection
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "https://example.com/webhooks",
                "secret": "",
                "event_filter": CHANGE_EVENT_FILTER_ALL,
            },
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")
        addon = Addon.objects.get(component=self.component)
        self.assertEqual(addon.configuration["event_filter"], CHANGE_EVENT_FILTER_ALL)
        self.assertEqual(addon.configuration["events"], [])
        response = self.client.post(
            reverse("addon-detail", kwargs={"pk": addon.id}),
            {"delete": "weblate.webhook.webhook"},
            follow=True,
        )
        self.assertContains(response, "No add-ons currently installed")

        # invalid secret
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "https://example.com/webhooks",
                "events": [ActionEvents.NEW],
                "event_filter": CHANGE_EVENT_FILTER_CUSTOM,
                "secret": "xxxx-xx",
            },
        )
        self.assertTrue(response["Location"].startswith(reverse("first-factor-verify")))
        verified = self.client.post(
            response["Location"], {"password": "testpassword"}, follow=True
        )
        self.assertContains(verified, "Invalid base64 encoded string")
        self.assertNotContains(verified, "The saved submission could not be completed")

        # valid secret
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        addons_url = reverse("addons", kwargs=self.kw_component)
        response = self.client.post(
            addons_url,
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "https://example.com/webhooks",
                "secret": "xxxx-xxxx-xxxx-xxxx-xxxx-xxxx-xxxx-xxxx-xxxx",
                "events": [ActionEvents.NEW],
                "event_filter": CHANGE_EVENT_FILTER_CUSTOM,
            },
        )
        self.assertTrue(response["Location"].startswith(reverse("first-factor-verify")))
        self.assertFalse(Addon.objects.filter(component=self.component).exists())
        verified = self.client.post(response["Location"], {"password": "testpassword"})
        self.assertRedirects(verified, addons_url)
        addon = Addon.objects.get(component=self.component)
        self.assertEqual(
            addon.configuration["event_filter"], CHANGE_EVENT_FILTER_CUSTOM
        )
        self.assertEqual(
            {str(item) for item in addon.configuration["events"]},
            {str(ActionEvents.NEW)},
        )

        # switching presets preserves the previous individual event selection
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        detail_url = reverse("addon-detail", kwargs={"pk": addon.id})
        response = self.client.post(
            detail_url,
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "https://example.com/webhooks",
                "secret": "xxxx-xxxx-xxxx-xxxx-xxxx-xxxx-xxxx-xxxx-xxxx",
                "event_filter": CHANGE_EVENT_FILTER_CONTENT,
            },
        )
        self.assertTrue(response["Location"].startswith(reverse("first-factor-verify")))
        addon.refresh_from_db()
        self.assertEqual(
            addon.configuration["event_filter"], CHANGE_EVENT_FILTER_CUSTOM
        )
        verified = self.client.post(response["Location"], {"password": "testpassword"})
        self.assertRedirects(verified, detail_url)
        addon.refresh_from_db()
        self.assertEqual(
            addon.configuration["event_filter"], CHANGE_EVENT_FILTER_CONTENT
        )
        self.assertEqual(
            {str(item) for item in addon.configuration["events"]},
            {str(ActionEvents.NEW)},
        )

        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        response = self.client.post(detail_url, {"delete": addon.name, "run": "1"})
        self.assertTrue(response["Location"].startswith(reverse("first-factor-verify")))
        self.assertTrue(Addon.objects.filter(pk=addon.pk).exists())
        verified = self.client.post(response["Location"], {"password": "testpassword"})
        self.assertRedirects(verified, addons_url)
        self.assertFalse(Addon.objects.filter(pk=addon.pk).exists())

    def test_form_blocks_private_webhook_target_by_default(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "http://localhost/hook",
                "events": [ActionEvents.NEW],
            },
            follow=True,
        )

        self.assertContains(response, "internal or non-public address")
        self.assertFalse(
            Addon.objects.filter(
                component=self.component, name="weblate.webhook.webhook"
            ).exists()
        )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_form_allows_private_webhook_target_when_restriction_disabled(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "http://localhost/hook",
                "events": [ActionEvents.NEW],
            },
            follow=True,
        )

        self.assertContains(response, "Installed 1 add-on")

    @override_settings(WEBHOOK_PRIVATE_ALLOWLIST=["localhost"])
    def test_form_allows_private_webhook_target_when_allowlisted(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            {
                "name": "weblate.webhook.webhook",
                "form": "1",
                "webhook_url": "http://localhost/hook",
                "events": [ActionEvents.NEW],
            },
            follow=True,
        )

        self.assertContains(response, "Installed 1 add-on")

    @http_mock.activate
    def test_jsonschema_error(self) -> None:
        """Test payload schema validation error."""
        with patch(
            "weblate.addons.webhooks.validate_schema",
            side_effect=jsonschema.exceptions.ValidationError("message"),
        ):
            self.do_translation_added_test(expected_calls=0)

    @http_mock.activate
    def test_category_in_payload(self) -> None:
        """Test webhook payload includes category field when available."""
        self.project.add_user(self.user, "Administration")
        self.addon_configuration["events"] = [ActionEvents.RENAME_COMPONENT]
        self.WEBHOOK_CLS.create(
            acting_user=self.user,
            configuration=self.addon_configuration,
            component=self.component,
        )
        parent_category = Category.objects.create(
            name="Parent Category", slug="parent-category", project=self.project
        )
        child_category = Category.objects.create(
            name="Child Category",
            slug="child-category",
            category=parent_category,
            project=self.project,
        )
        sub_category = Category.objects.create(
            name="Sub Category",
            slug="sub-category",
            category=child_category,
            project=self.project,
        )
        self.component.category = sub_category
        self.component.save()

        http_mock.register("POST", "https://example.com/webhooks", status_code=200)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("rename", kwargs={"path": self.component.get_url_path()}),
                {
                    "name": "New name",
                    "slug": "new-name",
                    "project": self.project.pk,
                    "category": sub_category.pk,
                },
            )

        request_body = json.loads(http_mock.calls[0].request.content)
        self.assertIn("child-category", request_body["category"])
        self.assertIn("parent-category", request_body["category"])
        self.assertIn("sub-category", request_body["category"])

    @http_mock.activate
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 80))],
    )
    def test_private_webhook_target_is_blocked(self, mocked_getaddrinfo) -> None:
        self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=self.addon_configuration
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

        mocked_getaddrinfo.assert_called_once()
        self.assertEqual(mocked_getaddrinfo.call_args.args[0], "example.com")
        self.assertEqual(self.count_requests(), 0)

        activity_log = AddonActivityLog.objects.filter(
            addon__name=self.WEBHOOK_CLS.name
        ).latest("created")
        self.assertEqual(activity_log.status, AddonActivityLog.Status.ERROR)
        self.assertIn("result", activity_log.details)
        self.assertNotIsInstance(activity_log.details["result"], dict)
        self.assertIsInstance(activity_log.details["result"], str)
        self.assertTrue(activity_log.details["result"])


class SlackWebhooksAddonsTest(BaseWebhookTests, ViewTestCase):
    WEBHOOK_CLS = SlackWebhookAddon
    WEBHOOK_URL = "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX"  # kingfisher:ignore

    addon_configuration: ClassVar[dict] = {
        "webhook_url": WEBHOOK_URL,
        "events": [str(ActionEvents.NEW)],
    }

    @http_mock.activate
    def test_invalid_response(self) -> None:
        """Test invalid response from client."""
        self.do_translation_added_test(
            response_code=410, content=b"channel_is_archived"
        )


class FedoraMessagingPEMBlockTest(SimpleTestCase):
    @staticmethod
    def get_certificate() -> str:
        return Path("weblate/trans/tests/data/saml.crt").read_text(encoding="utf-8")

    @staticmethod
    def get_private_key() -> str:
        return Path("weblate/trans/tests/data/saml.key").read_text(encoding="utf-8")

    def test_pem_block_labels_accept_multiple_blocks(self) -> None:
        cert = self.get_certificate()

        labels = FedoraMessagingAddon._get_pem_block_labels(  # ruff: ignore[private-member-access]
            f"{cert}\n{cert}"
        )

        self.assertEqual(labels, ["CERTIFICATE", "CERTIFICATE"])

    def test_pem_block_labels_reject_malformed_delimiter_input(self) -> None:
        value = "-----BEGIN CERTIFICATE-----\n" + "\n".join(
            "-----END PRIVATE KEY-----" for _ in range(100)
        )

        labels = FedoraMessagingAddon._get_pem_block_labels(value)  # ruff: ignore[private-member-access]

        self.assertEqual(labels, [])

    def test_pem_block_labels_include_blocks_after_trailing_whitespace_end(
        self,
    ) -> None:
        cert = self.get_certificate()
        key = self.get_private_key()
        value = (
            cert.replace("-----END CERTIFICATE-----", "-----END CERTIFICATE-----   ", 1)
            + f"\n{key}\n{cert}"
        )

        labels = FedoraMessagingAddon._get_pem_block_labels(value)  # ruff: ignore[private-member-access]

        self.assertEqual(labels, ["CERTIFICATE", "PRIVATE KEY", "CERTIFICATE"])
        with self.assertRaisesMessage(
            FedoraMessagingConfigurationError, "invalid certificate"
        ):
            FedoraMessagingAddon._validate_pem_certificates(  # ruff: ignore[private-member-access]
                value, "invalid certificate"
            )


class FedoraMessagingAddonTestCase(BaseWebhookTests, ViewTestCase):
    WEBHOOK_CLS = FedoraMessagingAddon
    # Not really used
    WEBHOOK_URL = "https://example.com/webhooks"
    addon_configuration: ClassVar[dict] = {
        "amqp_url": "amqp://nonexisting.example.com",
        "publish_timeout": DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
        "connection_attempts": DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
        "retry_delay": DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
        "events": [str(ActionEvents.NEW)],
    }

    def setUp(self) -> None:
        super().setUp()
        self.url_validation_patcher = patch(
            "weblate.addons.fedora_messaging.validate_fedora_messaging_url"
        )
        self.validate_fedora_messaging_url = self.url_validation_patcher.start()
        self.patcher = patch.object(FedoraMessagingAddon, "publish_message")
        self.mock_class = self.patcher.start()

    def tearDown(self) -> None:
        del self.mock_class
        self.patcher.stop()
        del self.patcher
        del self.validate_fedora_messaging_url
        self.url_validation_patcher.stop()
        del self.url_validation_patcher
        super().tearDown()

    def count_requests(self) -> int:
        return self.mock_class.call_count

    def reset_calls(self) -> None:
        self.patcher.stop()
        self.mock_class = self.patcher.start()

    @staticmethod
    def get_tls_configuration() -> TLSConfiguration:
        cert = Path("weblate/trans/tests/data/saml.crt").read_text(encoding="utf-8")
        key = Path("weblate/trans/tests/data/saml.key").read_text(encoding="utf-8")
        return {
            "amqp_url": "amqps://rabbitmq.example.com",
            "ca_cert": cert,
            "client_key": key,
            "client_cert": cert,
        }

    def test_topic(self) -> None:
        for change in Change.objects.all():
            self.assertIsNotNone(FedoraMessagingAddon.get_change_topic(change))

    def test_topic_scopes(self) -> None:
        self.assertEqual(
            FedoraMessagingAddon.get_change_topic(
                Change(action=ActionEvents.RENAME_COMPONENT, component=self.component)
            ),
            "weblate.component_renamed.test.test",
        )

        parent_category = Category.objects.create(
            name="Parent Category", slug="parent", project=self.project
        )
        child_category = Category.objects.create(
            name="Child Category",
            slug="child",
            category=parent_category,
            project=self.project,
        )

        self.component.category = child_category
        self.component.save(update_fields=["category"])
        translation = Translation.objects.get(pk=self.translation.pk)

        self.assertEqual(
            FedoraMessagingAddon.get_change_topic(
                Change(action=ActionEvents.PROJECT_BACKUP, project=self.project)
            ),
            "weblate.project_backed_up.test",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_change_topic(
                Change(action=ActionEvents.RENAME_CATEGORY, category=child_category)
            ),
            "weblate.category_renamed.test.parent.child",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_change_topic(
                Change(action=ActionEvents.RENAME_COMPONENT, component=self.component)
            ),
            "weblate.component_renamed.test.parent.child.test",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_change_topic(
                Change(action=ActionEvents.CHANGE, translation=translation)
            ),
            "weblate.translation_changed.test.parent.child.test.cs",
        )

    def test_prefixed_topic(self) -> None:
        self.assertEqual(
            FedoraMessagingAddon.get_prefixed_topic("weblate.test", ""),
            "weblate.test",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_prefixed_topic("weblate.test", None),
            "weblate.test",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_prefixed_topic(
                "weblate.test", "org.fedoraproject"
            ),
            "org.fedoraproject.weblate.test",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_prefixed_topic(
                "weblate.test", "org.fedoraproject."
            ),
            "org.fedoraproject.weblate.test",
        )
        self.assertEqual(
            FedoraMessagingAddon.get_prefixed_topic(
                "weblate.test", ".org.fedoraproject."
            ),
            "org.fedoraproject.weblate.test",
        )

    def test_body(self) -> None:
        for change in Change.objects.all():
            self.assertIsNotNone(FedoraMessagingAddon.get_change_body(change))

    def test_headers(self) -> None:
        for change in Change.objects.all():
            self.assertIsNotNone(FedoraMessagingAddon.get_change_headers(change))

    @staticmethod
    def get_fedora_message() -> WeblateMessage:
        return WeblateMessage(topic="weblate.test", headers={}, body={})

    def test_change_event_applies_topic_prefix(self) -> None:
        self.WEBHOOK_CLS.create(
            acting_user=self.user,
            configuration={
                **self.addon_configuration,
                "topic_prefix": ".org.fedoraproject.",
            },
        )

        with (
            patch.object(FedoraMessagingAddon, "publish_message") as publish_message,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

        publish_message.assert_called_once()
        message = publish_message.call_args.args[0]
        self.assertEqual(
            message.topic,
            "org.fedoraproject.weblate.translation_added.test.test.cs",
        )
        self.assertEqual(
            publish_message.call_args.kwargs,
            {
                "timeout": DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
                "connection_timeout": DEFAULT_FEDORA_MESSAGING_CONNECTION_TIMEOUT,
                "connection_attempts": DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
                "retry_delay": DEFAULT_FEDORA_MESSAGING_RETRY_DELAY,
            },
        )

    def test_render_activity_log_formats_message_id(self) -> None:
        addon = self.WEBHOOK_CLS.create(
            acting_user=self.user, configuration=self.addon_configuration
        )
        activity = AddonActivityLog(
            addon=addon.instance,
            details={"result": {"message_id": "77a2b12e-9f82-4411-aa83-249c984886fb"}},
        )

        self.assertEqual(
            addon.render_activity_log(activity),
            "Message ID: 77a2b12e-9f82-4411-aa83-249c984886fb",
        )

    @tempdir_setting("CACHE_DIR")
    def test_tls_credentials_validation_accepts_pem(self) -> None:
        FedoraMessagingAddon.configure_fedora_messaging(
            **self.get_tls_configuration(), force_update=True
        )

    def test_broker_tls_validation_skips_plain_amqp(self) -> None:
        with patch(
            "weblate.addons.fedora_messaging.socket.create_connection"
        ) as create_connection:
            FedoraMessagingAddon.validate_broker_tls("amqp://rabbitmq.example.com")

        create_connection.assert_not_called()

    @tempdir_setting("CACHE_DIR")
    def test_tls_credentials_validation_rejects_private_key(self) -> None:
        configuration = self.get_tls_configuration()
        configuration["client_key"] = "not a private key"

        with self.assertRaisesMessage(
            FedoraMessagingConfigurationError,
            "Client SSL key must be an unencrypted PEM encoded private key.",
        ):
            FedoraMessagingAddon.configure_fedora_messaging(
                **configuration, force_update=True
            )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    @tempdir_setting("CACHE_DIR")
    def test_form_rejects_certificate_dump(self) -> None:
        configuration: dict[str, object] = {**self.get_tls_configuration()}
        configuration["client_cert"] = (
            f"Certificate:\n    Data:\n{configuration['client_cert']}"
        )
        configuration["events"] = [str(ActionEvents.NEW)]

        form = FedoraMessagingAddonForm(
            self.user,
            FedoraMessagingAddon(FedoraMessagingAddon.create_object()),
            data=configuration,
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "Client SSL certificates must be valid PEM encoded X.509 certificates.",
            form.errors.as_text(),
        )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    @tempdir_setting("CACHE_DIR")
    def test_form_rejects_broker_tls_validation_failure(self) -> None:
        configuration: dict[str, object] = {
            **self.get_tls_configuration(),
            "events": [str(ActionEvents.NEW)],
        }

        with patch.object(
            FedoraMessagingAddon,
            "validate_broker_tls",
            side_effect=FedoraMessagingConfigurationError(
                "Could not verify TLS connection to the Fedora Messaging broker: "
                "certificate verify failed"
            ),
        ):
            form = FedoraMessagingAddonForm(
                self.user,
                FedoraMessagingAddon(FedoraMessagingAddon.create_object()),
                data=configuration,
            )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "Could not verify TLS connection to the Fedora Messaging broker",
            form.errors.as_text(),
        )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_form_rejects_too_long_topic_prefix(self) -> None:
        form = FedoraMessagingAddonForm(
            self.user,
            FedoraMessagingAddon(FedoraMessagingAddon.create_object()),
            data={
                **self.addon_configuration,
                "amqp_url": "amqp://localhost",
                "topic_prefix": "." + ("x" * (TOPIC_PREFIX_MAX_LENGTH + 1)) + ".",
            },
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "Topic prefix must not exceed",
            form.errors["topic_prefix"].as_text(),
        )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_form_rejects_non_ascii_topic_prefix(self) -> None:
        form = FedoraMessagingAddonForm(
            self.user,
            FedoraMessagingAddon(FedoraMessagingAddon.create_object()),
            data={
                **self.addon_configuration,
                "amqp_url": "amqp://localhost",
                "topic_prefix": "org.f\u00e9doraproject",
            },
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "Topic prefix can contain only ASCII characters",
            form.errors["topic_prefix"].as_text(),
        )

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_form_allows_max_length_topic_prefix(self) -> None:
        form = FedoraMessagingAddonForm(
            self.user,
            FedoraMessagingAddon(FedoraMessagingAddon.create_object()),
            data={
                **self.addon_configuration,
                "amqp_url": "amqp://localhost",
                "topic_prefix": "." + ("x" * TOPIC_PREFIX_MAX_LENGTH) + ".",
            },
        )

        self.assertTrue(form.is_valid(), form.errors.as_text())
        self.assertEqual(
            form.cleaned_data["topic_prefix"], "x" * TOPIC_PREFIX_MAX_LENGTH
        )

    def test_tls_credentials_are_masked_in_settings_fields(self) -> None:
        addon = FedoraMessagingAddon(
            FedoraMessagingAddon.create_object(
                configuration={
                    **self.get_tls_configuration(),
                    "events": [str(ActionEvents.NEW)],
                },
            )
        )

        settings_fields = dict(addon.get_settings_fields())

        self.assertEqual(settings_fields["CA certificate bundle (PEM)"], "configured")
        self.assertEqual(settings_fields["Client private key (PEM)"], "configured")
        self.assertEqual(settings_fields["Client certificate (PEM)"], "configured")
        for value in settings_fields.values():
            self.assertNotIn("-----BEGIN CERTIFICATE-----", str(value))
            self.assertNotIn("-----BEGIN PRIVATE KEY-----", str(value))

    def test_component_scopes(self) -> None:
        pass

    def test_project_scopes(self) -> None:
        pass

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_form(self) -> None:
        """Test FedoraMessagingAddonForm."""
        self.user.is_superuser = True
        self.user.save()
        params = self.addon_configuration.copy()
        params["name"] = self.WEBHOOK_CLS.name
        params["form"] = "1"

        # Wrong scope
        response = self.client.post(
            reverse("addons", kwargs=self.kw_component),
            params,
            follow=True,
        )
        self.assertNotContains(response, "Installed 1 add-on")
        response = self.client.post(
            reverse("addons", kwargs=self.kw_project_path),
            params,
            follow=True,
        )
        self.assertNotContains(response, "Installed 1 add-on")

        # Install
        response = self.client.post(
            reverse("manage-addons"),
            params,
            follow=True,
        )
        self.assertContains(response, "Installed 1 add-on")
        addon = Addon.objects.get(name=self.WEBHOOK_CLS.name)
        self.assertEqual(addon.configuration["topic_prefix"], "")

        # delete addon
        addon_id = addon.id
        response = self.client.post(
            reverse("addon-detail", kwargs={"pk": addon_id}),
            {"delete": "weblate.webhook.webhook"},
            follow=True,
        )
        self.assertContains(response, "No add-ons currently installed")

        # missing certs for SSL
        params["amqp_url"] = "amqps://nonexisting.example.com"
        response = self.client.post(
            reverse("manage-addons"),
            params,
            follow=True,
        )
        self.assertContains(
            response, "The SSL certificates have to be provided for SSL connection."
        )
        self.assertNotContains(response, "Installed 1 add-on")

        # certs but no SSL
        params["amqp_url"] = "amqp://nonexisting.example.com"
        params["ca_cert"] = "x"
        params["client_key"] = "x"
        params["client_cert"] = "x"
        response = self.client.post(
            reverse("manage-addons"),
            params,
            follow=True,
        )
        self.assertContains(
            response, "The SSL certificates are not used without a SSL connection."
        )
        self.assertNotContains(response, "Installed 1 add-on")

        # Install with SSL
        params.update(self.get_tls_configuration())
        params["topic_prefix"] = ".org.fedoraproject."
        with patch.object(FedoraMessagingAddon, "validate_broker_tls") as validate_tls:
            response = self.client.post(
                reverse("manage-addons"),
                params,
                follow=True,
            )
        validate_tls.assert_called_once_with("amqps://rabbitmq.example.com")
        self.assertContains(response, "Installed 1 add-on")
        addon = Addon.objects.get(name=self.WEBHOOK_CLS.name)
        self.assertEqual(
            addon.configuration["amqp_url"], "amqps://rabbitmq.example.com"
        )
        self.assertEqual(addon.configuration["topic_prefix"], "org.fedoraproject")
        self.assertEqual(
            addon.configuration["connection_timeout"],
            DEFAULT_FEDORA_MESSAGING_CONNECTION_TIMEOUT,
        )
        self.assertEqual(
            addon.configuration["publish_timeout"],
            DEFAULT_FEDORA_MESSAGING_PUBLISH_TIMEOUT,
        )
        self.assertEqual(
            addon.configuration["connection_attempts"],
            DEFAULT_FEDORA_MESSAGING_CONNECTION_ATTEMPTS,
        )
        self.assertEqual(
            addon.configuration["retry_delay"], DEFAULT_FEDORA_MESSAGING_RETRY_DELAY
        )

    def test_form_rejects_invalid_amqp_url_scheme(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("manage-addons"),
            {
                "name": self.WEBHOOK_CLS.name,
                "form": "1",
                "amqp_url": "https://example.com",
                "events": [str(ActionEvents.NEW)],
            },
            follow=True,
        )

        self.assertContains(response, "Enter a valid URL.")
        self.assertNotContains(response, "Installed 1 add-on")

    def test_form_rejects_private_amqp_target(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("manage-addons"),
            {
                "name": self.WEBHOOK_CLS.name,
                "form": "1",
                "amqp_url": "amqp://localhost",
                "events": [str(ActionEvents.NEW)],
            },
            follow=True,
        )

        self.assertContains(response, "internal or non-public address")
        self.assertNotContains(response, "Installed 1 add-on")

    @override_settings(WEBHOOK_RESTRICT_PRIVATE=False)
    def test_form_allows_private_amqp_target_when_restriction_disabled(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("manage-addons"),
            {
                "name": self.WEBHOOK_CLS.name,
                "form": "1",
                "amqp_url": "amqp://localhost",
                "events": [str(ActionEvents.NEW)],
            },
            follow=True,
        )

        self.assertContains(response, "Installed 1 add-on")

    @override_settings(WEBHOOK_PRIVATE_ALLOWLIST=["localhost"])
    def test_form_allows_private_amqp_target_when_allowlisted(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("manage-addons"),
            {
                "name": self.WEBHOOK_CLS.name,
                "form": "1",
                "amqp_url": "amqp://localhost",
                "events": [str(ActionEvents.NEW)],
            },
            follow=True,
        )

        self.assertContains(response, "Installed 1 add-on")


class TestCommand(SimpleTestCase):
    def test_list_addons(self) -> None:
        output = StringIO()
        call_command("list_addons", stdout=output)
        self.assertIn(".. _addon-event-add-on-installation:", output.getvalue())
        self.assertIn("Common add-on parameters", output.getvalue())

        with self.assertRaises(FileNotFoundError):
            call_command("list_addons", "-o", "missing_fileXXX.rst", stdout=StringIO())

    def test_configuration_groups(self) -> None:
        output = StringIO()
        call_command("list_addons", "--sections", "addons", stdout=output)
        generated = output.getvalue()
        expected = {
            "weblate.flags.bulk": ("Source flags", "Translation flags", "Labels"),
            "weblate.generate.pseudolocale": (
                "Source and target",
                "Prepended text",
                "Appended text",
                "Text expansion",
            ),
            "weblate.fedora_messaging.publish": (
                "Broker connection",
                "Timeouts and retries",
                "TLS credentials",
                "Event selection",
            ),
            "weblate.discovery.discovery": (
                "File matching",
                "Component naming and file templates",
                "Component lifecycle",
            ),
            "weblate.gettext.xgettext": (
                "Update behavior",
                "Input files",
                "Comment extraction",
                "Keywords",
                "Checks and ITS data",
            ),
            "weblate.gettext.meson": (
                "Update behavior",
                "Meson preset",
                "Comment extraction",
                "Keywords",
                "Checks and ITS data",
            ),
        }
        fake_addon = Addon(
            component=Component(project=Project(pk=-1), pk=-1, source_language_id=-1)
        )
        for addon_name, titles in expected.items():
            with self.subTest(addon=addon_name):
                addon = ADDONS[addon_name](fake_addon)
                addon.documentation_build = True
                form = addon.get_settings_form(None)
                assert form is not None
                get_groups = getattr(form, "get_field_groups", None)
                assert get_groups is not None
                groups = get_groups()
                self.assertEqual(tuple(str(group.title) for group in groups), titles)
                section = generated.split(f".. _addon-{addon_name}:\n", 1)[1].split(
                    ":Triggers:", 1
                )[0]
                position = 0
                for group in groups:
                    next_position = section.index(f"**{group.title}**")
                    self.assertGreater(next_position, position)
                    position = next_position
                    for name in group.fields:
                        if form.fields[name].widget.is_hidden:
                            continue
                        field_position = section.index(f"``{name}``", position)
                        self.assertGreater(field_position, position)
                        self.assertEqual(section.count(f"``{name}``"), 1)
                        position = field_position
                # Render the actual layouts without fetching database-backed choices.
                for field in form.fields.values():
                    if isinstance(
                        field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)
                    ):
                        queryset = field.queryset
                        assert queryset is not None
                        field.queryset = queryset.none()
                helper = getattr(form, "helper", None)
                assert helper is not None
                helper.disable_csrf = True
                with patch(
                    "weblate.utils.forms.SearchField.get_saved_search_choices",
                    return_value=[],
                ):
                    rendered = render_crispy_form(form)
                for title in titles:
                    if addon_name == "weblate.flags.bulk" and title == "Labels":
                        continue
                    self.assertIn(f">{title}</legend>", rendered)
        bulk = generated.split(".. _addon-weblate.flags.bulk:\n", 1)[1].split(
            ":Triggers:", 1
        )[0]
        self.assertIn("apply to their translations in every language", bulk)
        self.assertIn("Source strings are excluded", bulk)
        self.assertIn("shared across all languages", bulk)

    def test_configuration_groups_skip_hidden_and_internal_fields(self) -> None:
        class GroupedForm(forms.Form):
            general = forms.CharField(label="General")
            path = forms.CharField()
            hidden = forms.CharField(widget=forms.HiddenInput)
            visible = forms.CharField(label="Visible")

            def get_field_groups(self):
                return [
                    FormFieldGroup("Empty group", ("path", "hidden")),
                    FormFieldGroup(
                        "Visible group", ("visible", "visible"), "Scope description."
                    ),
                    FormFieldGroup("Duplicate group", ("visible",)),
                ]

        table = ListAddonsCommand().get_configuration_table(
            "weblate.flags.bulk", GroupedForm, GroupedForm()
        )
        self.assertEqual(
            table,
            [
                ["``general``", "General", ""],
                FullWidthRow("**Visible group**\n\nScope description."),
                ["``visible``", "Visible", ""],
            ],
        )

    def test_ungrouped_configuration_table(self) -> None:
        class PlainForm(forms.Form):
            value = forms.CharField(label="Value", help_text="Help text.")

        self.assertEqual(
            ListAddonsCommand().get_configuration_table(
                "plain", PlainForm, PlainForm()
            ),
            [["``value``", "Value", "Help text."]],
        )

    def test_list_addons_split_output(self) -> None:
        with (
            tempfile.NamedTemporaryFile(suffix=".rst", delete=False) as events_handle,
            tempfile.NamedTemporaryFile(suffix=".rst", delete=False) as addons_handle,
            tempfile.NamedTemporaryFile(
                suffix=".rst", delete=False
            ) as parameters_handle,
        ):
            events_path = Path(events_handle.name)
            addons_path = Path(addons_handle.name)
            parameters_path = Path(parameters_handle.name)
        self.addCleanup(events_path.unlink)
        self.addCleanup(addons_path.unlink)
        self.addCleanup(parameters_path.unlink)

        call_command(
            "list_addons",
            "--sections",
            "events",
            "-o",
            events_path,
            stdout=StringIO(),
        )
        call_command(
            "list_addons",
            "--sections",
            "addons",
            "-o",
            addons_path,
            stdout=StringIO(),
        )
        call_command(
            "list_addons",
            "--sections",
            "parameters",
            "-o",
            parameters_path,
            stdout=StringIO(),
        )

        events_content = events_path.read_text(encoding="utf-8")
        addons_content = addons_path.read_text(encoding="utf-8")
        parameters_content = parameters_path.read_text(encoding="utf-8")

        self.assertIn("Events that trigger add-ons", events_content)
        self.assertIn(".. _addon-event-add-on-installation:", events_content)
        self.assertNotIn("Built-in add-ons", events_content)
        self.assertNotIn("Common add-on parameters", events_content)

        self.assertIn("Built-in add-ons", addons_content)
        self.assertNotIn(".. _addon-event-add-on-installation:", addons_content)
        self.assertNotIn("Common add-on parameters", addons_content)
        self.assertNotIn("Customize XML output", addons_content)

        self.assertIn("Common add-on parameters", parameters_content)
        self.assertIn(".. _addon-choice-engines:", parameters_content)
        self.assertIn(".. _change-actions:", parameters_content)
        self.assertIn("Identifier", parameters_content)
        self.assertIn("Description", parameters_content)
        self.assertIn("``resource_updated``", parameters_content)
        self.assertIn(
            "A translation file was synchronized with its repository.",
            parameters_content,
        )
        self.assertNotIn("Built-in add-ons", parameters_content)
        self.assertNotIn("Events that trigger add-ons", parameters_content)
