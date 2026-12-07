# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Testing of template tags."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.template import Context, Engine, engines
from django.template.loader import render_to_string
from django.template.loader_tags import BlockNode
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from lxml.html import fromstring

from weblate.auth.models import Group, User
from weblate.checks.flags import Flags
from weblate.fonts.models import Font, FontGroup
from weblate.lang.models import Language
from weblate.trans.formatting import format_translation, unit_state_icon
from weblate.trans.models import Category, Component, Project, Translation, Unit
from weblate.trans.templatetags.translations import (
    PRIORITY_ICONS,
    get_location_links,
    indicate_alerts,
    naturaltime,
    register,
    same_naturaltime,
    translation_progress_render,
)
from weblate.trans.templatetags.upload_methods import get_upload_method_help
from weblate.trans.tests.factories import make_language, make_unit
from weblate.trans.tests.test_views import FixtureComponentTestCase
from weblate.utils.files import FileUploadMethod
from weblate.utils.formatting import render_documentation_icon
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.templatetags.icons import icon
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from weblate.utils.search import SearchHighlightField


class ExtractedHelperRegistrationTest(SimpleTestCase):
    def test_helpers_remain_registered(self) -> None:
        self.assertLessEqual(
            {
                "format_language_string",
                "format_source_string",
                "format_unit_source",
                "format_unit_target",
                "get_glossary_badge",
                "unit_state_class",
                "unit_state_icon",
                "unit_state_title",
            },
            register.tags.keys(),
        )
        self.assertLessEqual(
            {"format_json", "number_format"},
            register.filters.keys(),
        )


class SuggestionDisplayChecksTest(SimpleTestCase):
    def test_deadline_shared_across_includes(self) -> None:
        deadlines: list[float] = []

        def display_checks(deadline: float) -> str:
            deadlines.append(deadline)
            return "checked"

        engine = Engine(
            libraries={"translations": "weblate.trans.templatetags.translations"},
            loaders=[
                (
                    "django.template.loaders.locmem.Loader",
                    {
                        "outer": (
                            "{% for suggestion in suggestions %}"
                            "{% include 'inner' %}{% endfor %}"
                        ),
                        "inner": (
                            "{% load translations %}"
                            "{% suggestion_display_checks suggestion as result %}"
                            "{{ result }}"
                        ),
                    },
                )
            ],
        )
        suggestion = SimpleNamespace(get_display_checks=display_checks)

        result = engine.get_template("outer").render(
            Context({"suggestions": [suggestion, suggestion]})
        )

        self.assertEqual(result, "checkedchecked")
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])


class NaturalTimeTest(SimpleTestCase):
    """Testing of natural time conversion."""

    def test_natural(self) -> None:
        result = naturaltime(timezone.now())
        self.assertIn('title="', result)
        self.assertIn('data-datetime="', result)
        self.assertIn('class="naturaltime"', result)

    def test_same_naturaltime_just_now(self) -> None:
        timestamp = timezone.now().replace(microsecond=0)
        with patch(
            "weblate.trans.templatetags.translations.timezone.now",
            return_value=timestamp,
        ):
            self.assertTrue(
                same_naturaltime(timestamp, timestamp - timedelta(seconds=1))
            )
            self.assertFalse(
                same_naturaltime(timestamp, timestamp - timedelta(seconds=2))
            )

    def test_same_naturaltime_minute(self) -> None:
        timestamp = timezone.now().replace(microsecond=0)
        with patch(
            "weblate.trans.templatetags.translations.timezone.now",
            return_value=timestamp,
        ):
            self.assertTrue(
                same_naturaltime(
                    timestamp - timedelta(seconds=65),
                    timestamp - timedelta(seconds=70),
                )
            )
            self.assertFalse(
                same_naturaltime(
                    timestamp - timedelta(seconds=65),
                    timestamp - timedelta(seconds=125),
                )
            )


class DocumentationIconTest(SimpleTestCase):
    def test_link_is_keyboard_focusable(self) -> None:
        rendered = render_documentation_icon("https://docs.example.com/")

        self.assertIn('href="https://docs.example.com/"', rendered)
        self.assertNotIn("tabindex", rendered)


class IndicateAlertsPriorityTest(SimpleTestCase):
    def test_priority_icons(self) -> None:
        project = Project(slug="p", name="p")
        context = Context({"user": AnonymousUser()})

        cases = [
            (priority, svg, css, f'title="{title}"')
            for priority, (svg, css, title) in PRIORITY_ICONS.items()
        ]

        def fake_icon(path: str) -> str:
            return format_html('<svg data-icon="{}"></svg>', path)

        with patch(
            "weblate.trans.templatetags.translations.icon", side_effect=fake_icon
        ):
            for priority, svg, css_class, title in cases:
                component = Component(
                    project=project,
                    slug="c",
                    name="c",
                    priority=priority,
                    source_language=Language(),
                )
                component.__dict__["all_problem_alerts"] = []
                html = str(indicate_alerts(context, component))
                self.assertIn(f'data-icon="priorities/{svg}.svg"', html)
                self.assertIn(f'class="state-icon {css_class}"', html)
                self.assertIn(title, html)

            # Default priority (100) should show no priority icon
            default_component = Component(
                project=project,
                slug="c",
                name="c",
                priority=100,
                source_language=Language(),
            )
            default_component.__dict__["all_problem_alerts"] = []
            html = str(indicate_alerts(context, default_component))
            self.assertNotIn('data-icon="priorities/', html)

    def test_priority_icon_skipped_for_translation(self) -> None:
        project = Project(slug="p", name="p")
        context = Context({"user": AnonymousUser()})
        component = Component(
            project=project,
            slug="c",
            name="c",
            priority=60,
            source_language=Language(),
        )
        component.__dict__["all_problem_alerts"] = []
        translation = Translation(component=component, language=Language())

        def fake_icon(path: str) -> str:
            return format_html('<svg data-icon="{}"></svg>', path)

        with patch(
            "weblate.trans.templatetags.translations.icon", side_effect=fake_icon
        ):
            html = str(indicate_alerts(context, translation))

        self.assertNotIn('data-icon="priorities/', html)


