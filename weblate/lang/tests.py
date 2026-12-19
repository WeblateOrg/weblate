# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for language manipulations."""

from __future__ import annotations

import warnings
from gettext import c2py
from io import StringIO
from itertools import chain
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, transaction
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from weblate_language_data.aliases import ALIASES
from weblate_language_data.languages import LANGUAGES
from weblate_language_data.plurals import CLDRPLURALS, EXTRAPLURALS, QTPLURALS
from weblate_language_data.population import POPULATION

from weblate.auth.models import Group, Invitation
from weblate.checks.models import CHECKS
from weblate.lang import data
from weblate.lang.forms import get_language_code_choices
from weblate.lang.models import (
    PLURAL_COUNT_MAX,
    Language,
    Plural,
    PluralMapper,
    get_plural_type,
)
from weblate.trans.models import Component, Project, Translation, Unit, WorkflowSetting
from weblate.trans.tests.factories import make_unit
from weblate.trans.tests.test_models import BaseTestCase
from weblate.trans.tests.test_views import (
    FixtureComponentTestCase,
    FixtureTestCase,
    ViewTestCase,
)
from weblate.trans.tests.utils import get_test_actor
from weblate.trans.util import join_plural
from weblate.utils.state import STATE_TRANSLATED

NORWEGIAN_CODE = "nb" if any(row[0] == "nb" for row in LANGUAGES) else "nb_NO"

TEST_LANGUAGES = (
    ("cs_CZ", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False),
    ("cze_CZ", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False),
    ("ces_CZ", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False),
    (
        "cs_latn",
        "cs_Latn",
        "ltr",
        "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2",
        "Czech (cs_Latn)",
        True,
    ),
    ("cs (2)", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False),
    ("cscz", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False),
    ("czech", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False),
    (
        "cs_CZ@hantec",
        "cs_CZ@hantec",
        "ltr",
        "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2",
        "Czech (cs_CZ@hantec)",
        True,
    ),
    ("de-DE", "de", "ltr", "n != 1", "German", False),
    ("de_AT", "de_AT", "ltr", "n != 1", "German (Austria)", False),
    ("de_CZ", "de_CZ", "ltr", "n != 1", "German (de_CZ)", True),
    ("portuguese_portugal", "pt_PT", "ltr", "n > 1", "Portuguese (Portugal)", False),
    ("pt-rBR", "pt_BR", "ltr", "n > 1", "Portuguese (Brazil)", False),
    ("ptbr", "pt_BR", "ltr", "n > 1", "Portuguese (Brazil)", False),
    (
        "sr+latn",
        "sr_Latn",
        "ltr",
        "n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2",
        "Serbian (Latin script)",
        False,
    ),
    (
        "sr_RS@latin",
        "sr_Latn",
        "ltr",
        "n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2",
        "Serbian (Latin script)",
        False,
    ),
    (
        "sr-RS@latin",
        "sr_Latn",
        "ltr",
        "n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2",
        "Serbian (Latin script)",
        False,
    ),
    (
        "sr_RS_latin",
        "sr_Latn",
        "ltr",
        "n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2",
        "Serbian (Latin script)",
        False,
    ),
    (
        "en_CA_MyVariant",
        "en_CA@myvariant",
        "ltr",
        "n != 1",
        "English (Canada) (en_CA@myvariant)",
        True,
    ),
    ("en_CZ", "en_CZ", "ltr", "n != 1", "English (en_CZ)", True),
    ("zh_CN", "zh_Hans", "ltr", "0", "Chinese (Simplified Han script)", False),
    ("zh-CN", "zh_Hans", "ltr", "0", "Chinese (Simplified Han script)", False),
    ("zh_HANT", "zh_Hant", "ltr", "0", "Chinese (Traditional Han script)", False),
    ("zh-HANT", "zh_Hant", "ltr", "0", "Chinese (Traditional Han script)", False),
    (
        "zh-CN@test",
        "zh_CN@test",
        "ltr",
        "0",
        "Chinese (Simplified Han script) (zh_CN@test)",
        True,
    ),
    ("zh-rCN", "zh_Hans", "ltr", "0", "Chinese (Simplified Han script)", False),
    ("zh_rCN", "zh_Hans", "ltr", "0", "Chinese (Simplified Han script)", False),
    (
        "zh_HK",
        "zh_Hant_HK",
        "ltr",
        "0",
        "Chinese (Traditional Han script, Hong Kong)",
        False,
    ),
    (
        "zh_Hant-rHK",
        "zh_Hant_HK",
        "ltr",
        "0",
        "Chinese (Traditional Han script, Hong Kong)",
        False,
    ),
    (
        "ar",
        "ar",
        "rtl",
        "n==0 ? 0 : n==1 ? 1 : n==2 ? 2 : n%100>=3 && n%100<=10 ? 3 : n%100>=11 ? 4 : 5",
        "Arabic",
        False,
    ),
    (
        "ar_AA",
        "ar",
        "rtl",
        "n==0 ? 0 : n==1 ? 1 : n==2 ? 2 : n%100>=3 && n%100<=10 ? 3 : n%100>=11 ? 4 : 5",
        "Arabic",
        False,
    ),
    (
        "ar_XX",
        "ar_XX",
        "rtl",
        "n==0 ? 0 : n==1 ? 1 : n==2 ? 2 : n%100>=3 && n%100<=10 ? 3 : n%100>=11 ? 4 : 5",
        "Arabic (ar_XX)",
        True,
    ),
    ("xx", "xx", "ltr", "n != 1", "xx (generated) (xx)", True),
    ("nb_NO", NORWEGIAN_CODE, "ltr", "n != 1", "Norwegian Bokmål", False),
    ("nb-NO", NORWEGIAN_CODE, "ltr", "n != 1", "Norwegian Bokmål", False),
    ("nb", NORWEGIAN_CODE, "ltr", "n != 1", "Norwegian Bokmål", False),
    ("nono", NORWEGIAN_CODE, "ltr", "n != 1", "Norwegian Bokmål", False),
    (
        "b+zh+Hant+HK",
        "zh_Hant_HK",
        "ltr",
        "0",
        "Chinese (Traditional Han script, Hong Kong)",
        False,
    ),
    (
        "plPL",
        "pl",
        "ltr",
        "n==1 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2",
        "Polish",
        False,
    ),
)


# Constants for BasicLanguagesTest

# bit masks
BASE_FORM = 1
BASE_ALIAS = 1 << 1
BASE_VARIANT = 1 << 2

# combinations
BASE_LANGUAGE_ONLY = BASE_FORM
DEFAULT_VARIANT_ONLY = BASE_ALIAS
TWO_VARIANTS_ONLY = BASE_ALIAS | BASE_VARIANT
BASE_PLUS_VARIANT = BASE_FORM | BASE_VARIANT

