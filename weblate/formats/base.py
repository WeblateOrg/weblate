# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Base classes for file formats."""

from __future__ import annotations

import os
import shutil
import tempfile
from copy import copy
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, ClassVar, cast, overload

from django.http import HttpResponse
from django.utils.functional import cached_property
from django.utils.http import content_disposition_header
from django.utils.translation import gettext
from pyparsing import ParseException
from translate.misc.multistring import multistring
from translate.storage.base import TranslationStore as TranslateToolkitStore
from translate.storage.base import TranslationUnit as TranslateToolkitUnit
from translate.storage.lisa import LISAfile
from weblate_language_data.countries import DEFAULT_LANGS

from weblate.checks.flags import Flags
from weblate.formats.limits import (
    check_translation_file_size,
    check_translation_unit_count,
)
from weblate.trans.file_format_params import (
    XMLUTF8BOM,
    XMLEncodingCase,
    get_params_for_file_format,
)
from weblate.trans.util import get_string, join_plural, split_plural
from weblate.utils.errors import add_breadcrumb
from weblate.utils.files import get_repo_temp_dir
from weblate.utils.hash import calculate_hash
from weblate.utils.site import get_site_url
from weblate.utils.state import STATE_EMPTY, STATE_TRANSLATED

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Sequence

    from django_stubs_ext import StrOrPromise
    from lxml import etree

    from weblate.lang.models import Language, Plural
    from weblate.trans.file_format_params import (
        FileFormatParams,
    )
    from weblate.trans.models import Component, Translation, Unit
    from weblate.utils.state import StringState


EXPAND_LANGS = {code[:2]: f"{code[:2]}_{code[3:].upper()}" for code in DEFAULT_LANGS}
EXPAND_LANGS["nb"] = "nb_NO"

MAX_DECLARED_LANGUAGES = 100

ANDROID_CODES = {
    "he": "iw",
    "id": "in",
    "yi": "ji",
    # Valencian has no ISO 639-1 code of its own, so it is addressed through
    # the BCP 47 "valencia" variant subtag of Catalan.
    "ca@valencia": "b+ca+valencia",
}
LEGACY_CODES = {
    "zh_Hans": "zh_CN",
    "zh_Hant": "zh_TW",
    "zh_Hans_SG": "zh_SG",
    "zh_Hant_HK": "zh_HK",
}
LINUX_CODES = {
    "sr_Latn": "sr",
    "sr_Cyrl": "sr@cyrillic",
    "ar_Latn": "ar@latin",
    "kk_Latn": "kk@latin",
    "be_Latn": "be@latin",
    "uz_Cyrl": "uz@cyrillic",
    "uz_Latn": "uz@latin",
}
APPSTORE_CODES = {
    "ar": "ar-SA",
    "de": "de-DE",
    "fr": "fr-FR",
    "nl": "nl-NL",
    "pt": "pt-PT",
}

# Based on https://support.google.com/googleplay/android-developer/answer/9844778
GOOGLEPLAY_CODES = {
    "hy": "hy-AM",
    "az": "az-AZ",
    "eu": "eu-ES",
    "my": "my-MM",
    "zh_Hant_HK": "zh-HK",
    "zh_Hans": "zh-CN",
    "zh_Hant": "zh-TW",
    "cs": "cs-CZ",
    "da": "da-DK",
    "nl": "nl-NL",
    "en": "en-SG",
    "fi": "fi-FI",
    "fr": "fr-FR",
    "gl": "gl-ES",
    "ka": "ka-GE",
    "de": "de-DE",
    "el": "el-GR",
    "he": "iw-IL",
    "hi": "hi-IN",
    "hu": "hu-HU",
    "is": "is-IS",
    "it": "it-IT",
    "ja": "ja-JP",
    "kn": "kn-IN",
    "km": "km-KH",
    "ko": "ko-KR",
    "ky": "ky-KG",
    "lo": "lo-LA",
    "mk": "mk-MK",
    "ms": "ms-MY",
    "ml": "ml-IN",
    "mr": "mr-IN",
    "mn": "mn-MN",
    "ne": "ne-NP",
    "nb": "no-NO",
    "nb_NO": "no-NO",
    "fa": "fa-IR",
    "pl": "pl-PL",
    "ru": "ru-RU",
    "si": "si-LK",
    "es": "es-ES",
    "sv": "sv-SE",
    "ta": "ta-IN",
    "te": "te-IN",  # codespell:ignore te
    "tr": "tr-TR",
}


class UnitNotFoundError(Exception):
    def __str__(self) -> str:
        args = list(self.args)
        if "" in args:
            args.remove("")
        args_str = ", ".join(args)
        return f"Unit not found: {args_str}"


class UpdateError(Exception):
    def __init__(self, cmd, output) -> None:
        super().__init__(output)
        self.cmd = cmd
        self.output = output


class MissingTemplateError(TypeError):
    pass


class BaseItem:
    pass


type InnerUnit = TranslateToolkitUnit | BaseItem


class BaseStore:
    units: Sequence[InnerUnit]


type InnerStore = TranslateToolkitStore | BaseStore