class IndicateAlertsRestrictedTest(SimpleTestCase):
    def test_restricted_component_icon(self) -> None:
        context = Context({"user": AnonymousUser()})
        component = Component(
            project=Project(slug="p", name="p"),
            slug="c",
            name="c",
            restricted=True,
            source_language=Language(pk=1),
        )
        component.__dict__["all_problem_alerts"] = []

        def fake_icon(path: str) -> str:
            return format_html('<svg data-icon="{}"></svg>', path)

        with patch(
            "weblate.trans.templatetags.translations.icon", side_effect=fake_icon
        ):
            html = str(indicate_alerts(context, component))

        self.assertIn('data-icon="state/shield.svg"', html)
        self.assertIn('title="Restricted component"', html)

    def test_restricted_component_icon_skipped_for_translation(self) -> None:
        context = Context({"user": AnonymousUser()})
        component = Component(
            project=Project(slug="p", name="p"),
            slug="c",
            name="c",
            restricted=True,
            source_language=Language(pk=1),
        )
        component.__dict__["all_problem_alerts"] = []
        translation = Translation(component=component, language=Language(pk=2))

        def fake_icon(path: str) -> str:
            return format_html('<svg data-icon="{}"></svg>', path)

        with patch(
            "weblate.trans.templatetags.translations.icon", side_effect=fake_icon
        ):
            html = str(indicate_alerts(context, translation))

        self.assertNotIn('data-icon="state/shield.svg"', html)
        self.assertNotIn('title="Restricted component"', html)


class UnitStateIconTest(SimpleTestCase):
    def test_icon_for_each_state(self) -> None:
        for state, name, label in (
            (STATE_FUZZY, "state/pencil.svg", "Needs editing"),
            (
                STATE_NEEDS_REWRITING,
                "state/pencil.svg",
                "Needs editing (Needs rewriting)",
            ),
            (
                STATE_NEEDS_CHECKING,
                "state/pencil.svg",
                "Needs editing (Needs checking)",
            ),
            (STATE_TRANSLATED, "state/check.svg", "Translated"),
            (STATE_APPROVED, "state/check-all.svg", "Approved"),
            (STATE_READONLY, "state/lock.svg", "Read-only"),
        ):
            with self.subTest(state=state):
                html = unit_state_icon(make_unit(source="Hello", state=state))
                self.assertIn(icon(name), html)
                self.assertIn(f'aria-label="{label}"', html)
                self.assertIn(f'title="{label}"', html)
                self.assertIn('role="img"', html)

    def test_no_icon_for_untranslated(self) -> None:
        self.assertEqual(
            unit_state_icon(make_unit(source="Hello", state=STATE_EMPTY)), ""
        )