TEST_LANGUAGE_GROUPS = (
    # We've got 'en' language and its variants like 'en_US' and 'en_GB' will not be present in the default list of basic languages
    ("en", None, "en_US", "en_GB", BASE_LANGUAGE_ONLY),
    # There is no standalone 'zh' language but rather 'zh_Hans' and 'zh_Hant' as UNDERSCORE_EXCEPTIONS
    ("zh", "zh_Hans", "zh_Hant", TWO_VARIANTS_ONLY),
    # The base language 'be' stands alongside 'be_Latn' as basic languages
    ("be", None, "be_Latn", BASE_PLUS_VARIANT),
    # Both the base language and a variant in UNDERSCORE_EXCEPTIONS as basic languages
    ("pt", None, "pt_BR", BASE_PLUS_VARIANT),
    # Norwegian Bokmål is currently being migrated from nb_NO to nb.
    (
        "nb",
        None if NORWEGIAN_CODE == "nb" else "nb_NO",
        "nb_NO" if NORWEGIAN_CODE == "nb" else None,
        BASE_LANGUAGE_ONLY if NORWEGIAN_CODE == "nb" else DEFAULT_VARIANT_ONLY,
    ),
    # We no longer have standalone 'yue' and 'nan' languages, so keep their aliases 'yue_Hant' and 'nan_Hant' in basic languages instead
    ("yue", "yue_Hant", "yue_Hans", DEFAULT_VARIANT_ONLY),
    ("nan", "nan_Hant", "nan_Latn", DEFAULT_VARIANT_ONLY),
)


class BasicLanguagesTest(TestCase):
    """Test for the default list of basic languages."""

    @staticmethod
    def check_presence(languages, reference=False):
        result = 0
        base_alias = None
        for i, lang in enumerate(languages):
            if lang is None:
                continue
            if reference:
                if i == 0:
                    check = lang in data.NO_CODE_LANGUAGES
                else:
                    if i == 1:
                        base_language = languages[0]
                        base_alias = ALIASES.get(base_language, None)
                    check = (
                        not result & BASE_FORM
                        if lang == base_alias
                        else lang in data.UNDERSCORE_EXCEPTIONS
                    )
            else:
                check = lang in data.BASIC_LANGUAGES
            result += check << i
        if reference:
            if base_alias is None or base_alias == languages[1]:
                return (result,)
            return result, base_alias, base_alias in data.BASIC_LANGUAGES
        return result

    @staticmethod
    def list_languages(bitset, languages):
        langs = []
        for i, lang in enumerate(languages):
            if bitset & 1 << i:
                langs.append(lang)
        return langs or None

    def get_friendly_result(self, result, expected, languages) -> str:
        return f"Expecting {self.list_languages(expected, languages)} but got {self.list_languages(result, languages)} in basic languages."

    def run_test(self, language_group, adaptive=None) -> None:
        *language_forms, expected = language_group
        result = self.check_presence(language_forms)
        if adaptive is not None and result != expected:
            base_language = language_forms[0]
            adapted, *base_alias = self.check_presence(language_forms, True)
            if adapted != expected:
                warnings.warn(
                    f"Unexpected results for '{base_language}' language group. Adapting test case to current language-data.",
                    stacklevel=1,
                )
                adaptive.append(base_language)
            if adapted == 0:
                self.skipTest(
                    f"Never mind. '{base_language}' is not present in the list of languages and no alias is found."
                )
            expected = adapted
            if not expected & BASE_FORM and base_alias:
                self.assertTrue(
                    base_alias[1],
                    f"There is no standalone '{base_language}' language and its alias '{base_alias[0]}' is not present in basic languages.",
                )
        self.assertEqual(
            result, expected, self.get_friendly_result(result, expected, language_forms)
        )

    def test_basic_languages(self) -> None:
        heads_up = []
        for i, lang in enumerate(TEST_LANGUAGE_GROUPS):
            with self.subTest(f"Testing the '{lang[0]}' language group", i=i):
                self.run_test(lang, heads_up)
        if heads_up:
            warnings.warn(
                f"Perhaps the test case needs to catch up with language-data for {heads_up}?",
                stacklevel=1,
            )


class LanguageTestSequenceMeta(type):
    # pylint: disable-next=redefined-builtin
    def __new__(mcs, name, bases, dict):  # ruff: ignore[builtin-parameter-shadowing]
        def gen_test(original, expected, direction, plural, name, create):
            def test(self) -> None:
                self.run_create(original, expected, direction, plural, name, create)

            return test

        for params in TEST_LANGUAGES:
            test_name = f"test_create_{params[0].replace('@', '___').replace('+', '_').replace('-', '__')}"
            if test_name in dict:
                msg = f"Duplicate test: {params[0]}, mapped to {test_name}"
                raise ValueError(msg)
            dict[test_name] = gen_test(*params)

        return type.__new__(mcs, name, bases, dict)


class LanguageCodeValidationTest(SimpleTestCase):
    def test_language_data_codes_are_valid(self) -> None:
        for code, name, _nplurals, _plural_formula in LANGUAGES:
            with self.subTest(code=code):
                Language(code=code, name=name, direction="ltr").full_clean(
                    validate_unique=False
                )

    def test_language_code_rejects_unsafe_values(self) -> None:
        for code in ("en US", "en/US", "en:US", "@en", "en@"):
            with self.subTest(code=code), self.assertRaises(ValidationError):
                Language(code=code, name="Test", direction="ltr").full_clean(
                    validate_unique=False
                )


class LanguageChoicesTest(SimpleTestCase):
    def test_language_codes_are_ordered_by_displayed_name(self) -> None:
        languages = [
            Language(code="cs", name="Czech"),
            Language(code="de", name="German"),
        ]
        translated_names = {"Czech": "Zulu label", "German": "Alpha label"}
        with patch(
            "weblate.lang.models.gettext", side_effect=translated_names.__getitem__
        ):
            self.assertEqual(
                get_language_code_choices(languages),
                [("de", "Alpha label (de)"), ("cs", "Zulu label (cs)")],
            )


