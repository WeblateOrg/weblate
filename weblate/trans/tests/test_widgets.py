# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for widgets."""

from __future__ import annotations

import re
from io import BytesIO
from math import ceil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from lxml import html
from PIL import Image

from weblate.fonts.render import (
    get_font_properties,
    measure_line,
    rendering_lock,
)
from weblate.lang.models import Language
from weblate.trans.checklists import TranslationChecklistMixin
from weblate.trans.filter import FILTERS
from weblate.trans.models import (
    Category,
    Component,
    ComponentLink,
    Project,
    Translation,
    WorkflowSetting,
)
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.trans.views.widgets import WIDGETS
from weblate.trans.widgets import (
    PNG_BADGE_BASELINE,
    PNG_BADGE_FONT_SIZE,
    WIDGET_FONT,
    MatrixMultiLanguageWidget,
    MultiLanguageWidget,
    NormalWidget,
    OpenGraphWidget,
    PNGBadgeWidget,
)
from weblate.utils.forms import QueryField, SearchField
from weblate.utils.state import STATE_EMPTY, STATE_TRANSLATED
from weblate.utils.stats import CategoryLanguage
from weblate.utils.xml import parse_xml
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as ClientResponse


class EngageTaskObject(TranslationChecklistMixin):
    def __init__(self, stats, enable_review: bool = True) -> None:
        self.stats = stats
        self.enable_review = enable_review
        self.is_readonly = False
        self.is_source = False
        self.project = SimpleNamespace(label_set=SimpleNamespace(order=list))

    def get_translate_url(self) -> str:
        return "/translate/"


class EngageTaskChecklistTest(SimpleTestCase):
    """Testing of engage task checklist."""

    def get_engage_tasks(self, **stats):
        obj = EngageTaskObject(
            SimpleNamespace(
                nottranslated=stats.get("nottranslated", 0),
                translated_checks=stats.get("translated_checks", 0),
                suggestions=stats.get("suggestions", 0),
                fuzzy=stats.get("fuzzy", 0),
                unapproved=stats.get("unapproved", 0),
            ),
            stats.get("enable_review", True),
        )
        return cast("Any", obj).list_engage_tasks

    def test_engage_tasks_skip_zero_categories(self) -> None:
        tasks = self.get_engage_tasks(nottranslated=1, fuzzy=2)

        self.assertEqual(
            [(task.url, task.total) for task in tasks],
            [
                ("/translate/?q=state:empty", 1),
                ("/translate/?q=is:needs-editing", 2),
            ],
        )

    def test_fuzzy_filter_query_matches_fuzzy_states(self) -> None:
        self.assertEqual(FILTERS.get_filter_query("fuzzy"), "is:needs-editing")

    def test_engage_tasks_hide_empty_review(self) -> None:
        tasks = self.get_engage_tasks(enable_review=True)

        self.assertEqual(tasks, [])


class FilterPresentationTest(SimpleTestCase):
    def test_search_matches_status_overview(self) -> None:
        stats = SimpleNamespace(
            **{
                f"{key}{suffix}": 1
                for key in FILTERS.id_query
                for suffix in ("", "_words", "_chars")
            }
        )
        for review in (False, True):
            with self.subTest(review=review):
                obj = EngageTaskObject(stats, enable_review=review)
                overview = cast("Any", obj).list_translation_checks
                choices = SearchField("q").get_search_query_choices(
                    SimpleNamespace(fields={"q": QueryField()})
                )
                self.assertEqual(choices[0][:3], ("all", "All strings", ""))
                queries = {choice[2] for choice in choices}
                shared = [entry for entry in overview if entry[0] in queries]
                overview_queries = {entry[0] for entry in shared}
                self.assertEqual(
                    [
                        (choice[2], choice[3])
                        for choice in choices
                        if choice[2] in overview_queries
                    ],
                    [(entry[0], entry[3]) for entry in shared],
                )
                self.assertEqual(
                    next(
                        entry[3] for entry in overview if entry[0] == "state:read-only"
                    ),
                    "primary" if review else "success",
                )
                self.assertEqual("state:approved" in overview_queries, review)

    def test_status_visibility_and_label_order(self) -> None:
        label_name = "label:Example"
        stats = SimpleNamespace(
            **{
                f"{key}{suffix}": 1
                for key in (*FILTERS.id_query, label_name)
                for suffix in ("", "_words", "_chars")
            }
        )
        for readonly, source in ((True, False), (False, True)):
            with self.subTest(readonly=readonly, source=source):
                obj = EngageTaskObject(stats)
                obj.is_readonly = readonly
                obj.is_source = source
                obj.project.label_set.order = lambda: [
                    SimpleNamespace(name="Example", color="blue")
                ]
                overview = cast("Any", obj).list_translation_checks
                queries = [entry[0] for entry in overview]
                self.assertEqual("state:>=translated" in queries, not readonly)
                self.assertEqual(
                    "has:check AND state:>=translated" in queries, not source
                )
                self.assertEqual(queries[-2:], ['label:"Example"', "NOT has:label"])
                self.assertEqual(overview[-2][3], "label label-blue")

    def test_empty_statuses_remain_searchable(self) -> None:
        obj = EngageTaskObject(
            SimpleNamespace(
                **{
                    f"{key}{suffix}": 0
                    for key in FILTERS.id_query
                    for suffix in ("", "_words", "_chars")
                }
            )
        )
        self.assertEqual(len(cast("Any", obj).list_translation_checks), 1)
        choices = SearchField("q").get_search_query_choices(
            SimpleNamespace(fields={"q": QueryField()})
        )
        self.assertIn("nottranslated", [choice[0] for choice in choices])
        self.assertEqual(
            next(choice[3] for choice in choices if choice[0] == "context"), ""
        )


class LanguageStatsWorkflowTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.category = self.create_category(self.project)
        Component.objects.filter(pk=self.component.pk).update(category=self.category)
        Project.objects.filter(pk=self.project.pk).update(
            translation_review=True, source_review=False
        )
        self.languages = list(
            self.component.translation_set.select_related("language").order_by(
                "language__code"
            )
        )
        targets = [item.language for item in self.languages if not item.is_source]
        self.local = WorkflowSetting.objects.create(
            project=self.project, language=targets[0], translation_review=True
        )
        WorkflowSetting.objects.create(language=targets[0], translation_review=False)
        self.fallback = WorkflowSetting.objects.create(
            language=targets[1], translation_review=False
        )

    def get_scope(self, model):
        obj: Project | Category | Component
        if model is Project:
            obj = Project.objects.get(pk=self.project.pk)
            # Isolate percentage reads from the source-language cache miss path.
            self.assertIn(self.component.source_language_id, obj.source_language_ids)
        elif model is Category:
            obj = Category.objects.select_related("project").get(pk=self.category.pk)
            self.assertIn(self.component.source_language_id, obj.source_language_ids)
        else:
            obj = Component.objects.select_related("project").get(pk=self.component.pk)
        return obj

    def test_collections_batch_workflows_and_preserve_review_rules(self) -> None:
        for model in (Project, Category, Component):
            with self.subTest(scope=model.__name__):
                obj = self.get_scope(model)
                with CaptureQueriesContext(connection) as queries:
                    stats = list(obj.stats.get_language_stats())
                workflows = [
                    query
                    for query in queries
                    if '"trans_workflowsetting"' in query["sql"]
                ]
                self.assertEqual(len(workflows), 1)
                # Languages/translations and the workflows each take one query.
                self.assertEqual(len(queries), 2)
                self.assertEqual(len(stats), len(self.languages))
                with self.assertNumQueries(0):
                    for item in stats:
                        language = item.language
                        expected = (
                            self.local
                            if language.pk == self.local.language_id
                            else self.fallback
                            if language.pk == self.fallback.language_id
                            else None
                        )
                        self.assertEqual(item.obj.workflow_settings, expected)
                        review = (
                            language.pk != obj.source_language_id
                            if model is Component
                            else language.pk not in obj.source_language_ids
                        )
                        review = review and (
                            expected.translation_review
                            if expected is not None
                            else True
                        )
                        self.assertEqual(item.has_review, review)
                        item.set_data({"all": 0, "translated": 0, "approved": 0})
                        self.assertEqual(item.translated_percent, 0 if review else 100)
                        self.assertEqual(item.approved_percent, 100 if review else 0)
                with CaptureQueriesContext(connection) as repeated:
                    list(obj.stats.get_language_stats())
                self.assertFalse(
                    any('"trans_workflowsetting"' in query["sql"] for query in repeated)
                )

    def test_workflow_query_count_does_not_grow_with_languages(self) -> None:
        languages = [item.language for item in self.languages]
        for model in (Project, Category):
            for count in (1, len(languages)):
                with self.subTest(scope=model.__name__, count=count):
                    obj = self.get_scope(model)
                    obj.__dict__["languages"] = languages[:count]
                    with self.assertNumQueries(1):
                        stats = obj.stats.get_language_stats()
                        self.assertEqual(len(stats), count)

    def test_source_and_target_review_switches(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(
            source_review=True, translation_review=False
        )
        for model in (Project, Category, Component):
            with self.subTest(scope=model.__name__):
                obj = self.get_scope(model)
                stats = list(obj.stats.get_language_stats())
                with self.assertNumQueries(0):
                    for item in stats:
                        self.assertEqual(item.has_review, item.is_source)

    def test_ensure_missing_workflows_and_explicit_refresh(self) -> None:
        project = Project.objects.get(pk=self.project.pk)
        language = self.component.source_language
        wrapper = project.project_languages[language]
        with self.assertNumQueries(1):
            project.project_languages.ensure_workflow_settings([wrapper])
        self.assertIsNone(wrapper.workflow_settings)
        setting = WorkflowSetting.objects.create(
            language=language, translation_review=True
        )
        with self.assertNumQueries(0):
            project.project_languages.ensure_workflow_settings([wrapper])
            project.project_languages.ensure_workflow_settings([])
        self.assertIsNone(wrapper.workflow_settings)
        with self.assertNumQueries(1):
            project.project_languages.preload_workflow_settings([wrapper])
        self.assertEqual(wrapper.workflow_settings, setting)

    def test_empty_language_collections(self) -> None:
        for model in (Project, Category):
            obj = self.get_scope(model)
            obj.__dict__["languages"] = []
            with self.assertNumQueries(0):
                self.assertEqual(obj.stats.get_language_stats(), [])

    def test_widget_requests_batch_workflows(self) -> None:
        for model in (Project, Category, Component):
            with self.subTest(scope=model.__name__):
                obj = self.get_scope(model)
                url = reverse(
                    "widget-image",
                    kwargs={
                        "path": obj.get_url_path(),
                        "widget": "multi",
                        "color": "auto",
                        "extension": "svg",
                    },
                )
                self.assertEqual(self.client.get(url).status_code, 200)
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    sum('"trans_workflowsetting"' in query["sql"] for query in queries),
                    1,
                    "\n".join(
                        query["sql"]
                        for query in queries
                        if '"trans_workflowsetting"' in query["sql"]
                    ),
                )