class LocationLinksTest(TestCase):
    def setUp(self) -> None:
        self.unit = Unit(
            translation=Translation(
                component=Component(
                    project=Project(slug="p", name="p"),
                    source_language=Language(),
                    slug="c",
                    name="c",
                    pk=-1,
                ),
                language=Language(),
            ),
            pk=-1,
        )
        self.unit.source_unit = self.unit
        self.user = User.objects.create(username="location-test")

    def test_empty(self) -> None:
        self.assertEqual(get_location_links(self.user, self.unit), "")

    def test_numeric(self) -> None:
        self.unit.location = "123"
        self.assertEqual(get_location_links(self.user, self.unit), "string ID 123")

    def test_filename(self) -> None:
        self.unit.location = "f&oo.bar:123"
        self.assertEqual(get_location_links(self.user, self.unit), "f&amp;oo.bar:123")

    def test_filenames(self) -> None:
        self.unit.location = "foo.bar:123,bar.foo:321"
        self.assertEqual(
            get_location_links(self.user, self.unit),
            'foo.bar:123\n<span class="divisor">•</span>\nbar.foo:321',
        )
        self.assertEqual(
            get_location_links(None, self.unit),
            'foo.bar:123\n<span class="divisor">•</span>\nbar.foo:321',
        )

    def test_repowebs(self) -> None:
        self.unit.translation.component.repoweb = (
            "http://example.net/{{filename}}#L{{line}}"
        )
        self.unit.location = "foo.bar:123,bar.foo:321"
        self.assertHTMLEqual(
            get_location_links(self.user, self.unit),
            """
            <a class="wrap-text"
                href="http://example.net/foo.bar#L123" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            foo.bar:123
            </a>
            <span class="divisor">•</span>
            <a class="wrap-text"
                href="http://example.net/bar.foo#L321" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            bar.foo:321
            </a>
            """,
        )

    def test_repoweb(self) -> None:
        self.unit.translation.component.repoweb = (
            "http://example.net/{{filename}}#L{{line}}"
        )
        self.unit.location = "foo.bar:123"
        self.assertHTMLEqual(
            get_location_links(self.user, self.unit),
            """
            <a class="wrap-text"
                href="http://example.net/foo.bar#L123" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            foo.bar:123
            </a>
            """,
        )

    def test_repoweb_template_markup_is_escaped(self) -> None:
        self.unit.translation.component.repoweb = (
            'http://example.net/"><b>{{filename}}#L{{line}}'
        )
        self.unit.location = "foo.bar:123"
        result = get_location_links(self.user, self.unit)
        self.assertNotIn("<b>", result)
        self.assertIn(
            'href="http://example.net/&quot;&gt;&lt;b&gt;foo.bar#L123"', result
        )

    def test_default_github_repoweb(self) -> None:
        component = self.unit.translation.component
        component.vcs = "github-app"
        component.repo = "https://github.com/example/project.git"
        component.branch = "main"

        with patch.object(self.user, "has_perm", return_value=True):
            for filename, line in (("foo.bar", "123"), ("bar.foo", "321")):
                with self.subTest(filename=filename):
                    self.unit.location = f"{filename}:{line}"
                    self.assertHTMLEqual(
                        get_location_links(self.user, self.unit),
                        f"""
                        <a class="wrap-text"
                            href="https://github.com/example/project/blob/main/{filename}#L{line}"
                            tabindex="-1" target="_blank" dir="ltr"
                            rel="noopener noreferrer">
                        {filename}:{line}
                        </a>
                        """,
                    )

    def test_default_github_repoweb_requires_permission(self) -> None:
        component = self.unit.translation.component
        component.vcs = "github-app"
        component.repo = "https://github.com/example/project.git"
        component.branch = "main"
        self.unit.location = "foo.bar:123"

        with patch.object(self.user, "has_perm", return_value=False):
            self.assertEqual(
                get_location_links(self.user, self.unit),
                "foo.bar:123",
            )

    def test_default_github_repoweb_linked_component(self) -> None:
        component = self.unit.translation.component
        component.repo = "weblate://p/source"
        component.linked_component = Component(
            project=component.project,
            source_language=component.source_language,
            slug="source",
            name="Source",
            vcs="github-app",
            repo="https://github.com/example/project.git",
            branch="main",
        )
        self.unit.location = "foo.bar:123"

        with patch.object(self.user, "has_perm", return_value=True):
            self.assertIn(
                'href="https://github.com/example/project/blob/main/foo.bar#L123"',
                get_location_links(self.user, self.unit),
            )

    def test_user_url(self) -> None:
        self.unit.translation.component.repoweb = (
            "http://example.net/{{filename}}#L{{line}}"
        )
        self.user.profile.editor_link = "editor://open/?file={{filename}}&line={{line}}"
        self.unit.location = "foo.bar:123"
        self.assertHTMLEqual(
            get_location_links(self.user, self.unit),
            """
            <a class="wrap-text"
                href="editor://open/?file=foo.bar&amp;line=123" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            foo.bar:123
            </a>
            """,
        )

    def test_broken_editor_template_preserves_location_text(self) -> None:
        self.unit.translation.component.repoweb = "https://example.net/{{ filename }}"
        self.user.profile.editor_link = '{{ filename|center:"1048577" }}'
        self.unit.location = "foo.bar:123"
        self.assertHTMLEqual(get_location_links(self.user, self.unit), "foo.bar:123")

    def test_filename_quote(self) -> None:
        self.unit.translation.component.repoweb = (
            "http://example.net/{{filename}}#L{{line}}"
        )
        self.unit.location = "foo+bar:321"
        self.assertHTMLEqual(
            get_location_links(self.user, self.unit),
            """
            <a class="wrap-text"
                href="http://example.net/foo%2Bbar#L321" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            foo+bar:321
            </a>
            """,
        )

    def test_absolute_url(self) -> None:
        self.unit.translation.component.repoweb = (
            "http://example.net/{{filename}}#L{{line}}"
        )
        self.unit.location = (
            "foo.bar:123,bar.foo:321,https://example.com/foo,http://example.org/bar"
        )
        self.assertHTMLEqual(
            get_location_links(self.user, self.unit),
            """
            <a class="wrap-text"
                href="http://example.net/foo.bar#L123" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            foo.bar:123
            </a>
            <span class="divisor">•</span>
            <a class="wrap-text"
                href="http://example.net/bar.foo#L321" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            bar.foo:321
            </a>
            <span class="divisor">•</span>
            <a class="wrap-text"
                href="https://example.com/foo" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            https://example.com/foo
            </a>
            <span class="divisor">•</span>
            <a class="wrap-text"
                href="http://example.org/bar" tabindex="-1" target="_blank"
                dir="ltr" rel="noopener noreferrer">
            http://example.org/bar
            </a>
            """,
        )

    def test_locations_share_render_budget(self) -> None:
        self.user.profile.editor_link = "editor://open/?file={{filename}}&line={{line}}"
        self.unit.location = ",".join(f"foo.bar:{line}" for line in range(50))
        template = engines["django"].from_string(
            "{% load translations %}"
            "{% get_location_links user unit %}|{% get_location_links user unit %}"
        )
        context = {"user": self.user, "unit": self.unit}

        for content in template.render(context).split("|"):
            self.assertEqual(content.count("<a "), 50)

        with (
            patch("weblate.utils.render_policy.WORK_LIMIT", 200),
            patch("weblate.trans.models.component.log_handled_exception") as log,
        ):
            first, second = template.render(context).split("|")
            # The budget is not carried over to another template
            other = template.render(context)
        # Links are rendered until the budget shared by the template is used up
        self.assertIn('href="editor://open/?file=foo.bar&amp;line=0"', first)
        self.assertLess(first.count("<a "), 50)
        self.assertEqual(second.count("<a "), 0)
        for content in (first, second):
            self.assertEqual(content.count("foo.bar:"), 50)
        self.assertEqual(other.split("|"), [first, second])
        self.assertEqual(log.call_count, 2)