class LanguagesTest(BaseTestCase, metaclass=LanguageTestSequenceMeta):
    def test_auto_create_rejects_invalid_code(self) -> None:
        count = Language.objects.count()

        for invalid_code in ("../../../../tmp/pwn", "z" * 51):
            for create in (False, True):
                with (
                    self.subTest(code=invalid_code, create=create),
                    self.assertRaises(ValidationError),
                ):
                    Language.objects.auto_create(invalid_code, create=create)
            with self.subTest(code=invalid_code), self.assertRaises(ValidationError):
                Language.objects.auto_get_or_create(invalid_code)

        self.assertEqual(Language.objects.count(), count)

    def test_auto_create_accepts_maximum_code_length(self) -> None:
        code = "z" * 50
        language = Language.objects.auto_create(code, create=False)
        self.assertEqual(language.code, code)
        self.assertIsNone(language.pk)

    def run_create(self, original, expected, direction, plural, name, create) -> None:
        """Test that auto create correctly handles languages."""
        # Lookup language
        lang = Language.objects.auto_get_or_create(original, create=False)
        self.assertEqual(
            create,
            not bool(lang.pk),
            f"Could not assert creation for {original}: {create}",
        )
        # Create language
        lang = Language.objects.auto_get_or_create(original)
        # Check language code
        self.assertEqual(
            lang.code, expected, f"Invalid code for {original}: {lang.code}"
        )
        # Check direction
        self.assertEqual(lang.direction, direction, f"Invalid direction for {original}")
        # Check plurals
        plural_obj = lang.plural_set.get(source=Plural.SOURCE_DEFAULT)
        self.assertEqual(
            plural_obj.formula,
            plural,
            f"Invalid plural for {original} "
            f"(expected {plural}, got {plural_obj.formula})",
        )
        # Check whether html contains both language code and direction
        self.assertIn(direction, lang.get_html())
        self.assertIn(expected, lang.get_html())
        # Check name
        self.assertEqual(str(lang), name)

    def test_private_use(self, code="de-x-a123", expected="de-x-a123") -> None:
        lang = Language.objects.auto_get_or_create(code, create=False)
        self.assertEqual(lang.code, expected)
        Language.objects.create(name="Test", code=code)
        lang = Language.objects.auto_get_or_create(code, create=False)
        self.assertEqual(lang.code, code)

    def test_private_country(self) -> None:
        self.test_private_use("en-US-x-twain", "en_US-x-twain")

    def test_private_fuzzy_get(self) -> None:
        Language.objects.auto_get_or_create("cs_FOO")
        self.run_create(
            "czech", "cs", "ltr", "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2", "Czech", False
        )

    def test_dan(self) -> None:
        """Test that aliases have higher priority than language names."""
        language = Language.objects.auto_get_or_create("dan")
        self.assertEqual(language.code, "da")

    def test_chinese_fuzzy_get(self) -> None:
        """Test handling of manually created zh_CN language."""
        language = Language.objects.create(code="zh_CN", name="Chinese")
        language.plural_set.create(
            number=0,
            formula="0",
            source=Plural.SOURCE_DEFAULT,
        )
        self.run_create("zh-rCN", "zh_CN", "ltr", "0", "Chinese (zh_CN)", False)

    def test_case_sensitive_fuzzy_get(self) -> None:
        """Test handling of manually created zh-TW, zh-TW and zh_TW languages."""
        language = Language.objects.create(code="zh_TW", name="Chinese (Taiwan)")
        language.plural_set.create(
            number=0,
            formula="0",
            source=Plural.SOURCE_DEFAULT,
        )
        self.run_create("zh_TW", "zh_TW", "ltr", "0", "Chinese (Taiwan) (zh_TW)", False)
        language = Language.objects.create(code="zh-TW", name="Chinese Taiwan")
        language.plural_set.create(
            number=0,
            formula="0",
            source=Plural.SOURCE_DEFAULT,
        )
        self.run_create("zh-TW", "zh-TW", "ltr", "0", "Chinese Taiwan (zh-TW)", False)
        language = Language.objects.create(code="zh-tw", name="Traditional Chinese")
        language.plural_set.create(
            number=0,
            formula="0",
            source=Plural.SOURCE_DEFAULT,
        )
        self.run_create(
            "zh-tw", "zh-tw", "ltr", "0", "Traditional Chinese (zh-tw)", False
        )

    def test_fuzzy_get_strict_cache(self) -> None:
        cache = Language.objects.build_fuzzy_get_cache()

        with self.assertNumQueries(0):
            first = Language.objects.fuzzy_get_strict("cs", cache=cache)
        with self.assertNumQueries(0):
            second = Language.objects.fuzzy_get_strict("cs", cache=cache)

        self.assertIsNotNone(first)
        self.assertEqual(first, second)

        with self.assertNumQueries(0):
            self.assertIsNone(
                Language.objects.fuzzy_get_strict("unknown-code", cache=cache)
            )


class CommandTest(BaseTestCase):
    """Test for management commands."""

    def test_setuplang(self) -> None:
        call_command("setuplang")
        self.assertTrue(Language.objects.exists())
        with CaptureQueriesContext(connection) as queries:
            call_command("setuplang")
        self.assertLessEqual(len(queries), 3)
        for query in queries:
            self.assertFalse(
                query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
            )

    def test_setuplang_noupdate(self) -> None:
        call_command("setuplang", update=False)
        self.assertTrue(Language.objects.exists())

    def check_list(self, **kwargs) -> None:
        output = StringIO()
        call_command("list_languages", "cs", stdout=output, **kwargs)
        self.assertIn("Czech", output.getvalue())

    def test_list_languages(self) -> None:
        self.check_list()

    def test_list_languages_lower(self) -> None:
        self.check_list(lower=True)

    def test_move_language(self) -> None:
        Language.objects.auto_create("cs_CZ")
        call_command("move_language", "cs_CZ", "cs")


class VerifyPluralsTest(TestCase):
    """In database plural form verification."""

    @staticmethod
    def all_data():
        return chain(LANGUAGES, EXTRAPLURALS, CLDRPLURALS)

    def test_valid(self) -> None:
        """Validate that we can name all plural formulas."""
        for code, _name, _nplurals, plural_formula in self.all_data():
            self.assertNotEqual(
                get_plural_type(code.replace("_", "-").split("-")[0], plural_formula),
                data.PLURAL_UNKNOWN,
                f"Can not guess plural type for {code}: {plural_formula}",
            )

    def test_with_zero(self) -> None:
        for _code, _name, _nplurals, plural_formula in CLDRPLURALS:
            self.assertIn(plural_formula, data.FORMULA_WITH_ZERO)
            with_zero = data.FORMULA_WITH_ZERO[plural_formula]
            c2py(with_zero)

    def test_formula(self) -> None:
        """Validate that all formulas can be parsed by gettext."""
        # Verify we get an error on invalid syntax
        with self.assertRaises((SyntaxError, ValueError)):
            c2py("n==0 ? 1 2")
        for code, _name, nplurals, plural_formula in self.all_data():
            # Validate plurals can be parsed
            plural = c2py(plural_formula)
            # Get maximal plural
            calculated = max(plural(x) for x in range(200)) + 1
            # Check it matches ours
            self.assertEqual(
                calculated,
                nplurals,
                f"Invalid nplurals for {code}: calculated={calculated} (number={nplurals}, formula={plural_formula})",
            )


