# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from bisect import bisect_left
from collections import defaultdict
from gettext import c2py
from itertools import chain
from typing import TYPE_CHECKING, ClassVar, Self
from weakref import WeakValueDictionary

from appconf import AppConf
from django.conf import settings
from django.contrib.admin.utils import NestedObjects
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.utils import OperationalError
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy
from django.utils.translation.trans_real import parse_accept_lang_header
from weblate_language_data.aliases import ALIASES
from weblate_language_data.case_insensitive import CASE_INSENSITIVE_LANGS
from weblate_language_data.countries import DEFAULT_LANGS
from weblate_language_data.plurals import CLDRPLURALS, EXTRAPLURALS, QTPLURALS
from weblate_language_data.rtl import RTL_LANGS

from weblate.checks.format import BaseFormatCheck
from weblate.checks.models import CHECKS
from weblate.lang import data
from weblate.lang.data import BASIC_LANGUAGES, FORMULA_WITH_ZERO
from weblate.logger import LOGGER
from weblate.trans.defines import LANGUAGE_CODE_LENGTH, LANGUAGE_NAME_LENGTH
from weblate.trans.mixins import CacheKeyMixin
from weblate.trans.util import sort_objects, sort_unicode
from weblate.utils.html import format_html_join_comma, list_to_tuples
from weblate.utils.state import STATE_TRANSLATED
from weblate.utils.validators import (
    iter_plural_formula_examples,
    iter_plural_formula_validation_numbers,
    validate_plural_formula,
    validate_plural_formula_range,
)

from . import defaults

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.utils.safestring import SafeString
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.fonts.models import FontOverride
    from weblate.trans.models import Project, Unit
    from weblate.trans.models.unit import UnitQuerySet
    from weblate.trans.models.workflow import WorkflowSetting

PLURAL_RE = re.compile(
    r"\s*nplurals\s*=\s*([0-9]+)\s*;\s*plural\s*=\s*([()n0-9!=|&<>+*/%\s?:-]+)"
)
PLURAL_COUNT_MAX = 10
PLURAL_EXAMPLE_LIMIT = 11
PLURAL_EXAMPLE_MAGNITUDES = (100, 1000, 10000, 100000, 1000000)
COPY_RE = re.compile(r"\([0-9]+\)")
KNOWN_SUFFIXES = {"hant", "hans", "latn", "cyrl", "shaw"}
GENERATED_SUFFIX = "(generated)"
LANGUAGE_CODE_RE = r"^[A-Za-z0-9]+(?:[-_@][A-Za-z0-9]+)*\Z"
validate_language_code = RegexValidator(
    regex=LANGUAGE_CODE_RE,
    message=gettext_lazy("Enter a valid language code."),
)
LANGUAGE_IN_USE_MESSAGE = gettext_lazy(
    "Remove the language from components and settings before deleting it."
)


def get_plural_type(base_code: str, plural_formula: str) -> int:
    """Get correct plural type for language."""
    # Remove not needed parenthesis
    if plural_formula[-1] == ";":
        plural_formula = plural_formula[:-1]

    # No plural
    if plural_formula == "0":
        return data.PLURAL_NONE

    # Remove whitespace
    formula = plural_formula.replace(" ", "")

    # Standard plural formulas
    for mapping in data.PLURAL_MAPPINGS:
        if formula in mapping[0]:
            return mapping[1]

    # Arabic special case
    if base_code == "ar":
        return data.PLURAL_ARABIC

    # Log error in case of unknown mapping
    LOGGER.error("Can not guess type of plural for %s: %s", base_code, plural_formula)

    # Try to calculate based on formula
    for formulas, plural in data.PLURAL_MAPPINGS:
        for data_formula in formulas:
            if is_same_plural(-1, plural_formula, -1, data_formula):
                return plural

    return data.PLURAL_UNKNOWN


def is_same_plural(
    our_number: int,
    our_formula: str,
    number: int,
    formula: str,
    our_function: Callable | None = None,
    plural_function: Callable | None = None,
) -> bool:
    if our_function is None:
        try:
            our_function = c2py(our_formula)
        except ValueError:
            return False

    if plural_function is None:
        try:
            plural_function = c2py(formula)
        except ValueError:
            return False

    if number not in {-1, our_number}:
        return False
    if formula == our_formula:
        return True
    # Compare formula results
    # It would be better to compare formulas,
    # but this was easier to implement and the performance
    # is still okay.
    return all(
        our_function(i) == plural_function(i)
        for i in chain(range(-10, 200), [1000, 10000, 100000, 1000000, 10000000])
    )


def get_default_lang() -> int:
    """Return object ID for English language."""
    try:
        return Language.objects.default_language.id
    except (Language.DoesNotExist, OperationalError):
        return -1


