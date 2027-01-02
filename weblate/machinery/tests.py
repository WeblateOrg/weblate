# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from copy import copy
from datetime import UTC, datetime
from functools import partial
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn, cast
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch
from urllib.parse import parse_qs, urlparse

import httpx2
from asgiref.sync import async_to_sync, sync_to_async
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber
from django.conf import settings as django_settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils.translation import get_language
from django.utils.translation import override as translation_override
from django_otp.plugins.otp_totp.models import TOTPDevice
from google.api_core import exceptions as google_api_exceptions
from google.cloud.translate import (
    SupportedLanguages,
    TranslateTextResponse,
    TranslationServiceClient,
)
from google.cloud.translate_v3 import Glossary
from google.oauth2 import service_account
from google.rpc.error_details_pb2 import RetryInfo  # type: ignore[import-untyped]

from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT
from weblate.auth.models import Group, Role
from weblate.checks import flags as check_flags
from weblate.checks import models as check_models
from weblate.checks.utils import highlight_string
from weblate.glossary.models import render_glossary_units_tsv
from weblate.lang.models import Language, PluralMapper
from weblate.machinery.alibaba import AlibabaTranslation
from weblate.machinery.anthropic import AnthropicTranslation
from weblate.machinery.apertium import ApertiumAPYTranslation
from weblate.machinery.aws import AWSTranslation
from weblate.machinery.baidu import BAIDU_API, BaiduTranslation
from weblate.machinery.base import (
    MACHINERY_DEFAULT_THRESHOLD,
    BatchMachineTranslation,
    InternalMachineTranslation,
    MachineryRateLimitError,
    MachineTranslationError,
    TranslationDownloadPlan,
    UnsupportedLanguageError,
    sanitize_machinery_error,
)
from weblate.machinery.cyrtranslit import CyrTranslitTranslation
from weblate.machinery.deepl import DeepLTranslation
from weblate.machinery.dummy import DummyGlossaryTranslation, DummyTranslation
from weblate.machinery.forms import (
    LLM_LANGUAGE_INSTRUCTION_LENGTH,
    AnthropicMachineryForm,
    BaseMachineryForm,
    LLMBasicMachineryForm,
    MistralMachineryForm,
    OpenAIMachineryForm,
)
from weblate.machinery.glosbe import GlosbeTranslation
from weblate.machinery.google import GOOGLE_API_ROOT, GoogleTranslation
from weblate.machinery.googlev3 import GoogleV3Translation
from weblate.machinery.libretranslate import (
    LibreTranslateTranslation,
    LTEngineTranslation,
)
from weblate.machinery.llm import (
    LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES,
    LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES,
    PROMPT,
    BaseLLMTranslation,
)
from weblate.machinery.management.commands.list_machinery import (
    Command as ListMachineryCommand,
)
from weblate.machinery.microsoft import MicrosoftCognitiveTranslation
from weblate.machinery.mistral import MistralTranslation
from weblate.machinery.models import MachineryExclusion, MachineryInstallation
from weblate.machinery.modernmt import ModernMTTranslation
from weblate.machinery.mymemory import MyMemoryTranslation
from weblate.machinery.netease import NETEASE_API_ROOT, NeteaseSightTranslation
from weblate.machinery.ollama import OllamaTranslation
from weblate.machinery.openai import AzureOpenAITranslation, OpenAITranslation
from weblate.machinery.saptranslationhub import SAPTranslationHub
from weblate.machinery.systran import SystranTranslation
from weblate.machinery.tmserver import TMServerTranslation
from weblate.machinery.views import (
    MEMORY_SEARCH_MAX_LENGTH,
    DeprecatedMachinery,
    MachineryConfiguration,
)
from weblate.machinery.weblatetm import WeblateTranslation
from weblate.machinery.yandex import YandexTranslation
from weblate.machinery.yandexv2 import YandexV2Translation
from weblate.machinery.youdao import YoudaoTranslation
from weblate.memory.machine import WeblateMemory
from weblate.memory.models import Memory
from weblate.trans.models import Category, Component, Project, Unit
from weblate.trans.tests.factories import make_language, make_unit
from weblate.trans.tests.test_views import (
    FixtureComponentTestCase,
    FixtureTestCase,
    ViewTestCase,
)
from weblate.trans.tests.utils import get_test_file
from weblate.trans.util import join_plural
from weblate.utils.errors import report_error as report_exception
from weblate.utils.state import STATE_EMPTY, STATE_TRANSLATED
from weblate.utils.tests import http_mock
from weblate.workspaces.models import Workspace

from .types import SourceLanguageChoices

if TYPE_CHECKING:
    from collections.abc import Generator

    from weblate.machinery.base import (
        SettingsDict,
    )
    from weblate.machinery.types import TranslationResultDict

HTTPError = httpx2.HTTPStatusError


@contextmanager
def mock_machinery_time(timestamp: int) -> Generator[Mock, None, None]:
    now = Mock(return_value=timestamp)
    clock = SimpleNamespace(time=now)
    # Cache timeout creation and expiry checks must advance with retry parsing.
    with (
        patch("weblate.machinery.base.time", clock),
        patch("django.core.cache.backends.base.time", clock),
        patch("django.core.cache.backends.locmem.time", clock),
    ):
        yield now


def make_error_response(
    url: str,
    status_code: int,
    *,
    json_data: object | None = None,
    text: str = "",
) -> httpx2.Response:
    request = httpx2.Request("GET", url)
    if json_data is not None:
        return httpx2.Response(status_code, request=request, json=json_data)
    return httpx2.Response(status_code, request=request, text=text)


class InternalTestTranslation(InternalMachineTranslation):
    name = "Test Internal"
    settings_form = BaseMachineryForm


AMAGAMA_LIVE = "https://amagama-live.translatehouse.org/api/v1"

GLOSBE_JSON = {
    "result": "ok",
    "authors": {
        "1": {"U": "http://en.wiktionary.org", "id": 1, "N": "en.wiktionary.org"}
    },
    "dest": "ces",
    "phrase": "world",
    "tuc": [
        {
            "authors": [1],
            "meaningId": -311020347498476098,
            "meanings": [
                {"text": "geographic terms (above country level)", "language": "eng"}
            ],
            "phrase": {"text": "svět", "language": "ces"},
        }
    ],
    "from": "eng",
}
MYMEMORY_JSON = {
    "responseData": {"translatedText": "svět"},
    "responseDetails": "",
    "responseStatus": 200,
    "matches": [
        {
            "id": "428492143",
            "segment": "world",
            "translation": "svět",
            "quality": "",
            "reference": "http://aims.fao.org/standards/agrovoc",
            "usage-count": 15,
            "subject": "Agriculture_and_Farming",
            "created-by": "MyMemoryLoader",
            "last-updated-by": "MyMemoryLoader",
            "create-date": "2013-06-12 17:02:07",
            "last-update-date": "2013-06-12 17:02:07",
            "match": 1,
        },
        {
            "id": "424273685",
            "segment": "World view",
            "translation": "Světový názor",
            "quality": "80",
            "reference": "//cs.wikipedia.org/wiki/Sv%C4%9Btov%C3%BD_n%C3%A1zor",
            "usage-count": 1,
            "subject": "All",
            "created-by": "",
            "last-updated-by": "Wikipedia",
            "create-date": "2012-02-22 13:23:31",
            "last-update-date": "2012-02-22 13:23:31",
            "match": 0.85,
        },
        {
            "id": "428493395",
            "segment": "World Bank",
            "translation": "IBRD",
            "quality": "",
            "reference": "http://aims.fao.org/standards/agrovoc",
            "usage-count": 1,
            "subject": "Agriculture_and_Farming",
            "created-by": "MyMemoryLoader",
            "last-updated-by": "MyMemoryLoader",
            "create-date": "2013-06-12 17:02:07",
            "last-update-date": "2013-06-12 17:02:07",
            "match": 0.84,
        },
    ],
}
AMAGAMA_JSON = [{"source": "World", "quality": 80.0, "target": "Svět", "rank": 100.0}]
SAPTRANSLATIONHUB_JSON = {
    "units": [
        {
            "textType": "XFLD",
            "domain": "BC",
            "key": "LOGIN_USERNAME_FIELD",
            "value": "User Name",
            "translations": [
                {
                    "language": "es",
                    "value": "Usuario",
                    "translationProvider": 0,
                    "qualityIndex": 100,
                }
            ],
        }
    ]
}
SYSTRAN_LANGUAGE_JSON = {
    "languagePairs": [
        {
            "source": "en",
            "target": "cs",
            "profiles": [
                {
                    "id": "32e871bd-c82f-4b36-a59f-7cfd109a606e",
                    "private": False,
                    "selectors": {
                        "domain": "Generic",
                        "owner": "Systran",
                        "size": "L",
                        "tech": {"name": "OpenNMT-ctranslate", "type": "NMT"},
                    },
                },
                {
                    "id": "4c02852a-54f4-4c26-81c1-271c71fea810",
                    "private": False,
                    "selectors": {
                        "domain": "Cybersecurity",
                        "owner": "Systran",
                        "size": "L",
                        "tech": {"name": "OpenNMT-ctranslate", "type": "NMT"},
                    },
                },
            ],
        },
    ],
}

GOOGLEV3_KEY = Path(get_test_file("googlev3.json")).read_text(encoding="utf-8")

MODERNMT_RESPONSE = {
    "data": {
        "contextVector": {
            "entries": [
                {
                    "memory": {"id": 1, "name": "europarl"},
                    "score": 0.20658109,
                },
                {"memory": {"id": 2, "name": "ibm"}, "score": 0.0017772929},
            ]
        },
        "translation": "Ciao",
    },
    "status": 200,
}

DEEPL_RESPONSE = {"translations": [{"detected_source_language": "EN", "text": "Hallo"}]}
DEEPL_WRITE_LANG_RESPONSE = [
    {
        "lang": "de",
        "name": "German",
        "usable_as_source": True,
        "usable_as_target": True,
    },
    {
        "lang": "en-GB",
        "name": "English (British)",
        "usable_as_source": True,
        "usable_as_target": True,
    },
    {
        "lang": "en-US",
        "name": "English (American)",
        "usable_as_source": True,
        "usable_as_target": True,
    },
    {
        "lang": "pt-BR",
        "name": "Portuguese (Brazilian)",
        "usable_as_source": True,
        "usable_as_target": True,
    },
    {
        "lang": "pt-PT",
        "name": "Portuguese (European)",
        "usable_as_source": True,
        "usable_as_target": True,
    },
]
DEEPL_LANG_RESPONSE = [
    {
        "lang": "en",
        "name": "English",
        "features": {"glossary": True},
        "usable_as_source": True,
        "usable_as_target": False,
    },
    {
        "lang": "en-GB",
        "name": "English (British)",
        "features": {"glossary": True},
        "usable_as_source": False,
        "usable_as_target": True,
    },
    {
        "lang": "de",
        "name": "Deutsch",
        "features": {"formality": True, "glossary": True},
        "usable_as_source": True,
        "usable_as_target": True,
    },
    {
        "lang": "pt",
        "name": "Portuguese",
        "features": {"glossary": True},
        "usable_as_source": True,
        "usable_as_target": False,
    },
    {
        "lang": "pt-BR",
        "name": "Portuguese (Brasilian)",
        "features": {"glossary": True},
        "usable_as_source": False,
        "usable_as_target": True,
    },
    {
        "lang": "pt-PT",
        "name": "Portuguese (European)",
        "features": {"formality": True, "glossary": True},
        "usable_as_source": False,
        "usable_as_target": True,
    },
]

LIBRETRANSLATE_TRANS_RESPONSE = {"translatedText": ["¡Hola, Mundo!"]}
LIBRETRANSLATE_SINGLE_TRANS_RESPONSE = {"translatedText": "¡Hola, Mundo!"}
LIBRETRANSLATE_TRANS_ERROR_RESPONSE = {
    "error": "Please contact the server operator to obtain an API key"
}
LIBRETRANSLATE_LANG_RESPONSE = [
    {"code": "en", "name": "English"},
    {"code": "ar", "name": "Arabic"},
    {"code": "zh-Hant", "name": "Chinese (Traditional)"},
    {"code": "zh-Hans", "name": "Chinese (Simplified)"},
    {"code": "fr", "name": "French"},
    {"code": "de", "name": "German"},
    {"code": "hi", "name": "Hindi"},
    {"code": "ga", "name": "Irish"},
    {"code": "it", "name": "Italian"},
    {"code": "ja", "name": "Japanese"},
    {"code": "ko", "name": "Korean"},
    {"code": "pt", "name": "Portuguese"},
    {"code": "ru", "name": "Russian"},
    {"code": "es", "name": "Spanish"},
]


def load_request_json(request: httpx2.Request) -> dict[str, object]:
    payload = json.loads(request.content or b"{}")
    if not isinstance(payload, dict):
        msg = f"Expected a JSON object, got: {payload!r}"
        raise TypeError(msg)
    return payload


def get_request_url(request: httpx2.Request) -> str:
    return str(request.url)


def get_request_params(request: httpx2.Request) -> dict[str, str]:
    return {
        key: values[-1]
        for key, values in parse_qs(urlparse(get_request_url(request)).query).items()
    }


def get_translate_payloads(url: str) -> list[dict[str, object]]:
    return [
        load_request_json(call.request)
        for call in http_mock.calls
        if call.request.url == url
    ]


MICROSOFT_RESPONSE = [{"translations": [{"text": "Svět.", "to": "cs"}]}]

MS_SUPPORTED_LANG_RESP = {
    "translation": {"cs": "data", "en": "data", "es": "data", "de": "data"}
}

AWS_LANGUAGES_RESPONSE = {
    "Languages": [
        {"LanguageName": "Afrikaans", "LanguageCode": "af"},
        {"LanguageName": "Czech", "LanguageCode": "cs"},
        {"LanguageName": "German", "LanguageCode": "de"},
        {"LanguageName": "English", "LanguageCode": "en"},
    ]
}


class NorwegianLanguageMappingTest(SimpleTestCase):
    def test_both_codes_use_service_language(self) -> None:
        with patch.object(ApertiumAPYTranslation, "all_langs", {"nob"}):
            machines = (
                (AWSTranslation({}), "no"),
                (ApertiumAPYTranslation({}), "nob"),
                (GoogleTranslation({}), "no"),
            )
            for machine, expected in machines:
                for code in ("nb", "nb_NO"):
                    with self.subTest(machine=machine.name, code=code):
                        self.assertEqual(machine.map_language_code(code), expected)


class MachineryRateLimitTest(SimpleTestCase):
    def setUp(self) -> None:
        self.addCleanup(cache.clear)
        cache.clear()

    def test_uninstalled_configurations_have_independent_cooldowns(self) -> None:
        first = DeepLTranslation({"key": "first"})
        second = DeepLTranslation({"key": "second"})
        first.set_rate_limit()
        self.assertTrue(DeepLTranslation({"key": "first"}).is_rate_limited())
        self.assertFalse(second.is_rate_limited())

    def test_installations_with_identical_credentials_are_independent(self) -> None:
        first = DeepLTranslation({"key": "shared", "_installation_id": 1})
        second = DeepLTranslation({"key": "shared", "_installation_id": 2})
        first.set_rate_limit()
        first.set_rephrase_rate_limit()
        self.assertFalse(second.is_rate_limited())
        self.assertFalse(second.is_rephrase_rate_limited())

    def test_inherited_installation_shares_both_cooldowns(self) -> None:
        first = DeepLTranslation(
            {"_installation_id": 1, "_project": Mock(spec=Project)}
        )
        second = DeepLTranslation(
            {"_installation_id": 1, "_project": Mock(spec=Project)}
        )
        first.set_rate_limit()
        first.set_rephrase_rate_limit()
        self.assertTrue(second.is_rate_limited())
        self.assertTrue(second.is_rephrase_rate_limited())
        self.assertTrue(async_to_sync(second.ais_rephrase_rate_limited)())

    def test_cooldowns_expire(self) -> None:
        machine = DeepLTranslation({"_installation_id": 1})
        with mock_machinery_time(1000):
            machine.set_rate_limit()
            machine.set_rephrase_rate_limit()
        with mock_machinery_time(2799):
            self.assertTrue(machine.is_rate_limited())
            self.assertTrue(machine.is_rephrase_rate_limited())
        with mock_machinery_time(2801):
            self.assertFalse(machine.is_rate_limited())
            self.assertFalse(machine.is_rephrase_rate_limited())


class BaseMachineTranslationTest(TestCase):
    """Testing of machine translation core."""

    MACHINE_CLS: type[BatchMachineTranslation] = DummyTranslation
    ENGLISH = "en"
    SUPPORTED = "cs"
    SUPPORTED_VARIANT = "cs_CZ"
    NOTSUPPORTED: str | None = "tg"
    NOTSUPPORTED_VARIANT = "fr_CZ"
    SOURCE_BLANK = "Hello"
    SOURCE_TRANSLATED = "Hello, world!"
    EXPECTED_LEN = 2
    CONFIGURATION: ClassVar[SettingsDict] = {}

    def get_configuration(self) -> SettingsDict:
        return self.CONFIGURATION.copy()

    def get_machine(self, *, use_cache: bool = False):
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        machine.cache_translations = use_cache
        return machine

    @http_mock.activate
    def test_validate_settings(self) -> None:
        self.mock_response()
        machine = self.get_machine()
        machine.validate_settings()

    def test_english_map(self) -> None:
        machine = self.get_machine()
        self.assertEqual(machine.map_language_code("en_devel"), self.ENGLISH)

    @http_mock.activate
    def test_support(self, machine_translation=None) -> None:
        self.mock_response()
        if machine_translation is None:
            machine_translation = self.get_machine()
        self.assertTrue(machine_translation.is_supported(self.ENGLISH, self.SUPPORTED))
        if self.NOTSUPPORTED:
            self.assertFalse(
                machine_translation.is_supported(self.ENGLISH, self.NOTSUPPORTED)
            )

    def assert_translate(
        self,
        lang: str,
        word: str,
        expected_len: int,
        *,
        machine: BatchMachineTranslation | None = None,
        use_cache: bool = False,
        unit_args=None,
    ):
        if unit_args is None:
            unit_args = {}
        if machine is None:
            machine = self.get_machine(use_cache=use_cache)
        translation = machine.translate(make_unit(code=lang, source=word, **unit_args))
        self.assertIsInstance(translation, list)
        if expected_len:
            self.assertGreater(len(translation), 0)
        for items in translation:
            self.assertEqual(len(items), expected_len)
            self.assertIsInstance(items, list)
            for result in items:
                for key, value in result.items():
                    if key == "quality":
                        self.assertIsInstance(
                            value, int, f"{key!r} is supposed to be a integer"
                        )
                    elif key == "show_quality":
                        self.assertIsInstance(
                            value, bool, f"{key!r} is supposed to be a boolean"
                        )
                    else:
                        self.assertIsInstance(
                            value, str, f"{key!r} is supposed to be a string"
                        )
        return translation

    def assert_async_translate(
        self,
        lang: str,
        word: str,
        expected_len: int,
        *,
        machine: BatchMachineTranslation | None = None,
    ) -> None:
        if machine is None:
            machine = self.get_machine()
        translation = async_to_sync(machine.atranslate)(
            make_unit(code=lang, source=word)
        )
        self.assertGreater(len(translation), 0)
        for items in translation:
            self.assertEqual(len(items), expected_len)

    def mock_empty(self) -> None:
        pass

    def mock_response(self) -> None:
        pass

    def mock_error(self) -> None:
        self.skipTest("Not tested")

    @http_mock.activate
    def test_translate_empty(self) -> None:
        self.mock_empty()
        self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)

    @http_mock.activate
    def test_translate(self, **kwargs) -> None:
        self.mock_response()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, **kwargs
        )

    @http_mock.activate
    def test_batch(self, machine=None) -> None:
        self.mock_response()
        if machine is None:
            machine = self.get_machine()
        unit1 = make_unit(
            code=self.SUPPORTED, source=self.SOURCE_TRANSLATED, target="target"
        )
        unit2 = make_unit(
            code=self.SUPPORTED,
            source=self.SOURCE_TRANSLATED,
            state=STATE_EMPTY,
        )
        machine.batch_translate([unit1, unit2])
        self.assertGreater(unit1.machinery["quality"][0], -1)
        self.assertIn("translation", unit1.machinery)
        self.assertGreater(unit2.machinery["quality"][0], -1)
        self.assertIn("translation", unit2.machinery)

    @http_mock.activate
    def test_error(self) -> None:
        self.mock_error()
        with self.assertRaises(MachineTranslationError):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)

    @http_mock.activate
    def test_clean(self) -> None:
        if not self.CONFIGURATION or self.MACHINE_CLS.settings_form is None:
            return
        self.mock_response()
        form = self.MACHINE_CLS.settings_form(self.MACHINE_CLS, self.CONFIGURATION)
        if not form.is_valid():
            self.assertDictEqual(form.errors, {})


class TargetLanguageFilteringTest(TestCase):
    """Per-installation target language limits apply before provider work."""

    def test_allowed_and_excluded_suggestions(self) -> None:
        machine = DummyTranslation({"allowed_target_languages": ["cs"]})
        machine.cache_translations = False
        allowed = make_unit(code="cs", source="Hello, world!")
        excluded = make_unit(code="de", source="Hello, world!")

        with patch.object(
            machine,
            "download_pending_translations",
            wraps=machine.download_pending_translations,
        ) as download:
            self.assertEqual(len(machine.search(allowed, allowed.source, None)), 2)
            self.assertEqual(machine.search(excluded, excluded.source, None), [])
            self.assertEqual(machine.translate(excluded), [])
            self.assertEqual(async_to_sync(machine.atranslate)(excluded), [])
            self.assertEqual(
                async_to_sync(machine.asearch)(excluded, excluded.source, None), []
            )
            download.assert_called_once()

    def test_missing_and_empty_limits_are_unrestricted(self) -> None:
        unit = make_unit(code="cs", source="Hello, world!")
        configurations: tuple[SettingsDict, ...] = (
            {},
            {"allowed_target_languages": []},
        )
        for configuration in configurations:
            with self.subTest(configuration=configuration):
                machine = DummyTranslation(configuration)
                machine.cache_translations = False
                with patch.object(
                    machine,
                    "download_pending_translations",
                    wraps=machine.download_pending_translations,
                ) as download:
                    self.assertEqual(len(machine.translate(unit)[0]), 2)
                    download.assert_called_once()

    def test_exact_code_is_checked_before_mapping_or_fallback(self) -> None:
        class MappedTranslation(DummyTranslation):
            language_map: ClassVar[dict[str, str]] = {
                "zh_Hans": "cs",
                "zh_Hant": "cs",
            }

        machine = MappedTranslation({"allowed_target_languages": ["zh_Hans"]})
        source = Mock(code="en")
        self.assertEqual(
            machine.get_languages(source, Mock(code="zh_Hans")), ("en", "cs")
        )
        with (
            patch.object(machine, "map_language_code") as mapping,
            self.assertRaises(UnsupportedLanguageError),
        ):
            machine.get_languages(source, Mock(code="zh_Hant"))
        mapping.assert_not_called()

        machine.settings["allowed_target_languages"] = ["cs"]
        with self.assertRaises(UnsupportedLanguageError):
            machine.get_languages(source, Mock(code="cs_CZ"))

    def test_batch_skips_excluded_provider_and_keeps_other_provider(self) -> None:
        excluded = DummyTranslation({"allowed_target_languages": ["de"]})
        eligible = DummyTranslation({"allowed_target_languages": ["cs"]})
        excluded.cache_translations = eligible.cache_translations = False
        unit = make_unit(code="cs", source="Hello, world!")

        with (
            patch.object(excluded, "download_pending_translations") as blocked_download,
            patch.object(
                eligible,
                "download_pending_translations",
                wraps=eligible.download_pending_translations,
            ) as eligible_download,
        ):
            excluded.batch_translate([unit])
            blocked_download.assert_not_called()
            self.assertNotIn("translation", unit.machinery)
            eligible.batch_translate([unit])
            eligible_download.assert_called_once()
            self.assertEqual(unit.machinery["translation"], ["Ahoj světe!"])

    def test_cached_result_cannot_bypass_updated_limit(self) -> None:
        machine = DummyTranslation({})
        unit = make_unit(code="cs", source="Hello, world!")
        self.assertEqual(len(machine.translate(unit)[0]), 2)
        machine.settings["allowed_target_languages"] = ["de"]

        with patch.object(
            machine, "get_cached", side_effect=AssertionError("cache was consulted")
        ):
            self.assertEqual(machine.search(unit, unit.source, None), [])
            self.assertEqual(machine.translate(unit), [])
            machine.batch_translate([unit])
        self.assertNotIn("translation", unit.machinery)

    def test_validation_still_uses_german_probe(self) -> None:
        machine = DummyTranslation({"allowed_target_languages": ["cs"]})
        with patch.object(
            machine,
            "download_multiple_translations",
            wraps=machine.download_multiple_translations,
        ) as download:
            machine.validate_settings()
        self.assertEqual(download.call_args.args[:2], ("en", "de"))


class PluralBatchTranslationTest(SimpleTestCase):
    def test_partial_plural_pass_preserves_missing_requirements(self) -> None:
        unit = make_unit(code="ru", source=["One", "Other"])
        first = DummyTranslation({})
        second = DummyTranslation({})
        third = DummyTranslation({})
        unmapped = make_unit(code="ru", source=["One", "Other"])
        czech = make_language("cs")
        alternate = make_unit(code="cs", target=["One", "Few", "Other"])

        def result(text: str) -> list[dict[str, object]]:
            return [{"text": text, "quality": 90, "service": "Dummy", "source": text}]

        with (
            patch.object(
                PluralMapper,
                "get_other_units",
                return_value={unit.id_hash: alternate, unmapped.id_hash: alternate},
            ),
            patch.object(DummyTranslation, "get_languages", return_value=("en", "ru")),
            patch.object(first, "_translate_sources") as first_response,
            patch.object(second, "_translate_sources") as second_response,
            patch.object(third, "_translate_sources") as third_response,
        ):
            first_response.return_value = [result("first"), [], result("last")]
            first.batch_translate([unit])
            self.assertEqual(unit.plural_map, ["Other"] * 3)
            self.assertTrue(unit.machinery["incomplete"])

            second_response.return_value = [[], [], []]
            second.batch_translate([unit], source_language=czech)
            self.assertEqual(unit.plural_map, ["Other", "", "Other"])
            self.assertTrue(unit.machinery.get("incomplete"))
            self.assertEqual(unit.machinery["translation"], ["first", "", "last"])

            second_response.return_value = [result("first"), [], result("last")]
            second.batch_translate([unmapped], source_language=czech)
            self.assertFalse(unmapped.machinery.get("incomplete"))

            third_response.return_value = [[], result("middle"), []]
            third.batch_translate([unit])
            self.assertFalse(unit.machinery.get("incomplete"))
            self.assertEqual(unit.machinery["translation"], ["first", "middle", "last"])


class MachineTranslationTest(BaseMachineTranslationTest):
    def test_translate_error_details(self) -> None:
        extracted: object
        for asynchronous in (False, True):
            for extracted in (
                "Provider explanation",
                ValueError("Bad JSON"),
                "",
                None,
                {},
            ):
                with self.subTest(asynchronous=asynchronous, extracted=extracted):
                    machine = self.get_machine()
                    error = ValueError("Provider failed")
                    expected = (
                        extracted
                        if isinstance(extracted, str) and extracted
                        else "ValueError: Provider failed"
                    )
                    method = (
                        "adownload_pending_translations"
                        if asynchronous
                        else "download_pending_translations"
                    )
                    download = AsyncMock if asynchronous else Mock
                    with (
                        patch.object(machine, method, new=download(side_effect=error)),
                        patch.object(
                            machine,
                            "get_error_message",
                            side_effect=extracted
                            if isinstance(extracted, Exception)
                            else None,
                            return_value=extracted,
                        ) as extract,
                        patch("weblate.machinery.base.report_error") as report_error,
                        self.assertRaises(MachineTranslationError) as raised,
                    ):
                        unit = make_unit(
                            code=self.SUPPORTED, source=self.SOURCE_TRANSLATED
                        )
                        if asynchronous:
                            async_to_sync(machine.atranslate)(unit)
                        else:
                            machine.translate(unit)

                    self.assertEqual(str(raised.exception), expected)
                    self.assertIs(raised.exception.__cause__, error)
                    extract.assert_called_once_with(error)
                    report_error.assert_called_once_with(
                        f"machinery[{machine.name}]: Could not fetch translations",
                        exception=error,
                        extra_log="Provider explanation"
                        if extracted == "Provider explanation"
                        else None,
                    )

    def test_async_translate_error_reports_original_exception(self) -> None:
        machine = self.get_machine()
        error = ValueError("Provider failed")

        with (
            patch.object(
                machine,
                "adownload_pending_translations",
                new=AsyncMock(side_effect=error),
            ),
            patch("weblate.machinery.base.report_error") as report_error,
            self.assertRaises(MachineTranslationError),
        ):
            async_to_sync(machine.atranslate)(
                make_unit(code=self.SUPPORTED, source=self.SOURCE_TRANSLATED)
            )

        report_error.assert_called_once_with(
            f"machinery[{machine.name}]: Could not fetch translations",
            extra_log=None,
            exception=error,
        )

    def test_translate_fallback(self) -> None:
        machine_translation = self.get_machine()
        self.assertEqual(
            len(
                machine_translation.translate(
                    make_unit(
                        code=self.SUPPORTED_VARIANT, source=self.SOURCE_TRANSLATED
                    )
                )[0],
            ),
            self.EXPECTED_LEN,
        )

    def test_translate_fallback_missing(self) -> None:
        machine_translation = self.get_machine()
        self.assertEqual(
            machine_translation.translate(
                make_unit(code=self.NOTSUPPORTED_VARIANT, source=self.SOURCE_TRANSLATED)
            ),
            [],
        )

    def test_placeholders(self) -> None:
        machine_translation = self.get_machine()
        unit = make_unit(code="cs", source="Hello, %s!", flags="c-format")
        self.assertEqual(
            machine_translation.cleanup_text(unit.source, unit),
            ("Hello, [X7X]!", {"[X7X]": "%s"}),
        )
        self.assertEqual(
            machine_translation.translate(unit),
            [
                [
                    {
                        "quality": 100,
                        "service": "Dummy",
                        "source": "Hello, %s!",
                        "original_source": "Hello, %s!",
                        "text": "Nazdar %s!",
                    }
                ]
            ],
        )

    def test_placeholders_backslash(self) -> None:
        machine_translation = self.get_machine()
        unit = make_unit(code="cs", source=r"Hello, %s C:\Windows!", flags="c-format")
        self.assertEqual(
            machine_translation.cleanup_text(unit.source, unit),
            (r"Hello, [X7X] C:\Windows!", {"[X7X]": "%s"}),
        )
        self.assertEqual(
            machine_translation.translate(unit),
            [
                [
                    {
                        "quality": 100,
                        "service": "Dummy",
                        "source": r"Hello, %s C:\Windows!",
                        "original_source": r"Hello, %s C:\Windows!",
                        "text": r"Nazdar %s C:\Windows!",
                    }
                ]
            ],
        )

    def test_batch(self, machine=None) -> None:
        if machine is None:
            machine = self.get_machine()
        units = [
            make_unit(code="cs", source="Hello, %s!", flags="c-format"),
            make_unit(code="cs", source="Hello, %d!", flags="c-format"),
        ]
        machine.batch_translate(units)
        self.assertEqual(units[0].machinery["translation"], ["Nazdar %s!"])
        self.assertEqual(units[1].machinery["translation"], ["Nazdar %d!"])

    def test_unmapped_pass_preserves_incomplete_plural_marker(self) -> None:
        unit = make_unit(code="cs", source=["One", "Other"])
        first = self.get_machine()
        second = self.get_machine()
        plural_maps = [["One", "Other"], []]

        def map_units(_mapper: PluralMapper, units: list[Unit], _other_units) -> None:
            plural_map = plural_maps.pop(0)
            for item in units:
                item.plural_map = list(plural_map)

        def translate_sources(
            _machine: DummyTranslation,
            _source_language: str,
            _target_language: str,
            sources: list[tuple[str, Unit | None]],
            *_args,
        ) -> list[list[dict[str, object]]]:
            if not sources:
                return []
            self.assertEqual(len(sources), 2)
            return [
                [],
                [
                    {
                        "text": "Translated other",
                        "quality": 100,
                        "service": "Dummy",
                        "source": "Other",
                    }
                ],
            ]

        with (
            patch.object(
                PluralMapper, "map_units", autospec=True, side_effect=map_units
            ),
            patch.object(
                DummyTranslation,
                "_translate_sources",
                autospec=True,
                side_effect=translate_sources,
            ),
        ):
            first.batch_translate([unit])
            self.assertTrue(unit.machinery["incomplete"])
            second.batch_translate([unit])

        self.assertTrue(unit.machinery["incomplete"])

    def test_translate_skips_pending_cache_key_without_cache(self) -> None:
        machine_translation = self.get_machine()
        unit = make_unit(code="cs", source=self.SOURCE_TRANSLATED)

        with (
            patch.object(
                machine_translation,
                "get_translation_cache_key",
                side_effect=AssertionError("cache key should not be built"),
            ),
            patch.object(
                machine_translation,
                "get_translation_cache_extra_parts",
                side_effect=AssertionError("cache extra parts should not be built"),
            ),
        ):
            translation = machine_translation.translate(cast("Unit", unit))

        self.assertEqual(len(translation[0]), self.EXPECTED_LEN)

    def test_cached_translation_uses_current_original_source(self) -> None:
        machine_translation = self.get_machine(use_cache=True)
        unit1 = make_unit(code="cs", source="Hello, %s!", flags="c-format")
        unit2 = make_unit(code="cs", source="Hello, %d!", flags="c-format")

        machine_translation.translate(cast("Unit", unit1))
        translation = machine_translation.translate(cast("Unit", unit2))

        self.assertEqual(translation[0][0]["text"], "Nazdar %d!")
        self.assertEqual(translation[0][0]["original_source"], "Hello, %d!")

    def test_translate_sources_collapses_duplicate_texts_without_cache(self) -> None:
        class RecordingTranslation(DummyTranslation):
            def __init__(self, settings) -> None:
                super().__init__(settings)
                self.batches: list[list[tuple[str, Unit | None]]] = []

            def translate_sources_for_test(self, sources):
                return self._translate_sources("en", "cs", sources)

            def download_multiple_translations(
                self,
                source_language,
                target_language,
                sources,
                user=None,
                threshold: int = MACHINERY_DEFAULT_THRESHOLD,
            ):
                self.batches.append(sources)
                return {
                    text: [
                        {
                            "text": f"{text} translated",
                            "quality": self.max_score,
                            "service": self.name,
                            "source": text,
                        }
                    ]
                    for text, _unit in sources
                }

        machine_translation = RecordingTranslation({})
        machine_translation.cache_translations = False
        unit = make_unit(code="cs", source=self.SOURCE_TRANSLATED)

        translations = machine_translation.translate_sources_for_test(
            [(self.SOURCE_TRANSLATED, unit), (self.SOURCE_TRANSLATED, unit)]
        )

        self.assertEqual(len(translations), 2)
        self.assertEqual(len(machine_translation.batches), 1)
        self.assertEqual(
            [text for text, _unit in machine_translation.batches[0]],
            [self.SOURCE_TRANSLATED],
        )

    def test_key(self) -> None:
        machine_translation = self.get_machine()
        self.assertEqual(
            machine_translation.get_cache_key("test"),
            "mt:dummy:test:11364700946005001116",
        )


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class MachineTranslationRateLimitTest(SimpleTestCase):
    def test_default_window(self) -> None:
        self.assert_window_expires(DeepLTranslation({}), 1800)

    def test_custom_window(self) -> None:
        class CustomTranslation(DeepLTranslation):
            rate_limit_window = 15

        self.assert_window_expires(CustomTranslation({}), 15)

    def assert_window_expires(self, machine: DeepLTranslation, window: int) -> None:
        cache.clear()
        with mock_machinery_time(10000) as now:
            machine.set_rate_limit()
            self.assertTrue(machine.is_rate_limited())
            self.assertFalse(machine.is_rephrase_rate_limited())
            machine.set_rephrase_rate_limit()

            now.return_value += window - 1
            self.assertTrue(machine.is_rate_limited())
            self.assertTrue(machine.is_rephrase_rate_limited())
            self.assertTrue(async_to_sync(machine.ais_rephrase_rate_limited)())

            now.return_value += 1
            self.assertFalse(machine.is_rate_limited())
            self.assertFalse(machine.is_rephrase_rate_limited())
            self.assertFalse(async_to_sync(machine.ais_rephrase_rate_limited)())

    def test_rephrase_cooldown_is_separate(self) -> None:
        machine = DeepLTranslation({})
        cache.clear()
        machine.set_rephrase_rate_limit()
        self.assertTrue(machine.is_rephrase_rate_limited())
        self.assertFalse(machine.is_rate_limited())

    def test_service_windows(self) -> None:
        for machine_cls, window in (
            (AlibabaTranslation, 60),
            (AWSTranslation, 60),
            (AnthropicTranslation, 60),
            (BaiduTranslation, 60),
            (GoogleTranslation, 60),
            (GoogleV3Translation, 60),
            (LibreTranslateTranslation, 60),
            (MistralTranslation, 60),
            (OpenAITranslation, 60),
            (AzureOpenAITranslation, 60),
            (DeepLTranslation, 1800),
            (LTEngineTranslation, 1800),
            (OllamaTranslation, 1800),
        ):
            with self.subTest(service=machine_cls.name):
                machine = machine_cls({})
                with patch("weblate.machinery.base.cache.set") as cache_set:
                    machine.set_rate_limit()
                cache_set.assert_called_once_with(
                    machine.rate_limit_cache, True, window
                )

    def test_retry_headers(self) -> None:
        for headers, expected in (
            ({"Retry-After": "12"}, 12),
            ({"Retry-After": "3600"}, 3600),
            ({"Retry-After": "0"}, 0),
            ({"Retry-After": "1.2"}, 2),
            ({"retry-after-ms": "1501", "Retry-After": "30"}, 2),
            ({"retry-after-ms": "invalid", "Retry-After": "30"}, 30),
            ({"Retry-After": "Thu, 01 Jan 1970 03:00:00 GMT"}, 800),
            ({"Retry-After": "Thu, 01 Jan 1970 00:00:00 GMT"}, 1800),
            ({}, 1800),
            ({"Retry-After": "bad date"}, 1800),
            ({"Retry-After": "-1"}, 1800),
            ({"Retry-After": "nan"}, 1800),
            ({"Retry-After": "inf"}, 1800),
            ({"Retry-After": "1e1000"}, 1800),
            ({"Retry-After": "1e100"}, 1800),
        ):
            with self.subTest(headers=headers), mock_machinery_time(10000):
                response = make_error_response("https://example.com/", 429)
                response.headers.update(headers)
                error = HTTPError(
                    "throttled", request=response.request, response=response
                )
                self.assertEqual(
                    DeepLTranslation({}).get_rate_limit_timeout(error), expected
                )

    def test_google_json_retry_info(self) -> None:
        for details, headers, expected in (
            (
                [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "2.5s",
                    }
                ],
                {},
                3,
            ),
            (
                [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "120s",
                    }
                ],
                {"Retry-After": "7"},
                7,
            ),
            ([{"@type": "unrelated", "retryDelay": "5s"}], {}, 60),
            (
                [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "invalid",
                    }
                ],
                {},
                60,
            ),
            (
                [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "1e2s",
                    }
                ],
                {},
                60,
            ),
            ([None], {}, 60),
            ("invalid", {}, 60),
        ):
            with self.subTest(details=details, headers=headers):
                response = make_error_response(
                    "https://example.com/",
                    429,
                    json_data={"error": {"details": details}},
                )
                response.headers.update(headers)
                error = HTTPError(
                    "throttled", request=response.request, response=response
                )
                self.assertEqual(
                    OpenAITranslation({}).get_rate_limit_timeout(error), expected
                )

    def test_converted_errors_preserve_retry_headers(self) -> None:
        for machine in (
            AnthropicTranslation({}),
            OpenAITranslation({}),
            AzureOpenAITranslation({}),
            MistralTranslation({}),
            ApertiumAPYTranslation({}),
            BaiduTranslation({}),
        ):
            with self.subTest(service=machine.name):
                response = make_error_response(
                    "https://example.com/",
                    429,
                    json_data={
                        "responseStatus": 429,
                        "responseDetails": "Throttled",
                        "error_code": 54003,
                        "error_msg": "Throttled",
                    },
                )
                response.headers["Retry-After"] = "17"
                with self.assertRaises(MachineryRateLimitError) as raised:
                    machine.check_failure(response)
                self.assertEqual(machine.get_rate_limit_timeout(raised.exception), 17)

    def test_aws_errors(self) -> None:
        machine = AWSTranslation({})
        for code, status, limited in (
            ("TooManyRequestsException", 400, True),
            ("Throttling", 400, True),
            ("ThrottlingException", 400, True),
            ("RequestLimitExceeded", 400, True),
            ("UnknownError", 429, True),
            ("AccessDeniedException", 403, False),
        ):
            with self.subTest(code=code):
                error = ClientError(
                    {
                        "Error": {"Code": code, "Message": "Request failed"},
                        "ResponseMetadata": {
                            "HTTPStatusCode": status,
                            "HostId": "",
                            "RequestId": "test",
                            "RetryAttempts": 0,
                            "HTTPHeaders": {"retry-after": "23"},
                        },
                    },
                    "TranslateText",
                )
                self.assertEqual(machine.is_rate_limit_error(error), limited)
                self.assertEqual(machine.get_rate_limit_timeout(error), 23)

    def test_google_sdk_retry_info(self) -> None:
        machine = GoogleV3Translation({})
        info = RetryInfo()
        info.retry_delay.seconds = 75
        info.retry_delay.nanos = 1
        error = google_api_exceptions.ResourceExhausted("Throttled", details=[info])
        for exception in (
            error,
            google_api_exceptions.RetryError("Retries exhausted", error),
        ):
            with self.subTest(exception=type(exception)):
                self.assertTrue(machine.is_rate_limit_error(exception))
                self.assertEqual(machine.get_rate_limit_timeout(exception), 76)
        response = Mock(headers={"retry-after": "3"})
        header_error = google_api_exceptions.TooManyRequests(
            "Throttled", details=[info], response=response
        )
        self.assertEqual(machine.get_rate_limit_timeout(header_error), 3)
        rest_error = google_api_exceptions.ResourceExhausted(
            "Throttled",
            details=[
                {
                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                    "retryDelay": "4.1s",
                }
            ],
        )
        self.assertEqual(machine.get_rate_limit_timeout(rest_error), 5)
        negative_info = RetryInfo()
        negative_info.retry_delay.seconds = -1
        self.assertEqual(
            machine.get_rate_limit_timeout(
                google_api_exceptions.ResourceExhausted(
                    "Throttled", details=[negative_info]
                )
            ),
            60,
        )
        self.assertFalse(
            machine.is_rate_limit_error(
                google_api_exceptions.RetryError(
                    "Retries exhausted",
                    google_api_exceptions.InvalidArgument("Invalid"),
                )
            )
        )
        self.assertFalse(
            machine.is_rate_limit_error(
                google_api_exceptions.InvalidArgument("Invalid")
            )
        )
        self.assertEqual(
            machine.get_rate_limit_timeout(
                google_api_exceptions.ResourceExhausted("Throttled")
            ),
            60,
        )

    def test_sdk_translation_cooldown(self) -> None:
        for machine, method, error in (
            (
                AWSTranslation({}),
                "translate_text",
                ClientError(
                    {
                        "Error": {
                            "Code": "TooManyRequestsException",
                            "Message": "Throttled",
                        }
                    },
                    "TranslateText",
                ),
            ),
            (
                GoogleV3Translation({"project": "test", "location": "global"}),
                "translate_text",
                google_api_exceptions.ResourceExhausted("Throttled"),
            ),
        ):
            with (
                self.subTest(service=machine.name),
                mock_machinery_time(10000) as now,
            ):
                cache.clear()
                machine.cache_translations = False
                translate = machine._translate_sources  # ruff: ignore[private-member-access]
                client = Mock()
                machine.client = client
                request = getattr(client, method)
                request.side_effect = error
                with patch.object(machine, "report_error"):
                    with self.assertRaises(MachineTranslationError):
                        translate("en", "cs", [("Hello", None)])
                    self.assertTrue(machine.is_rate_limited())
                    self.assertEqual(
                        translate("en", "cs", [("Hello", None)]),
                        [[]],
                    )
                    request.assert_called_once()
                    now.return_value += 60
                    with self.assertRaises(MachineTranslationError):
                        translate("en", "cs", [("Hello", None)])
                    self.assertEqual(request.call_count, 2)

    @http_mock.activate
    def test_alibaba_translation_cooldown(self) -> None:
        machine = AlibabaTranslation(
            {"key": "key", "secret": "secret", "region": "cn-hangzhou"}
        )
        machine.cache_translations = False
        translate = machine._translate_sources  # ruff: ignore[private-member-access]
        for code, status in (
            ("Throttling", 400),
            ("Throttling.User", 400),
            ("Throttling.Api", 400),
            ("Unknown", 429),
        ):
            with self.subTest(code=code), mock_machinery_time(10000) as now:
                cache.clear()
                http_mock.register(
                    "POST",
                    AlibabaTranslationTest.API_URL,
                    json={"Code": code, "Message": "Throttled"},
                    status_code=status,
                    headers={"Retry-After": "17"},
                )
                with patch.object(machine, "report_error"):
                    with self.assertRaises(MachineryRateLimitError):
                        translate("en", "cs", [("Hello", None)])
                    call_count = len(http_mock.calls)
                    self.assertEqual(
                        translate("en", "cs", [("Hello", None)]),
                        [[]],
                    )
                    self.assertEqual(len(http_mock.calls), call_count)
                    now.return_value += 17
                    with self.assertRaises(MachineryRateLimitError):
                        translate("en", "cs", [("Hello", None)])
                    self.assertEqual(len(http_mock.calls), call_count + 1)

    def test_unrelated_error_with_retry_header(self) -> None:
        machine = DeepLTranslation({})
        response = make_error_response("https://example.com/", 400)
        response.headers["Retry-After"] = "17"
        error = HTTPError("Invalid", request=response.request, response=response)
        cache.clear()
        with (
            patch.object(machine, "report_error"),
            self.assertRaises(MachineTranslationError),
        ):
            machine._handle_download_error(error)  # ruff: ignore[private-member-access]
        self.assertFalse(machine.is_rate_limited())

    def test_rephrase_retry_delay(self) -> None:
        for asynchronous in (False, True):
            with (
                self.subTest(asynchronous=asynchronous),
                mock_machinery_time(10000) as now,
            ):
                cache.clear()
                machine = DeepLTranslation({})
                response = make_error_response(
                    "https://api.deepl.com/v2/write/rephrase", 429
                )
                response.headers["Retry-After"] = "7"
                error = HTTPError(
                    "Throttled", request=response.request, response=response
                )
                with (
                    patch.object(machine, "log_handled_error"),
                    patch.object(
                        machine,
                        "_collect_rephrase_candidates",
                        return_value=("de", [(0, "Hello", "Hallo")]),
                    ),
                    patch.object(
                        machine, "download_rephrased_translations", side_effect=error
                    ) as download,
                    patch.object(
                        machine, "adownload_rephrased_translations", side_effect=error
                    ) as adownload,
                ):
                    if asynchronous:
                        resolve = async_to_sync(machine._aappend_rephrase_suggestions)  # ruff: ignore[private-member-access]
                        request = adownload
                    else:
                        resolve = machine._append_rephrase_suggestions  # ruff: ignore[private-member-access]
                        request = download
                    resolve([[]], [], "de")
                    self.assertTrue(machine.is_rephrase_rate_limited())
                    self.assertFalse(machine.is_rate_limited())
                    resolve([[]], [], "de")
                    request.assert_called_once()
                    now.return_value += 7
                    resolve([[]], [], "de")
                    self.assertEqual(request.call_count, 2)


class MachineTranslationErrorLoggingTest(SimpleTestCase):
    def test_sanitize_machinery_error_keeps_status_and_provider_message(self) -> None:
        message = (
            "HTTPStatusError: Client error '429 Too Many Requests' for url "
            "'https://admin:pass'word@example.com/api'endpoint?key=SECRET&de=admin%40example.com#token'"
            ": Rate limit exceeded"
        )
        sanitized = sanitize_machinery_error(message)
        self.assertIn("429 Too Many Requests", sanitized)
        self.assertIn("Rate limit exceeded", sanitized)
        self.assertIn("[redacted URL]", sanitized)
        for secret in (
            "pass'word",
            "word@example.com",
            "api'endpoint",
            "SECRET",
            "admin%40example.com",
            "#token",
        ):
            self.assertNotIn(secret, sanitized)

    def test_language_discovery_error_hides_request_url(self) -> None:
        machine = YandexTranslation({"key": "SECRET"})
        machine.__dict__["supported_languages"] = set()
        response = make_error_response(
            "https://translate.yandex.net/api/v1.5/tr.json/getLangs?key=SECRET",
            429,
        )
        with self.assertRaises(HTTPError) as raised:
            response.raise_for_status()
        machine.supported_languages_error = raised.exception
        machine.supported_languages_error_age = float("inf")

        with self.assertRaises(MachineTranslationError) as exposed:
            machine.get_languages(Mock(code="en"), Mock(code="cs"))

        self.assertIn("429 Too Many Requests", str(exposed.exception))
        self.assertNotIn("SECRET", str(exposed.exception))
        self.assertNotIn("key=", str(exposed.exception))

    def test_supplemental_log_output(self) -> None:
        for message, extra in (
            ("ValueError: Provider failed", None),
            ("Provider failed", None),
            ("failed", None),
            ("ValueError: Provider failed: Quota exceeded", "Quota exceeded"),
            ("x" * 250, "x" * 200),
        ):
            with self.subTest(message=message):
                machine = DummyTranslation({})
                error = ValueError("Provider failed")
                with (
                    patch.object(machine, "get_error_message", return_value=message),
                    patch(
                        "weblate.machinery.base.report_error",
                        wraps=report_exception,
                    ) as report_error,
                    patch("weblate.utils.errors.record_error") as record_error,
                    self.assertLogs("weblate.errors", level="WARNING") as logs,
                    self.assertRaises(MachineTranslationError) as raised,
                ):
                    machine._handle_download_error(error)  # ruff: ignore[private-member-access]

                self.assertEqual(str(raised.exception), message)
                self.assertIs(raised.exception.__cause__, error)
                report_error.assert_called_once_with(
                    "machinery[Dummy]: Could not fetch translations",
                    exception=error,
                    extra_log=extra,
                )
                record_error.assert_called_once()
                self.assertIs(record_error.call_args.kwargs["exception"], error)
                expected = [
                    "machinery[Dummy]: Could not fetch translations: ValueError: Provider failed"
                ]
                if extra:
                    expected.append(
                        f"machinery[Dummy]: Could not fetch translations: ValueError: {extra}"
                    )
                self.assertEqual(
                    [record.getMessage() for record in logs.records], expected
                )

    def test_deepl_quota_explanation(self) -> None:
        machine = DeepLTranslation({"key": "x"})
        response = make_error_response("https://api.deepl.com/v2/translate", 456)
        with self.assertRaises(HTTPError) as original:
            machine.check_failure(response)
        with (
            patch.object(machine, "set_rate_limit") as set_rate_limit,
            patch("weblate.machinery.base.report_error") as report_error,
            self.assertRaises(MachineTranslationError) as raised,
        ):
            machine._handle_download_error(original.exception)  # ruff: ignore[private-member-access]
        message = "Quota exceeded. The character limit has been reached."
        self.assertEqual(str(raised.exception), message)
        set_rate_limit.assert_called_once_with(machine.rate_limit_window)
        report_error.assert_called_once_with(
            "machinery[DeepL]: Could not fetch translations",
            exception=original.exception,
            extra_log=message,
        )

    def test_http_details_already_logged(self) -> None:
        machine = DeepLTranslation({"key": "x"})
        response = make_error_response(
            "https://api.deepl.com/v2/translate",
            400,
            json_data={"message": "Invalid request"},
        )
        with self.assertRaises(HTTPError) as original:
            machine.check_failure(response)
        with (
            patch("weblate.machinery.base.report_error") as report_error,
            self.assertRaises(MachineTranslationError),
        ):
            machine._handle_download_error(original.exception)  # ruff: ignore[private-member-access]
        self.assertIsNone(report_error.call_args.kwargs["extra_log"])

    def test_untrusted_response_details(self) -> None:
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
                "base_url": "https://custom.example.com/",
                "_project": Mock(),
            }
        )
        response = make_error_response(
            "https://custom.example.com/v1", 400, json_data={"message": "Top secret"}
        )
        with self.assertRaises(HTTPError) as original:
            machine.check_failure(response)
        with (
            patch("weblate.machinery.base.report_error", wraps=report_exception),
            patch("weblate.utils.errors.record_error"),
            self.assertLogs("weblate.errors", level="WARNING") as logs,
            self.assertRaises(MachineTranslationError),
        ):
            machine._handle_download_error(original.exception)  # ruff: ignore[private-member-access]
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn("Top secret", logs.output[0])

    def test_machine_translation_error_identity(self) -> None:
        machine = DummyTranslation({})
        error = MachineryRateLimitError("Too many requests")
        with (
            patch.object(machine, "set_rate_limit") as set_rate_limit,
            patch.object(machine, "get_error_message") as extract,
            patch("weblate.machinery.base.report_error") as report_error,
            self.assertRaises(MachineryRateLimitError) as raised,
        ):
            machine._handle_download_error(error)  # ruff: ignore[private-member-access]
        self.assertIs(raised.exception, error)
        extract.assert_not_called()
        set_rate_limit.assert_called_once_with(machine.rate_limit_window)
        report_error.assert_called_once_with(
            "machinery[Dummy]: Could not fetch translations",
            exception=error,
            extra_log=None,
        )


class MachineTranslationCleanupTest(SimpleTestCase):
    def test_many_placeholders_restore_in_one_pass(self) -> None:
        machine = DummyTranslation({})
        replacements = {
            f"[X{index * 8}X]": f"{{name{index}}}" for index in range(20_000)
        }
        text = " ".join(replacements)
        self.assertEqual(
            machine.uncleanup_text(replacements, text), " ".join(replacements.values())
        )

    def test_unknown_and_spaced_placeholders(self) -> None:
        machine = DummyTranslation({})
        self.assertEqual(
            machine.uncleanup_text(
                {"[X0X]": "[X8X]", "[X8X]": "done"},
                "[X0X ] [X8X] [X999X]",
            ),
            "[X8X] done [X999X]",
        )

    def test_repeated_placeholder_restore_is_limited(self) -> None:
        machine = DummyTranslation({})
        replacements = {"[X0X]": "X" * 8000}
        self.assertEqual(
            machine.uncleanup_text(replacements, "[X0X]" * 100), "X" * 800_000
        )
        with self.assertRaises(MachineTranslationError):
            machine.uncleanup_text(replacements, "[X0X]" * 200)

    def test_repeated_xml_placeholder_restore_is_limited(self) -> None:
        machine = DeepLTranslation({})
        placeholder = '<x id="0"></x>'
        replacements = {placeholder: "X" * 8000}
        self.assertEqual(
            machine.uncleanup_text(replacements, placeholder * 100), "X" * 800_000
        )
        with self.assertRaises(MachineTranslationError):
            machine.uncleanup_text(replacements, placeholder * 200)

    def test_placeholder_restore_limit_is_shared_by_results(self) -> None:
        machine = DummyTranslation({})
        replacements = {"[X0X]": "X" * 8000}

        def get_results(count: int) -> list[TranslationResultDict]:
            return [
                {
                    "text": "[X0X]" * 50,
                    "quality": machine.max_score,
                    "service": machine.name,
                    "source": "[X0X]",
                }
                for _ in range(count)
            ]

        results = get_results(2)
        machine.uncleanup_results(replacements, results)
        self.assertEqual(
            [(len(item["text"]), len(item["source"])) for item in results],
            [(400_000, 8000)] * 2,
        )
        with self.assertRaises(MachineTranslationError):
            machine.uncleanup_results(replacements, get_results(3))

    def test_placeholder_restore_limit_is_shared_by_downloaded_batch(self) -> None:
        machine = DummyTranslation({})

        def get_batch(count: int):
            sources = [f"source-{index}" for index in range(count)]
            plan = TranslationDownloadPlan(
                output=[[] for _ in sources],
                pending={
                    source: [(index, None, source, {"[X0X]": "X" * 8000})]
                    for index, source in enumerate(sources)
                },
                pending_units=dict.fromkeys(sources),
                pending_texts={source: source for source in sources},
                pending_occurrences=dict.fromkeys(sources, 0),
                cache_keys=dict.fromkeys(sources),
            )
            translations = {
                source: [
                    {
                        "text": "[X0X]" * 50,
                        "source": "[X0X]",
                        "quality": machine.max_score,
                        "service": machine.name,
                    }
                ]
                for source in sources
            }
            return plan, translations

        plan, translations = get_batch(2)
        # ruff: ignore[private-member-access]
        machine._apply_downloaded_translations(plan, list(plan.pending), translations)
        self.assertEqual(
            [len(items[0]["text"]) for items in plan.output], [400_000] * 2
        )

        plan, translations = get_batch(3)
        with self.assertRaises(MachineTranslationError):
            # ruff: ignore[private-member-access]
            machine._apply_downloaded_translations(
                plan, list(plan.pending), translations
            )

    def test_cyrillic_placeholder_shape(self) -> None:
        machine = CyrTranslitTranslation({})
        self.assertEqual(
            machine.uncleanup_text({"[___12___]": "%s"}, "[___12___ ]"), "%s"
        )

    def test_llm_spaced_placeholder_shape(self) -> None:
        machine = BaseLLMTranslation({})
        self.assertEqual(
            machine.uncleanup_text({"@@PH12@@": "%s"}, "@@PH12@ @ @@PH999@@"),
            "%s @@PH999@@",
        )

    def test_xml_placeholders_restore_in_one_pass(self) -> None:
        machine = GoogleV3Translation({})
        replacements = {
            '<span translate="no" id="7">&lt;b&gt;</span>': "&lt;b&gt;",
            '<br translate="no">': "\n",
        }
        self.assertEqual(
            machine.uncleanup_text(
                replacements,
                '<span translate="no" id="7">&lt;b&gt;</span><br translate="no">',
            ),
            "<b>\n",
        )

    def test_html_attributes_can_be_translated(self) -> None:
        source = '<img src="save.svg" alt="Save {0}" title=File>'
        unit = make_unit(code="cs", source=source, flags="safe-html,java-format")
        machine = DummyTranslation({})
        text, replacements = machine.cleanup_text(source, unit)
        self.assertCountEqual(
            replacements.values(), ['<img src="save.svg" alt="', "{0}", '" title=File>']
        )
        self.assertNotIn("File", text)
        translated = text.replace("Save", "Uložit")
        self.assertEqual(
            machine.uncleanup_text(replacements, translated),
            '<img src="save.svg" alt="Uložit {0}" title=File>',
        )

    def test_rst_reference_remains_placeholder(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs", source=r"Hello, :ref:`docker-volume`!", flags="rst-text"
        )
        self.assertEqual(
            machine_translation.cleanup_text(unit.source, unit),
            ("Hello, [X7X]!", {"[X7X]": r":ref:`docker-volume`"}),
        )
        self.assertEqual(
            machine_translation.translate(unit),
            [
                [
                    {
                        "quality": 100,
                        "service": "Dummy",
                        "source": r"Hello, :ref:`docker-volume`!",
                        "original_source": r"Hello, :ref:`docker-volume`!",
                        "text": r"Nazdar :ref:`docker-volume`!",
                    }
                ]
            ],
        )

    def test_rst_suffix_reference_remains_placeholder(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs", source=r"Hello, `docker-volume`:ref:!", flags="rst-text"
        )
        self.assertEqual(
            machine_translation.cleanup_text(unit.source, unit),
            ("Hello, [X7X]!", {"[X7X]": r"`docker-volume`:ref:"}),
        )

    def test_rst_file_role_roundtrip(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs",
            source=r"Hello, :file:`C:\Windows\System.exe`!",
            flags="rst-text",
        )
        replaced, replacements = machine_translation.cleanup_text(unit.source, unit)
        self.assertEqual(
            (replaced, replacements),
            (
                r"Hello, [X7X]C:\Windows\System.exe[X35X]!",
                {
                    "[X7X]": ":file:`",
                    "[X35X]": "`",
                },
            ),
        )
        self.assertEqual(
            machine_translation.uncleanup_text(
                replacements,
                r"Ahoj, [X7X]C:\Windows\System.exe[X35X]!",
            ),
            r"Ahoj, :file:`C:\Windows\System.exe`!",
        )

    def test_rst_builtin_translatable_role_roundtrip(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs",
            source="Hello, :Code:`Save`!",
            flags="rst-text",
        )
        replaced, replacements = machine_translation.cleanup_text(unit.source, unit)
        self.assertEqual(
            (replaced, replacements),
            (
                "Hello, [X7X]Save[X18X]!",
                {
                    "[X7X]": ":Code:`",
                    "[X18X]": "`",
                },
            ),
        )
        self.assertEqual(
            machine_translation.uncleanup_text(
                replacements,
                "Ahoj, [X7X]Ulozit[X18X]!",
            ),
            "Ahoj, :Code:`Ulozit`!",
        )

    def test_rst_suffix_translatable_role_roundtrip(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs",
            source="Hello, `Save`:guilabel:!",
            flags="rst-text",
        )
        replaced, replacements = machine_translation.cleanup_text(unit.source, unit)
        self.assertEqual(
            (replaced, replacements),
            (
                "Hello, [X7X]Save[X12X]!",
                {
                    "[X7X]": "`",
                    "[X12X]": "`:guilabel:",
                },
            ),
        )
        self.assertEqual(
            machine_translation.uncleanup_text(
                replacements,
                "Ahoj, [X7X]Ulozit[X12X]!",
            ),
            "Ahoj, `Ulozit`:guilabel:!",
        )

    def test_rst_translatable_role_roundtrip(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs",
            source=(
                "Hello, :guilabel:`Sign out` and :ref:`review workflow <reviews>`!"
            ),
            flags="rst-text",
        )
        replaced, replacements = machine_translation.cleanup_text(unit.source, unit)
        self.assertEqual(
            (replaced, replacements),
            (
                "Hello, [X7X]Sign out[X26X] and [X32X]review workflow[X53X]!",
                {
                    "[X7X]": ":guilabel:`",
                    "[X26X]": "`",
                    "[X32X]": ":ref:`",
                    "[X53X]": " <reviews>`",
                },
            ),
        )
        self.assertEqual(
            machine_translation.uncleanup_text(
                replacements,
                "Ahoj, [X7X]Odhlásit se[X26X] a [X32X]pracovní postup kontroly[X53X]!",
            ),
            "Ahoj, :guilabel:`Odhlásit se` a :ref:`pracovní postup kontroly <reviews>`!",
        )

    def test_rst_role_duplicate_fragment_roundtrip(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs",
            source="Use ``:ref:`foo``` syntax, then see :ref:`foo`.",
            flags="rst-text",
        )
        replaced, replacements = machine_translation.cleanup_text(unit.source, unit)
        self.assertEqual(
            (replaced, replacements),
            (
                "Use ``:ref:`foo``` syntax, then see [X36X].",
                {"[X36X]": ":ref:`foo`"},
            ),
        )

    def test_rst_escaped_role_example_roundtrip(self) -> None:
        machine_translation = DummyTranslation({})
        unit = make_unit(
            code="cs",
            source=r"Use \:ref:`foo` literally, then see :ref:`foo`.",
            flags="rst-text",
        )
        replaced, replacements = machine_translation.cleanup_text(unit.source, unit)
        self.assertEqual(
            (replaced, replacements),
            (
                r"Use \:ref:`foo` literally, then see [X36X].",
                {"[X36X]": ":ref:`foo`"},
            ),
        )


class GlossaryTranslationTest(BaseMachineTranslationTest):
    """Test case for glossary translation functionality."""

    MACHINE_CLS = DummyGlossaryTranslation

    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    # pylint: disable-next=arguments-differ
    def test_translate(self) -> None:
        """Test glossary translation."""
        machine = self.get_machine()
        self.assertEqual(machine.list_glossaries(), {})
        list_glossaries_patcher = patch.object(
            DummyGlossaryTranslation,
            "list_glossaries",
            Mock(
                side_effect=[
                    # with stale glossary
                    {
                        "weblate:1:en:cs:2d9a814c5f6321a8": "weblate:1:en:cs:2d9a814c5f6321a8"
                    },
                    # with new glossary
                    {
                        "weblate:1:en:cs:9e250d830c11d70f": "weblate:1:en:cs:9e250d830c11d70f"
                    },
                    # with no glossary
                    {},
                ]
            ),
        )
        list_glossaries_patcher.start()
        super().test_translate()
        list_glossaries_patcher.stop()

    def test_glossary_cleanup(self) -> None:
        """
        Test cleanup of glossary TSV content.

        Any problematic leading character is removed from term
        Leading and trailing whitespaces are stripped
        """
        unit = make_unit(code="cs", source="foo", target="bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")

        # prohibited characters cleaned
        unit = make_unit(code="cs", source="=foo", target="=bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="+foo", target="+bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="-foo", target="-bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="@foo", target="@bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="|foo", target="|bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="%foo", target="%bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")

        # multiple prohibited characters are cleaned
        unit = make_unit(code="cs", source="==foo", target="==bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")

        # whitespace correctly stripped
        unit = make_unit(code="cs", source=" foo  ", target=" bar  ")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")

        # whitespaces after prohibited characters correctly stripped
        unit = make_unit(code="cs", source="% foo  ", target="% bar  ")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="% foo  ", target="% % bar  ")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")

        # other Unicode whitespaces are correctly stripped
        unit = make_unit(code="cs", source="\r- foo", target="bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="|\u00a0foo", target="bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="\n\nfoo", target="bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")
        unit = make_unit(code="cs", source="%\u2002foo  ", target="%bar")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo\tbar")

        # no character cleaned
        unit = make_unit(code="cs", source="foo=", target="bar=")
        self.assertEqual(render_glossary_units_tsv([unit]), "foo=\tbar=")
        unit = make_unit(code="cs", source=":foo", target=":bar")
        self.assertEqual(render_glossary_units_tsv([unit]), ":foo\t:bar")

    def test_glossary_changes_invalidates_result_cache(self) -> None:
        machine = self.get_machine(use_cache=True)
        source_text = "Hello, world!"
        unit = make_unit(code="cs", source=source_text, target="")

        with (
            patch.object(
                DummyGlossaryTranslation,
                "list_glossaries",
                return_value={
                    "weblate:1:en:cs:9e250d830c11d70f": "weblate:1:en:cs:9e250d830c11d70f"
                },
            ),
            patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar"),
        ):
            machine.translate(unit, threshold=75)
            cache_key, result = machine.get_cached(
                unit, "en", "cs", source_text, 75, {}
            )
            self.assertIsNotNone(cache_key)
            self.assertGreater(len(result), 0)
            self.assertIsNotNone(result)

        with patch(
            "weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar-edit"
        ):
            new_cache_key, new_result = machine.get_cached(
                unit, "en", "cs", source_text, 75, {}
            )
            self.assertIsNone(new_result)
            self.assertNotEqual(cache_key, new_cache_key)

    def test_translate_sources_accepts_unit_none(self) -> None:
        class TestMachine(DummyGlossaryTranslation):
            def translate_sources_for_test(self):
                return self._translate_sources("en", "cs", [("Hello, world!", None)])

        machine = TestMachine(self.CONFIGURATION)
        machine.delete_cache()
        machine.cache_translations = True

        with (
            patch.object(
                machine,
                "cleanup_text",
                side_effect=AssertionError("cleanup_text requires a unit"),
            ),
            patch(
                "weblate.glossary.models.get_glossary_tsv",
                side_effect=AssertionError("glossary cache parts require a unit"),
            ),
        ):
            translations = machine.translate_sources_for_test()

        self.assertEqual(translations[0][0]["text"], "Nazdar světe!")


class GlosbeTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = GlosbeTranslation
    EXPECTED_LEN = 1
    NOTSUPPORTED = None

    def mock_empty(self) -> None:
        response = copy(GLOSBE_JSON)
        response["tuc"] = []
        http_mock.register("GET", "https://glosbe.com/gapi/translate", json=response)

    def mock_response(self) -> None:
        http_mock.register("GET", "https://glosbe.com/gapi/translate", json=GLOSBE_JSON)

    def mock_error(self) -> None:
        http_mock.register(
            "GET",
            "https://glosbe.com/gapi/translate",
            json=GLOSBE_JSON,
            status_code=429,
        )

    @http_mock.activate
    def test_ratelimit(self) -> None:
        """Test rate limit response handling."""
        # This raises an exception
        self.test_error()
        # The second call should not perform due to rate limiting being cached
        machine = self.MACHINE_CLS(self.get_configuration())
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, 0, machine=machine
        )

    @http_mock.activate
    def test_ratelimit_set(self) -> None:
        """Test manual setting of rate limit."""
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        machine.set_rate_limit()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, 0, machine=machine
        )


class MyMemoryTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = MyMemoryTranslation
    EXPECTED_LEN = 3
    NOTSUPPORTED = "ia"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "email": "test@weblate.org",
        "username": "user",
        "key": "key",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_response(self) -> None:
        http_mock.register(
            "GET", "https://mymemory.translated.net/api/get", json=MYMEMORY_JSON
        )

    @http_mock.activate
    def test_non_json_error_response_falls_back_to_http_error(self) -> None:
        http_mock.register(
            "GET",
            "https://mymemory.translated.net/api/get",
            text=(
                "<html><head><title>403 Forbidden</title></head><body>"
                "<center><h1>403 Forbidden</h1></center></body></html>"
            ),
            headers={"Content-Type": "text/html"},
            status_code=403,
        )

        with self.assertRaises(MachineTranslationError) as raised:
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)

        self.assertIsInstance(raised.exception.__cause__, HTTPError)
        self.assertIn("403 Forbidden", str(raised.exception))
        for secret in ("key=", "de=", "user=", "test%40weblate.org"):
            self.assertNotIn(secret, str(raised.exception))


class ApertiumAPYTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = ApertiumAPYTranslation
    ENGLISH = "eng"
    SUPPORTED = "spa"
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "url": "http://apertium.example.com",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_response(self) -> None:
        http_mock.register(
            "GET",
            "http://apertium.example.com/listPairs",
            json={
                "responseStatus": 200,
                "responseData": [{"sourceLanguage": "eng", "targetLanguage": "spa"}],
            },
        )
        http_mock.register(
            "GET",
            "http://apertium.example.com/translate",
            json={
                "responseData": {"translatedText": "Mundial"},
                "responseDetails": None,
                "responseStatus": 200,
            },
        )

    @http_mock.activate
    def test_english_map(self) -> None:
        self.mock_response()
        super().test_english_map()
        http_mock.assert_call_count("http://apertium.example.com/listPairs", 1)

    @http_mock.activate
    def test_validate_settings(self) -> None:
        self.mock_response()
        machine = self.get_machine()
        machine.validate_settings()
        self.assertEqual(len(http_mock.calls), 2)
        call_2 = http_mock.calls[1]
        params = get_request_params(call_2.request)
        self.assertIn("langpair", params)
        self.assertEqual("eng|spa", params["langpair"])

    @http_mock.activate
    def test_translations_cache(self) -> None:
        self.mock_response()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(len(http_mock.calls), 2)
        http_mock.reset()
        # New instance should use cached languages and translations
        machine = self.MACHINE_CLS(self.get_configuration())
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(len(http_mock.calls), 0)


class MicrosoftCognitiveTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = MicrosoftCognitiveTranslation
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
        "endpoint_url": "api.cognitive.microsoft.com",
        "base_url": "api.cognitive.microsofttranslator.com",
        "region": "",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_token_response(self, url: str) -> None:
        def request_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            self.assertEqual(request.headers["Ocp-Apim-Subscription-Key"], "KEY")
            return httpx2.Response(200, headers={}, text="TOKEN")

        http_mock.register_callback("POST", url, callback=request_callback)

    def mock_response(self) -> None:
        self.mock_token_response(
            "https://api.cognitive.microsoft.com/sts/v1.0/issueToken"
        )
        http_mock.register(
            "GET",
            "https://api.cognitive.microsofttranslator.com/languages?api-version=3.0",
            json=MS_SUPPORTED_LANG_RESP,
        )
        http_mock.register(
            "POST",
            "https://api.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=cs&category=general&textType=html",
            json=MICROSOFT_RESPONSE,
        )
        http_mock.register(
            "POST",
            "https://api.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=de&category=general&textType=html",
            json=MICROSOFT_RESPONSE,
        )
        http_mock.register(
            "POST",
            "https://api.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=de&category=&textType=html",
            json=MICROSOFT_RESPONSE,
        )

    def test_map_codes(self) -> None:
        machine = self.get_machine()
        self.assertEqual(machine.map_language_code("zh_Hant"), "zh-Hant")
        self.assertEqual(machine.map_language_code("zh_TW"), "zh-Hant")
        self.assertEqual(machine.map_language_code("fr_CA"), "fr-ca")
        self.assertEqual(machine.map_language_code("iu_Latn"), "iu-Latn")

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    @http_mock.activate
    @override_settings(OFFER_HOSTING=False)
    def test_project_validation_blocks_private_base_url_resolution_before_request(
        self, mocked_getaddrinfo
    ) -> None:
        form = self.MACHINE_CLS.settings_form(
            self.MACHINE_CLS,
            data=self.CONFIGURATION,
            allow_private_targets=False,
        )

        with patch.object(self.MACHINE_CLS, "get_headers", return_value={}):
            self.assertFalse(form.is_valid())

        mocked_getaddrinfo.assert_called_once_with(
            "api.cognitive.microsofttranslator.com", None, 0, 1, 0, 0
        )
        self.assertEqual(len(http_mock.calls), 0)
        self.assertIn("internal or non-public address", str(form.non_field_errors()))


class MicrosoftCognitiveTranslationRegionTest(MicrosoftCognitiveTranslationTest):
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
        "endpoint_url": "api.cognitive.microsoft.com",
        "base_url": "api.cognitive.microsofttranslator.com",
        "region": "westeurope",
    }

    def mock_response(self) -> None:
        self.mock_token_response(
            "https://westeurope.api.cognitive.microsoft.com/sts/v1.0/issueToken"
        )
        http_mock.register(
            "GET",
            "https://api.cognitive.microsofttranslator.com/languages?api-version=3.0",
            json=MS_SUPPORTED_LANG_RESP,
        )
        http_mock.register(
            "POST",
            "https://api.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=cs&category=general&textType=html",
            json=MICROSOFT_RESPONSE,
        )
        http_mock.register(
            "POST",
            "https://api.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=de&category=general&textType=html",
            json=MICROSOFT_RESPONSE,
        )
        http_mock.register(
            "POST",
            "https://api.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=de&category=&textType=html",
            json=MICROSOFT_RESPONSE,
        )

    @http_mock.activate
    def test_validate_settings_uses_regional_token_host(self) -> None:
        self.mock_response()
        self.get_machine().validate_settings()

        token_call = http_mock.calls[0]
        self.assertEqual(
            token_call.request.url,
            "https://westeurope.api.cognitive.microsoft.com/sts/v1.0/issueToken",
        )

    @http_mock.activate
    def test_region_rejects_url_delimiters_before_request(self) -> None:
        form = self.MACHINE_CLS.settings_form(
            self.MACHINE_CLS,
            data={**self.CONFIGURATION, "region": "127.0.0.1:11434/"},
            allow_private_targets=False,
        )

        self.assertFalse(form.is_valid())

        self.assertEqual(len(http_mock.calls), 0)
        self.assertIn("valid Azure region name", str(form.errors["region"]))

    @http_mock.activate
    def test_regional_host_string_payload_raises_error(self) -> None:
        machine = self.MACHINE_CLS(
            {
                **self.CONFIGURATION,
                "base_url": "api-eur.cognitive.microsofttranslator.com",
            }
        )
        self.mock_token_response(
            "https://westeurope.api.cognitive.microsoft.com/sts/v1.0/issueToken"
        )
        http_mock.register(
            "GET",
            "https://api-eur.cognitive.microsofttranslator.com/languages?api-version=3.0",
            json=MS_SUPPORTED_LANG_RESP,
        )
        http_mock.register(
            "POST",
            "https://api-eur.cognitive.microsofttranslator.com/"
            "translate?api-version=3.0&from=en&to=cs&category=general&textType=html",
            json="Regional host error",
        )

        with self.assertRaisesRegex(MachineTranslationError, "Regional host error"):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0, machine=machine)


class GoogleTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = GoogleTranslation
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "GET", f"{GOOGLE_API_ROOT}languages", text="", status_code=500
        )
        http_mock.register("POST", GOOGLE_API_ROOT, text="", status_code=500)

    def mock_response(self) -> None:
        def languages_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            self.assertEqual(request.headers["X-Goog-Api-Key"], "KEY")
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "data": {
                            "languages": [
                                {"language": "en"},
                                {"language": "iw"},
                                {"language": "cs"},
                            ]
                        }
                    }
                ),
            )

        def translate_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            self.assertEqual(request.headers["X-Goog-Api-Key"], "KEY")
            payload = load_request_json(request)
            self.assertEqual(payload["source"], "en")
            self.assertIn(payload["target"], {"cs", "de"})
            self.assertIn(payload["q"], {self.SOURCE_TRANSLATED, "test"})
            self.assertEqual(payload["format"], "text")
            self.assertNotIn("key", payload)
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {"data": {"translations": [{"translatedText": "svet"}]}}
                ),
            )

        http_mock.register_callback(
            "GET",
            f"{GOOGLE_API_ROOT}languages",
            callback=languages_callback,
        )
        http_mock.register_callback(
            "POST",
            GOOGLE_API_ROOT,
            callback=translate_callback,
        )

    @http_mock.activate
    def test_ratelimit_set(self) -> None:
        """Test manual setting of rate limit."""
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        machine.set_rate_limit()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, 0, machine=machine
        )


class GoogleV3TranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = GoogleV3Translation
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "project": "translating-7586",
        "location": "global",
        "credentials": GOOGLEV3_KEY,
    }

    def test_service_account_token_url_is_fixed(self) -> None:
        valid_info = json.loads(GOOGLEV3_KEY)
        for token_uri in (
            "http://127.0.0.1/token",
            "http://169.254.169.254/latest/meta-data/",
            "https://attacker.example/redirect",
            "https://oauth2.googleapis.com/token?redirect=1",
            ["https://oauth2.googleapis.com/token"],
            None,
        ):
            with self.subTest(token_uri=token_uri):
                info = {**valid_info, "token_uri": token_uri}
                if token_uri is None:
                    del info["token_uri"]
                machine = GoogleV3Translation(
                    {**self.CONFIGURATION, "credentials": json.dumps(info)}
                )
                form = GoogleV3Translation.settings_form(
                    GoogleV3Translation,
                    data={
                        **machine.settings,
                        "bucket_name": "",
                    },
                    allow_private_targets=False,
                )
                self.assertFalse(form.is_valid())
                self.assertIn("credentials", form.errors)
                with patch.object(
                    service_account.Credentials, "from_service_account_info"
                ) as sdk_credentials:
                    for client_name in ("client", "storage_client"):
                        with self.assertRaises(ValueError):
                            getattr(machine, client_name)
                sdk_credentials.assert_not_called()

        machine = GoogleV3Translation(
            {**self.CONFIGURATION, "credentials": json.dumps([valid_info])}
        )
        form = GoogleV3Translation.settings_form(
            GoogleV3Translation,
            data={**machine.settings, "bucket_name": ""},
            allow_private_targets=False,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("credentials", form.errors)
        self.assertIn("must be a JSON object", str(form.errors["credentials"]))
        with patch.object(
            service_account.Credentials, "from_service_account_info"
        ) as sdk_credentials:
            for client_name in ("client", "storage_client"):
                with self.assertRaises(ValueError):
                    getattr(machine, client_name)
        sdk_credentials.assert_not_called()

    def test_valid_service_account_token_url_reaches_both_clients(self) -> None:
        for token_uri in (
            "https://oauth2.googleapis.com/token",
            "https://accounts.google.com/o/oauth2/token",
        ):
            with self.subTest(token_uri=token_uri):
                info = {**json.loads(GOOGLEV3_KEY), "token_uri": token_uri}
                machine = GoogleV3Translation(
                    {**self.CONFIGURATION, "credentials": json.dumps(info)}
                )
                form = GoogleV3Translation.settings_form(
                    GoogleV3Translation,
                    data={**machine.settings, "bucket_name": ""},
                    allow_private_targets=False,
                )
                with patch.object(GoogleV3Translation, "validate_settings"):
                    self.assertTrue(form.is_valid(), form.errors)
                with (
                    patch.object(
                        service_account.Credentials, "from_service_account_info"
                    ) as sdk_credentials,
                    patch("weblate.machinery.googlev3.TranslationServiceClient"),
                    patch("weblate.machinery.googlev3.storage.Client"),
                ):
                    _ = machine.client
                    _ = machine.storage_client
                self.assertEqual(sdk_credentials.call_count, 2)
                for call_args in sdk_credentials.call_args_list:
                    self.assertEqual(call_args.args[0]["token_uri"], token_uri)

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_languages(self) -> None:
        # Mock get supported languages
        patcher = patch.object(
            TranslationServiceClient,
            "get_supported_languages",
            Mock(
                return_value=SupportedLanguages(
                    {
                        "languages": [
                            {"language_code": "cs"},
                            {"language_code": "en"},
                            {"language_code": "es"},
                        ]
                    }
                )
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def mock_response(self) -> None:
        self.mock_languages()

        # Mock translate
        patcher = patch.object(
            TranslationServiceClient,
            "translate_text",
            Mock(
                return_value=TranslateTextResponse(
                    {"translations": [{"translated_text": "Ahoj"}]}
                ),
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_mapping(self) -> None:
        machine = self.get_machine()
        self.assertEqual(
            list(
                machine.get_language_possibilities(Language.objects.get(code="zh_Hant"))
            ),
            ["zh-TW", "zh"],
        )
        self.assertEqual(
            list(
                machine.get_language_possibilities(
                    Language.objects.get(code="zh_Hant_HK")
                )
            ),
            ["zh-Hant-HK", "zh-TW", "zh"],
        )

    def test_replacements(self) -> None:
        machine_translation = self.get_machine()
        unit = make_unit(code="cs", source="Hello,\n%s!", flags="c-format")
        replaced = 'Hello,<br translate="no"><span translate="no" id="7">%s</span>!'
        replacements = {
            '<br translate="no">': "\n",
            '<span translate="no" id="7">%s</span>': "%s",
        }
        self.assertEqual(
            machine_translation.cleanup_text(unit.source, unit),
            (replaced, replacements),
        )
        self.assertEqual(
            unit.source, machine_translation.uncleanup_text(replacements, replaced)
        )

    # set glossary_count_limit to 1 to also trigger delete_oldest_glossary
    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    @patch("weblate.machinery.googlev3.GoogleV3Translation.glossary_count_limit", new=1)
    def test_glossary(self) -> None:
        self.mock_languages()
        self.mock_glossary_responses()
        machine = self.get_machine()
        machine.settings["bucket_name"] = "test-bucket"
        machine.delete_cache()

        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )

    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    @patch("weblate.machinery.googlev3.GoogleV3Translation.glossary_count_limit", new=1)
    def test_glossary_with_exception(self) -> None:
        self.mock_languages()
        self.mock_glossary_responses()
        machine = self.get_machine()
        machine.settings["bucket_name"] = "test-bucket"
        machine.delete_cache()

        mock_blob = self.mock_blob(fail_delete=True)
        mock_bucket = self.mock_bucket(mock_blob)

        with (
            patch.object(
                TranslationServiceClient,
                "create_glossary",
                Mock(
                    side_effect=google_api_exceptions.AlreadyExists(
                        "Glossary already exists"
                    )
                ),
            ),
            patch.object(
                TranslationServiceClient,
                "delete_glossary",
                Mock(
                    side_effect=google_api_exceptions.NotFound("Glossary was not found")
                ),
            ),
            patch(
                "google.cloud.storage.Client", new=self.mock_storage_client(mock_bucket)
            ),
        ):
            self.assert_translate(
                self.SUPPORTED,
                self.SOURCE_TRANSLATED,
                self.EXPECTED_LEN,
                machine=machine,
            )

    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    @patch("weblate.machinery.googlev3.GoogleV3Translation.glossary_count_limit", new=1)
    def test_glossary_with_calls_check(self) -> None:
        self.mock_languages()
        self.mock_glossary_responses()
        machine = self.get_machine()
        machine.settings["bucket_name"] = "test-bucket"
        machine.delete_cache()

        with patch(
            "weblate.machinery.googlev3.GoogleV3Translation.delete_glossary"
        ) as delete_glossary_method:
            self.assert_translate(
                self.SUPPORTED,
                self.SOURCE_TRANSLATED,
                self.EXPECTED_LEN,
                machine=machine,
            )
            delete_glossary_method.assert_has_calls(
                [
                    call("weblate__1__en__cs__a85e314d2f7614eb"),
                    call("weblate__1__en__it__2d9a814c5f6321a8"),
                ]
            )

    def mock_glossary_responses(self) -> None:
        """
        Mock the responses for Google Cloud Translate V3 API.

        Patches list_glossaries, create_glossary, delete_glossary, translate_text
        and also the storage client.
        """

        def _glossary(name: str, submit_time: datetime) -> Glossary:
            """Return a mock Glossary object with given name and submit time."""
            return Glossary(
                display_name=name,
                submit_time=submit_time,
            )

        # Mock list glossaries
        list_glossaries_patcher = patch.object(
            TranslationServiceClient,
            "list_glossaries",
            Mock(
                side_effect=[
                    # with stale glossary and another glossary
                    [
                        _glossary(
                            "weblate__1__en__cs__a85e314d2f7614eb",
                            datetime(2024, 9, 1, tzinfo=UTC),
                        ),
                        _glossary(
                            "weblate__1__en__it__2d9a814c5f6321a8",
                            datetime(2024, 9, 1, tzinfo=UTC),
                        ),
                    ],
                    # the stale glossary has been deleted
                    [
                        _glossary(
                            "weblate__1__en__it__2d9a814c5f6321a8",
                            datetime(2024, 9, 1, tzinfo=UTC),
                        )
                    ],
                    # new glossary
                    [
                        _glossary(
                            "weblate__1__en__cs__9e250d830c11d70f",
                            datetime(2024, 10, 1, tzinfo=UTC),
                        )
                    ],
                ]
            ),
        )
        list_glossaries_patcher.start()
        self.addCleanup(list_glossaries_patcher.stop)

        # Mock create glossary
        create_glossary_patcher = patch.object(
            TranslationServiceClient, "create_glossary", Mock()
        )
        create_glossary_patcher.start()
        self.addCleanup(create_glossary_patcher.stop)

        # Mock delete glossary
        delete_glossary_patcher = patch.object(
            TranslationServiceClient, "delete_glossary", Mock()
        )
        delete_glossary_patcher.start()
        self.addCleanup(delete_glossary_patcher.stop)

        # Mock translate with glossary
        translate_patcher = patch.object(
            TranslationServiceClient,
            "translate_text",
            Mock(
                return_value=TranslateTextResponse(
                    {
                        "translations": [{"translated_text": "Ahoj"}],
                        "glossary_translations": [{"translated_text": "Ahoj"}],
                    }
                ),
            ),
        )
        translate_patcher.start()
        self.addCleanup(translate_patcher.stop)

        get_credentials_patcher = patch.object(
            service_account.Credentials,
            "from_service_account_info",
            return_value=MagicMock(),
        )
        get_credentials_patcher.start()
        self.addCleanup(get_credentials_patcher.stop)

        mock_blob = self.mock_blob()
        mock_bucket = self.mock_bucket(mock_blob)
        patcher = patch(
            "google.cloud.storage.Client", new=self.mock_storage_client(mock_bucket)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def mock_storage_client(self, mock_bucket: type[MagicMock]) -> type[MagicMock]:
        class MockStorageClient(MagicMock):
            def get_bucket(self, *args, **kwargs):
                """google.cloud.storage.Client.get_bucket."""
                return mock_bucket()

        return MockStorageClient

    def mock_bucket(self, mock_blob: type[MagicMock]) -> type[MagicMock]:
        class MockBucket(MagicMock):
            def blob(self, *args, **kwargs):
                """Mock google.cloud.storage.Bucket.blob."""
                return mock_blob()

        return MockBucket

    def mock_blob(self, *args, fail_delete: bool = False, **kwargs) -> type[MagicMock]:
        class MockBlob(MagicMock):
            def upload_from_string(self, *args, **kwargs) -> None:
                """Mock google.cloud.storage.Blob.upload_from_string."""

            def delete(self, *args, **kwargs) -> None:
                """Mock google.cloud.storage.Blob.delete."""
                if fail_delete:
                    failed_message = "Blob file was not found"
                    raise google_api_exceptions.NotFound(failed_message)

        return MockBlob


class TMServerTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = TMServerTranslation
    EXPECTED_LEN = 1
    SOURCE_TRANSLATED = "Hello"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "url": AMAGAMA_LIVE,
    }

    def mock_empty(self) -> None:
        http_mock.register(
            "GET", f"{AMAGAMA_LIVE}/languages/", text="", status_code=404
        )
        http_mock.register("GET", f"{AMAGAMA_LIVE}/en/cs/unit/Hello", json=[])

    def mock_response(self) -> None:
        http_mock.register(
            "GET",
            f"{AMAGAMA_LIVE}/languages/",
            json={"sourceLanguages": ["en"], "targetLanguages": ["cs"]},
        )
        http_mock.register("GET", f"{AMAGAMA_LIVE}/en/cs/unit/Hello", json=AMAGAMA_JSON)
        http_mock.register("GET", f"{AMAGAMA_LIVE}/en/de/unit/test", json=AMAGAMA_JSON)

    def mock_error(self) -> None:
        http_mock.register(
            "GET", f"{AMAGAMA_LIVE}/languages/", text="", status_code=404
        )
        http_mock.register(
            "GET", f"{AMAGAMA_LIVE}/en/cs/unit/Hello", text="", status_code=500
        )


class YandexTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = YandexTranslation
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/getLangs",
            json={"code": 401},
        )
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/translate",
            json={"code": 400, "message": "Invalid request"},
        )

    def mock_response(self) -> None:
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/getLangs",
            json={"langs": {"en": "English", "cs": "Czech"}},
        )
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/translate",
            json={"code": 200, "lang": "en-cs", "text": ["svet"]},
        )

    @http_mock.activate
    def test_http_error_hides_key(self) -> None:
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/getLangs",
            json={"langs": {"en": "English", "cs": "Czech"}},
        )
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/translate",
            status_code=429,
            text="Rate limit exceeded.",
        )

        with self.assertRaises(MachineTranslationError) as raised:
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)

        self.assertIn("429 Too Many Requests", str(raised.exception))
        self.assertIn("Rate limit exceeded.", str(raised.exception))
        self.assertNotIn("key=KEY", str(raised.exception))
        self.assertNotIn("/tr.json/translate", str(raised.exception))

    @http_mock.activate
    def test_error_message(self) -> None:
        message = "Invalid test request"
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/getLangs",
            json={"langs": {"en": "English", "cs": "Czech"}},
        )
        http_mock.register(
            "GET",
            "https://translate.yandex.net/api/v1.5/tr.json/translate",
            json={"code": 400, "message": message},
        )
        with self.assertRaisesRegex(MachineTranslationError, message):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)


class YandexV2TranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = YandexV2Translation
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "POST",
            "https://translate.api.cloud.yandex.net/translate/v2/languages",
            json={"code": 401},
        )
        http_mock.register(
            "POST",
            "https://translate.api.cloud.yandex.net/translate/v2/translate",
            json={"code": 400, "message": "Invalid request"},
        )

    def mock_response(self) -> None:
        def translate_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            self.assertEqual(request.headers["Authorization"], "Api-Key KEY")
            payload = load_request_json(request)
            self.assertEqual(payload["sourceLanguageCode"], "en")
            self.assertIn(payload["targetLanguageCode"], {"cs", "de"})
            texts = payload["texts"]
            assert isinstance(texts, list)
            self.assertEqual(len(texts), 1)
            self.assertIn(texts[0], {self.SOURCE_TRANSLATED, "test"})
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {"translations": [{"text": "svet", "detectedLanguageCode": "en"}]}
                ),
            )

        http_mock.register(
            "POST",
            "https://translate.api.cloud.yandex.net/translate/v2/languages",
            json={
                "languages": [
                    {"code": "cs", "name": "Czech"},
                    {"code": "en", "name": "English"},
                ]
            },
        )
        http_mock.register_callback(
            "POST",
            "https://translate.api.cloud.yandex.net/translate/v2/translate",
            callback=translate_callback,
        )

    @http_mock.activate
    def test_error_message(self) -> None:
        message = "Invalid test request"
        http_mock.register(
            "POST",
            "https://translate.api.cloud.yandex.net/translate/v2/languages",
            json={
                "languages": [
                    {"code": "cs", "name": "Czech"},
                    {"code": "en", "name": "English"},
                ]
            },
        )
        http_mock.register(
            "POST",
            "https://translate.api.cloud.yandex.net/translate/v2/translate",
            json={"code": 400, "message": message},
        )
        with self.assertRaisesRegex(MachineTranslationError, message):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)


class YoudaoTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = YoudaoTranslation
    EXPECTED_LEN = 1
    SUPPORTED = "de"
    NOTSUPPORTED = "cs"
    ENGLISH = "EN"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "id",
        "secret": "secret",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "POST", "https://openapi.youdao.com/api", json={"errorCode": 1}
        )

    def mock_response(self) -> None:
        def request_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            body = parse_qs(request.content.decode())
            self.assertEqual(body["appKey"], ["id"])
            self.assertIn(body["q"][0], {self.SOURCE_TRANSLATED, "test"})
            self.assertIn(body["_from"][0], {"EN", "en"})
            self.assertEqual(body["to"], ["de"])
            self.assertIn("salt", body)
            self.assertIn("sign", body)
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps({"errorCode": 0, "translation": ["hello"]}),
            )

        http_mock.register_callback(
            "POST",
            "https://openapi.youdao.com/api",
            callback=request_callback,
        )


class NeteaseSightTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = NeteaseSightTranslation
    EXPECTED_LEN = 1
    SUPPORTED = "zh"
    CONFIGURATION: ClassVar[SettingsDict] = {"key": "id", "secret": "secret"}

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register("POST", NETEASE_API_ROOT, json={"success": "false"})

    def mock_response(self) -> None:
        http_mock.register(
            "POST",
            NETEASE_API_ROOT,
            json={
                "success": "true",
                "relatedObject": {"content": [{"transContent": "hello"}]},
            },
        )


class BaiduTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = BaiduTranslation
    EXPECTED_LEN = 1
    NOTSUPPORTED = "ia"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "id",
        "secret": "secret",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "POST", BAIDU_API, json={"error_code": 1, "error_msg": "Error"}
        )

    def mock_response(self) -> None:
        def request_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            body = parse_qs(request.content.decode())
            self.assertEqual(body["appid"], ["id"])
            self.assertIn(body["q"][0], {self.SOURCE_TRANSLATED, "test"})
            self.assertEqual(body["from"], ["en"])
            self.assertIn(body["to"][0], {"cs", "de"})
            self.assertIn("salt", body)
            self.assertIn("sign", body)
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps({"trans_result": [{"src": "hello", "dst": "hallo"}]}),
            )

        http_mock.register_callback(
            "POST",
            BAIDU_API,
            callback=request_callback,
        )

    @http_mock.activate
    def test_ratelimit(self) -> None:
        http_mock.register(
            "POST",
            BAIDU_API,
            json={"error_code": "54003", "error_msg": "Error"},
        )
        with self.assertRaises(MachineryRateLimitError):
            self.assert_translate(self.SUPPORTED, self.SOURCE_TRANSLATED, 0)

    @http_mock.activate
    def test_bug(self) -> None:
        http_mock.register(
            "POST",
            BAIDU_API,
            json={"error_code": "bug", "error_msg": "Error"},
        )
        with self.assertRaises(MachineTranslationError):
            self.assert_translate(self.SUPPORTED, self.SOURCE_TRANSLATED, 0)


class SystranTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = SystranTranslation
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "key",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_response(self) -> None:
        def supported_languages_callback(request: httpx2.Request):
            self.assertEqual(request.url.query, b"")
            self.assertEqual(request.headers["Authorization"], "Key key")
            return httpx2.Response(
                200, headers={}, text=json.dumps(SYSTRAN_LANGUAGE_JSON)
            )

        def translate_callback(request: httpx2.Request):
            query = parse_qs(urlparse(get_request_url(request)).query)
            self.assertEqual(request.headers["Authorization"], "Key key")
            self.assertNotIn("key", query)
            self.assertEqual(query["source"], ["en"])
            self.assertIn(query["target"][0], {"cs", "de"})
            self.assertIn(query["input"][0], {self.SOURCE_TRANSLATED, "test"})
            return httpx2.Response(
                200, headers={}, text=json.dumps({"outputs": [{"output": "ahoj"}]})
            )

        http_mock.register(
            "GET",
            "https://api-translate.systran.net/translation/apiVersion",
            json={"version": "2.11.0"},
        )

        http_mock.register_callback(
            "GET",
            "https://api-translate.systran.net/translation/supportedLanguages",
            callback=supported_languages_callback,
        )

        http_mock.register_callback(
            "POST",
            "https://api-translate.systran.net/translation/text/translate",
            callback=translate_callback,
        )


class SAPTranslationHubTest(BaseMachineTranslationTest):
    MACHINE_CLS = SAPTranslationHub
    EXPECTED_LEN = 1
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "username": "",
        "password": "",
        "enable_mt": False,
        "url": "http://sth.example.com/",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "GET", "http://sth.example.com/v1/languages", text="", status_code=500
        )
        http_mock.register(
            "POST", "http://sth.example.com/v1/translate", text="", status_code=500
        )

    def mock_response(self) -> None:
        http_mock.register(
            "GET",
            "http://sth.example.com/v1/languages",
            json={
                "languages": [
                    {"id": "en", "name": "English", "bcp-47-code": "en"},
                    {"id": "cs", "name": "Czech", "bcp-47-code": "cs"},
                    {"id": "de", "name": "German", "bcp-47-code": "de"},
                ]
            },
            status_code=200,
        )
        http_mock.register(
            "POST",
            "http://sth.example.com/v1/translate",
            json=SAPTRANSLATIONHUB_JSON,
            status_code=200,
            headers={"Content-Type": "text/json"},
        )


class SAPTranslationHubAuthTest(SAPTranslationHubTest):
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "id",
        "username": "username",
        "password": "password",
        "url": "http://sth.example.com/",
        "enable_mt": False,
    }


class ModernMTTest(BaseMachineTranslationTest):
    MACHINE_CLS = ModernMTTranslation
    EXPECTED_LEN = 1
    ENGLISH = "en"
    SUPPORTED = "it"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
        "url": "https://api.modernmt.com/",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "GET", "https://api.modernmt.com/languages", text="", status_code=500
        )
        http_mock.register(
            "GET", "https://api.modernmt.com/translate", text="", status_code=500
        )

    def mock_languages(self) -> None:
        """Set up mock responses for languages list from ModernMT API."""
        http_mock.register(
            "GET",
            "https://api.modernmt.com/translate/languages",
            json={
                "data": ["en", "sr", "cs", "it", "ja"],
                "status": 200,
            },
            status_code=200,
        )

    def mock_response(self) -> None:
        """Set up mock responses for ModernMT API."""
        self.mock_languages()
        http_mock.register(
            "GET",
            "https://api.modernmt.com/translate",
            json=MODERNMT_RESPONSE,
            status_code=200,
            headers={"Content-Type": "text/json"},
        )

        self.mock_list_glossaries()

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )

    def mock_list_glossaries(self, *id_name_date: tuple[int, str, str | None]) -> None:
        """Set up mock responses for list of glossaries in ModernMT."""
        data: list[dict] = [
            {
                "id": glossary_id,
                "creationDate": glossary_date or "2021-04-12T15:24:26+00:00",
                "name": glossary_name,
            }
            for glossary_id, glossary_name, glossary_date in id_name_date
        ]
        http_mock.register(
            "GET",
            "https://api.modernmt.com/memories",
            json={
                "status": 200,
                "data": data,
            },
        )

    def mock_create_glossary(self, glossary_id: int, glossary_name: str) -> None:
        """Set up mock responses for creating glossary in ModernMT."""
        # creating the memory
        http_mock.register(
            "POST",
            "https://api.modernmt.com/memories",
            json={
                "status": 200,
                "data": {
                    "id": glossary_id,
                    "creationDate": "2021-04-12T15:24:26+00:00",
                    "name": glossary_name,
                },
            },
        )

        # storing content in memory as glossary
        http_mock.register(
            "POST",
            f"https://api.modernmt.com/memories/{glossary_id}/glossary",
            json={
                "status": 200,
                "data": {
                    "id": "00000000-0000-0000-0000-0000000379fc",
                    "memory": glossary_id,
                    "size": 18818,
                    "progress": 0,
                },
            },
        )

        # list glossaries
        self.mock_list_glossaries(
            (
                glossary_id,
                glossary_name,
                "2021-04-12T15:24:26+00:00",
            )
        )

    @http_mock.activate
    def test_glossary(self, fail_delete_glossary: bool = False) -> None:
        """Test that glossary is used in translation request when available."""

        def translate_request_callback(request: httpx2.Request):
            """Check 'glossaries' included in request params."""
            self.assertIn("glossaries", get_request_params(request))
            return httpx2.Response(200, headers={}, text=json.dumps(MODERNMT_RESPONSE))

        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()

        http_mock.register_callback(
            "GET",
            "https://api.modernmt.com/translate",
            callback=translate_request_callback,
        )

        self.mock_response()

        self.mock_create_glossary(37784, "weblate:1:en:it:9e250d830c11d70f")

        with patch(
            "weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar"
        ):
            self.assert_translate(
                self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
            )

        # change tsv, check that old memory is deleted and new one is created

        # return current list of glossaries
        self.mock_list_glossaries(*[(37784, "weblate:1:en:it:9e250d830c11d70f", None)])

        def delete_glossary_callback(request: httpx2.Request, expected_id: int):
            """Check that the stale glossary is being deleted."""
            self.assertTrue(
                get_request_url(request).endswith(f"memories/{expected_id}")
            )
            return httpx2.Response(200, headers={}, text="{}")

        http_mock.register_callback(
            "DELETE",
            re.compile(r"https://api.modernmt.com/memories/(\d+)"),
            callback=partial(delete_glossary_callback, expected_id=37784),
        )

        self.mock_create_glossary(37785, "weblate:1:en:it:7d3c463b6bb01e5d")

        with patch(
            "weblate.glossary.models.get_glossary_tsv",
            new=lambda _: "foo\tbar\nnew\tentry",
        ):
            self.assert_translate(
                self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
            )

        if fail_delete_glossary:
            http_mock.register(
                "DELETE",
                re.compile(r"https://api.modernmt.com/memories/(\d+)"),
                status_code=404,
            )
        else:
            # stale glossary delete
            http_mock.register_callback(
                "DELETE",
                re.compile(r"https://api.modernmt.com/memories/(\d+)"),
                callback=partial(delete_glossary_callback, expected_id=37785),
            )

            # oldest glossary delete
            http_mock.register_callback(
                "DELETE",
                re.compile(r"https://api.modernmt.com/memories/(\d+)"),
                callback=partial(delete_glossary_callback, expected_id=37782),
            )

        # change count limit, check that the oldest glossary is deleted
        self.mock_list_glossaries(
            (
                37782,
                "weblate:1:en:fr:8c123d830c177e90b",
                "2021-01-12T15:24:26+00:00",
            ),
            (
                37783,
                "weblate:1:en:cs:a85e314d2f7614eb",
                "2021-03-12T15:24:26+00:00",
            ),
            (
                37785,
                "weblate:1:en:it:7d3c463b6bb01e5d",
                "2021-04-12T15:24:26+00:00",
            ),
        )

        self.mock_list_glossaries(
            (
                37782,
                "weblate:1:en:fr:8c123d830c177e90b",
                "2021-01-12T15:24:26+00:00",
            ),
            (
                37783,
                "weblate:1:en:cs:a85e314d2f7614eb",
                "2021-03-12T15:24:26+00:00",
            ),
            (
                37785,
                "weblate:1:en:it:7d3c463b6bb01e5d",
                "2021-04-12T15:24:26+00:00",
            ),
        )

        self.mock_list_glossaries(
            (
                37783,
                "weblate:1:en:cs:a85e314d2f7614eb",
                "2021-03-12T15:24:26+00:00",
            ),
            (
                37785,
                "weblate:1:en:it:54c0ca90b9d0e369",
                "2021-04-12T15:24:26+00:00",
            ),
        )
        with (
            patch(
                "weblate.machinery.modernmt.ModernMTTranslation.glossary_count_limit",
                new=1,
            ),
            patch(
                "weblate.glossary.models.get_glossary_tsv",
                new=lambda _: "foo\tbar\ndifferent\tentry",
            ),
        ):
            self.assert_translate(
                self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
            )

    def test_glossary_with_delete_fail(self) -> None:
        self.test_glossary(fail_delete_glossary=True)

    @http_mock.activate
    def test_context_vector(self) -> None:
        """Test that context vector is sent with the request when configured."""

        def request_callback(request: httpx2.Request):
            """Check 'context_vector' included in request body."""
            self.assertIn("context_vector", get_request_params(request))
            return httpx2.Response(200, headers={}, text=json.dumps(MODERNMT_RESPONSE))

        http_mock.register_callback(
            "GET",
            "https://api.modernmt.com/translate",
            callback=request_callback,
        )
        self.mock_response()

        machine = self.get_machine()
        machine.settings["context_vector"] = "1234:0.123"
        machine.delete_cache()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )

    @http_mock.activate
    def test_clean_custom(self) -> None:
        """Check that validation of context_vector settings works."""
        self.mock_response()
        settings = self.CONFIGURATION.copy()
        machine = self.MACHINE_CLS

        # no context vector
        form = self.MACHINE_CLS.settings_form(machine, settings)
        self.assertTrue(form.is_valid())

        # valid context vector
        settings["context_vector"] = "1234:0.123,456:0.134"
        form = self.MACHINE_CLS.settings_form(machine, settings)
        self.assertTrue(form.is_valid())

        # context_vector couples must be separated by comma
        settings["context_vector"] = "1234:0.123;456:0.134"
        form = self.MACHINE_CLS.settings_form(machine, settings)
        self.assertFalse(form.is_valid())

        # weight can only be 3 digits decimal
        settings["context_vector"] = "1234:0.123,456:0.1345"
        form = self.MACHINE_CLS.settings_form(machine, settings)
        self.assertFalse(form.is_valid())

        # weight cannot be greater than 1
        settings["context_vector"] = "1234:1.123,456:0.1345"
        form = self.MACHINE_CLS.settings_form(machine, settings)
        self.assertFalse(form.is_valid())


class DeepLTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = DeepLTranslation
    EXPECTED_LEN = 1
    ENGLISH = "EN"
    SUPPORTED = "DE"
    NOTSUPPORTED = "CS"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
        "url": "https://api.deepl.com/",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages",
            status_code=500,
        )
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/translate",
            status_code=500,
        )

    @staticmethod
    def mock_languages() -> None:
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages?resource=translate_text",
            json=DEEPL_LANG_RESPONSE,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages?resource=glossary",
            json=DEEPL_LANG_RESPONSE,
        )

    @classmethod
    # pylint: disable-next=arguments-differ
    def mock_response(cls) -> None:
        cls.mock_languages()
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/translate",
            json=DEEPL_RESPONSE,
        )

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )

    @http_mock.activate
    def test_formality(self) -> None:
        expected_formality = "more"

        def request_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(payload["formality"], expected_formality)
            return httpx2.Response(200, headers={}, text=json.dumps(DEEPL_RESPONSE))

        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/translate",
            callback=request_callback,
        )
        # Fetch from service
        expected_formality = "default"
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        expected_formality = "more"
        self.assert_translate(
            "DE@FORMAL", self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        expected_formality = "less"
        self.assert_translate(
            "DE@INFORMAL", self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )

    @http_mock.activate
    def test_escaping(self) -> None:
        def request_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertIn("formality", payload)
            response = DEEPL_RESPONSE.copy()
            response["translations"][0]["text"] = "Hallo&amp;welt"
            return httpx2.Response(200, headers={}, text=json.dumps(response))

        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/translate",
            callback=request_callback,
        )
        # Fetch from service
        translation = self.assert_translate(
            self.SUPPORTED, "Hello&world", 1, machine=machine
        )
        self.assertEqual(translation[0][0]["source"], "Hello&world")
        self.assertEqual(translation[0][0]["text"], "Hallo&welt")

    @http_mock.activate
    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    def test_glossary(self) -> None:
        def request_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertIn("glossary_id", payload)
            return httpx2.Response(200, headers={}, text=json.dumps(DEEPL_RESPONSE))

        def glossary_create_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(
                payload,
                {
                    "name": "weblate:1:EN:DE:9e250d830c11d70f",
                    "dictionaries": [
                        {
                            "source_lang": "en",
                            "target_lang": "de",
                            "entries": "foo\tbar",
                            "entries_format": "tsv",
                        }
                    ],
                },
            )
            return httpx2.Response(200, headers={}, text="{}")

        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/translate",
            callback=request_callback,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/glossaries",
            json={"glossaries": []},
        )
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v3/glossaries",
            callback=glossary_create_callback,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/glossaries",
            json={
                "glossaries": [
                    {
                        "glossary_id": "def3a26b-3e84-45b3-84ae-0c0aaf3525f7",
                        "name": "weblate:1:EN:DE:9e250d830c11d70f",
                        "ready": True,
                        "source_lang": "EN",
                        "target_lang": "DE",
                        "creation_time": "2021-08-03T14:16:18.329Z",
                        "entry_count": 1,
                    }
                ]
            },
        )
        # Fetch from service
        self.assert_translate(self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN)

    @http_mock.activate
    def test_glossary_languages_ignores_legacy_cache(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        old_cache_key = machine.get_cache_key("glossary_languages")
        new_cache_key = machine.get_glossary_languages_cache_key()
        self.assertNotEqual(old_cache_key, new_cache_key)

        cache.set(
            old_cache_key,
            {("EN", "DE"), ("EN", "FR"), ("DE", "EN")},
            24 * 3600,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages?resource=glossary",
            json=DEEPL_LANG_RESPONSE,
        )

        self.assertTrue(machine.is_glossary_supported("EN", "DE"))
        self.assertEqual(len(http_mock.calls), 1)
        self.assertIsNotNone(cache.get(new_cache_key))
        self.assertEqual(
            cache.get(old_cache_key), {("EN", "DE"), ("EN", "FR"), ("DE", "EN")}
        )

    @http_mock.activate
    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    def test_glossary_with_regional_target(self) -> None:
        def request_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(payload["target_lang"], "PT-BR")
            self.assertEqual(
                payload["glossary_id"], "def3a26b-3e84-45b3-84ae-0c0aaf3525f7"
            )
            return httpx2.Response(200, headers={}, text=json.dumps(DEEPL_RESPONSE))

        def glossary_create_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(
                payload,
                {
                    "name": "weblate:1:EN:PT-BR:9e250d830c11d70f",
                    "dictionaries": [
                        {
                            "source_lang": "en",
                            "target_lang": "pt",
                            "entries": "foo\tbar",
                            "entries_format": "tsv",
                        }
                    ],
                },
            )
            return httpx2.Response(200, headers={}, text="{}")

        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/translate",
            callback=request_callback,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/glossaries",
            json={"glossaries": []},
        )
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v3/glossaries",
            callback=glossary_create_callback,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/glossaries",
            json={
                "glossaries": [
                    {
                        "glossary_id": "def3a26b-3e84-45b3-84ae-0c0aaf3525f7",
                        "name": "weblate:1:EN:PT-BR:9e250d830c11d70f",
                        "ready": True,
                        "source_lang": "EN",
                        "target_lang": "PT",
                        "creation_time": "2021-08-03T14:16:18.329Z",
                        "entry_count": 1,
                    }
                ]
            },
        )
        self.assert_translate("PT-BR", self.SOURCE_TRANSLATED, self.EXPECTED_LEN)

    @http_mock.activate
    @patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar")
    def test_glossary_updates_stale_glossary(self) -> None:
        """Test handling of glossary update scenario."""

        def glossary_replace_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(
                payload,
                {
                    "source_lang": "en",
                    "target_lang": "de",
                    "entries": "foo\tbar",
                    "entries_format": "tsv",
                },
            )
            return httpx2.Response(200, headers={}, text="{}")

        def glossary_rename_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(
                payload,
                {
                    "name": "weblate:1:EN:DE:9e250d830c11d70f",
                },
            )
            return httpx2.Response(200, headers={}, text="{}")

        with patch(
            "weblate.machinery.deepl.DeepLTranslation.glossary_count_limit",
            new=1,
        ):
            self.mock_languages()
            # list glossaries to find matching name
            http_mock.register(
                "GET",
                "https://api.deepl.com/v3/glossaries",
                json={
                    "glossaries": [
                        {
                            "glossary_id": "8f54a21b-475f-42c2-bf8d-1a0a9f6543e2",
                            "name": "weblate:1:EN:DE:4a8f2d980d32c9a5",
                            "ready": True,
                            "source_lang": "EN",
                            "target_lang": "DE",
                            "creation_time": "2021-08-02T14:16:18.329Z",
                            "entry_count": 1,
                        }
                    ]
                },
            )
            # replace stale glossary dictionary
            http_mock.register_callback(
                "PUT",
                "https://api.deepl.com/v3/glossaries/8f54a21b-475f-42c2-bf8d-1a0a9f6543e2/dictionaries",
                callback=glossary_replace_callback,
            )
            # rename stale glossary to the new checksum
            http_mock.register_callback(
                "PATCH",
                "https://api.deepl.com/v3/glossaries/8f54a21b-475f-42c2-bf8d-1a0a9f6543e2",
                callback=glossary_rename_callback,
            )
            # list glossaries with new entry
            http_mock.register(
                "GET",
                "https://api.deepl.com/v3/glossaries",
                json={
                    "glossaries": [
                        {
                            "glossary_id": "def3a26b-3e84-45b3-84ae-0c0aaf3525f7",
                            "name": "weblate:1:EN:DE:9e250d830c11d70f",
                            "ready": True,
                            "source_lang": "EN",
                            "target_lang": "DE",
                            "creation_time": "2021-08-03T14:16:18.329Z",
                            "entry_count": 1,
                        }
                    ]
                },
            )

            http_mock.register(
                "POST", "https://api.deepl.com/v2/translate", json=DEEPL_RESPONSE
            )
            self.assert_translate(
                self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
            )
            calls = [
                (call.request.method, str(call.request.url)) for call in http_mock.calls
            ]
            replace_call = (
                "PUT",
                "https://api.deepl.com/v3/glossaries/8f54a21b-475f-42c2-bf8d-1a0a9f6543e2/dictionaries",
            )
            rename_call = (
                "PATCH",
                "https://api.deepl.com/v3/glossaries/8f54a21b-475f-42c2-bf8d-1a0a9f6543e2",
            )
            self.assertLess(calls.index(replace_call), calls.index(rename_call))
            self.assertFalse(
                any(call.request.method == "DELETE" for call in http_mock.calls)
            )

    @http_mock.activate
    def test_replacements(self) -> None:
        def request_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(
                payload["text"], ['Hello, <x id="7"></x>! &lt;&lt;foo&gt;&gt;']
            )
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "translations": [
                            {
                                "detected_source_language": "EN",
                                "text": 'Hallo, <x id="7"></x>! &lt;&lt;foo&gt;&gt;',
                            }
                        ]
                    }
                ),
            )

        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/translate",
            callback=request_callback,
        )
        # Fetch from service
        translation = self.assert_translate(
            self.SUPPORTED,
            "Hello, %s! <<foo>>",
            self.EXPECTED_LEN,
            machine=machine,
            unit_args={"flags": "python-format"},
        )
        self.assertEqual(translation[0][0]["text"], "Hallo, %s! <<foo>>")

    @http_mock.activate
    def test_cache(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_response()
        # Fetch from service
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(len(http_mock.calls), 3)
        self.assertEqual(
            [(call.request.method, call.request.url) for call in http_mock.calls],
            [
                ("GET", "https://api.deepl.com/v3/languages?resource=translate_text"),
                ("GET", "https://api.deepl.com/v3/languages?resource=glossary"),
                ("POST", "https://api.deepl.com/v2/translate"),
            ],
        )
        http_mock.reset()
        # Fetch from cache
        machine = self.MACHINE_CLS(self.get_configuration())
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(len(http_mock.calls), 0)

    @http_mock.activate
    def test_api_url(self) -> None:
        test_cases = (
            {
                "name": "paid base without version",
                "key": "KEY",
                "url": "https://api.deepl.com/",
                "base_url": "https://api.deepl.com",
                "glossary_count_limit": 1000,
            },
            {
                "name": "paid legacy v2",
                "key": "KEY",
                "url": "https://api.deepl.com/v2/",
                "base_url": "https://api.deepl.com",
                "glossary_count_limit": 1000,
            },
            {
                "name": "free inferred without version",
                "key": "KEY:fx",
                "url": "https://api.deepl.com/",
                "base_url": "https://api-free.deepl.com",
                "glossary_count_limit": 1,
            },
            {
                "name": "free inferred legacy v2",
                "key": "KEY:fx",
                "url": "https://api.deepl.com/v2/",
                "base_url": "https://api-free.deepl.com",
                "glossary_count_limit": 1,
            },
            {
                "name": "free explicit without version",
                "key": "KEY:fx",
                "url": "https://api-free.deepl.com/",
                "base_url": "https://api-free.deepl.com",
                "glossary_count_limit": 1,
            },
            {
                "name": "free explicit legacy v2",
                "key": "KEY:fx",
                "url": "https://api-free.deepl.com/v2/",
                "base_url": "https://api-free.deepl.com",
                "glossary_count_limit": 1,
            },
            {
                "name": "custom base without version",
                "key": "KEY:fx",
                "url": "https://example.com/",
                "base_url": "https://example.com",
                "glossary_count_limit": 1000,
            },
            {
                "name": "custom base legacy v2",
                "key": "KEY:fx",
                "url": "https://example.com/v2/",
                "base_url": "https://example.com",
                "glossary_count_limit": 1000,
            },
            {
                "name": "custom path legacy v2",
                "key": "KEY",
                "url": "https://example.com/deepl/v2/",
                "base_url": "https://example.com/deepl",
                "glossary_count_limit": 1000,
            },
        )
        for test_case in test_cases:
            with self.subTest(test_case["name"]):
                machine = self.MACHINE_CLS(
                    {
                        "key": test_case["key"],
                        "url": test_case["url"],
                    }
                )
                self.assertEqual(machine.api_base_url, test_case["base_url"])
                self.assertEqual(
                    machine.get_api_url("v2", "translate"),
                    f"{test_case['base_url']}/v2/translate",
                )
                self.assertEqual(
                    machine.get_api_url("v3", "glossaries"),
                    f"{test_case['base_url']}/v3/glossaries",
                )
                self.assertEqual(
                    machine.get_glossary_count_limit(),
                    test_case["glossary_count_limit"],
                )

        for url in (
            "https://api.deepl.com/v1/",
            "https://api-free.deepl.com/v1/",
            "https://example.com/v1/",
            "https://example.com/deepl/v1/",
        ):
            with self.subTest(url):
                machine = self.MACHINE_CLS({"key": "KEY", "url": url})
                self.assertTrue(machine.is_legacy_api)
                self.assertEqual(machine.api_base_url, url.removesuffix("/v1/"))
                self.assertEqual(
                    machine.get_api_url(machine.translation_api_version, "translate"),
                    f"{url}translate",
                )

    @http_mock.activate
    def test_languages_map(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        self.mock_languages()
        lang_pt = Language.objects.get(code="pt")
        lang_pt_br = Language.objects.get(code="pt_BR")
        lang_pt_pt = Language.objects.get(code="pt_PT")
        lang_en = Language.objects.get(code="en")
        self.assertEqual(machine.get_languages(lang_pt_br, lang_en), ("PT", "EN"))
        self.assertEqual(machine.get_languages(lang_pt, lang_pt_br), ("PT", "PT-BR"))
        self.assertEqual(machine.get_languages(lang_en, lang_pt), ("EN", "PT-PT"))
        self.assertEqual(machine.get_languages(lang_en, lang_pt_pt), ("EN", "PT-PT"))

    def mock_write_languages(self) -> None:
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages?resource=write",
            json=DEEPL_WRITE_LANG_RESPONSE,
        )

    def mock_clean_translate_response(self) -> None:
        """Register a fresh translate response, independent of shared fixture mutation."""
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/translate",
            json={
                "translations": [{"detected_source_language": "EN", "text": "Hallo"}]
            },
        )

    def mock_rephrase_response(
        self,
        *,
        response: dict | None = None,
        callback=None,
    ) -> None:
        self.mock_write_languages()
        if callback is not None:
            http_mock.register_callback(
                "POST",
                "https://api.deepl.com/v2/write/rephrase",
                callback=callback,
            )
            return
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/write/rephrase",
            json=response
            or {
                "improvements": [
                    {
                        "text": "Hallo Welt!",
                        "detected_source_language": "de",
                        "target_language": "de",
                    }
                ]
            },
        )

    @staticmethod
    def _request_url(http_call) -> str:
        return str(http_call.request.url)

    @http_mock.activate
    def test_rephrase_translated_unit(self) -> None:
        existing_target = "Hallo du"

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(payload["target_lang"], "de")
            self.assertEqual(payload["text"], [existing_target])
            self.assertNotIn("writing_style", payload)
            self.assertNotIn("tone", payload)
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": "Hallo Welt!",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                        ]
                    }
                ),
            )

        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response(callback=rephrase_callback)

        translation = self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": existing_target},
        )
        texts = [item["text"] for item in translation[0]]
        self.assertEqual(texts, ["Hallo", "Hallo Welt!"])
        self.assertEqual(translation[0][0]["quality"], machine.max_score)
        self.assertEqual(translation[0][1]["quality"], machine.rephrase_score)
        self.assertLess(machine.rephrase_score, machine.max_score)

        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 1)

    @http_mock.activate
    def test_rephrase_dismisses_duplicates(self) -> None:
        existing_target = "Hallo original"
        rephrase_same_as_mt = {
            "improvements": [
                {
                    "text": "Hallo",
                    "detected_source_language": "de",
                    "target_language": "de",
                }
            ]
        }
        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response(response=rephrase_same_as_mt)

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": existing_target},
        )

    @http_mock.activate
    def test_rephrase_dismisses_unchanged_target(self) -> None:
        cache.clear()
        existing_target = "Hallo Welt!"
        rephrase_same_as_target = {
            "improvements": [
                {
                    "text": existing_target,
                    "detected_source_language": "de",
                    "target_language": "de",
                }
            ]
        }
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response(response=rephrase_same_as_target)

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": existing_target},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 1)

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": existing_target},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        # Unchanged Write results are not cached, so a later improvement can appear.
        self.assertEqual(len(rephrase_calls), 2)
        cache.clear()

    @http_mock.activate
    def test_rephrase_skips_untranslated(self) -> None:
        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_write_languages()
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/write/rephrase",
            json={
                "improvements": [
                    {
                        "text": "Hallo Welt!",
                        "detected_source_language": "de",
                        "target_language": "de",
                    }
                ]
            },
        )

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"state": STATE_EMPTY, "target": ""},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 0)

    @http_mock.activate
    def test_rephrase_skips_unsupported_write_language(self) -> None:
        """CS is not in the Write language set; rephrase must be skipped."""
        machine = self.get_machine()
        # Advertise CS as a translate target so translate itself can run.
        languages = [
            *DEEPL_LANG_RESPONSE,
            {
                "lang": "cs",
                "name": "Czech",
                "features": {},
                "usable_as_source": True,
                "usable_as_target": True,
            },
        ]
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages?resource=translate_text",
            json=languages,
        )
        http_mock.register(
            "GET",
            "https://api.deepl.com/v3/languages?resource=glossary",
            json=languages,
        )
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/translate",
            json={
                "translations": [{"detected_source_language": "EN", "text": "Hallo"}]
            },
        )
        self.mock_write_languages()
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/write/rephrase",
            json={
                "improvements": [
                    {
                        "text": "Ahoj světe!",
                        "detected_source_language": "cs",
                        "target_language": "cs",
                    }
                ]
            },
        )

        self.assert_translate(
            "CS",
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": "Ahoj"},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 0)

    @http_mock.activate
    def test_rephrase_skips_free_api(self) -> None:
        http_mock.register(
            "GET",
            "https://api-free.deepl.com/v3/languages?resource=translate_text",
            json=DEEPL_LANG_RESPONSE,
        )
        http_mock.register(
            "GET",
            "https://api-free.deepl.com/v3/languages?resource=glossary",
            json=DEEPL_LANG_RESPONSE,
        )
        http_mock.register(
            "POST",
            "https://api-free.deepl.com/v2/translate",
            json={
                "translations": [{"detected_source_language": "EN", "text": "Hallo"}]
            },
        )
        http_mock.register(
            "GET",
            "https://api-free.deepl.com/v3/languages?resource=write",
            json=DEEPL_WRITE_LANG_RESPONSE,
        )
        http_mock.register(
            "POST",
            "https://api-free.deepl.com/v2/write/rephrase",
            json={
                "improvements": [
                    {
                        "text": "Hallo Welt!",
                        "detected_source_language": "de",
                        "target_language": "de",
                    }
                ]
            },
        )

        machine = self.MACHINE_CLS(
            {
                "key": "KEY:fx",
                "url": "https://api.deepl.com/",
            }
        )
        machine.delete_cache()
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if "/v2/write/rephrase" in self._request_url(call)
        ]
        self.assertEqual(len(rephrase_calls), 0)
        write_lang_calls = [
            call
            for call in http_mock.calls
            if "resource=write" in self._request_url(call)
        ]
        self.assertEqual(len(write_lang_calls), 0)

    @http_mock.activate
    def test_rephrase_formality_maps_to_write_language(self) -> None:
        existing_target = "Guten Tag"

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(payload["target_lang"], "de")
            self.assertEqual(payload["text"], [existing_target])
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": "Hallo Welt!",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                        ]
                    }
                ),
            )

        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response(callback=rephrase_callback)

        self.assert_translate(
            "DE@FORMAL",
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": existing_target},
        )

    @http_mock.activate
    def test_async_rephrase_translated_unit(self) -> None:
        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response()

        translation = async_to_sync(machine.atranslate)(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo du",
            )
        )
        self.assertEqual(len(translation[0]), 2)
        self.assertEqual(translation[0][1]["text"], "Hallo Welt!")

    @http_mock.activate
    def test_rephrase_updates_on_cache_hit_after_target_edit(self) -> None:
        """MT cache stays source-keyed; rephrase always uses the current target."""
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            text = cast("list[str]", payload["text"])[0]
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": f"rephrased:{text}",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                        ]
                    }
                ),
            )

        self.mock_rephrase_response(callback=rephrase_callback)

        first = self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        self.assertEqual(
            [item["text"] for item in first[0]],
            ["Hallo", "rephrased:Hallo du"],
        )

        translate_calls_after_first = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        self.assertEqual(len(translate_calls_after_first), 1)

        second = self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo ihr"},
        )
        self.assertEqual(
            [item["text"] for item in second[0]],
            ["Hallo", "rephrased:Hallo ihr"],
        )

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(len(rephrase_calls), 2)
        cache.clear()

    @http_mock.activate
    def test_rephrase_distinct_for_same_source_different_targets(self) -> None:
        """Units sharing a source string get rephrases of their own targets."""
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            text = cast("list[str]", payload["text"])[0]
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": f"rephrased:{text}",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                        ]
                    }
                ),
            )

        self.mock_rephrase_response(callback=rephrase_callback)

        first = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Okay",
                id_hash=1,
            )
        )
        second = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="In Ordnung",
                id_hash=2,
            )
        )

        self.assertEqual(
            [item["text"] for item in first[0]],
            ["Hallo", "rephrased:Okay"],
        )
        self.assertEqual(
            [item["text"] for item in second[0]],
            ["Hallo", "rephrased:In Ordnung"],
        )

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(len(rephrase_calls), 2)

        http_mock.reset()
        third = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Okay",
                id_hash=1,
            )
        )
        fourth = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="In Ordnung",
                id_hash=2,
            )
        )
        self.assertEqual(
            [item["text"] for item in third[0]],
            ["Hallo", "rephrased:Okay"],
        )
        self.assertEqual(
            [item["text"] for item in fourth[0]],
            ["Hallo", "rephrased:In Ordnung"],
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 0)
        cache.clear()

    @http_mock.activate
    def test_rephrase_cache_hit_same_target(self) -> None:
        """Rephrase is cached per write language and target text."""
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response()

        first = self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        self.assertEqual(first[0][1]["text"], "Hallo Welt!")

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(len(rephrase_calls), 1)

        second = self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        self.assertEqual(second[0][1]["text"], "Hallo Welt!")
        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(len(rephrase_calls), 1)
        cache.clear()

    @http_mock.activate
    def test_rephrase_cache_disabled(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        machine.cache_translations = False
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response()

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 2)
        cache.clear()

    @http_mock.activate
    def test_async_rephrase_updates_on_cache_hit_after_target_edit(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            text = cast("list[str]", payload["text"])[0]
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": f"rephrased:{text}",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                        ]
                    }
                ),
            )

        self.mock_rephrase_response(callback=rephrase_callback)

        first = async_to_sync(machine.atranslate)(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo du",
            )
        )
        self.assertEqual(
            [item["text"] for item in first[0]],
            ["Hallo", "rephrased:Hallo du"],
        )

        second = async_to_sync(machine.atranslate)(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo ihr",
            )
        )
        self.assertEqual(
            [item["text"] for item in second[0]],
            ["Hallo", "rephrased:Hallo ihr"],
        )

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(len(rephrase_calls), 2)
        cache.clear()

    @http_mock.activate
    def test_async_rephrase_cache_hit_same_target(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response()

        first = async_to_sync(machine.atranslate)(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo du",
            )
        )
        self.assertEqual(first[0][1]["text"], "Hallo Welt!")
        second = async_to_sync(machine.atranslate)(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo du",
            )
        )
        self.assertEqual(second[0][1]["text"], "Hallo Welt!")

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(len(rephrase_calls), 1)
        cache.clear()

    @http_mock.activate
    def test_rephrase_delete_cache_invalidates_rephrase(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response()

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        machine.delete_cache()
        self.mock_languages()
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            2,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(rephrase_calls), 2)
        cache.clear()

    @http_mock.activate
    def test_rephrase_batches_write_requests(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        machine.batch_size = 1
        rephrase_payloads: list[list[str]] = []

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            texts = cast("list[str]", payload["text"])
            rephrase_payloads.append(texts)
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": f"rephrased:{text}",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                            for text in texts
                        ]
                    }
                ),
            )

        self.mock_rephrase_response(callback=rephrase_callback)

        improved = machine._resolve_rephrased_texts(  # ruff: ignore[private-member-access]
            "de",
            [
                (0, "Hello, world!", "Hallo du"),
                (1, "Hello, worlds!", "Hallo ihr"),
            ],
        )
        self.assertEqual(rephrase_payloads, [["Hallo du"], ["Hallo ihr"]])
        self.assertEqual(improved, ["rephrased:Hallo du", "rephrased:Hallo ihr"])
        cache.clear()

    @http_mock.activate
    def test_rephrase_plural_uses_correct_form_on_partial_cache(self) -> None:
        machine = self.get_machine(use_cache=True)
        self.mock_languages()
        self.mock_write_languages()
        rephrase_targets: list[str] = []

        def translate_callback(request: httpx2.Request):
            payload = load_request_json(request)
            return httpx2.Response(
                200,
                text=json.dumps(
                    {
                        "translations": [
                            {
                                "detected_source_language": "EN",
                                "text": f"MT {text}",
                            }
                            for text in payload["text"]
                        ]
                    }
                ),
            )

        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/translate",
            callback=translate_callback,
        )

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            rephrase_targets.extend(cast("list[str]", payload["text"]))
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": f"Improved {text}",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                            for text in payload["text"]
                        ]
                    }
                ),
            )

        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/write/rephrase",
            callback=rephrase_callback,
        )

        unit = make_unit(
            code=self.SUPPORTED,
            source=["One fish", "Many fish"],
            target=["Katze", "Katzen"],
        )
        cleaned_first, replacements_first = machine.cleanup_text("One fish", unit)
        cache_key = machine.get_translation_cache_key(
            unit,
            self.ENGLISH,
            self.SUPPORTED,
            cleaned_first,
            MACHINERY_DEFAULT_THRESHOLD,
            replacements_first,
            source_occurrence=0,
        )
        cache.set(
            cache_key,
            [
                {
                    "text": "Katze cached",
                    "quality": machine.max_score,
                    "service": machine.name,
                    "source": cleaned_first,
                }
            ],
            machine.cache_expiry,
        )

        translation = machine.translate(unit)

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        self.assertEqual(len(translate_calls), 1)
        self.assertEqual(rephrase_targets, ["Katze", "Katzen"])
        self.assertEqual(translation[1][1]["text"], "Improved Katzen")

    @http_mock.activate
    def test_rephrase_sends_raw_target_with_placeholders(self) -> None:
        """Write is plain text only; send the stored target without XML cleanup."""
        existing_target = "Hallo, %s!"

        def rephrase_callback(request: httpx2.Request):
            payload = load_request_json(request)
            self.assertEqual(payload["text"], [existing_target])
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "improvements": [
                            {
                                "text": "Hallo, %s Welt!",
                                "detected_source_language": "de",
                                "target_language": "de",
                            }
                        ]
                    }
                ),
            )

        unit = make_unit(
            code=self.SUPPORTED,
            source=self.SOURCE_TRANSLATED,
            target=existing_target,
            flags="c-format",
        )
        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_rephrase_response(callback=rephrase_callback)

        translation = machine.translate(unit)
        self.assertEqual(
            [item["text"] for item in translation[0]],
            ["Hallo", "Hallo, %s Welt!"],
        )

    @http_mock.activate
    def test_rephrase_backs_off_after_rate_limit(self) -> None:
        machine = self.get_machine()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_write_languages()
        http_mock.register(
            "POST",
            "https://api.deepl.com/v2/write/rephrase",
            status_code=429,
        )

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )

        translate_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/translate")
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(translate_calls), 2)
        self.assertEqual(len(rephrase_calls), 1)

    @http_mock.activate
    def test_rephrase_serves_cache_during_backoff(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_languages()
        self.mock_clean_translate_response()
        self.mock_write_languages()
        rephrase_calls = 0

        def rephrase_callback(request: httpx2.Request):
            nonlocal rephrase_calls
            rephrase_calls += 1
            payload = load_request_json(request)
            text = cast("list[str]", payload["text"])[0]
            if text == "Hallo du":
                return httpx2.Response(
                    200,
                    headers={},
                    text=json.dumps(
                        {
                            "improvements": [
                                {
                                    "text": "Hallo Welt!",
                                    "detected_source_language": "de",
                                    "target_language": "de",
                                }
                            ]
                        }
                    ),
                )
            return httpx2.Response(429, headers={}, text="")

        http_mock.register_callback(
            "POST",
            "https://api.deepl.com/v2/write/rephrase",
            callback=rephrase_callback,
        )

        first = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo du",
                id_hash=1,
            )
        )
        self.assertEqual(
            [item["text"] for item in first[0]],
            ["Hallo", "Hallo Welt!"],
        )
        self.assertEqual(rephrase_calls, 1)

        second = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo ihr",
                id_hash=2,
            )
        )
        self.assertEqual([item["text"] for item in second[0]], ["Hallo"])
        self.assertEqual(rephrase_calls, 2)
        self.assertTrue(machine.is_rephrase_rate_limited())

        third = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo du",
                id_hash=1,
            )
        )
        self.assertEqual(
            [item["text"] for item in third[0]],
            ["Hallo", "Hallo Welt!"],
        )
        self.assertEqual(rephrase_calls, 2)

        fourth = machine.translate(
            make_unit(
                code=self.SUPPORTED,
                source=self.SOURCE_TRANSLATED,
                target="Hallo ihr",
                id_hash=2,
            )
        )
        self.assertEqual([item["text"] for item in fourth[0]], ["Hallo"])
        self.assertEqual(rephrase_calls, 2)
        cache.clear()

    def test_rephrase_cache_version_has_no_expiry(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        version_key = machine.get_rephrase_cache_version_key()
        cache_key = cache.make_key(version_key)
        self.assertEqual(cache.get(version_key), 1)
        self.assertIsNone(cache._expire_info[cache_key])  # ruff: ignore[private-member-access]

        machine.delete_cache()
        self.assertEqual(cache.get(version_key), 2)
        self.assertIsNone(cache._expire_info[cache_key])  # ruff: ignore[private-member-access]
        cache.clear()

    @http_mock.activate
    def test_rephrase_skips_custom_endpoint_without_write_api(self) -> None:
        cache.clear()
        machine = self.MACHINE_CLS(
            {
                "key": "KEY",
                "url": "https://example.com/",
            }
        )
        machine.delete_cache()
        http_mock.register(
            "GET",
            "https://example.com/v3/languages?resource=translate_text",
            json=DEEPL_LANG_RESPONSE,
        )
        http_mock.register(
            "GET",
            "https://example.com/v3/languages?resource=glossary",
            json=DEEPL_LANG_RESPONSE,
        )
        http_mock.register(
            "GET",
            "https://example.com/v3/languages?resource=write",
            status_code=404,
        )
        http_mock.register(
            "POST",
            "https://example.com/v2/translate",
            json={
                "translations": [{"detected_source_language": "EN", "text": "Hallo"}]
            },
        )

        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_TRANSLATED,
            1,
            machine=machine,
            unit_args={"target": "Hallo du"},
        )

        write_lang_calls = [
            call
            for call in http_mock.calls
            if "resource=write" in self._request_url(call)
        ]
        rephrase_calls = [
            call
            for call in http_mock.calls
            if self._request_url(call).endswith("/v2/write/rephrase")
        ]
        self.assertEqual(len(write_lang_calls), 1)
        self.assertEqual(len(rephrase_calls), 0)
        cache.clear()


class DeepLLegacyTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = DeepLTranslation
    EXPECTED_LEN = 1
    ENGLISH = "EN"
    SUPPORTED = "DE"
    NOTSUPPORTED = "CS"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "KEY",
        "url": "https://api.deepl.com/v1/",
    }

    @staticmethod
    def mock_languages(url: str = "https://api.deepl.com/v1") -> None:
        http_mock.register(
            "GET", f"{url}/languages?type=source", json=[{"language": "EN"}]
        )
        http_mock.register(
            "GET",
            f"{url}/languages?type=target",
            json=[{"language": "DE", "supports_formality": True}, {"language": "FR"}],
        )

    def mock_response(self) -> None:
        self.mock_languages()
        http_mock.register(
            "POST", "https://api.deepl.com/v1/translate", json=DEEPL_RESPONSE
        )

    def mock_error(self) -> None:
        http_mock.register("GET", "https://api.deepl.com/v1/languages", status_code=500)
        http_mock.register(
            "POST", "https://api.deepl.com/v1/translate", status_code=500
        )

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    @http_mock.activate
    def test_languages(self) -> None:
        self.mock_languages()
        self.assertEqual(
            set(self.get_machine().download_languages()),
            {
                ("EN", target)
                for target in ("EN", "DE", "DE@FORMAL", "DE@INFORMAL", "FR")
            },
        )

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )

    @http_mock.activate
    @patch("weblate.glossary.models.get_glossary_tsv", return_value="foo\tbar")
    def test_translation_without_glossary(self, glossary_tsv: Mock) -> None:
        machine = self.get_machine()
        machine.settings.update({"context": "Test context", "next_gen": True})
        cache.set(machine.get_glossary_languages_cache_key(), ({"EN"}, {"DE"}))
        for translate in (
            machine.download_multiple_translations,
            async_to_sync(machine.adownload_multiple_translations),
        ):
            for target, formality in (("DE@FORMAL", "more"), ("DE@INFORMAL", "less")):
                with self.subTest(translate=translate, target=target):
                    http_mock.register(
                        "POST",
                        "https://api.deepl.com/v1/translate",
                        json={"translations": [{"text": "Hallo"}, {"text": "Welt"}]},
                    )
                    unit = make_unit(code="DE", source="Hello")
                    result = translate("EN", target, [("Hello", unit), ("World", unit)])
                    self.assertEqual(result["Hello"][0]["text"], "Hallo")
                    self.assertEqual(result["World"][0]["text"], "Welt")
                    request = http_mock.calls[-1].request
                    self.assertEqual(
                        request.headers["Authorization"], "DeepL-Auth-Key KEY"
                    )
                    self.assertEqual(
                        load_request_json(request),
                        {
                            "text": ["Hello", "World"],
                            "source_lang": "EN",
                            "target_lang": "DE",
                            "formality": formality,
                            "tag_handling": "xml",
                            "ignore_tags": ["x"],
                            "context": "Test context",
                            "model_type": "prefer_quality_optimized",
                        },
                    )
        glossary_tsv.assert_not_called()
        self.assertEqual(len(http_mock.calls), 4)

    def test_legacy_url(self) -> None:
        for url in (
            "https://api.deepl.com/v1",
            "https://api-free.deepl.com/v1",
            "https://example.com/deepl/v1",
        ):
            for suffix in ("", "/", "///"):
                with self.subTest(url=url, suffix=suffix):
                    machine = self.MACHINE_CLS({"url": url + suffix, "key": "KEY:fx"})
                    self.assertEqual(
                        machine.get_api_url(
                            machine.translation_api_version, "translate"
                        ),
                        f"{url}/translate",
                    )
                    self.assertFalse(machine.is_glossary_supported("EN", "DE"))


class LibreTranslateTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = LibreTranslateTranslation
    EXPECTED_LEN = 1
    ENGLISH = "en"
    SUPPORTED = "es"
    NOTSUPPORTED = "cs"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "url": "https://libretranslate.com/",
        "key": "",
    }

    def get_api_url(self, path: str) -> str:
        return f"{self.CONFIGURATION['url'].rstrip('/')}/{path}"

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "POST",
            self.get_api_url("translate"),
            json=LIBRETRANSLATE_TRANS_ERROR_RESPONSE,
            status_code=403,
        )

    def mock_response(self) -> None:
        http_mock.register(
            "GET",
            self.get_api_url("languages"),
            json=LIBRETRANSLATE_LANG_RESPONSE,
        )
        http_mock.register(
            "POST",
            self.get_api_url("translate"),
            json=LIBRETRANSLATE_TRANS_RESPONSE,
        )

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )

    @http_mock.activate
    def test_chinese(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_response()
        self.assert_translate(
            "zh_Hant", self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assert_translate(
            "zh_Hans", self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )

    @http_mock.activate
    def test_translate_result_content(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_response()
        translation = self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(translation[0][0]["text"], "¡Hola, Mundo!")

    @http_mock.activate
    def test_uses_batched_query(self) -> None:
        machine = self.get_machine()
        self.mock_response()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )

        payloads = get_translate_payloads(self.get_api_url("translate"))
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["q"], [self.SOURCE_TRANSLATED])

    @http_mock.activate
    def test_cache(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_response()
        # Fetch from service
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(len(http_mock.calls), 2)
        http_mock.reset()
        # Fetch from cache
        machine = self.MACHINE_CLS(self.get_configuration())
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(len(http_mock.calls), 0)


class LTEngineTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = LTEngineTranslation
    EXPECTED_LEN = 1
    ENGLISH = "en"
    SUPPORTED = "es"
    NOTSUPPORTED = "cs"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "url": "http://ltengine:5050/",
        "key": "",
    }

    def get_api_url(self, path: str) -> str:
        return f"{self.CONFIGURATION['url'].rstrip('/')}/{path}"

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def test_batch_size(self) -> None:
        self.assertEqual(self.MACHINE_CLS.batch_size, 1)

    def mock_error(self) -> None:
        http_mock.register(
            "POST",
            self.get_api_url("translate"),
            json=LIBRETRANSLATE_TRANS_ERROR_RESPONSE,
            status_code=403,
        )

    def mock_response(self) -> None:
        http_mock.register(
            "GET",
            self.get_api_url("languages"),
            json=LIBRETRANSLATE_LANG_RESPONSE,
        )
        http_mock.register(
            "POST",
            self.get_api_url("translate"),
            json=LIBRETRANSLATE_SINGLE_TRANS_RESPONSE,
        )

    @http_mock.activate
    def test_translate_result_content(self) -> None:
        machine = self.MACHINE_CLS(self.get_configuration())
        machine.delete_cache()
        self.mock_response()
        translation = self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )
        self.assertEqual(translation[0][0]["text"], "¡Hola, Mundo!")

    @http_mock.activate
    def test_uses_scalar_query(self) -> None:
        machine = self.get_machine()
        self.mock_response()
        self.assert_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN, machine=machine
        )

        payloads = get_translate_payloads(self.get_api_url("translate"))
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["q"], self.SOURCE_TRANSLATED)

    @http_mock.activate
    def test_uses_scalar_query_for_batch(self) -> None:
        machine = self.get_machine()
        http_mock.register(
            "GET",
            self.get_api_url("languages"),
            json=LIBRETRANSLATE_LANG_RESPONSE,
        )
        http_mock.register(
            "POST",
            self.get_api_url("translate"),
            json={"translatedText": "¡Hola, Mundo!"},
        )
        http_mock.register(
            "POST",
            self.get_api_url("translate"),
            json={"translatedText": "¡Adiós, Mundo!"},
        )

        unit1 = make_unit(
            code=self.SUPPORTED, source=self.SOURCE_TRANSLATED, target="target"
        )
        unit2 = make_unit(
            code=self.SUPPORTED,
            source="Goodbye, world!",
            state=STATE_EMPTY,
        )
        machine.batch_translate([unit1, unit2])

        payloads = get_translate_payloads(self.get_api_url("translate"))
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0]["q"], self.SOURCE_TRANSLATED)
        self.assertEqual(payloads[1]["q"], "Goodbye, world!")
        self.assertEqual(unit1.machinery["translation"][0], "¡Hola, Mundo!")
        self.assertEqual(unit2.machinery["translation"][0], "¡Adiós, Mundo!")


class AWSTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = AWSTranslation
    EXPECTED_LEN = 1
    NOTSUPPORTED = "ia"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "region": "us-west-2",
        "key": "key",
        "secret": "secret",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_response(self) -> None:
        pass

    def test_support(self, machine_translation=None) -> None:
        if machine_translation is None:
            machine_translation = self.get_machine()
        machine_translation.delete_cache()
        with Stubber(machine_translation.client) as stubber:
            stubber.add_response(
                "list_languages",
                AWS_LANGUAGES_RESPONSE,
            )
            super().test_support(machine_translation)

    def test_validate_settings(self) -> None:
        machine = self.get_machine()
        with Stubber(machine.client) as stubber:
            stubber.add_response(
                "list_languages",
                AWS_LANGUAGES_RESPONSE,
            )
            stubber.add_response(
                "translate_text",
                {
                    "TranslatedText": "Hallo",
                    "SourceLanguageCode": "en",
                    "TargetLanguageCode": "de",
                },
                {"SourceLanguageCode": ANY, "TargetLanguageCode": ANY, "Text": ANY},
            )
            machine.validate_settings()

    def test_translate(self, **kwargs) -> None:
        machine = self.get_machine()
        with Stubber(machine.client) as stubber:
            stubber.add_response(
                "list_languages",
                AWS_LANGUAGES_RESPONSE,
            )
            stubber.add_response(
                "translate_text",
                {
                    "TranslatedText": "Hallo",
                    "SourceLanguageCode": "en",
                    "TargetLanguageCode": "de",
                },
                {"SourceLanguageCode": ANY, "TargetLanguageCode": ANY, "Text": ANY},
            )
            self.assert_translate(
                self.SUPPORTED,
                self.SOURCE_TRANSLATED,
                self.EXPECTED_LEN,
                machine=machine,
            )

    def test_translate_with_settings(self) -> None:
        machine = self.get_machine()
        machine.settings.update(
            {
                "formality": "FORMAL",
                "brevity": "ON",
                "profanity": "MASK",
            }
        )

        with Stubber(machine.client) as stubber:
            stubber.add_response(
                "list_languages",
                AWS_LANGUAGES_RESPONSE,
            )
            stubber.add_response(
                "translate_text",
                {
                    "TranslatedText": "Hallo",
                    "SourceLanguageCode": "en",
                    "TargetLanguageCode": "de",
                },
                {
                    "SourceLanguageCode": ANY,
                    "TargetLanguageCode": ANY,
                    "Text": ANY,
                    "Settings": {
                        "Formality": "FORMAL",
                        "Brevity": "ON",
                        "Profanity": "MASK",
                    },
                },
            )

            self.assert_translate(
                self.SUPPORTED,
                self.SOURCE_TRANSLATED,
                self.EXPECTED_LEN,
                machine=machine,
            )

    def test_translate_language_map(self, **kwargs) -> None:
        machine = self.get_machine()
        with Stubber(machine.client) as stubber:
            stubber.add_response(
                "list_languages",
                AWS_LANGUAGES_RESPONSE,
            )
            stubber.add_response(
                "translate_text",
                {
                    "TranslatedText": "Ahoj",
                    "SourceLanguageCode": "en",
                    "TargetLanguageCode": "cs",
                },
                {"SourceLanguageCode": ANY, "TargetLanguageCode": ANY, "Text": ANY},
            )
            unit = make_unit(code="cs_CZ", source="Hello")
            unit.translation.component.source_language.code = "en_US"
            translation = machine.translate(unit)
            self.assertIsInstance(translation, list)
            self.assertEqual(
                translation,
                [
                    [
                        {
                            "text": "Ahoj",
                            "quality": 88,
                            "service": "Amazon Translate",
                            "source": "Hello",
                            "original_source": "Hello",
                        }
                    ]
                ],
            )

    def test_batch(self, machine=None) -> None:
        if machine is None:
            machine = self.get_machine()
        with Stubber(machine.client) as stubber:
            stubber.add_response(
                "list_languages",
                AWS_LANGUAGES_RESPONSE,
            )
            stubber.add_response(
                "translate_text",
                {
                    "TranslatedText": "Hallo",
                    "SourceLanguageCode": "en",
                    "TargetLanguageCode": "de",
                },
                {"SourceLanguageCode": ANY, "TargetLanguageCode": ANY, "Text": ANY},
            )
            super().test_batch(machine=machine)

    def test_clean(self) -> NoReturn:
        # Stubbing here is tricky
        self.skipTest("Not tested")

    def setup_stubber_with_glossaries(
        self, machine: AWSTranslation, fail_delete: bool = True
    ) -> Stubber:
        """Set up stubber for translation with glossary test."""
        stubber = Stubber(machine.client)

        stubber.add_response(
            "list_languages",
            AWS_LANGUAGES_RESPONSE,
        )
        # glossary list with stale glossary response
        stubber.add_response(
            "list_terminologies",
            {
                "TerminologyPropertiesList": [
                    {
                        "Name": "weblate_-_1_-_en_-_de_-_a85e314d2f7614eb",
                        "SourceLanguageCode": "en",
                        "TargetLanguageCodes": ["de"],
                        "CreatedAt": "2021-03-03T14:16:18.329Z",
                        "Directionality": "UNI",
                        "Format": "TSV",
                    }
                ]
            },
        )

        # glossary list with stale glossary response
        stubber.add_response(
            "list_terminologies",
            {
                "TerminologyPropertiesList": [
                    {
                        "Name": "weblate_-_1_-_en_-_de_-_a85e314d2f7614eb",
                        "SourceLanguageCode": "en",
                        "TargetLanguageCodes": ["de"],
                        "CreatedAt": "2021-03-03T14:16:18.329Z",
                        "Directionality": "UNI",
                        "Format": "TSV",
                    }
                ]
            },
        )

        # delete stale glossary response
        if fail_delete:
            stubber.add_client_error(
                "delete_terminology", "ResourceNotFoundException", http_status_code=400
            )
        else:
            stubber.add_response(
                "delete_terminology",
                {},
                {"Name": "weblate_-_1_-_en_-_de_-_a85e314d2f7614eb"},
            )

        # create glossary response
        stubber.add_response(
            "import_terminology",
            {
                "AuxiliaryDataLocation": {
                    "Location": "location",
                    "RepositoryType": "type",
                },
                "TerminologyProperties": {},
            },
            {
                "Name": "weblate_-_1_-_en_-_cs_-_9e250d830c11d70f",
                "MergeStrategy": "OVERWRITE",
                "TerminologyData": {
                    "File": b"en\tcs\nfoo\tbar",
                    "Format": "TSV",
                    "Directionality": "UNI",
                },
            },
        )

        # return glossary list with newly created glossary
        stubber.add_response(
            "list_terminologies",
            {
                "TerminologyPropertiesList": [
                    {
                        "Name": "weblate_-_1_-_en_-_cs_-_9e250d830c11d70f",
                        "SourceLanguageCode": "en",
                        "TargetLanguageCodes": ["cs"],
                        "CreatedAt": "2021-08-03T14:16:18.329Z",
                        "Directionality": "UNI",
                        "Format": "TSV",
                    },
                ]
            },
        )

        # translate with glossary
        stubber.add_response(
            "translate_text",
            {
                "TranslatedText": "Ahoj",
                "SourceLanguageCode": "en",
                "TargetLanguageCode": "cs",
                "AppliedTerminologies": [
                    {
                        "Name": "weblate_-_1_-_en_-_cs_-_9e250d830c11d70f",
                        "Terms": [
                            {"SourceText": "foo", "TargetText": "bar"},
                        ],
                    },
                ],
            },
            {
                "SourceLanguageCode": ANY,
                "TargetLanguageCode": ANY,
                "Text": ANY,
                "TerminologyNames": ["weblate_-_1_-_en_-_cs_-_9e250d830c11d70f"],
            },
        )

        return stubber

    def test_glossary(self, fail_delete: bool = False) -> None:
        """Test translation with glossary (terminology)."""
        machine = self.get_machine()

        with (
            patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar"),
            patch(
                "weblate.machinery.aws.AWSTranslation.glossary_count_limit",
                new=1,
            ),
        ):
            stubber = self.setup_stubber_with_glossaries(
                machine, fail_delete=fail_delete
            )
            stubber.activate()
            self.assert_translate(
                self.SUPPORTED,
                self.SOURCE_TRANSLATED,
                self.EXPECTED_LEN,
                machine=machine,
            )
            stubber.deactivate()

    def test_glossary_delete_fail(self) -> None:
        """Test translation with glossary with terminology delete fail."""
        self.test_glossary(fail_delete=True)


class AlibabaTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS = AlibabaTranslation
    EXPECTED_LEN = 1
    NOTSUPPORTED = "tog"
    API_URL = re.compile(r"^https://mt(?:\.[a-z0-9-]+)?\.aliyuncs\.com/\?.*")
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "key",
        "secret": "secret",
        "region": "cn-hangzhou",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> None:
        http_mock.register(
            "POST",
            self.API_URL,
            json={
                "Code": "InvalidAccessKeyId.NotFound",
                "Message": "Specified access key is not found.",
            },
            status_code=400,
        )

    def mock_response(self) -> None:
        http_mock.register(
            "POST",
            self.API_URL,
            json={
                "RequestId": "14E447CA-B93B-4526-ACD7-42AE13CC2AF6",
                "Data": {"Translated": "Hello"},
                "Code": 200,
            },
        )

    @http_mock.activate
    def test_signed_request(self) -> None:
        def request_callback(request: httpx2.Request):
            url = urlparse(get_request_url(request))
            query = parse_qs(url.query, keep_blank_values=True)
            body = parse_qs(request.content.decode(), keep_blank_values=True)

            self.assertEqual(url.scheme, "https")
            self.assertEqual(url.netloc, "mt.cn-hangzhou.aliyuncs.com")
            self.assertEqual(body["SourceLanguage"], ["en"])
            self.assertEqual(body["SourceText"], [self.SOURCE_TRANSLATED])
            self.assertEqual(body["TargetLanguage"], [self.SUPPORTED])
            self.assertEqual(body["FormatType"], ["text"])
            self.assertEqual(query["Action"], ["TranslateGeneral"])
            self.assertEqual(query["Version"], ["2018-10-12"])
            self.assertEqual(query["Format"], ["JSON"])
            self.assertEqual(query["RegionId"], ["cn-hangzhou"])
            self.assertEqual(query["AccessKeyId"], ["key"])
            self.assertEqual(query["SignatureMethod"], ["HMAC-SHA1"])
            self.assertEqual(query["SignatureType"], [""])
            self.assertEqual(query["SignatureVersion"], ["1.0"])
            self.assertEqual(query["SignatureNonce"], ["nonce"])
            self.assertEqual(query["Timestamp"], ["2016-02-23T12:46:24Z"])
            self.assertEqual(query["Signature"], ["CFsUjxmfcBDHRL3x66DjpEQ+hJc="])
            return httpx2.Response(
                200,
                headers={},
                text=json.dumps(
                    {
                        "RequestId": "14E447CA-B93B-4526-ACD7-42AE13CC2AF6",
                        "Data": {"Translated": "Hello"},
                        "Code": 200,
                    }
                ),
            )

        http_mock.register_callback(
            "POST",
            self.API_URL,
            callback=request_callback,
        )
        with (
            patch(
                "weblate.machinery.alibaba._get_timestamp",
                return_value="2016-02-23T12:46:24Z",
            ),
            patch("weblate.machinery.alibaba._get_nonce", return_value="nonce"),
        ):
            self.assert_translate(
                self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
            )

    @http_mock.activate
    def test_error_message(self) -> None:
        self.mock_error()
        with self.assertRaisesRegex(
            MachineTranslationError,
            "Error InvalidAccessKeyId.NotFound: Specified access key is not found.",
        ):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)


class LLMBasicMachineryFormTest(TestCase):
    class DummyLLMTranslation:
        def __init__(self, configuration: SettingsDict) -> None:
            self.settings = configuration

        def validate_settings(self) -> None:
            pass

    def get_form(self, language_instructions: object) -> LLMBasicMachineryForm:
        return LLMBasicMachineryForm(
            self.DummyLLMTranslation,
            {"language_instructions": language_instructions},
        )

    def test_language_instructions_empty_initial_renders_blank(self) -> None:
        for initial in (
            {},
            {"language_instructions": None},
            {"language_instructions": {}},
        ):
            with self.subTest(initial=initial):
                form = LLMBasicMachineryForm(
                    self.DummyLLMTranslation,
                    initial=initial,
                )

                self.assertEqual(form["language_instructions"].value(), "")

    def test_language_instructions_initial_renders_json(self) -> None:
        form = LLMBasicMachineryForm(
            self.DummyLLMTranslation,
            initial={"language_instructions": {"fr": "Use formal language."}},
        )

        self.assertEqual(
            form["language_instructions"].value(), '{"fr": "Use formal language."}'
        )

    def test_language_instructions_trim_instruction_text(self) -> None:
        form = self.get_form(
            {
                "fr": "  Use non-breaking spaces before punctuation.  ",
                "cs": "",
            }
        )

        self.assertTrue(form.is_valid())
        self.assertEqual(
            form.cleaned_data["language_instructions"],
            {"fr": "Use non-breaking spaces before punctuation."},
        )

    def test_language_instructions_reject_invalid_language_code(self) -> None:
        form = self.get_form({" fr ": "Use formal language."})

        self.assertFalse(form.is_valid())
        self.assertIn(
            "invalid language code",
            str(form.errors["language_instructions"]),
        )

    def test_language_instructions_reject_unknown_language_code(self) -> None:
        self.assertFalse(Language.objects.filter(code="zz_LLM").exists())

        form = self.get_form({"zz_LLM": "Use formal language."})

        self.assertFalse(form.is_valid())
        self.assertIn(
            "unknown language code",
            str(form.errors["language_instructions"]),
        )

    def test_language_instructions_accept_language_code_variant(self) -> None:
        self.assertTrue(Language.objects.filter(code="pt_BR").exists())

        form = self.get_form({"pt-rBR": "Use Brazilian Portuguese."})

        self.assertTrue(form.is_valid())
        self.assertEqual(
            form.cleaned_data["language_instructions"],
            {"pt-rBR": "Use Brazilian Portuguese."},
        )

    def test_language_instructions_reject_long_instruction(self) -> None:
        form = self.get_form({"fr": "x" * (LLM_LANGUAGE_INSTRUCTION_LENGTH + 1)})

        self.assertFalse(form.is_valid())
        self.assertIn(
            f"at most {LLM_LANGUAGE_INSTRUCTION_LENGTH} characters",
            str(form.errors["language_instructions"]),
        )

    def test_language_instructions_accept_length_limit(self) -> None:
        form = self.get_form({"fr": "x" * LLM_LANGUAGE_INSTRUCTION_LENGTH})

        self.assertTrue(form.is_valid())


class ProviderModelChoicesTest(SimpleTestCase):
    def test_openai_model_choices(self) -> None:
        self.assertEqual(
            tuple(model for model, _name in OpenAIMachineryForm.MODEL_CHOICES),
            (
                "auto",
                "gpt-5.6-luna",
                "gpt-5.4-mini",
                "gpt-5-mini",
                "gpt-5.4-nano",
                "gpt-5-nano",
                "gpt-5.6-terra",
                "gpt-5.4",
                "gpt-5",
                "gpt-5.6",
                "gpt-5.5",
                "gpt-4.1-mini",
                "gpt-4o-mini",
                "gpt-4.1-nano",
                "gpt-4.1",
                "gpt-4o",
                "gpt-4-turbo",
                "gpt-4",
                "gpt-3.5-turbo",
                "custom",
            ),
        )

    def test_openai_automatic_selection_prefers_balanced_model(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )
        models = {
            model
            for model, _name in OpenAIMachineryForm.MODEL_CHOICES
            if model not in {"auto", "custom"}
        }

        with patch.object(machine, "_models", models):
            self.assertEqual(machine.get_model(), "gpt-5.6-luna")

    def test_openai_automatic_selection_prefers_current_model(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )

        with patch.object(
            machine,
            "_models",
            {"gpt-5.4-mini", "gpt-4.1-mini", "gpt-4o-mini"},
        ):
            self.assertEqual(machine.get_model(), "gpt-5.4-mini")

    def test_openai_automatic_selection_legacy_catalog(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )

        with patch.object(
            machine,
            "_models",
            {"gpt-3.5-turbo", "gpt-4", "gpt-4-turbo", "gpt-4o"},
        ):
            self.assertEqual(machine.get_model(), "gpt-4o")

    def test_openai_automatic_selection_prefers_gpt_5_6_luna(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )

        with patch.object(
            machine, "_models", {"gpt-5.6", "gpt-5.6-terra", "gpt-5.6-luna"}
        ):
            self.assertEqual(machine.get_model(), "gpt-5.6-luna")

    def test_openai_model_listing_partial_response(self) -> None:
        self.assertEqual(
            OpenAITranslation.parse_models(
                {
                    "data": [
                        None,
                        {"id": None},
                        {"id": ""},
                        {"id": "gpt-5-nano"},
                    ]
                }
            ),
            {"gpt-5-nano"},
        )

    def test_openai_model_listing_empty_response(self) -> None:
        self.assertEqual(OpenAITranslation.parse_models({"data": []}), set())

    def test_openai_model_listing_invalid_response(self) -> None:
        message = (
            "Invalid model listing response: expected a JSON object containing "
            'a "data" list.'
        )
        payloads: tuple[object, ...] = (None, [], {}, {"data": None}, {"data": {}})
        for payload in payloads:
            with (
                self.subTest(payload=payload),
                self.assertRaisesRegex(MachineTranslationError, message),
            ):
                OpenAITranslation.parse_models(payload)

    def test_openai_model_listing_without_valid_identifiers(self) -> None:
        message = (
            "Invalid model listing response: no valid model identifiers were found."
        )
        with self.assertRaisesRegex(MachineTranslationError, message):
            OpenAITranslation.parse_models(
                {"data": [None, "gpt-5-nano", {}, {"id": None}, {"id": ""}]}
            )

    def test_openai_empty_model_list(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )

        with (
            patch.object(machine, "_models", set()),
            self.assertRaisesRegex(
                MachineTranslationError,
                "The model listing endpoint returned no models",
            ),
        ):
            machine.get_model()

    def test_openai_automatic_selection_without_overlap(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )

        with (
            patch.object(machine, "_models", {"custom", "unsupported-model"}),
            self.assertRaises(MachineTranslationError) as raised,
        ):
            machine.get_model()

        self.assertEqual(
            str(raised.exception),
            "Automatic model selection failed: the service returned 2 model "
            "identifiers, but none match the models available for automatic "
            "selection in Weblate. Returned models include: 'custom', "
            "'unsupported-model'. Configure a custom model or update the models "
            "available to the service.",
        )

    def test_openai_configured_model_missing(self) -> None:
        machine = OpenAITranslation(
            {"key": "x", "model": "gpt-5-mini", "persona": "", "style": ""}
        )

        with (
            patch.object(machine, "_models", {"gpt-5-nano"}),
            self.assertRaises(MachineTranslationError) as raised,
        ):
            machine.get_model()

        self.assertEqual(
            str(raised.exception),
            "Configured model 'gpt-5-mini' was not returned by the model listing "
            "endpoint. The service returned 1 model identifier, including: "
            "'gpt-5-nano'. Choose another model or configure it as a custom model.",
        )

    def test_openai_model_sample_is_limited_and_escaped(self) -> None:
        long_model = f"model-{'x' * 100}"
        sample = OpenAITranslation.format_model_sample(
            {"model-e", "model-d", "model-c", "model-b", "model-a\n", long_model}
        )

        self.assertEqual(
            sample,
            "'model-a\\n', 'model-b', 'model-c', 'model-d', 'model-e'; 1 more not "
            "shown",
        )
        self.assertLessEqual(
            len(OpenAITranslation.format_model_id(long_model)),
            82,
        )

    def test_openai_custom_model_skips_discovery(self) -> None:
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "custom",
                "custom_model": "custom-model",
                "persona": "",
                "style": "",
            }
        )

        with (
            patch.object(machine, "request") as request,
            patch.object(machine, "arequest", new=AsyncMock()) as arequest,
        ):
            self.assertEqual(machine.get_model(), "custom-model")
            self.assertEqual(async_to_sync(machine.aget_model)(), "custom-model")

        request.assert_not_called()
        arequest.assert_not_awaited()

    def test_openai_custom_model_missing(self) -> None:
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "custom",
                "custom_model": "",
                "persona": "",
                "style": "",
            }
        )

        with self.assertRaisesRegex(
            MachineTranslationError, "Custom model name is not configured"
        ):
            machine.get_model()

    @http_mock.activate
    def test_openai_empty_model_list_is_cached(self) -> None:
        settings: SettingsDict = {
            "key": "empty-model-list",
            "model": "auto",
            "persona": "",
            "style": "",
        }
        machine = OpenAITranslation(settings)
        cache_key = machine.get_cache_key("models")
        cache.delete(cache_key)
        http_mock.register(
            "GET",
            "https://api.openai.com/v1/models",
            json={"object": "list", "data": []},
        )

        try:
            for current_machine in (machine, OpenAITranslation(settings)):
                with self.assertRaisesRegex(
                    MachineTranslationError,
                    "The model listing endpoint returned no models",
                ):
                    current_machine.get_model()

            self.assertEqual(len(http_mock.calls), 1)
        finally:
            cache.delete(cache_key)

    @http_mock.activate
    def test_openai_invalid_model_list_is_not_cached(self) -> None:
        settings: SettingsDict = {
            "key": "invalid-model-list",
            "model": "auto",
            "persona": "",
            "style": "",
        }
        machine = OpenAITranslation(settings)
        cache_key = machine.get_cache_key("models")
        cache.delete(cache_key)
        http_mock.register(
            "GET",
            "https://api.openai.com/v1/models",
            json={"object": "list"},
        )

        try:
            for current_machine in (machine, OpenAITranslation(settings)):
                with self.assertRaisesRegex(
                    MachineTranslationError,
                    "Invalid model listing response",
                ):
                    current_machine.get_model()

            self.assertEqual(len(http_mock.calls), 2)
        finally:
            cache.delete(cache_key)

    def test_mistral_model_choices(self) -> None:
        self.assertEqual(
            tuple(model for model, _name in MistralMachineryForm.MODEL_CHOICES),
            (
                "auto",
                "mistral-small-latest",
                "ministral-14b-latest",
                "ministral-8b-latest",
                "ministral-3b-latest",
                "mistral-large-latest",
                "mistral-medium-latest",
                "custom",
            ),
        )

    def test_mistral_automatic_selection_prefers_balanced_model(self) -> None:
        machine = MistralTranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )
        models = {
            model
            for model, _name in MistralMachineryForm.MODEL_CHOICES
            if model not in {"auto", "custom"}
        }

        with patch.object(machine, "_models", models):
            self.assertEqual(machine.get_model(), "mistral-small-latest")

    def test_anthropic_model_choices(self) -> None:
        self.assertEqual(
            tuple(model for model, _name in AnthropicMachineryForm.MODEL_CHOICES),
            (
                "claude-haiku-4-5",
                "claude-sonnet-5",
                "claude-opus-5",
                "claude-fable-5-1",
                "claude-opus-4-8",
                "claude-fable-5",
                "custom",
            ),
        )
        self.assertEqual(
            AnthropicMachineryForm.base_fields["model"].initial,
            "claude-haiku-4-5",
        )

    def test_anthropic_current_and_legacy_models(self) -> None:
        for model in (
            "claude-fable-5-1",
            "claude-opus-5",
            "claude-opus-4-8",
            "claude-fable-5",
        ):
            with self.subTest(model=model):
                machine = AnthropicTranslation({"key": "x", "model": model})
                self.assertEqual(machine.get_model(), model)


class LLMProviderResponseTest(SimpleTestCase):
    def test_non_json_response(self) -> None:
        response = httpx2.Response(
            200,
            request=httpx2.Request("POST", "https://example.com/chat"),
            text="not JSON",
        )

        with self.assertRaisesRegex(
            MachineTranslationError, "Could not parse service response as JSON"
        ):
            BaseLLMTranslation.parse_json_response(response)

        with self.assertRaisesRegex(
            MachineTranslationError,
            "Could not parse model listing response as JSON",
        ):
            BaseLLMTranslation.parse_json_response(response, "model listing response")

    def test_openai_response_validation(self) -> None:
        cases: tuple[tuple[object, str], ...] = (
            (None, "Invalid service response: expected a JSON object."),
            ({}, 'Invalid service response: expected "choices" to be a list.'),
            ({"choices": []}, "Service response did not contain an assistant message."),
            (
                {"choices": [None]},
                "Invalid service response: expected a choice object.",
            ),
            (
                {"choices": [{}]},
                'Invalid service response: expected "message" to be an object.',
            ),
            (
                {"choices": [{"message": {}}]},
                "Assistant message did not contain text content.",
            ),
        )

        for payload, message in cases:
            with (
                self.subTest(payload=payload),
                self.assertRaises(MachineTranslationError) as raised,
            ):
                OpenAITranslation.parse_chat_response(payload)
            self.assertEqual(str(raised.exception), message)

        self.assertEqual(
            OpenAITranslation.parse_chat_response(
                {"choices": [{"message": {"content": ""}}]}
            ),
            "",
        )

    def test_anthropic_response_validation(self) -> None:
        cases: tuple[tuple[object, str], ...] = (
            (None, "Invalid service response: expected a JSON object."),
            ({}, 'Invalid service response: expected "content" to be a list.'),
            ({"content": []}, "Service response did not contain an assistant message."),
            (
                {"content": [None]},
                "Invalid service response: expected content blocks to be objects.",
            ),
            (
                {"content": [{"type": "thinking", "thinking": ""}]},
                "Assistant message did not contain text content.",
            ),
            (
                {"content": [{"type": "text"}]},
                "Assistant message did not contain text content.",
            ),
        )

        for payload, message in cases:
            with (
                self.subTest(payload=payload),
                self.assertRaises(MachineTranslationError) as raised,
            ):
                AnthropicTranslation.parse_chat_response(payload)
            self.assertEqual(str(raised.exception), message)

        self.assertEqual(
            AnthropicTranslation.parse_chat_response(
                {
                    "content": [
                        {"type": "thinking", "thinking": ""},
                        {"type": "text", "text": ""},
                    ]
                }
            ),
            "",
        )

    def test_ollama_response_validation(self) -> None:
        cases: tuple[tuple[object, str], ...] = (
            (None, "Invalid service response: expected a JSON object."),
            ({}, "Service response did not contain an assistant message."),
            (
                {"message": None},
                'Invalid service response: expected "message" to be an object.',
            ),
            (
                {"message": {}},
                "Assistant message did not contain text content.",
            ),
        )

        for payload, message in cases:
            with (
                self.subTest(payload=payload),
                self.assertRaises(MachineTranslationError) as raised,
            ):
                OllamaTranslation.parse_chat_response(payload)
            self.assertEqual(str(raised.exception), message)

        self.assertEqual(
            OllamaTranslation.parse_chat_response({"message": {"content": ""}}),
            "",
        )


class OpenAITranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS: type[BaseLLMTranslation] = OpenAITranslation
    EXPECTED_LEN = 1
    ENGLISH = "en"
    SUPPORTED = "zh-TW"
    NOTSUPPORTED = None
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "model": "auto",
        "persona": "",
        "style": "",
    }
    TRACE_MODEL: ClassVar[str] = "gpt-5-nano"
    EXPECTED_ORIGIN: ClassVar[str] = "gpt-5-nano"

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    def mock_error(self) -> NoReturn:
        self.skipTest("Not tested")

    @staticmethod
    def mock_models() -> None:
        http_mock.register(
            "GET",
            "https://api.openai.com/v1/models",
            json={
                "object": "list",
                "data": [
                    {
                        "id": OpenAITranslationTest.TRACE_MODEL,
                        "object": "model",
                        "created": 1686935002,
                        "owned_by": "test",
                    }
                ],
            },
        )

    def mock_response(self, content: str = '["Ahoj světe"]') -> None:
        self.mock_models()
        http_mock.register(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            json={
                "id": "chatcmpl-123",
                "object": "chat.completion",
                "created": 1677652288,
                "model": self.TRACE_MODEL,
                "system_fingerprint": "fp_44709d6fcb",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": content,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 12,
                    "total_tokens": 21,
                },
            },
        )

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )

    def test_prompt_forbids_metadata_output(self) -> None:
        self.assertIn('object containing only "parts"', PROMPT)
        self.assertIn(
            "Do not emit empty extra strings, diagnostics, explanations, or metadata.",
            PROMPT,
        )
        self.assertIn(
            "do not include their check_id, name, description, or generated "
            "diagnostics in output",
            PROMPT,
        )
        self.assertIn("Prefer structured objects when", PROMPT)

    @http_mock.activate
    def test_translate_traces_resolved_model_breadcrumb(self) -> None:
        self.mock_response()
        machine = self.get_machine()

        with patch("weblate.machinery.llm.add_breadcrumb") as mock_add_breadcrumb:
            translations = machine.download_multiple_translations(
                "en", "fr", [("Hello", None)]
            )

        model_call = next(
            call
            for call in mock_add_breadcrumb.call_args_list
            if call.args[:2] == (machine.name, "model")
        )
        self.assertEqual(model_call.kwargs["model"], self.TRACE_MODEL)
        self.assertNotIn("key", model_call.kwargs)
        self.assertEqual(translations["Hello"][0]["origin"], self.EXPECTED_ORIGIN)

    @http_mock.activate
    def test_async_translate_origin(self) -> None:
        self.mock_response()
        machine = self.get_machine()
        translations = async_to_sync(machine.adownload_multiple_translations)(
            "en", "fr", [("Hello", None)]
        )
        self.assertEqual(translations["Hello"][0]["origin"], self.EXPECTED_ORIGIN)

    def test_translate_sends_unit_context(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, %s!",
            flags="python-format",
            context="greeting.button",
        )
        unit.source_unit.explanation = "Shown on the greeting button."
        label_languages = []

        class FakeCheck:
            name = "same"
            dismissed = False

            @staticmethod
            def get_name() -> str:
                label_languages.append(get_language())
                return "Unchanged translation"

            @staticmethod
            def get_description() -> str:
                label_languages.append(get_language())
                return "<strong>Source</strong> and translation are identical."

        unit.__dict__["all_checks"] = [FakeCheck()]
        typed_unit = cast("Unit", unit)
        cleaned_source, _replacements = machine.cleanup_text(unit.source, typed_unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            item = payload["strings"][0]
            self.assertEqual(item["context"], "greeting.button")
            self.assertEqual(item["explanation"], "Shown on the greeting button.")
            self.assertEqual(
                item["failing_checks"],
                [
                    {
                        "check_id": "same",
                        "name": "Unchanged translation",
                        "description": "Source and translation are identical.",
                    }
                ],
            )
            self.assertEqual(item["placeholders"], {"@@PH7@@": "%s"})
            return json.dumps(["Bonjour @@PH7@@!"])

        with (
            translation_override("cs"),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en", "fr", [(cleaned_source, typed_unit)]
            )

        self.assertEqual(translation[cleaned_source][0]["text"], "Bonjour @@PH7@@!")
        self.assertEqual(label_languages, ["en", "en"])

    def test_translate_sends_source_notes(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="New", context="ActionNew")
        unit.source_unit.note = "Button that creates a new examination type."
        unit.note = "Stale comment copied into the translation file."
        typed_unit = cast("Unit", unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(
                item["notes"], "Button that creates a new examination type."
            )
            return json.dumps(["Nouveau"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en", "fr", [("New", typed_unit)]
            )

        self.assertEqual(translation["New"][0]["text"], "Nouveau")

    def test_translate_falls_back_to_unit_notes(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="New", context="ActionNew")
        unit.note = "Button that creates a new examination type."
        typed_unit = cast("Unit", unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(
                item["notes"], "Button that creates a new examination type."
            )
            return json.dumps(["Nouveau"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en", "fr", [("New", typed_unit)]
            )

        self.assertEqual(translation["New"][0]["text"], "Nouveau")

    def test_translate_omits_empty_notes(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="New", context="ActionNew")
        typed_unit = cast("Unit", unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            self.assertNotIn("notes", json.loads(content)["strings"][0])
            return json.dumps(["Nouveau"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            machine.download_multiple_translations("en", "fr", [("New", typed_unit)])

    def test_translate_uses_neutral_previous_messages_without_czech(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Hello, world!")
        typed_unit = cast("Unit", unit)

        def request_callback(
            _prompt: str,
            _content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            previous_payload = json.loads(previous_content)
            self.assertEqual(previous_payload["source_language"], "en")
            self.assertEqual(previous_payload["target_language"], "fr")
            self.assertEqual(
                [item["source"] for item in previous_payload["strings"]],
                list(LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES),
            )
            self.assertEqual(
                json.loads(previous_response),
                list(LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES),
            )
            self.assertNotIn("Nazdar", previous_content)
            self.assertNotIn("Nazdar", previous_response)
            self.assertNotIn("Dobré ráno", previous_response)
            return json.dumps(["Bonjour le monde!"])

        with (
            patch.object(machine, "_get_project_previous_examples", return_value=[]),
            patch.object(machine, "_get_curated_previous_examples", return_value=[]),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Bonjour le monde!")

    def test_translate_uses_curated_previous_messages_for_target_language(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Hello, world!")
        typed_unit = cast("Unit", unit)
        curated_translations = {
            "Hello, @@PH1@@!": "Bonjour, @@PH1@@!",
            'Click <a href="/x">Save</a>.': ('Cliquez <a href="/x">Enregistrer</a>.'),
            "@@PH1@@ failed checks": "@@PH1@@ vérifications échouées",
        }

        def request_callback(
            _prompt: str,
            _content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            previous_payload = json.loads(previous_content)
            self.assertEqual(previous_payload["source_language"], "en")
            self.assertEqual(previous_payload["target_language"], "fr")
            self.assertEqual(
                [item["source"] for item in previous_payload["strings"]],
                list(LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES),
            )
            self.assertEqual(
                json.loads(previous_response),
                [
                    curated_translations[source]
                    for source in LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES
                ],
            )
            return json.dumps(["Bonjour le monde!"])

        with (
            patch.object(machine, "_get_project_previous_examples", return_value=[]),
            patch(
                "weblate.machinery.llm.pgettext",
                side_effect=lambda _context, source: (
                    curated_translations[source] if get_language() == "fr" else source
                ),
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Bonjour le monde!")

    def test_translate_uses_curated_previous_messages_for_source_language(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Ahoj, světe!")
        typed_unit = cast("Unit", unit)
        curated_sources = {
            "Hello, @@PH1@@!": "Ahoj, @@PH1@@!",
            'Click <a href="/x">Save</a>.': 'Klikněte <a href="/x">Uložit</a>.',
            "@@PH1@@ failed checks": "@@PH1@@ neúspěšných kontrol",
        }
        curated_translations = {
            "Hello, @@PH1@@!": "Bonjour, @@PH1@@!",
            'Click <a href="/x">Save</a>.': ('Cliquez <a href="/x">Enregistrer</a>.'),
            "@@PH1@@ failed checks": "@@PH1@@ vérifications échouées",
        }

        def request_callback(
            _prompt: str,
            _content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            previous_payload = json.loads(previous_content)
            self.assertEqual(previous_payload["source_language"], "cs")
            self.assertEqual(previous_payload["target_language"], "fr")
            self.assertEqual(
                [item["source"] for item in previous_payload["strings"]],
                [
                    curated_sources[source]
                    for source in LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES
                ],
            )
            self.assertEqual(
                json.loads(previous_response),
                [
                    curated_translations[source]
                    for source in LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES
                ],
            )
            return json.dumps(["Bonjour le monde!"])

        def get_curated_translation(_context: str, source: str) -> str:
            if get_language() == "cs":
                return curated_sources[source]
            if get_language() == "fr":
                return curated_translations[source]
            return source

        with (
            patch.object(machine, "_get_project_previous_examples", return_value=[]),
            patch(
                "weblate.machinery.llm.pgettext",
                side_effect=get_curated_translation,
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "cs",
                "fr",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Bonjour le monde!")

    def test_translate_keeps_curated_previous_messages_with_project_examples(
        self,
    ) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Hello, world!")
        typed_unit = cast("Unit", unit)
        curated_translations = {
            "Hello, @@PH1@@!": "Bonjour, @@PH1@@!",
            'Click <a href="/x">Save</a>.': ('Cliquez <a href="/x">Enregistrer</a>.'),
            "@@PH1@@ failed checks": "@@PH1@@ vérifications échouées",
        }
        project_examples = [{"source": "Project source", "target": "Cible locale"}]

        def request_callback(
            _prompt: str,
            _content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            previous_payload = json.loads(previous_content)
            previous_sources = [item["source"] for item in previous_payload["strings"]]
            self.assertEqual(previous_payload["source_language"], "en")
            self.assertEqual(previous_payload["target_language"], "fr")
            self.assertEqual(
                previous_sources,
                [*LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES, "Project source"],
            )
            self.assertEqual(
                json.loads(previous_response),
                [
                    *[
                        curated_translations[source]
                        for source in LLM_CURATED_PREVIOUS_EXAMPLE_SOURCES
                    ],
                    "Cible locale",
                ],
            )
            return json.dumps(["Bonjour le monde!"])

        with (
            patch.object(
                machine, "_get_project_previous_examples", return_value=project_examples
            ),
            patch(
                "weblate.machinery.llm.pgettext",
                side_effect=lambda _context, source: (
                    curated_translations[source] if get_language() == "fr" else source
                ),
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Bonjour le monde!")

    def test_translate_sends_language_instructions(self) -> None:
        machine = OpenAITranslation(
            {
                **self.CONFIGURATION,
                "language_instructions": {
                    "pt": "Prefer Brazilian Portuguese.",
                    "pt-BR": "Use Brazilian Portuguese.",
                },
            }
        )
        unit = make_unit(code="pt_BR", source="Hello, world!")
        typed_unit = cast("Unit", unit)

        def request_callback(
            prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertNotIn("instructions", payload)
            self.assertIn(
                "Target-language project instructions:\nUse Brazilian Portuguese.",
                prompt,
            )
            self.assertNotIn("Prefer Brazilian Portuguese.", prompt)
            return json.dumps(["Olá, mundo!"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "pt-BR",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Olá, mundo!")

    def test_language_instructions_fall_back_to_base_language(self) -> None:
        machine = OpenAITranslation(
            {
                **self.CONFIGURATION,
                "language_instructions": {"pt": "Prefer Brazilian Portuguese."},
            }
        )
        unit = make_unit(code="pt_BR", source="Hello, world!")
        typed_unit = cast("Unit", unit)

        def request_callback(
            prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertNotIn("instructions", payload)
            self.assertIn(
                "Target-language project instructions:\nPrefer Brazilian Portuguese.",
                prompt,
            )
            return json.dumps(["Olá, mundo!"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "pt-BR",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Olá, mundo!")

    def test_language_instructions_match_fuzzy_language_code(self) -> None:
        machine = OpenAITranslation(
            {
                **self.CONFIGURATION,
                "language_instructions": {
                    "pt": "Prefer generic Portuguese.",
                    "pt-rBR": "Use Brazilian Portuguese.",
                },
            }
        )
        unit = make_unit(code="pt_BR", source="Hello, world!")
        typed_unit = cast("Unit", unit)

        def request_callback(
            prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertNotIn("instructions", payload)
            self.assertIn(
                "Target-language project instructions:\nUse Brazilian Portuguese.",
                prompt,
            )
            self.assertNotIn("Prefer generic Portuguese.", prompt)
            return json.dumps(["Olá, mundo!"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "pt_BR",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Olá, mundo!")

    def test_translate_sends_structured_glossary_entries(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Open an account")
        typed_unit = cast("Unit", unit)
        bank_account = make_unit(
            code="fr",
            source="account",
            target="compte bancaire",
            flags="terminology",
        )
        bank_account.source_unit.explanation = "A bank account."
        bank_account.explanation = "Financial account."
        user_account = make_unit(
            code="fr",
            source="account",
            target="compte utilisateur",
        )
        user_account.source_unit.explanation = "A user account."
        user_account.explanation = "Application sign-in account."

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            glossary = json.loads(content)["glossary"]
            self.assertEqual(
                glossary,
                [
                    {
                        "source": "account",
                        "target": "compte bancaire",
                        "source_explanation": "A bank account.",
                        "target_explanation": "Financial account.",
                        "flags": ["terminology"],
                    },
                    {
                        "source": "account",
                        "target": "compte utilisateur",
                        "source_explanation": "A user account.",
                        "target_explanation": "Application sign-in account.",
                    },
                ],
            )
            return json.dumps(["Ouvrir un compte"])

        with (
            patch(
                "weblate.machinery.llm.fetch_glossary_terms",
                new=lambda _units, **_kwargs: None,
            ),
            patch(
                "weblate.machinery.llm.get_glossary_terms",
                return_value=[bank_account, user_account],
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Ouvrir un compte")

    def test_llm_glossary_cache_fetches_without_variants(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Hello, world!")
        typed_unit = cast("Unit", unit)

        with (
            patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: ""),
            patch("weblate.machinery.llm.fetch_glossary_terms") as fetch_terms,
            patch("weblate.machinery.llm.get_glossary_terms", return_value=[]),
        ):
            machine.get_translation_cache_parts(
                typed_unit,
                "en",
                "fr",
                typed_unit.source,
                75,
                {},
            )

        fetch_terms.assert_called_once_with([typed_unit], include_variants=False)

    def test_translate_reuses_cached_llm_glossary_terms(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Unique glossary cache source.")
        typed_unit = cast("Unit", unit)
        fetch_calls: list[tuple[list[Unit], dict[str, object]]] = []

        def fetch_terms(units: list[Unit], **kwargs: object) -> None:
            fetch_calls.append((list(units), kwargs))
            for fetched_unit in units:
                fetched_unit.glossary_terms = []

        with (
            patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: ""),
            patch(
                "weblate.machinery.llm.fetch_glossary_terms", side_effect=fetch_terms
            ),
            patch.object(
                machine,
                "fetch_llm_translations",
                return_value=json.dumps(["Source de cache de glossaire unique."]),
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(typed_unit.source, typed_unit)],
            )

        self.assertEqual(
            translation[typed_unit.source][0]["text"],
            "Source de cache de glossaire unique.",
        )
        self.assertEqual(fetch_calls, [([typed_unit], {"include_variants": False})])

    def test_translation_cache_uses_stable_check_id(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, %s!",
            flags="python-format",
            context="greeting.button",
        )
        typed_unit = cast("Unit", unit)
        cleaned_source, replacements = machine.cleanup_text(unit.source, typed_unit)

        class LocalizedCheck:
            name = "same"
            dismissed = False

            def __init__(self, label: str) -> None:
                self.label = label

            def get_name(self) -> str:
                return self.label

            def get_description(self) -> str:
                return f"{self.label} description"

        unit.__dict__["all_checks"] = [LocalizedCheck("Unchanged translation")]
        english_cache_parts = machine.get_translation_cache_parts(
            typed_unit, "en", "fr", cleaned_source, 75, replacements
        )

        unit.__dict__["all_checks"] = [LocalizedCheck("Unveränderte Übersetzung")]
        german_cache_parts = machine.get_translation_cache_parts(
            typed_unit, "en", "fr", cleaned_source, 75, replacements
        )

        self.assertEqual(english_cache_parts, german_cache_parts)

    def test_translation_cache_sorts_failing_checks(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, %s!",
            flags="python-format",
            context="greeting.button",
        )
        typed_unit = cast("Unit", unit)
        cleaned_source, replacements = machine.cleanup_text(unit.source, typed_unit)

        class NamedCheck:
            dismissed = False

            def __init__(self, name: str) -> None:
                self.name = name

            def get_name(self) -> str:
                return self.name

            def get_description(self) -> str:
                return f"{self.name} description"

        unit.__dict__["all_checks"] = [NamedCheck("same"), NamedCheck("xml")]
        original_cache_parts = machine.get_translation_cache_parts(
            typed_unit, "en", "fr", cleaned_source, 75, replacements
        )

        unit.__dict__["all_checks"] = [NamedCheck("xml"), NamedCheck("same")]
        reordered_cache_parts = machine.get_translation_cache_parts(
            typed_unit, "en", "fr", cleaned_source, 75, replacements
        )

        self.assertEqual(original_cache_parts, reordered_cache_parts)

    def test_translation_cache_uses_glossary_checksum(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, world!",
        )
        typed_unit = cast("Unit", unit)
        cleaned_source, replacements = machine.cleanup_text(unit.source, typed_unit)

        with patch(
            "weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar"
        ):
            original_cache_parts = machine.get_translation_cache_parts(
                typed_unit, "en", "fr", cleaned_source, 75, replacements
            )

        with patch(
            "weblate.glossary.models.get_glossary_tsv", new=lambda _: "foo\tbar-edit"
        ):
            changed_cache_parts = machine.get_translation_cache_parts(
                typed_unit, "en", "fr", cleaned_source, 75, replacements
            )

        self.assertNotEqual(original_cache_parts, changed_cache_parts)

    def test_translation_cache_uses_existing_translation(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, world!",
            target="Bonjour le monde !",
        )
        cleaned_source, replacements = machine.cleanup_text(unit.source, unit)

        original_cache_parts = machine.get_translation_cache_parts(
            unit, "en", "fr", cleaned_source, 75, replacements
        )

        unit.target = "Salut tout le monde !"
        changed_cache_parts = machine.get_translation_cache_parts(
            unit, "en", "fr", cleaned_source, 75, replacements
        )

        unit.target = ""
        unit.state = STATE_EMPTY
        untranslated_cache_parts = machine.get_translation_cache_parts(
            unit, "en", "fr", cleaned_source, 75, replacements
        )

        self.assertNotEqual(original_cache_parts, changed_cache_parts)
        self.assertNotEqual(original_cache_parts, untranslated_cache_parts)
        self.assertNotEqual(changed_cache_parts, untranslated_cache_parts)

    def test_translation_cache_is_scoped_to_translation(self) -> None:
        machine = self.get_machine()
        unit = make_unit(code="fr", source="Hello, world!")
        other_unit = make_unit(code="fr", source="Hello, world!")
        other_translation = other_unit.translation
        other_translation.id = unit.translation.id + 1
        other_unit.translation = other_translation
        cleaned_source, replacements = machine.cleanup_text(unit.source, unit)

        cache_parts = machine.get_translation_cache_parts(
            unit, "en", "fr", cleaned_source, 75, replacements
        )
        other_cache_parts = machine.get_translation_cache_parts(
            other_unit, "en", "fr", cleaned_source, 75, replacements
        )

        self.assertNotEqual(cache_parts, other_cache_parts)

    def test_translation_cache_uses_stable_secondary_language_name(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, world!",
            context="greeting.button",
        )
        typed_unit = cast("Unit", unit)
        cleaned_source, replacements = machine.cleanup_text(unit.source, typed_unit)

        secondary_language = Language.objects.get(code="de")

        def locale_dependent_language_name(_language) -> str:
            if get_language() == "cs":
                return "Localized language"
            return "Default language"

        secondary_unit = make_unit(
            code="de",
            source="Hello, world!",
            target="Secondary text",
        )

        class FakeUnitSet:
            def filter(self, *args, **kwargs):
                return self

            def exclude(self, *args, **kwargs):
                return self

            def select_related(self, *args, **kwargs):
                return self

            @staticmethod
            def first():
                return secondary_unit

        cast(
            "Any", unit.translation.component.project
        ).secondary_language = secondary_language
        unit_set = FakeUnitSet()

        with (
            patch.object(Unit, "unit_set", new=property(lambda _unit: unit_set)),
            patch.object(Language, "__str__", locale_dependent_language_name),
        ):
            with translation_override("en"):
                english_cache_parts = machine.get_translation_cache_parts(
                    typed_unit, "en", "fr", cleaned_source, 75, replacements
                )

            with translation_override("cs"):
                czech_cache_parts = machine.get_translation_cache_parts(
                    typed_unit, "en", "fr", cleaned_source, 75, replacements
                )

        self.assertEqual(english_cache_parts, czech_cache_parts)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(
                item["secondary"],
                {
                    "language": "de",
                    "language_name": secondary_language.get_name(),
                    "text": "Secondary text",
                },
            )
            return json.dumps(["Bonjour le monde!"])

        with (
            translation_override("cs"),
            patch.object(Unit, "unit_set", new=property(lambda _unit: unit_set)),
            patch.object(Language, "__str__", locale_dependent_language_name),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en", "fr", [(cleaned_source, typed_unit)]
            )

        self.assertEqual(translation[cleaned_source][0]["text"], "Bonjour le monde!")

    def test_translate_caches_secondary_lookup_for_request(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Hello, world!",
            context="greeting.button",
        )
        typed_unit = cast("Unit", unit)
        secondary_language = make_language("de")
        secondary_unit = make_unit(
            code="de",
            source="Hello, world!",
            target="Secondary text",
        )

        class FakeUnitSet:
            def __init__(self) -> None:
                self.first_calls = 0

            def filter(self, *args, **kwargs):
                return self

            def exclude(self, *args, **kwargs):
                return self

            def select_related(self, *args, **kwargs):
                return self

            def first(self):
                self.first_calls += 1
                return secondary_unit

        unit_set = FakeUnitSet()
        cast(
            "Any", unit.translation.component.project
        ).secondary_language = secondary_language

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(len(strings), 2)
            self.assertEqual(
                [item["secondary"]["text"] for item in strings],
                ["Secondary text", "Secondary text"],
            )
            return json.dumps(["Bonjour le monde!", "Salut le monde!"])

        with (
            patch.object(Unit, "unit_set", new=property(lambda _unit: unit_set)),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            machine.download_multiple_translations(
                "en",
                "fr",
                [(unit.source, typed_unit), (unit.source, typed_unit)],
            )

        self.assertEqual(unit_set.first_calls, 1)

    def test_translate_sends_monolingual_key(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="Save",
            context="app.menu.save",
        )
        cast("Any", unit.translation.component).has_template = lambda: True
        typed_unit = cast("Unit", unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(item["key"], "app.menu.save")
            self.assertNotIn("context", item)
            return json.dumps(["Enregistrer"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(unit.source, typed_unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Enregistrer")

    def test_translate_sends_plural_context(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source=["One file", "%d files"],
            flags="python-format",
        )
        unit.plural_map = unit.get_source_plurals()
        typed_unit = cast("Unit", unit)
        cleaned_source, _replacements = machine.cleanup_text(
            unit.plural_map[1], typed_unit
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(item["plural"]["form_index"], 1)
            self.assertEqual(item["plural"]["source_forms"], 2)
            self.assertEqual(item["plural"]["target_forms"], 2)
            self.assertEqual(
                item["plural"]["source_formula"], "nplurals=2; plural=(n != 1);"
            )
            self.assertIn("target_formula", item["plural"])
            self.assertEqual(item["placeholders"], {"@@PH0@@": "%d"})
            return json.dumps(["@@PH0@@ fichiers"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(cleaned_source, typed_unit)],
            )

        self.assertEqual(translation[cleaned_source][0]["text"], "@@PH0@@ fichiers")

    def test_translate_sends_duplicate_plural_placeholder_context(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source=["%d file", "%s file"],
            flags="python-format",
        )
        unit.plural_map = unit.get_source_plurals()
        typed_unit = cast("Unit", unit)
        cleaned_sources = [
            machine.cleanup_text(source, typed_unit)[0] for source in unit.plural_map
        ]
        self.assertEqual(cleaned_sources, ["@@PH0@@ file", "@@PH0@@ file"])

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(
                [item["plural"]["form_index"] for item in strings],
                [0, 1],
            )
            self.assertEqual(
                [item["placeholders"] for item in strings],
                [{"@@PH0@@": "%d"}, {"@@PH0@@": "%s"}],
            )
            return json.dumps(["@@PH0@@ fichier", "@@PH0@@ fichiers"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(source, typed_unit) for source in cleaned_sources],
            )

        self.assertEqual(
            [item["text"] for item in translation[cleaned_sources[0]]],
            ["@@PH0@@ fichier", "@@PH0@@ fichiers"],
        )

    def test_translate_disambiguates_duplicate_plural_sources(self) -> None:
        machine = self.get_machine(use_cache=True)
        unit = make_unit(
            code="fr",
            source=["fish", "fish"],
            target=["", ""],
        )
        typed_unit = cast("Unit", unit)
        translations_by_form = {0: "poisson", 1: "poissons"}
        seen_form_indexes = []

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(len(strings), 1)
            form_index = strings[0]["plural"]["form_index"]
            seen_form_indexes.append(form_index)
            return json.dumps([translations_by_form[form_index]])

        with (
            patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: ""),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.translate(typed_unit)

        self.assertEqual(seen_form_indexes, [0, 1])
        self.assertEqual(
            [[item["text"] for item in items] for items in translation],
            [["poisson"], ["poissons"]],
        )

    def test_duplicate_plural_cache_tracks_occurrence_context(self) -> None:
        machine = self.get_machine(use_cache=True)
        unit = make_unit(
            code="fr",
            source=["fish", "fish"],
            target=["", ""],
        )
        typed_unit = cast("Unit", unit)
        secondary_unit = make_unit(
            code="de",
            source=["fish", "fish"],
            target=["Fisch", "Fische old"],
        )
        secondary_language = make_language("de")

        class FakeUnitSet:
            def filter(self, *args, **kwargs):
                return self

            def exclude(self, *args, **kwargs):
                return self

            def select_related(self, *args, **kwargs):
                return self

            @staticmethod
            def first():
                return secondary_unit

        cast(
            "Any", unit.translation.component.project
        ).secondary_language = secondary_language
        unit_set = FakeUnitSet()
        translations_by_secondary = {
            "Fisch": "poisson",
            "Fische old": "poissons old",
            "Fische new": "poissons new",
        }
        seen_secondary = []

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(len(strings), 1)
            secondary = strings[0]["secondary"]["text"]
            seen_secondary.append(secondary)
            return json.dumps([translations_by_secondary[secondary]])

        with (
            patch("weblate.glossary.models.get_glossary_tsv", new=lambda _: ""),
            patch.object(Unit, "unit_set", new=property(lambda _unit: unit_set)),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.translate(typed_unit)
            self.assertEqual(seen_secondary, ["Fisch", "Fische old"])
            self.assertEqual(
                [[item["text"] for item in items] for items in translation],
                [["poisson"], ["poissons old"]],
            )

            secondary_unit.target = join_plural(["Fisch", "Fische new"])
            seen_secondary.clear()
            translation = machine.translate(typed_unit)

        self.assertEqual(seen_secondary, ["Fische new"])
        self.assertEqual(
            [[item["text"] for item in items] for items in translation],
            [["poisson"], ["poissons new"]],
        )

    def test_translate_sends_selected_source_plural_context(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source=["One file", "%d files"],
            flags="python-format",
        )
        secondary_language = make_language("pl")
        cast(
            "Any", unit.translation.component.project
        ).secondary_language = secondary_language
        unit.plural_map = ["%d plik", "%d pliki"]
        typed_unit = cast("Unit", unit)
        cleaned_source, _replacements = machine.cleanup_text(
            unit.plural_map[0], typed_unit
        )
        default_source_formula = (
            unit.translation.component.source_language.plural.plural_form
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(
                item["plural"]["source_forms"], secondary_language.plural.number
            )
            self.assertEqual(
                item["plural"]["source_formula"],
                secondary_language.plural.plural_form,
            )
            self.assertNotEqual(
                item["plural"]["source_formula"], default_source_formula
            )
            self.assertEqual(item["placeholders"], {"@@PH0@@": "%d"})
            return json.dumps(["@@PH0@@ fichier"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "pl",
                "fr",
                [(cleaned_source, typed_unit)],
            )

        self.assertEqual(translation[cleaned_source][0]["text"], "@@PH0@@ fichier")

    def test_batch_translate_preserves_duplicate_source_context(self) -> None:
        machine = self.get_machine()
        unit1 = make_unit(code="fr", source="Archive", context="noun")
        unit2 = make_unit(code="fr", source="Archive", context="verb")
        response_by_context = {
            "noun": "Archive as noun",
            "verb": "Archive as verb",
        }
        seen_contexts = []

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(len(strings), 1)
            context = strings[0]["context"]
            seen_contexts.append(context)
            return json.dumps([response_by_context[context]])

        with (
            patch.object(
                machine,
                "get_translation_cache_key",
                side_effect=AssertionError("cache key should not be built"),
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            machine.batch_translate([unit1, unit2])

        self.assertEqual(seen_contexts, ["noun", "verb"])
        self.assertEqual(unit1.machinery["translation"], ["Archive as noun"])
        self.assertEqual(unit2.machinery["translation"], ["Archive as verb"])

    def test_batch_translate_preserves_valid_duplicate_before_rejected_batch(
        self,
    ) -> None:
        machine = self.get_machine()
        unit1 = make_unit(
            code="fr", source="Archive %s", context="noun", flags="python-format"
        )
        unit2 = make_unit(
            code="fr", source="Archive %s", context="verb", flags="python-format"
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(len(strings), 1)
            item = strings[0]
            if item["context"] == "noun":
                placeholder = next(iter(item["placeholders"]))
                return json.dumps([f"Archive noun {placeholder}"])
            return json.dumps(["Archive verb"])

        with (
            patch.object(
                machine,
                "get_translation_cache_key",
                side_effect=AssertionError("cache key should not be built"),
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            machine.batch_translate([unit1, unit2])

        self.assertEqual(unit1.machinery["translation"], ["Archive noun %s"])
        self.assertEqual(unit2.machinery["translation"], [""])

    def test_async_translate_sources_preserves_valid_duplicate_before_rejected_batch(
        self,
    ) -> None:
        machine = self.get_machine()
        unit1 = make_unit(
            code="fr", source="Archive %s", context="noun", flags="python-format"
        )
        unit2 = make_unit(
            code="fr", source="Archive %s", context="verb", flags="python-format"
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            if item["context"] == "noun":
                placeholder = next(iter(item["placeholders"]))
                return json.dumps([f"Archive noun {placeholder}"])
            return json.dumps(["Archive verb"])

        translate = machine._atranslate_sources  # ruff: ignore[private-member-access]
        with patch.object(
            machine, "afetch_llm_translations", side_effect=request_callback
        ):
            translations = async_to_sync(translate)(
                "en", "fr", [(unit1.source, unit1), (unit2.source, unit2)]
            )

        self.assertEqual(translations[0][0]["text"], "Archive noun %s")
        self.assertEqual(translations[1], [])

    def test_batch_translate_rejected_duplicate_batches_still_raise(self) -> None:
        machine = self.get_machine()
        unit1 = make_unit(
            code="fr", source="Archive %s", context="noun", flags="python-format"
        )
        unit2 = make_unit(
            code="fr", source="Archive %s", context="verb", flags="python-format"
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            self.assertEqual(len(strings), 1)
            return json.dumps(["Archive without placeholder"])

        with (
            patch.object(
                machine,
                "get_translation_cache_key",
                side_effect=AssertionError("cache key should not be built"),
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            machine.batch_translate([unit1, unit2])

    @http_mock.activate
    def test_translate_repairs_invalid_json_string_quotes(self) -> None:
        source = "Synthetic source string for malformed JSON recovery."
        self.mock_response('["Préfixe "citation" suffixe"]')

        translation = self.assert_translate(
            "fr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Préfixe "citation" suffixe',
        )

    @http_mock.activate
    def test_translate_repairs_invalid_json_string_quotes_before_colon(self) -> None:
        source = "Synthetic source string for malformed JSON recovery."
        self.mock_response('["Bouton "Enregistrer": conserve les modifications"]')

        translation = self.assert_translate(
            "fr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Bouton "Enregistrer": conserve les modifications',
        )

    @http_mock.activate
    def test_translate_repairs_invalid_json_string_quotes_before_brace(self) -> None:
        source = "Synthetic source string for malformed JSON recovery."
        self.mock_response('["Utiliser "}" pour fermer"]')

        translation = self.assert_translate(
            "fr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Utiliser "}" pour fermer',
        )

    @http_mock.activate
    def test_translate_repairs_invalid_structured_json_string_quotes(self) -> None:
        source = "Synthetic source string for structured JSON recovery."
        self.mock_response(
            '[{"parts":[{"type":"text","text":"Préfixe "citation" suffixe"}]}]'
        )

        translation = self.assert_translate(
            "fr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Préfixe "citation" suffixe',
        )

    @http_mock.activate
    def test_translate_repairs_invalid_structured_json_string_quotes_before_colon(
        self,
    ) -> None:
        source = "Synthetic source string for structured JSON recovery."
        self.mock_response(
            '[{"parts":[{"type":"text","text":"Bouton "Enregistrer": conserve les modifications"}]}]'
        )

        translation = self.assert_translate(
            "fr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Bouton "Enregistrer": conserve les modifications',
        )

    @http_mock.activate
    def test_translate_repairs_invalid_structured_json_string_quotes_before_brace(
        self,
    ) -> None:
        source = "Synthetic source string for structured JSON recovery."
        self.mock_response(
            '[{"parts":[{"type":"text","text":"Utiliser "}" pour fermer"}]}]'
        )

        translation = self.assert_translate(
            "fr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Utiliser "}" pour fermer',
        )

    @http_mock.activate
    def test_translate_repairs_invalid_structured_json_string_quote_at_end(
        self,
    ) -> None:
        source = "Synthetic source string for terminal quote recovery."
        self.mock_response(
            '[{"parts":[{"type":"text","text":"Synthetic terminal quote""}]}]'
        )

        translation = self.assert_translate(
            "cs",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            'Synthetic terminal quote"',
        )

    @http_mock.activate
    def test_translate_repairs_structured_json_code_fence(self) -> None:
        source = "Synthetic source string for fenced JSON recovery."
        self.mock_response(
            '```json\n[{"parts":[{"type":"text","text":"Synthetic fenced translation"}]}]\n```'
        )

        translation = self.assert_translate(
            "hr",
            source,
            1,
        )

        self.assertEqual(
            translation[0][0]["text"],
            "Synthetic fenced translation",
        )

    @http_mock.activate
    def test_translate_repairs_truncated_structured_json_container(self) -> None:
        self.mock_response(
            '[{"parts":[{"type":"text","text":"Genel Müdür"}]},'
            '{"parts":[{"type":"text","text":"CEO\'dan beri"}]}'
        )

        translation = self.get_machine().download_multiple_translations(
            "en",
            "tr",
            [("CEO", None), ("CEO Since", None)],
        )

        self.assertEqual(translation["CEO"][0]["text"], "Genel Müdür")
        self.assertEqual(translation["CEO Since"][0]["text"], "CEO'dan beri")

    @http_mock.activate
    def test_translate_repairs_missing_structured_part_object_close(self) -> None:
        source = "Synthetic source string for missing object close recovery."
        response = (
            '[{"parts": [{"type": "text", "text": '
            '"Synthetic missing object close translation."]}]'
        )
        self.mock_response(response)

        translation = self.assert_translate("cs", source, 1)

        self.assertEqual(
            translation[0][0]["text"],
            "Synthetic missing object close translation.",
        )

    @http_mock.activate
    def test_translate_uses_llm_placeholder_syntax(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            self.assertIn("@@PH", content)
            self.assertNotIn("[X", content)

            placeholder = re.search(r"@@PH\d+@@", content)
            if placeholder is None:
                self.fail("Expected placeholder in LLM request")

            previous_payload = json.loads(previous_content)
            previous_sources = [item["source"] for item in previous_payload["strings"]]
            self.assertIn(
                "<code>API</code> @@PH2@@",
                previous_sources,
            )
            self.assertNotIn("[X", previous_content)

            previous_translations = json.loads(previous_response)
            self.assertIn(
                "<code>API</code> @@PH2@@",
                previous_translations,
            )

            return json.dumps([f"Bonjour {placeholder.group()}! <<foo>>"])

        with (
            patch.object(machine, "_get_curated_previous_examples", return_value=[]),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = self.assert_translate(
                "fr",
                "Hello, %s! <<foo>>",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

        self.assertEqual(translation[0][0]["text"], "Bonjour %s! <<foo>>")

    def test_translate_uses_structured_parts_for_rst_wrappers(self) -> None:
        machine = self.get_machine()
        source = (
            "Site administrators with the site-wide ``user.edit`` permission can "
            "perform the same bulk cleanup across all projects from the "
            ":ref:`management interface <management-interface>` on the "
            ":guilabel:`Users` tab. Open the user's profile, select the "
            ":guilabel:`Edit` tab, and use :guilabel:`Contribution cleanup`."
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            parts = item["parts"]
            placeholder_texts = [
                part["text"]
                for part in parts
                if part["type"] == "placeholder" and part["translatable"]
            ]
            self.assertEqual(
                placeholder_texts,
                ["management interface", "Users", "Edit", "Contribution cleanup"],
            )
            self.assertEqual(
                [
                    (part["kind"], part.get("role"))
                    for part in parts
                    if part["type"] == "placeholder" and part["translatable"]
                ],
                [
                    ("markup", "ref"),
                    ("markup", "guilabel"),
                    ("markup", "guilabel"),
                    ("markup", "guilabel"),
                ],
            )

            text_translations = iter(
                [
                    (
                        "Plattformadministratoren mit der plattformweiten "
                        "``user.edit``-Berechtigung koennen die gleiche "
                        "Massenbereinigung ueber die "
                    ),
                    " auf der ",
                    (
                        "-Registerkarte ausfuehren. Das Profil des Benutzers "
                        "oeffnen, die "
                    ),
                    "-Registerkarte waehlen und ",
                    ".",
                ]
            )
            placeholder_translations = {
                "management interface": "Verwaltungsoberflaeche",
                "Users": "Benutzer",
                "Edit": "Bearbeiten",
                "Contribution cleanup": "Beitragsbereinigung",
            }
            output_parts = []
            for part in parts:
                if part["type"] == "text":
                    output_parts.append(
                        {"type": "text", "text": next(text_translations)}
                    )
                else:
                    output_part = part.copy()
                    output_part["text"] = placeholder_translations[part["text"]]
                    output_parts.append(output_part)

            return json.dumps([{"parts": output_parts}])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "de",
                source,
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

        self.assertIn(
            ":ref:`Verwaltungsoberflaeche <management-interface>`",
            translation[0][0]["text"],
        )
        self.assertIn(":guilabel:`Benutzer`", translation[0][0]["text"])
        self.assertIn(":guilabel:`Bearbeiten`", translation[0][0]["text"])
        self.assertIn(":guilabel:`Beitragsbereinigung`", translation[0][0]["text"])

    def test_translate_rejects_structured_markdown_autolink_target_change(
        self,
    ) -> None:
        machine = self.get_machine()
        source = "See <https://example.com> or <noreply@example.com>."

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            protected_parts = [
                part
                for part in parts
                if part["type"] == "placeholder"
                and part["text"] in {"https://example.com", "noreply@example.com"}
            ]
            self.assertEqual(
                [(part["text"], part["translatable"]) for part in protected_parts],
                [("https://example.com", False), ("noreply@example.com", False)],
            )

            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "text":
                    output_part["text"] = {"See ": "Voir ", " or ": " ou ", ".": "."}[
                        part["text"]
                    ]
                elif part["text"] == "https://example.com":
                    output_part["text"] = "https://example.org"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                source,
                1,
                machine=machine,
                unit_args={"flags": "md-text"},
            )

    def test_translate_rejects_structured_markdown_delimiter_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "gras *"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "Use **bold**.",
                1,
                machine=machine,
                unit_args={"flags": "md-text"},
            )

    def test_translate_accepts_structured_markdown_existing_delimiter_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            self.assertEqual(parts[1]["text"], "snake_case")
            self.assertTrue(parts[1]["translatable"])
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "text":
                    output_part["text"] = {"Use ": "Utiliser ", ".": "."}[part["text"]]
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "Use __snake_case__.",
                1,
                machine=machine,
                unit_args={"flags": "md-text"},
            )

        self.assertEqual(translation[0][0]["text"], "Utiliser __snake_case__.")

    def test_translate_accepts_mixed_structured_and_legacy_reply(self) -> None:
        machine = self.get_machine()
        source = "Use :guilabel:`Save`."
        unit = make_unit(code="fr", source=source, flags="rst-text")
        typed_unit = cast("Unit", unit)
        cleaned_source, replacements = machine.cleanup_text(source, typed_unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            text_translations = iter(("Utiliser ", "."))
            for part in parts:
                if part["type"] == "text":
                    output_parts.append(
                        {"type": "text", "text": next(text_translations)}
                    )
                else:
                    output_part = part.copy()
                    output_part["text"] = "Enregistrer"
                    output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}, "Bonjour le monde!"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(cleaned_source, typed_unit), ("Hello, world!", None)],
            )

        self.assertEqual(
            machine.uncleanup_text(
                replacements, translation[cleaned_source][0]["text"]
            ),
            "Utiliser :guilabel:`Enregistrer`.",
        )
        self.assertEqual(translation["Hello, world!"][0]["text"], "Bonjour le monde!")

    def test_translate_rejects_structured_placeholder_metadata_change(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = [part.copy() for part in parts]
            output_parts[1]["id"] = "@@PH999@@"
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "Hello, %s!",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

    def test_translate_rejects_structured_raw_protected_syntax(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = ":guilabel:`Enregistrer`"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                ":guilabel:`Save`",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    def test_translate_rejects_structured_rst_target_marker_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "Premier <second>"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "See :ref:`First <first>`.",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    def test_translate_rejects_structured_rst_delimiter_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "Premier `second"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "See :ref:`First <first>`.",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    def test_translate_rejects_structured_xml_delimiter_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "ici <"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "Click <b>here</b>",
                1,
                machine=machine,
                unit_args={"flags": "xml-text"},
            )

    def test_translate_rejects_structured_escaped_markup_raw_delimiter_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "ici <"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "&lt;strong&gt;Save&lt;/strong&gt;",
                1,
                machine=machine,
                unit_args={"flags": 'placeholders:r"&lt;[a-z/]+&gt;", xml-text'},
            )

    def test_translate_rejects_structured_empty_wrapper_text(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = ""
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "Click <b>here</b>",
                1,
                machine=machine,
                unit_args={"flags": "xml-text"},
            )

    def test_translate_rejects_structured_bbcode_delimiter_in_wrapper_text(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "ici ["
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "Click [b]here[/b]",
                1,
                machine=machine,
                unit_args={"flags": "bbcode-text"},
            )

    def test_translate_rejects_structured_non_text_rst_role_translation(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            self.assertEqual(len(parts), 1)
            self.assertEqual(parts[0]["type"], "placeholder")
            self.assertFalse(parts[0]["translatable"])
            output_part = parts[0].copy()
            output_part["text"] = "x plus y"
            return json.dumps([{"parts": [output_part]}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                ":math:`x + y`",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    def test_translate_accepts_structured_text_rst_role_translation(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            self.assertEqual(len(parts), 1)
            self.assertEqual(parts[0]["type"], "placeholder")
            self.assertTrue(parts[0]["translatable"])
            output_part = parts[0].copy()
            output_part["text"] = "Enregistrer"
            return json.dumps([{"parts": [output_part]}])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                ":code:`Save`",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

        self.assertEqual(translation[0][0]["text"], ":code:`Enregistrer`")

    def test_translate_rejects_structured_single_character_protected_syntax(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "placeholder":
                    output_part["text"] = "Save`button"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                ":guilabel:`Save`",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    def test_translate_rejects_structured_text_single_character_protected_syntax(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "text" and part["text"] == "Use ":
                    output_part["text"] = "Use `"
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "Use :guilabel:`Save`.",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    def test_translate_accepts_structured_text_repeated_plain_placeholder_content(
        self,
    ) -> None:
        machine = self.get_machine()
        source = "Use @@PH4@@ for code."

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            output_parts = []
            for part in parts:
                output_part = part.copy()
                if part["type"] == "text":
                    output_part["text"] = {
                        "Use ": "Utiliser ",
                        " for code.": " pour le code.",
                    }[part["text"]]
                output_parts.append(output_part)
            return json.dumps([{"parts": output_parts}])

        with (
            patch.object(
                type(machine),
                "_get_placeholder_context",
                return_value={"@@PH4@@": "code"},
            ),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [(source, None)],
            )

        self.assertEqual(
            translation[source][0]["text"],
            "Utiliser @@PH4@@ pour le code.",
        )

    @http_mock.activate
    def test_translate_repairs_escaped_placeholders(self) -> None:
        source = "List filtered by responses to custom field @@PH44@@."
        self.mock_response(
            '["Liste filtree selon les responses au champ personnalise \\@\\@PH44 \\@\\@."]'
        )

        translation = self.get_machine().download_multiple_translations(
            "en",
            "fr",
            [(source, None)],
        )

        self.assertEqual(
            translation[source][0]["text"],
            "Liste filtree selon les responses au champ personnalise @@PH44@@.",
        )

    @http_mock.activate
    def test_translate_placeholderizes_existing_translation(self) -> None:
        machine = self.get_machine()
        existing_translation = "Bonjour, %s! <<foo>>"

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertIn("@@PH", content)
            self.assertEqual(
                payload["strings"][0]["translation"],
                "Bonjour, @@PH7@@! <<foo>>",
            )
            return json.dumps(["Bonjour, @@PH7@@! <<foo>>"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "Hello, %s! <<foo>>",
                1,
                machine=machine,
                unit_args={"flags": "python-format", "target": existing_translation},
            )

        self.assertEqual(translation[0][0]["text"], existing_translation)

    def test_translate_recovers_plural_placeholder_source_variant(self) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source=["Single item.", "Items: %d."],
            target=["Articles: %d.", "Articles: %d."],
            flags="python-format",
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertEqual(
                payload["strings"][0]["translation"],
                "Articles: @@PH7@@.",
            )
            return json.dumps(["Articles: %d."])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "fr",
                [("Items: @@PH7@@.", unit)],
            )

        self.assertEqual(
            translation["Items: @@PH7@@."][0]["text"],
            "Articles: @@PH7@@.",
        )

    def test_translate_recovers_secondary_source_plural_placeholder_variant(
        self,
    ) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source=["Single item.", "Items: %d."],
            target=["Articles: %d.", "Articles: %d."],
            flags="python-format",
        )
        unit.plural_map = ["Single mapped item.", "Mapped: %d."]

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertEqual(
                payload["strings"][0]["translation"],
                "Articles: @@PH8@@.",
            )
            return json.dumps(["Articles: %d."])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "de",
                "fr",
                [("Mapped: @@PH8@@.", unit)],
            )

        self.assertEqual(
            translation["Mapped: @@PH8@@."][0]["text"],
            "Articles: @@PH8@@.",
        )

    @http_mock.activate
    def test_translate_omits_unmappable_existing_translation(self) -> None:
        machine = self.get_machine()
        broken_translation = "Bonjour tout le monde! <<foo>>"

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            payload = json.loads(content)
            self.assertNotIn("translation", payload["strings"][0])
            return json.dumps(["Bonjour @@PH7@@! <<foo>>"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "Hello, %s! <<foo>>",
                1,
                machine=machine,
                unit_args={"flags": "python-format", "target": broken_translation},
            )

        self.assertEqual(translation[0][0]["text"], "Bonjour %s! <<foo>>")

    @http_mock.activate
    def test_translate_maps_reordered_distinct_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            source = json.loads(content)["strings"][0]["source"]
            placeholders = re.findall(r"@@PH\d+@@", source)
            self.assertEqual(len(placeholders), 2)
            return json.dumps([f"Items: {placeholders[1]}, value: {placeholders[0]}."])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "Value: %s, items: %d.",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

        self.assertEqual(
            translation[0][0]["text"],
            "Items: %d, value: %s.",
        )

    @http_mock.activate
    def test_translate_maps_reordered_distinct_structured_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 2)
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Items: "},
                            placeholders[1],
                            {"type": "text", "text": ", value: "},
                            placeholders[0],
                            {"type": "text", "text": "."},
                        ]
                    }
                ]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "Value: %s, items: %d.",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

        self.assertEqual(
            translation[0][0]["text"],
            "Items: %d, value: %s.",
        )

    @http_mock.activate
    def test_translate_accepts_split_text_around_reordered_structured_placeholder(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 1)
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Deleted "},
                            placeholders[0],
                            {"type": "text", "text": " files"},
                        ]
                    }
                ]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "%s files deleted",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

        self.assertEqual(
            translation[0][0]["text"],
            "Deleted %s files",
        )

    def test_translate_accepts_reordered_structured_icu_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(
                [part["kind"] for part in placeholders], ["grammar", "grammar"]
            )
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Entre "},
                            placeholders[1],
                            {"type": "text", "text": " et "},
                            placeholders[0],
                        ]
                    }
                ]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "From {start} to {end}",
                1,
                machine=machine,
                unit_args={"flags": "icu-message-format"},
            )

        self.assertEqual(
            translation[0][0]["text"],
            "Entre {end} et {start}",
        )

    def test_translate_accepts_reordered_structured_custom_placeholders(
        self,
    ) -> None:
        machine = self.get_machine()
        unit = make_unit(
            code="fr",
            source="From $1 to $2",
            flags=r'placeholders:r"\$\d+"',
        )

        def get_debug_context(
            content: str, previous_content: str, previous_response: str
        ) -> str:
            def load_json(value: str) -> object:
                try:
                    return json.loads(value)
                except ValueError:  # pragma: no cover - diagnostic path
                    return value

            placeholder_check = check_models.CHECKS.get("placeholders")
            try:
                cleanup = machine.cleanup_text(unit.source, unit)
            except Exception as error:  # pragma: no cover - diagnostic path
                cleanup = f"{error.__class__.__name__}: {error}"
            try:
                highlights = highlight_string(unit.source, unit)
            except Exception as error:  # pragma: no cover - diagnostic path
                highlights = f"{error.__class__.__name__}: {error}"
            try:
                machine_highlights = list(machine.get_highlights(unit.source, unit))
            except Exception as error:  # pragma: no cover - diagnostic path
                machine_highlights = f"{error.__class__.__name__}: {error}"
            try:
                placeholder_values = unit.all_flags.get_value_raw("placeholders")
            except Exception as error:  # pragma: no cover - diagnostic path
                placeholder_values = f"{error.__class__.__name__}: {error}"

            return json.dumps(
                {
                    "content": load_json(content),
                    "previous_content": load_json(previous_content),
                    "previous_response": previous_response,
                    "unit_flags": unit.flags,
                    "unit_all_flags": unit.all_flags.format(),
                    "unit_all_flags_items": repr(unit.all_flags.items()),
                    "unit_placeholder_values": repr(placeholder_values),
                    "unit_plural_map": getattr(unit, "plural_map", None),
                    "parsed_unit_flags": repr(check_flags.parse_flags_text(unit.flags)),
                    "checks_has_placeholders": "placeholders" in check_models.CHECKS,
                    "placeholder_check_type": (
                        type(placeholder_check).__name__
                        if placeholder_check is not None
                        else None
                    ),
                    "typed_flags_args_has_placeholders": (
                        "placeholders" in check_flags.TYPED_FLAGS_ARGS
                    ),
                    "highlight_string": repr(highlights),
                    "machine_highlights": repr(machine_highlights),
                    "cleanup_text": repr(cleanup),
                },
                default=repr,
                indent=2,
                sort_keys=True,
            )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(
                [part["kind"] for part in placeholders],
                ["grammar", "grammar"],
                get_debug_context(content, _previous_content, _previous_response),
            )
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Entre "},
                            placeholders[1],
                            {"type": "text", "text": " et "},
                            placeholders[0],
                        ]
                    }
                ]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.translate(unit)

        self.assertEqual(
            translation[0][0]["text"],
            "Entre $2 et $1",
        )

    def test_translate_accepts_reordered_structured_overlapping_grammar_placeholders(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            string = json.loads(content)["strings"][0]
            parts = string["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(
                [string["placeholders"][part["id"]] for part in placeholders],
                ["${user.name}", "{other.name}"],
            )
            self.assertEqual(
                [part["kind"] for part in placeholders], ["grammar", "grammar"]
            )
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Entre "},
                            placeholders[1],
                            {"type": "text", "text": " et "},
                            placeholders[0],
                        ]
                    }
                ]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "From ${user.name} to {other.name}",
                1,
                machine=machine,
                unit_args={"flags": r'python-brace-format, placeholders:r"\$\{\w+"'},
            )

        self.assertEqual(
            translation[0][0]["text"],
            "Entre {other.name} et ${user.name}",
        )

    @http_mock.activate
    def test_translate_rejects_reordered_structured_markup_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 2)
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Voir "},
                            placeholders[1],
                            {"type": "text", "text": " et "},
                            placeholders[0],
                            {"type": "text", "text": "."},
                        ]
                    }
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "See :ref:`first` and :ref:`second`.",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    @http_mock.activate
    def test_translate_rejects_reordered_structured_escaped_markup_placeholders(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 2)
            return json.dumps(
                [
                    {
                        "parts": [
                            placeholders[1],
                            {"type": "text", "text": "gras"},
                            placeholders[0],
                        ]
                    }
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "&lt;strong&gt;bold&lt;/strong&gt;",
                1,
                machine=machine,
                unit_args={"flags": 'placeholders:r"&lt;[a-z/]+&gt;", xml-text'},
            )

    @http_mock.activate
    def test_translate_rejects_reordered_structured_bbcode_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 2)
            return json.dumps(
                [
                    {
                        "parts": [
                            placeholders[1],
                            {"type": "text", "text": "Enregistrer"},
                            placeholders[0],
                        ]
                    }
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "[b]Save[/b]",
                1,
                machine=machine,
                unit_args={"flags": "bbcode-text"},
            )

    @http_mock.activate
    def test_translate_rejects_structured_placeholder_moved_outside_markup(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 3)
            return json.dumps(
                [
                    {
                        "parts": [
                            placeholders[1],
                            placeholders[0],
                            placeholders[2],
                        ]
                    }
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "[b]%s[/b]",
                1,
                machine=machine,
                unit_args={"flags": "bbcode-text, python-format"},
            )

    @http_mock.activate
    def test_translate_rejects_structured_text_moved_inside_markup(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 2)
            return json.dumps(
                [
                    {
                        "parts": [
                            placeholders[0],
                            {"type": "text", "text": "Enregistrer le bouton"},
                            placeholders[1],
                            {"type": "text", "text": ""},
                        ]
                    }
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "&lt;strong&gt;Save&lt;/strong&gt; button",
                1,
                machine=machine,
                unit_args={"flags": 'placeholders:r"&lt;[a-z/]+&gt;", xml-text'},
            )

    @http_mock.activate
    def test_translate_rejects_reordered_structured_translatable_markup_wrappers(
        self,
    ) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            parts = json.loads(content)["strings"][0]["parts"]
            placeholders = [part for part in parts if part["type"] == "placeholder"]
            self.assertEqual(len(placeholders), 2)
            translated_placeholders = []
            for part, text in zip(placeholders, ("premier", "deuxieme"), strict=True):
                output_part = part.copy()
                output_part["text"] = text
                translated_placeholders.append(output_part)
            return json.dumps(
                [
                    {
                        "parts": [
                            {"type": "text", "text": "Voir "},
                            translated_placeholders[1],
                            {"type": "text", "text": " et "},
                            translated_placeholders[0],
                            {"type": "text", "text": "."},
                        ]
                    }
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                "See :ref:`First <first>` and :ref:`Second <second>`.",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    @http_mock.activate
    def test_translate_rejects_unmappable_rst_markup(self) -> None:
        self.mock_response('["Voir :ref:`branche-cible`."]')  # codespell:ignore

        with self.assertRaises(MachineTranslationError):
            self.assert_translate(
                "fr",
                "See :ref:`target-branch`.",
                1,
                unit_args={"flags": "rst-text"},
            )

    @http_mock.activate
    def test_translate_rejects_unmappable_single_highlight(self) -> None:
        self.mock_response('["Hello, `friend`!"]')

        with self.assertRaises(MachineTranslationError):
            self.assert_translate(
                "fr",
                "Hello, %s!",
                1,
                unit_args={"flags": "python-format"},
            )

    @http_mock.activate
    def test_translate_rejects_placeholder_mismatch(self) -> None:
        self.mock_response('["Synthetic source string without placeholder."]')

        with self.assertRaises(MachineTranslationError):
            self.get_machine().download_multiple_translations(
                "en",
                "fr",
                [("Synthetic source string with @@PH44@@ placeholder.", None)],
            )

    @http_mock.activate
    def test_translate_batch_keeps_valid_items_when_one_is_rejected(self) -> None:
        invalid_source = "Synthetic source string with @@PH44@@ placeholder."
        valid_source = "Synthetic source string without placeholders."
        self.mock_response(
            '["Synthetic translation without placeholder.", "Valid translation"]'
        )
        machine = self.get_machine()

        with patch.object(machine, "log_handled_error") as log_error:
            translations = machine.download_multiple_translations(
                "en",
                "fr",
                [(invalid_source, None), (valid_source, None)],
            )

        self.assertNotIn(invalid_source, translations)
        self.assertEqual(
            translations[valid_source][0]["text"],
            "Valid translation",
        )
        log_error.assert_called_once()

    def test_translate_batch_does_not_cache_rejected_items(self) -> None:
        invalid_source = "Synthetic source string with @@PH44@@ placeholder."
        valid_source = "Synthetic source string without placeholders."
        machine = self.get_machine(use_cache=True)
        translate = machine._translate_sources  # ruff: ignore[private-member-access]
        responses = [
            '["Synthetic translation without placeholder.", "Valid translation"]',
            '["Corrected @@PH44@@ translation"]',
        ]

        with patch.object(
            machine, "fetch_llm_translations", side_effect=responses
        ) as fetch_translations:
            first = translate(
                "en", "fr", [(invalid_source, None), (valid_source, None)]
            )
            second = translate(
                "en", "fr", [(invalid_source, None), (valid_source, None)]
            )

        self.assertEqual(first[0], [])
        self.assertEqual(first[1][0]["text"], "Valid translation")
        self.assertEqual(second[0][0]["text"], "Corrected @@PH44@@ translation")
        self.assertEqual(second[1][0]["text"], "Valid translation")
        self.assertEqual(fetch_translations.call_count, 2)

    @http_mock.activate
    def test_translate_rejects_literal_placeholder_repair_mismatch(self) -> None:
        self.mock_response('["@@PH5@@"]')

        with self.assertRaises(MachineTranslationError):
            self.assert_translate(
                "fr",
                "Keep @@PH5@@ %s",
                1,
                unit_args={"flags": "python-format"},
            )

    @http_mock.activate
    def test_translate_recovers_spaced_placeholder_syntax(self) -> None:
        self.mock_response('["Bonjour @@PH7@ @! <<foo>>"]')

        translation = self.assert_translate(
            "fr",
            "Hello, %s! <<foo>>",
            1,
            unit_args={"flags": "python-format"},
        )

        self.assertEqual(translation[0][0]["text"], "Bonjour %s! <<foo>>")

    @http_mock.activate
    def test_translate_drops_trailing_empty_extra_reply(self) -> None:
        self.mock_response('["**Konfigurēt paziņojumus**:", ""]')

        translation = self.assert_translate(
            "lv",
            "**Configure notifications**:",
            1,
            unit_args={"flags": "rst-text"},
        )

        self.assertEqual(translation[0][0]["text"], "**Konfigurēt paziņojumus**:")

    @http_mock.activate
    def test_translate_wraps_single_structured_reply(self) -> None:
        self.mock_response('{"parts": [{"type": "text", "text": "Premier"}]}')

        translation = self.get_machine().download_multiple_translations(
            "en", "fr", [("One", None)]
        )

        self.assertEqual(translation["One"][0]["text"], "Premier")

    @http_mock.activate
    def test_translate_rejects_bare_structured_reply_for_multiple_sources(self) -> None:
        self.mock_response('{"parts": [{"type": "text", "text": "Premier"}]}')

        with self.assertRaisesMessage(
            MachineTranslationError, "Mismatching assistant reply."
        ):
            self.get_machine().download_multiple_translations(
                "en", "fr", [("One", None), ("Two", None)]
            )

    @http_mock.activate
    def test_translate_rejects_bare_structured_reply_missing_placeholder(self) -> None:
        self.mock_response('{"parts": [{"type": "text", "text": "Bonjour !"}]}')

        with self.assertRaisesMessage(
            MachineTranslationError, "Mismatching assistant reply."
        ):
            self.assert_translate(
                "fr", "Hello, %s!", 1, unit_args={"flags": "python-format"}
            )

    @http_mock.activate
    def test_translate_rejects_bare_structured_reply_with_metadata(self) -> None:
        self.mock_response(
            '{"parts": [{"type": "text", "text": "Premier"}], "diagnostic": "extra"}'
        )

        with self.assertRaisesMessage(
            MachineTranslationError, "Mismatching assistant reply."
        ):
            self.get_machine().download_multiple_translations(
                "en", "fr", [("One", None)]
            )

    @http_mock.activate
    def test_translate_drops_trailing_empty_extra_structured_reply(self) -> None:
        self.mock_response(
            json.dumps(
                [
                    {"parts": [{"type": "text", "text": "Premier"}]},
                    "",
                ]
            )
        )

        translation = self.get_machine().download_multiple_translations(
            "en",
            "fr",
            [("One", None)],
        )

        self.assertEqual(translation["One"][0]["text"], "Premier")

    @http_mock.activate
    def test_translate_recovers_extra_rst_closing_placeholder(self) -> None:
        machine = self.get_machine()
        source = (
            "If upstream no longer contains Weblate commits because they were squash "
            "merged, updating the repository might not be enough. Use "
            ":guilabel:`Reset and reapply` from :guilabel:`Repository maintenance` "
            "to reset Weblate to upstream while keeping pending translations; see "
            ":ref:`manage-vcs-reset-reapply`. Use :guilabel:`Reset and discard` "
            "only when upstream should fully replace Weblate's local changes."
        )

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            cleaned_source = json.loads(content)["strings"][0]["source"]
            return json.dumps(
                [
                    cleaned_source.replace(
                        "Reset and reapply@@PH157@@",
                        "Reset und @@PH157@@erneut anwenden@@PH157@@",
                    )
                ]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "de",
                source,
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

        self.assertIn(
            ":guilabel:`Reset und erneut anwenden`",
            translation[0][0]["text"],
        )

    @http_mock.activate
    def test_translate_restores_placeholder_before_literal_at(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            placeholder = re.search(r"@@PH\d+@@", content)
            if placeholder is None:
                self.fail("Expected placeholder in LLM request")
            self.assertIn(f"{placeholder.group()}@example.com", content)
            return json.dumps([f"{placeholder.group()}@example.com"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "%s@example.com",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

        self.assertEqual(translation[0][0]["text"], "%s@example.com")

    @http_mock.activate
    def test_translate_accepts_adjacent_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            source = json.loads(content)["strings"][0]["source"]
            placeholders = re.findall(r"@@PH\d+@@", source)
            self.assertEqual(len(placeholders), 2)
            return json.dumps([f"{placeholders[0]}{placeholders[1]}"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = self.assert_translate(
                "fr",
                "%s%s",
                1,
                machine=machine,
                unit_args={"flags": "python-format"},
            )

        self.assertEqual(translation[0][0]["text"], "%s%s")

    @http_mock.activate
    def test_translate_rejects_placeholder_with_trailing_at(self) -> None:
        self.mock_response('["Bonjour @@PH7@@@! <<foo>>"]')

        with self.assertRaises(MachineTranslationError):
            self.assert_translate(
                "fr",
                "Hello, %s! <<foo>>",
                1,
                unit_args={"flags": "python-format"},
            )

    @http_mock.activate
    def test_translate_rejects_legacy_placeholder_syntax(self) -> None:
        self.mock_response('["Synthetic source string with [X44X] placeholder."]')

        with self.assertRaises(MachineTranslationError):
            self.get_machine().download_multiple_translations(
                "en",
                "fr",
                [("Synthetic source string with @@PH44@@ placeholder.", None)],
            )

    @http_mock.activate
    def test_translate_rejects_missing_comma_between_items(self) -> None:
        self.mock_response('["Premier" "Deuxieme", "Troisieme"]')

        with self.assertRaises(MachineTranslationError):
            self.get_machine().download_multiple_translations(
                "en",
                "fr",
                [("One", None), ("Two", None)],
            )

    @http_mock.activate
    def test_translate_rejects_non_empty_extra_reply(self) -> None:
        self.mock_response('["Premier", "Deuxieme"]')

        with self.assertRaises(MachineTranslationError):
            self.get_machine().download_multiple_translations(
                "en",
                "fr",
                [("One", None)],
            )

    @http_mock.activate
    def test_translate_rejects_extra_structured_metadata_reply(self) -> None:
        self.mock_response(
            json.dumps(
                [
                    {"parts": [{"type": "text", "text": "Premier"}]},
                    {"diagnostic": "The following markup is missing."},
                ]
            )
        )

        with self.assertRaises(MachineTranslationError):
            self.get_machine().download_multiple_translations(
                "en",
                "fr",
                [("One", None)],
            )

    @http_mock.activate
    def test_translate_ignores_trailing_metadata_reply(self) -> None:
        self.mock_response(
            json.dumps(
                [
                    "Premier",
                    {
                        "description": "The following markup is missing.",
                        "name": "Inconsistent markup",
                    },
                ]
            )
        )

        translation = self.get_machine().download_multiple_translations(
            "en",
            "fr",
            [("One", None)],
        )

        self.assertEqual(translation["One"][0]["text"], "Premier")

    def test_translate_rejects_ambiguous_rst_duplicate_placeholders(self) -> None:
        machine = self.get_machine()

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            cleaned_source = json.loads(content)["strings"][0]["source"]
            placeholders = re.findall(r"@@PH\d+@@", cleaned_source)
            return json.dumps(
                [
                    (
                        f"{placeholders[0]}Save{placeholders[1]}{placeholders[1]} "
                        f"and {placeholders[2]}Open{placeholders[3]}{placeholders[3]}"
                    )
                ]
            )

        with (
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate(
                "fr",
                ":guilabel:`Save` and :guilabel:`Open`",
                1,
                machine=machine,
                unit_args={"flags": "rst-text"},
            )

    @http_mock.activate
    def test_translate_blank_reply_reports_single_exception_event(self) -> None:
        machine = self.get_machine()
        handled_cause = f"machinery[{machine.name}]: Blank assistant reply"
        report_cause = f"machinery[{machine.name}]: Could not fetch translations"

        with (
            patch("weblate.machinery.base.log_handled_exception") as mock_log_handled,
            patch("weblate.machinery.base.report_error") as mock_report_error,
            patch.object(machine, "fetch_llm_translations", return_value=""),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate("fr", "Hello", 1, machine=machine)

        mock_log_handled.assert_called_once_with(handled_cause, extra_log="")
        mock_report_error.assert_called_once_with(
            report_cause,
            extra_log=None,
            exception=ANY,
        )
        self.assertIsInstance(
            mock_report_error.call_args.kwargs["exception"],
            MachineTranslationError,
        )

    @http_mock.activate
    def test_translate_parse_error_reports_single_exception_event(self) -> None:
        machine = self.get_machine()
        handled_cause = (
            f"machinery[{machine.name}]: Could not parse assistant reply as JSON."
        )
        report_cause = f"machinery[{machine.name}]: Could not fetch translations"

        with (
            patch("weblate.machinery.base.log_handled_exception") as mock_log_handled,
            patch("weblate.machinery.base.report_error") as mock_report_error,
            patch.object(
                machine, "fetch_llm_translations", return_value='["Ahoj "svete"]'
            ),
            patch.object(machine, "_repair_json_string_array", return_value=None),
            self.assertRaises(MachineTranslationError),
        ):
            self.assert_translate("fr", "Hello", 1, machine=machine)

        mock_log_handled.assert_called_once_with(
            handled_cause,
            extra_log='["Ahoj "svete"]',
        )
        mock_report_error.assert_called_once_with(
            report_cause,
            extra_log=None,
            exception=ANY,
        )
        self.assertIsInstance(
            mock_report_error.call_args.kwargs["exception"],
            MachineTranslationError,
        )

    @http_mock.activate
    def test_translate_still_rejects_unrepairable_json(self) -> None:
        self.mock_response('["Ahoj světe')

        with self.assertRaises(MachineTranslationError):
            self.assert_translate(self.SUPPORTED, self.SOURCE_TRANSLATED, 1)

    @http_mock.activate
    def test_translate_chains_repaired_json_decode_error(self) -> None:
        self.mock_response('["Ahoj "svete"]')

        with (
            patch.object(
                self.MACHINE_CLS,
                "_repair_json_string_array",
                return_value='["unterminated]',
            ),
            self.assertRaises(MachineTranslationError) as error,
        ):
            self.assert_translate(self.SUPPORTED, self.SOURCE_TRANSLATED, 1)

        self.assertIsInstance(error.exception.__cause__, json.JSONDecodeError)
        self.assertIn(
            "Unterminated string",
            str(error.exception.__cause__),
        )


class OpenAILLMContextTest(FixtureComponentTestCase):
    def test_project_examples_do_not_pair_independent_alternatives(self) -> None:
        unit = self.get_unit(language="cs")
        candidates = unit.translation.unit_set.exclude(pk=unit.pk)
        candidate = candidates.first()
        assert candidate is not None
        candidates.update(state=STATE_EMPTY)
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )
        cases: tuple[tuple[list[str], list[str], list[dict[str, str]]], ...] = (
            (["application", "app"], ["aplikace", "program"], []),
            (["application", "app"], ["aplikace"], []),
            (["application"], ["aplikace", "program"], []),
            (
                ["application"],
                ["aplikace"],
                [{"source": "application", "target": "aplikace"}],
            ),
        )
        for file_format in ("tbx", "csv-multi"):
            unit.translation.component.file_format = file_format
            unit.translation.component.__dict__.pop("file_format_cls", None)
            for sources, targets, expected in cases:
                with self.subTest(
                    file_format=file_format, sources=sources, targets=targets
                ):
                    candidates.filter(pk=candidate.pk).update(
                        source=join_plural(sources),
                        target=join_plural(targets),
                        state=STATE_TRANSLATED,
                    )
                    self.assertEqual(
                        machine._get_project_previous_examples(  # ruff: ignore[private-member-access]
                            "en", [(unit.source, unit)]
                        ),
                        expected,
                    )

    def test_translate_uses_project_previous_messages_for_target_language(self) -> None:
        self.change_unit(
            "Orangutan má %d banán.\n",
            source="Orangutan has %d banana.\n",
            language="cs",
        )

        unit = self.get_unit(language="cs")
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
            }
        )

        def request_callback(
            _prompt: str,
            _content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            previous_payload = json.loads(previous_content)
            previous_sources = [item["source"] for item in previous_payload["strings"]]
            previous_translations = json.loads(previous_response)
            self.assertEqual(previous_payload["source_language"], "en")
            self.assertEqual(previous_payload["target_language"], "cs")
            self.assertEqual(
                previous_sources[: len(LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES)],
                list(LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES),
            )
            self.assertEqual(
                previous_translations[: len(LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES)],
                list(LLM_NEUTRAL_PREVIOUS_EXAMPLE_SOURCES),
            )
            self.assertTrue(
                any(
                    source.startswith("Orangutan has") and "@@PH" in source
                    for source in previous_sources
                )
            )
            self.assertTrue(
                any(
                    translation.startswith("Orangutan má") and "@@PH" in translation
                    for translation in previous_translations
                )
            )
            return json.dumps(["Ahoj světe!\n"])

        with (
            patch.object(machine, "_get_curated_previous_examples", return_value=[]),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "en",
                "cs",
                [(unit.source, unit)],
            )

        self.assertEqual(translation[unit.source][0]["text"], "Ahoj světe!\n")

    def test_translate_uses_secondary_source_project_previous_messages(self) -> None:
        language = Language.objects.get(code="de")
        if not self.component.translation_set.filter(language=language).exists():
            self.component.add_new_language(language, None)

        self.change_unit("Hallo Welt\n", language="de")
        self.change_unit(
            "Danke, dass Weblate verwendet wird.",
            source="Thank you for using Weblate.",
            language="de",
        )
        self.change_unit(
            "Díky za použití Weblate.",
            source="Thank you for using Weblate.",
            language="cs",
        )
        self.component.inherit_secondary_language = True
        self.component.save(update_fields=["inherit_secondary_language"])
        self.project.secondary_language = language
        self.project.save(update_fields=["secondary_language"])

        unit = self.get_unit(language="cs")
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
            }
        )

        def request_callback(
            _prompt: str,
            _content: str,
            previous_content: str,
            previous_response: str,
        ) -> str:
            previous_payload = json.loads(previous_content)
            previous_sources = [item["source"] for item in previous_payload["strings"]]
            previous_translations = json.loads(previous_response)
            self.assertEqual(previous_payload["source_language"], "de")
            self.assertEqual(previous_payload["target_language"], "cs")
            self.assertIn("Danke, dass Weblate verwendet wird.", previous_sources)
            self.assertNotIn("Thank you for using Weblate.", previous_sources)
            self.assertIn("Díky za použití Weblate.", previous_translations)
            return json.dumps(["Ahoj světe\n"])

        with (
            patch.object(machine, "_get_curated_previous_examples", return_value=[]),
            patch.object(
                machine, "fetch_llm_translations", side_effect=request_callback
            ),
        ):
            translation = machine.download_multiple_translations(
                "de",
                "cs",
                [("Hallo Welt\n", unit)],
            )

        self.assertEqual(translation["Hallo Welt\n"][0]["text"], "Ahoj světe\n")

    def test_translate_sends_configured_secondary_language(self) -> None:
        language = Language.objects.get(code="de")
        if not self.component.translation_set.filter(language=language).exists():
            self.component.add_new_language(language, None)

        self.change_unit("Hallo Welt\n", language="de")
        self.component.inherit_secondary_language = True
        self.component.save(update_fields=["inherit_secondary_language"])
        self.project.secondary_language = language
        self.project.save(update_fields=["secondary_language"])

        unit = self.get_unit(language="cs")
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
            }
        )
        cleaned_source, _replacements = machine.cleanup_text(unit.source, unit)

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            item = json.loads(content)["strings"][0]
            self.assertEqual(item["secondary"]["language"], "de")
            self.assertEqual(item["secondary"]["text"], "Hallo Welt\n")
            return json.dumps(["Ahoj světe\n"])

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            translation = machine.download_multiple_translations(
                "en",
                "cs",
                [(cleaned_source, unit)],
            )

        self.assertEqual(translation[cleaned_source][0]["text"], "Ahoj světe\n")

    def assert_translation_cache_respects_access(self, protected: Component) -> None:
        public_unit = self.get_unit(language="cs")
        protected_translation = protected.translation_set.get(language_code="cs")
        secret = "Protected translation for automatic suggestions\n"
        Unit.objects.filter(
            translation=protected_translation, source=public_unit.source
        ).update(target=secret, state=STATE_TRANSLATED)
        protected_unit = self.get_unit(translation=protected_translation)
        machine = OpenAITranslation(
            {"key": "x", "model": "auto", "persona": "", "style": ""}
        )
        machine.delete_cache()
        requests: list[list[dict[str, Any]]] = []

        def request_callback(
            _prompt: str,
            content: str,
            _previous_content: str,
            _previous_response: str,
        ) -> str:
            strings = json.loads(content)["strings"]
            requests.append(strings)
            # Keep the existing translation like the prompt asks the model to
            return json.dumps(
                [item.get("translation", "Ahoj světe!\n") for item in strings]
            )

        with patch.object(
            machine, "fetch_llm_translations", side_effect=request_callback
        ):
            protected_result = machine.translate(protected_unit)
            public_result = machine.translate(public_unit)
            # Unchanged strings are still served from the cache
            machine.translate(protected_unit)
            machine.translate(public_unit)

            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[0][0]["translation"], secret)
            self.assertEqual(protected_result[0][0]["text"], secret)
            self.assertNotIn("translation", requests[1][0])
            self.assertEqual(public_result[0][0]["text"], "Ahoj světe!\n")

            # Changed translation is not answered from the previous one
            changed = "Changed translation for automatic suggestions\n"
            Unit.objects.filter(pk=protected_unit.pk).update(target=changed)
            changed_result = machine.translate(
                self.get_unit(translation=protected_translation)
            )

        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[2][0]["translation"], changed)
        self.assertEqual(changed_result[0][0]["text"], changed)

    def test_translation_cache_does_not_leak_private_project(self) -> None:
        private = Project.objects.create(
            name="Private suggestions",
            slug="private-suggestions",
            web="https://example.com/",
            access_control=Project.ACCESS_PRIVATE,
        )
        protected = self.create_po(project=private, name="Private source")
        self.assert_translation_cache_respects_access(protected)

    def test_translation_cache_does_not_leak_restricted_component(self) -> None:
        protected = self.create_po(name="Restricted source", restricted=True)
        self.assert_translation_cache_respects_access(protected)


class OpenAICustomTranslationTest(OpenAITranslationTest):
    EXPECTED_ORIGIN: ClassVar[str] = "gpt-5-nano · custom.example.com"
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "model": "auto",
        "persona": "",
        "style": "",
        "base_url": "https://custom.example.com/",
    }

    def mock_response(self, content: str = '["Ahoj světe"]') -> None:
        http_mock.register(
            "GET",
            "https://custom.example.com/models",
            json={
                "object": "list",
                "data": [
                    {
                        "id": self.TRACE_MODEL,
                        "object": "model",
                        "created": 1686935002,
                        "owned_by": "test",
                    }
                ],
            },
        )
        http_mock.register(
            "POST",
            "https://custom.example.com/chat/completions",
            json={
                "id": "chatcmpl-123",
                "object": "chat.completion",
                "created": 1677652288,
                "model": self.TRACE_MODEL,
                "system_fingerprint": "fp_44709d6fcb",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": content,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 12,
                    "total_tokens": 21,
                },
            },
        )

    def mock_custom_response(
        self, machine: OpenAITranslation, content: str = '["Ahoj světe"]'
    ) -> None:
        http_mock.register(
            "POST",
            machine.get_chat_completions_url(),
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": content,
                        }
                    }
                ]
            },
        )

    @http_mock.activate
    def test_custom_model_fetch_skips_discovery(self) -> None:
        machine = cast(
            "OpenAITranslation",
            self.MACHINE_CLS(
                {
                    **self.CONFIGURATION,
                    "model": "custom",
                    "custom_model": "custom-model",
                }
            ),
        )
        self.mock_custom_response(machine)

        self.assertEqual(
            machine.fetch_llm_translations("prompt", "content", "previous", "reply"),
            '["Ahoj světe"]',
        )
        self.assertEqual(len(http_mock.calls), 1)
        self.assertEqual(http_mock.calls[0].request.method, "POST")

    @http_mock.activate
    def test_custom_model_async_fetch_skips_discovery(self) -> None:
        machine = cast(
            "OpenAITranslation",
            self.MACHINE_CLS(
                {
                    **self.CONFIGURATION,
                    "model": "custom",
                    "custom_model": "custom-model",
                }
            ),
        )
        self.mock_custom_response(machine)

        self.assertEqual(
            async_to_sync(machine.afetch_llm_translations)(
                "prompt", "content", "previous", "reply"
            ),
            '["Ahoj světe"]',
        )
        self.assertEqual(len(http_mock.calls), 1)
        self.assertEqual(http_mock.calls[0].request.method, "POST")

    @http_mock.activate
    def test_clean_custom(self) -> None:
        self.mock_response()
        settings = self.CONFIGURATION.copy()
        machine = self.MACHINE_CLS
        form = machine.settings_form(machine, settings)
        self.assertTrue(form.is_valid())

        settings["model"] = "custom"
        form = machine.settings_form(machine, settings)
        self.assertFalse(form.is_valid())

        settings["custom_model"] = "custom"
        form = machine.settings_form(machine, settings)
        self.assertTrue(form.is_valid())

        settings["model"] = "auto"
        form = machine.settings_form(machine, settings)
        self.assertFalse(form.is_valid())

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    @http_mock.activate
    def test_runtime_url_validation(self, mocked_getaddrinfo) -> None:
        machine = self.MACHINE_CLS(self.CONFIGURATION.copy())
        machine.delete_cache()
        machine.settings["_project"] = Mock()

        with self.assertRaises(ValidationError):
            machine.get_model()

        mocked_getaddrinfo.assert_called_once()
        self.assertEqual(len(http_mock.calls), 0)

    @http_mock.activate
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_runtime_url_validation_uses_proxy_settings(
        self, mocked_getaddrinfo
    ) -> None:
        machine = self.MACHINE_CLS(self.CONFIGURATION.copy())
        machine.delete_cache()
        machine.settings["_project"] = Mock()
        http_mock.register(
            "GET",
            "https://custom.example.com/models",
            json={
                "object": "list",
                "data": [
                    {
                        "id": self.TRACE_MODEL,
                        "object": "model",
                        "created": 1686935002,
                        "owned_by": "test",
                    }
                ],
            },
        )

        with (
            patch.dict(
                os.environ,
                {
                    "HTTPS_PROXY": "http://127.0.0.1:8080",
                    "HTTP_PROXY": "",
                    "ALL_PROXY": "",
                    "NO_PROXY": "",
                },
            ),
        ):
            self.assertEqual(machine.get_model(), self.TRACE_MODEL)

        mocked_getaddrinfo.assert_not_called()
        self.assertEqual(len(http_mock.calls), 1)


class MistralTranslationTest(OpenAITranslationTest):
    MACHINE_CLS: type[BaseLLMTranslation] = MistralTranslation
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "model": "auto",
        "persona": "",
        "style": "",
    }
    TRACE_MODEL: ClassVar[str] = "ministral-3b-latest"
    EXPECTED_ORIGIN: ClassVar[str] = "ministral-3b-latest"

    @staticmethod
    def mock_models() -> None:
        http_mock.register(
            "GET",
            "https://api.mistral.ai/v1/models",
            json={
                "object": "list",
                "data": [
                    {
                        "id": "ministral-3b-latest",
                        "object": "model",
                        "created": 1686935002,
                        "owned_by": "mistral",
                    }
                ],
            },
        )

    def mock_response(self, content: str = '["Ahoj světe"]') -> None:
        self.mock_models()
        http_mock.register(
            "POST",
            "https://api.mistral.ai/v1/chat/completions",
            json={
                "id": "chatcmpl-123",
                "object": "chat.completion",
                "created": 1677652288,
                "model": "ministral-3b-latest",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": content,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 12,
                    "total_tokens": 21,
                },
            },
        )


class MistralCustomTranslationTest(OpenAICustomTranslationTest):
    MACHINE_CLS: type[BaseLLMTranslation] = MistralTranslation
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "model": "auto",
        "persona": "",
        "style": "",
        "base_url": "https://custom.example.com/",
    }
    TRACE_MODEL: ClassVar[str] = "ministral-3b-latest"
    EXPECTED_ORIGIN: ClassVar[str] = "ministral-3b-latest · custom.example.com"

    def mock_response(self, content: str = '["Ahoj světe"]') -> None:
        http_mock.register(
            "GET",
            "https://custom.example.com/models",
            json={
                "object": "list",
                "data": [
                    {
                        "id": "ministral-3b-latest",
                        "object": "model",
                        "created": 1686935002,
                        "owned_by": "mistral",
                    }
                ],
            },
        )
        http_mock.register(
            "POST",
            "https://custom.example.com/chat/completions",
            json={
                "id": "chatcmpl-123",
                "object": "chat.completion",
                "created": 1677652288,
                "model": "ministral-3b-latest",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": content,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 12,
                    "total_tokens": 21,
                },
            },
        )


class MistralOptionalPromptSettingsTranslationTest(MistralTranslationTest):
    """Configuration without the optional prompt settings, as stored by the API."""

    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "model": "auto",
    }


class AzureOpenAITranslationTest(OpenAITranslationTest):
    MACHINE_CLS: type[BaseLLMTranslation] = AzureOpenAITranslation
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "x",
        "deployment": "my-deployment",
        "persona": "",
        "style": "",
        "azure_endpoint": "https://my-instance.openai.azure.com",
    }
    TRACE_MODEL: ClassVar[str] = "my-deployment"
    EXPECTED_ORIGIN: ClassVar[str] = "my-deployment · my-instance.openai.azure.com"

    def mock_response(self, content: str = '["Ahoj světe"]') -> None:
        http_mock.register(
            "POST",
            "https://my-instance.openai.azure.com/openai/deployments/my-deployment/chat/completions?api-version=2024-06-01",
            json={
                "id": "chatcmpl-123",
                "object": "chat.completion",
                "created": 1677652288,
                "model": "my-deployment",
                "system_fingerprint": "fp_44709d6fcb",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": content,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 12,
                    "total_tokens": 21,
                },
            },
        )

    @http_mock.activate
    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        side_effect=OSError("Name or service not known"),
    )
    def test_runtime_url_validation_uses_proxy_settings(
        self, mocked_getaddrinfo
    ) -> None:
        machine = self.MACHINE_CLS(self.CONFIGURATION.copy())
        machine.settings["_project"] = Mock()
        self.mock_response()

        with (
            patch.dict(
                os.environ,
                {
                    "HTTPS_PROXY": "http://127.0.0.1:8080",
                    "HTTP_PROXY": "",
                    "ALL_PROXY": "",
                    "NO_PROXY": "",
                },
            ),
        ):
            self.assertEqual(
                machine.fetch_llm_translations("prompt", "content", "prev", "resp"),
                '["Ahoj světe"]',
            )

        mocked_getaddrinfo.assert_not_called()
        self.assertEqual(len(http_mock.calls), 1)


class OllamaTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS: type[BaseLLMTranslation] = OllamaTranslation
    EXPECTED_LEN = 1
    ENGLISH = "en"
    SUPPORTED = "eu"
    NOTSUPPORTED = None
    CONFIGURATION: ClassVar[SettingsDict] = {
        "base_url": "http://localhost:11434",
        "model": "itzune/latxa:8b",
        "persona": "You are a squirrel breeder",
        "style": "",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    @http_mock.activate
    def test_suggestion_origin(self) -> None:
        self.mock_response()
        machine = self.get_machine()
        translations = machine.download_multiple_translations(
            self.ENGLISH, self.SUPPORTED, [("Hello", None)]
        )
        self.assertEqual(
            translations["Hello"][0]["origin"], self.CONFIGURATION["model"]
        )

    def test_base_url_path_is_preserved(self) -> None:
        machine = self.MACHINE_CLS(
            {**self.CONFIGURATION, "base_url": "http://localhost:11434/ollama"}
        )
        self.assertEqual(
            machine.get_chat_url(), "http://localhost:11434/ollama/api/chat"
        )

    def test_custom_endpoint_origin_contains_only_hostname(self) -> None:
        machine = self.MACHINE_CLS(
            {
                **self.CONFIGURATION,
                "base_url": "https://user:secret@llm.example.com:8443/ollama?token=secret",
            }
        )
        machine._suggestion_model = self.CONFIGURATION["model"]  # ruff: ignore[private-member-access]
        self.assertEqual(
            machine.get_suggestion_origin(),
            f"{self.CONFIGURATION['model']} · llm.example.com",
        )

    def mock_error(self) -> None:
        http_mock.register(
            "POST",
            "http://localhost:11434/api/chat",
            status_code=404,
            json={"error": "the model failed to generate a response"},
        )

    def mock_response(self) -> None:
        http_mock.register(
            "POST",
            "http://localhost:11434/api/chat",
            status_code=200,
            json={
                "model": "itzune/latxa:8b",
                "created_at": "2025-11-29T21:25:08.441817763Z",
                "message": {
                    "role": "assistant",
                    "content": '["Sakatu SUTAN jarraitzeko"]',
                },
                "done": True,
                "done_reason": "stop",
                "total_duration": 3946971317,
                "load_duration": 3325185239,
                "prompt_eval_count": 73,
                "prompt_eval_duration": 107465065,
                "eval_count": 11,
                "eval_duration": 503286987,
            },
        )

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )


class OllamaRemoteModelTranslationTest(OllamaTranslationTest):
    CONFIGURATION: ClassVar[SettingsDict] = {
        "base_url": "http://localhost:11434",
        "model": "minimax-m2:cloud",
        "persona": "",
        "style": "",
    }

    def mock_response(self) -> None:
        http_mock.register(
            "POST",
            "http://localhost:11434/api/chat",
            status_code=200,
            json={
                "model": "minimax-m2:cloud",
                "remote_model": "minimax-m2",
                "remote_host": "https://ollama.com:443",
                "created_at": "2025-11-29T21:43:24.529609868Z",
                "message": {
                    "role": "assistant",
                    "content": '["Sakatu FIRE tekla jarraitzeko."]',
                },
                "done": True,
                "done_reason": "stop",
                "total_duration": 5740856828,
                "prompt_eval_count": 63,
                "eval_count": 481,
            },
        )


class OllamaOptionalPromptSettingsTranslationTest(OllamaTranslationTest):
    """Configuration without the optional prompt settings, as stored by the API."""

    CONFIGURATION: ClassVar[SettingsDict] = {
        "base_url": "http://localhost:11434",
        "model": "itzune/latxa:8b",
    }


class AnthropicTranslationTest(BaseMachineTranslationTest):
    MACHINE_CLS: type[BaseLLMTranslation] = AnthropicTranslation
    EXPECTED_LEN = 1
    ENGLISH = "en"
    SUPPORTED = "de"
    NOTSUPPORTED = None
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "test-api-key",
        "base_url": "https://api.anthropic.com",
        "model": "claude-haiku-4-5",
        "max_tokens": 4096,
        "persona": "",
        "style": "",
    }

    def mock_empty(self) -> NoReturn:
        self.skipTest("Not tested")

    @http_mock.activate
    def test_suggestion_origin(self) -> None:
        self.mock_response()
        machine = self.get_machine()
        translations = machine.download_multiple_translations(
            self.ENGLISH, self.SUPPORTED, [("Hello", None)]
        )
        self.assertEqual(
            translations["Hello"][0]["origin"],
            self.CONFIGURATION.get("custom_model", self.CONFIGURATION["model"]),
        )

    def mock_error(self) -> None:
        http_mock.register(
            "POST",
            "https://api.anthropic.com/v1/messages",
            status_code=400,
            json={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Invalid API key provided",
                },
            },
        )

    def mock_response(self, url: str = "https://api.anthropic.com/v1/messages") -> None:
        http_mock.register(
            "POST",
            url,
            status_code=200,
            json={
                "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": '["Hallo Welt"]',
                    }
                ],
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 25,
                    "output_tokens": 5,
                },
            },
        )

    def test_rate_limit_response_handling(self) -> None:
        machine = self.get_machine()
        cases = (
            (
                make_error_response(
                    "https://api.anthropic.com/v1/messages",
                    429,
                    json_data={"error": {"message": "Too many requests"}},
                ),
                "Too many requests",
            ),
            (
                make_error_response(
                    "https://api.anthropic.com/v1/messages",
                    429,
                    text="Slow down",
                ),
                "Slow down",
            ),
            (
                make_error_response(
                    "https://api.anthropic.com/v1/messages",
                    429,
                ),
                "Rate limit exceeded",
            ),
        )

        for response, message in cases:
            with (
                self.subTest(message=message),
                self.assertRaises(MachineryRateLimitError) as raised,
            ):
                machine.check_failure(response)
            self.assertEqual(str(raised.exception), message)

    @http_mock.activate
    def test_async_translate(self) -> None:
        self.mock_response()
        self.assert_async_translate(
            self.SUPPORTED, self.SOURCE_TRANSLATED, self.EXPECTED_LEN
        )

    @http_mock.activate
    def test_empty_base_url_uses_default(self) -> None:
        http_mock.register(
            "POST",
            "https://api.anthropic.com/v1/messages",
            status_code=200,
            json={
                "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": '["Hallo Welt"]',
                    }
                ],
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 25,
                    "output_tokens": 5,
                },
            },
        )

        machine = self.MACHINE_CLS({**self.CONFIGURATION, "base_url": ""})
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_BLANK,
            self.EXPECTED_LEN,
            machine=machine,
        )

    @http_mock.activate
    def test_base_url_path_is_preserved(self) -> None:
        self.mock_response("https://gateway.example/api/v1/messages")
        machine = self.MACHINE_CLS(
            {**self.CONFIGURATION, "base_url": "https://gateway.example/api"}
        )
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_BLANK,
            self.EXPECTED_LEN,
            machine=machine,
        )

    @http_mock.activate
    def test_base_url_with_version(self) -> None:
        self.mock_response("https://gateway.example/api/v1/messages")
        machine = self.MACHINE_CLS(
            {**self.CONFIGURATION, "base_url": "https://gateway.example/api/v1"}
        )
        self.assert_translate(
            self.SUPPORTED,
            self.SOURCE_BLANK,
            self.EXPECTED_LEN,
            machine=machine,
        )

    @http_mock.activate
    def test_error_non_json(self) -> None:
        http_mock.register(
            "POST",
            "https://api.anthropic.com/v1/messages",
            status_code=200,
            json={
                "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "Hallo Welt",
                    }
                ],
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 25,
                    "output_tokens": 5,
                },
            },
        )
        with self.assertRaises(MachineTranslationError):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)

    @http_mock.activate
    def test_error_wrong_type(self) -> None:
        http_mock.register(
            "POST",
            "https://api.anthropic.com/v1/messages",
            status_code=200,
            json={
                "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": '{"translation": "Hallo Welt"}',
                    }
                ],
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 25,
                    "output_tokens": 5,
                },
            },
        )
        with self.assertRaises(MachineTranslationError):
            self.assert_translate(self.SUPPORTED, self.SOURCE_BLANK, 0)

    @http_mock.activate
    def test_response_skips_thinking_blocks(self) -> None:
        http_mock.register(
            "POST",
            "https://api.anthropic.com/v1/messages",
            status_code=200,
            json={
                "content": [
                    {"type": "thinking", "thinking": ""},
                    {"type": "text", "text": '["Hallo Welt"]'},
                ],
                "model": "claude-fable-5",
                "stop_reason": "end_turn",
            },
        )
        machine = self.MACHINE_CLS({**self.CONFIGURATION, "model": "claude-fable-5"})

        self.assertEqual(
            machine.fetch_llm_translations("prompt", "content", "previous", "reply"),
            '["Hallo Welt"]',
        )

    def test_batch_system_prompt_is_cached(self) -> None:
        machine = self.get_machine()

        payload = machine.get_chat_payload(
            "claude-haiku-4-5", "system prompt", "source", "", ""
        )

        self.assertEqual(
            payload["system"],
            [
                {
                    "type": "text",
                    "text": "system prompt",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        )

    @http_mock.activate
    def test_single_lookup_skips_prompt_cache(self) -> None:
        self.mock_response()
        machine = self.get_machine()

        self.assert_translate(
            self.SUPPORTED, self.SOURCE_BLANK, self.EXPECTED_LEN, machine=machine
        )

        payload = load_request_json(http_mock.calls[-1].request)
        self.assertIsInstance(payload["system"], str)
        self.assertTrue(machine.prompt_cache)


class AnthropicCustomModelTranslationTest(AnthropicTranslationTest):
    CONFIGURATION: ClassVar[SettingsDict] = {
        "key": "test-api-key",
        "base_url": "https://api.anthropic.com",
        "model": "custom",
        "custom_model": "claude-3-opus-20240229",
        "max_tokens": 4096,
        "persona": "",
        "style": "",
    }

    @http_mock.activate
    def test_clean_custom(self) -> None:
        self.mock_response()
        settings = self.CONFIGURATION.copy()
        machine = self.MACHINE_CLS
        form = machine.settings_form(machine, settings)
        self.assertTrue(form.is_valid())

        settings["model"] = "custom"
        settings["custom_model"] = ""
        form = machine.settings_form(machine, settings)
        self.assertFalse(form.is_valid())

        settings["custom_model"] = "custom-model"
        form = machine.settings_form(machine, settings)
        self.assertTrue(form.is_valid())

        settings["model"] = "claude-haiku-4-5"
        form = machine.settings_form(machine, settings)
        self.assertFalse(form.is_valid())


class WeblateTranslationTest(FixtureComponentTestCase):
    def test_candidate_pages_keep_short_source_ranking(self) -> None:
        unit = self.get_unit(language="cs")
        candidates = Unit.objects.bulk_create(
            [
                Unit(
                    translation=unit.translation,
                    source_unit_id=unit.source_unit_id,
                    source=source,
                    target=source,
                    state=STATE_TRANSLATED,
                    id_hash=index,
                    position=index,
                )
                for index, source in enumerate(["map", "apple", "app", "ap", "AP"])
            ]
        )
        machine = WeblateTranslation({})
        machine.candidate_limit = 2
        matches = list(
            machine.get_matching_units(
                Unit.objects.filter(pk__in=[unit.pk for unit in candidates]), "ap", 75
            )
        )
        self.assertEqual(
            [unit.pk for unit in matches],
            [candidates[index].pk for index in (3, 4, 2, 1, 0)],
        )

    def test_candidate_pages_continue_after_rejected_long_sources(self) -> None:
        unit = self.get_unit(language="cs")
        text = (
            "<p>"
            + "".join(
                f"Template message {index} for the customer. " for index in range(60)
            )[:1739]
            + "</p>"
        )
        candidates = Unit.objects.bulk_create(
            [
                Unit(
                    translation=unit.translation,
                    source_unit_id=unit.source_unit_id,
                    source=source,
                    target=f"Translation {index}",
                    flags=flags,
                    state=STATE_TRANSLATED,
                    id_hash=index,
                    position=index,
                )
                for index, (source, flags) in enumerate(
                    [
                        (text.upper(), ""),
                        (text, "forbidden"),
                        (text, ""),
                        (text.replace("customer", "customers", 1), ""),
                        (text.replace("customer", "customers", 1), ""),
                    ]
                )
            ]
        )
        machine = WeblateTranslation({})
        machine.candidate_limit = 2
        with CaptureQueriesContext(connection) as queries:
            results = list(
                machine.download_translations(
                    unit.translation.component.source_language,
                    unit.translation.language,
                    text,
                    unit=None,
                    user=self.user,
                    threshold=75,
                )
            )
        self.assertEqual(
            [result["text"] for result in results],
            [candidates[index].target for index in (2, 3)],
        )
        candidate_queries = [
            query["sql"] for query in queries if "UNION ALL" in query["sql"]
        ]
        self.assertEqual(len(candidate_queries), 2)
        for sql in candidate_queries:
            self.assertIn("LIMIT 2", sql)
            self.assertNotIn("OFFSET", sql)
            self.assertNotIn("WORD_SIMILARITY", sql)
            self.assertNotIn("%>", sql)
        # Continue through a nonintegral similarity rank shared across pages.
        matches = list(
            machine.get_matching_units(
                Unit.objects.filter(pk__in=[unit.pk for unit in candidates]), text, 75
            )
        )
        self.assertEqual(
            [unit.pk for unit in matches], [unit.pk for unit in candidates]
        )

    def test_regular_source_query_keeps_indexed_lookup(self) -> None:
        unit = self.get_unit(language="cs")
        machine = WeblateTranslation({})
        base, _translations = machine.get_search_querysets(
            self.user,
            unit.translation.component.source_language,
            unit.translation.language,
        )
        sql = str(base.query).upper()
        self.assertNotIn("COALESCE", sql)
        self.assertNotIn('LEFT OUTER JOIN "TRANS_UNIT"', sql)
        self.assertIn('"TRANSLATION_PARENT_ID" IS NULL', sql)
        self.assertEqual(
            set(base.values_list("pk", flat=True)),
            set(
                Unit.objects.filter(
                    translation=unit.translation, state__gte=STATE_TRANSLATED
                ).values_list("pk", flat=True)
            ),
        )

    def test_multivalue_candidates(self) -> None:
        unit = self.get_unit(language="cs")
        type(unit.translation.component).objects.filter(
            pk=unit.translation.component_id
        ).update(file_format="csv-multi")
        Unit.objects.filter(pk=unit.pk).update(
            source=join_plural(["application with a very long full name", "app"]),
            target=join_plural(["aplikace", "program"]),
            state=STATE_TRANSLATED,
        )
        machine = WeblateTranslation({})
        for threshold in (100, 75):
            with self.subTest(threshold=threshold):
                results = list(
                    machine.download_translations(
                        unit.translation.component.source_language,
                        unit.translation.language,
                        "app",
                        unit=None,
                        user=self.user,
                        threshold=threshold,
                    )
                )
                self.assertEqual(
                    {(result["source"], result["text"]) for result in results},
                    {("app", "aplikace"), ("app", "program")},
                )

    def test_long_multivalue_candidates(self) -> None:
        unit = self.get_unit(language="cs")
        type(unit.translation.component).objects.filter(
            pk=unit.translation.component_id
        ).update(file_format="csv-multi")
        machine = WeblateTranslation({})
        for sources in (
            ["application", "a much longer alternative"],
            ["a much longer alternative", "application"],
        ):
            Unit.objects.filter(pk=unit.pk).update(
                source=join_plural(sources),
                target=join_plural(["aplikace", "program"]),
                state=STATE_TRANSLATED,
            )
            for text in ("application", "applications"):
                with self.subTest(sources=sources, text=text):
                    results = list(
                        machine.download_translations(
                            unit.translation.component.source_language,
                            unit.translation.language,
                            text,
                            unit=None,
                            user=self.user,
                            threshold=75,
                        )
                    )
                    self.assertEqual(
                        {(result["source"], result["text"]) for result in results},
                        {("application", "aplikace"), ("application", "program")},
                    )

    def test_multivalue_candidate_ranking_uses_matching_alias(self) -> None:
        unit = self.get_unit(language="cs")
        type(unit.translation.component).objects.filter(
            pk=unit.translation.component_id
        ).update(file_format="csv-multi")
        Unit.objects.filter(pk=unit.pk).update(
            source=join_plural(["application", "a much longer alternative"]),
            target=join_plural(["aplikace", "program"]),
            state=STATE_TRANSLATED,
        )
        machine = WeblateTranslation({})
        competitors = Unit.objects.bulk_create(
            [
                Unit(
                    translation=unit.translation,
                    source_unit_id=unit.source_unit_id,
                    source="application",
                    target=f"translation {index}",
                    state=STATE_TRANSLATED,
                    id_hash=index,
                    position=index,
                )
                for index in range(machine.candidate_limit)
            ]
        )
        for text in ("application", "app"):
            with self.subTest(text=text):
                Unit.objects.filter(
                    pk__in=[competitor.pk for competitor in competitors]
                ).update(source=text)
                Unit.objects.filter(pk=unit.pk).update(
                    source=join_plural(["a much longer alternative", text])
                )
                results = list(
                    machine.download_translations(
                        unit.translation.component.source_language,
                        unit.translation.language,
                        text,
                        unit=None,
                        user=self.user,
                        threshold=75,
                    )
                )
                self.assertEqual(len(results), machine.candidate_limit)
                self.assertEqual(
                    [result["text"] for result in results[:2]], ["aplikace", "program"]
                )

    def test_empty(self) -> None:
        machine = WeblateTranslation({})
        results = machine.translate(self.get_unit(), self.user)
        self.assertEqual(results, [[]])

    def test_exists(self) -> None:
        unit = Unit.objects.filter(translation__language_code="cs")[0]
        # Create fake fulltext entry
        other = unit.translation.unit_set.exclude(pk=unit.pk)[0]
        other.source = unit.source
        other.target = "Preklad"
        other.state = STATE_TRANSLATED
        other.save()
        # Perform lookup
        machine = WeblateTranslation({})
        results = machine.translate(unit, self.user)
        self.assertNotEqual(results, [])

    @patch("weblate.machinery.weblatetm.adjust_similarity_threshold")
    def test_matches_still_probe_fuzzy_lookup(self, adjust_threshold: Mock) -> None:
        unit = Unit.objects.get(translation__language_code="cs", position=1)
        other = unit.translation.unit_set.exclude(pk=unit.pk).order_by("pk")[0]
        other.source = unit.source
        other.target = "Preklad"
        other.state = STATE_TRANSLATED
        other.save()

        machine = WeblateTranslation({})
        machine.translate(unit, self.user)

        adjust_threshold.assert_called_once_with(0.98)


class CyrTranslitTranslationTest(ViewTestCase, BaseMachineTranslationTest):
    ENGLISH = "sr@latin"
    MACHINE_CLS = CyrTranslitTranslation
    SUPPORTED = "sr@cyrillic"
    NOTSUPPORTED = "cs"

    def test_english_map(self) -> None:
        self.skipTest("Not tested")

    def create_component(self):
        return self.create_po_new_base()

    def test_batch(self, machine=None) -> None:
        # Class does not work on mocked units
        self.skipTest("Not tested")

    def test_translate_empty(self) -> None:
        # Class does not work on mocked units
        self.skipTest("Not tested")

    def test_translate(self, **kwargs) -> None:
        # Class does not work on mocked units
        self.skipTest("Not tested")

    def test_notsupported(self) -> None:
        machine = self.get_machine()

        # check empty result when source or translation language isn't supported
        unit = self.get_unit("Hello, world!\n")
        results = machine.translate(unit, self.user)
        self.assertEqual(results, [])

    def test_notsource(self) -> None:
        machine = self.get_machine()

        # check empty result when source and translation aren't from same language
        self.component.add_new_language(Language.objects.get(code="cnr_Cyrl"), None)
        unit = self.get_unit("Hello, world!\n", language="cnr_Cyrl")
        results = machine.translate(unit, self.user)
        self.assertEqual(results, [])

    def test_fallback_language(self) -> None:
        machine = self.get_machine()

        # Add translations and prepare units
        self.component.add_new_language(Language.objects.get(code="sr_Latn"), None)
        self.component.add_new_language(Language.objects.get(code="sr_Cyrl"), None)
        self.edit_unit("Hello, world!\n", "Moj hoverkraft je pun jegulja", "sr_Latn")
        latn_unit = self.get_unit("Hello, world!\n", language="sr_Latn")
        self.assertNotEqual(latn_unit.target, "")
        cyrl_unit = self.get_unit("Hello, world!\n", language="sr_Cyrl")
        self.assertEqual(cyrl_unit.target, "")

        # check latin to cyrillic
        results = machine.translate(cyrl_unit, self.user)
        self.assertEqual(
            results,
            [
                [
                    {
                        "text": "Мој ховеркрафт је пун јегуља\n",
                        "quality": 100,
                        "service": "CyrTranslit",
                        "source": "Moj hoverkraft je pun jegulja\n",
                        "original_source": "Moj hoverkraft je pun jegulja\n",
                    }
                ]
            ],
        )

        # Test not matching translation
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(
            results,
            [],
        )

        # check cyrillic to latin
        self.edit_unit("Hello, world!\n", "Мој ховеркрафт је пун јегуља\n", "sr_Cyrl")
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results[0][0]["text"], "Moj hoverkraft je pun jegulja\n")

        # Force using source language only
        machine = CyrTranslitTranslation(
            {"source_language": SourceLanguageChoices.SOURCE}
        )
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results, [])

        # Secondary language source
        machine = CyrTranslitTranslation(
            {"source_language": SourceLanguageChoices.SECONDARY}
        )

        # None secondary language falls back to auto
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results[0][0]["text"], "Moj hoverkraft je pun jegulja\n")

        cyrillic_lang = Language.objects.get(code="sr_Cyrl")
        latin_lang = Language.objects.get(code="sr_Latn")
        self.component.inherit_secondary_language = True
        self.component.save(update_fields=["inherit_secondary_language"])

        # Not matching source language
        self.project.secondary_language = latin_lang
        self.project.save(update_fields=["secondary_language"])
        latn_unit = self.get_unit("Hello, world!\n", language="sr_Latn")
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results, [])

        # Matching source language
        self.project.secondary_language = cyrillic_lang
        self.project.save(update_fields=["secondary_language"])
        latn_unit = self.get_unit("Hello, world!\n", language="sr_Latn")
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results[0][0]["text"], "Moj hoverkraft je pun jegulja\n")

        # Component secondary overrides project
        self.component.secondary_language = latin_lang
        self.component.save(update_fields=["secondary_language"])
        latn_unit = self.get_unit("Hello, world!\n", language="sr_Latn")
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results, [])

        self.component.secondary_language = cyrillic_lang
        self.component.save(update_fields=["secondary_language"])
        latn_unit = self.get_unit("Hello, world!\n", language="sr_Latn")
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results[0][0]["text"], "Moj hoverkraft je pun jegulja\n")

        # Category secondary overrides project for inherited components
        category = Category.objects.create(
            name="Cyrillic category",
            slug="cyrillic-category",
            project=self.project,
            secondary_language=cyrillic_lang,
            inherit_secondary_language=False,
        )
        self.project.secondary_language = latin_lang
        self.project.save(update_fields=["secondary_language"])
        Component.objects.filter(pk=self.component.pk).update(
            category=category,
            secondary_language=None,
            inherit_secondary_language=True,
        )
        self.component.refresh_from_db()
        latn_unit = self.get_unit("Hello, world!\n", language="sr_Latn")
        results = machine.translate(latn_unit, self.user)
        self.assertEqual(results[0][0]["text"], "Moj hoverkraft je pun jegulja\n")

    def test_multiple_languages(self) -> None:
        machine = self.get_machine()

        # Add translations and prepare units
        self.component.add_new_language(Language.objects.get(code="sr_Cyrl"), None)
        self.component.add_new_language(Language.objects.get(code="sr@ijekavian"), None)
        self.component.add_new_language(
            Language.objects.get(code="sr@ijekavian_Latn"), None
        )
        self.edit_unit(
            "Hello, world!\n", "Мој ховеркрафт је пун јегуља\n", "sr@ijekavian"
        )
        self.edit_unit("Hello, world!\n", "Мој ховеркрафт је пун\n", "sr_Cyrl")

        unit = self.get_unit("Hello, world!\n", language="sr@ijekavian_Latn")
        results = machine.translate(unit, self.user)
        self.assertEqual(
            results,
            [
                [
                    {
                        "text": "Moj hoverkraft je pun jegulja\n",
                        "quality": 100,
                        "service": "CyrTranslit",
                        "source": "Мој ховеркрафт је пун јегуља\n",
                        "original_source": "Мој ховеркрафт је пун јегуља\n",
                    }
                ]
            ],
        )

    def test_placeholders(self) -> None:
        machine = self.get_machine()

        # Add translations and prepare units
        self.component.add_new_language(Language.objects.get(code="sr_Latn"), None)
        self.component.add_new_language(Language.objects.get(code="sr_Cyrl"), None)
        self.edit_unit(
            "Orangutan has %d banana.\n", "Орангутан има %d банану.\n", "sr_Cyrl"
        )

        unit = self.get_unit("Orangutan has %d banana.\n", language="sr_Latn")

        # check cyrillic to latin
        results = machine.translate(unit, self.user)
        self.assertEqual(
            [
                [
                    {
                        "original_source": "Орангутан има %d банану.\n",
                        "quality": 100,
                        "service": "CyrTranslit",
                        "source": "Орангутан има %d банану.\n",
                        "text": "Orangutan ima %d bananu.\n",
                    }
                ],
                [],
                [],
            ],
            results,
        )


class ViewsTest(FixtureTestCase):
    """Testing of AJAX/JS views."""

    THIRD_PARTY_WARNING = (
        "This service can send source strings, translations, and related context "
        "to a third-party provider."
    )

    def test_translate_rate_limit(self) -> None:
        from weblate.utils.ratelimit import reset_rate_limit  # ruff: ignore[import-outside-top-level]

        # Restore overrides in the same cleanup order as ensure_dummy_mt().
        self.enterContext(override_settings(RATELIMIT_MACHINERY_ATTEMPTS=1))
        reset_rate_limit("machinery", user=self.user)
        self.addCleanup(reset_rate_limit, "machinery", user=self.user)
        self.ensure_dummy_mt()
        unit = self.get_unit()
        url = reverse("js-translate", kwargs={"unit_id": unit.pk, "service": "dummy"})
        self.assertEqual(self.client.post(url).status_code, 200)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 429)
        data = response.json()
        self.assertEqual(data["service"], DummyTranslation.name)
        self.assertEqual(data["responseStatus"], 429)
        self.assertEqual(data["responseDetails"], "Too many translation requests.")

    def test_translate_concurrency_is_per_installation(self) -> None:
        from weblate.machinery.admission import machinery_slot  # ruff: ignore[import-outside-top-level]

        self.ensure_dummy_mt()
        installation = MachineryInstallation.objects.get(engine="dummy")
        self.enterContext(
            patch.object(DummyTranslation, "settings_form", BaseMachineryForm)
        )
        other = MachineryInstallation.objects.create(engine="dummy", slug="other")
        unit = self.get_unit()
        self.async_client.force_login(self.user)

        async def request() -> None:
            async with (
                machinery_slot(self.user.pk, installation.pk) as first,
                machinery_slot(self.user.pk, installation.pk) as second,
            ):
                self.assertTrue(first)
                self.assertTrue(second)
                response = await self.async_client.post(
                    reverse(
                        "js-translate",
                        kwargs={"unit_id": unit.pk, "service": installation.selector},
                    )
                )
                self.assertEqual(response.status_code, 429)
                data = response.json()
                self.assertEqual(data["service"], DummyTranslation.name)
                self.assertEqual(data["responseStatus"], 429)
                self.assertEqual(
                    data["responseDetails"],
                    "Too many concurrent translation requests for this service.",
                )
                response = await self.async_client.post(
                    reverse(
                        "js-translate",
                        kwargs={"unit_id": unit.pk, "service": other.selector},
                    )
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()["responseStatus"], 200, response.json()
                )

        async_to_sync(request)()

    def ensure_dummy_mt(self):
        """Ensure we have dummy mt installed."""
        machinery_override = override_settings(
            WEBLATE_MACHINERY=(
                *django_settings.WEBLATE_MACHINERY,
                "weblate.machinery.dummy.DummyTranslation",
            )
        )
        machinery_override.enable()
        self.addCleanup(machinery_override.disable)
        service = DummyTranslation
        MachineryInstallation.objects.create(engine=service.get_identifier())
        return service

    def test_translate(self) -> None:
        self.ensure_dummy_mt()
        unit = self.get_unit()
        response = self.client.post(
            reverse("js-translate", kwargs={"unit_id": unit.id, "service": "dummy"})
        )
        self.assertContains(response, "Ahoj")
        data = response.json()
        self.assertEqual(
            data["translations"],
            [
                {
                    "quality": 100,
                    "plural_form": 0,
                    "service": "Dummy",
                    "installation_slug": "",
                    "text": "Nazdar světe!",
                    "original_source": "Hello, world!\n",
                    "source": "Hello, world!\n",
                    "diff": "<ins>Nazdar světe!</ins>",
                    "source_diff": 'Hello, world!<span class="hlspace"><span class="space-nl">\n</span></span><br>',
                    "html": "Nazdar světe!",
                },
                {
                    "quality": 100,
                    "plural_form": 0,
                    "service": "Dummy",
                    "installation_slug": "",
                    "text": "Ahoj světe!",
                    "source": "Hello, world!\n",
                    "original_source": "Hello, world!\n",
                    "diff": "<ins>Ahoj světe!</ins>",
                    "source_diff": 'Hello, world!<span class="hlspace"><span class="space-nl">\n</span></span><br>',
                    "html": "Ahoj světe!",
                },
            ],
        )

        # Invalid service
        response = self.client.post(
            reverse("js-translate", kwargs={"unit_id": unit.id, "service": "invalid"})
        )
        self.assertEqual(response.status_code, 404)

    def test_translate_asgi(self) -> None:
        self.ensure_dummy_mt()
        unit = self.get_unit()
        self.async_client.force_login(self.user)
        response = async_to_sync(self.async_client.post)(
            reverse("js-translate", kwargs={"unit_id": unit.id, "service": "dummy"})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["responseStatus"], 200)

    def assert_weblate_suggestions_respect_access(self, protected: Component) -> None:
        public_unit = self.get_unit()
        protected_unit = protected.translation_set.get(language_code="cs").unit_set.get(
            source=public_unit.source
        )
        secret = "Protected translation for automatic suggestions"
        Unit.objects.filter(pk=protected_unit.pk).update(
            target=secret, state=STATE_TRANSLATED
        )
        access_group = Group.objects.create(name="Protected suggestion access")
        access_group.roles.add(Role.objects.get(name="Translate"))
        access_group.components.add(protected)
        self.user.groups.add(access_group)
        self.anotheruser.groups.add(Group.objects.get(name="Users"))
        self.user.clear_permissions_cache()
        self.anotheruser.clear_permissions_cache()
        self.assertTrue(self.user.can_access_component(protected))
        self.assertTrue(self.anotheruser.can_access_component(self.component))
        self.assertFalse(self.anotheruser.can_access_component(protected))
        machine = WeblateTranslation({})
        base, _translations = machine.get_search_querysets(
            self.user, self.component.source_language, public_unit.translation.language
        )
        self.assertIn(protected_unit.pk, base.values_list("pk", flat=True))

        async def download_in_test_transaction(
            service, source_language, target_language, text, unit, user, threshold
        ):
            return await sync_to_async(
                lambda: list(
                    service.download_translations(
                        source_language, target_language, text, unit, user, threshold
                    )
                )
            )()

        installation, _ = MachineryInstallation.objects.get_or_create(engine="weblate")
        url = reverse(
            "js-translate",
            kwargs={"unit_id": public_unit.pk, "service": installation.selector},
        )
        with patch.object(
            WeblateTranslation, "adownload_translations", download_in_test_transaction
        ):
            self.client.force_login(self.user)
            member_response = self.client.post(url)
            self.client.force_login(self.anotheruser)
            outsider_response = self.client.post(url)

        self.assertEqual(member_response.status_code, 200)
        self.assertEqual(member_response.json()["responseStatus"], 200)
        member_results = member_response.json()["translations"]
        self.assertTrue(
            any(
                item["text"] == secret
                and item["origin"] == str(protected)
                and item["origin_url"] == protected_unit.get_absolute_url()
                for item in member_results
            ),
            member_results,
        )

        self.assertEqual(outsider_response.status_code, 200)
        self.assertEqual(outsider_response.json()["responseStatus"], 200)
        outsider_results = outsider_response.json()["translations"]
        outsider_data = json.dumps(outsider_results)
        self.assertNotIn(secret, outsider_data)
        self.assertNotIn(str(protected), outsider_data)
        self.assertNotIn(protected_unit.get_absolute_url(), outsider_data)

    def test_weblate_suggestions_do_not_leak_private_project(self) -> None:
        private = Project.objects.create(
            name="Private suggestions",
            slug="private-suggestions",
            web="https://example.com/",
            access_control=Project.ACCESS_PRIVATE,
        )
        protected = self.create_po(project=private, name="Private source")
        self.assert_weblate_suggestions_respect_access(protected)

    def test_weblate_suggestions_do_not_leak_restricted_component(self) -> None:
        protected = self.create_po(name="Restricted source", restricted=True)
        self.assert_weblate_suggestions_respect_access(protected)

    def test_translate_asgi_reports_original_exception(self) -> None:
        self.ensure_dummy_mt()
        unit = self.get_unit()
        project = unit.translation.component.project
        error = ValueError("Provider failed with key=SECRET")
        self.async_client.force_login(self.user)

        with (
            patch.object(
                DummyTranslation,
                "atranslate",
                new=AsyncMock(side_effect=error),
            ),
            patch("weblate.machinery.views.report_error") as report_error,
        ):
            response = async_to_sync(self.async_client.post)(
                reverse(
                    "js-translate",
                    kwargs={"unit_id": unit.id, "service": "dummy"},
                )
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["responseStatus"], 500)
        self.assertEqual(
            response.json()["responseDetails"], "Service is currently not available."
        )
        self.assertNotIn("SECRET", response.content.decode())
        report_error.assert_called_once_with(
            "Machinery failed",
            project=project,
            exception=error,
        )

    def test_translate_hides_error_request_url(self) -> None:
        self.ensure_dummy_mt()
        unit = self.get_unit()
        error = MachineTranslationError(
            "HTTPStatusError: 429 Too Many Requests for url "
            "'https://admin:pass'word@example.com/translate?key=SECRET'"
        )

        with (
            patch.object(
                DummyTranslation, "atranslate", new=AsyncMock(side_effect=error)
            ),
            patch.object(unit.translation.__class__, "log_info") as log_info,
        ):
            response = self.client.post(
                reverse("js-translate", kwargs={"unit_id": unit.id, "service": "dummy"})
            )

        data = response.json()
        self.assertEqual(data["responseStatus"], 500)
        self.assertIn("429 Too Many Requests", data["responseDetails"])
        self.assertNotIn("SECRET", data["responseDetails"])
        self.assertNotIn("key=", data["responseDetails"])
        self.assertNotIn("word@example.com", data["responseDetails"])
        log_info.assert_called_once()
        self.assertNotIn("SECRET", str(log_info.call_args))
        self.assertNotIn("word@example.com", str(log_info.call_args))

    def test_memory_hides_error_request_url(self) -> None:
        unit = self.get_unit()
        MachineryInstallation.objects.get_or_create(
            engine=WeblateMemory.get_identifier(),
            project=None,
            workspace=None,
        )
        error = MachineTranslationError(
            "HTTPStatusError: 429 Too Many Requests for url "
            "'https://example.com/search'path?key=SECRET'"
        )

        with (
            patch.object(WeblateMemory, "search", side_effect=error),
            patch.object(unit.translation.__class__, "log_info") as log_info,
        ):
            response = self.client.post(
                reverse("js-memory", kwargs={"unit_id": unit.id}), {"q": "Hello"}
            )

        data = response.json()
        self.assertEqual(data["responseStatus"], 500)
        self.assertIn("429 Too Many Requests", data["responseDetails"])
        self.assertNotIn("SECRET", data["responseDetails"])
        self.assertNotIn("key=", data["responseDetails"])
        self.assertNotIn("path?key", data["responseDetails"])
        log_info.assert_called_once()
        self.assertNotIn("SECRET", str(log_info.call_args))
        self.assertNotIn("path?key", str(log_info.call_args))

    def test_translate_escapes_html(self) -> None:
        self.ensure_dummy_mt()
        unit = self.get_unit()
        unit.target = ""
        unit.save(update_fields=["target"])

        payload = '<script>alert(1)</script>"x="y'
        source_payload = "<img/src=x/onerror=1>"

        with patch.object(
            DummyTranslation,
            "atranslate",
            new=AsyncMock(
                return_value=[
                    [
                        {
                            "quality": 100,
                            "plural_form": 0,
                            "service": "Dummy",
                            "text": payload,
                            "source": source_payload,
                            "original_source": "",
                        }
                    ]
                ]
            ),
        ):
            response = self.client.post(
                reverse("js-translate", kwargs={"unit_id": unit.id, "service": "dummy"})
            )

        self.assertEqual(response.status_code, 200)
        translation = response.json()["translations"][0]
        self.assertEqual(
            translation["html"],
            "&lt;script&gt;alert(1)&lt;/script&gt;&quot;x=&quot;y",
        )
        self.assertEqual(
            translation["diff"],
            "<ins>&lt;script&gt;alert(1)&lt;/script&gt;&quot;x=&quot;y</ins>",
        )
        self.assertEqual(
            translation["source_diff"],
            "<ins>&lt;img/src=x/onerror=1&gt;</ins>",
        )
        self.assertNotIn("<script>", translation["html"])
        self.assertNotIn("<img", translation["source_diff"])

    def test_memory(self) -> None:
        unit = self.get_unit()
        installation, _ = MachineryInstallation.objects.get_or_create(
            engine=WeblateMemory.get_identifier(),
            project=None,
            workspace=None,
        )
        url = reverse("js-memory", kwargs={"unit_id": unit.id})
        # Missing param
        response = self.client.post(url)
        self.assertEqual(response.status_code, 400)
        with patch.object(WeblateMemory, "search", return_value=[]) as search:
            response = self.client.post(
                url, {"q": "a" * (MEMORY_SEARCH_MAX_LENGTH + 1)}
            )
        self.assertEqual(response.status_code, 400)
        search.assert_not_called()
        response = self.client.post(url, {"q": "a" * MEMORY_SEARCH_MAX_LENGTH})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["responseStatus"], 200)
        # Valid query
        response = self.client.post(url, {"q": "a"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["responseStatus"], 200)
        self.assertEqual(data["service"], "Weblate Translation Memory")
        self.assertTrue(
            all(
                item["installation_id"] == installation.pk
                for item in data["translations"]
            )
        )

        MachineryExclusion.objects.create(
            project=self.project, installation=installation
        )
        local = MachineryInstallation.objects.create(
            engine=WeblateMemory.get_identifier(), project=self.project
        )
        response = self.client.post(url, {"q": "a"})
        self.assertEqual(response.json()["responseStatus"], 200)
        self.assertEqual(response.json()["service"], "Weblate Translation Memory")
        self.assertTrue(
            all(
                item["installation_id"] == local.pk
                for item in response.json()["translations"]
            )
        )

    def test_memory_rate_limit(self) -> None:
        from weblate.utils.ratelimit import reset_rate_limit  # ruff: ignore[import-outside-top-level]

        self.enterContext(override_settings(RATELIMIT_MACHINERY_ATTEMPTS=1))
        reset_rate_limit("machinery", user=self.user)
        self.addCleanup(reset_rate_limit, "machinery", user=self.user)
        MachineryInstallation.objects.get_or_create(
            engine=WeblateMemory.get_identifier(),
            project=None,
            workspace=None,
        )
        url = reverse("js-memory", kwargs={"unit_id": self.get_unit().pk})
        self.assertEqual(self.client.post(url, {"q": "a"}).status_code, 200)
        with patch.object(WeblateMemory, "search", return_value=[]) as search:
            response = self.client.post(url, {"q": "a"})
        self.assertEqual(response.status_code, 429)
        search.assert_not_called()
        data = response.json()
        self.assertEqual(data["service"], WeblateMemory.name)
        self.assertEqual(data["responseStatus"], 429)
        self.assertEqual(data["responseDetails"], "Too many translation requests.")

    def test_memory_includes_context(self) -> None:
        """The JSON payload carries the memory context for the editor."""
        MachineryInstallation.objects.get_or_create(
            engine=WeblateMemory.get_identifier()
        )
        unit = self.get_unit()
        Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Hello",
            target="Ahoj",
            origin="test",
            context="menu.file.open",
            legacy_from_file=True,
            legacy_shared=False,
            status=Memory.STATUS_ACTIVE,
        )
        response = self.client.post(
            reverse("js-memory", kwargs={"unit_id": unit.id}), {"q": "Hello"}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["responseStatus"], 200)
        self.assertEqual(data["translations"][0]["context"], "menu.file.open")

    def test_machinery_hides_private_unit_from_anonymous_user(self) -> None:
        unit = self.get_unit()
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        self.client.logout()

        missing_unit_id = Unit.objects.latest("pk").pk + 1
        for unit_id in (unit.pk, missing_unit_id):
            with self.subTest(view="translate", unit_id=unit_id):
                response = self.client.post(
                    reverse(
                        "js-translate",
                        kwargs={
                            "unit_id": unit_id,
                            "service": "weblate-translation-memory",
                        },
                    )
                )
                self.assertEqual(response.status_code, 404)

            for data in ({}, {"q": "probe"}):
                with self.subTest(view="memory", unit_id=unit_id, data=data):
                    response = self.client.post(
                        reverse("js-memory", kwargs={"unit_id": unit_id}), data
                    )
                    self.assertEqual(response.status_code, 404)

    def test_configuration_requires_recent_verification(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        workspace = Workspace.objects.create(name="Translation services")
        session = self.client.session
        del session[SESSION_SENSITIVE_FACTOR_GRANT]
        session.save()
        for scope, kwargs, list_view in (
            ({}, {}, "manage-machinery"),
            (
                {"workspace": workspace},
                {"workspace": workspace.pk},
                "workspace-machinery",
            ),
            (
                {"project": self.project},
                {"project": self.project.slug},
                "machinery-list",
            ),
        ):
            with self.subTest(scope=scope):
                installation = MachineryInstallation.objects.create(
                    engine="deepl", configuration={"key": "saved-secret"}, **scope
                )
                overview = self.client.get(reverse(list_view, kwargs=kwargs))
                self.assertContains(overview, "DeepL")
                self.assertNotContains(overview, "saved-secret")
                edit = reverse(
                    "machinery-edit", kwargs={**kwargs, "machinery": installation.pk}
                )
                verify = reverse(
                    "first-factor-verify", query={"target": "sensitive", "next": edit}
                )
                self.assertRedirects(
                    self.client.get(edit), verify, fetch_redirect_response=False
                )
                response = self.client.post(edit, {"pause": "1"})
                self.assertEqual(response.status_code, 302)
                verification_url = response["Location"]
                self.assertTrue(
                    verification_url.startswith(reverse("first-factor-verify"))
                )
                installation.refresh_from_db()
                self.assertTrue(installation.enabled)

                response = self.client.post(
                    verification_url,
                    {"target": "sensitive", "password": "testpassword"},
                )
                self.assertRedirects(response, edit, fetch_redirect_response=False)
                installation.refresh_from_db()
                self.assertFalse(installation.enabled)
                session = self.client.session
                del session[SESSION_SENSITIVE_FACTOR_GRANT]
                session.save()

        TOTPDevice.objects.create(user=self.user, confirmed=True)
        edit = reverse("machinery-edit", kwargs={"machinery": "deepl"})
        response = self.client.get(edit)
        self.assertRedirects(
            response,
            reverse("2fa-login", kwargs={"backend": "totp"}, query={"next": edit}),
            fetch_redirect_response=False,
        )

    def test_configure_global(self) -> None:
        service = self.ensure_dummy_mt()
        list_url = reverse("manage-machinery")
        edit_url = reverse(
            "machinery-edit", kwargs={"machinery": service.get_identifier()}
        )
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 403)

        self.user.is_superuser = True
        self.user.save()

        response = self.client.get(list_url)
        self.assertContains(response, edit_url)

        installation = MachineryInstallation.objects.get(
            engine=service.get_identifier()
        )
        existing_url = reverse(
            "machinery-edit", kwargs={"machinery": str(installation.pk)}
        )
        for url in (
            list_url,
            existing_url,
            reverse("machinery-logs", kwargs={"machinery": installation.pk}),
        ):
            self.assertContains(self.client.get(url), 'id="management-menu"')
        self.client.post(existing_url, {"delete": "1"})
        self.assertFalse(
            MachineryInstallation.objects.filter(
                engine=service.get_identifier()
            ).exists()
        )
        self.client.post(edit_url, {"install": "1"})
        self.assertTrue(
            MachineryInstallation.objects.filter(
                engine=service.get_identifier()
            ).exists()
        )

    def test_configure_global_case_insensitive_order(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        MachineryInstallation.objects.create(engine="etranslation")
        MachineryInstallation.objects.create(engine="glosbe")

        response = self.client.get(reverse("manage-machinery"))

        for context_name in ("configured_services", "available_services"):
            names = [service.name for service in response.context[context_name]]
            self.assertEqual(names, sorted(names, key=str.casefold))

    def test_inherited_installation_scope_badges(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        workspace = Workspace.objects.create(name="Suggestion workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        MachineryInstallation.objects.create(engine="openai")
        MachineryInstallation.objects.create(engine="openai", workspace=workspace)
        MachineryInstallation.objects.create(engine="openai", project=self.project)

        site_badge = 'title="This service is installed site wide."'
        workspace_badge = 'title="This service is installed in the workspace."'
        response = self.client.get(
            reverse("machinery-list", kwargs={"project": self.project.slug})
        )
        self.assertContains(response, site_badge)
        self.assertContains(response, workspace_badge, count=1)
        response = self.client.get(
            reverse("workspace-machinery", kwargs={"workspace": workspace.pk})
        )
        self.assertContains(response, site_badge)
        self.assertNotContains(response, workspace_badge)
        response = self.client.get(reverse("manage-machinery"))
        self.assertNotContains(response, site_badge)
        self.assertNotContains(response, workspace_badge)

    def test_configure_global_third_party_warning(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.get(
            reverse("machinery-edit", kwargs={"machinery": "deepl"})
        )

        self.assertContains(response, self.THIRD_PARTY_WARNING)

    def test_configure_global_no_third_party_warning_for_internal(self) -> None:
        identifier = InternalTestTranslation.get_identifier()
        self.user.is_superuser = True
        self.user.save()

        with override_settings(
            WEBLATE_MACHINERY=(
                *django_settings.WEBLATE_MACHINERY,
                "weblate.machinery.tests.InternalTestTranslation",
            )
        ):
            response = self.client.get(
                reverse("machinery-edit", kwargs={"machinery": identifier})
            )

        self.assertNotContains(response, self.THIRD_PARTY_WARNING)

    def test_configure_global_no_third_party_warning_for_cyrtranslit(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.get(
            reverse("machinery-edit", kwargs={"machinery": "cyrtranslit"})
        )

        self.assertNotContains(response, self.THIRD_PARTY_WARNING)

    def test_configure_global_list_has_no_third_party_warning(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.get(reverse("manage-machinery"))

        self.assertNotContains(response, self.THIRD_PARTY_WARNING)

    def test_configure_project(self) -> None:
        service = self.ensure_dummy_mt()
        list_url = reverse("machinery-list", kwargs={"project": self.project.slug})
        edit_url = reverse(
            "machinery-edit",
            kwargs={
                "project": self.project.slug,
                "machinery": service.get_identifier(),
            },
        )
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 403)

        self.make_manager()

        response = self.client.get(list_url)
        self.assertContains(response, edit_url)

        installation = MachineryInstallation.objects.get(
            engine=service.get_identifier()
        )
        inherited_url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(installation.pk)},
        )
        self.assertNotContains(response, 'id="management-menu"')
        self.assertNotContains(self.client.get(inherited_url), 'id="management-menu"')
        self.client.post(inherited_url, {"delete": "1"})
        self.assertTrue(
            MachineryInstallation.objects.filter(pk=installation.pk).exists()
        )
        self.assertTrue(
            MachineryExclusion.objects.filter(
                project=self.project, installation=installation
            ).exists()
        )
        with patch(
            "weblate.machinery.views.EditMachineryProjectView.delete_service"
        ) as delete_service:
            self.client.post(inherited_url, {"enable": "1"})
            response = self.client.post(inherited_url, {"enable": "1"})
        delete_service.assert_not_called()
        self.assertRedirects(response, inherited_url)
        self.assertTrue(
            MachineryInstallation.objects.filter(pk=installation.pk).exists()
        )
        self.assertFalse(
            MachineryExclusion.objects.filter(
                project=self.project, installation=installation
            ).exists()
        )

    def test_configure_invalid(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        identifier = "nonexisting"
        installation = MachineryInstallation.objects.create(engine=identifier)
        list_url = reverse("manage-machinery")
        edit_url = reverse("machinery-edit", kwargs={"machinery": str(installation.pk)})
        response = self.client.get(list_url)
        self.assertContains(response, edit_url)

        installation.configuration = {"key": "saved"}
        installation.save(update_fields=["configuration"])
        response = self.client.post(edit_url, {"pause": "1"})
        self.assertEqual(response.status_code, 302)
        installation.refresh_from_db()
        self.assertFalse(installation.enabled)
        self.assertEqual(installation.configuration, {"key": "saved"})

        self.client.post(edit_url, {"delete": "1"})
        self.assertFalse(
            MachineryInstallation.objects.filter(pk=installation.pk).exists()
        )
        response = self.client.post(edit_url, {"install": "1"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            MachineryInstallation.objects.filter(pk=installation.pk).exists()
        )

    def test_disable_unavailable_installations(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        workspace = Workspace.objects.create(name="Suggestion workspace")
        inherited = MachineryInstallation.objects.create(
            engine="removed-service", configuration={"key": "inherited"}
        )
        for scope, kwargs in (
            ({"project": self.project}, {"project": self.project.slug}),
            ({"workspace": workspace}, {"workspace": workspace.pk}),
        ):
            with self.subTest(scope=scope):
                installation = MachineryInstallation.objects.create(
                    engine="removed-service", configuration={"key": "saved"}, **scope
                )
                url = reverse(
                    "machinery-edit",
                    kwargs={**kwargs, "machinery": str(installation.pk)},
                )
                self.assertEqual(self.client.post(url, {"pause": "1"}).status_code, 302)
                installation.refresh_from_db()
                self.assertFalse(installation.enabled)
                self.assertEqual(installation.configuration, {"key": "saved"})
                url = reverse(
                    "machinery-edit", kwargs={**kwargs, "machinery": str(inherited.pk)}
                )
                self.assertEqual(
                    self.client.post(url, {"exclude_engine": "1"}).status_code, 302
                )
                self.assertTrue(
                    MachineryExclusion.objects.filter(
                        engine="removed-service", **scope
                    ).exists()
                )
        inherited.refresh_from_db()
        self.assertTrue(inherited.enabled)
        self.assertEqual(inherited.configuration, {"key": "inherited"})

    def test_reenable_inherited_engine_exclusion(self) -> None:
        service = self.ensure_dummy_mt()
        installation = MachineryInstallation.objects.get(
            engine=service.get_identifier()
        )
        self.make_manager()
        url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(installation.pk)},
        )
        self.client.post(url, {"exclude_engine": "1"})
        self.assertTrue(
            MachineryExclusion.objects.filter(
                project=self.project, engine="dummy"
            ).exists()
        )
        self.client.post(url, {"enable": "1"})
        self.assertFalse(
            MachineryExclusion.objects.filter(
                project=self.project, engine="dummy"
            ).exists()
        )

    def test_enable_one_inherited_installation_keeps_sibling_excluded(self) -> None:
        first = MachineryInstallation.objects.create(engine="openai")
        second = MachineryInstallation.objects.create(engine="openai")
        self.make_manager()
        MachineryExclusion.objects.create(project=self.project, engine="openai")
        url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(first.pk)},
        )
        self.assertEqual(self.client.post(url, {"enable": "1"}).status_code, 302)
        self.assertFalse(
            MachineryExclusion.objects.filter(
                project=self.project, engine="openai"
            ).exists()
        )
        self.assertTrue(
            MachineryExclusion.objects.filter(
                project=self.project, installation=second
            ).exists()
        )
        self.assertFalse(
            MachineryExclusion.objects.filter(
                project=self.project, installation=first
            ).exists()
        )

        workspace = Workspace.objects.create(name="Suggestion workspace")
        workspace.add_owner(self.user)
        MachineryExclusion.objects.create(workspace=workspace, engine="openai")
        url = reverse(
            "machinery-edit",
            kwargs={"workspace": workspace.pk, "machinery": str(second.pk)},
        )
        self.assertEqual(self.client.post(url, {"enable": "1"}).status_code, 302)
        self.assertFalse(
            MachineryExclusion.objects.filter(
                workspace=workspace, engine="openai"
            ).exists()
        )
        self.assertTrue(
            MachineryExclusion.objects.filter(
                workspace=workspace, installation=first
            ).exists()
        )
        self.assertFalse(
            MachineryExclusion.objects.filter(
                workspace=workspace, installation=second
            ).exists()
        )

    def test_other_project_installation_is_not_available(self) -> None:
        self.make_manager()
        other = Project.objects.create(
            name="Other machinery project",
            slug="other-machinery-project",
            web="https://example.com/",
        )
        MachineryExclusion.objects.create(project=other, engine="weblate")
        installation = MachineryInstallation.objects.create(
            engine="weblate", project=other
        )
        url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(installation.pk)},
        )
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"delete": "1"}).status_code, 404)
        self.assertEqual(
            self.client.post(url, {"reset_rate_limit": "1"}).status_code, 404
        )

    def test_machinery_rate_limit_reset(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        workspace = Workspace.objects.create(name="Rate limit workspace")
        for scope, kwargs, list_url in (
            ({}, {}, reverse("manage-machinery")),
            (
                {"workspace": workspace},
                {"workspace": workspace.pk},
                reverse("workspace-machinery", kwargs={"workspace": workspace.pk}),
            ),
            (
                {"project": self.project},
                {"project": self.project.slug},
                reverse("machinery-list", kwargs={"project": self.project.slug}),
            ),
        ):
            with self.subTest(scope=scope):
                installation = MachineryInstallation.objects.create(
                    engine="deepl", **scope
                )
                sibling = MachineryInstallation.objects.create(engine="deepl", **scope)
                machine = DeepLTranslation({"_installation_id": installation.pk})
                other = DeepLTranslation({"_installation_id": sibling.pk})
                self.addCleanup(machine.delete_cache)
                self.addCleanup(other.delete_cache)
                url = reverse(
                    "machinery-edit",
                    kwargs={**kwargs, "machinery": str(installation.pk)},
                )
                self.assertNotContains(self.client.get(url), 'name="reset_rate_limit"')
                cache.set(machine.languages_cache, {"en", "cs"})
                translation_key = machine.get_cache_key("test-translation")
                rephrase_key = machine.get_rephrase_cache_version_key()
                self.addCleanup(cache.delete_many, [translation_key, rephrase_key])
                cache.set(translation_key, "cached suggestion")
                cache.set(rephrase_key, 5)
                other.set_rate_limit()
                for cooldown in (
                    machine.set_rate_limit,
                    machine.set_rephrase_rate_limit,
                ):
                    cooldown()
                    self.assertContains(self.client.get(list_url), "Rate limited")
                    self.assertContains(self.client.get(url), 'name="reset_rate_limit"')
                    response = self.client.post(url, {"reset_rate_limit": "1"})
                    self.assertRedirects(response, url)
                    self.assertFalse(machine.is_rate_limited())
                    self.assertFalse(machine.is_rephrase_rate_limited())
                    self.assertTrue(other.is_rate_limited())
                    self.assertEqual(cache.get(machine.languages_cache), {"en", "cs"})
                    self.assertEqual(cache.get(translation_key), "cached suggestion")
                    self.assertEqual(cache.get(rephrase_key), 5)
                    self.assertNotContains(
                        self.client.get(url), 'name="reset_rate_limit"'
                    )
                self.assertRedirects(
                    self.client.post(url, {"reset_rate_limit": "1"}), url
                )

    def test_inherited_rate_limit_is_read_only(self) -> None:
        self.make_manager()
        workspace = Workspace.objects.create(name="Inherited rate limit workspace")
        workspace.add_owner(self.user)
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        for scope in ({}, {"workspace": workspace}):
            installation = MachineryInstallation.objects.create(
                engine="openai", configuration={"key": "inherited-secret"}, **scope
            )
            machine = OpenAITranslation({"_installation_id": installation.pk})
            machine.set_rate_limit()
            self.addCleanup(machine.delete_cache)
            contexts: list[dict[str, Any]] = [{"project": self.project.slug}]
            if not scope:
                contexts.append({"workspace": workspace.pk})
            for kwargs in contexts:
                with self.subTest(scope=scope, context=kwargs):
                    url = reverse(
                        "machinery-edit",
                        kwargs={**kwargs, "machinery": str(installation.pk)},
                    )
                    response = self.client.get(url)
                    self.assertContains(
                        response, "Requests to this service are temporarily paused"
                    )
                    self.assertNotContains(response, "inherited-secret")
                    self.assertNotContains(response, 'name="reset_rate_limit"')
                    self.assertIsNone(response.context["form"])
                    self.assertEqual(
                        self.client.post(url, {"reset_rate_limit": "1"}).status_code,
                        403,
                    )
                    self.assertEqual(
                        self.client.post(url, {"key": "new"}).status_code, 403
                    )
                    self.assertTrue(machine.is_rate_limited())
                    installation.refresh_from_db()
                    self.assertEqual(
                        installation.configuration, {"key": "inherited-secret"}
                    )

    def test_rate_limit_reset_requires_management_permission_and_csrf(self) -> None:
        installation = MachineryInstallation.objects.create(
            engine="openai", project=self.project
        )
        machine = OpenAITranslation({"_installation_id": installation.pk})
        machine.set_rate_limit()
        self.addCleanup(machine.delete_cache)
        url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(installation.pk)},
        )
        self.assertEqual(
            self.client.post(url, {"reset_rate_limit": "1"}).status_code, 403
        )
        self.make_manager()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(url, {"reset_rate_limit": "1"}).status_code, 403)
        self.assertTrue(machine.is_rate_limited())

    def test_machinery_listing_and_detail_controls(self) -> None:
        service = self.ensure_dummy_mt()
        installation = MachineryInstallation.objects.get(
            engine=service.get_identifier()
        )
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("manage-machinery"))
        self.assertContains(
            response,
            reverse("machinery-edit", kwargs={"machinery": str(installation.pk)}),
        )
        for action in ("pause", "enable", "delete", "exclude_engine", "install"):
            self.assertNotContains(response, f'name="{action}"')
        url = reverse("machinery-edit", kwargs={"machinery": str(installation.pk)})
        self.assertContains(self.client.get(url), 'name="pause"')
        self.assertRedirects(self.client.post(url, {"pause": "1"}), url)
        self.assertContains(self.client.get(url), 'name="enable"')
        self.assertRedirects(self.client.post(url, {"enable": "1"}), url)
        self.assertRedirects(
            self.client.post(url, {"delete": "1"}), reverse("manage-machinery")
        )
        available_url = reverse(
            "machinery-edit", kwargs={"machinery": service.get_identifier()}
        )
        self.assertContains(self.client.get(available_url), 'name="install"')
        response = self.client.post(available_url, {"install": "1"})
        installation = MachineryInstallation.objects.get(
            engine=service.get_identifier()
        )
        self.assertRedirects(
            response,
            reverse("machinery-edit", kwargs={"machinery": str(installation.pk)}),
        )

    def test_machinery_configuration_summaries(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        workspace = Workspace.objects.create(name="Summary workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        installation = MachineryInstallation.objects.create(
            engine="openai",
            slug="custom-model",
            configuration={
                "model": "custom",
                "custom_model": "summary-model",
                "source_language": "secondary",
                "key": "secret-api-key",
                "base_url": "https://user:password@example.com/?key=secret-url-key",
                "persona": "private-persona",
                "style": "private-style",
                "unknown_setting": "private-unknown-setting",
            },
        )
        MachineryInstallation.objects.create(
            engine=GoogleV3Translation.get_identifier(),
            configuration={"credentials": "private-credentials"},
        )
        MachineryInstallation.objects.create(
            engine="aws",
            configuration={
                "key": "private-key",
                "secret": "private-secret",
                "region": "eu-central-1",
            },
        )
        MachineryInstallation.objects.create(
            engine=SAPTranslationHub.get_identifier(),
            configuration={
                "username": "private-username",
                "password": "private-password",
            },
        )
        MachineryInstallation.objects.create(
            engine="mymemory",
            configuration={
                "email": "private-email",
                "username": "private-username",
                "key": "private-key",
            },
        )
        MachineryInstallation.objects.create(
            engine="deepl",
            configuration={
                "formality": "prefer_more",
                "next_gen": True,
                "context": "private-context",
                "url": "https://api.deepl.com",
                "key": "private-key:fx",
            },
        )
        for url in (
            reverse("manage-machinery"),
            reverse("workspace-machinery", kwargs={"workspace": workspace.pk}),
            reverse("machinery-list", kwargs={"project": self.project.slug}),
        ):
            with (
                self.subTest(url=url),
                patch.object(BatchMachineTranslation, "validate_settings") as validate,
            ):
                response = self.client.get(url)
                self.assertContains(
                    response,
                    f'<span class="format-item">ID <span>{installation.pk}</span></span>',
                    html=True,
                )
                self.assertContains(
                    response,
                    '<span class="format-item">Slug <span>custom-model</span></span>',
                    html=True,
                )
                self.assertContains(response, "summary-model")
                self.assertContains(response, "Rephrasing (requires Pro)")
                self.assertContains(response, 'title="Rephrasing requires DeepL Pro."')
                self.assertContains(response, ">Rephrasing</span>")
                self.assertContains(response, ">AI quality evaluation</span>")
                self.assertContains(response, ">Glossary</span>")
                self.assertContains(response, ">Translation context</span>")
                self.assertContains(
                    response, "Secondary language defined in project or component"
                )
                self.assertContains(response, "eu-central-1")
                self.assertContains(
                    response,
                    '<span class="format-item">Formality <span>Formal</span></span>',
                    html=True,
                )
                self.assertContains(
                    response,
                    '<span class="format-item">Use next-gen model <span>enabled</span></span>',
                    html=True,
                )
                for secret in (
                    "secret-api-key",
                    "secret-url-key",
                    "example.com/?key=",
                    "private-persona",
                    "private-style",
                    "private-unknown-setting",
                    "private-credentials",
                    "private-key",
                    "private-secret",
                    "private-password",
                    "private-username",
                    "private-email",
                    "private-context",
                ):
                    self.assertNotContains(response, secret)
                validate.assert_not_called()

    def test_machinery_summary_escapes_values(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        MachineryInstallation.objects.create(
            engine="openai",
            configuration={
                "model": "custom",
                "custom_model": '<script>alert("model")</script>',
            },
        )
        response = self.client.get(reverse("manage-machinery"))
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, '<script>alert("model")</script>')

    @patch.object(DeepLTranslation, "validate_settings")
    def test_allowed_target_languages_browser_round_trip(self, validate: Mock) -> None:
        self.user.is_superuser = True
        self.user.save()
        configuration = {"key": "test-key", "url": "https://api.deepl.com/"}
        installation = MachineryInstallation.objects.create(
            engine="deepl", project=self.project, configuration=configuration
        )
        sibling = MachineryInstallation.objects.create(
            engine="deepl",
            project=self.project,
            configuration={**configuration, "allowed_target_languages": ["zh_Hant"]},
        )
        url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(installation.pk)},
        )
        field = "allowed_target_languages"
        form = self.client.get(url).context["form"]
        self.assertIsNone(form[field].value())
        self.assertEqual(
            list(form.fields)[:4], ["source_language", field, "url", "key"]
        )

        response = self.client.post(url, {**configuration, field: ["zh-Hans"]})
        self.assertIn(field, response.context["form"].errors)
        validate.assert_not_called()
        installation.refresh_from_db()
        self.assertEqual(installation.configuration, configuration)

        codes = ["fr", "zh_Hans"]
        self.assertRedirects(
            self.client.post(url, {**configuration, field: codes}), url
        )
        installation.refresh_from_db()
        self.assertEqual(installation.configuration[field], codes)
        selected = self.client.get(url).context["form"][field]
        self.assertEqual(selected.value(), codes)
        self.assertIn('data-hide-placeholder="true"', str(selected))

        self.assertRedirects(self.client.post(url, configuration), url)
        installation.refresh_from_db()
        self.assertEqual(installation.configuration[field], [])
        sibling.refresh_from_db()
        self.assertEqual(sibling.configuration[field], ["zh_Hant"])

    @patch.object(DeepLTranslation, "validate_settings")
    def test_machinery_settings_save_stays_on_detail(self, validate: Mock) -> None:
        self.user.is_superuser = True
        self.user.save()
        workspace = Workspace.objects.create(name="Settings workspace")
        for scope, kwargs in (
            ({}, {}),
            ({"workspace": workspace}, {"workspace": workspace.pk}),
            ({"project": self.project}, {"project": self.project.slug}),
        ):
            with self.subTest(scope=scope):
                url = reverse("machinery-edit", kwargs={**kwargs, "machinery": "deepl"})
                response = self.client.post(
                    url,
                    {
                        "key": "saved-secret",
                        "url": "https://api.deepl.com/",
                        "slug": f"saved-{next(iter(kwargs), 'site')}",
                    },
                )
                installation = MachineryInstallation.objects.get(
                    engine="deepl", slug=f"saved-{next(iter(kwargs), 'site')}", **scope
                )
                detail_url = reverse(
                    "machinery-edit",
                    kwargs={**kwargs, "machinery": str(installation.pk)},
                )
                self.assertRedirects(response, detail_url)
                response = self.client.post(
                    detail_url,
                    {
                        "key": "updated-secret",
                        "url": "https://api.deepl.com/",
                        "slug": f"updated-{next(iter(kwargs), 'site')}",
                    },
                )
                self.assertRedirects(response, detail_url)
                installation.refresh_from_db()
                self.assertEqual(
                    installation.slug, f"updated-{next(iter(kwargs), 'site')}"
                )
                self.assertEqual(installation.configuration["key"], "updated-secret")
        self.assertEqual(validate.call_count, 6)

    def test_machinery_detail_uses_numeric_url(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        workspace = Workspace.objects.create(name="Numeric URL workspace")
        for scope, kwargs in (
            ({}, {}),
            ({"workspace": workspace}, {"workspace": workspace.pk}),
            ({"project": self.project}, {"project": self.project.slug}),
        ):
            with self.subTest(scope=scope):
                installation = MachineryInstallation.objects.create(
                    engine="openai", **scope
                )
                url = reverse(
                    "machinery-edit",
                    kwargs={**kwargs, "machinery": str(installation.pk)},
                )
                response = self.client.get(url)
                self.assertContains(
                    self.client.get(
                        reverse("manage-machinery")
                        if not kwargs
                        else reverse(
                            "workspace-machinery"
                            if "workspace" in kwargs
                            else "machinery-list",
                            kwargs=kwargs,
                        )
                    ),
                    url,
                )
                self.assertEqual(response.context["installation"], installation)
                self.assertEqual(response.context["service"].get_absolute_url(), url)
                old_url = reverse(
                    "machinery-edit",
                    kwargs={**kwargs, "machinery": installation.selector},
                )
                self.assertEqual(self.client.get(old_url).status_code, 404)

    def test_machinery_detail_explains_controls_and_selectors(self) -> None:
        workspace = Workspace.objects.create(name="Control workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        self.make_manager()
        installation = MachineryInstallation.objects.create(
            engine="openai", slug="my-service"
        )
        url = reverse(
            "machinery-edit",
            kwargs={"project": self.project.slug, "machinery": str(installation.pk)},
        )
        response = self.client.get(url)
        self.assertContains(response, "Disable installation")
        self.assertContains(response, "Exclude inherited service")
        self.assertContains(response, "including installations added later")
        self.assertContains(response, 'aria-describedby="disable-description"')
        self.assertContains(response, 'aria-describedby="exclude-description"')
        self.assertContains(response, 'class="row g-3 mt-4 pt-4 border-top"')
        self.assertNotContains(response, 'class="format-item"')
        self.assertNotContains(response, 'class="badge float-end')
        self.assertContains(
            response, f'<code>engines: ["{installation.selector}"]</code>', html=True
        )
        self.assertContains(
            response, '<code>engines: ["openai:my-service"]</code>', html=True
        )
        self.assertContains(response, f'data-clipboard-value="{installation.selector}"')
        self.assertContains(response, 'data-clipboard-value="openai:my-service"')
        content = response.content.decode()
        self.assertLess(
            content.index(self.THIRD_PARTY_WARNING), content.index("Inherited service")
        )
        self.assertNotContains(response, "Manage this installation")
        self.assertIsNone(response.context["management_url"])
        self.assertRedirects(self.client.post(url, {"delete": "1"}), url)
        response = self.client.get(url)
        self.assertContains(response, "Enable installation")
        self.assertContains(response, "Other excluded installations remain excluded")

    def test_machinery_detail_links_to_permitted_installation_scope(self) -> None:
        self.make_manager()
        workspace = Workspace.objects.create(name="Management link workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        for scope in ({}, {"workspace": workspace}):
            installation = MachineryInstallation.objects.create(
                engine="openai", **scope
            )
            url = reverse(
                "machinery-edit",
                kwargs={
                    "project": self.project.slug,
                    "machinery": str(installation.pk),
                },
            )
            response = self.client.get(url)
            self.assertIsNone(response.context["management_url"])
            self.assertNotContains(response, "Manage this installation")
            if scope:
                workspace.add_owner(self.user)
                owner_kwargs = {"workspace": workspace.pk}
            else:
                self.user.is_superuser = True
                self.user.save()
                owner_kwargs = {}
            owner_url = reverse(
                "machinery-edit",
                kwargs={**owner_kwargs, "machinery": str(installation.pk)},
            )
            response = self.client.get(url)
            self.assertEqual(response.context["management_url"], owner_url)
            self.assertContains(
                response,
                f'<a class="btn btn-primary" href="{owner_url}">Manage this installation</a>',
                html=True,
            )
            self.assertEqual(self.client.get(owner_url).status_code, 200)
            self.user.is_superuser = False
            self.user.save()

    def test_machinery_warning_precedes_settings_form(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        installation = MachineryInstallation.objects.create(engine="openai")
        response = self.client.get(
            reverse("machinery-edit", kwargs={"machinery": str(installation.pk)})
        )
        content = response.content.decode()
        self.assertLess(
            content.index(self.THIRD_PARTY_WARNING),
            content.index('<form method="post">'),
        )

    def test_unavailable_machinery_detail(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        installation = MachineryInstallation.objects.create(engine="removed-service")
        url = reverse("machinery-edit", kwargs={"machinery": str(installation.pk)})
        response = self.client.get(url)
        self.assertContains(response, "Service is no longer available")
        self.assertContains(response, 'name="delete"')
        self.assertIsNone(response.context["form"])
        self.assertEqual(
            self.client.get(
                reverse("machinery-edit", kwargs={"machinery": "removed-service"})
            ).status_code,
            404,
        )


class MachineryFeatureBadgeTest(SimpleTestCase):
    def test_provider_capabilities(self) -> None:
        self.assertEqual(
            MachineryConfiguration(DummyTranslation, None).get_feature_badges(),
            [("Translation", "")],
        )
        with patch.object(OpenAITranslation, "translation_support", False):
            self.assertEqual(
                MachineryConfiguration(OpenAITranslation, None).get_feature_badges(),
                [
                    ("AI quality evaluation", ""),
                    ("Glossary", ""),
                    ("Translation context", ""),
                ],
            )
        self.assertEqual(
            MachineryConfiguration(
                DeprecatedMachinery("removed"), {}
            ).get_feature_badges(),
            [],
        )

    def test_deepl_rephrasing(self) -> None:
        requires_pro = ("Rephrasing (requires Pro)", "Rephrasing requires DeepL Pro.")
        for config, configured, expected in (
            (None, False, ("Rephrasing", "")),
            ({"url": "https://api.deepl.com", "key": "pro"}, True, ("Rephrasing", "")),
            ({"url": "https://api.deepl.com", "key": "free:fx"}, True, requires_pro),
            ({"url": "https://api-free.deepl.com", "key": "free"}, True, requires_pro),
            ({}, True, None),
        ):
            with self.subTest(config=config):
                service = MachineryConfiguration(
                    DeepLTranslation, config, is_configured=configured, enabled=False
                )
                self.assertEqual(service.get_rephrasing_badge(), expected)


class WeblateTranslationLookupTest(SimpleTestCase):
    def test_download_translations_limits_after_filtering(self) -> None:
        machine = WeblateTranslation({})
        machine.candidate_limit = 2
        machine.comparer = MagicMock()
        machine.comparer.similarity.side_effect = [95, 90, 85]

        filtered_match = MagicMock()
        filtered_match.is_multivalue = False
        filtered_match.source_string = "ignored"
        filtered_match.all_flags = {"forbidden"}

        first_match = MagicMock()
        first_match.is_multivalue = False
        first_match.source_string = "first"
        first_match.all_flags = set()
        first_match.get_target_plurals.return_value = ["First"]
        first_match.translation.component = "Component"
        first_match.get_absolute_url.return_value = "/first/"

        second_match = MagicMock()
        second_match.is_multivalue = False
        second_match.source_string = "second"
        second_match.all_flags = set()
        second_match.get_target_plurals.return_value = ["Second"]
        second_match.translation.component = "Component"
        second_match.get_absolute_url.return_value = "/second/"

        third_match = MagicMock()
        third_match.is_multivalue = False
        third_match.source_string = "third"
        third_match.all_flags = set()
        third_match.get_target_plurals.return_value = ["Third"]
        third_match.translation.component = "Component"
        third_match.get_absolute_url.return_value = "/third/"

        with (
            patch.object(
                machine, "get_search_querysets", return_value=(MagicMock(), MagicMock())
            ),
            patch.object(
                machine,
                "get_matching_units",
                return_value=[filtered_match, first_match, second_match, third_match],
            ),
        ):
            results = list(
                machine.download_translations(
                    "en",
                    "cs",
                    "Hello",
                    unit=None,
                    user=None,
                    threshold=10,
                )
            )

        self.assertEqual([item["text"] for item in results], ["First", "Second"])
        self.assertEqual(machine.comparer.similarity.call_count, 2)


class MachineryValidationTest(TestCase):
    def test_machinery_third_party_data_annotations(self) -> None:
        third_party_services = (
            AlibabaTranslation,
            AnthropicTranslation,
            ApertiumAPYTranslation,
            AWSTranslation,
            BaiduTranslation,
            DeepLTranslation,
            GlosbeTranslation,
            GoogleTranslation,
            GoogleV3Translation,
            LibreTranslateTranslation,
            LTEngineTranslation,
            MicrosoftCognitiveTranslation,
            MistralTranslation,
            ModernMTTranslation,
            MyMemoryTranslation,
            NeteaseSightTranslation,
            TMServerTranslation,
            YandexTranslation,
            YandexV2Translation,
            SAPTranslationHub,
            YoudaoTranslation,
            SystranTranslation,
            OpenAITranslation,
            OllamaTranslation,
            AzureOpenAITranslation,
        )
        local_services = (
            CyrTranslitTranslation,
            DummyGlossaryTranslation,
            DummyTranslation,
            WeblateMemory,
            WeblateTranslation,
        )

        for service in third_party_services:
            self.assertTrue(service.sends_data_to_third_party, service.name)
        for service in local_services:
            self.assertFalse(service.sends_data_to_third_party, service.name)

    @override_settings(OFFER_HOSTING=False)
    def test_project_machinery_rejects_private_url(self) -> None:
        form = DeepLTranslation.settings_form(
            DeepLTranslation,
            data={"key": "x", "url": "http://127.0.0.1:11434/"},
            allow_private_targets=False,
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "internal or non-public address",
            str(form.errors["__all__"]),
        )
        self.assertIn("site administrator", str(form.errors["__all__"]))
        self.assertIn("site-wide or allowlisted", str(form.errors["__all__"]))

    @http_mock.activate
    def test_deepl_accepts_v1_url(self) -> None:
        for url in (
            "https://api.deepl.com/v1/",
            "https://api-free.deepl.com/v1/",
            "https://example.com/v1/",
            "https://example.com/deepl/v1/",
        ):
            with self.subTest(url):
                form = DeepLTranslation.settings_form(
                    DeepLTranslation,
                    data={"key": "x", "url": url},
                )

                DeepLLegacyTranslationTest.mock_languages(url.rstrip("/"))
                http_mock.register("POST", f"{url}translate", json=DEEPL_RESPONSE)
                self.assertTrue(form.is_valid(), form.errors)

    @override_settings(OFFER_HOSTING=True)
    def test_project_machinery_rejects_private_url_on_hosted_site(self) -> None:
        form = DeepLTranslation.settings_form(
            DeepLTranslation,
            data={"key": "x", "url": "http://127.0.0.1:11434/"},
            allow_private_targets=False,
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "internal or non-public address",
            str(form.errors["__all__"]),
        )
        self.assertNotIn("site administrator", str(form.errors["__all__"]))
        self.assertNotIn("site-wide", str(form.errors["__all__"]))
        self.assertNotIn("allowlisted", str(form.errors["__all__"]))

    @http_mock.activate
    @override_settings(OFFER_HOSTING=False)
    def test_project_ollama_rejects_private_url_before_request(self) -> None:
        form = OllamaTranslation.settings_form(
            OllamaTranslation,
            data={
                "base_url": "http://127.0.0.1:11434",
                "model": "llama3.2:3b",
                "persona": "",
                "style": "",
            },
            allow_private_targets=False,
        )

        self.assertFalse(form.is_valid())

        self.assertEqual(len(http_mock.calls), 0)
        self.assertIn("internal or non-public address", str(form.errors["__all__"]))

    @http_mock.activate
    @override_settings(OFFER_HOSTING=False)
    def test_project_anthropic_rejects_private_url_before_request(self) -> None:
        form = AnthropicTranslation.settings_form(
            AnthropicTranslation,
            data={
                "key": "test-api-key",
                "base_url": "http://127.0.0.1:11434",
                "model": "claude-haiku-4-5",
                "max_tokens": 4096,
                "persona": "",
                "style": "",
            },
            allow_private_targets=False,
        )

        self.assertFalse(form.is_valid())

        self.assertEqual(len(http_mock.calls), 0)
        self.assertIn("internal or non-public address", str(form.errors["__all__"]))

    def test_check_failure_hides_response_body(self) -> None:
        response = make_error_response(
            "http://127.0.0.1/api",
            500,
            text="aws_secret_key=AKIAIOSFODNN7EXAMPLE",
        )
        machine = DummyTranslation({})

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertNotIn("aws_secret_key", str(raised.exception))

    def test_check_failure_shows_trusted_provider_message(self) -> None:
        response = make_error_response(
            "https://api.deepl.com/v2/translate",
            400,
            json_data={"message": "Auth key is invalid."},
        )
        machine = DeepLTranslation({"key": "x", "url": "https://api.deepl.com/"})

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("Auth key is invalid.", str(raised.exception))

    def test_check_failure_shows_trusted_provider_plain_text_message(self) -> None:
        response = make_error_response(
            "https://api.deepl.com/v2/translate",
            429,
            text="Rate limit exceeded.",
        )
        machine = DeepLTranslation(
            {"key": "x", "url": "https://api.deepl.com/", "_project": Mock()}
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("Rate limit exceeded.", str(raised.exception))

    def test_check_failure_handles_invalid_json_encoding(self) -> None:
        request = httpx2.Request("GET", "https://api.deepl.com/v2/translate")
        response = httpx2.Response(429, request=request, content=b"\xff")
        machine = DeepLTranslation(
            {"key": "x", "url": "https://api.deepl.com/", "_project": Mock()}
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("\ufffd", str(raised.exception))

    def test_check_failure_shows_fixed_provider_plain_text_message(self) -> None:
        response = make_error_response(
            "https://translation.googleapis.com/language/translate/v2",
            503,
            text="Service temporarily unavailable.",
        )
        machine = GoogleTranslation({"key": "x", "_project": Mock()})

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("Service temporarily unavailable.", str(raised.exception))

    def test_check_failure_hides_untrusted_provider_message(self) -> None:
        response = make_error_response(
            "https://custom.example.com/v1",
            400,
            json_data={"message": "Top secret."},
        )
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
                "base_url": "https://custom.example.com/",
                "_project": Mock(),
            }
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertNotIn("Top secret.", str(raised.exception))

    def test_get_error_message_hides_untrusted_response_body(self) -> None:
        response = make_error_response(
            "https://custom.example.com/v1",
            400,
            json_data={"message": "Top secret."},
        )
        with self.assertRaises(HTTPError) as raised:
            response.raise_for_status()
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
                "base_url": "https://custom.example.com/",
                "_project": Mock(),
            }
        )

        message = machine.get_error_message(raised.exception)

        self.assertNotIn("Top secret.", message)

    def test_check_failure_does_not_trust_non_endpoint_choice_values(self) -> None:
        response = make_error_response(
            "https://auto/v1",
            400,
            json_data={"message": "Top secret."},
        )
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
                "base_url": "https://custom.example.com/",
                "_project": Mock(),
            }
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertNotIn("Top secret.", str(raised.exception))

    @override_settings(ALLOWED_MACHINERY_DOMAINS=["api.sap.com"])
    def test_check_failure_handles_non_string_project_settings(self) -> None:
        response = make_error_response(
            "https://api.sap.com/v1/translate",
            400,
            json_data={"message": "Invalid credentials."},
        )
        machine = SAPTranslationHub(
            {
                "key": "x",
                "username": "",
                "password": "",
                "enable_mt": True,
                "domain": "",
                "url": "https://api.sap.com",
                "_project": Mock(),
            }
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("Invalid credentials.", str(raised.exception))

    def test_check_failure_shows_libretranslate_plain_text_message(self) -> None:
        response = make_error_response(
            "https://libretranslate.com/translate",
            429,
            text="Too many requests.",
        )
        machine = LibreTranslateTranslation(
            {"key": "", "url": "https://libretranslate.com/", "_project": Mock()}
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("Too many requests.", str(raised.exception))

    @patch(
        "weblate.utils.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
    )
    @http_mock.activate
    @override_settings(OFFER_HOSTING=False)
    def test_project_validation_uses_runtime_url_guard(
        self, mocked_getaddrinfo
    ) -> None:
        form = DeepLTranslation.settings_form(
            DeepLTranslation,
            data={"key": "x", "url": "https://api.deepl.com/"},
            allow_private_targets=False,
        )

        self.assertFalse(form.is_valid())

        mocked_getaddrinfo.assert_called()
        self.assertEqual(len(http_mock.calls), 0)
        self.assertIn(
            "internal or non-public address",
            str(form.non_field_errors()),
        )
        self.assertIn("site administrator", str(form.non_field_errors()))
        self.assertIn("site-wide or allowlisted", str(form.non_field_errors()))

    @override_settings(ALLOWED_MACHINERY_DOMAINS=[".example.com"])
    def test_check_failure_shows_wildcard_allowlisted_provider_message(self) -> None:
        response = make_error_response(
            "https://api.example.com/v1",
            400,
            json_data={"message": "Allowlisted provider error."},
        )
        machine = OpenAITranslation(
            {
                "key": "x",
                "model": "auto",
                "persona": "",
                "style": "",
                "base_url": "https://api.example.com/",
                "_project": Mock(),
            }
        )

        with self.assertRaises(HTTPError) as raised:
            machine.check_failure(response)

        self.assertIn("Allowlisted provider error.", str(raised.exception))


class ListMachineryCommandTest(SimpleTestCase):
    def test_list_machinery_empty_choice(self) -> None:
        field = Mock(
            help_text="",
            choices=(("", "Default"), ("FORMAL", "Formal")),
        )

        result = ListMachineryCommand.get_help_text(field)

        self.assertEqual(
            result,
            "Available choices:\n\n*empty value* -- Default\n\n``FORMAL`` -- Formal",
        )
        self.assertNotIn("````", result)

    def test_list_machinery(self) -> None:
        output = StringIO()
        call_command("list_machinery", stdout=output)
        documentation = output.getvalue()
        self.assertIn("DeepL", documentation)
        self.assertIn("``allowed_target_languages``", documentation)
        self.assertIn("Leave empty to allow all target languages", documentation)


class CommandTest(FixtureComponentTestCase):
    """Test for management commands."""

    def test_valid_install_no_form(self) -> None:
        output = StringIO()
        call_command(
            "install_machinery",
            "--service",
            "weblate",
            stdout=output,
            stderr=output,
        )
        self.assertIn("Service installed: Weblate", output.getvalue())

    def test_install_unknown_service(self) -> None:
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "install_machinery",
                "--service",
                "unknown",
                stdout=output,
                stderr=output,
            )

    def test_install_missing_form(self) -> None:
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "install_machinery",
                "--service",
                "deepl",
                stdout=output,
                stderr=output,
            )

    def test_install_wrong_form(self) -> None:
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "install_machinery",
                "--service",
                "deepl",
                "--configuration",
                '{"wrong": ""}',
                stdout=output,
                stderr=output,
            )

    @http_mock.activate
    def test_install_valid_form(self) -> None:
        output = StringIO()
        DeepLTranslationTest.mock_response()
        call_command(
            "install_machinery",
            "--service",
            "deepl",
            "--update",
            "--configuration",
            '{"key": "x1", "url": "https://api.deepl.com/"}',
            stdout=output,
            stderr=output,
        )
        self.assertTrue(MachineryInstallation.objects.filter(engine="deepl").exists())

        # update configuration
        call_command(
            "install_machinery",
            "--service",
            "deepl",
            "--configuration",
            '{"key": "x2", "url": "https://api.deepl.com/"}',
            "--update",
            stdout=output,
            stderr=output,
        )

        installation = MachineryInstallation.objects.get(engine="deepl")
        self.assertEqual(
            installation.configuration, {"key": "x2", "url": "https://api.deepl.com/"}
        )

    @http_mock.activate
    def test_install_allowed_target_languages(self) -> None:
        field = "allowed_target_languages"
        configuration = {"key": "test-key", "url": "https://api.deepl.com/"}
        for value in ("fr", None, ["fr", 1], ["zzz_unknown"]):
            with self.subTest(value=value):
                errors = StringIO()
                with self.assertRaises(CommandError):
                    call_command(
                        "install_machinery",
                        service="deepl",
                        configuration=json.dumps({**configuration, field: value}),
                        stderr=errors,
                    )
                self.assertIn(field, errors.getvalue())
        self.assertEqual(len(http_mock.calls), 0)
        codes = ["zh_Hans", "zh_Hant"]
        DeepLTranslationTest.mock_response()
        call_command(
            "install_machinery",
            service="deepl",
            slug="language-limited",
            configuration=json.dumps({**configuration, field: codes}),
            stdout=StringIO(),
        )
        installation = MachineryInstallation.objects.get(
            engine="deepl", slug="language-limited"
        )
        self.assertEqual(installation.configuration[field], codes)
        call_command(
            "install_machinery",
            service="deepl",
            slug="language-limited",
            update=True,
            configuration=json.dumps({**configuration, field: []}),
            stdout=StringIO(),
        )
        installation.refresh_from_db()
        self.assertEqual(installation.configuration[field], [])

    @http_mock.activate
    def test_update_creates_slugged_installation(self) -> None:
        DeepLTranslationTest.mock_response()
        for key in ("first", "updated"):
            call_command(
                "install_machinery",
                "--service",
                "deepl",
                "--slug",
                "provisioned",
                "--update",
                "--configuration",
                json.dumps({"key": key, "url": "https://api.deepl.com/"}),
            )
        installation = MachineryInstallation.objects.get(
            engine="deepl", slug="provisioned", project=None, workspace=None
        )
        self.assertEqual(installation.configuration["key"], "updated")
        call_command(
            "install_machinery",
            "--service",
            "deepl",
            "--update",
            "--configuration",
            json.dumps({"key": "unspecified", "url": "https://api.deepl.com/"}),
        )
        installation.refresh_from_db()
        self.assertEqual(installation.configuration["key"], "unspecified")
        self.assertEqual(
            MachineryInstallation.objects.filter(engine="deepl").count(), 1
        )

    @http_mock.activate
    def test_update_requires_unique_installation(self) -> None:
        DeepLTranslationTest.mock_response()
        first = MachineryInstallation.objects.create(
            engine="deepl", configuration={"key": "first"}
        )
        second = MachineryInstallation.objects.create(
            engine="deepl", slug="second", configuration={"key": "second"}
        )
        options = (
            "--service",
            "deepl",
            "--configuration",
            '{"key": "updated", "url": "https://api.deepl.com/"}',
            "--update",
        )
        with self.assertRaises(CommandError):
            call_command("install_machinery", *options)
        first.refresh_from_db()
        self.assertEqual(first.configuration["key"], "first")

        call_command("install_machinery", *options, "--id", str(second.pk))
        second.refresh_from_db()
        self.assertEqual(second.configuration["key"], "updated")
        call_command("install_machinery", *options, "--slug", "")
        first.refresh_from_db()
        self.assertEqual(first.configuration["key"], "updated")
        with self.assertRaises(CommandError):
            call_command("install_machinery", *options, "--id", str(second.pk + 1))
        self.assertEqual(
            MachineryInstallation.objects.filter(engine="deepl").count(), 2
        )


class SourceLanguageTranslateTestCase(FixtureTestCase):
    LANGUAGE = "de"
    SOURCE = "Hello, world!\n"
    TRANSLATION = "Hallo, Welt!\n"

    def prepare(self) -> Unit:
        # Set German translation
        self.edit_unit(self.SOURCE, self.TRANSLATION, language=self.LANGUAGE)
        return self.get_unit(self.SOURCE)

    def test_translate(self) -> None:
        czech_unit = self.prepare()
        machine = DummyTranslation({})
        translation = machine.translate(
            czech_unit, source_language=Language.objects.get(code=self.LANGUAGE)
        )
        self.assertEqual(
            translation,
            [
                [
                    {
                        "text": "Ahoj německý světe!",
                        "quality": 100,
                        "service": "Dummy",
                        "source": "Hallo, Welt!\n",
                        "original_source": "Hallo, Welt!\n",
                    }
                ]
            ],
        )

    def test_batch_translate(self) -> None:
        czech_unit = self.prepare()
        machine = DummyTranslation({})
        machine.batch_translate(
            [czech_unit], source_language=Language.objects.get(code=self.LANGUAGE)
        )
        self.assertEqual(
            czech_unit.machinery,
            {
                "translation": ["Ahoj německý světe!"],
                "origin": [machine],
                "quality": [100],
            },
        )