class FormatTranslationTemplateTest(SimpleTestCase):
    def test_simple_bidi_isolate(self) -> None:
        content = render_to_string(
            "snippets/format-translation.html",
            {
                "simple": True,
                "language": Language(code="fa", direction="rtl"),
                "wrap": False,
                "items": [{"content": "سلام test 123"}],
            },
        )
        self.assertHTMLEqual(
            content,
            """
            <span lang="fa" dir="rtl" class="bidi-isolate">
              سلام test 123
            </span>
            """,
        )

    def test_list_bidi_isolate(self) -> None:
        content = render_to_string(
            "snippets/format-translation.html",
            {
                "simple": False,
                "has_content": True,
                "language": Language(code="fa", direction="rtl"),
                "wrap": False,
                "items": [{"content": "سلام test 123"}],
            },
        )
        self.assertIn('class="list-group-item-text bidi-isolate"', content)
        self.assertIn('lang="fa"', content)
        self.assertIn('dir="rtl"', content)
        self.assertIn("سلام test 123", content)


class TranslationFormatTestCase(FixtureComponentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.translation = self.get_translation()

    def build_glossary(self, source: str, target: str, positions=list[tuple[int, int]]):
        unit = Unit(source=source, target=target, translation=self.translation)
        unit.glossary_positions = positions
        return unit

    def test_basic(self) -> None:
        self.assertEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
            )["items"][0]["content"],
            "Hello world",
        )

    def test_diff(self) -> None:
        self.assertEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                diff="Hello, world!",
            )["items"][0]["content"],
            "Hello<del>,</del> world<del>!</del>",
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                diff="Hello  world",
            )["items"][0]["content"],
            """
            Hello
            <del>
                <span class="hlspace">
                    <span class="space-space"> </span>
                </span>
            </del>
            world
            """,
        )

    def test_html_escape(self) -> None:
        content = format_translation(
            ['<script>alert("x")</script>'],
            self.component.source_language,
        )["items"][0]["content"]
        self.assertEqual(content, "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;")
        self.assertNotIn("<script>", content)

    def test_diff_html_escape(self) -> None:
        content = format_translation(
            ['<script>alert("x")</script>'],
            self.component.source_language,
            diff="",
        )["items"][0]["content"]
        self.assertIn("<ins>", content)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", content)
        self.assertNotIn("<script>", content)
        self.assertNotIn("</script>", content)

    def test_diff_change_newlinse(self) -> None:
        self.assertHTMLEqual(
            """
            $(^NameDA) is installed both for all users and for
            <ins>the<span class="hlspace"><span class="space-space"> </span></span></ins>
            current user.
            <del>$\\r$\\n</del>
            <ins>
 <span class="hlspace">
            <span class="space-nl">
            </span></span><br>
            </ins>
            Select which installation to remove.
            """,
            format_translation(
                [
                    "$(^NameDA) is installed both for all users and for the current user.\nSelect which installation to remove."
                ],
                self.component.source_language,
                diff="$(^NameDA) is installed both for all users and for current user.$\\r$\\nSelect which installation to remove.",
            )["items"][0]["content"],
        )

    def test_diff_github_9821(self) -> None:
        unit = Unit(translation=self.translation)
        unit.all_flags = Flags("python-brace-format")
        self.assertHTMLEqual(
            format_translation(
                ["由 {username} 邀请至 {project} 项目。"],
                self.component.source_language,
                diff="由 {username} 邀请至 {site_title}。",
                unit=unit,
            )["items"][0]["content"],
            """
            由
            <span class="hlcheck" data-value="{username}"><span class="highlight-number"></span>{username}</span>
             邀请至
             {<del>site_title}</del><ins>project} 项目</ins>。
            """,
        )

    def test_diff_whitespace(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Helloworld"],
                self.component.source_language,
                diff="Hello world",
            )["items"][0]["content"],
            """Hello
            <del>
                <span class="hlspace">
                    <span class="space-space"> </span>
                </span>
            </del>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                diff="Helloworld",
            )["items"][0]["content"],
            """Hello
            <ins>
                <span class="hlspace">
                    <span class="space-space"> </span>
                </span>
            </ins>
            world
            """,
        )

    def test_diff_whitespace_changed(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello  world"],
                self.component.source_language,
                diff="Hello world",
            )["items"][0]["content"],
            """Hello
            <span class="hlspace">
                <span class="space-space">
                </span>
            </span>
            <ins>
                <span class="hlspace">
                    <span class="space-space">
                    </span>
                </span>
            </ins>
            world
            """,
        )

    def test_diff_newline(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                diff="Hello\nworld",
            )["items"][0]["content"],
            """Hello
            <del>
                <span class="hlspace">
                    <span class="space-nl"></span>
                </span><br />
            </del>
            <ins>
                <span class="hlspace">
                    <span class="space-space"> </span>
                </span>
            </ins>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello\nworld"],
                self.component.source_language,
                diff="Hello world",
            )["items"][0]["content"],
            """Hello
            <del>
                <span class="hlspace">
                    <span class="space-space"></span>
                </span>
            </del>
            <ins>
                <span class="hlspace">
                    <span class="space-nl"></span>
                </span><br />
            </ins>
            world
            """,
        )

    def test_diff_changed_whitespace(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["     ${APP_NAME} is great"],
                self.component.source_language,
                diff="    App is great",
            )["items"][0]["content"],
            """
            <span class="hlspace">
                <span class="space-space"> </span>
                <span class="space-space"> </span>
                <span class="space-space"> </span>
                <span class="space-space"> </span>
            </span>
            <del>App</del>
            <ins>
                <span class="hlspace">
                    <span class="space-space"> </span>
                </span>
                ${APP_NAME}
            </ins>
            is great
            """,
        )

    def test_diff_whitespace_leading_added(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["新增 :http:get:"],
                self.component.source_language,
                diff="新增：http:get:",
            )["items"][0]["content"],
            """新增
            <del>：</del>
            <ins><span class="hlspace"><span class="space-space"> </span></span>:</ins>
            http:get:
            """,
        )

    def test_glossary(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                glossary=[self.build_glossary("hello", "ahoj", [(0, 5)])],
            )["items"][0]["content"],
            """
            <span class="glossary-term"
                title="Glossary term:
ahoj [hello]">Hello</span>
            world
            """,
        )

    def test_glossary_newline(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello\nworld"],
                self.component.source_language,
                glossary=[self.build_glossary("world", "svět", [(6, 11)])],
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-nl">
                </span>
            </span><br>
            <span class="glossary-term"
                title="Glossary term:
svět [world]">
                world
            </span>
            """,
        )

    def test_glossary_overlap(self) -> None:
        self.maxDiff = None
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                glossary=[
                    self.build_glossary("hello world", "ahoj svete", [(0, 11)]),
                    self.build_glossary("hello", "ahoj", [(0, 5)]),
                ],
            )["items"][0]["content"],
            """
            <span class="glossary-term" title="Glossary terms:
ahoj svete [hello world]
ahoj [hello]">
                Hello
            </span>
            <span class="glossary-term" title="Glossary term:
ahoj svete [hello world]">
                world
            </span>
            """,
        )

    def test_glossary_search_nesting(self) -> None:
        """Test for correct nesting of glossary terms within search matches."""
        glossary_unit = self.build_glossary("Translation", "Tradução", [(0, 11)])
        content = format_translation(
            ["Translation comment"],
            self.component.source_language,
            glossary=[glossary_unit],
            search_match='"Translation comment"',
        )["items"][0]["content"]
        self.assertHTMLEqual(
            content,
            """
            <span class="hlmatch">
                <span class="glossary-term" title="Glossary term:
Tradução [Translation]">Translation</span> comment</span>
            """,
        )

    def test_glossary_brackets(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["[Hello] world"],
                self.component.source_language,
                glossary=[self.build_glossary("[hello]", "ahoj", [(0, 7)])],
            )["items"][0]["content"],
            """
            <span class="glossary-term"
                title="Glossary term:
ahoj [[hello]]">[Hello]</span>
            world
            """,
        )

    def test_glossary_space(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["text  Hello world"],
                self.component.source_language,
                glossary=[self.build_glossary("hello", "ahoj", [(6, 11)])],
            )["items"][0]["content"],
            """
            text
            <span class="hlspace">
                <span class="space-space">
                </span>
                <span class="space-space">
                </span>
            </span>
            <span class="glossary-term"
                title="Glossary term:
ahoj [hello]">Hello</span>
            world
            """,
        )

    def test_glossary_escape(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                glossary=[self.build_glossary("hello", '<b>ahoj"', [(0, 5)])],
            )["items"][0]["content"],
            """
            <span class="glossary-term"
                title="Glossary term:
&lt;b&gt;ahoj&quot; [hello]">Hello</span>
            world
            """,
        )

    def test_glossary_script_escape(self) -> None:
        content = format_translation(
            ["Hello world"],
            self.component.source_language,
            glossary=[
                self.build_glossary(
                    "hello",
                    '<script>alert(1)</script>"x="y',
                    [(0, 5)],
                )
            ],
        )["items"][0]["content"]
        self.assertIn(
            "&lt;script&gt;alert(1)&lt;/script&gt;&quot;x=&quot;y [hello]",
            content,
        )
        self.assertNotIn("<script>", content)
        self.assertNotIn('x="y', content)

    def test_glossary_multi(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello glossary"],
                self.component.source_language,
                glossary=[
                    self.build_glossary("hello", "ahoj", [(0, 5)]),
                    self.build_glossary("glossary", "glosář", [(6, 14)]),
                ],
            )["items"][0]["content"],
            """
            <span class="glossary-term"
                title="Glossary term:
ahoj [hello]">Hello</span>
            <span class="glossary-term"
                title="Glossary term:
glosář [glossary]">glossary</span>
            """,
        )

    def test_glossary_format(self) -> None:
        unit = Unit(translation=self.translation)
        unit.all_flags = Flags("php-format")
        self.assertHTMLEqual(
            format_translation(
                ["%3$sHow"],
                self.component.source_language,
                glossary=[
                    self.build_glossary("show", "zobrazit", [(3, 7)]),
                ],
                unit=unit,
            )["items"][0]["content"],
            """
            <span class="hlcheck" data-value="%3$s">
            <span class="highlight-number"></span>
            %3$s
            </span>
            How
            """,
        )

    def test_highlight(self) -> None:
        unit = self.translation.unit_set.get(id_hash=2097404709965985808)
        self.assertHTMLEqual(
            format_translation(
                unit.get_source_plurals(),
                unit.translation.language,
                unit=unit,
            )["items"][0]["content"],
            """
            Orangutan has
            <span class="hlcheck" data-value="%d">
                <span class="highlight-number"></span>%d
            </span>
            banana.<span class="hlspace"><span class="space-nl">
            </span>
            </span>
            <br/>
            """,
        )

    def test_search(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                self.component.source_language,
                search_match="world",
            )["items"][0]["content"],
            """Hello <span class="hlmatch">world</span>""",
        )

    def test_whitespace(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                [" Hello world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            <span class="hlspace">
                <span class="space-space">
                </span>
            </span>
            Hello
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["  Hello world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            <span class="hlspace">
                <span class="space-space">
                </span>
                <span class="space-space">
                </span>
            </span>
            Hello
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello   world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-space">
                </span>
                <span class="space-space">
                </span>
                <span class="space-space">
                </span>
            </span>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello world "],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            world
            <span class="hlspace"><span class="space-space">
            </span>
            </span>
            """,
        )

    def test_compact_space_runs(self) -> None:
        indentation = " " * 40
        value = f"{indentation}<tag>   text\u00a0end\n{' ' * 8}next"
        content = format_translation(
            [value], self.component.source_language, search_match='"   <tag>"'
        )["items"][0]["content"]
        markup = fromstring(f"<div>{content}</div>")
        self.assertEqual(markup.text_content(), value)
        self.assertEqual(
            markup.xpath('.//span[@class="hlspace space-run"]/text()'),
            [indentation[:-3], "   ", " " * 8],
        )
        self.assertEqual(markup.xpath('string(.//span[@class="hlmatch"])'), "   <tag>")
        self.assertEqual(
            markup.xpath('.//span[@class="space-space"]/text()'), [" "] * 3
        )
        self.assertEqual(
            markup.xpath('.//span[@class="space-nbsp"]/text()'), ["\u00a0"]
        )
        self.assertEqual(len(markup.findall(".//br")), 1)

    def test_diff_keeps_individual_space_markers(self) -> None:
        indentation = " " * 12
        for value, previous in ((indentation, ""), ("", indentation)):
            with self.subTest(value=value, previous=previous):
                content = format_translation(
                    [f"start\n{value}end"],
                    self.component.source_language,
                    diff=f"start\n{previous}end",
                )["items"][0]["content"]
                self.assertNotIn("space-run", content)
                self.assertEqual(content.count('class="space-space"'), len(indentation))

    def test_whitespace_special(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello\u00a0world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-nbsp" title="NO-BREAK SPACE">
                    \u00a0
                </span>
            </span>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello\u202fworld"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-narrow-nbsp" title="NARROW NO-BREAK SPACE">
                    \u202f
                </span>
            </span>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello\u2007world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-nbsp" title="FIGURE SPACE">
                    \u2007
                </span>
            </span>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello\u2009world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-thin" title="THIN SPACE">
                    \u2009
                </span>
            </span>
            world
            """,
        )
        self.assertHTMLEqual(
            format_translation(
                ["Hello\u200aworld"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-space" title="HAIR SPACE">
                    \u200a
                </span>
            </span>
            world
            """,
        )

    def test_whitespace_newline(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello\n world"],
                self.component.source_language,
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-nl">
                </span>
            </span><br>
            <span class="hlspace">
                <span class="space-space">
                </span>
            </span>
            world
            """,
        )


class DiffTestCase(SimpleTestCase):
    """Testing of HTML diff function."""

    def html_diff(self, diff, source):
        unit = make_unit(source=source)
        return format_translation(
            unit.get_source_plurals(),
            unit.translation.component.source_language,
            diff=diff,
        )["items"][0]["content"]

    def test_same(self) -> None:
        self.assertEqual(self.html_diff("first text", "first text"), "first text")

    def test_large_change_renders_without_diff(self) -> None:
        self.assertEqual(
            self.html_diff("A" * 1000, "<script>" + "B" * 1000),
            "&lt;script&gt;" + "B" * 1000,
        )

    def test_add(self) -> None:
        self.assertHTMLEqual(
            self.html_diff("first text", "first new text"),
            """
            first
            <ins>
            new
            <span class="hlspace">
            <span class="space-space">
            </span>
            </span>
            </ins>
            text
            """,
        )

    def test_unicode(self) -> None:
        self.assertHTMLEqual(
            self.html_diff("zkouška text", "zkouška nový text"),
            """
            zkouška
            <ins>nový
            <span class="hlspace">
            <span class="space-space">
            </span>
            </span>
            </ins>
            text
            """,
        )

    def test_remove(self) -> None:
        self.assertHTMLEqual(
            self.html_diff("first old text", "first text"),
            """
            first
            <del>old
             <span class="hlspace">
             <span class="space-space">
             </span>
             </span>
            </del>
            text""",
        )

    def test_replace(self) -> None:
        self.assertEqual(
            self.html_diff("first old text", "first new text"),
            "first <del>old</del><ins>new</ins> text",
        )

    def test_format_diff(self) -> None:
        unit = make_unit(source="Hello word!")
        self.assertEqual(
            format_translation(
                unit.get_source_plurals(),
                unit.translation.component.source_language,
                diff="Hello world!",
            )["items"][0]["content"],
            "Hello wor<del>l</del>d!",
        )

    def test_format_diff_whitespace(self) -> None:
        unit = make_unit(source="Hello world!")
        self.assertHTMLEqual(
            format_translation(
                unit.get_source_plurals(),
                unit.translation.component.source_language,
                diff="Hello world! ",
            )["items"][0]["content"],
            'Hello world!<del><span class="hlspace"><span class="space-space">'
            " </span></span></del>",
        )

    def test_format_diff_add_space(self) -> None:
        unit = make_unit(source="Hello.  World.")
        self.assertHTMLEqual(
            format_translation(
                unit.get_source_plurals(),
                unit.translation.component.source_language,
                diff="Hello. World.",
            )["items"][0]["content"],
            """
            Hello.
            <ins>
                <span class="hlspace">
                    <span class="space-space"></span>
                </span>
            </ins>
            <span class="hlspace">
                <span class="space-space"></span>
            </span>
            World.
            """,
        )

    def test_format_entities(self) -> None:
        unit = make_unit(source="'word'")
        self.assertEqual(
            format_translation(
                unit.get_source_plurals(),
                unit.translation.component.source_language,
                diff='"word"',
            )["items"][0]["content"],
            "<del>&quot;</del><ins>&#x27;</ins>word<del>&quot;</del><ins>&#x27;</ins>",
        )

    def test_fmtsearchmatch(self) -> None:
        self.assertEqual(
            format_translation(
                ["Hello world!"], make_language("en"), search_match="hello"
            )["items"][0]["content"],
            '<span class="hlmatch">Hello</span> world!',
        )

    def test_fmtsearchmatch_terms(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world!"], make_language("en"), search_match="world hello"
            )["items"][0]["content"],
            """
            <span class="hlmatch">Hello</span>
            <span class="hlmatch">world</span>!
            """,
        )

    def test_fmtsearchmatch_field(self) -> None:
        cases: tuple[tuple[SearchHighlightField | None, str], ...] = (
            ("source", '<span class="hlmatch">Hello</span> world!'),
            ("target", "Hello world!"),
            (None, '<span class="hlmatch">Hello</span> world!'),
        )
        for search_field, expected in cases:
            with self.subTest(search_field=search_field):
                self.assertHTMLEqual(
                    format_translation(
                        ["Hello world!"],
                        make_language("en"),
                        search_match="source:hello",
                        search_field=search_field,
                    )["items"][0]["content"],
                    expected,
                )

    def test_fmtsearchmatch_filter_only(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world!"], make_language("en"), search_match="state:<translated"
            )["items"][0]["content"],
            "Hello world!",
        )

    def test_fmtsearchmatch_inserted_diff(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello  world"],
                make_language("en"),
                diff="Hello world",
                search_match="world",
            )["items"][0]["content"],
            """
            Hello
            <span class="hlspace">
                <span class="space-space"></span>
            </span>
            <ins>
                <span class="hlspace">
                    <span class="space-space"></span>
                </span>
            </ins>
            <span class="hlmatch">world</span>
            """,
        )

    def test_fmtsearchmatch_deleted_diff(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                make_language("en"),
                diff="Hello  world",
                search_match='"o w"',
            )["items"][0]["content"],
            """
            Hell
            <span class="hlmatch">
                o
                <del>
                    <span class="hlspace">
                        <span class="space-space"></span>
                    </span>
                </del>
                w
            </span>
            orld
            """,
        )


class FormatterNestingTestCase(SimpleTestCase):
    class GlossaryTerm:
        def __init__(
            self, source: str, target: str, positions: list[tuple[int, int]]
        ) -> None:
            self.source = source
            self.target = target
            self.glossary_positions = positions
            self.all_flags: list[str] = []

    def test_search_glossary_nesting(self) -> None:
        content = format_translation(
            ["Translation comment"],
            make_language("en"),
            glossary=[self.GlossaryTerm("Translation", "Tradução", [(0, 11)])],
            search_match='"Translation comment"',
        )["items"][0]["content"]
        self.assertHTMLEqual(
            content,
            """
            <span class="hlmatch">
                <span class="glossary-term" title="Glossary term:
Tradução [Translation]">Translation</span> comment
            </span>
            """,
        )

    @patch("weblate.trans.formatting.MAX_GLOSSARY_HIGHLIGHT_COVERAGE", 16)
    def test_overlapping_glossary_matches_do_not_expand_output(self) -> None:
        value = "x" * 20
        content = format_translation(
            [value],
            make_language("en"),
            glossary=[
                self.GlossaryTerm("x" * 10, "target", [(i, i + 10) for i in range(11)])
            ],
            whitespace=False,
        )["items"][0]["content"]
        self.assertNotIn("glossary-term", content)
        self.assertEqual(content, value)

    @patch("weblate.trans.formatting.MAX_GLOSSARY_TOOLTIP_SIZE", 100)
    def test_repeated_long_glossary_tooltips_do_not_expand_output(self) -> None:
        value = "x x"
        content = format_translation(
            [value],
            make_language("en"),
            glossary=[self.GlossaryTerm("x", "target" * 20, [(0, 1), (2, 3)])],
            whitespace=False,
        )["items"][0]["content"]
        self.assertNotIn("glossary-term", content)
        self.assertEqual(content, value)

    def test_search_inserted_diff_nesting(self) -> None:
        content = format_translation(
            ["Hello  world"],
            make_language("en"),
            diff="Hello world",
            search_match="world",
        )["items"][0]["content"]
        self.assertHTMLEqual(
            content,
            """
            Hello
            <span class="hlspace">
                <span class="space-space"></span>
            </span>
            <ins>
                <span class="hlspace">
                    <span class="space-space"></span>
                </span>
            </ins>
            <span class="hlmatch">world</span>
            """,
        )

    def test_search_deleted_diff_nesting(self) -> None:
        content = format_translation(
            ["Hello world"],
            make_language("en"),
            diff="Hello  world",
            search_match='"o w"',
        )["items"][0]["content"]
        self.assertHTMLEqual(
            content,
            """
            Hell
            <span class="hlmatch">
                o
                <del>
                    <span class="hlspace">
                        <span class="space-space"></span>
                    </span>
                </del>
                w
            </span>
            orld
            """,
        )

    def test_search_whitespace_nesting(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello  world"],
                make_language("en"),
                search_match='"o  w"',
            )["items"][0]["content"],
            """
            Hell
            <span class="hlmatch">
                o
                <span class="hlspace">
                    <span class="space-space"></span>
                    <span class="space-space"></span>
                </span>
                w
            </span>
            orld
            """,
        )

    def test_search_newline_nesting(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello\nworld"],
                make_language("en"),
                search_match=r'r"o\nw"',
            )["items"][0]["content"],
            """
            Hell
            <span class="hlmatch">
                o
                <span class="hlspace">
                    <span class="space-nl"></span>
                </span><br>
                w
            </span>
            orld
            """,
        )

    def test_search_spanning_inserted_diff_nesting(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello  world"],
                make_language("en"),
                diff="Hello world",
                search_match='"o  w"',
            )["items"][0]["content"],
            """
            Hell
            <span class="hlmatch">
                o
                <span class="hlspace">
                    <span class="space-space"></span>
                </span>
                <ins>
                    <span class="hlspace">
                        <span class="space-space"></span>
                    </span>
                </ins>
                w
            </span>
            orld
            """,
        )

    def test_search_spanning_deleted_newline_diff_nesting(self) -> None:
        self.assertHTMLEqual(
            format_translation(
                ["Hello world"],
                make_language("en"),
                diff="Hello\nworld",
                search_match='"o w"',
            )["items"][0]["content"],
            """
            Hell
            <span class="hlmatch">
                o
                <del>
                    <span class="hlspace">
                        <span class="space-nl"></span>
                    </span><br>
                </del>
                <ins>
                    <span class="hlspace">
                        <span class="space-space"></span>
                    </span>
                </ins>
                w
            </span>
            orld
            """,
        )


class UploadMethodsHelpTestCase(SimpleTestCase):
    def test_all_exist(self) -> None:
        for method in FileUploadMethod:
            self.assertIsInstance(get_upload_method_help(method), str)

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            get_upload_method_help("")


class ProgressTestCase(SimpleTestCase):
    def test_review(self) -> None:
        self.assertHTMLEqual(
            """
<div class="progress-stacked" title="Needs attention">
    <div aria-valuemax="100" aria-valuemin="0" aria-valuenow="100.0" class="progress" role="progressbar" style="width: 100.0%" title="Translated without any problems">
        <div class="progress-bar progress-bar-success">
        </div>
    </div>
</div>
            """,
            str(translation_progress_render(60, 0, 0, 60, True)),
        )

    def test_review_checks(self) -> None:
        self.assertHTMLEqual(
            """
<div class="progress-stacked" title="Needs attention">
</div>
            """,
            str(translation_progress_render(60, 0, 0, 0, True)),
        )

    def test_empty(self) -> None:
        self.assertHTMLEqual(
            """
<div class="progress-stacked" title="Needs attention">
</div>
            """,
            str(translation_progress_render(60, 0, 0, 0, False)),
        )


class ProjectBreadcrumbTemplateTest(SimpleTestCase):
    def render_breadcrumbs(self, template_name: str, **context: object) -> list[str]:
        template = Engine.get_default().get_template(template_name)
        block = next(
            block
            for block in template.nodelist.get_nodes_by_type(BlockNode)
            if isinstance(block, BlockNode) and block.name == "breadcrumbs"
        )
        context.setdefault(
            "service", {"name": "Service", "get_absolute_url": "/service/"}
        )
        content = block.render(Context(context))
        tree = fromstring(f"<ol>{content}</ol>")
        return tree.xpath("./li/a/@href")

    def test_project_pages(self) -> None:
        workspace = Workspace(name="Breadcrumb workspace")
        for assigned_workspace in (workspace, None):
            project = Project(
                name="Breadcrumb project",
                slug="breadcrumbs",
                workspace=assigned_workspace,
            )
            expected = [project.get_absolute_url()]
            if assigned_workspace:
                expected.insert(0, workspace.get_absolute_url())
            for template_name, obj in (
                ("data.html", project),
                ("project-labels.html", project),
                ("project-label-edit.html", project),
                ("project-saved-searches.html", project),
                ("project-saved-search-edit.html", project),
                ("saved-search-create.html", project),
                ("fonts/font_list.html", project),
                ("fonts/font_detail.html", Font(pk=1, project=project)),
                ("fonts/fontgroup_detail.html", FontGroup(pk=1, project=project)),
                ("trans/backups.html", project),
                ("trans/project-access.html", project),
                ("auth/team.html", Group(pk=1, defining_project=project)),
                ("memory/index.html", project),
                ("machinery/list.html", project),
                ("machinery/base.html", project),
                ("widgets.html", project),
            ):
                with self.subTest(template=template_name, workspace=assigned_workspace):
                    links = self.render_breadcrumbs(
                        template_name, object=obj, project=project
                    )
                    self.assertEqual(links[: len(expected)], expected)
                    self.assertEqual(
                        links.count(workspace.get_absolute_url()),
                        bool(assigned_workspace),
                    )
                    self.assertGreater(len(links), len(expected))

    def test_widgets_preserve_ancestry(self) -> None:
        workspace = Workspace(name="Breadcrumb workspace")
        project = Project(name="Project", slug="breadcrumbs", workspace=workspace)
        category = Category(name="Category", slug="category", project=project)
        component = Component(
            name="Component",
            slug="component",
            project=project,
            category=category,
            source_language=Language(pk=1, code="en"),
        )
        ancestors: list[Workspace | Project | Category | Component] = [
            workspace,
            project,
        ]
        for obj in (category, component):
            ancestors.append(obj)
            with self.subTest(object=obj):
                self.assertEqual(
                    self.render_breadcrumbs("widgets.html", object=obj),
                    [ancestor.get_absolute_url() for ancestor in ancestors]
                    + [reverse("widgets", kwargs={"path": obj.get_url_path()})],
                )

    def test_other_scopes(self) -> None:
        workspace = Workspace(name="Breadcrumb workspace")
        for template_name, context, first_url in (
            ("saved-search-create.html", {}, reverse("profile") + "#searches"),
            ("memory/index.html", {"from_file": True}, reverse("manage")),
            (
                "memory/index.html",
                {"user": {"profile": {"get_user_name": "Translator"}}},
                reverse("profile"),
            ),
            ("machinery/list.html", {}, reverse("manage")),
            ("machinery/base.html", {}, reverse("manage")),
            ("auth/team.html", {"object": Group(pk=1)}, reverse("manage")),
            (
                "memory/index.html",
                {"workspace": workspace},
                workspace.get_absolute_url(),
            ),
            (
                "machinery/list.html",
                {"workspace": workspace},
                workspace.get_absolute_url(),
            ),
            (
                "machinery/base.html",
                {"workspace": workspace},
                workspace.get_absolute_url(),
            ),
            (
                "auth/team.html",
                {"object": Group(pk=1, defining_workspace=workspace)},
                workspace.get_absolute_url(),
            ),
        ):
            with self.subTest(template=template_name, context=context):
                links = self.render_breadcrumbs(template_name, **context)
                self.assertEqual(links[0], first_url)
                self.assertEqual(links.count(first_url), 1)