class TranslationUnit[U: InnerUnit, F: "TranslationFormat"]:
    """
    Wrapper for translate-toolkit unit.

    It handles ID/template based translations and other API differences.
    """

    id_hash_with_source: bool = False
    template: U | None
    _unit: U | None
    parent: F
    mainunit: U
    empty_unit_ok: ClassVar[bool] = False
    remove_flags: ClassVar[list[str]] = []
    add_flags: ClassVar[list[str]] = []

    @overload
    def __init__(
        self,
        parent: TranslationFormat,
        unit: U | None,
        template: U,
    ) -> None: ...
    @overload
    def __init__(
        self,
        parent: TranslationFormat,
        unit: U,
        template: U | None = None,
    ) -> None: ...
    def __init__(self, parent, unit, template=None) -> None:
        """Create wrapper object."""
        self._unit = unit
        self.template = template
        self.parent = parent
        if template is not None:
            self.mainunit = template
        elif unit is None and not self.empty_unit_ok:
            # MultiUnit is just wrapper around more unit objects, does not have
            # actual main unit
            raise MissingTemplateError
        else:
            self.mainunit = unit

    def _invalidate_target(self) -> None:
        """Invalidate target cache."""
        if "target" in self.__dict__:
            del self.__dict__["target"]

    @property
    def unit(self) -> U:
        if self._unit is None:
            msg = "Translation unit missing!"
            raise ValueError(msg)
        return self._unit

    def invalidate_all_caches(self) -> None:
        """Invalidate attributes cache."""
        for attr in (
            "context",
            "source",
            "locations",
            "flags",
            "notes",
            "explanation",
            "source_explanation",
            "previous_source",
            "line_number",
        ):
            if attr in self.__dict__:
                del self.__dict__[attr]
        self._invalidate_target()

    @cached_property
    def locations(self) -> str:
        """Return comma separated list of locations."""
        return ""

    def get_extra_flags(self) -> Generator[str | etree._Element | Flags]:
        # add default flags based location extensions
        for location in self.locations.split(","):
            _, extension = os.path.splitext(location.split(":")[0].strip())
            if extension == ".rst":
                yield "rst-text"
            elif extension in {".md", ".markdown"}:
                yield "md-text"
            elif extension == ".mdx":
                yield "md-text"
                yield "safe-mdx"
            elif extension in {".adoc", ".ad", ".asciidoc"}:
                yield "asciidoc-text"
        yield from self.add_flags

    @cached_property
    def flags(self) -> Flags:
        """Return flags or typecomments from units."""
        return self.get_flags()

    def get_flags(self) -> Flags:
        """Read explicit flags without populating the derived flags cache."""
        flags = Flags()
        for extra in self.get_extra_flags():
            try:
                flags.merge(extra)
            except (ParseException, ValueError) as error:
                msg = f"Could not parse flags: {extra}: {error}"
                raise ValueError(msg) from error

        for remove in self.remove_flags:
            flags.remove(remove)

        return flags

    @cached_property
    def notes(self) -> str:
        """Return notes from units."""
        return ""

    @cached_property
    def source(self) -> str:
        """Return source string from a ttkit unit."""
        raise NotImplementedError

    @cached_property
    def target(self) -> str:
        """Return target string from a ttkit unit."""
        raise NotImplementedError

    @cached_property
    def explanation(self) -> str:
        """Return explanation from a ttkit unit."""
        return ""

    @cached_property
    def source_explanation(self) -> str:
        """Return source explanation from a ttkit unit."""
        return ""

    @cached_property
    def context(self) -> str:
        """
        Return context of message.

        In some cases we have to use ID here to make all backends consistent.
        """
        raise NotImplementedError

    @cached_property
    def previous_source(self) -> str:
        """Return previous message source if there was any."""
        return ""

    @cached_property
    def line_number(self) -> int | None:
        """Return line number from a ttkit unit."""
        return None

    @classmethod
    def calculate_id_hash(cls, has_template: bool, source: str, context: str) -> int:
        """
        Return hash of source string, used for quick lookup.

        We use siphash as it is fast and works well for our purpose.
        """
        if not has_template or cls.id_hash_with_source:
            return calculate_hash(source, context)
        return calculate_hash(context)

    @cached_property
    def id_hash(self) -> int:
        return self.calculate_id_hash(
            self.template is not None,
            self.source,
            self.context,
        )

    def has_translation(self) -> bool:
        """Check whether unit has translation."""
        return any(split_plural(self.target))

    def get_stored_content(self) -> tuple[object, ...]:
        """
        Read content and states supported by the file format.

        Callers have to invalidate cached attributes after modifying the unit.
        """
        # Use the default state fallbacks so unsupported flags compare equally.
        return (
            self.target,
            self.explanation,
            self.source_explanation,
            self.is_fuzzy(),
            self.is_approved(),
            self.is_readonly(),
            self.is_automatically_translated(),
        )

    def is_translated(self) -> bool:
        """Check whether unit is translated."""
        return self.has_translation()

    def is_approved(self, fallback: bool = False) -> bool:
        """Check whether unit is approved."""
        return fallback

    def is_fuzzy(self, fallback: bool = False) -> bool:
        """Check whether unit needs edit."""
        return fallback

    def has_content(self) -> bool:
        """Check whether unit has content."""
        return True

    def is_readonly(self) -> bool:
        """Check whether unit is read-only."""
        return False

    def is_automatically_translated(self, fallback: bool = False) -> bool:
        """Check whether unit is automatically translated."""
        return fallback

    def set_target(self, target: str | list[str]) -> None:
        """Set translation unit target."""
        raise NotImplementedError

    def set_explanation(self, explanation: str) -> None:
        return

    def set_source_explanation(self, explanation: str) -> None:
        return

    def set_state(self, state) -> None:
        """Set fuzzy /approved flag on translated unit."""
        raise NotImplementedError

    def set_automatically_translated(self, value: bool) -> None:
        return

    def has_unit(self) -> bool:
        return self._unit is not None

    def drop_stored_flags(self) -> bool:
        """Remove flags stored on this unit. Return whether anything changed."""
        return False

    def clone_template(self) -> None:
        if self.template is None:
            raise MissingTemplateError
        self.mainunit = self._unit = copy(self.template)
        self._invalidate_target()
        # The previous read cached None while this wrapper had no unit.
        if "line_number" in self.__dict__:
            del self.__dict__["line_number"]

    def untranslate(self, language) -> None:
        self.set_target("")
        self.set_state(STATE_EMPTY)