class LanguageQuerySet(models.QuerySet["Language", "Language"]):
    _CACHE_COMPLETE_KEY = "complete"

    @staticmethod
    def _cache_result_key(code: str) -> str:
        return f"result:{code}"

    @staticmethod
    def _cache_exact_key(code: str) -> str:
        return f"code:{code}"

    @staticmethod
    def _cache_iexact_key(code: str) -> str:
        return f"iexact:{code.lower()}"

    @staticmethod
    def _cache_name_key(name: str) -> str:
        return f"name:{name.lower()}"

    def build_fuzzy_get_cache(self) -> dict[str, Language | str]:
        cache: dict[str, Language | str] = {self._CACHE_COMPLETE_KEY: ""}
        lowered: dict[str, list[Language]] = defaultdict(list)
        names: dict[str, list[Language]] = defaultdict(list)

        for language in self.iterator():
            cache[self._cache_exact_key(language.code)] = language
            lowered[language.code.lower()].append(language)
            if language.code in data.NO_CODE_LANGUAGES:
                names[language.name.lower()].append(language)

        for key, languages in lowered.items():
            if len(languages) == 1:
                cache[self._cache_iexact_key(key)] = languages[0]
        for key, languages in names.items():
            if len(languages) == 1:
                cache[self._cache_name_key(key)] = languages[0]

        return cache

    @staticmethod
    def _cache_get(
        cache: dict[str, Language | str] | None, key: str
    ) -> Language | str | None:
        if cache is None:
            return None
        return cache.get(key)

    def try_get(self, *args, **kwargs):
        """Try to get language by code."""
        result = self.filter(*args, **kwargs)[:2]
        if len(result) != 1:
            return None
        return result[0]

    @staticmethod
    def parse_lang_country(code):
        """Parse language and country from locale code."""
        # Parse private use subtag
        subtag_pos = code.find("-x-")
        if subtag_pos != -1:
            subtag = code[subtag_pos:]
            code = code[:subtag_pos]
        else:
            subtag = ""
        # Parse the string
        if "-" in code:
            lang, country = code.split("-", 1)
            # Android regional locales
            if len(country) > 2 and country[0] == "r":
                country = country[1:]
        elif "_" in code:
            lang, country = code.split("_", 1)
        elif "+" in code:
            lang, country = code.split("+", 1)
        else:
            lang = code
            country = None

        return lang, country, subtag

    @staticmethod
    def sanitize_code(code):
        """Language code sanitization."""
        # Strip b+ prefix from Android
        code = code.removeprefix("b+")

        # Replace -r from Android by _
        if len(code) == 6 and "-r" in code:
            code = code.replace("-r", "_")

        # Handle duplicate language files for example "cs (2)"
        code = COPY_RE.sub("", code)

        # Remove some unwanted characters
        code = code.replace(" ", "").replace("(", "").replace(")", "")

        # Strip leading and trailing .
        return code.strip(".")

    def aliases_get(
        self,
        code: str,
        expanded_code: str | None = None,
        cache: dict[str, Language | str] | None = None,
    ) -> Language | None:
        code = code.lower()
        # Normalize script suffix
        code = code.replace("_latin", "@latin").replace("_cyrillic", "@cyrillic")
        codes = [code]
        codes.extend(
            code.replace(replacement, "_")
            for replacement in ("+", "-", "-r", "_r")
            if replacement in code
        )
        if expanded_code and expanded_code != code:
            codes.append(expanded_code)

        # Lookup in aliases
        for newcode in codes:
            if newcode in ALIASES:
                testcode = ALIASES[newcode]
                ret = self._cache_get(cache, self._cache_exact_key(testcode))
                if not isinstance(ret, Language) and self._CACHE_COMPLETE_KEY not in (
                    cache or {}
                ):
                    ret = self.try_get(code=testcode)
                if ret is not None:
                    return ret

        # Alias language code only
        for newcode in codes:
            language, _sep, country = newcode.partition("_")
            if (
                country
                and len(language) > 2
                and language in ALIASES
                and "_" not in ALIASES[language]
            ):
                testcode = f"{ALIASES[language]}_{country}"
                ret = self.fuzzy_get_strict(code=testcode, cache=cache)
                if ret is not None:
                    return ret

        return None

    @staticmethod
    def get_expanded_code(code: str) -> str | None:
        if len(code) != 4:
            return None
        return f"{code[:2]}_{code[2:]}".lower()

    @classmethod
    def normalize_variant_code(cls, code: str) -> tuple[str, str]:
        lang, country, subtags = cls.parse_lang_country(code)

        if country is not None:
            if "@" in country:
                region, variant = country.split("@", 1)
                country = f"{region.upper()}@{variant.lower()}"
            elif "_" in country:
                region, variant = country.split("_", 1)
                country = f"{region.upper()}@{variant.lower()}"
            elif country in KNOWN_SUFFIXES:
                country = country.title()
            else:
                country = country.upper()
            newcode = f"{lang.lower()}_{country}"
        else:
            newcode = lang.lower()

        if subtags:
            newcode += subtags
        return lang, newcode

    def fuzzy_get_strict(
        self, code: str, cache: dict[str, Language | str] | None = None
    ) -> Language | None:
        result = self.fuzzy_get(code, cache=cache)
        if isinstance(result, str):
            return None
        return result

    def fuzzy_get(
        self, code: str, cache: dict[str, Language | str] | None = None
    ) -> Language | str:
        """
        Get matching language for code.

        The code does not have to be exactly the same (cs_CZ is treated the same as
        cs-CZ) or returns None.

        It also handles Android special naming of regional locales like pt-rBR.
        """
        result = self._cache_get(cache, self._cache_result_key(code))
        if result is not None:
            return result

        code = self.sanitize_code(code)
        result = self._cache_get(cache, self._cache_result_key(code))
        if result is not None:
            return result

        expanded_code = self.get_expanded_code(code)
        result = self._fuzzy_get_cached(code, expanded_code, cache)
        if isinstance(result, Language):
            if cache is not None:
                cache[self._cache_result_key(code)] = result
            return result
        if cache is not None and self._CACHE_COMPLETE_KEY in cache:
            return self.normalize_variant_code(code)[1]

        lookups = [
            # First try getting language as is (case-sensitive)
            Q(code=code),
            # Then try getting language as is (case-insensitive)
            Q(code__iexact=code),
            # Replace dash with underscore (for things as zh_Hant)
            Q(code__iexact=code.replace("-", "_")),
            # Replace plus with underscore (for things as zh+Hant+HK on Android)
            Q(code__iexact=code.replace("+", "_")),
        ]

        if expanded_code is not None:
            lookups.append(Q(code__iexact=expanded_code))
        result = self._fuzzy_get_uncached(code, expanded_code, lookups, cache=cache)
        if cache is not None:
            cache[self._cache_result_key(code)] = result
        return result

    def _fuzzy_get_cached(
        self,
        code: str,
        expanded_code: str | None,
        cache: dict[str, Language | str] | None,
    ) -> Language | None:
        if cache is None:
            return None

        direct_candidates = [
            self._cache_exact_key(code),
            self._cache_iexact_key(code),
            self._cache_iexact_key(code.replace("-", "_")),
            self._cache_iexact_key(code.replace("+", "_")),
        ]
        if expanded_code is not None:
            direct_candidates.append(self._cache_iexact_key(expanded_code))

        for key in direct_candidates:
            ret = self._cache_get(cache, key)
            if isinstance(ret, Language):
                return ret

        ret = self.aliases_get(code, expanded_code, cache=cache)
        if ret is not None:
            return ret

        lang, newcode = self.normalize_variant_code(code)
        ret = self._cache_get(cache, self._cache_iexact_key(newcode))
        if isinstance(ret, Language):
            return ret

        if settings.SIMPLIFY_LANGUAGES:
            ret = self._fuzzy_get_simplified_cached(lang, newcode, expanded_code, cache)
            if ret is not None:
                return ret

        ret = self._cache_get(cache, self._cache_name_key(code))
        if isinstance(ret, Language):
            return ret

        return None

    def _fuzzy_get_uncached(
        self,
        code: str,
        expanded_code: str | None,
        lookups: list[Q],
        cache: dict[str, Language | str] | None = None,
    ) -> Language | str:
        for lookup in lookups:
            ret = self.try_get(lookup)
            if ret is not None:
                return ret

        ret = self.aliases_get(code, expanded_code, cache=cache)
        if ret is not None:
            return ret

        lang, newcode = self.normalize_variant_code(code)

        ret = self.try_get(code__iexact=newcode)
        if ret is not None:
            return ret

        if settings.SIMPLIFY_LANGUAGES:
            ret = self._fuzzy_get_simplified(lang, newcode, expanded_code)
            if ret is not None:
                return ret

        ret = self.try_get(Q(name__iexact=code) & Q(code__in=data.NO_CODE_LANGUAGES))
        if ret is not None:
            return ret

        return newcode

    def _fuzzy_get_simplified(
        self, lang: str, newcode: str, expanded_code: str | None
    ) -> Language | None:
        if newcode.lower() in DEFAULT_LANGS:
            return self.try_get(code=lang.lower())
        if expanded_code is not None and expanded_code in DEFAULT_LANGS:
            return self.try_get(code=expanded_code[:2])
        return None

    def _fuzzy_get_simplified_cached(
        self,
        lang: str,
        newcode: str,
        expanded_code: str | None,
        cache: dict[str, Language | str],
    ) -> Language | None:
        if newcode.lower() in DEFAULT_LANGS:
            ret = self._cache_get(cache, self._cache_exact_key(lang.lower()))
            if isinstance(ret, Language):
                return ret
        if expanded_code is not None and expanded_code in DEFAULT_LANGS:
            ret = self._cache_get(cache, self._cache_exact_key(expanded_code[:2]))
            if isinstance(ret, Language):
                return ret
        return None

    def auto_get_or_create(
        self,
        code: str,
        create: bool = True,
        languages_cache: dict[str, Language] | None = None,
    ) -> Language:
        """Try to get language using fuzzy_get and create it if that fails."""
        if languages_cache is not None and code in languages_cache:
            return languages_cache[code]

        ret = self.fuzzy_get(code)
        if isinstance(ret, Language):
            if languages_cache is not None:
                languages_cache[code] = ret
            return ret

        # Create new one
        language = self.auto_create(ret, create)
        if languages_cache is not None:
            languages_cache[code] = language
        return language

    def auto_create(
        self,
        code: str,
        create: bool = True,
        cache: dict[str, Language | str] | None = None,
    ) -> Language:
        """
        Automatically create new language.

        It is based on code and best guess of parameters.
        """
        Language._meta.get_field("code").clean(code, None)  # ruff: ignore[private-member-access]

        # Create standard language
        name = f"{code} {GENERATED_SUFFIX}"
        if create:
            lang = self.get_or_create(code=code, defaults={"name": name})[0]
        else:
            lang = Language(code=code, name=name)

        baselang = None

        # Check for different variant
        if baselang is None and "@" in code:
            parts = code.split("@")
            baselang = self.fuzzy_get_strict(code=parts[0], cache=cache)

        # Check for different country
        if baselang is None and ("_" in code or "-" in code):
            parts = code.replace("-", "_").split("_")
            baselang = self.fuzzy_get_strict(code=parts[0], cache=cache)

        if baselang is not None:
            lang.name = baselang.name
            lang.direction = baselang.direction
            if create:
                lang.save()
                baseplural = baselang.plural
                lang.plural_set.create(
                    source=Plural.SOURCE_DEFAULT,
                    number=baseplural.number,
                    formula=baseplural.formula,
                )
        elif create:
            lang.plural_set.create(
                source=Plural.SOURCE_DEFAULT, number=2, formula="n != 1"
            )

        return lang

    def have_translation(self):
        """Return list of languages which have at least one translation."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import (
            Translation,
        )

        return self.filter(Exists(Translation.objects.filter(language=OuterRef("pk"))))

    def order(self):
        return self.order_by("name")

    def order_translated(self):
        return sort_objects(self)

    def get_by_code(
        self,
        code: str,
        cache: dict[str, Language | str],
        langmap: dict[str, str] | None = None,
    ) -> Language:
        """
        Get language by code.

        Cached and aliases aware getter.

        The cache comes from build_fuzzy_get_cache(), so that neither known
        nor unknown codes query the database.
        """
        if langmap and code in langmap:
            language = self.fuzzy_get_strict(code=langmap[code], cache=cache)
        else:
            language = self.fuzzy_get_strict(code=code, cache=cache)
        if language is None:
            raise Language.DoesNotExist(code)
        return language

    def as_choices(self, use_code: bool = True, user: User | None = None):
        if user is not None:
            key = user.profile.get_translation_orderer(request=None)
        else:
            key = str

        languages = sort_unicode(self, key)
        return (
            (
                language.code if use_code else language.pk,
                f"{gettext(language.name)} ({language.code})",
            )
            for language in languages
        )

    def get(self, *args, **kwargs):
        """Get language with caching of default language."""
        if not args and not kwargs.pop("skip_cache", False):
            default = Language.objects.default_language
            if kwargs in (
                {"code": settings.DEFAULT_LANGUAGE},
                {"pk": default.pk},
                {"id": default.id},
            ):
                return default
        return super().get(*args, **kwargs)

    def get_request_language(self, request: AuthenticatedHttpRequest):
        """
        Guess user language from an HTTP request.

        Accept-Language HTTP header, for most browser it consists of browser
        language with higher rank and OS language with lower rank so it still
        might be usable guess.
        """
        accept = request.headers.get("accept-language", "")
        for accept_lang, _unused in parse_accept_lang_header(accept):
            if accept_lang == "en":
                continue
            language = self.try_get(code__iexact=accept_lang)
            if language is None:
                language = self.try_get(code__iexact=accept_lang.replace("-", "_"))
            if language is None:
                language = self.aliases_get(accept_lang)
            if language is not None:
                return language
        return None

    def search(self, query: str):
        return self.filter(Q(name__icontains=query) | Q(code__icontains=query))

    def prefetch(self) -> Self:
        return self.prefetch_related("plural_set")

    def get_addable_codes(self) -> list[str]:
        codes = BASIC_LANGUAGES
        if settings.BASIC_LANGUAGES is not None:
            codes = settings.BASIC_LANGUAGES
        return list(codes)

    def get_allowed_add_language_ids(
        self, project: Project, language_ids: Iterable[int]
    ) -> set[int]:
        from weblate.trans.models import (  # ruff: ignore[import-outside-top-level]
            Component,
            Translation,
        )

        candidate_language_ids = set(language_ids)
        if not candidate_language_ids:
            return set()

        allowed_language_ids = set(
            self.filter(
                id__in=candidate_language_ids,
                code__in=self.get_addable_codes(),
            ).values_list("id", flat=True)
        )
        remaining_language_ids = candidate_language_ids - allowed_language_ids
        if not remaining_language_ids:
            return allowed_language_ids

        allowed_language_ids.update(
            Component.objects.filter(
                project=project,
                source_language_id__in=remaining_language_ids,
            )
            .values_list("source_language_id", flat=True)
            .distinct()
        )
        allowed_language_ids.update(
            Translation.objects.filter(
                component__project=project,
                language_id__in=remaining_language_ids,
            )
            .values_list("language_id", flat=True)
            .distinct()
        )
        return allowed_language_ids

    def filter_for_add(self, project: Project) -> Self:
        return self.filter(
            # Include basic languages
            Q(code__in=self.get_addable_codes())
            # Include source languages in a project
            | Q(component__project=project)
            # Include translations in a project
            | Q(translation__component__project=project)
        ).distinct()


def dummy_logger(message: str) -> None:
    return


class LanguageManager(models.Manager.from_queryset(LanguageQuerySet)):
    use_in_migrations = True

    def flush_object_cache(self) -> None:
        if "default_language" in self.__dict__:
            del self.__dict__["default_language"]

    @cached_property
    def default_language(self):
        """Return English language object."""
        return self.get(code=settings.DEFAULT_LANGUAGE, skip_cache=True)

    def setup(  # ruff: ignore[complex-structure]
        self,
        *,
        update: bool,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        """
        Create basic set of languages.

        It is based on languages defined in the languages-data repo.
        """
        # ruff: ignore[import-outside-top-level]
        from weblate_language_data.languages import (
            LANGUAGES,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate_language_data.population import (
            POPULATION,
        )

        if logger is None:
            logger = dummy_logger

        # Invalidate cache, we might change languages
        self.flush_object_cache()
        # Fetch existing plurals and languages
        languages: dict[str, Language] = {}
        plurals: dict[str, dict[int, list[Plural]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for plural in Plural.objects.prefetch_related("language").iterator(
            chunk_size=1000
        ):
            language = plural.language
            plurals[language.code][plural.source].append(plural)
            languages[language.code] = language

        # Create Weblate languages
        for code, name, nplurals, plural_formula in LANGUAGES:
            population = POPULATION[code]

            if code in languages:
                lang = languages[code]
            else:
                languages[code] = lang = self.create(
                    code=code, name=name, population=population
                )
                logger(f"Created language {code}")

            direction = lang.guess_direction()
            # Should we update existing?
            if update and (
                lang.name != name
                or lang.direction != direction
                or lang.population != population
            ):
                lang.name = name
                lang.direction = direction
                lang.population = population
                logger(f"Updated language {code}")
                lang.save()

            plural_data = {
                "number": nplurals,
                "formula": plural_formula,
            }

            if Plural.SOURCE_DEFAULT in plurals[code]:
                plural = plurals[code][Plural.SOURCE_DEFAULT][0]
                modified = False
                for item, value in plural_data.items():
                    if getattr(plural, item) != value:
                        modified = True
                        setattr(plural, item, value)
                if modified:
                    logger(
                        f"Updated default plural {plural_formula} for language {code}"
                    )
                    plural.save()
            else:
                plural = lang.plural_set.create(
                    source=Plural.SOURCE_DEFAULT, language=lang, **plural_data
                )
                plurals[code][Plural.SOURCE_DEFAULT].append(plural)
                logger(f"Created default plural {plural_formula} for language {code}")

        # Create addditiona plurals
        extra_plurals: tuple[tuple[int, tuple[str, StrOrPromise, int, str]], ...] = (
            (Plural.SOURCE_GETTEXT, EXTRAPLURALS),
            (Plural.SOURCE_CLDR, CLDRPLURALS),
            (Plural.SOURCE_QT, QTPLURALS),
        )
        for source, definitions in extra_plurals:
            extra_languages: set[str] = set(languages.keys()) - {
                code for code, _unused, _nplurals, _plural_formula in definitions
            }
            for plural_code, _name, nplurals, plural_formula in definitions:
                # Apply to child languages accordingly if created by get_by_preference
                language_codes = [plural_code]
                if source != Plural.SOURCE_GETTEXT:
                    language_codes.extend(
                        extra_lang
                        for extra_lang in extra_languages
                        if extra_lang.startswith((f"{plural_code}-", f"{plural_code}_"))
                    )

                for code in language_codes:
                    lang = languages[code]

                    for plural in plurals[code][source]:
                        try:
                            if plural.same_plural(nplurals, plural_formula):
                                break
                        except ValueError:
                            # Fall back to string compare if parsing failed
                            if (
                                plural.number == nplurals
                                and plural.formula == plural_formula
                            ):
                                break
                    else:
                        if code == plural_code or plurals[code][source]:
                            plural = lang.plural_set.create(
                                source=source,
                                number=nplurals,
                                formula=plural_formula,
                                type=get_plural_type(lang.base_code, plural_formula),
                            )
                            plurals[code][source].append(plural)
                            logger(
                                f"Created plural {plural_formula} for language {code}"
                            )

                    # CLDR and QT plurals should have just a single of them
                    if (
                        source != Plural.SOURCE_GETTEXT
                        and len(plurals[code][source]) > 1
                    ):
                        logger(
                            f"Removing extra {len(plurals[code][source]) - 1} plural(s) for language {code} ({source=})!"
                        )
                        for extra_plural in plurals[code][source]:
                            if extra_plural != plural:
                                extra_plural.translation_set.update(plural=plural)
                                extra_plural.delete()
                        plurals[code][source] = [plural]

        # Sync FORMULA_WITH_ZERO
        for code, language_plurals in plurals.items():
            if Plural.SOURCE_CLDR_ZERO in language_plurals:
                if Plural.SOURCE_CLDR in language_plurals:
                    cldr_plural = language_plurals[Plural.SOURCE_CLDR][0]
                else:
                    cldr_plural = language_plurals[Plural.SOURCE_DEFAULT][0]
                zero_plural = language_plurals[Plural.SOURCE_CLDR_ZERO][0]
                current_formula = FORMULA_WITH_ZERO[cldr_plural.formula]
                if zero_plural.formula != current_formula:
                    logger(f"Updating CLDR plural with zero for {code}")
                    zero_plural.formula = current_formula
                    zero_plural.number = cldr_plural.number + 1
                    zero_plural.save(update_fields=["formula", "number"])

        # Migrate content from aliased language to alias target
        weblate_data_lang_codes = {lang[0] for lang in LANGUAGES}
        alias_migrated = False
        removed_languages: list[str] = []
        for code, language in tuple(languages.items()):
            if (code.lower() in ALIASES) and (code not in weblate_data_lang_codes):
                alias_migrated = True
                alias_target = Language.objects.get(code=ALIASES[code.lower()])
                self.move_language(language, alias_target, logger)

                # delete alias language if blank
                if language.has_no_children():
                    logger(f"Removing {language}")
                    language.delete()
                    removed_languages.append(code)
                else:
                    logger(
                        f"Skipping removal of {language} due to existing child objects"
                    )

        for code in removed_languages:
            languages.pop(code, None)
            plurals.pop(code, None)

        # Alias migration can create target plurals that were not part of the
        # initial cache snapshot, so use a live scan in that case.
        if alias_migrated:
            self._fixup_plural_types(logger)
        else:
            self._fixup_plural_types(logger, plurals)

    @transaction.atomic
    def move_language(
        self,
        source: Language,
        target: Language,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        from weblate.trans.models.source import source_project_gate  # ruff: ignore[import-outside-top-level]

        projects = set(
            source.translation_set.values_list("component__project_id", flat=True)
        )
        projects.update(source.component_set.values_list("project_id", flat=True))
        projects.update(
            source.source_workflow_settings.exclude(project=None).values_list(
                "project_id", flat=True
            )
        )
        projects.update(
            source.workflowsetting_set.exclude(project=None).values_list(
                "project_id", flat=True
            )
        )
        with source_project_gate(projects, using=self.db, exclusive=True):
            self._move_language(source, target, logger)

    @transaction.atomic
    def _move_language(
        self,
        source: Language,
        target: Language,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        """Migrate all content unless translations or settings conflict."""
        logger = logger or dummy_logger
        if source.pk == target.pk:
            return

        conflict = source.translation_set.filter(
            component__translation__language=target
        ).first()
        if conflict is not None:
            logger(
                f"Skipping language move {source.code} to {target.code}: translation already exists for {conflict.component}"
            )
            return

        settings_move = self._prepare_language_settings_move(source, target, logger)
        if settings_move is None:
            return
        settings_to_move, duplicate_settings = settings_move

        affected_projects: set[int | None] = set(
            source.component_set.values_list("project_id", flat=True)
        )
        for translation in source.translation_set.iterator():
            affected_projects.add(translation.component.project_id)
            translation.language = target
            translation.save()
        source.announcement_set.update(language=target)

        for profile in source.profile_set.iterator():
            profile.languages.remove(source)
            profile.languages.add(target)

        for profile in source.secondary_profile_set.iterator():
            profile.secondary_languages.remove(source)
            profile.secondary_languages.add(target)

        source.change_set.update(language=target)

        source.component_set.update(source_language=target)
        source.workspace_secondary_languages.update(secondary_language=target)
        source.project_secondary_languages.update(secondary_language=target)
        source.category_secondary_languages.update(secondary_language=target)
        source.component_secondary_languages.update(secondary_language=target)
        for group in source.group_set.iterator():
            group.languages.remove(source)
            group.languages.add(target)

        for membership in source.teammembership_set.iterator():
            membership.limit_languages.add(target)
            membership.limit_languages.remove(source)
        for invitation in source.invitation_set.iterator():
            invitation.limit_languages.add(target)
            invitation.limit_languages.remove(source)

        from weblate.machinery.models import move_target_language_limits  # ruff: ignore[import-outside-top-level]

        move_target_language_limits(source.code, target.code, using=self.db)

        for setting in duplicate_settings:
            setting.delete()
        for setting in settings_to_move:
            setting.language = target
            setting.save()

        for plural in source.plural_set.iterator():
            # Zero plurals are shared per language even when their formulas differ.
            formulas = target.plural_set.filter(
                Q(source=Plural.SOURCE_CLDR_ZERO) | Q(formula=plural.formula),
                source=plural.source,
            )
            try:
                # Use matching plural if it exists
                new_plural = formulas[0]
            except IndexError:
                # Create new plural based on current one
                new_plural = target.plural_set.create(
                    source=plural.source,
                    number=plural.number,
                    formula=plural.formula,
                    type=plural.type,
                )
                plural.save()

            # Migrate all moved translations to the new plural
            plural.translation_set.filter(language=target).update(plural=new_plural)

        source.memory_source_set.update(source_language=target)
        source.memory_target_set.update(target_language=target)

        # Save individually to validate the resulting dependency graph and reconcile
        # units after both translation languages and plural forms have been moved.
        from weblate.trans.models.source import reconcile_project_parents  # ruff: ignore[import-outside-top-level]

        for workflow in source.source_workflow_settings.select_related("project"):
            affected_projects.add(workflow.project_id)
            workflow.source_language = (
                None if workflow.language_id == target.pk else target
            )
            workflow.save(update_fields=["source_language"])
        for project_id in affected_projects:
            reconcile_project_parents(project_id, force=True)

    def _prepare_language_settings_move(
        self,
        source: Language,
        target: Language,
        logger: Callable[[str], None],
    ) -> (
        tuple[
            list[WorkflowSetting | FontOverride], list[WorkflowSetting | FontOverride]
        ]
        | None
    ):
        """Check scoped settings before moving or consolidating any records."""
        from weblate.trans.models.workflow import WorkflowSetting  # ruff: ignore[import-outside-top-level]

        settings_to_move: list[WorkflowSetting | FontOverride] = []
        duplicate_settings: list[WorkflowSetting | FontOverride] = []
        for queryset, scope in (
            (source.workflowsetting_set.all(), "project_id"),
            (source.fontoverride_set.all(), "group_id"),
        ):
            seen = {}
            model = queryset.model
            # Django exposes its public model metadata through _meta.
            fields = [
                field.attname
                for field in model._meta.concrete_fields  # ruff: ignore[private-member-access]
                if not field.primary_key and field.name != "language"
            ]
            for setting in model.objects.filter(language=target):
                seen[getattr(setting, scope)] = tuple(
                    getattr(setting, field) for field in fields
                )
            for setting in queryset:
                if (
                    isinstance(setting, WorkflowSetting)
                    and setting.source_language_id == target.pk
                ):
                    # Moving a child onto its source collapses the dependency.
                    setting.source_language = None
                key = getattr(setting, scope)
                values = tuple(getattr(setting, field) for field in fields)
                if key in seen:
                    if seen[key] != values:
                        label = model._meta.label  # ruff: ignore[private-member-access]
                        logger(
                            f"Skipping language move {source.code} to {target.code}: conflicting {label} ({scope}={key})"
                        )
                        return None
                    duplicate_settings.append(setting)
                else:
                    seen[key] = values
                    settings_to_move.append(setting)
        return settings_to_move, duplicate_settings

    def _fixup_plural_types(
        self,
        logger: Callable[[str], None],
        plurals: dict[str, dict[int, list[Plural]]] | None = None,
    ) -> None:
        """Fix plural types as they were changed in Weblate codebase."""
        candidates: Iterable[Plural]
        if plurals is None:
            if Plural.objects.filter(type=data.PLURAL_ONE_FEW_MANY).exists():
                return
            candidates = Plural.objects.filter(
                type=data.PLURAL_ONE_FEW_OTHER
            ).select_related("language")
        else:
            known_plurals = tuple(
                plural
                for language_plurals in plurals.values()
                for source_plurals in language_plurals.values()
                for plural in source_plurals
            )
            if any(plural.type == data.PLURAL_ONE_FEW_MANY for plural in known_plurals):
                return
            candidates = (
                plural
                for plural in known_plurals
                if plural.type == data.PLURAL_ONE_FEW_OTHER
            )

        for plural in candidates:
            language = plural.language
            newtype = get_plural_type(language.base_code, plural.formula)
            if newtype == data.PLURAL_UNKNOWN:
                msg = f"Invalid plural type of {plural.formula}"
                raise ValueError(msg)
            if newtype != plural.type:
                plural.type = newtype
                plural.save(update_fields=["type"])
                logger(f"Updated type of {plural.formula} for language {language.code}")


def setup_lang(sender, **kwargs) -> None:
    """Create basic set of languages on database migration."""
    if settings.UPDATE_LANGUAGES:
        with transaction.atomic():
            Language.objects.setup(update=True)


class Language(models.Model, CacheKeyMixin):
    code = models.CharField(
        max_length=LANGUAGE_CODE_LENGTH,
        unique=True,
        validators=[validate_language_code],
        verbose_name=gettext_lazy("Language code"),
    )
    name = models.CharField(
        max_length=LANGUAGE_NAME_LENGTH, verbose_name=gettext_lazy("Language name")
    )
    direction = models.CharField(
        verbose_name=gettext_lazy("Text direction"),
        max_length=3,
        default="",
        choices=(
            ("", gettext_lazy("Automatically detect text direction")),
            ("ltr", gettext_lazy("Left to right")),
            ("rtl", gettext_lazy("Right to left")),
        ),
    )
    population = models.BigIntegerField(
        gettext_lazy("Number of speakers"),
        help_text=gettext_lazy("Number of people speaking this language."),
        default=0,
    )

    objects = LanguageManager()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Language"
        verbose_name_plural = "Languages"
        # Use own manager to utilize caching of English
        base_manager_name = "objects"

    def __str__(self) -> str:
        return self.format_full_name(self.get_localized_name())

    def __init__(self, *args, **kwargs) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.stats import (
            LanguageStats,
        )

        super().__init__(*args, **kwargs)
        self.stats = LanguageStats(self)

    def save(self, *args, **kwargs):
        """Set default direction for language."""
        if not self.direction:
            self.direction = self.guess_direction()
        return super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return reverse("show_language", kwargs={"lang": self.code})

    def get_url_path(self) -> tuple[str, ...]:
        return ("-", "-", self.code)

    def get_name(self):
        """Not localized version of __str__."""
        return self.format_full_name(self.name)

    def format_full_name(self, name: str):
        if self.show_language_code:
            return f"{name} ({self.code})"
        return name

    def get_localized_name(self):
        if self.name.endswith(GENERATED_SUFFIX):
            return self.name
        name = gettext(self.name)
        return f"{name[0].title()}{name[1:]}"

    def guess_direction(self) -> str:
        if self.base_code in RTL_LANGS or self.code in RTL_LANGS:
            return "rtl"
        return "ltr"

    @property
    def show_language_code(self) -> bool:
        return self.code not in data.NO_CODE_LANGUAGES

    def get_html(self):
        """
        Return html attributes for markup in this language.

        Includes language and direction HTML.
        """
        return format_html('lang="{}" dir="{}"', self.code, self.direction)

    @cached_property
    def base_code(self) -> str:
        return self.code.replace("_", "-").split("-", 1)[0]

    def uses_whitespace(self) -> bool:
        return self.base_code not in data.NO_SPACE_LANGUAGES

    @cached_property
    def plural(self):
        if not self.pk:
            # Not yet saved, used in tests
            return Plural(language=self)
        # Filter in Python if query is cached
        if self.plural_set.all()._result_cache is not None:  # ruff: ignore[private-member-access]
            for plural in self.plural_set.all():
                if plural.source == Plural.SOURCE_DEFAULT:
                    return plural
        return self.plural_set.filter(source=Plural.SOURCE_DEFAULT)[0]

    def get_aliases_names(self) -> list[str]:
        aliases: list[str] = [
            alias for alias, codename in ALIASES.items() if codename == self.code
        ]
        if settings.SIMPLIFY_LANGUAGES:
            aliases.extend(
                default_lang
                for default_lang in DEFAULT_LANGS
                if default_lang.startswith(f"{self.code}_")
            )
        return sorted(aliases)

    def is_base(self, vals: set[str]) -> bool:
        """Detect whether language is in given list, ignores variants."""
        return self.base_code in vals

    def is_cjk(self) -> bool:
        """Detect whether language is CJK, ignores variants."""
        return self.is_base({"ja", "zh", "ko"})

    def is_case_sensitive(self) -> bool:
        """Detect whether language is case sensitive."""
        return (
            self.code not in CASE_INSENSITIVE_LANGS
            and self.base_code not in CASE_INSENSITIVE_LANGS
        )

    def get_case_sensitivity_display(self) -> StrOrPromise:
        if self.is_case_sensitive():
            return gettext("Case-sensitive")
        return gettext("Case-insensitive")

    def has_no_children(self) -> bool:
        """
        Check if language has no child objects.

        Can be used to determine if language can be safely deleted.
        """
        # translations are most likely objects to exist for a language
        if self.translation_set.exists():
            return False

        # Collect all objects that will be deleted along with the current instance.
        # This can be expensive as it fetches all the objects from the database.
        collector = NestedObjects(self.__class__.objects.db)
        collector.collect([self])
        if collector.protected:
            return False

        for nodes in collector.edges.values():
            for node in nodes:
                if isinstance(node, Language) and node == self:
                    continue
                if isinstance(node, Plural) and node.language == self:
                    continue
                return False
        return True


class PluralQuerySet(models.QuerySet["Plural", "Plural"]):
    def order(self):
        return self.order_by("source")

    def get_by_preference(
        self, language: Language, plural_preference: tuple[int, ...]
    ) -> Plural | None:
        plural = self.find_by_preference(language, plural_preference)
        if plural is None:
            return None
        return plural.for_language(language)

    def find_by_preference(
        self, language: Language, plural_preference: tuple[int, ...]
    ) -> Plural | None:
        """Find a local or inherited definition without creating a plural."""
        local_rules = self.filter(source__in=plural_preference)
        inherited_rules = Plural.objects.filter(
            language__code=language.base_code, source__in=plural_preference
        )
        for source in plural_preference:
            for plural in local_rules:
                if plural.source == source:
                    return plural
            if language.base_code != language.code:
                for inherited in inherited_rules:
                    if inherited.source == source:
                        return inherited
        return None


def _plural_example_ranges(counts: list[int]) -> list[tuple[int, int]]:
    """Group sorted, distinct sample counts into inclusive ranges."""
    ranges: list[tuple[int, int]] = []
    for count in counts:
        if ranges and count == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], count)
        else:
            ranges.append((count, count))
    return ranges


def _select_plural_example_ranges(counts: list[int]) -> list[tuple[int, int]]:
    ranges = _plural_example_ranges(counts)
    if len(ranges) <= PLURAL_EXAMPLE_LIMIT:
        return ranges

    # Reserve space for samples at different magnitudes, even if the low
    # counts alone would fill the list.
    low_counts = counts[: bisect_left(counts, 100)]
    samples: set[tuple[int, int]] = set()
    for magnitude in PLURAL_EXAMPLE_MAGNITUDES:
        pos = bisect_left(counts, magnitude)
        if pos == len(counts) or counts[pos] >= magnitude + 100:
            continue
        count = counts[pos]
        if low_counts:
            samples.add((count, count))
        else:
            samples.add(next(span for span in ranges if span[0] <= count <= span[1]))

    if low_counts:
        primary = _plural_example_ranges(low_counts)[
            : PLURAL_EXAMPLE_LIMIT - len(samples)
        ]
    else:
        primary = [span for span in ranges if span not in samples][:3]
    return sorted(samples.union(primary))


class Plural(models.Model):
    PLURAL_CHOICES = (
        (
            data.PLURAL_NONE,
            pgettext_lazy("Plural type", "None"),
        ),
        (
            data.PLURAL_ONE_OTHER,
            pgettext_lazy("Plural type", "One/other"),
        ),
        (
            data.PLURAL_ONE_FEW_OTHER,
            pgettext_lazy("Plural type", "One/few/other"),
        ),
        (
            data.PLURAL_ARABIC,
            pgettext_lazy("Plural type", "Arabic languages"),
        ),
        (
            data.PLURAL_ZERO_ONE_OTHER,
            pgettext_lazy("Plural type", "Zero/one/other"),
        ),
        (
            data.PLURAL_ONE_TWO_OTHER,
            pgettext_lazy("Plural type", "One/two/other"),
        ),
        (
            data.PLURAL_ONE_OTHER_TWO,
            pgettext_lazy("Plural type", "One/other/two"),
        ),
        (
            data.PLURAL_ONE_TWO_FEW_OTHER,
            pgettext_lazy("Plural type", "One/two/few/other"),
        ),
        (
            data.PLURAL_OTHER_ONE_TWO_FEW,
            pgettext_lazy("Plural type", "Other/one/two/few"),
        ),
        (
            data.PLURAL_ONE_TWO_THREE_OTHER,
            pgettext_lazy("Plural type", "One/two/three/other"),
        ),
        (
            data.PLURAL_ONE_OTHER_ZERO,
            pgettext_lazy("Plural type", "One/other/zero"),
        ),
        (
            data.PLURAL_ONE_FEW_MANY_OTHER,
            pgettext_lazy("Plural type", "One/few/many/other"),
        ),
        (
            data.PLURAL_TWO_OTHER,
            pgettext_lazy("Plural type", "Two/other"),
        ),
        (
            data.PLURAL_ONE_TWO_FEW_MANY_OTHER,
            pgettext_lazy("Plural type", "One/two/few/many/other"),
        ),
        (
            data.PLURAL_ZERO_ONE_TWO_FEW_MANY_OTHER,
            pgettext_lazy("Plural type", "Zero/one/two/few/many/other"),
        ),
        (
            data.PLURAL_ZERO_OTHER,
            pgettext_lazy("Plural type", "Zero/other"),
        ),
        (
            data.PLURAL_ZERO_ONE_FEW_OTHER,
            pgettext_lazy("Plural type", "Zero/one/few/other"),
        ),
        (
            data.PLURAL_ZERO_ONE_TWO_FEW_OTHER,
            pgettext_lazy("Plural type", "Zero/one/two/few/other"),
        ),
        (
            data.PLURAL_ZERO_ONE_TWO_OTHER,
            pgettext_lazy("Plural type", "Zero/one/two/other"),
        ),
        (
            data.PLURAL_ZERO_ONE_FEW_MANY_OTHER,
            pgettext_lazy("Plural type", "Zero/one/few/many/other"),
        ),
        (
            data.PLURAL_ONE_MANY_OTHER,
            pgettext_lazy("Plural type", "One/many/other"),
        ),
        (
            data.PLURAL_ZERO_ONE_MANY_OTHER,
            pgettext_lazy("Plural type", "Zero/one/many/other"),
        ),
        (
            data.PLURAL_ONE_FEW_MANY,
            pgettext_lazy("Plural type", "One/few/many"),
        ),
        (
            data.PLURAL_ONE_ZERO_FEW_OTHER,
            pgettext_lazy("Plural type", "One/zero/few/other"),
        ),
        (
            data.PLURAL_UNKNOWN,
            pgettext_lazy("Plural type", "Unknown"),
        ),
    )
    SOURCE_DEFAULT = 0
    SOURCE_GETTEXT = 1
    SOURCE_MANUAL = 2
    SOURCE_CLDR_ZERO = 3
    SOURCE_CLDR = 4
    SOURCE_ANDROID = 5
    SOURCE_QT = 6
    source = models.SmallIntegerField(
        default=SOURCE_DEFAULT,
        verbose_name=gettext_lazy("Plural definition source"),
        choices=(
            (SOURCE_DEFAULT, gettext_lazy("Default plural")),
            (SOURCE_GETTEXT, gettext_lazy("gettext plural formula")),
            (SOURCE_CLDR_ZERO, gettext_lazy("CLDR plural with zero")),
            (SOURCE_CLDR, gettext_lazy("CLDR v38+ plural")),
            (SOURCE_ANDROID, gettext_lazy("Android plural")),
            (SOURCE_QT, gettext_lazy("Qt Linguist plural")),
            (SOURCE_MANUAL, gettext_lazy("Manually entered formula")),
        ),
    )
    number = models.SmallIntegerField(
        default=2,
        verbose_name=gettext_lazy("Number of plurals"),
        validators=[MinValueValidator(1), MaxValueValidator(PLURAL_COUNT_MAX)],
    )
    formula = models.TextField(
        default="n != 1",
        validators=[validate_plural_formula],
        blank=False,
        verbose_name=gettext_lazy("Plural formula"),
    )
    type = models.IntegerField(
        choices=PLURAL_CHOICES,
        default=data.PLURAL_UNKNOWN,
        verbose_name=gettext_lazy("Plural type"),
        editable=False,
    )
    language = models.ForeignKey(Language, on_delete=models.deletion.CASCADE)

    objects = PluralQuerySet.as_manager()

    class Meta:
        required_db_vendor = "postgresql"
        verbose_name = "Plural form"
        verbose_name_plural = "Plural forms"
        constraints = (
            models.UniqueConstraint(
                fields=("language",),
                condition=Q(source=3),
                name="lang_plural_unique_cldr_zero",
            ),
        )

    def __str__(self) -> str:
        return self.get_type_display()

    @transaction.atomic
    def save(self, *args, **kwargs) -> None:
        previous = None
        update_fields = kwargs.get("update_fields")
        if self.pk and (
            update_fields is None
            or {"number", "formula", "type"}.intersection(update_fields)
        ):
            previous = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("number", "formula", "type")
                .first()
            )
        self.type = get_plural_type(self.language.base_code, self.formula)
        if previous is None or previous == (self.number, self.formula, self.type):
            super().save(*args, **kwargs)
            return
        from weblate.trans.models.source import source_project_gate  # ruff: ignore[import-outside-top-level]

        projects = self.translation_set.values_list(
            "component__project_id", flat=True
        ).distinct()
        with source_project_gate(
            projects, using=self._state.db or "default", exclusive=True
        ):
            super().save(*args, **kwargs)
            self.reconcile_source_dependents()

    def get_absolute_url(self) -> str:
        return f"{reverse('show_language', kwargs={'lang': self.language.code})}#information"

    def for_language(self, language: Language) -> Plural:
        if self.language_id == language.pk:
            return self
        # Plural definitions other than zero-CLDR have no uniqueness constraint.
        # Serialize inheritance when concurrent imports materialize the same rule.
        with transaction.atomic():
            Language.objects.select_for_update(no_key=True).only("pk").get(
                pk=language.pk
            )
            return language.plural_set.get_or_create(
                source=self.source,
                number=self.number,
                formula=self.formula,
                type=self.type,
            )[0]

    def clean(self) -> None:
        super().clean()
        try:
            validate_plural_formula_range(
                self.number, self.formula, validate_formula=False
            )
        except ValidationError as error:
            raise ValidationError({"formula": error}) from error

    def reconcile_source_dependents(self) -> None:
        """Apply edited rules to custom sources, including canonical fallbacks."""
        from weblate.trans.models import Component, Unit  # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.source import reconcile_component_parents  # ruff: ignore[import-outside-top-level]

        components = Unit.objects.filter(
            Q(translation_parent__translation__plural=self)
            | Q(
                translation_parent__isnull=True,
                source_unit__translation__plural=self,
                details__translation_parent__applied__isnull=False,
            )
        ).values_list("translation__component_id", flat=True)
        for component in Component.objects.filter(pk__in=components).order_by("pk"):
            reconcile_component_parents(component)

    @cached_property
    def plural_form(self) -> str:
        return f"nplurals={self.number:d}; plural={self.formula};"

    @cached_property
    def plural_function(self):
        try:
            return c2py(self.formula or "0")
        except ValueError as error:
            msg = f"Could not compile formula {self.formula!r}: {error}"
            raise ValueError(msg) from error

    @cached_property
    def examples(self) -> dict[int, list[str]]:
        result: dict[int, list[str]] = defaultdict(list)
        func = self.plural_function
        for i in iter_plural_formula_examples():
            ret = func(i)  # pylint: disable=too-many-function-args
            if len(result[ret]) >= 10:
                continue
            result[ret].append(str(i))
        for example in result.values():
            if len(example) >= 10:
                example.append("…")
        return result

    @cached_property
    def display_examples(self) -> dict[int, list[str]]:
        """Return bounded examples for display, grouped into consecutive ranges."""
        counts: dict[int, list[int]] = defaultdict(list)
        function = self.plural_function
        numbers = set(iter_plural_formula_validation_numbers(self.formula))
        # Include enough examples to illustrate rules that match multiples of a million.
        numbers.update(range(3000000, 13000000, 1000000))
        for count in sorted(numbers):
            try:
                index = function(count)
            except ArithmeticError:
                # A saved formula may fail for a count outside its original validation set.
                continue
            if 0 <= index < self.number:
                counts[index].append(count)

        result = {}
        for index, matches in counts.items():
            ranges = _select_plural_example_ranges(matches)
            examples = [
                str(start) if start == end else f"{start}–{end}"
                for start, end in ranges
            ]
            if sum(end - start + 1 for start, end in ranges) < len(matches):
                examples.append("…")
            result[index] = examples
        return result

    @staticmethod
    def parse_plural_forms(plurals: str) -> tuple[int, str]:
        matches = PLURAL_RE.match(plurals)
        if matches is None:
            msg = "Could not parse plural forms"
            raise ValueError(msg)

        number = int(matches.group(1))
        if number <= 0:
            msg = "Plural number has to be greater than zero"
            raise ValueError(msg)
        if number > PLURAL_COUNT_MAX:
            msg = f"Plural number has to be at most {PLURAL_COUNT_MAX}"
            raise ValueError(msg)
        formula = matches.group(2)
        if not formula:
            formula = "0"
        try:
            validate_plural_formula_range(number, formula)
        except ValidationError as error:
            raise ValueError("; ".join(error.messages)) from error

        return number, formula

    def same_as(self, other):
        """Check whether the given plurals are equivalent."""
        return is_same_plural(
            self.number,
            self.formula,
            other.number,
            other.formula,
            our_function=self.plural_function,
            plural_function=other.plural_function,
        )

    def same_plural(self, number: int, formula: str):
        """Compare whether given plurals formula matches."""
        return is_same_plural(
            self.number,
            self.formula,
            number,
            formula,
            our_function=self.plural_function,
        )

    def format_plural_examples(self, idx: int) -> SafeString:
        return format_html_join_comma(
            "{}", list_to_tuples(self.display_examples.get(idx, ()))
        )

    def get_plural_name(self, idx):
        """Return name for plural form."""
        try:
            return str(data.PLURAL_NAMES[self.type][idx])
        except (IndexError, KeyError):
            if idx == 0:
                return gettext("Singular")
            if idx == 1:
                return gettext("Plural")
            return gettext("Plural form %d") % idx

    def list_plurals(self):
        for i in range(self.number):
            yield {
                "index": i,
                "name": self.get_plural_name(i),
                "examples": self.format_plural_examples(i),
            }


class PluralMapper:
    instances: ClassVar[
        WeakValueDictionary[tuple[int, str, int, str], PluralMapper]
    ] = WeakValueDictionary()

    def __new__(cls, source_plural: Plural, target_plural: Plural):
        key = (
            source_plural.number,
            source_plural.formula,
            target_plural.number,
            target_plural.formula,
        )
        obj = cls.instances.get(key)
        if obj is None:
            obj = cls.instances[key] = super().__new__(cls)
        return obj

    def __init__(self, source_plural: Plural, target_plural: Plural) -> None:
        self.source_plural = source_plural
        self.target_plural = target_plural

    def __str__(self) -> str:
        return f"<PluralMapper '{self.source_plural}' -> '{self.target_plural}'>"

    @cached_property
    def same_plurals(self) -> bool:
        if self.source_plural.number != self.target_plural.number:
            return False
        return (
            self.source_plural.formula == self.target_plural.formula
            or self._plural_examples[0] == self._plural_examples[1]
        )

    @cached_property
    def _plural_examples(self) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
        # Compare both rules over the same counts. Display examples are capped
        # independently for each form and can miss otherwise valid overlaps.
        # Include constants from both rules to cover custom and rare forms.
        numbers = set(
            chain(
                iter_plural_formula_validation_numbers(self.source_plural.formula),
                iter_plural_formula_validation_numbers(self.target_plural.formula),
            )
        )
        source_examples: dict[int, list[int]] = defaultdict(list)
        target_examples: dict[int, list[int]] = defaultdict(list)
        source_function = self.source_plural.plural_function
        target_function = self.target_plural.plural_function
        for number in numbers:
            source_examples[source_function(number)].append(number)
            target_examples[target_function(number)].append(number)
        return source_examples, target_examples

    @cached_property
    def target_map(self) -> tuple[tuple[int | None, int | None], ...]:
        source_examples, target_examples = self._plural_examples
        exact_source_map: dict[int, int] = {}
        all_source_map: dict[int, int] = {}
        for i, examples in source_examples.items():
            if len(examples) == 1:
                exact_source_map[examples[0]] = i
            else:
                for example in examples:
                    all_source_map[example] = i

        target_plural = self.target_plural
        result: list[tuple[int | None, int | None]] = []
        last = target_plural.number - 1
        for i in range(target_plural.number):
            examples = target_examples.get(i, [])
            if len(examples) == 1:
                # Map plurals 1:1
                number = examples[0]
                if number in exact_source_map:
                    result.append((exact_source_map[number], None))
                elif number in all_source_map:
                    result.append((all_source_map[number], number))
                else:
                    result.append((-1, number))
            elif i == last:
                # Map last plural
                result.append((-1, None))
            else:
                # Look for examples subset
                mapped = {
                    all_source_map[value]
                    for value in examples
                    if value in all_source_map
                }
                if len(mapped) == 1:
                    result.append((mapped.pop(), None))
                else:
                    # Fall back to not mapping
                    result.append((None, None))
        return tuple(result)

    def map(self, unit: Unit, other_unit: Unit | None = None) -> list[str]:
        if other_unit is not None:
            source_strings = other_unit.get_target_plurals()
        else:
            source_strings = unit.get_source_plurals()
        if unit.has_multiple_values(source_strings, unit.get_target_plurals()):
            return source_strings
        if self.same_plurals or len(source_strings) == 1:
            strings_to_translate = source_strings
        elif self.target_plural.number == 1:
            strings_to_translate = [source_strings[-1]]
        else:
            strings_to_translate = []
            format_check = next(
                (
                    check
                    for check in CHECKS.values()
                    if (
                        isinstance(check, BaseFormatCheck)
                        and check.enable_string in unit.all_flags
                        and check.plural_parameter_regexp
                    )
                ),
                None,
            )
            for source_index, number_to_interpolate in self.target_map:
                s = "" if source_index is None else source_strings[source_index]
                if s and number_to_interpolate is not None and format_check:
                    s = format_check.interpolate_number(s, number_to_interpolate)
                strings_to_translate.append(s)
        return strings_to_translate

    @staticmethod
    def get_other_units(
        units: list[Unit] | UnitQuerySet, language: Language
    ) -> dict[int, Unit]:
        if not units:
            return {}
        component = units[0].translation.component
        try:
            translation = component.translation_set.get(language=language)
        except ObjectDoesNotExist:
            return {}
        return {
            other.id_hash: other
            for other in translation.unit_set.exclude_blocked().filter(
                state__gte=STATE_TRANSLATED,
                id_hash__in={unit.id_hash for unit in units},
            )
        }

    def map_units(
        self, units: list[Unit] | UnitQuerySet, other_units: dict[int, Unit] | None
    ) -> None:
        other: Unit | None
        for unit in units:
            if other_units is None:
                other = None
            elif unit.id_hash not in other_units:
                # Unit strings not available
                unit.plural_map = []
                continue
            else:
                other = other_units[unit.id_hash]
            unit.plural_map = self.map(unit, other)

    def zip(self, sources: list[str], targets: list[str], unit: Unit):
        if len(sources) != self.source_plural.number:
            msg = "length of `sources` doesn't match the number of source plurals"
            raise ValueError(msg)
        if len(targets) != self.target_plural.number:
            msg = "length of `targets` doesn't match the number of target plurals"
            raise ValueError(msg)
        if self.same_plurals:
            return zip(sources, targets, strict=True)
        return [
            (sources[-1 if i is None else i], targets[j])
            for (i, _), j in zip(self.target_map, range(len(targets)), strict=True)
        ]


class WeblateLanguagesConf(AppConf):
    """Languages settings."""

    # Update languages on migration
    UPDATE_LANGUAGES = defaults.DEFAULT_UPDATE_LANGUAGES

    # Use simple language codes for default language/country combinations
    SIMPLIFY_LANGUAGES = defaults.DEFAULT_SIMPLIFY_LANGUAGES

    # Default source languaage
    DEFAULT_LANGUAGE = defaults.DEFAULT_LANGUAGE

    # List of basic languages to show for user when adding new translation
    BASIC_LANGUAGES = defaults.DEFAULT_BASIC_LANGUAGES

    class Meta:
        prefix = ""