class LanguagesViewTest(FixtureTestCase):
    def create_language_projects(self, count: int) -> list[Project]:
        projects = Project.objects.bulk_create(
            Project(name=f"Workflow {index:02}", slug=f"workflow-{index}")
            for index in range(count)
        )
        # Listing fixtures need translation metadata, without repositories or units.
        components = Component.objects.bulk_create(
            Component(
                project=project,
                name="Workflow",
                slug="workflow",
                source_language=self.component.source_language,
            )
            for project in projects
        )
        Translation.objects.bulk_create(
            Translation(
                component=component,
                language=self.translation.language,
                plural=self.translation.plural,
                language_code=self.translation.language_code,
                filename="cs.po",
            )
            for component in components
        )
        return projects

    def test_language_preloads_workflow_settings(self) -> None:
        projects = self.create_language_projects(3)
        language = self.translation.language
        local = WorkflowSetting.objects.create(
            project=projects[0], language=language, translation_review=False
        )
        url = reverse("show_language", kwargs={"lang": language.code})

        for authenticated in (True, False):
            if not authenticated:
                self.client.logout()
            for site_wide in (False, True):
                with self.subTest(authenticated=authenticated, site_wide=site_wide):
                    fallback = (
                        WorkflowSetting.objects.create(language=language)
                        if site_wide
                        else None
                    )
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get(url)

                    self.assertEqual(response.status_code, 200)
                    workflow_queries = [
                        query
                        for query in queries
                        if query["sql"].startswith(
                            'SELECT "trans_workflowsetting"."id"'
                        )
                    ]
                    self.assertEqual(
                        len(workflow_queries),
                        1,
                        "\n".join(query["sql"] for query in workflow_queries),
                    )
                    wrappers = {
                        item.project.pk: item
                        for item in response.context["project_languages"]
                    }
                    with self.assertNumQueries(0):
                        self.assertEqual(
                            wrappers[projects[0].pk].workflow_settings, local
                        )
                        for project in projects[1:]:
                            self.assertEqual(
                                wrappers[project.pk].workflow_settings, fallback
                            )
                    if fallback is not None:
                        fallback.delete()

    def test_language_preloads_only_displayed_projects(self) -> None:
        self.create_language_projects(11)
        language = self.translation.language
        WorkflowSetting.objects.bulk_create(
            WorkflowSetting(project=project, language=language)
            for project in Project.objects.filter(slug__startswith="workflow-")
        )
        for page in (1, 2):
            with self.subTest(page=page):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(
                        reverse("show_language", kwargs={"lang": language.code}),
                        {"limit": 10, "page": page},
                    )
                self.assertEqual(response.status_code, 200)
                wrappers = response.context["project_languages"]
                displayed = {item.project.pk for item in wrappers}
                workflow_queries = [
                    query
                    for query in queries
                    if query["sql"].startswith('SELECT "trans_workflowsetting"."id"')
                ]
                self.assertEqual(len(workflow_queries), 1)
                project_ids = ", ".join(str(item.project.pk) for item in wrappers)
                self.assertIn(
                    f'"project_id" IN ({project_ids})', workflow_queries[0]["sql"]
                )
                with self.assertNumQueries(0):
                    self.assertEqual(
                        {
                            item.workflow_settings.project_id
                            for item in wrappers
                            if item.workflow_settings is not None
                        },
                        displayed - {self.project.pk},
                    )

    def test_languages(self) -> None:
        response = self.client.get(reverse("languages"))
        self.assertContains(response, "Czech")

    def test_languages_sortable(self) -> None:
        """Client-side sorting must stay enabled for non-paginated listings."""
        response = self.client.get(reverse("languages"))
        self.assertContains(response, "sort table progress-table autocolspan")

    def test_language(self) -> None:
        response = self.client.get(reverse("show_language", kwargs={"lang": "cs"}))
        self.assertContains(response, "Czech")
        self.assertContains(response, "test/test")

    def test_language_br(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("show_language", kwargs={"lang": "br"}))
        self.assertContains(response, "Breton")
        self.assertFalse(response.context["project_languages"])
        self.assertFalse(
            any('"trans_workflowsetting"' in query["sql"] for query in queries)
        )
        # Example is listed
        self.assertContains(response, "1000000")

    def test_project_language(self) -> None:
        response = self.client.get(
            reverse(
                "project-language-redirect", kwargs={"lang": "cs", "project": "test"}
            ),
            follow=True,
        )
        self.assertRedirects(
            response,
            reverse("show", kwargs={"path": ["test", "-", "cs"]}),
            status_code=301,
        )
        self.assertContains(response, "Czech")
        self.assertContains(response, "/projects/test/test/cs/")

    def test_language_redirect(self) -> None:
        response = self.client.get(reverse("show_language", kwargs={"lang": "cs_CZ"}))
        self.assertRedirects(response, reverse("show_language", kwargs={"lang": "cs"}))

    def test_language_nonexisting(self) -> None:
        response = self.client.get(
            reverse("show_language", kwargs={"lang": "nonexisting"})
        )
        self.assertEqual(response.status_code, 404)

    def test_add(self) -> None:
        response = self.client.get(reverse("create-language"))
        self.assertEqual(response.status_code, 302)
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("create-language"))
        self.assertEqual(response.status_code, 200)
        response = self.client.post(reverse("create-language"), {"code": "x"})
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("create-language"),
            {
                "code": "xx",
                "name": "XX",
                "direction": "ltr",
                "number": "2",
                "formula": "n != 1",
                "population": 10,
            },
        )
        self.assertRedirects(response, reverse("show_language", kwargs={"lang": "xx"}))

    def test_delete(self) -> None:
        response = self.client.post(reverse("show_language", kwargs={"lang": "br"}))
        self.assertEqual(response.status_code, 200)
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(reverse("show_language", kwargs={"lang": "cs"}))
        self.assertEqual(response.status_code, 200)
        response = self.client.post(reverse("show_language", kwargs={"lang": "br"}))
        self.assertRedirects(response, reverse("languages"))

    def test_delete_last_limit_language(self) -> None:
        custom = Language.objects.create(code="new_lang", name="New Language")
        invitation = Invitation.objects.create(
            author=self.user,
            user=self.anotheruser,
            group=Group.objects.get(name="Users"),
        )
        invitation.limit_languages.add(custom)
        url = reverse("show_language", kwargs={"lang": custom.code})
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(url)
        self.assertContains(response, "Remove the language from team member")
        response = self.client.post(
            reverse("admin:lang_language_delete", args=(custom.pk,)),
            {"post": "yes"},
            follow=True,
        )
        self.assertContains(response, "Remove the language from team member")
        output = StringIO()
        call_command("cleanup_languages", delete=True, stdout=output, stderr=output)
        self.assertIn("Remove the language from team member", output.getvalue())
        self.assertCountEqual(invitation.limit_languages.all(), [custom])

        # Removing all languages of a limit at once would lift it as well
        breton = Language.objects.get(code="br")
        invitation.limit_languages.add(breton)
        with self.assertRaises(ValidationError), transaction.atomic():
            Language.objects.filter(code__in=("new_lang", "br")).delete()
        self.assertEqual(invitation.limit_languages.count(), 2)

        response = self.client.post(url)
        self.assertRedirects(response, reverse("languages"))
        self.assertCountEqual(invitation.limit_languages.all(), [breton])

    def test_edit(self) -> None:
        language = Language.objects.get(code="cs")
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("edit-language", kwargs={"pk": language.pk}),
            {
                "code": "xx",
                "name": "XX",
                "direction": "ltr",
                "population": 10,
                "workflow-suggestion_autoaccept": 0,
            },
        )
        self.assertRedirects(response, reverse("show_language", kwargs={"lang": "xx"}))

    def test_edit_workflow(self) -> None:
        language = Language.objects.get(code="cs")
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("edit-language", kwargs={"pk": language.pk}),
            {
                "code": "xx",
                "name": "XX",
                "direction": "ltr",
                "population": 10,
                "workflow-enable": 1,
                "workflow-restrict_direct_editing": 1,
                "workflow-translation_review": 1,
                "workflow-suggestion_autoaccept": 0,
            },
        )
        self.assertRedirects(response, reverse("show_language", kwargs={"lang": "xx"}))
        workflow_settings = language.workflowsetting_set.get()
        self.assertTrue(workflow_settings.restrict_direct_editing)
        response = self.client.post(
            reverse("edit-language", kwargs={"pk": language.pk}),
            {
                "code": "xx",
                "name": "XX",
                "direction": "ltr",
                "population": 10,
                "workflow-translation_review": 1,
                "workflow-suggestion_autoaccept": 0,
            },
        )
        self.assertRedirects(response, reverse("show_language", kwargs={"lang": "xx"}))
        self.assertFalse(language.workflowsetting_set.exists())

    def test_edit_plural(self) -> None:
        language = Language.objects.get(code="cs")
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(
            reverse("edit-plural", kwargs={"pk": language.plural.pk}),
            {"number": "2", "formula": "n != 1"},
        )
        self.assertRedirects(
            response, f"{reverse('show_language', kwargs={'lang': 'cs'})}#information"
        )