class TranslationFormat[S: InnerStore, U: InnerUnit, T: TranslationUnit]:
    """Generic object defining file format loader."""

    name: StrOrPromise = ""
    format_id: str = ""
    monolingual: bool | None = None
    check_flags: tuple[str, ...] = ()
    unit_class: ClassVar[type[T]] = TranslationUnit  # type: ignore[assignment]
    unit_class_variants: ClassVar[dict[str, type[T]]] = {}
    autoload: tuple[str, ...] = ()
    can_add_unit: bool = True
    can_delete_unit: bool = True
    language_format: str = "posix"
    simple_filename: bool = True
    empty_file_template: str | bytes | None = None
    autoaddon: ClassVar[dict[str, dict[str, Any]]] = {}
    create_empty_bilingual: bool = False
    bilingual_class: type[TranslationFormat] | None = None
    create_style = "create"
    # Increment when existing files must be reparsed after a representation change.
    parse_version: int = 0
    has_multiple_strings: bool = False
    supports_explanation: bool = False
    supports_plural: bool = False
    can_add_plural_units: ClassVar[bool | None] = None
    supports_descriptions: bool = False
    supports_context: bool = False
    supports_location: bool = False
    supports_line_number: bool = False
    supports_flags: bool = False
    supports_read_only: bool = False
    supports_remove_obsolete_units: bool = False
    has_hierarchical_contexts: ClassVar[bool] = False
    additional_states: tuple[StringState, ...] = ()
    can_edit_base: bool = True
    strict_format_plurals: bool = False
    plural_preference: tuple[int, ...] | None = None
    needs_existing_units: ClassVar[bool] = False
    # False when targets are reconstructed from the database rather than disk.
    can_compare_stored_content: bool = True
    store: S

    @classmethod
    def supports_adding_plural_units(cls) -> bool:
        if cls.can_add_plural_units is not None:
            return cls.can_add_plural_units
        return cls.supports_plural

    @classmethod
    def get_identifier(cls) -> str:
        return cls.format_id

    @classmethod
    # ruff: ignore[unused-class-method-parameter]
    def get_unit_class_variant(
        cls, file_format_params: FileFormatParams | None = None
    ) -> str | None:
        """Return unit class variant name from file format parameters."""
        return None

    @classmethod
    def get_unit_class(
        cls, file_format_params: FileFormatParams | None = None
    ) -> type[T]:
        """Return class for wrapping store units."""
        variant = cls.get_unit_class_variant(file_format_params)
        if variant is None:
            return cls.unit_class
        return cls.unit_class_variants.get(variant, cls.unit_class)

    def __init__(
        self,
        storefile: Path | str | IO[bytes],
        template_store: TranslationFormat | None = None,
        language_code: str | None = None,
        source_language: str | None = None,
        is_template: bool = False,
        existing_units: Iterable[Unit] | None = None,
        file_format_params: FileFormatParams | None = None,
        repo_temp_dir: str | Path | None = None,
        *,
        file_validator: Callable[[str], str] | None = None,
    ) -> None:
        """Create file format object, wrapping up translate-toolkit's store."""
        if isinstance(storefile, Path):
            storefile = str(storefile.as_posix())
        if not isinstance(storefile, str) and not hasattr(storefile, "mode"):
            # This is IO like but without a mode
            storefile.mode = "r"  # type: ignore[misc]

        self.storefile = storefile
        self.language_code = language_code
        self.source_language = source_language
        # Remember template
        self.template_store = template_store
        self.is_template = is_template
        self.existing_units = [] if existing_units is None else existing_units
        self.repo_temp_dir = repo_temp_dir
        self.file_validator = file_validator

        # Load store
        self.file_format_params = file_format_params or {}
        if self.simple_filename and not isinstance(storefile, TranslateToolkitStore):
            check_translation_file_size(storefile)
        self.store = self.load(storefile, template_store)

        filename = getattr(storefile, "filename", storefile)
        self.add_breadcrumb(
            f"Loaded translation file {filename}",
            template_store=str(template_store),
            is_template=is_template,
        )

    def _invalidate_units(self) -> None:
        for key in ("all_units", "template_units", "_unit_index", "_template_index"):
            if key in self.__dict__:
                del self.__dict__[key]

    def check_valid(self) -> None:
        """Check store validity."""
        if not self.is_valid():
            raise ValueError(
                gettext(
                    "Could not load strings from the file, try choosing other format."
                )
            )
        self.ensure_index()

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        """Return languages explicitly declared in the file, without defaults."""
        return set()

    def get_filenames(self):
        if isinstance(self.storefile, str):
            return [self.storefile]
        return [self.storefile.name]

    def load(
        self,
        storefile: str | IO[bytes],
        template_store: TranslationFormat | None,
    ) -> S:
        raise NotImplementedError

    @classmethod
    def get_plural_by_preference(cls, language: Language) -> Plural:
        """Return matching plural object based on preference."""
        if cls.plural_preference is not None:
            # Fetch matching plural
            plural = language.plural_set.get_by_preference(
                language, cls.plural_preference
            )
            if plural is not None:
                return plural

        # Fall back to default one
        return language.plural

    def get_plural(self, language: Language) -> Plural:
        """Return matching plural object."""
        return self.get_plural_by_preference(language)

    @cached_property
    def has_template(self):
        """Check whether class is using template."""
        return (
            self.monolingual or self.monolingual is None
        ) and self.template_store is not None

    @cached_property
    def _template_index(self):
        """ID based index for units."""
        return {unit.id_hash: unit for unit in self.template_units}

    def find_unit_template(
        self, context: str, source: str, id_hash: int | None = None
    ) -> U | None:
        if id_hash is None:
            id_hash = self._calculate_string_hash(context, source)
        try:
            # The mono units always have only template set
            return self._template_index[id_hash].template
        except KeyError:
            return None

    def _find_unit_monolingual(self, context: str, source: str) -> tuple[T, bool]:
        # We search by ID when using template
        id_hash = self._calculate_string_hash(context, source)
        try:
            result = self._unit_index[id_hash]
        except KeyError as error:
            raise UnitNotFoundError(context, source) from error

        add = False
        if not result.has_unit():
            # We always need copy of template unit to translate
            result.clone_template()
            add = True
        return result, add

    @cached_property
    def _unit_index(self) -> dict[int, T]:
        """Context and source based index for units."""
        return {unit.id_hash: unit for unit in self.content_units}

    def _calculate_string_hash(self, context: str, source: str) -> int:
        """Calculate id hash for a string."""
        return self.get_unit_class(self.file_format_params).calculate_id_hash(
            self.has_template or self.is_template, get_string(source), context
        )

    def _find_unit_bilingual(self, context: str, source: str) -> tuple[T, bool]:
        id_hash = self._calculate_string_hash(context, source)
        try:
            return (self._unit_index[id_hash], False)
        except KeyError as error:
            raise UnitNotFoundError(context, source) from error

    def find_unit(self, context: str, source: str) -> tuple[T, bool]:
        """
        Find unit by context and source.

        Returns tuple (ttkit_unit, created) indicating whether returned unit is new one.
        """
        if self.has_template:
            return self._find_unit_monolingual(context, source)
        return self._find_unit_bilingual(context, source)

    def validate_pending_target(self, source: str, target: str) -> None:
        """Validate a pending target before touching the store."""

    def ensure_index(self):
        return self._unit_index

    def remove_duplicate_unit(self, unit: T) -> str | None:
        """Remove a single duplicate unit from the underlying store."""
        return self.delete_unit(unit.unit)

    @classmethod
    def supports_remove_duplicate_units(cls) -> bool:
        """Check whether duplicate units can be removed from the underlying store."""
        return cls.can_delete_unit and not cls.has_multiple_strings

    def get_duplicate_cleanup_units(self) -> list[T]:
        """Return actual store units used for duplicate cleanup."""
        if not self.has_template:
            return self._get_all_bilingual_units()
        return [
            self.get_unit_class(self.file_format_params)(self, unit, unit)
            for unit in self.all_store_units
        ]

    def remove_duplicate_units(self) -> list[str] | None:
        """Remove duplicate units from the underlying store."""
        if not self.supports_remove_duplicate_units():
            return None
        extra_files = []
        seen: set[int] = set()
        removed = False
        for unit in self.get_duplicate_cleanup_units():
            if not unit.has_unit() or not unit.has_content():
                continue
            id_hash = unit.id_hash
            if id_hash not in seen:
                seen.add(id_hash)
                continue
            extra_file = self.remove_duplicate_unit(unit)
            if extra_file is not None:
                extra_files.append(extra_file)
            removed = True
        if removed:
            self._invalidate_units()
            return extra_files
        return None

    def remove_obsolete_units(self) -> list[str] | None:
        """Remove obsolete units from the underlying store."""
        return None

    def add_unit(self, unit: T) -> None:
        """Add new unit to underlying store."""
        raise NotImplementedError

    def drop_stored_unit_flags(self) -> bool:
        """Drop flags stored on units in this file. Return whether anything changed."""
        changed = False
        for unit in self.all_units:
            if unit.drop_stored_flags():
                changed = True
        if changed:
            self._invalidate_units()
        return changed

    def update_header(self, file_format_params: FileFormatParams, **kwargs) -> None:
        """Update store header if available."""
        return

    def update_contributor(self, author: str) -> bool:
        """Update contributor comments, returning whether the store needs saving."""
        return False

    @staticmethod
    def save_atomic(
        filename: str,
        callback: Callable[[IO[bytes]], None],
        *,
        repo_temp_dir: str | Path | None = None,
    ) -> None:
        dirname, basename = os.path.split(filename)
        if dirname and not os.path.exists(dirname):
            os.makedirs(dirname)
        temp_dir = get_repo_temp_dir(filename, temp_dir=repo_temp_dir)
        try:
            with tempfile.NamedTemporaryFile(
                prefix=basename, dir=temp_dir, delete=False
            ) as temp:
                callback(temp)
            os.replace(temp.name, filename)
        finally:
            if os.path.exists(temp.name):
                os.unlink(temp.name)

    def save(self) -> None:
        """Save underlying store to disk."""
        raise NotImplementedError

    @property
    def all_store_units(self) -> list[U]:
        """Wrapper for all store units for possible filtering."""
        return self.store.units  # type: ignore[return-value]

    @cached_property
    def template_units(self) -> list[T]:
        result = [
            self.get_unit_class(self.file_format_params)(self, None, unit)
            for unit in self.all_store_units
        ]
        check_translation_unit_count(sum(unit.has_content() for unit in result))
        return result

    def _get_all_bilingual_units(self) -> list[T]:
        return [
            self.get_unit_class(self.file_format_params)(self, unit)
            for unit in self.all_store_units
        ]

    def _build_monolingual_unit(self, unit: T) -> T:
        return self.get_unit_class(self.file_format_params)(
            self,
            self.find_unit_template(unit.context, unit.source, unit.id_hash),
            cast("U", unit.template),
        )

    def _get_all_monolingual_units(self) -> list[T]:
        if self.template_store is None:
            raise MissingTemplateError
        return [
            self._build_monolingual_unit(unit)
            for unit in self.template_store.template_units
        ]

    @cached_property
    def all_units(self) -> list[T]:
        """List of all units."""
        if not self.has_template:
            return self._get_all_bilingual_units()
        return self._get_all_monolingual_units()

    @property
    def content_units(self) -> list[T]:
        if self.has_template:
            # Template-driven views can omit extra entries in the parsed file.
            count = 0
            for unit in self.all_store_units:
                if self.get_unit_class(self.file_format_params)(
                    self, unit
                ).has_content():
                    count += 1
                    check_translation_unit_count(count)
        result = [unit for unit in self.all_units if unit.has_content()]
        check_translation_unit_count(len(result))
        return result

    @staticmethod
    def mimetype() -> str:
        """Return most common mime type for format."""
        return "text/plain"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "txt"

    def is_valid(self) -> bool:
        """Check whether store seems to be valid."""
        for unit in self.content_units:
            # Just ensure that id_hash can be calculated
            # pylint: disable-next=pointless-statement
            unit.id_hash  # ruff: ignore[useless-expression]
        return True

    @classmethod
    def is_valid_base_for_new(
        cls,
        base: str,
        monolingual: bool,
        errors: list[Exception] | None = None,
        fast: bool = False,
        file_format_params: FileFormatParams | None = None,
        file_validator: Callable[[str], str] | None = None,
    ) -> bool:
        """Check whether base is valid."""
        raise NotImplementedError

    @classmethod
    def get_language_code(cls, code: str, language_format: str | None = None) -> str:
        """Do any possible formatting needed for language code."""
        if not language_format:
            language_format = cls.language_format
        return getattr(cls, f"get_language_{language_format}")(code)

    @staticmethod
    def get_language_posix(code: str) -> str:
        return code.replace("-", "_")

    @classmethod
    def get_language_posix_lowercase(cls, code: str) -> str:
        return cls.get_language_posix(code).lower()

    @staticmethod
    def get_language_bcp(code: str) -> str:
        return code.replace("_", "-")

    @classmethod
    def get_language_bcp_lower(cls, code: str) -> str:
        return cls.get_language_bcp(code).lower()

    @classmethod
    def get_language_posix_long(cls, code: str) -> str:
        return EXPAND_LANGS.get(code, cls.get_language_posix(code))

    @classmethod
    def get_language_posix_long_lowercase(cls, code: str) -> str:
        return EXPAND_LANGS.get(code, cls.get_language_posix(code)).lower()

    @classmethod
    def get_language_legacy(cls, code: str) -> str:
        """Linux doesn't use Hans/Hant, but rather TW/CN variants."""
        return LEGACY_CODES.get(code, cls.get_language_posix(code))

    @classmethod
    def get_language_linux(cls, code: str) -> str:
        """Linux doesn't use Hans/Hant, but rather TW/CN variants."""
        return LINUX_CODES.get(code, cls.get_language_legacy(code))

    @classmethod
    def get_language_linux_lowercase(cls, code: str) -> str:
        return cls.get_language_linux(code).lower()

    @classmethod
    def get_language_bcp_long(cls, code: str) -> str:
        return cls.get_language_bcp(cls.get_language_posix_long(code))

    @classmethod
    def get_language_bcp_long_lower(cls, code: str) -> str:
        return cls.get_language_bcp_long(code).lower()

    @classmethod
    def get_language_android(cls, code: str) -> str:
        """Android doesn't use Hans/Hant, but rather TW/CN variants."""
        # Exceptions
        if code in ANDROID_CODES:
            return ANDROID_CODES[code]

        # Base on Java
        sanitized = cls.get_language_legacy(code)

        # Handle variants
        if "_" in sanitized and len(sanitized.split("_")[1]) > 2:
            variant_code = sanitized.replace("_", "+")
            return f"b+{variant_code}"

        # Handle countries
        return sanitized.replace("_", "-r")

    @classmethod
    def get_language_bcp_legacy(cls, code: str) -> str:
        """BCP, but doesn't use Hans/Hant, but rather TW/CN variants."""
        return cls.get_language_bcp(cls.get_language_legacy(code))

    @classmethod
    def get_language_appstore(cls, code: str) -> str:
        """Apple App Store language codes."""
        return cls.get_language_bcp(APPSTORE_CODES.get(code, code))

    @classmethod
    def get_language_googleplay(cls, code: str) -> str:
        """Google Play language codes."""
        return cls.get_language_bcp(GOOGLEPLAY_CODES.get(code, code))

    @classmethod
    def get_language_filename(cls, mask: str, code: str) -> str:
        """
        Return  full filename of a language file.

        Calculated for given path, filemask and language code.
        """
        return mask.replace("*", code)

    @classmethod
    def add_language(
        cls,
        filename: str | Path,
        language: Language,
        base: str,
        callback: Callable | None = None,
        file_format_params: FileFormatParams | None = None,
    ) -> None:
        """Add new language file."""
        # Create directory for a translation
        if not isinstance(filename, Path):
            filename = Path(filename)
        dirname = filename.parent
        if not dirname.exists():
            dirname.mkdir(parents=True)

        cls.create_new_file(
            str(filename.as_posix()), language, base, callback, file_format_params
        )

    @classmethod
    # ruff: ignore[unused-class-method-parameter]
    def get_new_file_content(cls, encoding: str | None = None) -> bytes:
        return b""

    @classmethod
    # ruff: ignore[unused-class-method-parameter]
    def get_new_translation(cls, encoding: str | None = None) -> str | bytes | None:
        return cls.empty_file_template

    @classmethod
    def create_new_file(
        cls,
        filename: str,
        language: Language,
        base: str,
        callback: Callable | None = None,
        file_format_params: FileFormatParams | None = None,
    ) -> None:
        """Handle creation of new translation file."""
        raise NotImplementedError

    def iterate_merge(
        self, fuzzy: str, only_translated: bool = True
    ) -> Iterator[tuple[bool, T]]:
        """
        Iterate over units for merging.

        Note: This can change fuzzy state of units!
        """
        for unit in self.content_units:
            # Skip fuzzy (if asked for that)
            if unit.is_fuzzy():
                if not fuzzy:
                    continue
            elif only_translated and not unit.is_translated():
                continue

            # Unmark unit as fuzzy (to allow merge)
            set_fuzzy = False
            if fuzzy and unit.is_fuzzy():
                unit.set_state(STATE_TRANSLATED)
                if fuzzy != "approve":
                    set_fuzzy = True

            yield set_fuzzy, unit

    def create_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ) -> U:
        raise NotImplementedError

    def new_unit_from_unit(self, unit: Unit) -> T:
        return self.new_unit(
            unit.context, unit.get_source_plurals(), unit.get_target_plurals()
        )

    def new_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ) -> T:
        """Add new unit to monolingual store."""
        # Create backend unit object
        unit = self.create_unit(key, source, target)

        # Build an unit object
        template_unit: U | None
        if self.has_template:
            if self.is_template:
                template_unit = unit
            else:
                template_unit = self._find_unit_monolingual(
                    key, join_plural(source) if isinstance(source, list) else source
                )[0].unit
        else:
            template_unit = None
        result = self.get_unit_class(self.file_format_params)(self, unit, template_unit)
        mono_unit = self.get_unit_class(self.file_format_params)(self, None, unit)

        # Update cached lookups
        if "all_units" in self.__dict__:
            self.all_units.append(result)
        if "template_units" in self.__dict__:
            self.template_units.append(mono_unit)
        if "_unit_index" in self.__dict__:
            self._unit_index[result.id_hash] = result
        if "_template_index" in self.__dict__:
            self._template_index[mono_unit.id_hash] = mono_unit

        # Add it to the file
        self.add_unit(result)

        # Invalidate all attributes
        result.invalidate_all_caches()

        return result

    @classmethod
    def add_breadcrumb(cls, message, **data) -> None:
        add_breadcrumb(category="storage", message=message, **data)

    def delete_unit(self, ttkit_unit: U) -> str | None:
        raise NotImplementedError

    def cleanup_unused(self) -> list[str] | None:
        """Remove unused strings, returning list of additional changed files."""
        if not self.template_store or not self.can_delete_unit:
            return None
        existing = {template.context for template in self.template_store.template_units}

        changed = False
        needs_save = False
        result = []

        # Iterate over copy of a list as we are changing it when removing units
        for unit in list(self.all_store_units):
            if (
                self.get_unit_class(self.file_format_params)(self, None, unit).context
                not in existing
            ):
                changed = True
                item = self.delete_unit(unit)
                if item is not None:
                    result.append(item)
                else:
                    needs_save = True

        if not changed:
            return None

        if needs_save:
            self.save()
        self._invalidate_units()
        return result

    def cleanup_blank(self) -> list[str] | None:
        """
        Remove strings without translations.

        Returning list of additional changed files.
        """
        if not self.can_delete_unit:
            return None
        changed = False
        needs_save = False
        result = []

        # Iterate over copy of a list as we are changing it when removing units
        for ttkit_unit in list(self.all_store_units):
            target = split_plural(
                self.get_unit_class(self.file_format_params)(
                    self, ttkit_unit, ttkit_unit
                ).target
            )
            if not any(target):
                changed = True
                item = self.delete_unit(ttkit_unit)
                if item is not None:
                    result.append(item)
                else:
                    needs_save = True

        if not changed:
            return None

        if needs_save:
            self.save()
        self._invalidate_units()
        return result

    def remove_unit(self, ttkit_unit: U) -> list[str]:
        """High level wrapper for unit removal."""
        changed = False

        result = []

        item = self.delete_unit(ttkit_unit)
        if item is not None:
            result.append(item)
        else:
            changed = True

        if changed:
            self.save()
        self._invalidate_units()
        return result

    @staticmethod
    # ruff: ignore[unused-static-method-parameter]
    def validate_context(context: str) -> None:
        return

    def validate_new_context(
        self,
        context: str,
        pending_contexts: Iterable[str] | None = None,
        *,
        unit: U | None = None,
    ) -> None:
        self.validate_context(context)

    def get_new_context_validator(
        self, pending_contexts: Iterable[str] | None = None
    ) -> Callable[[str], None]:
        """
        Return validator for keys of strings added in a batch.

        It gives the same result as calling validate_new_context for each key
        with the previously validated keys included in the pending ones, but
        the existing keys are loaded only once.
        """
        return self.validate_new_context