class WidgetsTest(FixtureTestCase):
    """Testing of widgets."""

    def get_engage_translate_url(self, language: str) -> str:
        return reverse(
            "translate",
            kwargs={"path": [*self.project.get_url_path(), "-", language]},
        )

    def assert_engage_task_urls(
        self, response: ClientResponse, expected_urls: list[str]
    ) -> None:
        task_urls = [
            task.url for task in response.context["translate_object"].list_engage_tasks
        ]
        self.assertEqual(task_urls, expected_urls)

    def assert_engage_task_url(
        self, response: ClientResponse, expected_url: str
    ) -> None:
        task_urls = [
            task.url for task in response.context["translate_object"].list_engage_tasks
        ]
        self.assertIn(expected_url, task_urls)

    def test_view_widgets(self) -> None:
        response = self.client.get(
            reverse("widgets", kwargs={"path": self.project.get_url_path()})
        )
        self.assertContains(response, "Test")
        document = html.fromstring(response.content)
        data = document.get_element_by_id("widgets-data")
        image = document.get_element_by_id("widget-image")
        self.assertIn("hidden", data.attrib)
        self.assertNotIn("style", data.attrib)
        self.assertNotIn("style", image.attrib)

    def test_view_widgets_lang(self) -> None:
        response = self.client.get(
            reverse("widgets", kwargs={"path": self.project.get_url_path()}),
            {"lang": "cs"},
        )
        self.assertContains(response, "Test")

    def test_widget_language_choices_follow_displayed_names(self) -> None:
        translated_names = {"Czech": "Zulu label", "German": "Alpha label"}
        with patch(
            "weblate.lang.models.gettext",
            side_effect=lambda name: translated_names.get(name, name),
        ):
            response = self.client.get(
                reverse("widgets", kwargs={"path": self.project.get_url_path()}),
                {"lang": "cs"},
            )

        self.assertEqual(response.status_code, 200)
        options = html.fromstring(response.content).xpath(
            '//select[@id="translation-language"]/option'
        )
        self.assertEqual(options[0].get("value"), "")
        self.assertEqual(options[0].text_content(), "All languages")
        self.assertEqual(
            [
                (option.get("value"), option.text_content())
                for option in options
                if option.get("value") in {"cs", "de"}
            ],
            [("de", "Alpha label"), ("cs", "Zulu label")],
        )
        self.assertEqual(response.context["form"].cleaned_data["lang"].code, "cs")

    def test_view_engage(self) -> None:
        response = self.client.get(
            reverse("engage", kwargs={"path": self.project.get_url_path()})
        )
        self.assertContains(response, "Test")

    def test_view_engage_guessed_language_tasks(self) -> None:
        self.user.profile.language = "en"
        self.user.profile.save(update_fields=["language"])

        response = self.client.get(
            reverse("engage", kwargs={"path": self.project.get_url_path()}),
            headers={"accept-language": "cs"},
        )

        target_url = self.get_engage_translate_url("cs")
        self.assertEqual(response.context["target_language"].code, "cs")
        self.assert_engage_task_urls(response, [f"{target_url}?q=state:empty"])
        self.assertContains(response, "row engage-task-list justify-content-center")
        self.assertContains(response, f"{target_url}?q=state:empty")
        self.assertContains(response, "engage-language-button")
        self.assertContains(response, "engage-button-language")

    def test_view_engage_lang(self) -> None:
        response = self.client.get(
            reverse(
                "engage", kwargs={"path": [*self.project.get_url_path(), "-", "cs"]}
            )
        )
        self.assertContains(response, "Test")
        self.assert_engage_task_urls(
            response, [f"{self.get_engage_translate_url('cs')}?q=state:empty"]
        )
        self.assertContains(response, "row engage-task-list justify-content-center")
        self.assertContains(response, "?q=state:empty")
        self.assertNotContains(response, "?q=is:needs-editing")
        self.assertNotContains(response, "?q=has:check%20AND%20state:%3E=translated")
        self.assertNotContains(response, '?q=has:check"')
        self.assertNotContains(response, "?q=has:suggestion#suggestions")
        self.assertNotContains(response, "state:%3Ctranslated")

    def test_view_engage_lang_suggestion_tasks(self) -> None:
        self.edit_unit("Hello, world!\n", "Nazdar svete!\n", suggest="yes")

        response = self.client.get(
            reverse(
                "engage", kwargs={"path": [*self.project.get_url_path(), "-", "cs"]}
            )
        )

        self.assert_engage_task_url(
            response,
            f"{self.get_engage_translate_url('cs')}?q=has:suggestion#suggestions",
        )
        self.assertContains(response, "?q=has:suggestion#suggestions")

    def test_view_engage_lang_review_tasks(self) -> None:
        self.project.translation_review = True
        self.project.save()
        self.change_unit("Nazdar svete!\n")

        response = self.client.get(
            reverse(
                "engage", kwargs={"path": [*self.project.get_url_path(), "-", "cs"]}
            )
        )

        self.assert_engage_task_url(
            response, f"{self.get_engage_translate_url('cs')}?q=state:translated"
        )
        self.assertContains(response, "?q=state:translated")

    def test_view_engage_lang_source_review_tasks(self) -> None:
        self.project.source_review = True
        self.project.save()
        unit = self.get_unit(language="en")
        unit.state = STATE_TRANSLATED
        unit.save()
        unit.invalidate_related_cache()

        response = self.client.get(
            reverse(
                "engage", kwargs={"path": [*self.project.get_url_path(), "-", "cs"]}
            )
        )
        self.assertNotContains(response, "?q=state:translated")

        response = self.client.get(
            reverse(
                "engage", kwargs={"path": [*self.project.get_url_path(), "-", "en"]}
            )
        )
        self.assertContains(response, "?q=state:translated")

    def test_site_og(self) -> None:
        response = self.client.get(reverse("og-image"))
        self.assert_png(response)
        self.assertEqual(Image.open(BytesIO(response.content)).size, (1200, 630))

    def test_open_graph_emphasizes_only_project_name(self) -> None:
        widget = OpenGraphWidget(self.project, "graph")

        with (
            patch("weblate.trans.widgets.gettext", return_value="Project {}"),
            patch("weblate.fonts.render.draw_text") as mocked_draw_text,
            rendering_lock(),
        ):
            widget.render_additional(object())

        self.assertEqual(
            [call.args[3] for call in mocked_draw_text.call_args_list],
            ["Project ", str(self.project)],
        )
        self.assertEqual(
            [
                call.kwargs["font_properties"].get_weight()
                for call in mocked_draw_text.call_args_list
            ],
            [400, 700],
        )

    def test_open_graph_rtl_uses_visual_run_order(self) -> None:
        widget = OpenGraphWidget(self.project, "graph")

        with (
            patch("weblate.trans.widgets.get_language_bidi", return_value=True),
            patch("weblate.trans.widgets.gettext", return_value="מיזם {}"),
            patch("weblate.fonts.render.draw_text") as mocked_draw_text,
            rendering_lock(),
        ):
            widget.render_additional(object())

        self.assertEqual(
            [call.args[3] for call in mocked_draw_text.call_args_list],
            [str(self.project), "מיזם "],
        )
        self.assertEqual(
            [
                call.kwargs["font_properties"].get_weight()
                for call in mocked_draw_text.call_args_list
            ],
            [700, 400],
        )
        self.assertGreater(
            mocked_draw_text.call_args_list[1].args[1],
            mocked_draw_text.call_args_list[0].args[1],
        )

    def test_png_badge_dimensions(self) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.project.get_url_path(),
                    "widget": "status",
                    "color": "badge",
                    "extension": "png",
                },
            )
        )

        self.assert_png(response)
        width, height = Image.open(BytesIO(response.content)).size
        self.assertGreater(width, 20)
        self.assertEqual(height, 20)

    def test_png_badge_measures_localized_label_with_rendered_font(self) -> None:
        request = RequestFactory().get("/")
        response = HttpResponse()
        widget = PNGBadgeWidget(self.project, "badge")
        translated_label = "மொழிபெயர்க்கப்பட்டது"

        with patch("weblate.trans.widgets.gettext", return_value=translated_label):
            label, value, _color = widget.get_badge_data(request)
            with rendering_lock():
                font_properties = get_font_properties(
                    WIDGET_FONT, size=PNG_BADGE_FONT_SIZE, weight=400
                )
                expected_width = ceil(
                    measure_line(f"   {label}   ", font_properties)[0]
                ) + ceil(measure_line(f"  {value}  ", font_properties)[0])
            widget.render(request, response)

        image = Image.open(BytesIO(response.content))

        self.assertEqual(image.width, expected_width)
        self.assertEqual(image.height, 20)

    def test_png_badge_preserves_pango_text_baseline(self) -> None:
        request = RequestFactory().get("/")
        response = HttpResponse()
        widget = PNGBadgeWidget(self.project, "badge")

        with patch("weblate.fonts.render.draw_text") as mocked_draw_text:
            widget.render(request, response)

        self.assertEqual(
            [call.args[2] for call in mocked_draw_text.call_args_list],
            [PNG_BADGE_BASELINE + 1, PNG_BADGE_BASELINE] * 2,
        )

    def test_bitmap_widget_preserves_pango_text_baselines(self) -> None:
        request = RequestFactory().get("/")
        response = HttpResponse()
        widget = NormalWidget(self.project, "grey")

        with patch("weblate.fonts.render.draw_text") as mocked_draw_text:
            widget.render(request, response)

        self.assertEqual(
            [call.args[2] for call in mocked_draw_text.call_args_list],
            [31, 53, 31, 53, 31, 53],
        )
        self.assertTrue(
            all(
                call.kwargs["verticalalignment"] == "baseline"
                for call in mocked_draw_text.call_args_list
            )
        )


class PublicSharingTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.category = Category(
            name="Widget category", slug="widget-category", project=self.project
        )
        Category.objects.bulk_create([self.category])
        self.component.category = self.category
        Component.objects.filter(pk=self.component.pk).update(
            category=self.component.category
        )

    def get_sharing_urls(self) -> list[str]:
        return [
            reverse("engage", kwargs={"path": self.project.get_url_path()}),
            reverse(
                "engage",
                kwargs={"path": [*self.project.get_url_path(), "-", "cs"]},
            ),
            reverse(
                "widget-image",
                kwargs={
                    "path": self.project.get_url_path(),
                    "widget": "svg",
                    "color": "badge",
                    "extension": "svg",
                },
            ),
            reverse(
                "widget-image",
                kwargs={
                    "path": self.component.get_url_path(),
                    "widget": "svg",
                    "color": "badge",
                    "extension": "svg",
                },
            ),
            reverse(
                "widget-image",
                kwargs={
                    "path": self.translation.get_url_path(),
                    "widget": "svg",
                    "color": "badge",
                    "extension": "svg",
                },
            ),
        ] + [
            reverse(
                "widget-image",
                kwargs={
                    "path": path,
                    "widget": "svg",
                    "color": "badge",
                    "extension": "svg",
                },
            )
            for path in (
                self.category.get_url_path(),
                CategoryLanguage(
                    self.category, self.translation.language
                ).get_url_path(),
            )
        ]

    def set_project_access(self, access_control: int, public_sharing: bool) -> None:
        self.project.access_control = access_control
        self.project.public_sharing = public_sharing
        self.project.save(update_fields=["access_control", "public_sharing"])

    def assert_widget_cache_control(
        self, response: ClientResponse, directive: str
    ) -> None:
        cache_control = response["Cache-Control"]
        self.assertIn("max-age=3600", cache_control)
        self.assertIn(directive, cache_control)
        self.assertNotIn(
            "public" if directive == "private" else "private", cache_control
        )

    def test_widget_cache_control_follows_public_sharing(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()
        widget_urls = self.get_sharing_urls()[2:]

        for access_control, public_sharing, directive in (
            (Project.ACCESS_PRIVATE, False, "private"),
            (Project.ACCESS_CUSTOM, False, "private"),
            (Project.ACCESS_PUBLIC, False, "public"),
            (Project.ACCESS_PROTECTED, False, "public"),
            (Project.ACCESS_PRIVATE, True, "public"),
            (Project.ACCESS_CUSTOM, True, "public"),
        ):
            with self.subTest(
                access_control=access_control, public_sharing=public_sharing
            ):
                self.set_project_access(access_control, public_sharing)
                for widget_url in widget_urls:
                    with self.subTest(widget_url=widget_url):
                        response = self.client.get(widget_url)
                        self.assertEqual(response.status_code, 200)
                        self.assert_widget_cache_control(response, directive)

    def test_public_and_protected_projects_are_shared(self) -> None:
        self.client.logout()
        for access_control in (Project.ACCESS_PUBLIC, Project.ACCESS_PROTECTED):
            with self.subTest(access_control=access_control):
                self.set_project_access(access_control, public_sharing=False)
                self.assertTrue(self.project.is_publicly_shared)
                for url in self.get_sharing_urls():
                    self.assertEqual(self.client.get(url).status_code, 200)

    def test_private_and_custom_projects_require_public_sharing(self) -> None:
        self.client.logout()
        for access_control in (Project.ACCESS_PRIVATE, Project.ACCESS_CUSTOM):
            with self.subTest(access_control=access_control):
                self.set_project_access(access_control, public_sharing=False)
                self.assertFalse(self.project.is_publicly_shared)
                for url in self.get_sharing_urls():
                    self.assertEqual(self.client.get(url).status_code, 404)

                self.set_project_access(access_control, public_sharing=True)
                self.assertTrue(self.project.is_publicly_shared)
                for url in self.get_sharing_urls():
                    self.assertEqual(self.client.get(url).status_code, 200)

    def test_public_sharing_value_survives_access_control_changes(self) -> None:
        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=True)
        self.project.access_control = Project.ACCESS_PUBLIC
        self.project.save(update_fields=["access_control"])
        self.project.refresh_from_db()
        self.assertTrue(self.project.public_sharing)

        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        self.project.refresh_from_db()
        self.assertTrue(self.project.is_publicly_shared)

    def test_authorized_user_can_access_private_sharing_pages(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()
        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=False)

        for url in self.get_sharing_urls():
            self.assertEqual(self.client.get(url).status_code, 200)

        response = self.client.get(self.get_sharing_urls()[0])
        self.assertContains(response, '<meta name="robots" content="noindex,nofollow"')

    def test_restricted_component_widget_follows_project_sharing(self) -> None:
        self.component.restricted = True
        self.component.save(update_fields=["restricted"])
        self.client.logout()
        widget_url = self.get_sharing_urls()[3]

        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=False)
        self.assertEqual(self.client.get(widget_url).status_code, 404)

        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=True)
        self.assertEqual(self.client.get(widget_url).status_code, 200)

    def test_widget_configuration_remains_access_controlled(self) -> None:
        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=True)
        self.client.logout()

        response = self.client.get(
            reverse("widgets", kwargs={"path": self.project.get_url_path()})
        )

        self.assertEqual(response.status_code, 404)

    def test_missing_sharing_paths_return_not_found(self) -> None:
        self.client.logout()
        self.assertEqual(
            self.client.get(
                reverse("engage", kwargs={"path": ["missing-project"]})
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse(
                    "widget-image",
                    kwargs={
                        "path": ["missing-project"],
                        "widget": "svg",
                        "color": "badge",
                        "extension": "svg",
                    },
                )
            ).status_code,
            404,
        )

    @override_settings(ENABLE_SHARING=True)
    def test_community_menu_follows_project_sharing(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])

        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=False)
        response = self.client.get(self.project.get_absolute_url())
        self.assertNotContains(response, ">Community<")

        self.set_project_access(Project.ACCESS_PRIVATE, public_sharing=True)
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, ">Community<")

        self.set_project_access(Project.ACCESS_PUBLIC, public_sharing=False)
        response = self.client.get(self.project.get_absolute_url())
        self.assertContains(response, ">Community<")

    @override_settings(ENABLE_SHARING=True)
    def test_community_menu_encodes_share_messages(self) -> None:
        self.set_project_access(Project.ACCESS_PUBLIC, public_sharing=False)
        self.project.name = "R&D #1"
        self.project.save(update_fields=["name"])
        self.user.profile.fediverse = "https://social.example/@test"
        self.user.profile.save(update_fields=["fediverse"])

        response = self.client.get(self.project.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        page = html.fromstring(response.content)
        expected = f"Translate R&D #1 using #Weblate at {self.project.get_share_url()}!"
        for label, hostname in (
            ("Share on Bluesky", "bsky.app"),
            ("Share on Fediverse", "social.example"),
            ("Share on X", "x.com"),
        ):
            with self.subTest(label=label):
                (href,) = page.xpath(
                    "//a[normalize-space(.)=$label]/@href", label=label
                )
                url = urlsplit(href)
                self.assertEqual(url.hostname, hostname)
                self.assertEqual(parse_qs(url.query), {"text": [expected]})
                self.assertEqual(url.fragment, "")


class WidgetsMeta(type):
    def __new__(mcs, name: str, bases: tuple[type], attrs: dict[str, Any]):
        def gen_test(widget: str, color: str):
            def test(self: WidgetsRenderTest) -> None:
                self.perform_test(widget, color)

            return test

        for widget, widget_data in WIDGETS.items():
            for color in widget_data.colors:
                test_name = f"test_{widget}_{color}"
                attrs[test_name] = gen_test(widget, color)
        return type.__new__(mcs, name, bases, attrs)


class WidgetsRenderTest(FixtureTestCase, metaclass=WidgetsMeta):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = Workspace.objects.create(name="Widget workspace")
        self.project.workspace = self.workspace
        Project.objects.filter(pk=self.project.pk).update(workspace=self.workspace)
        self.category = Category(
            name="Widget category", slug="widget-category", project=self.project
        )
        Category.objects.bulk_create([self.category])
        self.child_category = Category(
            name="Child category",
            slug="child-category",
            project=self.project,
            category=self.category,
        )
        Category.objects.bulk_create([self.child_category])
        self.component.category = self.child_category
        Component.objects.filter(pk=self.component.pk).update(
            category=self.component.category
        )

    def assert_widget(self, widget: str, response: ClientResponse) -> None:
        if "svg" in WIDGETS[widget].content_type:
            self.assert_svg(response)
        else:
            self.assert_png(response)

    def perform_test(self, widget: str, color: str) -> None:
        for obj in (
            self.workspace,
            self.project,
            self.category,
            self.child_category,
            CategoryLanguage(self.child_category, self.translation.language),
        ):
            with self.subTest(path=obj.get_url_path()):
                response = self.client.get(
                    reverse(
                        "widget-image",
                        kwargs={
                            "path": obj.get_url_path(),
                            "widget": widget,
                            "color": color,
                            "extension": WIDGETS[widget].extension,
                        },
                    ),
                    {"native": 1},
                )
                self.assert_widget(widget, response)
                self.assertEqual(response["Content-Type"], WIDGETS[widget].content_type)
                self.assertIn("max-age=3600", response["Cache-Control"])

    def test_category_language_statistics(self) -> None:
        obj = CategoryLanguage(self.child_category, self.translation.language)
        widget = WIDGETS["svg"](self.child_category, "badge", obj.language)
        self.assertEqual(widget.stats.all, self.translation.stats.all)
        self.assertEqual(widget.stats.translated, self.translation.stats.translated)
        self.assertLess(widget.stats.all, self.project.stats.all)
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": obj.get_url_path(),
                    "widget": "svg",
                    "color": "badge",
                    "extension": "svg",
                },
            ),
            {"native": 1},
        )
        self.assert_svg(response)
        self.assertContains(response, widget.get_percent_text())

    def test_category_language_charts(self) -> None:
        language = self.translation.language
        for name in ("multi", "horizontal", "matrix"):
            with self.subTest(widget=name):
                widget = WIDGETS[name](self.category, "auto", language)
                assert isinstance(widget, MultiLanguageWidget)
                self.assertEqual(
                    [stats.language for stats in widget.get_language_stats()],
                    [language],
                )
                self.assertEqual(
                    widget.get_language_url(language),
                    "http://example.com"
                    + CategoryLanguage(self.category, language).get_absolute_url(),
                )

    def test_category_language_count(self) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": CategoryLanguage(
                        self.category, self.translation.language
                    ).get_url_path(),
                    "widget": "language",
                    "color": WIDGETS["language"].colors[0],
                    "extension": "svg",
                },
            ),
            {"native": 1},
        )
        self.assert_svg(response)
        self.assertContains(response, "<title>language 1</title>")

    def test_category_open_graph_title(self) -> None:
        widget = OpenGraphWidget(self.category, "graph")
        self.assertEqual(
            widget.get_title_parts(self.category.name),
            ("Category ", self.category.name, ""),
        )

    def test_workspace_open_graph_title(self) -> None:
        widget = OpenGraphWidget(self.workspace, "graph")
        self.assertEqual(
            widget.get_title_parts(self.workspace.name),
            ("Workspace ", self.workspace.name, ""),
        )

    def test_category_page_badge(self) -> None:
        response = self.client.get(self.child_category.get_absolute_url())
        widget_url = reverse(
            "widget-image",
            kwargs={
                "path": self.child_category.get_url_path(),
                "widget": "svg",
                "color": "badge",
                "extension": "svg",
            },
        )
        self.assertContains(response, f'src="{widget_url}?native=1"')


class WorkspaceWidgetsTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = Workspace.objects.create(name="Widget workspace")
        self.project.workspace = self.workspace
        Project.objects.filter(pk=self.project.pk).update(workspace=self.workspace)
        self.widget_url = reverse(
            "widget-image",
            kwargs={
                "path": self.workspace.get_url_path(),
                "widget": "svg",
                "color": "badge",
                "extension": "svg",
            },
        )

    def test_public_workspace_widget(self) -> None:
        self.client.logout()
        response = self.client.get(self.widget_url)
        self.assert_svg(response)
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        self.assertNotIn("public", response["Cache-Control"])

    def test_private_workspace_widget_requires_access(self) -> None:
        self.client.logout()
        for public_sharing in (False, True):
            with self.subTest(public_sharing=public_sharing):
                self.project.access_control = Project.ACCESS_PRIVATE
                self.project.public_sharing = public_sharing
                self.project.save(update_fields=["access_control", "public_sharing"])
                self.assertEqual(self.client.get(self.widget_url).status_code, 404)

    def test_private_workspace_widget_authorized(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        response = self.client.get(self.widget_url)
        self.assert_svg(response)
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        self.assertNotIn("public", response["Cache-Control"])

    def test_empty_workspace_widget_requires_access(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(workspace=None)
        self.client.logout()
        self.assertEqual(self.client.get(self.widget_url).status_code, 404)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.login(username=self.user.username, password="testpassword")
        session = self.client.session
        session.pop("redirect_to_donate", None)
        session.save()
        self.assert_svg(self.client.get(self.widget_url))

    def test_workspace_language_statistics_and_links(self) -> None:
        widget = WIDGETS["matrix"](self.workspace, "auto")
        assert isinstance(widget, MultiLanguageWidget)
        language_stats = widget.get_language_stats()
        self.assertEqual(len(language_stats), self.component.translation_set.count())
        for stats in language_stats:
            with self.subTest(language=stats.language.code):
                translation = self.component.translation_set.get(
                    language=stats.language
                )
                self.assertEqual(stats.all, translation.stats.all)
                self.assertEqual(stats.translated, translation.stats.translated)
                expected_url = reverse(
                    "search",
                    kwargs={"path": self.workspace.get_url_path()},
                    query={"q": f"language:{stats.language.code}"},
                )
                self.assertEqual(
                    widget.get_language_url(stats.language),
                    f"http://example.com{expected_url}",
                )

    def test_workspace_language_statistics_refresh(self) -> None:
        language = self.translation.language
        previous = next(
            stats
            for stats in self.workspace.stats.get_language_stats()
            if stats.language == language
        ).translated
        unit = self.translation.unit_set.filter(state=STATE_EMPTY).first()
        assert unit is not None
        unit.state = STATE_TRANSLATED
        unit.target = "Translated"
        with self.captureOnCommitCallbacks(execute=True):
            unit.save()
            unit.invalidate_related_cache()
        current = next(
            stats
            for stats in self.workspace.stats.get_language_stats()
            if stats.language == language
        ).translated
        self.assertEqual(current, previous + 1)

    def test_workspace_languages_include_linked_components(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(workspace=None)
        self.assertEqual(self.workspace.stats.get_language_stats(), [])
        project = Project.objects.create(
            name="Linked project",
            slug="linked-project",
            web="https://example.com/",
            workspace=self.workspace,
        )
        ComponentLink.objects.create(project=project, component=self.component)
        language_stats = self.workspace.stats.get_language_stats()
        self.assertEqual(len(language_stats), self.component.translation_set.count())
        for stats in language_stats:
            translation = self.component.translation_set.get(language=stats.language)
            self.assertEqual(stats.all, translation.stats.all)
            self.assertEqual(stats.translated, translation.stats.translated)


class MatrixWidgetTest(FixtureTestCase):
    def test_matrix_columns_avoid_dangling_rows(self) -> None:
        widget = WIDGETS["matrix"](self.project, "auto")
        assert isinstance(widget, MatrixMultiLanguageWidget)

        self.assertEqual(widget.get_column_count(5, 100), 5)
        self.assertEqual(widget.get_column_count(5, 180), 3)
        self.assertEqual(widget.get_column_count(7, 130), 4)
        self.assertEqual(widget.get_column_count(13, 130), 5)

    def test_matrix_component_uses_translation_links(self) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.component.get_url_path(),
                    "widget": "matrix",
                    "color": "auto",
                    "extension": "svg",
                },
            )
        )

        self.assert_svg(response)
        content = response.content.decode()
        translation_url = reverse(
            "translate", kwargs={"path": [*self.component.get_url_path(), "de"]}
        )
        self.assertIn(
            f'xlink:href="http://example.com{translation_url}"',
            content,
        )
        self.assertNotIn("/test/test/-/de/", content)

    def test_matrix_uses_language_names_and_progress_bars(self) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.project.get_url_path(),
                    "widget": "matrix",
                    "color": "auto",
                    "extension": "svg",
                },
            )
        )

        self.assert_svg(response)
        content = response.content.decode()
        self.assertIn(">German</text>", content)
        self.assertNotIn(">de</text>", content)

        tree = parse_xml(response.content)
        progress_bars = [
            element
            for element in tree.findall(".//{http://www.w3.org/2000/svg}rect")
            if element.attrib.get("fill-opacity") == ".24"
        ]
        self.assertGreater(len(progress_bars), 0)
        self.assertTrue(
            any(int(element.attrib["width"]) > 5 for element in progress_bars)
        )


class WidgetsPercentRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        for translated in (0, 3, 4):
            # Fake translated stats
            for translation in Translation.objects.iterator():
                translation.stats.ensure_loaded()
                translation.stats.store("translated", translated)
                translation.stats.save()
            response = self.client.get(
                reverse(
                    "widget-image",
                    kwargs={
                        "path": self.project.get_url_path(),
                        "widget": widget,
                        "color": color,
                        "extension": WIDGETS[widget].extension,
                    },
                )
            )

            self.assert_widget(widget, response)


class WidgetsTranslationRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.get_translation().get_url_path(),
                    "widget": widget,
                    "color": color,
                    "extension": WIDGETS[widget].extension,
                },
            )
        )

        self.assert_widget(widget, response)


class WidgetsComponentRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.component.get_url_path(),
                    "widget": widget,
                    "color": color,
                    "extension": WIDGETS[widget].extension,
                },
            )
        )

        self.assert_widget(widget, response)


class WidgetsProjectLanguageRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": [*self.project.get_url_path(), "-", "cs"],
                    "widget": widget,
                    "color": color,
                    "extension": WIDGETS[widget].extension,
                },
            )
        )

        self.assert_widget(widget, response)


class WidgetsLanguageRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": ["-", "-", "cs"],
                    "widget": widget,
                    "color": color,
                    "extension": WIDGETS[widget].extension,
                },
            )
        )

        self.assert_widget(widget, response)
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertIn("public", response["Cache-Control"])
        self.assertNotIn("private", response["Cache-Control"])


class WidgetsGlobalRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": ["-", "-", "-"],
                    "widget": widget,
                    "color": color,
                    "extension": WIDGETS[widget].extension,
                },
            )
        )

        self.assert_widget(widget, response)
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertIn("public", response["Cache-Control"])
        self.assertNotIn("private", response["Cache-Control"])


class WidgetsRedirectRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.project.get_url_path(),
                    "widget": widget,
                    "color": color,
                    "extension": "svg",
                },
            ),
            follow=True,
        )

        self.assert_widget(widget, response)


class WidgetsLanguageRedirectRenderTest(WidgetsRenderTest):
    def perform_test(self, widget: str, color: str) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": [*self.project.get_url_path(), "-", "cs"],
                    "widget": widget,
                    "color": color,
                    "extension": "svg",
                },
            ),
            follow=True,
        )
        self.assert_widget(widget, response)


class WidgetsCapitalizeTest(FixtureTestCase):
    def test_capitalize_parameter(self) -> None:
        response = self.client.get(
            reverse(
                "widget-image",
                kwargs={
                    "path": self.project.get_url_path(),
                    "widget": "svg",
                    "color": "badge",
                    "extension": "svg",
                },
            ),
            {"capitalize": "1"},
        )
        self.assertContains(response, ">Translated<")


