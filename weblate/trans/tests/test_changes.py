# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for changes browsing."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from html import escape
from io import StringIO
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, patch

from django.core import serializers
from django.db import connection
from django.http import QueryDict
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from lxml import html

from weblate.accounts.tests.visibility import VisibilityPermissions
from weblate.accounts.visibility import public_profile_render
from weblate.auth.models import Group, Permission, Role, User, get_anonymous
from weblate.lang.models import Language
from weblate.screenshots.models import Screenshot
from weblate.trans.actions import ActionEvents
from weblate.trans.feeds import ChangeFeedScope, TranslationChangesFeed
from weblate.trans.forms import ChangesDateForm
from weblate.trans.models import Announcement, Change, Project, Translation, Unit
from weblate.trans.models.change import COMPONENT_ORIGINS
from weblate.trans.repository_context import repository_changes
from weblate.trans.source_snapshot import SourceSnapshot
from weblate.trans.templatetags.translations import format_last_changes_content
from weblate.trans.tests.test_views import (
    FixtureTestCase,
    ReusableViewTestCase,
    ViewTestCase,
)
from weblate.trans.tests.utils import clear_users_cache, get_test_actor
from weblate.trans.views.changes import ChangesView
from weblate.utils.change_origin import acting_user_context, change_origin_context
from weblate.utils.state import (
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.site import get_site_url
from weblate.utils.state import STATE_EMPTY, STATE_READONLY, STATE_TRANSLATED
from weblate.utils.stats import CategoryLanguage, ProjectLanguage
from weblate.utils.xml import parse_xml
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

    from weblate.trans.models import Component
    from weblate.utils.change_origin import ChangeOrigin


class ChangeDistanceTest(SimpleTestCase):
    def test_exact_distance(self) -> None:
        for old, target, expected in (
            ("", "", 0),
            ("", "abc", 3),
            ("abc", "", 3),
            ("abc", "abc", 0),
            ("abc", "adc", 1),
            ("abc", "abxc", 1),
            ("abxc", "abc", 1),
            ("on", "no", 1),
            ("CA", "ABC", 2),
            ("a" * 998 + "on", "a" * 998 + "no", 1),
        ):
            with self.subTest(old=old, target=target):
                self.assertEqual(
                    Change(old=old, target=target).get_distance(), expected
                )

    def test_exact_distance_budget(self) -> None:
        for old_length, target_length in ((1000, 1000), (1, 1_000_000)):
            with (
                self.subTest(old_length=old_length, target_length=target_length),
                patch(
                    "weblate.trans.models.change.DamerauLevenshtein.distance",
                    return_value=7,
                ) as distance,
            ):
                change = Change(old="a" * old_length, target="b" * target_length)
                self.assertEqual(change.get_distance(), 7)
                distance.assert_called_once_with(change.old, change.target)

    def test_large_distance(self) -> None:
        prefix = "p" * 1000
        suffix = "s" * 1000
        cases = (
            ("a" * 1000, "b" * 1001, 1001),
            ("a", "b" * 1_000_001, 1_000_001),
            ("a" * 100_000, "b" * 100_000, 100_000),
            ("a" * 100_000, "a" * 100_000, 0),
            ("", "a" * 100_000, 100_000),
            ("a" * 100_000, "", 100_000),
            (prefix + suffix, prefix + "x" + suffix, 1),
            (prefix + "x" + suffix, prefix + suffix, 1),
            (prefix, prefix + "x", 1),
            (suffix, "x" + suffix, 1),
            (prefix, prefix + "p", 1),
            (prefix + "on" + suffix, prefix + "no" + suffix, 2),
            (prefix + "abc" + suffix, prefix + "bca" + suffix, 3),
            ("🐈" * 1001, "🐕" * 1001, 1001),
            (prefix + "é" + suffix, prefix + "e\u0301" + suffix, 2),
        )
        with patch(
            "weblate.trans.models.change.DamerauLevenshtein.distance",
            side_effect=AssertionError("Unbounded exact distance calculation"),
        ):
            for index, (old, target, expected) in enumerate(cases):
                with self.subTest(case=index):
                    change = Change(old=old, target=target)
                    self.assertEqual(change.get_distance(), expected)
                    self.assertEqual(change.get_distance(), expected)


class ChangeStateDisplayTest(SimpleTestCase):
    def test_old_state_display(self) -> None:
        for details, expected in (
            ({}, ""),
            ({"state": STATE_TRANSLATED}, ""),
            ({"state": STATE_TRANSLATED, "old_state": STATE_TRANSLATED}, ""),
            ({"state": STATE_TRANSLATED, "old_state": -1}, ""),
            ({"state": STATE_TRANSLATED, "old_state": STATE_FUZZY}, "Needs editing"),
        ):
            with self.subTest(details=details):
                self.assertEqual(
                    str(Change(details=details).get_old_state_display()), expected
                )


class ChangeOriginTest(FixtureTestCase):
    def test_repository_changes_preserve_automation_attribution(self) -> None:
        @repository_changes
        def imported_change(component: Component) -> Change:
            return Change(component=component)

        origin: ChangeOrigin = {
            "scope": "automation",
            "automation": {"addon_id": 12, "activity_id": 34},
        }
        with change_origin_context(origin):
            change = imported_change(self.component)
        self.assertEqual(change.details["change_origin"], origin)
        self.assertEqual(change.details["automation_origin"], 34)

    def test_bulk_creation_and_historical_records(self) -> None:
        details = {"reason": "test"}
        with change_origin_context({"scope": "api"}):
            change = Change(project=self.project, details=details, user=self.user)
            Change.objects.bulk_create([change])
        change.refresh_from_db()
        self.assertEqual(change.details["change_origin"], {"scope": "api"})
        self.assertEqual(details, {"reason": "test"})
        with change_origin_context({"scope": "ui"}):
            change.save()
        change.refresh_from_db()
        self.assertEqual(change.details["change_origin"], {"scope": "api"})

        Change.objects.filter(pk=change.pk).update(details=details)
        with change_origin_context({"scope": "api"}):
            historical = Change.objects.only("id", "details").get(pk=change.pk)
            historical.save()
        historical.refresh_from_db()
        self.assertEqual(historical.details, details)

    def test_explicit_origin(self) -> None:
        with change_origin_context({"scope": "api"}):
            change = Change(details={"change_origin": {"scope": "repository"}})
        self.assertEqual(change.details["change_origin"], {"scope": "repository"})
        self.assertEqual(Change().details["change_origin"], {"scope": "system"})

    def test_fixture_history_has_no_origin(self) -> None:
        change = Change.objects.get(component=self.component, action=ActionEvents.MERGE)
        self.assertEqual(change.details, {})
        self.assertEqual(change.get_origin_display(), "")
        self.assertEqual(change.get_origin_description(), "")

    def test_serialized_history_preserves_origin(self) -> None:
        for details in (
            {},
            {"reason": "historical"},
            {"change_origin": {"scope": "api"}},
        ):
            with self.subTest(details=details):
                change = Change.objects.create(project=self.project, user=self.user)
                Change.objects.filter(pk=change.pk).update(details=details)
                change.refresh_from_db()
                serialized = serializers.serialize("json", [change])
                Change.objects.filter(pk=change.pk).delete()

                with change_origin_context({"scope": "ui"}):
                    (restored,) = serializers.deserialize("json", serialized)
                    self.assertEqual(cast("Change", restored.object).details, details)
                    restored.save()

                change.refresh_from_db()
                self.assertEqual(change.details, details)

    def test_component_creation_origins(self) -> None:
        for scope in ("ui", "api"):
            for origin, description in COMPONENT_ORIGINS.items():
                with self.subTest(scope=scope, origin=origin):
                    with change_origin_context({"scope": scope}):
                        self.component.post_create(self.user, origin=origin)
                    change = self.component.change_set.filter(
                        action=ActionEvents.CREATE_COMPONENT, user=self.user
                    ).latest("pk")
                    self.assertEqual(change.details["origin"], origin)
                    self.assertEqual(change.details["change_origin"], {"scope": scope})
                    self.assertEqual(change.get_details_display(), description)
                    for in_email in (False, True):
                        rendered = render_to_string(
                            "snippets/last-changes-content.html",
                            format_last_changes_content(
                                [change], self.user, in_email=in_email
                            ),
                        )
                        self.assertIn(str(description), rendered)
                        self.assertIn(
                            f"Origin: {change.get_origin_display()}",
                            html.fromstring(rendered).text_content(),
                        )

    def test_historical_component_creation_origin(self) -> None:
        change = Change.objects.create(
            user=self.user,
            component=self.component,
            action=ActionEvents.CREATE_COMPONENT,
            details={"origin": "vcs"},
        )
        Change.objects.filter(pk=change.pk).update(details={"origin": "vcs"})
        change.refresh_from_db()
        self.assertEqual(change.get_details_display(), COMPONENT_ORIGINS["vcs"])
        self.assertEqual(change.get_origin_display(), "")

    def test_component_creation_with_non_string_origin(self) -> None:
        change = Change(
            action=ActionEvents.CREATE_COMPONENT,
            details={"origin": {"scope": "system"}},
        )
        self.assertEqual(
            change.get_details_display(trusted=True),
            ActionEvents.CREATE_COMPONENT.label,
        )

    def test_history_label_visibility(self) -> None:
        from django.contrib.auth.models import AnonymousUser  # ruff: ignore[import-outside-top-level]

        change = Change(
            project=self.project,
            user=self.user,
            details={"ip_address": "127.0.0.1"},
        )
        for viewer in (
            self.user,
            self.anotheruser,
            AnonymousUser(),
            "digest recipient",
        ):
            with self.subTest(viewer=viewer):
                rendered = render_to_string(
                    "snippets/last-changes-content.html",
                    format_last_changes_content([change], viewer),
                )
                self.assertIn(
                    "Origin: System", html.fromstring(rendered).text_content()
                )
                self.assertNotIn("127.0.0.1", rendered)
        self.anotheruser.is_superuser = True
        context = format_last_changes_content([change], self.anotheruser)
        self.assertEqual(context["changes_with_context"][0]["origin"], "System")
        change.details.pop("change_origin")
        context = format_last_changes_content([change], self.user)
        self.assertEqual(context["changes_with_context"][0]["origin"], "")
        rendered = render_to_string("snippets/last-changes-content.html", context)
        self.assertFalse(
            html.fromstring(rendered).xpath('//span[contains(@class, "badge")]')
        )

    def test_origin_and_ip_address_layout(self) -> None:
        from django.contrib.auth.models import AnonymousUser  # ruff: ignore[import-outside-top-level]

        change = Change(
            project=self.project,
            user=self.user,
            details={"change_origin": {"scope": "ui"}, "ip_address": "127.0.0.1"},
        )
        self.anotheruser.is_superuser = True
        for viewer in (self.user, self.anotheruser, AnonymousUser()):
            for in_email in (False, True):
                with self.subTest(viewer=viewer, in_email=in_email):
                    content = render_to_string(
                        "snippets/last-changes-content.html",
                        format_last_changes_content(
                            [change], viewer, in_email=in_email
                        ),
                    )
                    tree = html.fromstring(content)
                    badges = tree.xpath(
                        '//div[contains(@class, "history-author")]/span[contains(@class, "badge")]'
                    )
                    expected = ["Web"]
                    if viewer.is_superuser:
                        expected.append("127.0.0.1")
                    self.assertEqual(
                        ["".join(badge.xpath("text()")).strip() for badge in badges],
                        expected,
                    )
                    self.assertIn("Origin: Web", badges[0].text_content())
                    self.assertEqual(
                        badges[0].get("title"),
                        "Initiated through the web interface.",
                    )
                    if viewer.is_superuser:
                        self.assertIn("IP address: 127.0.0.1", badges[1].text_content())
                        self.assertEqual(
                            badges[1].get("title"),
                            "IP address recorded for this change.",
                        )
                    for badge in badges:
                        if in_email:
                            self.assertIsNone(badge.get("tabindex"))
                            self.assertIsNone(badge.get("data-bs-toggle"))
                            self.assertIn(badge.attrib["title"], badge.text_content())
                        else:
                            self.assertEqual(badge.get("tabindex"), "0")
                            self.assertEqual(badge.get("data-bs-toggle"), "tooltip")
                    breadcrumbs = tree.xpath('//ul[@class="breadcrumb"]')
                    self.assertNotIn("127.0.0.1", breadcrumbs[0].text_content())
                    if not viewer.is_superuser:
                        self.assertNotIn("127.0.0.1", content)

    def test_origin_badge_labels(self) -> None:
        for scope, label, description in (
            ("ui", "Web", "Initiated through the web interface."),
            ("api", "API", "Initiated through the API using an authentication token."),
            (
                "repository",
                "Repository",
                "Imported from translation files in the repository.",
            ),
            (
                "system",
                "System",
                "Created by Weblate without a recorded initiating request.",
            ),
            ("automation", "Automation", "Created by automation #12 (run #34)."),
            ("future", "", ""),
        ):
            for in_email in (False, True):
                with self.subTest(scope=scope, in_email=in_email):
                    change = Change(
                        project=self.project,
                        user=self.user,
                        details={
                            "change_origin": {
                                "scope": scope,
                                "automation": {"addon_id": 12, "activity_id": 34},
                            },
                            "ip_address": "2001:db8:1234:5678:90ab:cdef:1234:5678",
                        },
                    )
                    viewer = self.anotheruser
                    viewer.is_superuser = True
                    content = render_to_string(
                        "snippets/last-changes-content.html",
                        format_last_changes_content(
                            [change], viewer, in_email=in_email
                        ),
                    )
                    badges = html.fromstring(content).xpath(
                        '//div[contains(@class, "history-author")]/span[contains(@class, "badge")]'
                    )
                    expected = [label] if label else []
                    expected.append(change.details["ip_address"])
                    self.assertEqual(
                        ["".join(badge.xpath("text()")).strip() for badge in badges],
                        expected,
                    )
                    if label:
                        self.assertEqual(badges[0].get("title"), description)
                    self.assertEqual(change.get_origin_description(), description)

    def test_invalid_origin_and_automation_descriptions(self) -> None:
        invalid_origins: tuple[object, ...] = (
            None,
            [],
            {"scope": None},
            {"scope": "unknown"},
        )
        for origin in invalid_origins:
            with self.subTest(origin=origin):
                change = Change(details={"change_origin": origin})
                self.assertEqual(change.get_origin_display(), "")
                self.assertEqual(change.get_origin_description(), "")
        for automation in (
            None,
            {},
            {"addon_id": "12", "activity_id": 34},
            {"addon_id": 12},
        ):
            with self.subTest(automation=automation):
                change = Change(
                    details={
                        "change_origin": {
                            "scope": "automation",
                            "automation": automation,
                        }
                    }
                )
                self.assertEqual(change.get_origin_display(), "Automation")
                self.assertEqual(
                    change.get_origin_description(), "Created by an automation."
                )


class ChangeUserTest(TestCase):
    def test_fixture_actor_is_reused_within_test(self) -> None:
        actor = get_test_actor(self)
        with self.assertNumQueries(0):
            self.assertIs(get_test_actor(self), actor)

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user("history-user", "history@example.com")

    def test_missing_user_is_reported_on_insert(self) -> None:
        for values in ({}, {"user": None}):
            with (
                self.subTest(values=values),
                patch("weblate.trans.models.change.report_message") as report,
            ):
                change = Change(**values)
                report.assert_not_called()
                with self.assertWarnsRegex(
                    RuntimeWarning, "History entry created without a user"
                ):
                    change.save()
                report.assert_called_once_with(
                    "History entry created without a user",
                    level="error",
                    project=None,
                    extra_log=f"Change action: {change.action}",
                )
                change.refresh_from_db()
                self.assertIsNone(change.user_id)
                change.save()
                report.assert_called_once()

    def test_missing_user_is_reported_by_manager(self) -> None:
        with (
            patch("weblate.trans.models.change.report_message") as report,
            self.assertWarnsRegex(
                RuntimeWarning, "History entry created without a user"
            ),
        ):
            change = Change.objects.create()
        self.assertIsNone(change.user_id)
        report.assert_called_once()

    def test_bulk_insert_reports_only_missing_users(self) -> None:
        changes = [
            Change(),
            Change(user=None),
            Change(user=self.user),
            Change(user_id=self.user.pk),
            Change(user=get_anonymous()),
        ]
        with (
            patch("weblate.trans.models.change.report_message") as report,
            self.assertWarnsRegex(
                RuntimeWarning, "History entry created without a user"
            ) as warning,
        ):
            Change.objects.bulk_create(changes)
        self.assertEqual(len(warning.warnings), 2)
        self.assertEqual(report.call_count, 2)
        self.assertEqual(
            Change.objects.filter(pk__in=[change.pk for change in changes]).count(),
            len(changes),
        )
        self.assertIsNone(Change.objects.get(pk=changes[-1].pk).user_id)

    def test_explicit_users_are_not_reported(self) -> None:
        for values in (
            {"user": self.user},
            {"user_id": self.user.pk},
            {"user": get_anonymous()},
        ):
            with (
                self.subTest(values=values),
                patch("weblate.trans.models.change.report_message") as report,
            ):
                change = Change.objects.create(**values)
                change.refresh_from_db()
                change.save()
                report.assert_not_called()

    def test_anonymous_user_keeps_ip_address(self) -> None:
        with (
            patch("weblate.trans.models.change.report_message") as report,
            patch.object(Change, "get_ip_address", return_value="192.0.2.1"),
        ):
            change = Change.objects.create(user=get_anonymous())
        change.refresh_from_db()
        self.assertIsNone(change.user_id)
        self.assertEqual(change.details["ip_address"], "192.0.2.1")
        report.assert_not_called()

    @override_settings(SENTRY_DSN="https://public@example.com/1")
    def test_missing_user_reaches_sentry_as_error_message(self) -> None:
        sentry = Mock()
        with (
            patch("weblate.utils.errors.get_sentry_sdk", return_value=sentry),
            self.assertWarnsRegex(
                RuntimeWarning, "History entry created without a user"
            ),
        ):
            change = Change.objects.create()
        sentry.capture_message.assert_called_once_with(
            "History entry created without a user"
        )
        sentry.set_level.assert_called_once_with("error")
        sentry.capture_exception.assert_not_called()
        self.assertTrue(Change.objects.filter(pk=change.pk, user=None).exists())

    def test_missing_user_warning_is_an_error(self) -> None:
        change = Change()
        with (
            patch("weblate.trans.models.change.report_message") as report,
            self.assertRaisesRegex(
                RuntimeWarning, "History entry created without a user"
            ),
        ):
            change.save()
        report.assert_called_once()
        self.assertIsNone(change.pk)

    def test_missing_user_warning_stops_bulk_insert(self) -> None:
        changes = [Change(user=self.user), Change()]
        with (
            patch("weblate.trans.models.change.report_message") as report,
            self.assertRaisesRegex(
                RuntimeWarning, "History entry created without a user"
            ),
        ):
            Change.objects.bulk_create(changes)
        report.assert_called_once()
        self.assertFalse(Change.objects.exists())


class ChangeCompletionTest(ViewTestCase):
    def complete_component(self, user: User) -> None:
        last_unit = self.get_unit("Hello, world!\n")
        with self.captureOnCommitCallbacks(execute=True):
            last_unit.translate(self.user, "", STATE_EMPTY)
        for translation in self.component.translation_set.exclude_source():
            for unit in (
                translation.unit_set.exclude(pk=last_unit.pk)
                .exclude(state=STATE_READONLY)
                .order_by("pk")
            ):
                if unit.state < STATE_TRANSLATED:
                    with self.captureOnCommitCallbacks(execute=True):
                        unit.translate(
                            self.user,
                            [
                                "Completed translation"
                                for _ in range(translation.plural.number)
                            ]
                            if unit.is_plural
                            else "Completed translation",
                            STATE_TRANSLATED,
                        )

        last_unit.translation.stats.update_stats()
        self.assertEqual(
            last_unit.translation.stats.translated,
            last_unit.translation.stats.all - 1,
        )
        previous_change = self.component.change_set.latest("pk")
        with (
            patch("weblate.trans.models.change.report_message") as report,
            self.captureOnCommitCallbacks(execute=True),
        ):
            last_unit.translate(user, "Completed translation", STATE_TRANSLATED)
        report.assert_not_called()

        completions = self.component.change_set.filter(
            pk__gt=previous_change.pk,
            action__in=(ActionEvents.COMPLETE, ActionEvents.COMPLETED_COMPONENT),
        )
        self.assertCountEqual(
            completions.values_list("action", flat=True),
            (ActionEvents.COMPLETE, ActionEvents.COMPLETED_COMPONENT),
        )
        self.assertFalse(
            completions.exclude(user=None if user.is_anonymous else user).exists()
        )

    def test_anonymous_completion(self) -> None:
        self.complete_component(get_anonymous())

    def test_authenticated_completion(self) -> None:
        self.complete_component(self.user)


class ChangeScopeTest(ViewTestCase):
    def test_history_excludes_component_now_in_private_project(self) -> None:
        private = Project.objects.create(
            name="Private history destination",
            slug="private-history-destination",
            access_control=Project.ACCESS_PRIVATE,
        )
        component = self.create_po(project=private, name="Moved component")
        change = Change.objects.create(
            action=ActionEvents.LOCK,
            user=self.user,
            project=self.project,
            component=component,
        )
        Change.objects.filter(pk=change.pk).update(project=self.project)
        change.refresh_from_db()
        self.assertEqual(change.project_id, self.project.pk)

        visible = Change.objects.filter(pk=change.pk).filter_components(get_anonymous())
        self.assertFalse(visible.exists())

    def test_history_prefetch_preserves_live_component_project(self) -> None:
        former = Project.objects.create(name="Former", slug="former")
        change = Change(project=former, component=self.component)
        change.project = former

        Change.objects.preload_list([change])
        self.assertEqual(self.component.project_id, self.project.pk)
        change.fill_in_prefetched()
        self.assertEqual(self.component.project_id, self.project.pk)

    def test_history_prefetch_preserves_live_project_workspace(self) -> None:
        former = Workspace.objects.create(name="Former workspace")
        current = Workspace.objects.create(name="Current workspace")
        project = Project.objects.create(
            name="Moved project", slug="moved-project", workspace=current
        )
        change = Change(project=project, workspace=former)
        change.workspace = former

        Change.objects.preload_list([change])
        self.assertEqual(project.workspace_id, current.pk)
        change.fill_in_prefetched()
        self.assertEqual(project.workspace_id, current.pk)

    def test_settings_change_requires_actor(self) -> None:
        self.enterContext(acting_user_context(None))
        self.component.restricted = True
        with (
            patch("weblate.trans.models.change.report_message") as report,
            self.assertRaisesRegex(
                RuntimeWarning, "History entry created without a user"
            ),
        ):
            self.component.save(update_fields=["restricted"])
        report.assert_called_once()

    def test_language_scoped_history(self) -> None:
        language = self.translation.language
        category = self.create_category(self.project)
        scopes: tuple[
            tuple[
                dict[str, object],
                ProjectLanguage | Translation | CategoryLanguage | Language,
            ],
            ...,
        ] = (
            ({"project": self.project}, ProjectLanguage(self.project, language)),
            (
                {"project": self.project, "component": self.component},
                self.translation,
            ),
            ({"category": category}, CategoryLanguage(category, language)),
            ({}, language),
        )
        for scope, expected in scopes:
            for action in (ActionEvents.ANNOUNCEMENT, ActionEvents.COMMENT):
                with self.subTest(scope=scope, action=action):
                    if action == ActionEvents.ANNOUNCEMENT:
                        announcement = Announcement.objects.create(
                            language=language,
                            message="Scoped announcement",
                            user=self.user,
                            **scope,
                        )
                        change = Change.objects.get(announcement=announcement)
                    else:
                        change = Change(action=action, language=language, **scope)
                    self.assertIsNone(change.translation_id)
                    content = render_to_string(
                        "snippets/last-changes-content.html",
                        format_last_changes_content([change], self.user),
                    )
                    url = expected.get_absolute_url()
                    self.assertInHTML(
                        f'<li class="breadcrumb-item"><a href="{url}">{escape(str(language))}</a></li>',
                        content,
                    )
                    actions = html.fromstring(content).xpath(
                        '//div[@class="content-actions"]'
                    )
                    self.assertEqual(len(actions), 1)
                    primary_links = actions[0].xpath("./a/@href")
                    if change.pk is None:
                        self.assertEqual(primary_links, [url])
                    else:
                        self.assertEqual(
                            primary_links,
                            [reverse("change-detail", kwargs={"pk": change.pk})],
                        )
                        self.assertEqual(
                            actions[0].xpath(".//a[@class='dropdown-item']/@href"),
                            [url],
                        )
                    self.assertEqual(change.get_absolute_url(), url)
                    self.assertIsNone(change.translation_id)

    def test_component_language_resolution_is_cached(self) -> None:
        Translation.objects.filter(pk=self.translation.pk).update(
            language_code="custom"
        )
        change = Change(component=self.component, language=self.translation.language)
        with self.assertNumQueries(1):
            resolved = change.path_object
        self.assertEqual(resolved, self.translation)
        self.assertEqual(cast("Translation", resolved).language_code, "custom")
        expected_url = self.translation.get_absolute_url()
        with self.assertNumQueries(0):
            self.assertIs(change.path_object, resolved)
            self.assertEqual(change.get_absolute_url(), expected_url)
        self.assertIsNone(change.translation_id)

    def test_missing_translation_falls_back_to_component(self) -> None:
        language = Language.objects.exclude(
            pk__in=self.component.translation_set.values("language_id")
        ).first()
        self.assertIsNotNone(language)
        change = Change(component=self.component, language=language)
        self.assertEqual(change.path_object, self.component)
        self.assertEqual(change.get_absolute_url(), self.component.get_absolute_url())

    def test_existing_destinations(self) -> None:
        category = self.create_category(self.project)
        for field, obj in (
            ("translation", self.translation),
            ("component", self.component),
            ("category", category),
            ("project", self.project),
        ):
            with self.subTest(field=field):
                change = Change(**{field: obj})
                self.assertEqual(change.path_object, obj)
                self.assertEqual(change.get_absolute_url(), obj.get_absolute_url())
        self.assertEqual(Change().get_absolute_url(), "/")

    def test_detail_destinations_take_precedence(self) -> None:
        change = Change(translation=self.translation)
        for field, model in (("unit", Unit), ("screenshot", Screenshot)):
            with self.subTest(field=field):
                detail = model()
                setattr(change, field, detail)
                with patch.object(
                    detail, "get_absolute_url", return_value=f"/{field}/"
                ):
                    self.assertEqual(change.get_absolute_url(), f"/{field}/")
                setattr(change, field, None)


class ChangeQueriesTest(FixtureTestCase):
    def test_string_representation_omits_contributor_without_queries(self) -> None:
        change = Change(project=self.project, user_id=self.user.pk)
        with self.assertNumQueries(0):
            self.assertEqual(
                str(change),
                f"{change.get_action_display()} at {change.timestamp} on {self.project}",
            )

    def create_history_changes(
        self, action: ActionEvents, *, snapshot: bool = False
    ) -> list[Change]:
        Change.objects.all().delete()
        units = list(self.translation.unit_set.order_by("pk")[:3])
        self.assertEqual(len(units), 3)
        changes = []
        for unit in units:
            details = (
                {
                    "source_snapshot": SourceSnapshot.from_unit(
                        unit, canonical=True
                    ).as_dict()
                }
                if snapshot
                else {}
            )
            changes.append(
                Change.objects.create(
                    unit=unit,
                    user=self.user,
                    action=action,
                    old="Previous text",
                    target="Updated text",
                    details=details,
                )
            )
        return changes

    def test_recent_prefetches_source_translation_plurals(self) -> None:
        changes = self.create_history_changes(ActionEvents.CHANGE)
        recent = self.project.change_set.recent(skip_preload="project")
        self.assertCountEqual(
            [change.pk for change in recent], [change.pk for change in changes]
        )
        expected_plural = self.component.source_translation.plural

        with self.assertNumQueries(0):
            for change in recent:
                assert change.unit is not None
                self.assertEqual(
                    change.unit.source_unit.translation.plural, expected_plural
                )

    def test_history_render_does_not_fetch_translation_metadata(self) -> None:
        self.component.do_lock(self.user)
        for action in (ActionEvents.CHANGE, ActionEvents.SOURCE_CHANGE):
            for snapshot in (False, True):
                with self.subTest(action=action, snapshot=snapshot):
                    changes = self.create_history_changes(action, snapshot=snapshot)
                    recent = self.project.change_set.recent(skip_preload="project")
                    with CaptureQueriesContext(connection) as queries:
                        rendered = render_to_string(
                            "snippets/last-changes-content.html",
                            format_last_changes_content(recent, ""),
                        )
                    self.assertEqual(
                        rendered.count('class="history-data col-md-9"'), len(changes)
                    )
                    self.assertIn("Updated", html.fromstring(rendered).text_content())
                    self.assertEqual(
                        rendered.count('class="state-icon history-lock"'), len(changes)
                    )
                    metadata_queries = [
                        query["sql"]
                        for query in queries
                        if 'FROM "trans_translation"' in query["sql"]
                        or 'FROM "lang_plural"' in query["sql"]
                        or 'FROM "trans_component"' in query["sql"]
                        or 'FROM "trans_unit"' in query["sql"]
                    ]
                    self.assertEqual(metadata_queries, [])


class FeedQueriesTest(FixtureTestCase):
    # Reverse managers populate different related objects up front, so the
    # fixed query budget differs between project/component/translation feeds.
    # This includes two bulk queries for source translations and their plurals,
    # a bulk lookup for current component projects, plus the public viewer
    # lookup and its fixed permission/2FA query cost.
    PROJECT_FEED_QUERIES = 23
    COMPONENT_FEED_QUERIES = 21
    TRANSLATION_FEED_QUERIES = 22

    def setUp(self) -> None:
        super().setUp()
        # Permission filtering has a fixed, request-scoped query cost. This test
        # focuses on queries needed to render each feed item.
        self.user.is_superuser = True
        Change.objects.all().delete()

    def add_feed_changes(self, count: int) -> None:
        for index in range(count):
            self.change_unit(
                f"Feed query target {index}\n",
                translation=self.translation,
            )

    def assert_feed_queries(self, obj, expected_queries: int) -> None:
        feed = TranslationChangesFeed()
        clear_users_cache()
        with self.assertNumQueries(expected_queries), public_profile_render():
            items = list(feed.items(ChangeFeedScope(self.user, obj)))
            for item in items:
                feed.item_description(item)
                feed.item_author_name(item)

    def test_project_feed_queries_do_not_scale_with_change_count(self) -> None:
        self.add_feed_changes(1)
        self.assert_feed_queries(self.project, self.PROJECT_FEED_QUERIES)
        self.add_feed_changes(5)
        self.assert_feed_queries(self.project, self.PROJECT_FEED_QUERIES)

    def test_component_feed_queries_do_not_scale_with_change_count(self) -> None:
        self.add_feed_changes(1)
        self.assert_feed_queries(self.component, self.COMPONENT_FEED_QUERIES)
        self.add_feed_changes(5)
        self.assert_feed_queries(
            self.component,
            self.COMPONENT_FEED_QUERIES,
        )

    def test_translation_feed_queries_do_not_scale_with_change_count(self) -> None:
        self.add_feed_changes(1)
        self.assert_feed_queries(self.translation, self.TRANSLATION_FEED_QUERIES)
        self.add_feed_changes(5)
        self.assert_feed_queries(
            self.translation,
            self.TRANSLATION_FEED_QUERIES,
        )


class ChangesTest(ReusableViewTestCase):
    def test_history_category_queries_do_not_scale_with_components(self) -> None:
        root = self.create_category(self.project)
        parent = self.create_category(self.project, category=root)
        category = self.create_category(self.project, category=parent)
        language = self.translation.language
        translations = [
            self.create_po(
                project=self.project, category=category, name=f"Categorized {index}"
            ).translation_set.get(language=language)
            for index in range(3)
        ]
        Change.objects.all().delete()
        uncategorized = Change.objects.create(
            translation=self.translation, user=self.user, action=ActionEvents.LOCK
        )
        expected = {uncategorized.pk: self.translation}
        project_language = ProjectLanguage(self.project, language)
        browser_urls = (
            reverse("changes"),
            reverse("changes", kwargs={"path": project_language.get_url_path()}),
        )
        api_url = reverse("api:project-changes", kwargs={"slug": self.project.slug})
        query_counts: dict[str, int] = {}
        for batch in (translations[:1], translations[1:]):
            for translation in batch:
                change = Change.objects.create(
                    translation=translation, user=self.user, action=ActionEvents.LOCK
                )
                # The category stored in history can differ from the live path.
                Change.objects.filter(pk=change.pk).update(category=root)
                expected[change.pk] = translation

            for url in (*browser_urls, api_url):
                with self.subTest(url=url, changes=len(expected)):
                    clear_users_cache()
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    count = sum(
                        any(
                            f'FROM "{table}"' in query["sql"]
                            for table in (
                                "trans_category",
                                "trans_project",
                                "workspaces_workspace",
                            )
                        )
                        for query in queries
                    )
                    self.assertEqual(count, query_counts.setdefault(url, count))
                    if url == api_url:
                        results = {
                            entry["id"]: entry for entry in response.json()["results"]
                        }
                        self.assertEqual(results.keys(), expected.keys())
                        for pk, translation in expected.items():
                            project, *component_path, code = translation.get_url_path()
                            component = "%2F".join(component_path)
                            for field, url_name, lookup in (
                                (
                                    "component",
                                    "api:component-detail",
                                    {"project__slug": project, "slug": component},
                                ),
                                (
                                    "translation",
                                    "api:translation-detail",
                                    {
                                        "component__project__slug": project,
                                        "component__slug": component,
                                        "language__code": code,
                                    },
                                ),
                            ):
                                self.assertEqual(
                                    results[pk][field],
                                    response.wsgi_request.build_absolute_uri(
                                        reverse(url_name, kwargs=lookup)
                                    ),
                                )
                    else:
                        document = html.fromstring(response.content)
                        rows = document.xpath('//tbody[@id="changes-list"]/tr')
                        self.assertEqual(len(rows), len(expected))
                        links = document.xpath(
                            '//tbody[@id="changes-list"]//ul[@class="breadcrumb"]//a/@href'
                        )
                        for translation in expected.values():
                            self.assertIn(translation.get_absolute_url(), links)

    def test_current_component_lock_in_language_history(self) -> None:
        language = self.translation.language
        unlocked_component = self.create_po(
            project=self.project, name="Unlocked component"
        )
        unlocked_translation = unlocked_component.translation_set.get(language=language)
        self.component.do_lock(self.user)
        Change.objects.all().delete()
        locked_change = Change.objects.create(
            unit=self.get_unit(), user=self.user, action=ActionEvents.SOURCE_CHANGE
        )
        unlocked_change = Change.objects.create(
            unit=self.get_unit(translation=unlocked_translation),
            user=self.user,
            action=ActionEvents.SOURCE_CHANGE,
        )
        component_change = self.component.change_set.create(
            language=language, user=self.user, action=ActionEvents.LOCK
        )
        announcement = Announcement.objects.create(
            language=language, user=self.user, message="Language announcement"
        )
        language_change = Change.objects.get(announcement=announcement)
        urls = (
            reverse("show_language", kwargs={"lang": language.code}),
            reverse("changes", kwargs={"path": language.get_url_path()}),
        )
        for locked in (True, False):
            if not locked:
                self.component.do_lock(self.user, lock=False)
            for url in urls:
                with self.subTest(locked=locked, url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    document = html.fromstring(response.content)
                    for change, expected in (
                        (locked_change, locked),
                        (component_change, locked),
                        (unlocked_change, False),
                        (language_change, False),
                    ):
                        rows = document.xpath(
                            '//tbody[@id="changes-list"]/tr[.//a[@href=$url]]',
                            url=reverse("change-detail", kwargs={"pk": change.pk}),
                        )
                        self.assertEqual(len(rows), 1)
                        icons = rows[0].xpath(
                            './/span[@class="state-icon history-lock"]'
                        )
                        self.assertEqual(len(icons), int(expected))
                        if expected:
                            self.assertEqual(
                                icons[0].get("aria-label"),
                                "This translation is locked.",
                            )
                            self.assertEqual(icons[0].get("tabindex"), "0")
                            self.assertTrue(
                                icons[0].xpath(
                                    'parent::li[parent::ul[@class="breadcrumb"] and preceding-sibling::li[1]/a]'
                                )
                            )

    def test_email_author_filter_requires_account_lookup_permission(self) -> None:
        author = User.objects.create_user("hidden-author", "hidden@example.org", "x")
        self.client.logout()
        url = reverse("changes")

        response = self.client.get(url, {"user": author.email})
        self.assertContains(response, "Could not find any such user.")
        response = self.client.get(url, {"user": author.username})
        self.assertNotContains(response, "Could not find any such user.")

        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        response = self.client.get(url, {"user": author.email})
        self.assertNotContains(response, "Could not find any such user.")

    def assert_author_filter(self, url: str, author: str, *, known: bool) -> None:
        missing = "Could not find any such user."
        for field in ("user", "exclude_user"):
            with self.subTest(url=url, field=field, author=author):
                response = self.client.get(url, {field: author})
                self.assertFormError(
                    response.context["form"], field, [] if known else [missing]
                )
                if known:
                    self.assertNotContains(response, missing)
                else:
                    self.assertContains(response, missing)
                    self.assertEqual(list(response.context["object_list"]), [])

    def hide_authors(self) -> None:
        permission = Permission.objects.get(codename="contribution.view_author")
        for role in Role.objects.filter(permissions=permission):
            role.permissions.remove(permission)
        clear_users_cache()

    @VisibilityPermissions(directory="disabled", profile="admins")
    def test_author_filter_requires_profile_access(self) -> None:
        email = "hidden@example.org"
        hidden = User.objects.create_user("hidden-author", email, "x")
        url = reverse("changes")

        # Existing user has to look the same as a missing one
        self.assert_author_filter(url, hidden.username, known=False)
        self.assert_author_filter(url, "missing-author", known=False)
        self.client.logout()
        self.assert_author_filter(url, hidden.username, known=False)
        self.assert_author_filter(url, "missing-author", known=False)

        # Own name is always available
        self.client.force_login(hidden)
        self.assert_author_filter(url, hidden.username, known=True)

        role = Role.objects.create(name="Custom visibility")
        team = Group.objects.create(name="Custom visibility")
        team.roles.add(role)
        self.user.groups.add(team)
        self.client.force_login(self.user)
        for permission, by_name, by_email in (
            ("user.browse", False, False),
            ("user.profile", True, False),
            ("user.view", True, True),
            ("user.edit", True, True),
        ):
            with self.subTest(permission=permission):
                role.permissions.set(Permission.objects.filter(codename=permission))
                self.assert_author_filter(url, hidden.username, known=by_name)
                self.assert_author_filter(url, email, known=by_email)

    @VisibilityPermissions(directory="disabled", profile="admins")
    def test_author_filter_allows_authors_in_history(self) -> None:
        author = self.anotheruser
        change = Change.objects.create(
            translation=self.translation, user=author, action=ActionEvents.LOCK
        )
        private_author = User.objects.create_user(
            "private-author", "private@example.org", "x"
        )
        private_project = self.create_project(
            name="Private history",
            slug="private-history",
            access_control=Project.ACCESS_PRIVATE,
        )
        Change.objects.create(
            project=private_project, user=private_author, action=ActionEvents.LOCK
        )
        site_url = reverse("changes")
        translation_url = reverse("changes", kwargs=self.kw_translation)
        other_url = reverse(
            "changes",
            kwargs={
                "path": self.component.translation_set.get(
                    language_code="de"
                ).get_url_path()
            },
        )

        for anonymous in (False, True):
            with self.subTest(anonymous=anonymous):
                if anonymous:
                    self.client.logout()
                # The history shows the author even without profile access
                for url in (site_url, translation_url):
                    self.assert_author_filter(url, author.username, known=True)
                    response = self.client.get(url, {"user": author.username})
                    self.assertEqual(list(response.context["object_list"]), [change])
                # There is nothing by the author in this history
                self.assert_author_filter(other_url, author.username, known=False)
                # The only change is not accessible
                self.assert_author_filter(
                    site_url, private_author.username, known=False
                )

        self.hide_authors()
        self.assert_author_filter(site_url, author.username, known=False)
        self.client.force_login(self.user)
        self.assert_author_filter(site_url, author.username, known=False)

    @VisibilityPermissions(directory="disabled", profile="admins")
    def test_author_filter_exports_require_profile_access(self) -> None:
        User.objects.create_user("hidden-author", "hidden@example.org", "x")
        self.project.add_user(self.user, "Administration")
        self.hide_authors()
        Change.objects.all().delete()
        for user in (self.user, self.anotheruser):
            Change.objects.create(
                translation=self.translation, user=user, action=ActionEvents.LOCK
            )
        csv_url = reverse("changes-csv", kwargs={"path": self.project.get_url_path()})
        header = b"timestamp,action,user,url,target,edit_distance\r\n"
        other_filters: tuple[dict[str, str | int], ...] = (
            {},
            {"action": ActionEvents.LOCK},
            {"period": "01/01/2000 - 12/31/2099"},
        )
        for params in other_filters:
            with self.subTest(params=params):
                response = self.client.get(csv_url, params)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.content.startswith(header))
                self.assertEqual(len(response.content.splitlines()), 3)

        # Existing user has to look the same as a missing one
        for username in ("hidden-author", "missing-author"):
            for field in ("user", "exclude_user"):
                with self.subTest(username=username, field=field):
                    response = self.client.get(
                        reverse("changes-rss"), {field: username}
                    )
                    self.assert_rss_response(response)
                    document = parse_xml(response.content)
                    self.assertEqual(
                        document.findtext("channel/link"),
                        get_site_url(reverse("changes")),
                    )
                    self.assertEqual(document.findall("channel/item"), [])

                    # The download is empty regardless of the other filters
                    for params in other_filters:
                        response = self.client.get(csv_url, {field: username, **params})
                        self.assertEqual(response.content, header)

        # The download includes all authors regardless of their visibility
        response = self.client.get(csv_url, {"user": self.anotheruser.username})
        rows = list(csv.DictReader(StringIO(response.content.decode())))
        self.assertEqual([row["user"] for row in rows], [self.anotheruser.username])

    def test_anonymous_history_skips_large_diffs(self) -> None:
        Change.objects.all().delete()
        unit = self.get_unit()
        target = "B" * 10_000
        changes = Change.objects.bulk_create(
            [
                Change(
                    unit=unit,
                    user=self.user,
                    action=ActionEvents.CHANGE,
                    old="A" * 10_000,
                    target=target,
                )
                for _ in range(20)
            ]
        )
        self.client.logout()

        with patch(
            "weblate.utils.diff.diff_match_patch.diff_main",
            side_effect=AssertionError("Unbounded diff calculation"),
        ):
            response = self.client.get(reverse("changes"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, target)
        self.assertContains(response, "View full change", count=20)

        detail_url = reverse("change-detail", kwargs={"pk": changes[0].pk})
        self.assertContains(response, detail_url)
        detail_response = self.client.get(detail_url)
        self.assertContains(detail_response, target)

    def assert_rss_response(self, response) -> None:
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/rss+xml; charset=utf-8")
        self.assertContains(response, "<rss")

    def add_filtered_rss_changes(self) -> None:
        Change.objects.all().delete()
        self.change_unit("Initial RSS target\n", user=self.user)
        Change.objects.all().delete()
        self.change_unit("Current user RSS target\n", user=self.user)
        self.change_unit("Another user RSS target\n", user=self.anotheruser)

    def add_same_unit_rss_changes(self) -> None:
        Change.objects.all().delete()
        self.change_unit("Initial RSS target\n", user=self.user)
        Change.objects.all().delete()
        self.change_unit("First RSS target\n", user=self.user)
        self.change_unit("Second RSS target\n", user=self.user)

    def assert_per_change_rss_guids(self, url: str) -> None:
        self.add_same_unit_rss_changes()
        response = self.client.get(url)
        self.assert_rss_response(response)
        items = parse_xml(response.content).findall("./channel/item")
        self.assertGreaterEqual(len(items), 2)
        links = [item.findtext("link") for item in items[:2]]
        guids = [item.find("guid") for item in items[:2]]
        self.assertEqual(len(set(links)), 1)
        self.assertEqual(len({guid.text for guid in guids if guid is not None}), 2)
        for guid in guids:
            self.assertIsNotNone(guid)
            self.assertEqual(guid.attrib["isPermaLink"], "false")
            self.assertIn("/changes/render/", guid.text)

    def test_basic(self) -> None:
        response = self.client.get(reverse("changes"))
        self.assertContains(response, "Resource update")

    def test_basic_rss(self) -> None:
        response = self.client.get(reverse("changes-rss"))
        self.assert_rss_response(response)
        self.assertContains(response, "Resource update")

    def test_changes_rss_guids_identify_changes(self) -> None:
        self.assert_per_change_rss_guids(reverse("changes-rss"))

    def test_export_rss_guids_identify_changes(self) -> None:
        self.assert_per_change_rss_guids(reverse("rss"))

    def test_language_rss_hides_private_project_changes(self) -> None:
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        Change.objects.all().delete()
        hidden_change = Change.objects.create(
            action=ActionEvents.LOCK,
            project=self.project,
            component=self.component,
            translation=self.translation,
            language=self.translation.language,
            user=self.anotheruser,
        )
        self.client.logout()

        response = self.client.get(
            reverse("rss-language", kwargs={"lang": self.translation.language.code})
        )

        self.assert_rss_response(response)
        self.assertNotContains(response, f"/changes/render/{hidden_change.pk}/")

    def test_language_rss_hides_restricted_component_changes(self) -> None:
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        Change.objects.all().delete()
        hidden_change = Change.objects.create(
            action=ActionEvents.LOCK,
            project=self.project,
            component=self.component,
            translation=self.translation,
            language=self.translation.language,
            user=self.anotheruser,
        )
        self.client.logout()

        response = self.client.get(
            reverse("rss-language", kwargs={"lang": self.translation.language.code})
        )

        self.assert_rss_response(response)
        self.assertNotContains(response, f"/changes/render/{hidden_change.pk}/")

    def test_project_rss_hides_restricted_component_changes(self) -> None:
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.can_access_project(self.project))
        self.assertFalse(self.user.can_access_component(self.component))
        Change.objects.all().delete()
        visible_change = Change.objects.create(
            action=ActionEvents.CREATE_PROJECT,
            project=self.project,
            user=self.user,
        )
        hidden_change = Change.objects.create(
            action=ActionEvents.LOCK,
            project=self.project,
            component=self.component,
            translation=self.translation,
            language=self.translation.language,
            user=self.anotheruser,
        )

        response = self.client.get(
            reverse("rss", kwargs={"path": self.project.get_url_path()})
        )

        self.assert_rss_response(response)
        self.assertContains(response, f"/changes/render/{visible_change.pk}/")
        self.assertNotContains(response, f"/changes/render/{hidden_change.pk}/")

    def test_basic_csv_denied(self) -> None:
        response = self.client.get(reverse("changes-csv"))
        self.assertEqual(response.status_code, 403)

    def test_basic_csv(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("changes-csv"))
        self.assertContains(response, "timestamp,")

    def render_history(self, change: Change) -> str:
        rendered = render_to_string(
            "snippets/last-changes-content.html",
            format_last_changes_content([change], self.user),
        )
        return html.fromstring(rendered).text_content()

    def test_history_shows_state_change(self) -> None:
        unit = self.get_unit()
        unit.translate(self.user, "Nazdar svete!\n", STATE_FUZZY)
        unit.translate(self.user, "Nazdar svete!\n", STATE_TRANSLATED)
        change = Change.objects.filter(unit=unit).order_by("-timestamp", "-pk")[0]
        self.assertEqual(change.old, change.target)
        rendered = self.render_history(change)
        self.assertIn("State: Needs editing → Translated", rendered)

    def test_history_without_state_change(self) -> None:
        unit = self.get_unit()
        unit.translate(self.user, "Nazdar svete!\n", STATE_TRANSLATED)
        unit.translate(self.user, "Ahoj svete!\n", STATE_TRANSLATED)
        change = Change.objects.filter(unit=unit).order_by("-timestamp", "-pk")[0]
        rendered = self.render_history(change)
        self.assertIn("State: Translated", rendered)
        self.assertNotIn("→", rendered)

    def test_large_history_distance(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        Change.objects.all().delete()
        change = Change.objects.create(
            unit=self.get_unit("Hello, world!\n"),
            user=self.user,
            action=ActionEvents.CHANGE,
            old="a" * 100_000,
            target="b" * 100_000,
        )
        with patch(
            "weblate.trans.models.change.DamerauLevenshtein.distance",
            side_effect=AssertionError("Unbounded exact distance calculation"),
        ):
            response = self.client.get(
                reverse("changes-csv", kwargs={"path": self.project.get_url_path()})
            )
            self.assertEqual(response.status_code, 200)
            rows = list(csv.DictReader(StringIO(response.content.decode())))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["edit_distance"], "100000")
            change.refresh_from_db()
            rendered = render_to_string(
                "snippets/last-changes-content.html",
                format_last_changes_content([change], self.user),
            )
            self.assertIn(
                "Content is too long to show in the change list.",
                html.fromstring(rendered).text_content(),
            )
            detail = self.client.get(reverse("change-detail", kwargs={"pk": change.pk}))
            self.assertContains(detail, "100000 characters edited")

    def test_csv_escapes_formula_cells(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.anotheruser.username = "@csv-user"
        self.anotheruser.save(update_fields=["username"])
        Change.objects.all().delete()
        targets = (
            '=HYPERLINK("https://example.com", "click")',
            "+1+1",
            "-1+1",
            "@SUM(1+1)*cmd|' /C calc'!A0",
            " =1+1",
            "\ufeff=1+1",
            '\u034f=HYPERLINK("https://example.com", "click")',
            "\u200b=1+1",
            "\u2800=1+1",
            "\u200b\u034f +1+1",
            "\v=1+1",
            "\uff1d1+1",
            "\u200bordinary target",
            "ordinary target",
            "",
        )
        for target in targets:
            Change.objects.create(
                action=ActionEvents.CHANGE,
                project=self.project,
                user=self.anotheruser,
                target=target,
            )

        response = self.client.get(
            reverse("changes-csv", kwargs={"path": self.project.get_url_path()})
        )
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(StringIO(response.content.decode())))
        self.assertEqual(len(rows), len(targets))
        self.assertEqual(
            {row["target"] for row in rows},
            {
                '\'=HYPERLINK("https://example.com", "click")\'',
                "'+1+1'",
                "'-1+1'",
                "'@SUM(1+1)*cmd\\|' /C calc'!A0'",
                "' =1+1'",
                "'\ufeff=1+1'",
                '\'\u034f=HYPERLINK("https://example.com", "click")\'',
                "'\u200b=1+1'",
                "'\u2800=1+1'",
                "'\u200b\u034f +1+1'",
                "'\v=1+1'",
                "'\uff1d1+1'",
                "\u200bordinary target",
                "ordinary target",
                "",
            },
        )
        self.assertTrue(all(row["user"] == "'@csv-user'" for row in rows))
        self.assertEqual(
            set(Change.objects.values_list("target", flat=True)), set(targets)
        )

    def test_csv_escapes_historical_translation(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        Change.objects.all().delete()
        self.change_unit("=1+1")
        self.change_unit("\ufeff=1+1")
        self.change_unit("corrected translation")

        response = self.client.get(
            reverse("changes-csv", kwargs={"path": self.project.get_url_path()})
        )
        rows = list(csv.DictReader(StringIO(response.content.decode())))
        self.assertIn("'=1+1\n'", {row["target"] for row in rows})
        self.assertIn("'\ufeff=1+1\n'", {row["target"] for row in rows})
        self.assertIn("corrected translation\n", {row["target"] for row in rows})

    def test_filter(self) -> None:
        response = self.client.get(reverse("changes", kwargs={"path": ["test"]}))
        self.assertContains(response, "Resource update")
        response = self.client.get(
            reverse("changes", kwargs={"path": ["test", "test"]})
        )
        self.assertContains(response, "Resource update")
        response = self.client.get(
            reverse("changes", kwargs={"path": ["test", "test", "cs"]})
        )
        self.assertContains(response, "Resource update")
        response = self.client.get(
            reverse("changes", kwargs={"path": ["-", "-", "cs"]})
        )
        self.assertContains(response, "Resource update")
        response = self.client.get(
            reverse("changes", kwargs={"path": ["testx", "test", "cs"]})
        )
        self.assertEqual(response.status_code, 404)

    def test_show_change_hides_private_change(self) -> None:
        private_project = self.create_project(
            name="Private changes",
            slug="private-changes",
            access_control=Project.ACCESS_PRIVATE,
        )
        private_component = self.create_po(
            project=private_project, name="private-changes"
        )
        hidden_change = Change.objects.create(
            action=ActionEvents.LOCK,
            project=private_project,
            component=private_component,
            user=self.anotheruser,
        )

        response = self.client.get(
            reverse("show_change", kwargs={"pk": hidden_change.pk})
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("change-detail", kwargs={"pk": hidden_change.pk})
            ).status_code,
            404,
        )

        response = self.client.get(reverse("show_change", kwargs={"pk": 999999}))
        self.assertEqual(response.status_code, 404)

    def test_show_change_ignores_private_other_changes(self) -> None:
        visible_change = Change.objects.create(
            action=ActionEvents.CREATE_PROJECT,
            project=self.project,
            user=self.user,
        )
        private_project = self.create_project(
            name="Private other changes",
            slug="private-other-changes",
            access_control=Project.ACCESS_PRIVATE,
        )
        private_component = self.create_po(
            project=private_project, name="private-other-changes"
        )
        hidden_change = Change.objects.create(
            action=ActionEvents.LOCK,
            project=private_project,
            component=private_component,
            user=self.anotheruser,
        )

        response = self.client.get(
            reverse("show_change", kwargs={"pk": visible_change.pk}),
            {"other": hidden_change.pk},
        )
        self.assertEqual(response.status_code, 200)

    def test_show_change_ignores_invalid_other_values(self) -> None:
        visible_change = Change.objects.create(
            action=ActionEvents.CREATE_PROJECT,
            project=self.project,
            user=self.user,
        )

        response = self.client.get(
            reverse("show_change", kwargs={"pk": visible_change.pk}),
            {"other": ["invalid", str(visible_change.pk)]},
        )
        self.assertEqual(response.status_code, 200)

    def test_string(self) -> None:
        response = self.client.get(
            reverse("changes", kwargs={"path": Unit.objects.all()[0].get_url_path()})
        )
        self.assertContains(response, "Source string added")
        self.assertContains(response, "Changes of string in")

    def test_user(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        response = self.client.get(reverse("changes"), {"user": self.user.username})
        self.assertContains(response, f'title="{self.user.full_name}"')
        # Filtering by another user should not show the change made by
        # the current test user.
        response = self.client.get(
            reverse("changes"), {"user": self.anotheruser.username}
        )
        self.assertNotContains(response, f'title="{self.user.full_name}"')

    def test_user_rss(self) -> None:
        self.add_filtered_rss_changes()
        response = self.client.get(reverse("changes-rss"), {"user": self.user.username})
        self.assert_rss_response(response)
        self.assertContains(response, "testuser")
        self.assertNotContains(response, "Jane Doe")

    def test_exclude_user(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")
        response = self.client.get(reverse("changes"))
        self.assertContains(response, f'title="{self.user.full_name}"')
        # Filtering by current user should not show the change made by
        # the current test user.
        response = self.client.get(
            reverse("changes"), {"exclude_user": self.user.username}
        )
        self.assertNotContains(response, f'title="{self.user.full_name}"')
        # Filtering by another user should show the change made by
        # the current test user.
        response = self.client.get(
            reverse("changes"), {"exclude_user": self.anotheruser.username}
        )
        self.assertContains(response, f'title="{self.user.full_name}"')

    def test_exclude_user_rss(self) -> None:
        self.add_filtered_rss_changes()
        response = self.client.get(
            reverse("changes-rss"), {"exclude_user": self.user.username}
        )
        self.assert_rss_response(response)
        self.assertNotContains(response, "Weblate Test")
        self.assertContains(response, "Jane Doe")

    def test_action_rss(self) -> None:
        Change.objects.all().delete()
        self.change_unit("Initial RSS target\n", user=self.user)
        Change.objects.all().delete()
        self.change_unit("Current user RSS target\n", user=self.user)
        response = self.client.get(
            reverse("changes-rss"), {"action": ActionEvents.CHANGE}
        )
        self.assert_rss_response(response)
        self.assertContains(response, "Translation changed")
        response = self.client.get(
            reverse("changes-rss"), {"action": ActionEvents.UPDATE}
        )
        self.assert_rss_response(response)
        self.assertNotContains(response, "Translation changed")

    def test_daterange(self) -> None:
        end = timezone.now()
        start = end - timedelta(days=1)
        period = f"{start.strftime('%m/%d/%Y')} - {end.strftime('%m/%d/%Y')}"
        response = self.client.get(reverse("changes"), {"period": period})
        self.assertContains(response, "Resource update")

    def test_daterange_rss(self) -> None:
        Change.objects.all().delete()
        self.change_unit("Initial RSS target\n", user=self.user)
        Change.objects.all().delete()
        self.change_unit("Current user RSS target\n", user=self.user)
        end = timezone.now()
        start = end - timedelta(days=1)
        period = f"{start.strftime('%m/%d/%Y')} - {end.strftime('%m/%d/%Y')}"
        response = self.client.get(reverse("changes-rss"), {"period": period})
        self.assert_rss_response(response)
        self.assertContains(response, "Translation changed")
        response = self.client.get(
            reverse("changes-rss"), {"period": "01/01/2020 - 01/02/2020"}
        )
        self.assert_rss_response(response)
        self.assertNotContains(response, "Translation changed")

    def test_scoped_rss(self) -> None:
        Change.objects.all().delete()
        self.change_unit("Initial RSS target\n", user=self.user)
        Change.objects.all().delete()
        unit = self.change_unit("Scoped RSS target\n", user=self.user)
        paths = (
            self.project.get_url_path(),
            self.component.get_url_path(),
            self.translation.get_url_path(),
            ["-", "-", self.translation.language.code],
            [self.project.slug, "-", self.translation.language.code],
            unit.get_url_path(),
        )
        for feed_name in ("changes-rss", "rss"):
            for path in paths:
                with self.subTest(feed_name=feed_name, path=path):
                    response = self.client.get(
                        reverse(feed_name, kwargs={"path": path})
                    )
                    self.assert_rss_response(response)
                    self.assertContains(response, "Translation changed")

    def test_pagination(self) -> None:
        self.component.change_set.create(
            user=self.user, action=ActionEvents.NEW_UNIT_UPLOAD
        )
        for _index in range(20):
            self.component.change_set.create(user=self.user, action=ActionEvents.LOCK)

        end = timezone.now()
        start = end - timedelta(days=1)
        period = f"{start.strftime('%m/%d/%Y')} - {end.strftime('%m/%d/%Y')}"
        response = self.client.get(reverse("changes"), {"period": period})
        document = html.fromstring(response.content)
        next_url = document.xpath('//a[@rel="next"]/@href')[0]
        params = QueryDict(next_url.removeprefix("?"))
        self.assertEqual(params["period"], period)
        self.assertIn("before", params)
        self.assertIn("id", params)
        self.assertNotIn("cursor", params)
        self.assertNotIn("page", params)
        response = self.client.get(f"{reverse('changes')}{next_url}")
        self.assertContains(response, "String added in the upload")

    def create_cursor_changes(self, count: int = 45) -> list[Change]:
        Change.objects.all().delete()
        changes = [
            self.component.change_set.create(user=self.user, action=ActionEvents.LOCK)
            for _ in range(count)
        ]
        # Exercise the ID tie breaker across multiple full pages.
        timestamp = timezone.now()
        Change.objects.all().update(timestamp=timestamp)
        return list(reversed(changes))

    def get_cursor_page(
        self, cursor: dict[str, str | int] | None = None, **params: str | int
    ) -> _MonkeyPatchedWSGIResponse:
        if cursor:
            params.update(cursor)
        return self.client.get(reverse("changes"), params)

    def test_cursor_round_trip(self) -> None:
        changes = self.create_cursor_changes()
        first = self.get_cursor_page()
        self.assertEqual(list(first.context["object_list"]), changes[:20])
        self.assertIsNone(first.context["newer_cursor"])
        first_document = html.fromstring(first.content)
        self.assertEqual(
            len(
                first_document.xpath(
                    '//nav[starts-with(@aria-label, "History navigation")]//li[1]/span[@aria-disabled="true"]'
                )
            ),
            2,
        )
        second = self.get_cursor_page(first.context["older_cursor"])
        second_document = html.fromstring(second.content)
        self.assertEqual(
            len(
                second_document.xpath(
                    '//nav[starts-with(@aria-label, "History navigation")]//li[1]/a'
                )
            ),
            2,
        )
        self.assertEqual(list(second.context["object_list"]), changes[20:40])
        last = self.get_cursor_page(second.context["older_cursor"])
        self.assertEqual(list(last.context["object_list"]), changes[40:])
        self.assertIsNone(last.context["older_cursor"])
        previous = self.get_cursor_page(last.context["newer_cursor"])
        self.assertEqual(list(previous.context["object_list"]), changes[20:40])
        previous = self.get_cursor_page(previous.context["newer_cursor"])
        self.assertEqual(list(previous.context["object_list"]), changes[:20])

    def test_cursor_page_sizes(self) -> None:
        for count in (0, 1, 20, 21):
            with self.subTest(count=count):
                changes = self.create_cursor_changes(count)
                response = self.get_cursor_page()
                self.assertEqual(list(response.context["object_list"]), changes[:20])
                self.assertEqual(bool(response.context["older_cursor"]), count > 20)
                self.assertIsNone(response.context["newer_cursor"])
                document = html.fromstring(response.content)
                navigation = document.xpath(
                    '//nav[starts-with(@aria-label, "History navigation")]'
                )
                self.assertEqual(len(navigation), 2 if count > 20 else 0)
                self.assertEqual(
                    len(document.xpath('//form[@id="change-date-form"]')), 1
                )

    def test_cursor_survives_history_changes(self) -> None:
        changes = self.create_cursor_changes()
        response = self.get_cursor_page()
        changes[19].delete()
        self.component.change_set.create(user=self.user, action=ActionEvents.LOCK)
        response = self.get_cursor_page(response.context["older_cursor"])
        self.assertEqual(list(response.context["object_list"]), changes[20:40])

    def test_cursor_queries_are_bounded(self) -> None:
        self.create_cursor_changes()
        first = self.get_cursor_page()
        for cursor in (None, first.context["older_cursor"]):
            with (
                self.subTest(cursor=cursor),
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.get_cursor_page(cursor)
                self.assertEqual(response.status_code, 200)
            history_queries = [
                q["sql"] for q in queries if 'FROM "trans_change"' in q["sql"]
            ]
            self.assertTrue(history_queries)
            for sql in history_queries:
                self.assertNotIn("COUNT(", sql)
                self.assertNotIn("OFFSET", sql)
                self.assertTrue(
                    "LIMIT" in sql or '"trans_change"."id" IN (' in sql, sql
                )

    def test_project_language_initial_history_queries(self) -> None:
        language = self.translation.language
        path = ProjectLanguage(self.project, language).get_url_path()
        url = reverse("changes", kwargs={"path": path})
        visible = self.project.change_set.create(
            language=language, user=self.user, action=ActionEvents.LOCK
        )
        team_change = self.project.change_set.create(
            language=language,
            user=self.user,
            action=ActionEvents.ADD_USER,
            details={"username": self.user.username, "group": "Private team"},
        )
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(visible, response.context["object_list"])
        self.assertNotIn(team_change, response.context["object_list"])
        self.assertIsNone(response.context["newer_cursor"])
        history_queries = [
            query["sql"] for query in queries if 'FROM "trans_change"' in query["sql"]
        ]
        self.assertEqual(len(history_queries), 2)
        team_actions = ", ".join(
            str(int(action))
            for action in (
                ActionEvents.ADD_USER,
                ActionEvents.REMOVE_USER,
                ActionEvents.INVITE_USER,
                ActionEvents.USER_ACCESS_CHANGE,
            )
        )
        for sql in history_queries:
            self.assertEqual(
                sql.count(f'"trans_change"."action" IN ({team_actions})'), 1, sql
            )

        self.project.add_user(self.user, "Administration")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(team_change, response.context["object_list"])

    def test_readable_cursor_parameters(self) -> None:
        changes = self.create_cursor_changes()
        boundary = changes[20]
        boundary.refresh_from_db()
        timestamp = boundary.timestamp.astimezone(
            timezone.get_fixed_timezone(120)
        ).isoformat()
        response = self.get_cursor_page(before=timestamp, id=boundary.pk)
        self.assertEqual(list(response.context["object_list"]), changes[21:41])
        response = self.get_cursor_page(after=timestamp, id=boundary.pk)
        self.assertEqual(list(response.context["object_list"]), changes[:20])
        params = response.context["older_cursor"]
        self.assertTrue(params["before"].endswith("Z"))
        self.assertEqual(params["id"], changes[19].pk)

    def test_cursor_invalid(self) -> None:
        timestamp = timezone.now().isoformat()
        values: tuple[dict[str, str | int], ...] = (
            {"before": timestamp},
            {"id": 1},
            {"before": timestamp, "after": timestamp, "id": 1},
            {"before": timestamp, "id": -1},
            {"before": timestamp, "id": 2**63},
            {"before": timestamp, "id": "invalid"},
            {"before": "invalid", "id": 1},
            {"before": "", "id": 1},
            {"after": "2026-09-17T00:00:00", "id": 1},
            {"before": "0001-01-01T00:00:00+01:00", "id": 1},
            {"after": "9999-12-31T23:59:59-01:00", "id": 1},
        )
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(
                    self.client.get(reverse("changes"), value).status_code, 404
                )
        for query in (
            "before=2026-09-17T00:00:00Z&id=1&id=2",
            "before=2026-09-17T00:00:00Z&before=2026-09-16T00:00:00Z&id=1",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    self.client.get(f"{reverse('changes')}?{query}").status_code, 404
                )

    def test_date_jump(self) -> None:
        changes = self.create_cursor_changes(2)
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        Change.objects.filter(pk=changes[1].pk).update(
            timestamp=timezone.now() - timedelta(days=1)
        )
        response = self.get_cursor_page(
            date=yesterday.isoformat(), before="ignored", id="ignored"
        )
        self.assertEqual(list(response.context["object_list"]), [changes[1]])
        self.assertIsNone(response.context["older_cursor"])
        response = self.get_cursor_page(response.context["newer_cursor"])
        self.assertEqual(list(response.context["object_list"]), [changes[0]])
        response = self.get_cursor_page(date="2000-01-01")
        self.assertEqual(list(response.context["object_list"]), [])
        self.assertIsNotNone(response.context["newer_cursor"])
        response = self.get_cursor_page(response.context["newer_cursor"])
        self.assertEqual(list(response.context["object_list"]), changes)

    def test_date_jump_timezone_and_range(self) -> None:
        changes = self.create_cursor_changes(3)
        # Midnight after a DST transition in Prague is 22:00 UTC.
        boundary = datetime(2026, 3, 29, 22, tzinfo=UTC)
        for change, delta in zip(
            changes,
            (timedelta(), timedelta(microseconds=-1), timedelta(days=-2)),
            strict=True,
        ):
            Change.objects.filter(pk=change.pk).update(timestamp=boundary + delta)
        with timezone.override("Europe/Prague"):
            response = self.get_cursor_page(date="2026-03-29")
            self.assertEqual(list(response.context["object_list"]), changes[1:])
            response = self.get_cursor_page(
                date="2026-03-29", period="03/29/2026 - 03/30/2026"
            )
            self.assertEqual(list(response.context["object_list"]), changes[1:2])
            newer = self.get_cursor_page(
                response.context["newer_cursor"], period="03/29/2026 - 03/30/2026"
            )
            self.assertEqual(list(newer.context["object_list"]), changes[:1])

    def test_cursor_scope_and_permissions(self) -> None:
        changes = self.create_cursor_changes()
        private_project = self.create_project(
            name="Cursor private",
            slug="cursor-private",
            access_control=Project.ACCESS_PRIVATE,
        )
        hidden = Change.objects.create(
            user=self.user, project=private_project, action=ActionEvents.LOCK
        )
        cursor = ChangesView.cursor_params(hidden.timestamp, hidden.pk, "older")
        response = self.get_cursor_page(cursor)
        self.assertEqual(list(response.context["object_list"]), changes[:20])
        scoped_url = reverse("changes", kwargs={"path": self.component.get_url_path()})
        response = self.client.get(scoped_url, response.context["older_cursor"])
        self.assertEqual(list(response.context["object_list"]), changes[20:40])
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        response = self.get_cursor_page(cursor)
        self.assertEqual(list(response.context["object_list"]), [])
        self.assertIsNone(response.context["older_cursor"])
        self.assertIsNone(response.context["newer_cursor"])

    def test_exports_ignore_navigation(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        self.create_cursor_changes()
        for name in ("changes-rss", "changes-csv"):
            with self.subTest(name=name):
                url = reverse(name)
                expected = self.client.get(url, {"action": ActionEvents.LOCK})
                response = self.client.get(
                    url,
                    {
                        "action": str(ActionEvents.LOCK),
                        "before": "invalid",
                        "id": "invalid",
                        "date": "2000-01-01",
                    },
                )
                if name == "changes-csv":
                    self.assertEqual(response.content, expected.content)
                else:
                    self.assertEqual(
                        len(parse_xml(response.content).findall("channel/item")), 10
                    )
                    self.assertEqual(
                        [
                            item.findtext("guid")
                            for item in parse_xml(response.content).findall(
                                "channel/item"
                            )
                        ],
                        [
                            item.findtext("guid")
                            for item in parse_xml(expected.content).findall(
                                "channel/item"
                            )
                        ],
                    )

    def test_date_jump_invalid(self) -> None:
        for date in ("invalid", "9999-12-31"):
            with self.subTest(date=date):
                response = self.get_cursor_page(date=date)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["date_form"].errors)
                self.assertEqual(list(response.context["object_list"]), [])

    def test_date_jump_rejects_future(self) -> None:
        today = timezone.localdate()
        response = self.get_cursor_page(date=(today + timedelta(days=1)).isoformat())
        self.assertFormError(
            response.context["date_form"], "date", "The date cannot be in the future."
        )
        self.assertEqual(list(response.context["object_list"]), [])
        document = html.fromstring(response.content)
        self.assertEqual(
            document.xpath('//input[@name="date"]/@max'), [today.isoformat()]
        )
        response = self.get_cursor_page(date=today.isoformat())
        self.assertFalse(response.context["date_form"].errors)

    def test_date_jump_future_limit_uses_current_timezone(self) -> None:
        now = datetime(2026, 9, 17, 23, tzinfo=UTC)
        with (
            timezone.override("Europe/Prague"),
            patch("django.utils.timezone.now", return_value=now),
        ):
            form = ChangesDateForm(data={"date": "2026-09-18"})
            self.assertTrue(form.is_valid())
            self.assertEqual(form.fields["date"].widget.attrs["max"], "2026-09-18")
            self.assertFalse(ChangesDateForm(data={"date": "2026-09-19"}).is_valid())

    def test_legacy_pagination_redirect(self) -> None:
        response = self.get_cursor_page(page="last", limit=50, action=ActionEvents.LOCK)
        self.assertRedirects(
            response, f"{reverse('changes')}?action={ActionEvents.LOCK}"
        )

    def test_navigation_not_in_export_links(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        self.create_cursor_changes()
        first = self.get_cursor_page()
        response = self.get_cursor_page(
            first.context["older_cursor"], action=ActionEvents.LOCK
        )
        for name in ("changes-rss", "changes-csv"):
            self.assertContains(response, f"{reverse(name)}?action={ActionEvents.LOCK}")
        response = self.get_cursor_page(date="2000-01-01", action=ActionEvents.LOCK)
        for name in ("changes-rss", "changes-csv"):
            self.assertContains(response, f"{reverse(name)}?action={ActionEvents.LOCK}")

    def test_rss_link_keeps_query_string(self) -> None:
        response = self.client.get(reverse("changes"), {"user": self.user.username})
        query_string = urlencode({"user": self.user.username})
        self.assertContains(response, f"{reverse('changes-rss')}?{query_string}")

    def test_last_changes_display(self) -> None:
        unit_to_delete = self.get_unit("Orangutan has %d banana")
        unit_to_delete.context = "Orangutan unit context"
        unit_to_delete.save()
        self.translation.delete_unit(None, unit_to_delete)
        response = self.client.get(reverse("changes"))
        self.assertContains(
            response, "String removed", count=2
        )  # one is from search options, second from history-data
        # check the string context is also displayed
        self.assertContains(response, "Orangutan unit context")