class EmptyFormat(TranslationFormat):
    """For testing purposes."""

    @classmethod
    # pylint: disable-next=arguments-differ
    def load(cls, storefile, template_store):  # ruff: ignore[unused-class-method-parameter]
        return type("", (object,), {"units": []})()

    def save(self) -> None:
        return


class BilingualUpdateMixin:
    @classmethod
    def do_bilingual_update(
        cls, in_file: str, out_file: str, template: str, **kwargs
    ) -> None:
        raise NotImplementedError

    @classmethod
    def update_bilingual(
        cls,
        filename: str,
        template: str,
        *,
        repo_temp_dir: str | Path | None = None,
        **kwargs,
    ) -> None:
        check_translation_file_size(filename)
        check_translation_file_size(template)
        temp_dir = get_repo_temp_dir(filename, temp_dir=repo_temp_dir)
        with tempfile.NamedTemporaryFile(
            prefix=os.path.basename(filename), dir=temp_dir, delete=False
        ) as temp:
            # We want file to be created only here
            pass
        try:
            cls.do_bilingual_update(filename, temp.name, template, **kwargs)
            shutil.copymode(filename, temp.name)
            os.replace(temp.name, filename)
        finally:
            if os.path.exists(temp.name):
                os.unlink(temp.name)

    @classmethod
    def get_msgmerge_args(cls, component: Component) -> list[str]:
        """
        Return list of arguments for update command.

        This is used to pass additional arguments to the update command.
        """
        params = component.file_format_params
        args: list[str] = []
        if not params.get("po_fuzzy_matching", True):
            args.append("--no-fuzzy-matching")
        if params.get("po_keep_previous", True):
            args.append("--previous")
        if params.get("po_no_location", False):
            args.append("--no-location")
        if int(params.get("po_line_wrap", 77)) != 77:
            args.append("--no-wrap")
        return args