class PluralsCompareTest(TestCase):
    def test_match(self) -> None:
        plural = Plural.objects.get(language__code="cs", source=Plural.SOURCE_DEFAULT)
        self.assertTrue(plural.same_plural(plural.number, plural.formula))

    def test_formula(self) -> None:
        plural = Plural.objects.get(language__code="pt", source=Plural.SOURCE_DEFAULT)
        self.assertFalse(plural.same_plural(2, "(n != 1)"))

    def test_different_formula(self) -> None:
        plural = Plural.objects.get(language__code="pt", source=Plural.SOURCE_DEFAULT)
        self.assertTrue(plural.same_plural(2, "(n > 1)"))

    def test_different_count(self) -> None:
        plural = Plural.objects.get(language__code="lt", source=Plural.SOURCE_DEFAULT)
        self.assertFalse(
            plural.same_plural(
                4,
                "(n%10==1 ? 0 : n%10==1 && n%100!=11 ? 1 : n %10>=2 && (n%100<10 || n%100>=20) ? 2 : 3)",
            )
        )

    def test_invalid(self) -> None:
        plural = Plural.objects.get(language__code="lt", source=Plural.SOURCE_DEFAULT)
        self.assertFalse(plural.same_plural(1, "bogus"))


class PluralTest(BaseTestCase):
    def test_examples(self) -> None:
        plural = Plural(number=2, formula="n!=1")
        self.assertEqual(
            plural.examples,
            {0: ["1"], 1: ["0", "2", "3", "4", "5", "6", "7", "8", "9", "10", "…"]},
        )

    def test_plurals(self) -> None:
        """Test whether plural form is correctly calculated."""
        plural = Plural.objects.get(language__code="cs", source=Plural.SOURCE_DEFAULT)
        self.assertEqual(
            plural.plural_form,
            "nplurals=3; plural=(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2;",
        )

    def test_plural_names(self) -> None:
        plural = Plural.objects.get(language__code="cs", source=Plural.SOURCE_DEFAULT)
        self.assertEqual(plural.get_plural_name(0), "One")
        self.assertEqual(plural.get_plural_name(1), "Few")
        self.assertEqual(plural.get_plural_name(2), "Many")

    def test_plural_names_invalid(self) -> None:
        plural = Plural.objects.get(language__code="cs", source=Plural.SOURCE_DEFAULT)
        plural.type = -1
        self.assertEqual(plural.get_plural_name(0), "Singular")
        self.assertEqual(plural.get_plural_name(1), "Plural")
        self.assertEqual(plural.get_plural_name(2), "Plural form 2")

    def test_plural_display_examples(self) -> None:
        plural = Plural.objects.get(language__code="cs", source=Plural.SOURCE_DEFAULT)
        self.assertEqual(plural.display_examples[0], ["1"])
        self.assertEqual(plural.display_examples[1], ["2–4"])
        self.assertEqual(plural.display_examples[2][:2], ["0", "5–99"])

    def test_latvian_display_examples(self) -> None:
        plural = Plural.objects.get(language__code="lv", source=Plural.SOURCE_DEFAULT)
        self.assertEqual(
            plural.format_plural_examples(0),
            "0, 10–20, 30, 40, 50, 60, 100, 1000, 10000, 100000, 1000000, …",
        )
        gettext_plural = Plural.objects.get(
            language__code="lv",
            source=Plural.SOURCE_GETTEXT,
            formula="n%10==1 && n%100!=11 ? 0 : n != 0 ? 1 : 2",
        )
        self.assertEqual(gettext_plural.display_examples[2], ["0"])

    def test_arabic_display_examples(self) -> None:
        plural = Plural.objects.get(language__code="ar", source=Plural.SOURCE_DEFAULT)
        self.assertEqual(plural.display_examples[4], ["11–99", "111", "1011", "…"])
        self.assertEqual(
            plural.display_examples[5],
            [
                "100–102",
                "200–202",
                "300–302",
                "400–402",
                "1000–1002",
                "10000",
                "100000",
                "1000000",
                "…",
            ],
        )

    def test_breton_display_examples(self) -> None:
        plural = Plural.objects.get(language__code="br", source=Plural.SOURCE_DEFAULT)
        self.assertEqual(
            plural.display_examples[3],
            ["1000000", "2000000", "3000000", "4000000", "…"],
        )

    def test_sparse_display_examples(self) -> None:
        plural = Plural(number=3, formula="n==10000 || n==11000 || n==12345678 ? 1 : 0")
        self.assertEqual(plural.display_examples[1], ["10000", "11000", "12345678"])
        self.assertEqual(plural.format_plural_examples(2), "")

        info = render_to_string("snippets/plural.html", {"plural": plural})
        self.assertInHTML(
            '<bdi class="plural-examples" dir="ltr">10000, 11000, 12345678</bdi>',
            info,
        )
        self.assertIn("No integer examples found", info)

    def test_display_examples_skip_invalid_supplemental_counts(self) -> None:
        plural = Plural(
            number=2,
            formula="n > 2000000 && n % 1000000 == 0 ? 1 / (n % 1000000) : n != 1",
        )
        self.assertEqual(plural.display_examples[0], ["1"])

    def test_plural_type(self) -> None:
        language = Language.objects.get(code="cs")
        plural = Plural.objects.create(
            language=language,
            number=3,
            formula=(
                "(n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2)"
            ),
            source=Plural.SOURCE_GETTEXT,
        )
        self.assertEqual(plural.type, data.PLURAL_ONE_FEW_MANY)

    def test_validate_plural_formula_range(self) -> None:
        plural = Plural(
            language=Language.objects.get(code="cs"), number=2, formula="n != 1"
        )
        plural.full_clean()

    def test_validate_plural_formula_range_above(self) -> None:
        plural = Plural(language=Language.objects.get(code="cs"), number=2, formula="2")
        with self.assertRaises(ValidationError) as error:
            plural.full_clean()
        self.assertIn("formula", error.exception.message_dict)

    def test_validate_plural_formula_range_below(self) -> None:
        plural = Plural(
            language=Language.objects.get(code="cs"), number=2, formula="(0-1)"
        )
        with self.assertRaises(ValidationError) as error:
            plural.full_clean()
        self.assertIn("formula", error.exception.message_dict)

    def test_validate_plural_formula_range_examples_tail(self) -> None:
        plural = Plural(
            language=Language.objects.get(code="cs"),
            number=2,
            formula="n == 2000000 ? 2 : 0",
        )
        with self.assertRaises(ValidationError) as error:
            plural.full_clean()
        self.assertIn("formula", error.exception.message_dict)

    def test_validate_plural_formula_range_skipped_constant(self) -> None:
        plural = Plural(
            language=Language.objects.get(code="cs"),
            number=2,
            formula="n == 10001 ? 2 : 0",
        )
        with self.assertRaises(ValidationError) as error:
            plural.full_clean()
        self.assertIn("formula", error.exception.message_dict)

    def test_validate_plural_formula_evaluation_error(self) -> None:
        plural = Plural(
            language=Language.objects.get(code="cs"), number=2, formula="n/0"
        )
        with self.assertRaises(ValidationError) as error:
            plural.full_clean()
        self.assertIn("count 0", error.exception.message_dict["formula"][0])

    def test_definitions(self) -> None:
        """Verify consistency of plural definitions."""
        plurals = [x[1] for x in data.PLURAL_MAPPINGS]
        choices = [x[0] for x in Plural.PLURAL_CHOICES]
        for plural in plurals:
            self.assertIn(plural, choices)
            self.assertIn(plural, data.PLURAL_NAMES)

    def test_parse(self) -> None:
        self.assertEqual(
            Plural.parse_plural_forms("nplurals=2; plural=(n == 1) ? 0 : 1;"),
            (2, "(n == 1) ? 0 : 1"),
        )

    def test_parse_upper_limit(self) -> None:
        self.assertEqual(
            Plural.parse_plural_forms(f"nplurals={PLURAL_COUNT_MAX}; plural=0;"),
            (PLURAL_COUNT_MAX, "0"),
        )

    def test_parse_too_many(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms(f"nplurals={PLURAL_COUNT_MAX + 1}; plural=0;")

    def test_parse_out_of_range(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms("nplurals=2; plural=2;")

    def test_parse_negative(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms("nplurals=2; plural=(0-1);")

    def test_parse_out_of_range_examples_tail(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms("nplurals=2; plural=n == 2000000 ? 2 : 0;")

    def test_parse_out_of_range_skipped_constant(self) -> None:
        with self.assertRaisesRegex(ValueError, "10001"):
            Plural.parse_plural_forms("nplurals=2; plural=n == 10001 ? 2 : 0;")

    def test_parse_evaluation_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "count 0"):
            Plural.parse_plural_forms("nplurals=2; plural=n/0;")

    def test_parse_empty(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms("")

    def test_parse_partial(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms("nplurals=2")

    def test_parse_invalid(self) -> None:
        with self.assertRaises(ValueError):
            Plural.parse_plural_forms("nplurals=0; plural=(n == 1) ? 0 : 1;")

    def test_preference_cldr_existing(self) -> None:
        language = Language.objects.get(code="es")
        self.assertTrue(language.plural_set.filter(source=Plural.SOURCE_CLDR))
        plural = language.plural_set.get_by_preference(language, (Plural.SOURCE_CLDR,))
        self.assertEqual(plural.source, Plural.SOURCE_CLDR)
        self.assertEqual(plural.language, language)

    def test_preference_cldr_base(self) -> None:
        language = Language.objects.auto_get_or_create(code="es_ZZ")
        self.assertFalse(language.plural_set.filter(source=Plural.SOURCE_CLDR))
        plural = language.plural_set.get_by_preference(language, (Plural.SOURCE_CLDR,))
        self.assertEqual(plural.source, Plural.SOURCE_CLDR)
        self.assertEqual(plural.language, language)
        self.assertTrue(language.plural_set.filter(source=Plural.SOURCE_CLDR))

        # Modify the created plural
        plural.formula = "0"
        plural.save()

        # Test that it will be replaced upon migration
        logs: list[str] = []
        Language.objects.setup(update=True, logger=logs.append)
        self.assertEqual(
            logs,
            [
                "Created plural (n == 1) ? 0 : ((n != 0 && n % 1000000 == 0) ? 1 : 2) for language es_ZZ",
                "Removing extra 1 plural(s) for language es_ZZ (source=4)!",
            ],
        )

        # Verify that only correct plural is now there
        self.assertFalse(
            language.plural_set.filter(source=Plural.SOURCE_CLDR, formula="0")
        )
        self.assertTrue(language.plural_set.filter(source=Plural.SOURCE_CLDR))


class PluralMapperTestCase(FixtureComponentTestCase):
    def test_cpp_plural_mapping_preserves_escaped_count_literals(self) -> None:
        for flag in ("cpp-format", "c++-format"):
            for escaped_name in ("{{count}}", "{{number}}", "{{num}}", "{{n}}"):
                for field in ("{}", "{:d}", "{0}", "{0:d}"):
                    with self.subTest(
                        flag=flag, escaped_name=escaped_name, field=field
                    ):
                        singular = f"Use {escaped_name} for {field} item"
                        plural = f"Use {escaped_name} for {field} items"
                        sources = [singular, plural]
                        unit = make_unit(
                            code="ar",
                            flags=flag,
                            source=sources,
                            target=["target"] * 6,
                        )
                        mapper = PluralMapper(
                            unit.translation.component.source_language.plural,
                            unit.translation.plural,
                        )
                        mapper.map_units([unit], None)
                        with self.subTest(result="mapping"):
                            self.assertEqual(
                                unit.plural_map,
                                [plural, singular, plural, plural, plural, plural],
                            )
                        with self.subTest(result="cpp_format"):
                            self.assertFalse(
                                CHECKS["cpp_format"].check_target(
                                    sources, unit.plural_map, unit
                                )
                            )

    def test_cpp_plural_mapping_preserves_numeric_fields_and_neutral_literals(
        self,
    ) -> None:
        for flag in ("cpp-format", "c++-format"):
            for literal in ("plain text", "{{}}", "{{label}}"):
                for field in ("{}", "{:d}", "{0}", "{0:d}"):
                    with self.subTest(flag=flag, literal=literal, field=field):
                        singular = f"Use {literal} for {field} item"
                        plural = f"Use {literal} for {field} items"
                        sources = [singular, plural]
                        unit = make_unit(
                            code="ar",
                            flags=flag,
                            source=sources,
                            target=["target"] * 6,
                        )
                        mapper = PluralMapper(
                            unit.translation.component.source_language.plural,
                            unit.translation.plural,
                        )
                        mapper.map_units([unit], None)
                        self.assertEqual(
                            unit.plural_map,
                            [plural, singular, plural, plural, plural, plural],
                        )
                        self.assertFalse(
                            CHECKS["cpp_format"].check_target(
                                sources, unit.plural_map, unit
                            )
                        )

    def test_python_plural_mapping_interpolates_named_counts(self) -> None:
        for placeholder in ("{count}", "{number}", "{num}", "{n}"):
            with self.subTest(placeholder=placeholder):
                singular = f"{placeholder} item"
                plural = f"{placeholder} items"
                unit = make_unit(
                    code="ar",
                    flags="python-brace-format",
                    source=[singular, plural],
                    target=["target"] * 6,
                )
                mapper = PluralMapper(
                    unit.translation.component.source_language.plural,
                    unit.translation.plural,
                )
                mapper.map_units([unit], None)
                self.assertEqual(
                    unit.plural_map,
                    ["0 items", singular, "2 items", plural, plural, plural],
                )

    def test_english_extended_plurals(self) -> None:
        english = Language.objects.get(code="en")
        unit = Unit.objects.get(
            translation__language=english, id_hash=2097404709965985808
        )
        singular, plural = unit.get_source_plurals()
        for code, expected in (
            ("ar", [plural, singular, plural, plural, plural, plural]),
            ("he", [singular, plural, plural, plural]),
            ("mt", [singular, plural, plural, plural]),
            ("ru", [plural, plural, plural]),
            ("uk", [plural, plural, plural]),
            ("hr", [plural, plural, plural]),
            ("sr", [plural, plural, plural]),
            ("lt", [plural, plural, plural]),
            ("is", [plural, plural]),
        ):
            with self.subTest(language=code):
                target = Language.objects.get(code=code)
                mapper = PluralMapper(english.plural, target.plural)
                self.assertEqual(mapper.map(unit), expected)

    def test_ambiguous_plural_mapping(self) -> None:
        czech = Language.objects.get(code="cs")
        russian = Language.objects.get(code="ru")
        mapper = PluralMapper(czech.plural, russian.plural)
        # Russian few includes both Czech few (2) and other (22). Neither
        # source form alone covers it, even though display examples suggest so.
        self.assertEqual(mapper.target_map, ((2, None), (None, None), (-1, None)))

    def test_rare_plural_mapping(self) -> None:
        source = Plural(number=3, formula="n == 1 ? 0 : n >= 1000000 ? 1 : 2")
        target = Plural(number=3, formula="n == 1 ? 0 : n >= 1500001 ? 1 : 2")
        # The target threshold is outside the dense example range and between
        # its sparse samples. It still overlaps only source form 1.
        self.assertEqual(
            PluralMapper(source, target).target_map,
            ((0, None), (1, None), (-1, None)),
        )

    def test_custom_singleton_plural_mapping(self) -> None:
        source = Plural(number=2, formula="n != 2500001")
        target = Plural(number=3, formula="n == 2500001 ? 0 : n == 2500002 ? 1 : 2")
        self.assertEqual(
            PluralMapper(source, target).target_map,
            ((0, None), (1, 2500002), (-1, None)),
        )

    def test_rare_plural_difference(self) -> None:
        source = Plural(number=2, formula="n != 1")
        target = Plural(number=2, formula="n != 1 && n != 2500001")
        mapper = PluralMapper(source, target)
        self.assertFalse(mapper.same_plurals)
        self.assertEqual(mapper.target_map, ((1, None), (-1, None)))
        self.assertTrue(PluralMapper(target, target).same_plurals)

    def test_plural_count_cache_key(self) -> None:
        source = Plural(number=2, formula="n != 1")
        target = Plural(number=2, formula="n != 1")
        extended = Plural(number=3, formula="n != 1")
        original_mapper = PluralMapper(source, target)
        extended_mapper = PluralMapper(source, extended)
        self.assertIsNot(original_mapper, extended_mapper)
        self.assertTrue(original_mapper.same_plurals)
        self.assertFalse(extended_mapper.same_plurals)
        self.assertEqual(len(extended_mapper.target_map), 3)

    def test_english_czech(self) -> None:
        english = Language.objects.get(code="en")
        czech = Language.objects.get(code="cs")
        mapper = PluralMapper(english.plural, czech.plural)
        self.assertEqual(mapper.target_map, ((0, None), (1, None), (-1, None)))
        unit = Unit.objects.get(
            translation__language=english, id_hash=2097404709965985808
        )
        self.assertEqual(
            mapper.map(unit),
            [
                "Orangutan has %d banana.\n",
                "Orangutan has %d bananas.\n",
                "Orangutan has %d bananas.\n",
            ],
        )

    def test_czech_german(self) -> None:
        german = Language.objects.get(code="de")
        czech = Language.objects.get(code="cs")
        mapper = PluralMapper(czech.plural, german.plural)
        self.assertEqual(mapper.target_map, ((0, None), (-1, None)))
        unit = Unit.objects.get(
            translation__language=czech, id_hash=2097404709965985808
        )
        unit.translate(
            get_test_actor(self),
            ["one\n", "few\n", "other\n"],
            STATE_TRANSLATED,
        )
        unit = Unit.objects.get(
            translation__language=german, id_hash=2097404709965985808
        )
        others = mapper.get_other_units([unit], czech)
        self.assertIn(2097404709965985808, others)
        other = others[2097404709965985808]
        self.assertEqual(
            mapper.map(unit, other),
            ["one\n", "other\n"],
        )

    def test_russian_english(self) -> None:
        russian = Language.objects.get(code="ru")
        english = Language.objects.get(code="en")
        mapper = PluralMapper(russian.plural, english.plural)
        self.assertEqual(mapper.target_map, ((0, 1), (-1, None)))
        # Use English here to test incomplete plural set in the source string
        unit = Unit.objects.get(
            translation__language=english, id_hash=2097404709965985808
        )
        self.assertEqual(
            mapper.map(unit),
            ["Orangutan has %d banana.\n", "Orangutan has %d bananas.\n"],
        )

    def test_russian_english_interpolate(self) -> None:
        russian = Language.objects.get(code="ru")
        english = Language.objects.get(code="en")
        mapper = PluralMapper(russian.plural, english.plural)
        self.assertEqual(mapper.target_map, ((0, 1), (-1, None)))
        # Use English here to test incomplete plural set in the source string
        unit = Unit.objects.get(
            translation__language=english, id_hash=2097404709965985808
        )
        unit.extra_flags = "python-brace-format"
        unit.source = unit.source.replace("%d", "{count}")
        self.assertEqual(
            mapper.map(unit),
            ["Orangutan has 1 banana.\n", "Orangutan has {count} bananas.\n"],
        )

    def test_russian_english_interpolate_double(self) -> None:
        russian = Language.objects.get(code="ru")
        english = Language.objects.get(code="en")
        mapper = PluralMapper(russian.plural, english.plural)
        self.assertEqual(mapper.target_map, ((0, 1), (-1, None)))
        # Use English here to test incomplete plural set in the source string
        unit = Unit.objects.get(
            translation__language=english, id_hash=2097404709965985808
        )
        unit.extra_flags = "python-brace-format"
        unit.source = unit.source.replace("%d", "{count} {count}")
        self.assertEqual(
            mapper.map(unit),
            [
                "Orangutan has {count} {count} banana.\n",
                "Orangutan has {count} {count} bananas.\n",
            ],
        )

    def test_russian_english_interpolate_missing(self) -> None:
        russian = Language.objects.get(code="ru")
        english = Language.objects.get(code="en")
        mapper = PluralMapper(russian.plural, english.plural)
        self.assertEqual(mapper.target_map, ((0, 1), (-1, None)))
        unit = Unit.objects.get(
            translation__language=english, id_hash=2097404709965985808
        )
        unit.extra_flags = "i18next-interpolation"
        unit.source = join_plural(["{{periodNumber}}-я четверть"] * 3)
        self.assertEqual(
            mapper.map(unit),
            ["{{periodNumber}}-я четверть", "{{periodNumber}}-я четверть"],
        )

    def test_arabic_aliases(self) -> None:
        arabic = Language.objects.get(code="ar")
        self.assertEqual(arabic.get_aliases_names(), ["ar_aa", "ar_ar", "ara", "arb"])
        with override_settings(SIMPLIFY_LANGUAGES=True):
            self.assertEqual(
                arabic.get_aliases_names(), ["ar_aa", "ar_ar", "ara", "arb"]
            )
        with override_settings(SIMPLIFY_LANGUAGES=False):
            self.assertEqual(arabic.get_aliases_names(), ["ar_ar", "ara", "arb"])


class LanguageAliasesChangeTest(ViewTestCase):
    """Simulate language aliases change in weblate_language_data and test results."""

    old_code = "it"
    new_code = "it_XX"

    def setUp(self) -> None:
        """Set up test environment."""
        super().setUp()

        def update_codes_in_dict(codes: dict) -> dict:
            """Replace old_code key with new_code in a language dict."""
            copy = codes.copy()
            value = copy.pop(self.old_code)
            copy[self.new_code] = value
            return copy

        def update_code_in_tuple(codes: tuple) -> tuple:
            """Replace old_code with new_code in a language tuple."""
            new_data = []
            for item in codes:
                if item[0] == self.old_code:
                    item = (self.new_code, *item[1:])
                new_data.append(item)
            return tuple(new_data)

        updated_aliases = ALIASES | {self.old_code: self.new_code}

        patch_values = [
            (
                "weblate_language_data.languages.LANGUAGES",
                update_code_in_tuple(LANGUAGES),
            ),
            (
                "weblate_language_data.population.POPULATION",
                update_codes_in_dict(POPULATION),
            ),
            ("weblate.lang.models.EXTRAPLURALS", update_code_in_tuple(EXTRAPLURALS)),
            ("weblate.lang.models.QTPLURALS", update_code_in_tuple(QTPLURALS)),
            ("weblate.lang.models.CLDRPLURALS", update_code_in_tuple(CLDRPLURALS)),
            ("weblate_language_data.aliases.ALIASES", updated_aliases),
            ("weblate.lang.data.ALIASES", updated_aliases),
            ("weblate.lang.models.ALIASES", updated_aliases),
        ]

        for target, new_value in patch_values:
            patcher = patch(target, new_value)
            patcher.start()

    def tearDown(self) -> None:
        """Tear down after tests."""
        super().tearDown()
        patch.stopall()

    def do_alias_language_update_and_check(
        self, new_language_created: bool = True, old_language_deleted: bool = True
    ) -> None:
        """Test alias language update."""

        def component_language_codes():
            """Get current language codes for component translations."""
            return [
                translation.language.code
                for translation in self.component.translation_set.all()
            ]

        self.assertIn(self.old_code, component_language_codes())
        logs: list[str] = []
        Language.objects.setup(update=True, logger=logs.append)
        if new_language_created:
            self.assertIn(f"Created language {self.new_code}", logs)
        else:
            self.assertNotIn(f"Created language {self.new_code}", logs)

        self.assertIn(self.new_code, component_language_codes())
        if old_language_deleted:
            # alias language should be deleted if blank
            self.assertFalse(Language.objects.filter(code=self.old_code).exists())
        else:
            self.assertIn(self.old_code, component_language_codes())
            self.assertTrue(Language.objects.filter(code=self.old_code).exists())

    def test_update_language_alias(self) -> None:
        """Test simple alias change."""
        self.do_alias_language_update_and_check()

    def test_update_language_alias_no_deletion(self) -> None:
        """Test alias change with no deletion of old language."""
        self.component.new_lang = "add"
        self.component.new_base = "po/hello.pot"
        self.component.save()
        it_xx = Language.objects.create(code="it_XX", name="New Italian")
        it_xx.plural_set.create(
            number=0,
            formula="0",
            source=Plural.SOURCE_DEFAULT,
        )
        self.component.add_new_language(it_xx, None)
        self.do_alias_language_update_and_check(False, False)

    def test_update_language_alias_uses_live_plural_fixup(self) -> None:
        """Alias migration should use a live plural-type scan."""
        fixup_plural_types = "_fixup_plural_types"
        original_fixup_plural_types = getattr(
            type(Language.objects), fixup_plural_types
        )

        def check_pruned_alias_cache(manager, logger, plurals=None):
            self.assertIsNone(plurals)
            return original_fixup_plural_types(manager, logger, plurals)

        with patch.object(
            type(Language.objects),
            fixup_plural_types,
            autospec=True,
            side_effect=check_pruned_alias_cache,
        ):
            self.do_alias_language_update_and_check()

    def test_update_language_alias_fixups_created_target_plural(self) -> None:
        """New target plurals created during alias migration should be upgraded."""
        legacy_formula = "(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2"
        old_language = Language.objects.get(code=self.old_code)
        legacy_plural = old_language.plural_set.create(
            source=Plural.SOURCE_MANUAL,
            number=3,
            formula=legacy_formula,
        )
        Plural.objects.filter(pk=legacy_plural.pk).update(
            type=data.PLURAL_ONE_FEW_OTHER
        )

        self.do_alias_language_update_and_check()

        migrated_plural = Plural.objects.get(
            language__code=self.new_code,
            source=Plural.SOURCE_MANUAL,
            formula=legacy_formula,
        )
        self.assertEqual(migrated_plural.type, data.PLURAL_ONE_FEW_MANY)

    def test_get_aliases(self) -> None:
        language = Language.objects.get(code="ka")
        self.assertEqual(language.get_aliases_names(), ["geo", "ka_ge", "kat"])