class WidgetsSortByPercentTest(FixtureTestCase):
    # Alphabetical order and percentage order differ, and German and Italian
    # tie, so the tie-break can be checked too.
    PERCENTS: ClassVar[dict[str, float]] = {
        "ja": 100.0,
        "cs": 25.0,
        "it": 50.0,
        "de": 50.0,
    }

    def get_fake_stats(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                language=Language.objects.get(code=code),
                translated=int(percent),
                translated_percent=percent,
            )
            for code, percent in self.PERCENTS.items()
        ]

    def get_codes(self, widget_name: str, params: dict[str, str]) -> list[str]:
        widget = WIDGETS[widget_name](self.project, "auto")
        assert isinstance(widget, MultiLanguageWidget)
        request = RequestFactory().get("/", params)
        with patch.object(
            type(widget), "get_language_stats", return_value=self.get_fake_stats()
        ):
            return [
                stats.language.code
                for stats in widget.get_sorted_language_stats(request)
            ]

    def test_default_order_is_alphabetical(self) -> None:
        for widget_name in ("multi", "horizontal", "matrix"):
            with self.subTest(widget=widget_name):
                self.assertEqual(
                    self.get_codes(widget_name, {}), ["cs", "de", "it", "ja"]
                )

    def test_sort_by_percent(self) -> None:
        # Highest first; German and Italian tie and stay alphabetical.
        for widget_name in ("multi", "horizontal", "matrix"):
            with self.subTest(widget=widget_name):
                self.assertEqual(
                    self.get_codes(widget_name, {"sort": "percent"}),
                    ["ja", "de", "it", "cs"],
                )

    def test_sort_by_name_and_unknown_value(self) -> None:
        # The explicit default and values the widget doesn't know keep
        # the alphabetical order.
        for value in ("name", "unknown"):
            with self.subTest(sort=value):
                self.assertEqual(
                    self.get_codes("multi", {"sort": value}), ["cs", "de", "it", "ja"]
                )

    def test_sort_by_percent_rendered(self) -> None:
        with patch.object(
            MultiLanguageWidget,
            "get_language_stats",
            return_value=self.get_fake_stats(),
        ):
            response = self.client.get(
                reverse(
                    "widget-image",
                    kwargs={
                        "path": self.project.get_url_path(),
                        "widget": "multi",
                        "color": "auto",
                        "extension": "svg",
                    },
                ),
                {"sort": "percent"},
            )
        self.assertEqual(response.status_code, 200)
        names = re.findall(r'id="text\d+">([^<]+)</text>', response.content.decode())
        self.assertEqual(names, ["Japanese", "German", "Italian", "Czech"])