class BaseExporter:
    identity_safe = False
    content_type = "text/plain"
    extension = "txt"
    name = ""
    verbose: StrOrPromise = ""
    set_id = False
    file_format = ""
    storage_class: ClassVar[type[TranslateToolkitStore]]
    file_format_params: FileFormatParams

    def __init__(
        self,
        project=None,
        source_language=None,
        language=None,
        url=None,
        translation=None,
        fieldnames=None,
    ) -> None:
        self.translation = translation
        if translation is not None:
            self.plural = translation.plural
            self.project = translation.component.project
            self.source_language = translation.component.source_language
            self.language = translation.language
            self.url = get_site_url(translation.get_absolute_url())
            self.file_format_params = cast(
                "FileFormatParams", self.translation.component.file_format_params
            )
        else:
            self.project = project
            self.language = language
            self.source_language = source_language
            self.plural = language.plural
            self.url = url
            self.file_format_params = cast("FileFormatParams", {})
        self.fieldnames = fieldnames

    @staticmethod
    def supports(translation: Translation) -> bool:
        # TBX alternatives require an exporter that preserves independent terms.
        return translation.component.file_format != "tbx"

    @cached_property
    def storage(self):
        storage = self.get_storage()
        self.setup_storage(storage)
        storage.setsourcelanguage(self.source_language.code)
        storage.settargetlanguage(self.language.code)
        return storage

    def string_filter(self, text):
        return text

    def handle_plurals(self, plurals):
        if len(plurals) == 1:
            return self.string_filter(plurals[0])
        return multistring([self.string_filter(plural) for plural in plurals])

    @classmethod
    def get_identifier(cls) -> str:
        return cls.name

    def get_storage(self):
        return self.storage_class()

    def setup_storage(self, storage: TranslateToolkitStore) -> None:
        # XML exporters can produce a different format from the component.
        # Apply only the common XML serialization parameters to XML output.
        if isinstance(storage, LISAfile):
            for xml_param_class in (XMLUTF8BOM, XMLEncodingCase):
                xml_param_class().setup_store(storage, **self.file_format_params)
        if self.translation is None or not self.file_format:
            return

        for param_class in get_params_for_file_format(self.file_format):
            if param_class.is_encoding():
                encoding = param_class.get_value(self.file_format_params)
                if encoding != "auto":
                    storage.encoding = encoding
            param_class().setup_store(storage, **self.file_format_params)

    def add(self, unit: TranslateToolkitUnit, word: str) -> None:
        unit.target = word

    def create_unit(self, source: str) -> TranslateToolkitUnit:
        return self.storage.UnitClass(source)

    def add_units(self, units: list[Unit]) -> None:
        for unit in units:
            self.add_unit(unit)

    def build_unit(self, unit: Unit) -> TranslateToolkitUnit:
        output = self.create_unit(self.handle_plurals(unit.get_source_plurals()))
        # Propagate source language
        if hasattr(output, "setsource"):
            output.setsource(output.source, sourcelang=self.source_language.code)
        self.add(output, self.handle_plurals(unit.get_target_plurals()))
        return output

    def add_note(self, output, note: str, origin: str) -> None:
        output.addnote(note, origin=origin)

    def add_unit(self, unit: Unit) -> None:
        output = self.build_unit(unit)
        self.store_unit_metadata(output, unit)
        self.storage.addunit(output)

    def store_unit_metadata(self, output, unit: Unit) -> None:
        # Location needs to be set prior to ID to avoid overwrite
        # on some formats (for example xliff)
        # Filter locations individually, that is how the storage receives them
        for location in unit.location.split(","):
            location = self.string_filter(location.strip())
            if location:
                output.addlocation(location)

        # Store context as context and ID
        context = self.string_filter(unit.context)
        if context:
            output.setcontext(context)
            if self.set_id:
                output.setid(context)
        elif self.set_id:
            # Use checksum based ID on formats requiring it
            output.setid(unit.checksum)

        # Store note
        note = self.string_filter(unit.note)
        if note:
            self.add_note(output, note, origin="developer")
        # In Weblate explanation
        note = self.string_filter(unit.source_unit.explanation)
        if note:
            self.add_note(output, note, origin="developer")
        # Comments
        for comment in unit.unresolved_comments:
            self.add_note(
                output, self.string_filter(comment.comment), origin="translator"
            )
        # Suggestions
        for suggestion in unit.suggestions:
            suggestions_str = ", ".join(split_plural(suggestion.target))
            self.add_note(
                output,
                self.string_filter(f"Suggested in Weblate: {suggestions_str}"),
                origin="translator",
            )

        # Store flags
        if unit.all_flags:
            self.store_flags(output, self.get_export_flags(unit, unit.all_flags))

        # Store fuzzy flag
        self.store_unit_state(output, unit)

    def store_unit_state(self, output, unit) -> None:
        if unit.fuzzy:
            output.markfuzzy(True)
        if hasattr(output, "markapproved"):
            output.markapproved(unit.approved)

    def get_filename(self, filetemplate: str = "{path}.{extension}"):
        return filetemplate.format(
            project=self.project.slug,
            language=self.language.code,
            extension=self.extension,
            path="-".join(
                self.translation.get_url_path()
                if self.translation
                else (self.project.slug, self.language.code)
            ),
        )

    def get_response(self, filetemplate: str = "{path}.{extension}"):
        filename = self.get_filename(filetemplate)

        response = HttpResponse(content_type=f"{self.content_type}; charset=utf-8")
        response["Content-Disposition"] = content_disposition_header(
            as_attachment=True, filename=filename
        )

        # Save to response
        response.write(self.serialize())

        return response

    def serialize(self) -> bytes:
        """Return storage content."""
        # ruff: ignore[import-outside-top-level]
        from weblate.formats.ttkit import TTKitFormat

        return TTKitFormat.serialize(self.storage, self.file_format_params)

    @staticmethod
    def get_export_flags(
        unit: Unit, flags: Flags, explicit: str | None = None
    ) -> Flags:
        """Keep exported flags readable as one list on import."""
        if flags.fits_single_list():
            return flags
        # Inherited settings apply again on import into the same component.
        file_flags = Flags(unit.flags if explicit is None else explicit)
        local = Flags(file_flags, unit.source_unit.extra_flags, unit.extra_flags)
        # Manual overrides also remain stored separately in Weblate.
        return local if local.fits_single_list() else file_flags

    def store_flags(self, output, flags) -> None:
        return


def is_identity_safe_exporter(exporter: type[BaseExporter] | None) -> bool:
    """Require each exporter to explicitly declare safe generated attribution."""
    return exporter is not None and vars(exporter).get("identity_safe", False) is True
