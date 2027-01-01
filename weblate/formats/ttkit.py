# Copyright © Michal Čihař <michal@weblate.org>
# Copyright © WofWca <wofwca@protonmail.com>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Translate Toolkit based file-format wrappers."""

from __future__ import annotations

import contextlib
import csv
import importlib
import inspect
import os
import re
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from codecs import BOM_UTF16_LE, BOM_UTF32_LE, escape_decode, lookup
from copy import copy, deepcopy
from io import BytesIO, StringIO
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, ClassVar, TypedDict, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy
from lxml import etree
from lxml.etree import XMLSyntaxError
from translate.misc import quote
from translate.misc.multistring import multistring
from translate.misc.xml_helpers import (
    XML_NS,
    getXMLspace,
    namespaced,
    normalize_xml_space,
    setXMLspace,
)
from translate.storage import pocommon
from translate.storage.applestrings_xliff import AppleStringsXliffFile
from translate.storage.base import TranslationStore
from translate.storage.catkeys import CatkeysFile, CatkeysUnit
from translate.storage.csvl10n import csvfile, csvunit
from translate.storage.fluent import FluentContentError
from translate.storage.jsonl10n import (
    ARBJsonFile,
    BaseJsonUnit,
    FormatJSJsonFile,
    GoI18NJsonFile,
    GoI18NV2JsonFile,
    GoTextJsonFile,
    I18NextFile,
    I18NextV4File,
    JsonFile,
    JsonNestedFile,
    NextcloudJsonFile,
    RESJSONFile,
    RESJSONUnit,
    WebExtensionJsonFile,
)
from translate.storage.lisa import LISAfile
from translate.storage.poxliff import PoXliffFile, PoXliffUnit
from translate.storage.pypo import pofile, pounit
from translate.storage.resx import RESXFile
from translate.storage.tbx import tbxfile, tbxunit
from translate.storage.ts import QtTsParser
from translate.storage.ts2 import tsfile as ts2file
from translate.storage.xliff import ID_SEPARATOR, Xliff1File, Xliff1Unit
from translate.storage.xliff2 import Xliff2File, Xliff2Unit
from translate.storage.xliff_common import XliffUnit as TranslateToolkitXliffUnit

import weblate.utils.version
from weblate.formats.base import (
    MAX_DECLARED_LANGUAGES,
    BaseItem,
    BaseStore,
    BilingualUpdateMixin,
    MissingTemplateError,
    TranslationFormat,
    TranslationUnit,
    UpdateError,
)
from weblate.formats.helpers import (
    CSV_ID_HASH,
    CSV_ID_HASH_PREFIX,
    CSV_PLURAL_FIELDNAMES,
    CSV_SOURCE_PLURAL_FORM,
    CSV_TARGET_PLURAL_FORM,
    format_csv_id_hash,
)
from weblate.formats.limits import (
    TranslationLimitError,
    toolkit_unit_limit,
    translation_max_size,
)
from weblate.lang.data import FORMULA_WITH_ZERO, ZERO_PLURAL_TYPES
from weblate.lang.models import PLURAL_COUNT_MAX, Plural
from weblate.trans.exceptions import is_expected_parse_error
from weblate.trans.file_format_params import (
    CSVFormulaEscaping,
    GettextContributorComments,
    GettextLastTranslator,
    GettextRemoveObsolete,
    GettextXGenerator,
    XliffPlaceables,
    XMLFinalNewline,
    XMLWhitespaceHandling,
    get_effective_params_for_file_format,
    get_encoding_param,
)
from weblate.trans.util import (
    get_string,
    join_plural,
    rich_to_xliff_string,
    split_plural,
    xliff_string_to_rich,
)
from weblate.utils.commands import get_clean_env
from weblate.utils.csv import csv_starts_with_formula
from weblate.utils.errors import report_error, report_message
from weblate.utils.files import cleanup_error_message
from weblate.utils.fluent import (
    fluent_ast_has_empty_pattern,
    fluent_ast_is_too_complex,
)
from weblate.utils.hash import checksum_to_hash
from weblate.utils.limited_command import (
    COMMAND_NOT_FOUND,
    MSGMERGE_TIMEOUT,
    limited_command,
)
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_READONLY,
    STATE_TRANSLATED,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from translate.storage.aresource import AndroidResourceUnit
    from translate.storage.base import TranslationUnit as TranslateToolkitUnit
    from translate.storage.csvl10n import Dialect
    from translate.storage.ini import inifile, iniunit
    from translate.storage.php import phpfile, phpunit
    from translate.storage.placeables import StringElem
    from translate.storage.poheader import poheader
    from translate.storage.properties import propfile, propunit
    from translate.storage.ts import TSInput

    from weblate.checks.flags import Flags
    from weblate.lang.models import Language
    from weblate.trans.file_format_params import FileFormatParams
    from weblate.trans.models import Unit

LOCATIONS_RE = re.compile(r"^([+-]|.*, [+-]|.*:[+-])")
PO_DOCSTRING_LOCATION = re.compile(r":docstring of [a-zA-Z0-9._]+:[0-9]+")
XLIFF_FUZZY_STATES = {"new", "needs-translation", "needs-adaptation", "needs-l10n"}
XML_SPACE_ATTR = f"{{{XML_NS}}}space"
_CSV_MAX_PLURAL_FORMS = 100
type PoHeaderStore = pofile | PoXliffFile
type PoHeaderUnit = pounit | PoXliffUnit


def _force_normalize_xml_space(node: etree._Element) -> None:
    r"""
    Collapse whitespace in a subtree, ignoring nested xml:space=\"preserve\".

    translate-toolkit's normalize_xml_space honors preserve on descendants; this
    helper clears those attributes first so the normalize policy can override.
    """
    for elem in node.iter():
        if getXMLspace(elem) == "preserve":
            setXMLspace(elem, "default")
    normalize_xml_space(node, "default", remove_start=True)


def _apply_xml_whitespace_policy(
    unit: TranslateToolkitXliffUnit,
    policy: str,
    *,
    had_preserve: bool | None = None,
) -> None:
    space = getXMLspace(unit.xmlelement)
    if policy == "standard":
        # follow xml:space; missing attributes follow the XLIFF/XML default.
        default_xml_space = "default"

        if had_preserve is False and space == "preserve":
            node = unit.xmlelement
            # clear only if it was already set
            if XML_SPACE_ATTR in node.attrib:
                del node.attrib[XML_SPACE_ATTR]

    elif policy == "preserve":
        default_xml_space = "preserve"
        if space is not None:
            setXMLspace(unit.xmlelement, "preserve")
        for language_node in unit.getlanguageNodes():
            # Only override an explicit non-preserve value so serialization stays
            # close to historical output for units that had no language-node attribute.
            space = getXMLspace(language_node)
            if space is not None and space != "preserve":
                setXMLspace(language_node, "preserve")
    else:  # normalize
        default_xml_space = "default"
        setXMLspace(unit.xmlelement, "default")
        for language_node in unit.getlanguageNodes():
            _force_normalize_xml_space(language_node)

    # _default_xml_space is used internally by translate.storage.xliff_common.XliffUnit
    unit._default_xml_space = default_xml_space  # ruff: ignore[private-member-access]


def _xliff_unit_tree(
    unit: TranslateToolkitXliffUnit,
) -> list[TranslateToolkitXliffUnit]:
    return [unit, *getattr(unit, "units", [])]


def _xml_space_preserve_by_id(unit: TranslateToolkitXliffUnit) -> dict[int, bool]:
    return {
        id(node): getXMLspace(node.xmlelement) == "preserve"
        for node in _xliff_unit_tree(unit)
    }


class CSVMetadataError(ValueError):
    """Invalid Weblate CSV metadata."""


def _parse_csv_int_metadata(
    source: WeblateCSVUnit,
    field_name: str,
    *,
    allow_negative: bool = False,
    max_value: int | None = None,
) -> int | None:
    value = getattr(source, field_name, "")
    if value is None:
        return None
    if isinstance(value, str) and not value:
        return None
    try:
        result = int(value)
    except (TypeError, ValueError) as error:
        raise CSVMetadataError(
            gettext("Invalid plural form metadata in CSV file: %s") % value
        ) from error
    if result < 0 and not allow_negative:
        raise CSVMetadataError(
            gettext("Invalid plural form metadata in CSV file: %s") % value
        )
    if max_value is not None and result >= max_value:
        raise CSVMetadataError(
            gettext(
                "Plural form metadata in CSV file is out of range: "
                "%(value)s (maximum: %(maximum)s)"
            )
            % {"value": value, "maximum": max_value - 1}
        )
    return result


def _has_csv_plural_metadata(source: WeblateCSVUnit) -> bool:
    for field in (CSV_SOURCE_PLURAL_FORM, CSV_TARGET_PLURAL_FORM):
        value = getattr(source, field, None)
        if value is None:
            continue
        if isinstance(value, str) and not value:
            continue
        return True
    return False


def _parse_csv_id_hash_metadata(source: WeblateCSVUnit) -> int | None:
    value = getattr(source, CSV_ID_HASH, "")
    if value is None:
        return None
    if not isinstance(value, str):
        raise CSVMetadataError(
            gettext("Invalid id_hash metadata in CSV file: %s") % value
        )
    if not value:
        return None
    if not value.lower().startswith(CSV_ID_HASH_PREFIX):
        raise CSVMetadataError(
            gettext("Invalid id_hash metadata in CSV file: %s") % value
        )
    checksum = value[len(CSV_ID_HASH_PREFIX) :]
    if len(checksum) != 16:
        raise CSVMetadataError(
            gettext("Invalid id_hash metadata in CSV file: %s") % value
        )
    try:
        return checksum_to_hash(checksum)
    except ValueError as error:
        raise CSVMetadataError(
            gettext("Invalid id_hash metadata in CSV file: %s") % value
        ) from error


def _get_csv_import_id_hash(source: WeblateCSVUnit) -> int | None:
    has_plural_metadata = _has_csv_plural_metadata(source) or bool(
        getattr(source, "target_plural_forms", ())
    )
    if not has_plural_metadata:
        return None
    result = _parse_csv_id_hash_metadata(source)
    if result is None:
        raise CSVMetadataError(
            gettext("Plural form metadata in CSV file requires id_hash.")
        )
    return result


def _get_csv_target_plural_form(row: WeblateCSVUnit) -> int:
    result = _parse_csv_int_metadata(
        row,
        CSV_TARGET_PLURAL_FORM,
        max_value=_CSV_MAX_PLURAL_FORMS,
    )
    if result is None:
        raise ValueError(
            gettext("Invalid plural form metadata in CSV file: %s")
            % row.target_plural_form
        )
    return result


_STORED_FLAG_ATTRIBUTES = ("weblate-flags", "maxwidth", "size-unit", "font")
# Toolkit XLIFF units default to the 1.1 namespace. Extension elements keep
# their own namespace and must not be rewritten into the store namespace.
_XLIFF_DOCUMENT_NAMESPACES = frozenset(
    {
        "urn:oasis:names:tc:xliff:document:1.0",
        "urn:oasis:names:tc:xliff:document:1.1",
        "urn:oasis:names:tc:xliff:document:1.2",
        "urn:oasis:names:tc:xliff:document:2.0",
    }
)


def _has_stored_flags(unit: object) -> bool:
    """Return whether a translate-toolkit unit stores flags."""
    if getattr(unit, "typecomments", None):
        return True
    element = getattr(unit, "xmlelement", None)
    if element is not None:
        for node in (element, *element.iterdescendants()):
            if any(attr in node.attrib for attr in _STORED_FLAG_ATTRIBUTES):
                return True
    for nested in getattr(unit, "units", ()) or ():
        if nested is not unit and _has_stored_flags(nested):
            return True
    return False


def _sync_xliff_unit_namespace(unit: object, namespace: str) -> None:
    """Keep a unit and its nested XML in the store namespace."""
    element = getattr(unit, "xmlelement", None)
    if element is None:
        return
    cast("Any", unit).namespace = namespace
    for node in element.iter():
        if not isinstance(node.tag, str):
            continue
        qname = etree.QName(node)
        if (
            qname.namespace
            and qname.namespace != namespace
            and qname.namespace in _XLIFF_DOCUMENT_NAMESPACES
        ):
            node.tag = namespaced(namespace, qname.localname)
    for child in getattr(unit, "units", ()) or ():
        if child is not unit:
            _sync_xliff_unit_namespace(child, namespace)


def _rebind_nested_xml(unit: object) -> None:
    """Point nested wrappers at descendants of the copied parent XML tree."""
    element = getattr(unit, "xmlelement", None)
    nested = getattr(unit, "units", None)
    namespaced = getattr(unit, "namespaced", None)
    if element is None or not nested or not callable(namespaced):
        return
    descendants = list(element.iterdescendants(namespaced("trans-unit")))
    children = [child for child in nested if child is not unit]
    if len(descendants) != len(children):
        return
    for child, descendant in zip(children, descendants, strict=True):
        cast("Any", child).xmlelement = descendant
        _rebind_nested_xml(child)


def _detach_flag_storage(unit: object, template: object) -> None:
    """Give a cloned unit its own flag storage before flags are removed."""
    unit_xml = getattr(unit, "xmlelement", None)
    template_xml = getattr(template, "xmlelement", None)
    copied_xml = False
    if unit_xml is not None and unit_xml is template_xml:
        cast("Any", unit).xmlelement = deepcopy(unit_xml)
        copied_xml = True
    unit_comments = getattr(unit, "typecomments", None)
    template_comments = getattr(template, "typecomments", None)
    if unit_comments is not None and unit_comments is template_comments:
        cast("Any", unit).typecomments = list(unit_comments)
    nested = getattr(unit, "units", None)
    template_nested = getattr(template, "units", None)
    if not nested or not template_nested:
        return
    if nested is template_nested:
        nested = [copy(item) for item in nested]
        cast("Any", unit).units = nested
    if copied_xml:
        _rebind_nested_xml(unit)
    for child, template_child in zip(nested, template_nested, strict=False):
        if child is not unit:
            _detach_flag_storage(child, template_child)


def _clear_stored_flags(unit: object) -> bool:
    """Remove flags stored on a translate-toolkit unit."""
    changed = False
    comments = getattr(unit, "typecomments", None)
    if comments:
        cast("Any", unit).typecomments = []
        changed = True
    element = getattr(unit, "xmlelement", None)
    if element is not None:
        for node in (element, *element.iterdescendants()):
            for attr in _STORED_FLAG_ATTRIBUTES:
                if attr in node.attrib:
                    del node.attrib[attr]
                    changed = True
    for nested in getattr(unit, "units", ()) or ():
        if nested is not unit and _clear_stored_flags(nested):
            changed = True
    return changed


class TTKitUnit[U: TranslateToolkitUnit, F: "BaseTTKitFormat"](TranslationUnit[U, F]):
    @cached_property
    def locations(self):
        """Return a comma-separated list of locations."""
        return ", ".join(self.mainunit.getlocations())

    @cached_property
    def source(self):
        """Return source string from a Translate Toolkit unit."""
        if self.template is not None:
            return get_string(self.template.target)
        return get_string(self.unit.source)

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            if self.parent.is_template and self.template is not None:
                return get_string(self.template.target)
            return ""
        return get_string(self.unit.target)

    @cached_property
    def context(self):
        """
        Return context of message.

        In some cases we have to use ID here to make all the back-ends consistent.
        """
        return self.mainunit.getcontext()

    @cached_property
    def notes(self):
        """Return notes or notes from units."""
        comment = ""

        if self.has_unit():
            comment = self.unit.getnotes()

        if self.template is not None:
            # Avoid duplication in case template has same notes
            template_comment = self.template.getnotes()
            if template_comment != comment:
                comment = f"{template_comment}\n{comment}"

        return comment

    def is_translated(self):
        """Check whether unit is translated."""
        if not self.has_unit():
            return False
        return self.unit.istranslated()

    def is_fuzzy(self, fallback: bool = False) -> bool:
        """Check whether unit needs editing."""
        if not self.has_unit():
            return fallback
        if not self.has_translation():
            return False
        # Most of the formats do not support this, but they
        # happily return False
        if STATE_FUZZY in self.parent.additional_states:
            return self.unit.isfuzzy()
        return fallback

    def has_content(self) -> bool:
        """Check whether unit has content."""
        return (
            not self.mainunit.isheader()
            and not self.mainunit.isblank()
            and not self.mainunit.isobsolete()
        )

    def is_readonly(self) -> bool:
        return not self.mainunit.istranslatable()

    def set_target(self, target: str | list[str]) -> None:
        """Set translation unit target."""
        self._invalidate_target()
        if isinstance(target, list):
            target = multistring(target)
        self.unit.target = target

    def set_state(self, state) -> None:
        """Set fuzzy /approved flag on translated unit."""
        if "flags" in self.__dict__:
            del self.__dict__["flags"]
        self.unit.markfuzzy(state in FUZZY_STATES)
        if hasattr(self.unit, "markapproved"):
            self.unit.markapproved(state == STATE_APPROVED)

    def get_stored_content(self) -> tuple[object, ...]:
        content = super().get_stored_content()
        if not self.has_unit():
            return content
        # Include serialized unit where available to catch markup changes
        # which are not exposed through the wrapper, such as XLIFF states or
        # gettext previous strings.
        unit = self.unit
        if hasattr(unit, "xmlelement"):
            return *content, etree.tostring(unit.xmlelement)
        if isinstance(unit, pocommon.pounit):
            return *content, str(unit)
        return content

    def get_extra_flags(self) -> Generator[str | etree._Element | Flags]:
        """
        Return flags from unit.

        We currently extract from XML.
        """
        yield from super().get_extra_flags()
        if self.has_unit() and hasattr(self.unit, "xmlelement"):
            yield self.unit.xmlelement
        if self.template is not None and hasattr(self.template, "xmlelement"):
            yield self.template.xmlelement

    def drop_stored_flags(self) -> bool:
        if not self.has_unit():
            return False
        self._detach_shared_flag_storage()
        changed = _clear_stored_flags(self.unit)
        if changed:
            self.invalidate_all_caches()
        return changed

    def _detach_shared_flag_storage(self) -> None:
        """Give the cloned unit its own flag storage before flags are removed."""
        if self.template is None or not self.has_unit():
            return
        if not _has_stored_flags(self.unit) and not _has_stored_flags(self.template):
            return
        _detach_flag_storage(self.unit, self.template)

    def clone_template(self) -> None:
        super().clone_template()

        # do not copy notes from the template (#11133)
        self.unit.removenotes()
        # Flags stay on the source unit and are inherited from the template (#22992).
        self.drop_stored_flags()

    def untranslate(self, language) -> None:
        target: str | list[str]
        target = [""] * language.plural.number if self.mainunit.hasplural() else ""
        self.set_target(target)
        self.set_state(STATE_EMPTY)

    @cached_property
    def line_number(self) -> int | None:
        """Return line number from a TTKit unit."""
        if not self.has_unit() or not self.parent.supports_line_number:
            return None
        return self.unit.line_number


class KeyValueUnit[U: phpunit | propunit, F: "TTKitFormat"](TTKitUnit[U, F]):
    @cached_property
    def source(self):
        """Return source string from a Translate Toolkit unit."""
        if self.template is not None:
            return get_string(self.template.source)
        if not self.has_unit():
            raise MissingTemplateError
        return get_string(self.unit.name)

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            return ""
        return get_string(self.unit.source)

    @cached_property
    def context(self):
        """
        Return context of message.

        In some cases we have to use ID here to make all the back-ends consistent.
        """
        context = super().context
        if not context:
            return self.mainunit.getid()
        return context

    def is_translated(self):
        """Check whether unit is translated."""
        if not self.has_unit():
            return False
        # The hasattr check here is needed for merged storages
        # where template is different kind than translations
        if hasattr(self.unit, "value"):
            return not self.unit.isfuzzy() and self.unit.value
        return self.unit.istranslated()

    def set_target(self, target: str | list[str]) -> None:
        """Set translation unit target."""
        super().set_target(target)
        # Empty targets serialize as the stored source. Use the setter to
        # invalidate any cached representation of that source.
        if not target:
            self.unit.source = self.unit.target


class BaseTTKitFormat[S: TranslationStore, U: TranslateToolkitUnit, T: TTKitUnit](
    TranslationFormat[S, U, T]
):
    unit_class: ClassVar[type[T]] = TTKitUnit  # type: ignore[assignment]
    loader: ClassVar[tuple[str, str] | dict[str, tuple[str, str]] | type[S]] = ("", "")
    set_context_bilingual = True
    # Use settarget/setsource to set language as well
    use_settarget = False
    plural_preference: tuple[int, ...] | None = (Plural.SOURCE_CLDR,)

    @staticmethod
    def serialize(
        store: TranslationStore, file_format_params: FileFormatParams | None = None
    ) -> bytes:
        """Serialize given Translate Toolkit store."""
        result = bytes(store)
        newline = XMLFinalNewline.get_value(file_format_params)
        if not isinstance(store, LISAfile) or newline == "default":
            return result

        # Change only the encoded suffix, preserving the rest of the output,
        # including its BOM and the byte order of UTF-16 and UTF-32 files.
        encoding = lookup(store.encoding).name
        if encoding == "utf-16":
            encoding = "utf-16-le" if result.startswith(BOM_UTF16_LE) else "utf-16-be"
        elif encoding == "utf-32":
            encoding = "utf-32-le" if result.startswith(BOM_UTF32_LE) else "utf-32-be"
        elif encoding == "utf-8-sig":
            encoding = "utf-8"
        text = result.decode(encoding)
        stripped = text.rstrip("\r\n")
        suffix_length = len(text[len(stripped) :].encode(encoding))
        if suffix_length:
            result = result[:-suffix_length]
        if newline == "include":
            endings = re.findall(r"\r\n|\r|\n", text)
            result += (endings[-1] if endings else "\n").encode(encoding)
        return result

    def fixup(self, store) -> None:
        """Perform optional fixups on store."""
        if (encoding := self.get_encoding()) is not None and encoding != "auto":
            store.encoding = encoding
        # This gets already native language code, so no conversion is needed
        if self.language_code is not None:
            store.settargetlanguage(self.language_code)
        if self.source_language is not None:
            store.setsourcelanguage(self.source_language)

    def get_encoding(self) -> str | None:
        return get_encoding_param(self.format_id, self.file_format_params)

    def load(
        self,
        storefile: str | IO[bytes],
        template_store: TranslationFormat | None,
    ) -> S:
        """Load file using defined loader."""
        from weblate.trans.file_format_params import (  # ruff: ignore[import-outside-top-level]
            get_params_for_file_format,
        )

        store: S

        if isinstance(storefile, TranslationStore):
            # Used by XLSX writer
            store = storefile  # type: ignore[assignment]
        else:
            store = self.parse_store(storefile)

        for format_param_class in get_params_for_file_format(self.format_id):
            format_param_class().setup_store(store, **self.file_format_params)
        return store

    def parse_store(self, storefile) -> S:
        raise NotImplementedError

    def get_format_class_kwargs(self) -> dict[str, Any]:
        return {}

    def get_unit_class_kwargs(self) -> dict[str, Any]:
        return {}

    def add_unit(self, unit: TranslationUnit) -> None:
        """Add new unit to underlying store."""
        if isinstance(self.store, LISAfile):
            # LISA based stores need to know this
            self.store.addunit(unit.unit, new=True)
        else:
            self.store.addunit(unit.unit)

    def remove_duplicate_unit(self, unit: T) -> str | None:
        """Remove duplicate unit from Translate Toolkit store."""
        ttkit_unit = unit.unit
        xmlelement = getattr(ttkit_unit, "xmlelement", None)
        if xmlelement is None:
            return super().remove_duplicate_unit(unit)

        for index, existing in enumerate(self.store.units):
            if existing is ttkit_unit:
                del self.store.units[index]
                break
        else:
            return super().remove_duplicate_unit(unit)

        with contextlib.suppress(AttributeError, KeyError, ValueError):
            self.store.remove_unit_from_index(ttkit_unit)

        parent = xmlelement.getparent()
        if parent is not None:
            parent.remove(xmlelement)
        return None

    def save_content(self, handle: IO[bytes]) -> None:
        """Store content to file."""
        if (
            isinstance(self.store, LISAfile)
            and XMLFinalNewline.get_value(self.file_format_params) != "default"
        ):
            handle.write(self.serialize(self.store, self.file_format_params))
        else:
            self.store.serialize(handle)

    def save(self) -> None:
        """Save underlying store to disk."""
        if not isinstance(self.storefile, str):
            msg = "Can save only to a file."
            raise TypeError(msg)
        self.save_atomic(
            self.storefile, self.save_content, repo_temp_dir=self.repo_temp_dir
        )

    def is_valid(self) -> bool:
        """
        Check whether store seems to be valid.

        In some cases Translate Toolkit happily "parses" the file, even though it really
        did not do so (e.g. gettext parser on a random textfile).
        """
        if not super().is_valid():
            return False
        return self.store is not None

    def construct_unit(self, source: str | multistring):
        if self.use_settarget and self.source_language:
            # Setting source on LISAunit will make it use default language
            unit = self.store.UnitClass(None, **self.get_unit_class_kwargs())
            unit.setsource(source, self.source_language)
        elif hasattr(self.store, "wrapper"):
            # gettext PO
            unit = self.store.UnitClass(
                source, wrapper=self.store.wrapper, **self.get_unit_class_kwargs()
            )
        else:
            unit = self.store.UnitClass(source, **self.get_unit_class_kwargs())
        # Needed by some formats (Android) to set target
        # ruff: ignore[private-member-access]
        unit._store = self.store
        return unit

    def create_unit_key(
        self, key: str, source: str | list[str] | multistring
    ) -> str | multistring:
        return key

    @cached_property
    def _validate_source_key(self) -> Callable[[str], None]:
        """Share the parsed target index and padding budget across queued writes."""
        return self.get_new_context_validator()

    def create_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ):
        # Make sure target is a string
        if target is None:
            target = ""
        # Process source
        desired_source: str | multistring
        if isinstance(source, list):
            # Single string passed plain or multistring
            desired_source = source[0] if len(source) == 1 else multistring(source)
        else:
            # This is string
            desired_source = source

        # The initial source needs to be different for monolingual files
        initial_source: str | multistring
        if self.is_template or self.template_store:
            if isinstance(desired_source, str):
                initial_source = desired_source
            else:
                initial_source = desired_source.strings[0]
        else:
            initial_source = desired_source

        # Process target
        if isinstance(target, list):
            target = target[0] if len(target) == 1 else multistring(target)

        # Build the unit
        unit = self.construct_unit(initial_source)

        # Monolingual translation
        if self.is_template or self.template_store:
            unit.setid(key)
            if isinstance(unit, csvunit):
                unit.setcontext(key)
            target = desired_source
            desired_source = self.create_unit_key(key, desired_source)
        # Bilingual translation
        elif isinstance(unit, tbxunit | Xliff1Unit | Xliff2Unit | RESJSONUnit) and key:
            unit.setid(key)
        elif self.set_context_bilingual and key:
            unit.setcontext(key)
        elif isinstance(unit, BaseJsonUnit):
            # Recheck source-derived keys when writing previously queued units.
            if self.has_hierarchical_contexts:
                self._validate_source_key(str(initial_source))
            unit.setid(initial_source)

        if self.use_settarget and self.source_language:
            unit.setsource(desired_source, self.source_language)
        elif self.is_template or self.template_store or self.use_settarget:
            # Set source only if needed, it has performance hit in many formats because
            # it is wrapped/rendered here.
            unit.source = desired_source

        if self.use_settarget and self.language_code:
            unit.settarget(target, self.language_code)
        else:
            unit.target = target

        return unit

    def untranslate_store(
        self, language: Language, file_format_params: FileFormatParams | None = None
    ) -> None:
        """Remove translations from Translate Toolkit store."""
        self.store.settargetlanguage(self.get_language_code(language.code))

        for unit in self.content_units:
            if unit.is_translated():
                unit.untranslate(language)

    @classmethod
    def get_new_file_content(cls, encoding: str | None = None):
        result = cls.get_new_translation(encoding)
        if isinstance(result, str):
            result = result.encode()
        return result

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
        if base:
            # Parse file
            store = cls(base, file_format_params=file_format_params)
            if callback:
                callback(store)
            store.untranslate_store(language, file_format_params=file_format_params)
            if cls.monolingual:
                store.drop_stored_unit_flags()
            cls.save_atomic(filename, store.save_content)
        elif cls.empty_file_template is not None:
            content = cls.get_new_file_content(
                get_encoding_param(cls.format_id, file_format_params)
            )
            if issubclass(cls, TTKitFormat) and issubclass(cls.get_class(), LISAfile):
                store = cls(BytesIO(content), file_format_params=file_format_params)
                cls.save_atomic(filename, store.save_content)
            else:

                def write_content(handle: IO[bytes]) -> None:
                    handle.write(content)

                cls.save_atomic(filename, write_content)
        else:
            msg = "Not supported"
            raise ValueError(msg)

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
        if not base:
            if cls.create_empty_bilingual:
                return True
            return monolingual and cls.empty_file_template is not None
        try:
            if not fast:
                cls(
                    base,
                    file_format_params=file_format_params,
                    file_validator=file_validator,
                )
        except Exception as exception:
            if errors is not None:
                errors.append(exception)
            if not is_expected_parse_error(exception):
                report_error("File-parsing error")
            return False
        return os.path.exists(base)

    @property
    def all_store_units(self):
        """Wrapper for all store unit filtering out obsolete."""
        return (
            unit
            for unit in self.store.units
            if not unit.isobsolete() and not unit.isheader()
        )

    # pylint: disable-next=useless-return
    def delete_unit(self, ttkit_unit) -> str | None:
        self.store.removeunit(ttkit_unit)
        return None


class TTKitFormat[S: TranslationStore, U: TranslateToolkitUnit, T: TTKitUnit](
    BaseTTKitFormat[S, U, T]
):
    limit_parse_units: ClassVar[bool] = False

    @classmethod
    def validate_context(cls, context: str) -> None:
        """Validate keys using a new file when no existing store is available."""
        content = cls.get_new_file_content()
        if content is None:
            content = bytes(cls.get_class()())
        cls(BytesIO(content), is_template=True).validate_new_context(context)

    def validate_new_context(
        self,
        context: str,
        pending_contexts: Iterable[str] | None = None,
        *,
        unit: U | None = None,
    ) -> None:
        """Validate an identifier using the store's dialect and encoding."""
        try:
            if unit is None:
                unit = self.construct_unit(context)
                # Properties constructors need the store's effective encoding.
                unit._store = self.store  # ruff: ignore[private-member-access]
            unit.validate_id(context)
        except (ValueError, TypeError) as error:
            raise ValidationError(
                gettext("The key cannot be represented in this file format.")
            ) from error

    @classmethod
    def get_class(cls, encoding: str | None = None) -> type[S]:
        """Return class for handling this module."""
        # Direct class
        if inspect.isclass(cls.loader):
            return cls.loader

        if isinstance(cls.loader, dict):
            # With encoding variants
            if encoding in cls.loader:
                module_name, class_name = cls.loader[encoding]
            else:
                # Defensive fallback for missing/unknown encoding values.
                module_name, class_name = next(iter(cls.loader.values()))
        elif isinstance(cls.loader, tuple):
            # Tuple style loader, import from translate toolkit
            module_name, class_name = cls.loader
        else:
            msg = f"Invalid loader: {cls.loader}"
            raise TypeError(msg)

        if "." not in module_name:
            module_name = f"translate.storage.{module_name}"
        module = importlib.import_module(module_name)
        # Get the class
        return getattr(module, class_name)

    def get_store_instance(self, **kwargs) -> S:
        kwargs.update(self.get_format_class_kwargs())
        store = self.get_class(self.get_encoding())(**kwargs)

        # Apply possible fixups
        self.fixup(store)

        return store

    def parse_store(self, storefile) -> S:
        """Parse the store."""
        store = self.get_store_instance()

        # Read the content
        if isinstance(storefile, str):
            content = Path(storefile).read_bytes()
        else:
            content = storefile.read()

        # Parse the content
        parse_limit = (
            toolkit_unit_limit() if self.limit_parse_units else contextlib.nullcontext()
        )
        with parse_limit:
            store.parse(content)

        return store

    @classmethod
    def mimetype(cls):
        """Return most common media type for format."""
        return cls.get_class().Mimetypes[0]

    @classmethod
    def extension(cls):
        """Return most common file extension for format."""
        return cls.get_class().Extensions[0]


class ZeroCLDRPluralMixin(TranslationFormat):
    supports_plural: bool = True
    plural_preference: tuple[int, ...] | None = (Plural.SOURCE_CLDR,)

    def get_plural(self, language: Language) -> Plural:
        """Return matching plural object."""
        return self.get_zero_plural(language)

    @classmethod
    def get_zero_plural(cls, language: Language) -> Plural:
        """Resolve current zero-plural rules without loading a translation file."""
        plural = cls.get_plural_by_preference(language)
        if plural.type in ZERO_PLURAL_TYPES:
            return plural

        plural_formula = FORMULA_WITH_ZERO[plural.formula]
        plural_number = plural.number + 1

        plural_zero, created = language.plural_set.get_or_create(
            source=Plural.SOURCE_CLDR_ZERO,
            defaults={
                "formula": plural_formula,
                "number": plural_number,
            },
        )
        if not created and (
            plural_zero.formula != plural_formula or plural_zero.number != plural_number
        ):
            # This is needed to handle updates to zero based plurals based on CLDR updates
            plural_zero.formula = plural_formula
            plural_zero.number = plural_number
            plural_zero.save()
        return plural_zero


class PropertiesUnit[U: propunit, F: "PropertiesBaseFormat"](KeyValueUnit[U, F]):
    """Wrapper for properties-based units."""

    @cached_property
    def locations(self) -> str:
        """Return a comma-separated list of locations."""
        return ""

    @cached_property
    def source(self):
        """Return source string from a Translate Toolkit unit."""
        if self.template is not None:
            return get_string(self.template.source)
        # Need to decode property encoded string
        return get_string(quote.propertiesdecode(self.unit.name))

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            return ""
        return get_string(self.unit.target or self.unit.source)


class BasePoUnit[U: pounit, F: BaseTTKitFormat](TTKitUnit[U, F]):
    """Wrapper for gettext PO unit."""

    # Fuzzy flag is not useful, it is exposed as state instead
    remove_flags: ClassVar[list[str]] = ["fuzzy"]

    def set_state(self, state) -> None:
        """Set fuzzy /approved flag on translated unit."""
        super().set_state(state)
        self.__dict__.pop("previous_source", None)
        if state not in FUZZY_STATES:
            self.unit.clear_previous()

    def get_extra_flags(self) -> Generator[str | etree._Element | Flags]:
        """
        Return flags from unit.

        We currently extract from typecomments.
        """
        yield from super().get_extra_flags()
        # After a template clone, mainunit is the new translation unit. Source
        # flags still have to come from the template.
        if self.template is not None and self.mainunit is not self.template:
            yield from self.template.typecomments
        yield from self.mainunit.typecomments

    @cached_property
    def previous_source(self):
        """Return previous message source if there was any."""
        if not self.is_fuzzy():
            return ""
        return get_string(self.unit.prev_source)

    @cached_property
    def locations(self):
        """
        Return comma separated list of locations.

        Here we clean up Sphinx-generated "docstring of ..." part.
        """
        locations = " ".join(self.mainunit.getlocations())
        locations = PO_DOCSTRING_LOCATION.sub("", locations)
        return ", ".join(locations.split())


class PoUnit[U: pounit, F: "PoFormat"](BasePoUnit[U, F]):
    pass


class PoMonoUnit(PoUnit):
    @cached_property
    def context(self):
        """
        Return context of message.

        In some cases we have to use ID here to make all the backends consistent.
        """
        # Monolingual PO files
        if self.template is not None:
            context = self.template.getcontext()
            source = self.template.source
            if source and context:
                return f"{context}.{source}"
            return source or context
        return super().context

    @cached_property
    def notes(self):
        result = []
        notes = super().notes
        if notes:
            result.append(notes)
        # Use unit context as note only in case source is present, otherwise
        # it is used as a context (see above)
        if self.template is not None and self.template.source:
            context = self.template.getcontext()
            if context:
                result.append(context)
        return "\n".join(result)

    def set_target(self, target: str | list[str]) -> None:
        """Set translation unit target."""
        # Add blank msgid_plural to store plural
        if isinstance(target, list | multistring) and not self.unit.hasplural():
            self.unit.msgid_plural = ['""']

        super().set_target(target)


class XliffUnit[U: TranslateToolkitXliffUnit, F: "BaseXliffFormat"](TTKitUnit[U, F]):
    """
    Wrapper unit for XLIFF.

    XLIFF is special in Translate Toolkit — it uses locations for what
    is context in other formats.
    """

    @staticmethod
    def get_unit_node(unit: U, element: str = "target"):
        return unit.xmlelement.find(unit.namespaced(element))

    def get_xliff_units(self) -> list[U]:
        # Iterate over poxliff sub-units, or main unit
        if self.has_unit():
            if hasattr(self.unit, "units"):
                return self.unit.units
            return [self.unit]
        return []

    def get_xliff_nodes(self):
        return (self.get_unit_node(unit) for unit in self.get_xliff_units())

    def get_xliff_states(self) -> set[str]:
        result = set()
        for node in self.get_xliff_nodes():
            if node is None:
                continue
            state = node.get("state", None)
            if state is not None:
                result.add(state)
        return result

    def get_xliff_state_qualifiers(self) -> set[str]:
        """Return set of state-qualifier values from target nodes."""
        result = set()
        for node in self.get_xliff_nodes():
            if node is None:
                continue
            state_qualifier = node.get("state-qualifier", None)
            if state_qualifier is not None:
                result.add(state_qualifier)
        return result

    def is_automatically_translated(self, fallback: bool = False) -> bool:
        """Check if unit is automatically translated based on state-qualifier."""
        state_qualifiers = self.get_xliff_state_qualifiers()
        return bool({"leveraged-mt", "mt-suggestion"}.intersection(state_qualifiers))

    def set_automatically_translated(self, value: bool) -> None:
        if self.is_automatically_translated() == value:
            return
        for node in self.get_xliff_nodes():
            if node is not None:
                if value:
                    node.set("state-qualifier", "leveraged-mt")
                else:
                    node.attrib.pop("state-qualifier", None)

    @cached_property
    def context(self):
        """
        Return context of message.

        Use resname if available as it usually is more interesting for the translator
        than ID.
        """
        resname = self.mainunit.xmlelement.get("resname")
        if resname:
            return resname
        return self.mainunit.getid().replace(ID_SEPARATOR, "///")

    def is_translated(self):
        """
        Check whether unit is translated.

        We replace Translate Toolkit logic here as the isfuzzy is pretty much wrong
        there, see is_fuzzy docs.
        """
        return self.has_translation()

    def is_fuzzy(self, fallback: bool = False) -> bool:
        """
        Check whether unit needs edit.

        The isfuzzy on XLIFF is really messing up the "approved" flag with "fuzzy"
        flag, leading to various problems.

        That's why we handle it on our own.
        """
        return self.has_translation() and bool(
            XLIFF_FUZZY_STATES.intersection(self.get_xliff_states())
        )

    def set_state(self, state) -> None:
        """Set fuzzy /approved flag on translated unit."""
        self.unit.markapproved(state == STATE_APPROVED)
        target_state = None
        if state in FUZZY_STATES:
            # Always set state for fuzzy
            target_state = "needs-translation"
        elif state == STATE_TRANSLATED:
            # Always set state for translated
            target_state = "translated"
        elif state == STATE_APPROVED:
            target_state = "final"
        elif self.get_xliff_states():
            # Only update state if it exists
            target_state = "new"

        if target_state:
            for xliff_node in self.get_xliff_nodes():
                if xliff_node is not None:
                    xliff_node.set("state", target_state)

    def is_approved(self, fallback: bool = False) -> bool:
        """Check whether unit is approved."""
        if not self.has_unit():
            return fallback
        if hasattr(self.unit, "isapproved"):
            return self.unit.isapproved()
        return fallback

    def has_content(self):
        """
        Check whether unit has content.

        For some reason, blank string does not mean non-translatable unit in XLIFF, so
        lets skip those as well.
        """
        return (
            not self.mainunit.isheader()
            and bool(self.source)
            and not self.mainunit.isobsolete()
        )

    def untranslate(self, language) -> None:
        super().untranslate(language)
        # Delete empty <target/> tag
        for xmlnode in self.get_xliff_nodes():
            if xmlnode is not None:
                xmlnode.getparent().remove(xmlnode)

    def set_target(self, target: str | list[str]) -> None:
        """Set translation unit target."""
        if (
            not self.has_unit() or self.get_unit_node(self.unit, "source") is None
        ) and self.parent.source_language:
            # Make sure source element is present, otherwise it breaks
            # translate-toolkit expectations.
            self.unit.set_source_dom(
                self.unit.createlanguageNode(self.parent.source_language, "", "source")
            )

        self._invalidate_target()
        if isinstance(target, list):
            target = multistring(target)
        had_preserve_by_id = _xml_space_preserve_by_id(self.unit)
        if self.template is not None:
            if self.parent.is_template:
                # Use source for monolingual files if editing template
                self.unit.source = target
            elif self.unit.source:
                # Update source to match current source
                self.unit.source = self.template.source
        # Always set target, even in monolingual template
        self.unit.target = target
        # Updating a cloned plural source rebuilds child units in the default
        # XLIFF namespace. Keep the saved tree in the store namespace.
        namespace = getattr(self.parent.store, "namespace", None)
        if isinstance(namespace, str) and namespace:
            _sync_xliff_unit_namespace(self.unit, namespace)
        self.apply_xml_whitespace_policy_to_unit_tree(
            self.unit,
            cast(
                "str",
                XMLWhitespaceHandling.get_value(self.parent.file_format_params),
            ),
            had_preserve_by_id=had_preserve_by_id,
        )

    def apply_xml_whitespace_policy_to_unit_tree(
        self,
        unit: TranslateToolkitXliffUnit,
        policy: str,
        *,
        had_preserve_by_id: dict[int, bool] | None = None,
    ) -> None:
        for node in _xliff_unit_tree(unit):
            _apply_xml_whitespace_policy(
                node,
                policy,
                had_preserve=(
                    None
                    if had_preserve_by_id is None
                    else had_preserve_by_id.get(id(node))
                ),
            )

    @cached_property
    def source(self):
        """Return source string from a Translate Toolkit unit."""
        if self.template is not None:
            # Use target if set, otherwise fall back to source
            if self.template.target:
                return get_string(self.template.target)
            return get_string(self.template.source)
        return get_string(self.unit.source)

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            return ""

        # Use source for monolingual base if target is not set
        if self.unit.target is None:
            if self.parent.is_template or isinstance(self.unit, csvunit):
                return get_string(self.unit.source)
            return ""

        return get_string(self.unit.target)


class RichXliffUnit(XliffUnit):
    """Wrapper unit for XLIFF with XML elements."""

    add_flags: ClassVar[list[str]] = ["xml-text"]

    @cached_property
    def source(self):
        """Return source string from a Translate Toolkit unit."""
        if self.template is not None:
            # Use target if set, otherwise fall back to source
            if self.template.target:
                return rich_to_xliff_string(self.template.rich_target)
            return rich_to_xliff_string(self.template.rich_source)
        return rich_to_xliff_string(self.unit.rich_source)

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            return ""

        # Use source for monolingual base if target is not set
        if self.unit.target is None:
            if self.parent.is_template:
                return rich_to_xliff_string(self.unit.rich_source)
            return ""

        return rich_to_xliff_string(self.unit.rich_target)

    def set_target(self, target: str | list[str]) -> None:
        """Set translation unit target."""
        self._invalidate_target()
        # Delete the empty target element
        if not target:
            for xmlnode in self.get_xliff_nodes():
                if xmlnode is not None:
                    xmlnode.getparent().remove(xmlnode)
            return
        converted: list[StringElem] | list[str]
        had_preserve_by_id = _xml_space_preserve_by_id(self.unit)
        try:
            converted = xliff_string_to_rich(target)
        except (XMLSyntaxError, TypeError, KeyError):
            # KeyError happens on missing attribute
            converted = target if isinstance(target, list) else [target]
        if self.template is not None:
            if self.parent.is_template:
                # Use source for monolingual files if editing template
                self.unit.rich_source = converted
            elif self.unit.source:
                # Update source to match current source
                self.unit.rich_source = self.template.rich_source
        # Always set target, even in monolingual template
        self.unit.rich_target = converted
        self.apply_xml_whitespace_policy_to_unit_tree(
            self.unit,
            cast(
                "str",
                XMLWhitespaceHandling.get_value(self.parent.file_format_params),
            ),
            had_preserve_by_id=had_preserve_by_id,
        )


class FlatXMLUnit(TTKitUnit):
    @cached_property
    def context(self):
        if self.template is not None:
            return self.template.source
        return self.mainunit.source

    @cached_property
    def source(self):
        return get_string(self.mainunit.target)

    def has_content(self):
        """
        Check whether unit has content.

        The attribute-less units will have context None.
        """
        if self.context is None:
            return False
        return super().has_content()


class MonolingualIDUnit(TTKitUnit):
    @cached_property
    def context(self):
        if self.template is not None:
            return self.template.getid()
        return self.mainunit.getcontext()


class TS1Item(BaseItem):
    """A translation item backed by a legacy Qt TS message element."""

    def __init__(self, context_name: str, message: etree._Element) -> None:
        self.context_name = context_name
        self.message = message

    def __copy__(self):
        return type(self)(self.context_name, deepcopy(self.message))

    @property
    def source(self) -> str:
        return QtTsParser.getmessagesource(self.message)

    @source.setter
    def source(self, value: str) -> None:
        node = self.message.find("source")
        if node is None:
            node = etree.SubElement(self.message, "source")
        node.text = value

    @property
    def target(self) -> str:
        return QtTsParser.getmessagetranslation(self.message)

    @target.setter
    def target(self, value: str) -> None:
        node = self.message.find("translation")
        if node is None:
            node = etree.SubElement(self.message, "translation")
        node.text = value

    @property
    def translation_type(self) -> str:
        return QtTsParser.getmessagetype(self.message)

    @translation_type.setter
    def translation_type(self, value: str) -> None:
        node = self.message.find("translation")
        if node is None:
            node = etree.SubElement(self.message, "translation")
        if value:
            node.set("type", value)
        else:
            node.attrib.pop("type", None)

    def getcontext(self) -> str:
        comment = QtTsParser.getmessagecomment(self.message)
        return "\n".join(filter(None, (self.context_name, comment)))

    def getid(self) -> str:
        return f"{self.getcontext()}{self.source}"

    def getnotes(self) -> str:
        return ""

    def removenotes(self) -> None:
        return

    def isobsolete(self) -> bool:
        return self.translation_type == "obsolete"


class TS1Store(BaseStore):
    """Store adapter for translate-toolkit's legacy Qt TS parser."""

    units: list[TS1Item]

    def __init__(self, storefile: str | IO[bytes]) -> None:
        self.parser = QtTsParser(cast("TSInput", storefile))
        self.units = [
            TS1Item(context_name, message)
            for context_name, messages in self.parser.iteritems()
            for message in messages
        ]

    def addunit(self, unit: TS1Item) -> None:
        context = self.parser.getcontextnode(unit.context_name)
        if context is None:
            context = etree.SubElement(self.parser.documentElement, "context")
            etree.SubElement(context, "name").text = unit.context_name
            self.parser.knowncontextnodes[unit.context_name] = context
        context.append(unit.message)
        self.units.append(unit)

    def removeunit(self, unit: TS1Item) -> None:
        parent = unit.message.getparent()
        if parent is not None:
            parent.remove(unit.message)
        self.units.remove(unit)

    def serialize(self) -> bytes:
        return self.parser.getxml().encode()


class TS1Unit(TranslationUnit[TS1Item, "TS1Format"]):
    """Weblate unit wrapper for legacy Qt TS messages."""

    @cached_property
    def source(self) -> str:
        if self.template is not None:
            return self.template.target or self.template.source
        return self.unit.source

    @cached_property
    def target(self) -> str:
        if not self.has_unit():
            return ""
        if self.unit.translation_type != "unfinished" and not self.unit.target:
            return self.source
        return self.unit.target

    @cached_property
    def context(self) -> str:
        if self.template is not None:
            return self.template.getid()
        return self.mainunit.getcontext()

    def is_translated(self) -> bool:
        if not self.has_unit():
            return False
        return self.unit.translation_type != "unfinished" or bool(self.unit.target)

    def is_fuzzy(self, fallback: bool = False) -> bool:
        if not self.has_unit():
            return fallback
        return self.unit.translation_type == "unfinished" and bool(self.unit.target)

    def has_content(self) -> bool:
        return bool(self.mainunit.getid()) and not self.mainunit.isobsolete()

    def set_target(self, target: str | list[str]) -> None:
        self._invalidate_target()
        if isinstance(target, list):
            target = target[0]
        self.unit.target = target

    def set_state(self, state) -> None:
        self.unit.translation_type = (
            "unfinished" if state == STATE_EMPTY or state in FUZZY_STATES else ""
        )


class TS2Unit(MonolingualIDUnit):
    @cached_property
    def source(self):
        if self.template is None and self.mainunit.hasplural():
            # Need to apply special magic for plurals here
            # as there is no singular/plural in the source string
            source = self.unit.source
            return get_string([source.replace("(s)", ""), source.replace("(s)", "s")])
        return super().source

    @cached_property
    def locations(self):
        """Return a comma-separated list of locations."""
        result = super().locations
        # Do not try to handle relative locations in Qt TS, see
        # https://doc.qt.io/qt-6/linguist-ts-file-format.html
        if LOCATIONS_RE.match(result):
            return ""
        return result

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            return ""
        if not self.unit.isreview() and not self.unit.istranslated():
            # For Qt ts, empty translated string means source should be used
            return self.source
        return super().target

    def is_translated(self):
        """Check whether unit is translated."""
        if not self.has_unit():
            return False
        # For Qt ts, empty translated string means source should be used
        return not self.unit.isreview() or self.unit.istranslated()

    def set_state(self, state) -> None:
        """Set fuzzy /approved flag on translated unit."""
        super().set_state(state)
        if state == STATE_EMPTY:
            # We need to mark all units as fuzzy to get
            # type="unfinished" on empty strings, which are otherwise
            # treated as translated same as source
            self.unit.markfuzzy(True)


class MonolingualSimpleUnit(MonolingualIDUnit):
    @cached_property
    def locations(self) -> str:
        return ""

    @cached_property
    def source(self):
        if self.template is None:
            return self.mainunit.getid().lstrip(".")
        return get_string(self.template.target)

    def has_content(self) -> bool:
        return not self.mainunit.isheader()

    def is_readonly(self) -> bool:
        return False


class JSONUnit(MonolingualSimpleUnit):
    @cached_property
    def context(self):
        context = super().context
        if context.startswith("."):
            return context[1:]
        return context


class PlaceholdersJSONUnit(JSONUnit):
    @cached_property
    def flags(self):
        flags = super().flags
        placeholders = self.mainunit.placeholders
        if not placeholders:
            return flags

        if isinstance(placeholders, list):
            # golang placeholders
            placeholder_ids = [f"{{{p['id']}}}" for p in placeholders]
        else:
            # WebExtension placeholders
            placeholder_ids = [f"${key.upper()}$" for key in placeholders]
            flags.merge("case-insensitive")
        flags.set_values("placeholders", *placeholder_ids)
        return flags


class WeblateCSVUnit(csvunit):
    """CSV unit preserving Weblate-specific import/export metadata."""

    def __init__(self, source=None) -> None:
        super().__init__(source)
        self.source_plural_form = ""
        self.target_plural_form = ""
        self.target_plural_forms: tuple[int, ...] = ()
        self.plural_rows: tuple[WeblateCSVUnit, ...] = ()
        self.id_hash = ""

    def add_spreadsheet_escape(self, value):
        """Use the same formula detection as other Weblate CSV exports."""
        if isinstance(value, str) and csv_starts_with_formula(value):
            return f"'{value}"
        return value

    def fromdict(self, cedict, encoding="utf-8") -> None:
        super().fromdict(cedict, encoding=encoding)
        for field in (CSV_SOURCE_PLURAL_FORM, CSV_TARGET_PLURAL_FORM, CSV_ID_HASH):
            value = cedict.get(field)
            if value is not None:
                setattr(self, field, value)

    def todict(self, **kwargs):
        result = super().todict(**kwargs)
        for field in (CSV_SOURCE_PLURAL_FORM, CSV_TARGET_PLURAL_FORM, CSV_ID_HASH):
            result[field] = str(getattr(self, field, "") or "")
        return result


class WeblateCSVFile(csvfile):
    UnitClass = WeblateCSVUnit
    _parsed_rows: int | None = None

    def parse(
        self,
        csvsrc: bytes,
        sample_length: int | None = 1024,
        *,
        dialect: Dialect | None = None,
        has_header: bool | None = None,
    ) -> None:
        """Bound data rows while the parser builds the store."""
        self._parsed_rows = 0
        try:
            super().parse(
                csvsrc,
                sample_length=sample_length,
                dialect=dialect,
                has_header=has_header,
            )
        finally:
            self._parsed_rows = None

    def addunit(self, unit: WeblateCSVUnit) -> None:
        if self._parsed_rows is not None:
            self._parsed_rows += 1
            max_rows = settings.TRANSLATION_MAX_UNITS
            if self._parsed_rows > max_rows:
                raise TranslationLimitError(
                    gettext(
                        "CSV file exceeds the maximum allowed count of %d data rows."
                    )
                    % max_rows
                )
        super().addunit(unit)


CSVPluralGroupKey = int


class CSVUnit(MonolingualSimpleUnit):
    def _get_int_metadata(
        self,
        field: str,
        *,
        allow_negative: bool = False,
        max_value: int | None = None,
    ) -> int | None:
        return _parse_csv_int_metadata(
            self.mainunit,
            field,
            allow_negative=allow_negative,
            max_value=max_value,
        )

    @cached_property
    def import_id_hash(self) -> int | None:
        return _get_csv_import_id_hash(self.mainunit)

    @cached_property
    def id_hash(self) -> int:
        import_id_hash = self.import_id_hash
        if import_id_hash is not None:
            return import_id_hash
        return super().id_hash

    @cached_property
    def source_plural_form(self) -> int | None:
        return self._get_int_metadata(
            CSV_SOURCE_PLURAL_FORM, max_value=_CSV_MAX_PLURAL_FORMS
        )

    @cached_property
    def target_plural_form(self) -> int | None:
        return self._get_int_metadata(
            CSV_TARGET_PLURAL_FORM, max_value=_CSV_MAX_PLURAL_FORMS
        )

    @cached_property
    def target_plural_forms(self) -> tuple[int, ...]:
        return tuple(getattr(self.mainunit, "target_plural_forms", ()))

    @staticmethod
    def unescape_csv(string, *, escape_formulas: bool = False):
        r"""
        Remove Excel-specific escaping from CSV.

        See weblate.formats.exporters.CSVExporter.string_filter

        Note: | is replaced by \ in the condition as it is escaped
        """
        if (
            len(string) > 2
            and string[0] == "'"
            and string[-1] == "'"
            and (string[1] == "\\" or csv_starts_with_formula(string[1:-1]))
        ):
            return get_string(string[1:-1].replace("\\|", "|"))
        if (
            escape_formulas
            and len(string) > 1
            and string[0] == "'"
            and csv_starts_with_formula(string[1:])
        ):
            return get_string(string[1:])
        return get_string(string)

    def _unescape_csv(self, string):
        return self.unescape_csv(
            string,
            escape_formulas=CSVFormulaEscaping.get_value(
                self.parent.file_format_params
            ),
        )

    @cached_property
    def context(self):
        def get_context(unit):
            if unit.id:
                return unit.id
            if unit.context:
                return unit.context
            return unit.getid()

        # Needed to avoid Translate Toolkit construct ID
        # as context\04source
        if self.template is not None:
            return get_context(self.template)
        if self.parent.is_template:
            return get_context(self.unit)
        return self._unescape_csv(self.mainunit.getcontext())

    @cached_property
    def locations(self):
        return self.mainunit.location

    @cached_property
    def source(self):
        # Needed to avoid Translate Toolkit construct ID
        # as context\04source
        if self.template is None:
            return self._unescape_csv(get_string(self.mainunit.source))
        return self._unescape_csv(super().source)

    @cached_property
    def target(self):
        if (
            not self.parent.is_template
            and self.template is not None
            and self.has_unit()
            and "target" not in self.parent.store.fieldnames
        ):
            # Use source if target is not stored
            target = get_string(self.unit.source)
        else:
            target = super().target
        return self._unescape_csv(target)

    def set_target(self, target: str | list[str]) -> None:
        plural_rows = getattr(self.mainunit, "plural_rows", ())
        if plural_rows:
            self._invalidate_target()
            if isinstance(target, multistring):
                target_forms = [str(target), *target.extra_strings]
            elif isinstance(target, list):
                target_forms = target
            else:
                target_forms = [target]
            self.unit.target = multistring(target_forms)
            for row in plural_rows:
                target_form = self._get_row_plural_form(row)
                if target_form < len(target_forms):
                    row.target = target_forms[target_form]
                else:
                    row.target = ""
            return

        super().set_target(target)
        if (
            self.template is not None
            and not self.parent.is_template
            and "target" not in self.parent.store.fieldnames
        ):
            # Update source for bilingual as CSV fields can contain just source
            self.unit.source = self.unit.target
        if (
            self.template is not None
            and not self.parent.is_template
            and "context" not in self.parent.store.fieldnames
        ):
            # Update source for monolingual fields without context field,
            # using the computed context property which correctly returns the key
            # (e.g. via getid() on the template) rather than the raw TT context field
            # which may be empty when "source" acts as the key column.
            self.unit.source = self.context

    def set_state(self, state) -> None:
        super().set_state(state)
        for row in getattr(self.mainunit, "plural_rows", ()):
            row.markfuzzy(state in FUZZY_STATES)

    @staticmethod
    def _get_row_plural_form(row: WeblateCSVUnit) -> int:
        return _get_csv_target_plural_form(row)

    def is_fuzzy(self, fallback: bool = False) -> bool:
        # Report fuzzy state only if present in the fields
        if "fuzzy" not in self.parent.store.fieldnames:
            return fallback
        return super().is_fuzzy()


class CSVPluralGroup(TypedDict):
    first: WeblateCSVUnit
    import_id_hash: int
    rows: list[WeblateCSVUnit]
    source_forms: dict[int, str]
    target_forms: dict[int, str]


class RESXUnit(TTKitUnit):
    @cached_property
    def locations(self) -> str:
        return ""

    @cached_property
    def context(self):
        if self.template is not None:
            return self.template.getid()
        return self.unit.getid()

    @cached_property
    def source(self):
        if self.template is None:
            return self.mainunit.getid()
        return get_string(self.template.target)


class PHPUnit[U: phpunit, F: "PhpFormat"](KeyValueUnit[U, F]):
    @cached_property
    def locations(self) -> str:
        return ""

    @cached_property
    def source(self):
        if self.template is not None:
            return get_string(self.template.source)
        return get_string(self.unit.getid())

    @cached_property
    def target(self):
        if not self.has_unit():
            return ""
        return get_string(self.unit.target or self.unit.source)


class INIUnit(TTKitUnit):
    @cached_property
    def locations(self) -> str:
        return ""

    @cached_property
    def context(self):
        if self.template is not None:
            return self.template.location
        return self.unit.location

    def has_content(self) -> bool:
        return True

    def is_readonly(self) -> bool:
        return False


class AndroidUnit(MonolingualIDUnit):
    """Wrapper unit for Android Resource."""

    def get_markup_reference_unit(self) -> AndroidResourceUnit:
        """Use the template shape to derive markup behavior whenever possible."""
        if self.template is not None:
            return cast("AndroidResourceUnit", self.template)
        return cast("AndroidResourceUnit", self.mainunit)

    def get_target_markup_mode(self) -> str:
        """Return Android target markup mode inferred from the reference unit."""
        return self.get_markup_reference_unit().target_markup_mode

    def has_xml_markup(self) -> bool:
        """Check whether XML markup mode contains real child elements to preserve."""
        reference_unit = self.get_markup_reference_unit()
        if self.get_target_markup_mode() != reference_unit.TARGET_MARKUP_XML:
            return False
        if reference_unit.xmlelement.tag == reference_unit.PLURAL_TAG:
            return any(
                len(entry) != 0
                for entry in reference_unit.xmlelement.iterchildren("item")
            )
        return len(reference_unit.xmlelement) != 0

    def needs_safe_html(self) -> bool:
        """Check whether Android string should always run HTML safety validation."""
        reference_unit = self.get_markup_reference_unit()
        return self.get_target_markup_mode() == reference_unit.TARGET_MARKUP_ESCAPED

    def needs_auto_safe_html(self) -> bool:
        """Check whether Android string should conditionally run HTML safety validation."""
        reference_unit = self.get_markup_reference_unit()
        return self.get_target_markup_mode() == reference_unit.TARGET_MARKUP_CDATA

    def apply_template_target_markup(self) -> None:
        """Keep Android target serialization mode aligned with the template."""
        if self.template is None or not self.has_unit():
            return

        target_unit = cast("AndroidResourceUnit", self.unit)
        target_unit.target_markup_mode = self.get_target_markup_mode()

    def clone_template(self) -> None:
        super().clone_template()
        self.apply_template_target_markup()

    def set_target(self, target: str | list[str]) -> None:
        self.apply_template_target_markup()
        super().set_target(target)

    def get_extra_flags(self) -> Generator[str | etree._Element | Flags]:
        """Infer checks from template markup mode for Android-formatted strings."""
        if self.has_xml_markup():
            # Real XML child nodes should stay valid XML in translations.
            yield "xml-text"
        elif self.needs_safe_html():
            # Escaped text is always rendered as HTML styling via Html.fromHtml().
            yield "safe-html"
        elif self.needs_auto_safe_html():
            # CDATA can represent either HTML-like text or literal angle brackets.
            yield "auto-safe-html"
        yield from super().get_extra_flags()

    def set_state(self, state) -> None:
        """Tag unit as translatable/readonly aside from fuzzy and approved flags."""
        super().set_state(state)
        if state == STATE_READONLY:
            self.unit.marktranslatable(False)


class PoHeaderMixin:
    def _po_header_store(self) -> poheader:
        return cast("poheader", cast("Any", self).store)

    def _ensure_po_header_first(
        self, header: PoHeaderUnit | None = None
    ) -> PoHeaderUnit | None:
        """Keep PO-style header in the position expected by Translate Toolkit."""
        store = cast("PoHeaderStore", cast("Any", self).store)
        units = store.units
        if header is None:
            header = next(
                (unit for unit in units if getattr(unit, "isheader", lambda: False)()),
                None,
            )
        if header is None:
            return None

        if units and units[0] is not header:
            try:
                units.remove(header)
            except ValueError:
                return header
            units.insert(0, header)

        element = getattr(header, "xmlelement", None)
        parent = element.getparent() if element is not None else None
        if parent is not None and parent.index(element) > 0:
            parent.remove(element)
            parent.insert(0, element)
        return header

    def get_plural(self, language: Language) -> Plural:
        """Return matching plural object."""
        # Fallback will trigger KeyError later
        self._ensure_po_header_first()
        store = self._po_header_store()
        header = store.parseheader()

        try:
            number, formula = Plural.parse_plural_forms(header["Plural-Forms"])
        except (ValueError, KeyError):
            return cast("TTKitFormat[Any, Any, Any]", super()).get_plural(language)

        # Find matching one
        for plural in language.plural_set.iterator():
            if plural.same_plural(number, formula):
                return plural

        # Create new one
        return Plural.objects.create(
            language=language,
            source=Plural.SOURCE_GETTEXT,
            number=number,
            formula=formula,
        )

    def untranslate_store(
        self, language: Language, file_format_params: FileFormatParams | None = None
    ) -> None:
        """Remove translations from Translate Toolkit store."""
        cast("TTKitFormat[Any, Any, Any]", super()).untranslate_store(
            language, file_format_params=file_format_params
        )
        plural = language.plural
        store = self._po_header_store()

        header_kwargs = {}
        if GettextLastTranslator.get_value(file_format_params):
            header_kwargs["last_translator"] = "Automatically generated"

        self._ensure_po_header_first(
            store.updateheader(
                add=True,
                plural_forms=plural.plural_form,
                language_team="none",
                **header_kwargs,
            )
        )

    def update_header(self, file_format_params: FileFormatParams, **kwargs) -> None:
        """Update store header if available."""
        if GettextXGenerator.get_value(file_format_params):
            kwargs["x_generator"] = f"Weblate {weblate.utils.version.VERSION}"

        # Adjust Content-Type header if needed
        self._ensure_po_header_first()
        store = self._po_header_store()
        header = store.parseheader()
        if (
            "Content-Type" not in header
            or "charset=CHARSET" in header["Content-Type"]
            or "charset=ASCII" in header["Content-Type"]
        ):
            kwargs["Content_Type"] = "text/plain; charset=UTF-8"

        self._ensure_po_header_first(store.updateheader(add=True, **kwargs))


class BasePoFormat[S: pofile, U: pounit, T: BasePoUnit](
    PoHeaderMixin, TTKitFormat[S, U, T]
):
    loader = pofile  # type: ignore[assignment]
    plural_preference: tuple[int, ...] | None = None
    parse_version = 1
    supports_plural: bool = True
    supports_descriptions = True
    supports_context = True
    supports_location = True
    supports_line_number = True
    supports_flags = True
    supports_remove_obsolete_units = True
    additional_states = (STATE_FUZZY,)

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        # PO has no standard source-language header. Language-Team and Poedit
        # headers are not reliable declarations of the translation language.
        language = None if source else self.store.parseheader().get("Language")
        return {language} if language else set()

    def update_contributor(self, author: str) -> bool:
        mode = GettextContributorComments.get_value(self.file_format_params)
        if mode == "none" or "noreply@weblate.org" in author:
            return False
        name, separator, email = author.partition("<")
        self.store.updatecontributor(
            name.strip(), email.rstrip(">") if separator else None, spdx=mode == "spdx"
        )
        return True

    def add_unit(self, unit: TranslationUnit) -> None:
        self.store.require_index()
        # Check if there is matching obsolete unit
        old_unit = self.store.id_index.get(unit.unit.getid())
        if old_unit and old_unit.isobsolete():
            self.store.removeunit(old_unit)
        super().add_unit(unit)

    def remove_obsolete_units(self) -> list[str] | None:
        """Remove obsolete units from the underlying store."""
        removed = False
        for unit in list(self.store.units):
            if unit.isobsolete():
                self.store.removeunit(unit)
                removed = True
        if not removed:
            return None
        self._invalidate_units()
        return []

    def save_content(self, handle: IO[bytes]) -> None:
        if GettextRemoveObsolete.get_value(self.file_format_params):
            self.remove_obsolete_units()
        super().save_content(handle)


def _check_msgmerge_plural_header(chunks: list[bytes]) -> None:
    """Check decoded plural count in one bounded PO header."""
    command = "msgmerge"
    try:
        header, _ = escape_decode(b"".join(chunks))
    except ValueError as error:
        raise UpdateError(command, "Could not parse PO header escapes") from error
    for line in header.splitlines():
        line = line.lstrip()
        if not line.lower().startswith(b"plural-forms:"):
            continue
        for match in re.finditer(
            rb"\bnplurals[ \t]*=[ \t]*(\d+)", line, flags=re.IGNORECASE
        ):
            count = match.group(1).lstrip(b"0") or b"0"
            if len(count) > 2 or int(count) > PLURAL_COUNT_MAX:
                msg = f"PO plural count exceeds {PLURAL_COUNT_MAX}"
                raise UpdateError(command, msg)


def _msgmerge_header_size(size: int, line: bytes) -> int:
    size += len(line)
    if size > 65536:
        command = "msgmerge"
        raise UpdateError(command, "PO header is too large")
    return size


def check_msgmerge_plural_count(filename: str) -> None:
    """Reject PO headers that would make msgmerge allocate huge plural arrays."""
    command = "msgmerge"

    state = "outside"
    chunks: list[bytes] = []
    header_size = 0
    has_context = False
    with open(filename, "rb") as stream:
        for line in stream:
            stripped = line.strip()
            if state == "header":
                if not stripped or (
                    stripped.startswith(b'"') and stripped.endswith(b'"')
                ):
                    header_size = _msgmerge_header_size(header_size, line)
                    if stripped:
                        chunks.append(stripped[1:-1])
                    continue
                _check_msgmerge_plural_header(chunks)
                state = "outside"
            if state == "msgid":
                if (
                    stripped.startswith(b'"')
                    and stripped.endswith(b'"')
                    and stripped != b'""'
                ):
                    # A wrapped nonempty msgid is an ordinary entry.
                    state = "outside"
                    continue
                header_size = _msgmerge_header_size(header_size, line)
                if not stripped or stripped.startswith(b"#") or stripped == b'""':
                    continue
                if not stripped.startswith(b"msgstr"):
                    raise UpdateError(command, "Could not parse PO header")
                value = stripped[6:].strip()
                if not value:
                    chunks = []
                    state = "header"
                    continue
                if not (value.startswith(b'"') and value.endswith(b'"')):
                    raise UpdateError(command, "Could not parse PO header")
                chunks = [value[1:-1]]
                state = "header"
                continue
            if stripped.startswith(b"msgctxt") and stripped[7:8] in {b" ", b"\t"}:
                has_context = True
            elif stripped.startswith(b"msgid"):
                if stripped[5:].strip() in {b"", b'""'} and not has_context:
                    state = "msgid"
                    header_size = _msgmerge_header_size(0, line)
                has_context = False
        if state == "msgid":
            raise UpdateError(command, "Could not parse PO header")
        if state == "header":
            _check_msgmerge_plural_header(chunks)


class PoFormat(BasePoFormat, BilingualUpdateMixin):
    # Translators: File format name
    name = gettext_lazy("gettext PO file")
    format_id = "po"
    monolingual = False
    autoload: tuple[str, ...] = ("*.po", "*.pot")
    unit_class = PoUnit

    @classmethod
    # ruff: ignore[unused-class-method-parameter]
    def get_new_file_content(cls, encoding: str | None = None) -> bytes:
        """Empty PO file content."""
        return b""

    @classmethod
    def do_bilingual_update(
        cls, in_file: str, out_file: str, template: str, **kwargs
    ) -> None:
        """
        Perform update of a bilingual file.

        Wrapper around msgmerge.
        """
        file_format_params = kwargs.pop("file_format_params", None)
        language_team = kwargs.pop("language_team", None)
        args = kwargs.pop("args", ["--previous"])
        timeout = kwargs.pop("timeout", MSGMERGE_TIMEOUT)
        if kwargs:
            msg = f"Unsupported arguments: {kwargs!r}"
            raise ValueError(msg)

        check_msgmerge_plural_count(in_file)

        with contextlib.ExitStack() as stack:
            if language_team is not None:
                original = cls(in_file, file_format_params=file_format_params)
                original._ensure_po_header_first()
                store = original._po_header_store()
                if store.parseheader().get("Language-Team") != language_team:
                    original._ensure_po_header_first(
                        store.updateheader(add=True, language_team=language_team)
                    )
                    directory = stack.enter_context(
                        tempfile.TemporaryDirectory(dir=os.path.dirname(out_file))
                    )
                    in_file = os.path.join(directory, os.path.basename(in_file))
                    # Let msgmerge apply its wrapping to the staged PO.
                    original.save_atomic(
                        in_file, original.store.serialize, repo_temp_dir=directory
                    )
            cls._run_msgmerge(in_file, out_file, template, args, timeout)

        if GettextRemoveObsolete.get_value(file_format_params):
            cls(out_file, file_format_params=file_format_params).save()

    @staticmethod
    def _run_msgmerge(
        in_file: str,
        out_file: str,
        template: str,
        args: list[str],
        timeout: float = MSGMERGE_TIMEOUT,
    ) -> None:
        cmd = ["msgmerge", *args, "--output-file", out_file, in_file, template]
        env = get_clean_env()
        env["OMP_NUM_THREADS"] = "1"
        error_bytes = b""
        error_output = ""
        errors: list[str] = []
        try:  # ruff: ignore[too-many-statements-in-try-clause]
            with tempfile.TemporaryFile() as stderr:
                result = subprocess.run(
                    limited_command(cmd, translation_max_size()),
                    env=env,
                    cwd=os.path.dirname(out_file),
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    check=False,
                    timeout=timeout,
                )
                stderr.seek(0)
                if result.returncode:
                    error_bytes = stderr.read(65537)
                    error_output = error_bytes.decode(errors="replace")
                else:
                    errors = PoFormat._read_msgmerge_warnings(stderr, cmd)
        except subprocess.TimeoutExpired as error:
            report_error("Failed msgmerge")
            msg = f"msgmerge timed out after {error.timeout} seconds"
            raise UpdateError(" ".join(cmd), msg) from error
        except FileNotFoundError as error:
            report_error("Failed msgmerge")
            msg = "msgmerge not found, please install gettext"
            raise UpdateError(msg, error) from error
        except OSError as error:
            report_error("Failed msgmerge")
            raise UpdateError(" ".join(cmd), error) from error
        if result.returncode and len(error_bytes) > 65536:
            msg = "msgmerge produced too much diagnostic output"
            raise UpdateError(" ".join(cmd), msg)
        if result.returncode == COMMAND_NOT_FOUND:
            report_message("Failed msgmerge: command not found")
            msg = "msgmerge not found, please install gettext"
            raise UpdateError(msg, error_output)
        if result.returncode == -signal.SIGXFSZ:
            msg = "msgmerge output exceeds the maximum allowed translation size"
            raise UpdateError(" ".join(cmd), msg)
        if result.returncode:
            raise UpdateError(" ".join(cmd), cleanup_error_message(error_output))
        # The warnings can cause corruption (for example in case
        # PO file header is missing ASCII encoding is assumed)
        if errors:
            raise UpdateError(" ".join(cmd), "\n".join(errors))

    @staticmethod
    def _read_msgmerge_warnings(stderr: IO[bytes], cmd: list[str]) -> list[str]:
        """Discard harmless warnings while bounding actionable diagnostics."""
        errors: list[str] = []
        error_size = 0
        for raw_line in stderr:
            line = raw_line.decode(errors="replace").rstrip("\r\n")
            if (
                "warning: internationalized messages should not contain the" in line
                or ". done." in line
            ):
                continue
            error_size += len(raw_line)
            if error_size > 65536:
                msg = "msgmerge produced too much diagnostic output"
                raise UpdateError(" ".join(cmd), msg)
            errors.append(line)
        return errors


class PoMonoFormat(BasePoFormat):
    # Translators: File format name
    name = gettext_lazy("gettext PO file (monolingual)")
    format_id = "po-mono"
    monolingual = True
    autoload: tuple[str, ...] = ()
    empty_file_template = (
        'msgid ""\n'
        'msgstr "X-Generator: Weblate\\n'
        "MIME-Version: 1.0\\n"
        "Content-Type: text/plain; charset=UTF-8\\n"
        'Content-Transfer-Encoding: 8bit"'
    )
    unit_class = PoMonoUnit
    bilingual_class = PoFormat
    set_context_bilingual = False

    def create_unit_key(
        self, key: str, source: str | list[str] | multistring
    ) -> str | multistring:
        if isinstance(source, list | multistring):
            suffix = "PLURAL" if key.isupper() else "plural"
            base = key.removesuffix("_SINGULAR").removesuffix("_singular")
            return multistring([key, f"{base}_{suffix}"])
        return key


class TS1Format(TranslationFormat[TS1Store, TS1Item, TS1Unit]):
    # Translators: File format name
    name = gettext_lazy("Qt Linguist translation file (version 1)")
    format_id = "ts1"
    unit_class = TS1Unit
    additional_states = (STATE_FUZZY,)
    supports_context = True

    def load(
        self,
        storefile: str | IO[bytes],
        template_store: TranslationFormat | None,
    ) -> TS1Store:
        return TS1Store(storefile)

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        language = self.store.parser.documentElement.get(
            "sourcelanguage" if source else "language"
        )
        return {language} if language else set()

    @staticmethod
    def mimetype() -> str:
        return "application/x-linguist"

    @staticmethod
    def extension() -> str:
        return "ts"

    def create_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ) -> TS1Item:
        if isinstance(source, list):
            source = source[0]
        if isinstance(target, list):
            target = target[0]
        if target is None:
            target = ""

        context_name, separator, comment = key.partition("\n")
        message = etree.Element("message")
        etree.SubElement(message, "source").text = source
        if separator:
            etree.SubElement(message, "comment").text = comment
        etree.SubElement(message, "translation").text = target
        return TS1Item(context_name, message)

    def add_unit(self, unit: TS1Unit) -> None:
        self.store.addunit(unit.unit)

    # pylint: disable-next=useless-return
    def delete_unit(self, ttkit_unit: TS1Item) -> str | None:
        self.store.removeunit(ttkit_unit)
        return None

    @property
    def all_store_units(self) -> list[TS1Item]:
        return [unit for unit in self.store.units if not unit.isobsolete()]

    def save_content(self, handle: IO[bytes]) -> None:
        handle.write(self.store.serialize())

    def save(self) -> None:
        if not isinstance(self.storefile, str):
            msg = "Can save only to a file."
            raise TypeError(msg)
        self.save_atomic(
            self.storefile, self.save_content, repo_temp_dir=self.repo_temp_dir
        )

    @classmethod
    def create_new_file(
        cls,
        filename: str,
        language: Language,
        base: str,
        callback: Callable | None = None,
        file_format_params: FileFormatParams | None = None,
    ) -> None:
        if not base:
            msg = "Not supported"
            raise ValueError(msg)
        storage = cls(base, file_format_params=file_format_params)
        if callback:
            callback(storage)
        for unit in storage.content_units:
            unit.untranslate(language)
        cls.save_atomic(filename, storage.save_content)

    @classmethod
    # ruff: ignore[unused-class-method-parameter]
    def is_valid_base_for_new(
        cls,
        base: str,
        monolingual: bool,
        errors: list[Exception] | None = None,
        fast: bool = False,
        file_format_params: FileFormatParams | None = None,
        file_validator: Callable[[str], str] | None = None,
    ) -> bool:
        if not base:
            return False
        try:
            if not fast:
                cls(
                    base,
                    file_format_params=file_format_params,
                    file_validator=file_validator,
                )
        except Exception as exception:
            if errors is not None:
                errors.append(exception)
            if not is_expected_parse_error(exception):
                report_error("File-parsing error")
            return False
        return os.path.exists(base)


class TS2Format(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("Qt Linguist translation file (version 2)")
    format_id = "ts"
    loader = ts2file
    autoload: tuple[str, ...] = ("*.ts",)
    unit_class = TS2Unit
    set_context_bilingual = False
    supports_plural: bool = True
    plural_preference = (Plural.SOURCE_QT,)
    supports_descriptions = True
    supports_context = True
    supports_location = True
    supports_flags = True
    additional_states = (STATE_FUZZY,)

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        language = self.store.header.get("sourcelanguage" if source else "language")
        return {language} if language else set()


class BaseXliffFormat(TTKitFormat):
    loader = Xliff1File
    supports_plural = True
    supports_descriptions = True
    supports_context = True
    supports_location = True
    supports_flags = True
    supports_read_only = True
    additional_states = (STATE_FUZZY, STATE_APPROVED)
    unit_class: ClassVar[type[XliffUnit]] = XliffUnit
    language_format = "bcp"
    use_settarget = True
    empty_file_template: str | None = """<?xml version="1.0" encoding="UTF-8"?>
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">
  <file original="Weblate" source-language="en" datatype="plaintext">
    <body>
    </body>
  </file>
</xliff>
"""

    def get_xml_whitespace_handling(self) -> str:
        return cast("str", XMLWhitespaceHandling.get_value(self.file_format_params))

    def apply_xml_whitespace_policy_to_store(
        self, store: TranslationStore | None = None
    ) -> None:
        policy = self.get_xml_whitespace_handling()
        target_store = self.store if store is None else store
        for unit in self.iter_xliff_ttkit_units(target_store):
            _apply_xml_whitespace_policy(unit, policy)

    def load(
        self,
        storefile: str | IO[bytes],
        template_store: TranslationFormat | None,
    ):
        store = super().load(storefile, template_store)
        self.apply_xml_whitespace_policy_to_store(store)
        return store

    def save_content(self, handle: IO[bytes]) -> None:
        """Store content to file after re-applying the whitespace policy."""
        self.apply_xml_whitespace_policy_to_store()
        super().save_content(handle)

    def iter_xliff_ttkit_units(
        self,
        store: TranslationStore,
    ) -> Generator[TranslateToolkitXliffUnit]:
        for unit in store.units:
            if unit.isobsolete() or unit.isheader():
                continue
            child_units = getattr(unit, "units", None)
            if child_units:
                yield from child_units
            else:
                yield cast("TranslateToolkitXliffUnit", unit)

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        attribute = "source-language" if source else "target-language"
        result = set()
        for node in self.store.document.getroot().iterchildren(
            self.store.namespaced("file")
        ):
            if language := node.get(attribute):
                result.add(language)
                if len(result) > MAX_DECLARED_LANGUAGES:
                    break
        return result

    def construct_unit(self, source: str):
        unit = super().construct_unit(source)
        # Make sure new unit is using same namespace as the original
        # file (xliff 1.1/1.2)
        unit.namespace = self.store.namespace
        unit.xmlelement = etree.Element(unit.namespaced(unit.rootNode))
        policy = self.get_xml_whitespace_handling()
        if policy == "preserve":
            setXMLspace(unit.xmlelement, "preserve")
        elif policy == "normalize":
            setXMLspace(unit.xmlelement, "default")
        return unit

    def create_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ):
        unit = super().create_unit(key, source, target)
        unit.marktranslated()
        unit.markapproved(False)
        return unit

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        # XLIFF files use standard MIME type
        return "application/xliff+xml"


class XliffFormat(BaseXliffFormat):
    # Translators: File format name
    name = gettext_lazy("XLIFF 1.2 translation file")
    format_id = "xliff"
    autoload: tuple[str, ...] = ("*.xlf", "*.xliff", "*.sdlxliff", "*.mxliff")
    unit_class: ClassVar[type[XliffUnit]] = RichXliffUnit
    unit_class_variants: ClassVar[dict[str, type[XliffUnit]]] = {
        "placeables": RichXliffUnit,
        "plain": XliffUnit,
    }

    @classmethod
    def get_unit_class_variant(
        cls, file_format_params: FileFormatParams | None = None
    ) -> str | None:
        return cast("str", XliffPlaceables.get_value(file_format_params))


class PoXliffFormat(PoHeaderMixin, BaseXliffFormat):
    # Translators: File format name
    name = gettext_lazy("XLIFF 1.2 with gettext extensions")
    format_id = "poxliff"
    autoload: tuple[str, ...] = ("*.poxliff",)
    loader = PoXliffFile
    supports_plural: bool = True


class AppleXliffFormat(ZeroCLDRPluralMixin, BaseXliffFormat):
    # Translators: File format name
    name = gettext_lazy("XLIFF 1.2 with Apple extensions")
    format_id = "apple-xliff"
    autoload: tuple[str, ...] = ()
    loader = AppleStringsXliffFile


class Xliff2Format(XliffFormat):
    # Translators: File format name
    name = gettext_lazy("XLIFF 2.0 translation file")
    format_id = "xliff2"
    loader = Xliff2File  # type: ignore[assignment]
    autoload: tuple[str, ...] = ()
    empty_file_template = None
    monolingual = False

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        language = self.store.document.getroot().get("srcLang" if source else "trgLang")
        return {language} if language else set()

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "xliff"


class PropertiesBaseFormat[S: propfile, U: propunit, T: PropertiesUnit](
    TTKitFormat[S, U, T]
):
    unit_class = PropertiesUnit  # type: ignore[assignment]
    parse_version = 1
    supports_line_number = True

    def is_valid(self):
        result = super().is_valid()
        if not result:
            return False

        # Accept empty file, but reject file without a delimiter.
        # Translate Toolkit happily parses anything into a property
        # even if there is no delimiter used in the line.
        return not self.store.units or self.store.units[0].delimiter

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        # Properties files do not expose mimetype
        return "text/plain"

    def construct_unit(self, source: str):
        return self.store.UnitClass(source, personality=self.store.personality.name)


class StringsFormat(PropertiesBaseFormat):
    # Translators: File format name
    name = gettext_lazy("iOS strings")
    format_id = "strings"
    empty_file_template: str | bytes | None = "\n"
    autoload: tuple[str, ...] = ("*.strings",)
    language_format = "bcp"
    loader: ClassVar[dict[str, tuple[str, str]]] = {
        "utf-8": ("properties", "stringsutf8file"),
        "utf-16": ("properties", "stringsfile"),
    }
    supports_descriptions = True
    check_flags = ("objc-format",)

    @classmethod
    def get_new_translation(cls, encoding: str | None = None):
        if encoding == "utf-16":
            return "\n".encode("utf-16")
        return cls.empty_file_template


class PropertiesFormat(PropertiesBaseFormat):
    # Translators: File format name
    name = gettext_lazy("Java Properties")
    format_id = "properties"
    loader: ClassVar[dict[str, tuple[str, str]]] = {
        "utf-16": ("properties", "javafile"),
        "iso-8859-1": ("properties", "javafile"),
        "utf-8": ("properties", "javautf8file"),
    }
    language_format = "linux"
    empty_file_template = "\n"
    autoload: tuple[str, ...] = ("*.properties",)
    check_flags = ("auto-java-messageformat",)
    supports_descriptions = True


class JoomlaFormat(PropertiesBaseFormat):
    # Translators: File format name
    name = gettext_lazy("Joomla language file")
    format_id = "joomla"
    loader = ("properties", "joomlafile")
    monolingual = True
    empty_file_template = "\n"
    autoload: tuple[str, ...] = ("*.ini",)
    supports_descriptions: bool = True


class GWTFormat(PropertiesBaseFormat):
    # Translators: File format name
    name = gettext_lazy("GWT properties")
    format_id = "gwt"
    loader: ClassVar[dict[str, tuple[str, str]]] = {
        "utf-16": ("properties", "gwtfile"),
        "iso-8859-1": ("properties", "gwtfile"),
        "utf-8": ("properties", "gwtfile"),
    }
    empty_file_template = "\n"
    autoload: tuple[str, ...] = ()
    check_flags = ("auto-java-messageformat",)
    language_format = "linux"
    supports_plural: bool = True
    supports_descriptions = True
    monolingual = True


class PhpFormat[S: phpfile, U: phpunit, T: PHPUnit](TTKitFormat[S, U, T]):
    # Translators: File format name
    name = gettext_lazy("PHP strings")
    format_id = "php"
    loader = ("php", "phpfile")
    empty_file_template = "<?php\n"
    autoload: tuple[str, ...] = ("*.php",)
    unit_class = PHPUnit  # type: ignore[assignment]
    supports_descriptions: bool = True
    monolingual = True

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "text/x-php"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "php"


class LaravelPhpFormat(PhpFormat):
    # Translators: File format name
    name = gettext_lazy("Laravel PHP strings")
    format_id = "laravel"
    loader = ("php", "LaravelPHPFile")
    supports_plural: bool = True
    check_flags = ("laravel-format",)


class RESXFormat(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy(".NET resource file")
    format_id = "resx"
    loader = RESXFile
    monolingual = True
    unit_class = RESXUnit
    empty_file_template = RESXFile.XMLskeleton
    autoload: tuple[str, ...] = ("*.resx",)
    language_format = "bcp"
    supports_descriptions: bool = True
    supports_flags: bool = True
    store: RESXFile


class AndroidFormat(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("Android String Resource")
    format_id = "aresource"
    loader = ("aresource", "AndroidResourceFile")
    monolingual = True
    unit_class = AndroidUnit
    empty_file_template = (
        '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n</resources>'
    )
    autoload: tuple[str, ...] = ("strings*.xml", "values*.xml")
    language_format = "android"
    check_flags = ("java-printf-format",)
    autoaddon: ClassVar[dict[str, dict[str, Any]]] = {"weblate.cleanup.blank": {}}
    plural_preference = (
        Plural.SOURCE_ANDROID,
        Plural.SOURCE_CLDR,
    )
    strict_format_plurals: bool = True
    supports_plural: bool = True
    supports_plurals = True
    supports_descriptions = True
    supports_flags = True
    supports_read_only = True


class MOKOFormat(AndroidFormat):
    # Translators: File format name
    name = gettext_lazy("Mobile Kotlin Resource")
    format_id = "moko-resource"
    loader = ("aresource", "MOKOResourceFile")


class CMPFormat(AndroidFormat):
    # Translators: File format name
    name = gettext_lazy("Compose Multiplatform Resource")
    format_id = "cmp-resource"
    loader = ("aresource", "CMPResourceFile")


class ContextIdIndex:
    """
    Tree of hierarchical keys to look up conflicts with new keys.

    The result matches ContextIdValidationMixin.is_context_conflict applied to
    every indexed key, without iterating over all of them for each new key.
    """

    def __init__(self) -> None:
        self.is_key = False
        # Children grouped by element type, mixing the types is a conflict
        self.children: dict[str, dict[str | int, ContextIdIndex]] = {}

    def add(self, parts: list[tuple[str, str | int]]) -> None:
        node = self
        for element, name in parts:
            siblings = node.children.setdefault(element, {})
            if name not in siblings:
                siblings[name] = ContextIdIndex()
            node = siblings[name]
        node.is_key = True

    def has_conflict(self, parts: list[tuple[str, str | int]]) -> bool:
        node = self
        for element, name in parts:
            # Child of an indexed key or element type differing from siblings
            if node.is_key or any(other != element for other in node.children):
                return True
            try:
                node = node.children[element][name]
            except KeyError:
                return False
        # Parent of an indexed key
        return bool(node.children)


class ContextIdValidationMixin:
    has_hierarchical_contexts: ClassVar[bool] = False

    @classmethod
    def parse_new_context_id(cls, context: str):
        id_class = cls.get_class().UnitClass.IdClass  # type: ignore[attr-defined]
        try:
            return id_class.from_string(context)
        except Exception as error:
            raise ValidationError(
                gettext("Could not parse the key: %s") % error
            ) from error

    @staticmethod
    def is_context_conflict(
        context_parts: list[tuple[str, str | int]],
        existing_parts: list[tuple[str, str | int]],
    ) -> bool:
        if context_parts == existing_parts:
            return False
        if (
            context_parts == existing_parts[: len(context_parts)]
            or existing_parts == context_parts[: len(existing_parts)]
        ):
            return True
        for context_part, existing_part in zip(
            context_parts, existing_parts, strict=False
        ):
            if context_part == existing_part:
                continue
            return context_part[0] != existing_part[0]
        return False

    @classmethod
    def validate_context(cls, context: str) -> None:
        cls.parse_new_context_id(context)

    def validate_new_context(
        self,
        context: str,
        pending_contexts: Iterable[str] | None = None,
        *,
        unit: TranslateToolkitUnit | None = None,
    ) -> None:
        ttkit_format = cast("TTKitFormat", self)
        TTKitFormat.validate_new_context(ttkit_format, context, unit=unit)
        # Validate against parsed file UnitIds first. Database contexts are used
        # only for pending additions which are not yet present in the file.
        context_parts = self.parse_new_context_id(context).parts

        if not self.has_hierarchical_contexts:
            return

        parsed_store_contexts: set[str] | None = (
            set() if pending_contexts is not None else None
        )
        for existing_unit in ttkit_format.all_store_units:
            if parsed_store_contexts is not None:
                parsed_store_contexts.add(
                    ttkit_format.get_unit_class(ttkit_format.file_format_params)(
                        ttkit_format, None, existing_unit
                    ).context
                )
            existing_parts = existing_unit.get_unitid().parts
            if self.is_context_conflict(context_parts, existing_parts):
                raise ValidationError(
                    gettext("This key conflicts with an existing hierarchical key.")
                )

        if pending_contexts is None:
            return

        for existing_context in pending_contexts:
            if existing_context == context or (
                parsed_store_contexts is not None
                and existing_context in parsed_store_contexts
            ):
                continue
            existing_parts = self.parse_new_context_id(existing_context).parts
            if self.is_context_conflict(context_parts, existing_parts):
                raise ValidationError(
                    gettext("This key conflicts with an existing hierarchical key.")
                )

    def get_context_index(
        self, pending_contexts: Iterable[str] | None = None
    ) -> ContextIdIndex:
        """Index keys of the parsed file and of the pending additions."""
        ttkit_format = cast("TTKitFormat", self)
        unit_class = ttkit_format.get_unit_class(ttkit_format.file_format_params)
        index = ContextIdIndex()
        parsed_store_contexts: set[str] = set()
        for existing_unit in ttkit_format.all_store_units:
            parsed_store_contexts.add(
                unit_class(ttkit_format, None, existing_unit).context
            )
            index.add(existing_unit.get_unitid().parts)
        # Same as in validate_new_context, the parsed file takes precedence
        for existing_context in pending_contexts or ():
            if existing_context not in parsed_store_contexts:
                index.add(self.parse_new_context_id(existing_context).parts)
        return index

    def get_new_context_validator(
        self, pending_contexts: Iterable[str] | None = None
    ) -> Callable[[str], None]:
        ttkit_format = cast("TTKitFormat", self)
        if not self.has_hierarchical_contexts:
            return ttkit_format.validate_new_context
        index = self.get_context_index(pending_contexts)

        def validate_batch_context(context: str) -> None:
            TTKitFormat.validate_new_context(ttkit_format, context)
            context_parts = self.parse_new_context_id(context).parts
            if index.has_conflict(context_parts):
                raise ValidationError(
                    gettext("This key conflicts with an existing hierarchical key.")
                )
            index.add(context_parts)

        return validate_batch_context


class DictStoreFormat[S: TranslationStore, U: TranslateToolkitUnit, T: TTKitUnit](
    ContextIdValidationMixin, TTKitFormat[S, U, T]
):
    pass


class JSONFormat[S: JsonFile, U: BaseJsonUnit, T: JSONUnit](DictStoreFormat[S, U, T]):
    # Translators: File format name
    name = gettext_lazy("JSON file")
    format_id = "json"
    limit_parse_units = True
    loader = JsonFile  # type: ignore[assignment]
    unit_class = JSONUnit  # type: ignore[assignment]
    autoload: tuple[str, ...] = ("*.json",)
    empty_file_template = "{}\n"
    set_context_bilingual = False

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "application/json"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "json"


class HierarchicalContextMixin(ContextIdValidationMixin):
    has_hierarchical_contexts = True
    max_context_length = 65536
    max_depth = 32
    max_list_padding = 10000

    @classmethod
    def bounded_context_parts(cls, context: str) -> list[tuple[str, str | int]]:
        """Parse a key only after a cheap bound on path allocation."""
        separator = cls.get_class().UnitClass.IdClass.KEY_SEPARATOR  # type: ignore[attr-defined]
        # Bound both kinds of path segments before parsing. YAML uses
        # the same separator before keys and indices, so avoid counting twice.
        if (
            len(context) > cls.max_context_length
            or context.removeprefix(separator).count(separator) >= cls.max_depth
            or context.count("[") > cls.max_depth
        ):
            raise ValidationError(gettext("The key is too deeply nested."))
        parts = cls.parse_new_context_id(context).parts
        if len(parts) > cls.max_depth:
            raise ValidationError(gettext("The key is too deeply nested."))
        return parts

    @classmethod
    def validate_context(cls, context: str) -> None:
        """Check keys when there is no existing list to append to."""
        parts = cls.bounded_context_parts(context)
        cls.check_list_padding(parts, {}, cls.max_list_padding)

    @classmethod
    def check_list_padding(
        cls,
        parts: list[tuple[str, str | int]],
        sizes: dict[tuple[tuple[str, str | int], ...], int],
        remaining: int,
    ) -> int:
        for position, (_element, index) in enumerate(parts):
            if not isinstance(index, int):
                continue
            path = tuple(parts[:position])
            size = sizes.get(path, 0)
            gap = max(index - size, 0)
            if gap > remaining:
                raise ValidationError(
                    gettext("The key leaves too many empty list entries.")
                )
            remaining -= gap
            if index >= size:
                sizes[path] = index + 1
        return remaining

    def validate_new_context(
        self,
        context: str,
        pending_contexts: Iterable[str] | None = None,
        *,
        unit: TranslateToolkitUnit | None = None,
    ) -> None:
        """Allow dense appends while rejecting sparse or deeply nested keys."""
        parts = self.bounded_context_parts(context)
        pending = list(pending_contexts or ())
        # The superclass parses pending paths, so reject oversized ones first.
        for pending_context in pending:
            self.bounded_context_parts(pending_context)
        super().validate_new_context(context, pending_contexts=pending, unit=unit)
        sizes: dict[tuple[tuple[str, str | int], ...], int] = {}
        for existing in cast("TTKitFormat", self).all_store_units:
            if existing is unit:
                # setid() removes this unit from its old list position.
                continue
            existing_parts = existing.get_unitid().parts[: self.max_depth]
            for position, (_element, index) in enumerate(existing_parts):
                if isinstance(index, int):
                    path = tuple(existing_parts[:position])
                    sizes[path] = max(sizes.get(path, 0), index + 1)
        remaining = self.max_list_padding
        for pending_context in pending:
            remaining = self.check_list_padding(
                self.bounded_context_parts(pending_context), sizes, remaining
            )
        self.check_list_padding(parts, sizes, remaining)

    def get_new_context_validator(
        self, pending_contexts: Iterable[str] | None = None
    ) -> Callable[[str], None]:
        """Apply key depth and list-gap limits to batched additions."""
        pending = list(pending_contexts or ())
        sizes: dict[tuple[tuple[str, str | int], ...], int] = {}
        for existing in cast("TTKitFormat", self).all_store_units:
            parts = existing.get_unitid().parts[: self.max_depth]
            for position, (_element, index) in enumerate(parts):
                if isinstance(index, int):
                    path = tuple(parts[:position])
                    sizes[path] = max(sizes.get(path, 0), index + 1)
        remaining = self.max_list_padding
        for context in pending:
            remaining = self.check_list_padding(
                self.bounded_context_parts(context), sizes, remaining
            )
        validate_hierarchy = super().get_new_context_validator(pending)

        def validate_batch_context(context: str) -> None:
            nonlocal remaining
            parts = self.bounded_context_parts(context)
            previous_sizes = {
                tuple(parts[:position]): sizes.get(tuple(parts[:position]))
                for position, (_element, index) in enumerate(parts)
                if isinstance(index, int)
            }
            try:
                new_remaining = self.check_list_padding(parts, sizes, remaining)
                validate_hierarchy(context)
            except ValidationError:
                for path, old_size in previous_sizes.items():
                    if old_size is None:
                        sizes.pop(path, None)
                    else:
                        sizes[path] = old_size
                raise
            remaining = new_remaining

        return validate_batch_context


class JSONNestedFormat(HierarchicalContextMixin, JSONFormat):
    # Translators: File format name
    name = gettext_lazy("JSON nested structure file")
    format_id = "json-nested"
    loader = JsonNestedFile
    autoload: tuple[str, ...] = ()


class WebExtensionJSONFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("WebExtension JSON file")
    format_id = "webextension"
    loader = WebExtensionJsonFile
    monolingual = True
    autoload: tuple[str, ...] = ("messages*.json",)
    unit_class = PlaceholdersJSONUnit
    supports_plural: bool = True
    supports_descriptions: bool = True


class I18NextFormat(HierarchicalContextMixin, JSONFormat):
    # Translators: File format name
    name = gettext_lazy("i18next JSON file v3")
    format_id = "i18next"
    loader = I18NextFile
    autoload: tuple[str, ...] = ()
    check_flags = ("i18next-interpolation",)
    language_format: str = "bcp"
    supports_plural: bool = True


class I18NextV4Format(I18NextFormat):
    # Translators: File format name
    name = gettext_lazy("i18next JSON file v4")
    format_id = "i18nextv4"
    loader = I18NextV4File  # type: ignore[assignment]


class GoI18JSONFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("go-i18n v1 JSON file")
    format_id = "go-i18n-json"
    loader = GoI18NJsonFile
    autoload: tuple[str, ...] = ()
    empty_file_template = "[]\n"
    supports_plural: bool = True
    supports_descriptions = True


class GoI18V2JSONFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("go-i18n v2 JSON file")
    format_id = "go-i18n-json-v2"
    loader = GoI18NV2JsonFile
    autoload: tuple[str, ...] = ()
    supports_plural: bool = True
    supports_descriptions = True


class ARBFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("ARB file")
    format_id = "arb"
    loader = ARBJsonFile
    autoload: tuple[str, ...] = ("*.arb",)
    unit_class = PlaceholdersJSONUnit
    check_flags = ("icu-message-format",)
    supports_plural: bool = True
    supports_descriptions = True

    def get_declared_languages(self, *, source: bool = False) -> set[str]:
        if source:
            return set()
        return {
            language
            for unit in self.store.units
            if unit.isheader()
            and isinstance(language := unit.metadata.get("@@locale"), str)
            and language
        }


class GoTextFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("gotext JSON file")
    format_id = "gotext"
    loader = GoTextJsonFile
    autoload: tuple[str, ...] = ()
    unit_class = PlaceholdersJSONUnit
    supports_plural: bool = True
    supports_descriptions = True


class FormatJSFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("Format.JS JSON file")
    format_id = "formatjs"
    loader = FormatJSJsonFile
    autoload: tuple[str, ...] = ()
    check_flags = ("icu-message-format",)
    supports_descriptions = True


class NextcloudJSONFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("Nextcloud JSON file")
    format_id = "nextcloud-json"
    loader = NextcloudJsonFile
    autoload: tuple[str, ...] = ()
    supports_plural: bool = True
    monolingual = False
    unit_class = TTKitUnit  # type: ignore[assignment]


class RESJSONFormat(JSONFormat):
    # Translators: File format name
    name = gettext_lazy("RESJSON file")
    format_id = "resjson"
    loader = RESJSONFile
    autoload: tuple[str, ...] = ()
    monolingual = False
    unit_class = TTKitUnit  # type: ignore[assignment]


class TOMLFormat(HierarchicalContextMixin, TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("TOML file")
    format_id = "toml"
    loader = ("toml", "TOMLFile")
    autoload: tuple[str, ...] = ("*.toml",)
    monolingual = True
    empty_file_template = "\n"

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "application/toml"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "toml"


class GoI18nTOMLFormat(TOMLFormat):
    # Translators: File format name
    name = gettext_lazy("go-i18n TOML file")
    format_id = "go-i18n-toml"
    loader = ("toml", "GoI18nTOMLFile")
    autoload: tuple[str, ...] = ()
    monolingual = True
    supports_plural: bool = True


class CSVFormat(TTKitFormat[WeblateCSVFile, WeblateCSVUnit, CSVUnit]):
    # Translators: File format name
    name = gettext_lazy("CSV file")
    format_id = "csv"
    loader = WeblateCSVFile
    unit_class = CSVUnit
    autoload: tuple[str, ...] = ("*.csv",)
    parse_version = 1
    supports_plural: bool = True
    can_add_plural_units = False
    supports_descriptions: bool = True
    supports_context: bool = True
    supports_location: bool = True
    supports_line_number = True
    additional_states = (STATE_FUZZY,)

    def __init__(
        self,
        storefile,
        template_store=None,
        language_code: str | None = None,
        source_language: str | None = None,
        is_template: bool = False,
        existing_units: Iterable[Unit] | None = None,
        file_format_params: FileFormatParams | None = None,
        repo_temp_dir: str | Path | None = None,
        *,
        file_validator: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(
            storefile,
            template_store=template_store,
            language_code=language_code,
            source_language=source_language,
            is_template=is_template,
            existing_units=existing_units,
            file_format_params=file_format_params,
            repo_temp_dir=repo_temp_dir,
            file_validator=file_validator,
        )
        # Remove template if the file contains source, this is needed
        # for import, but probably usable elsewhere as well
        if "source" in self.store.fieldnames and not isinstance(
            template_store, CSVFormat
        ):
            self.template_store = None

    def check_valid(self) -> None:
        """Check store validity without treating plural metadata as format detection."""
        if not isinstance(self.store, csvfile):
            raise TypeError(
                gettext(
                    "Could not load strings from the file, try choosing other format."
                )
            )
        super().check_valid()

    @staticmethod
    def _forms_to_list(
        forms: dict[int, str], fallback: str, *, require_complete: bool = False
    ) -> list[str]:
        if not forms:
            return [fallback]

        plural_count = max(forms) + 1
        if plural_count > _CSV_MAX_PLURAL_FORMS:
            raise CSVMetadataError(
                gettext(
                    "Plural form metadata in CSV file is out of range: "
                    "%(value)s (maximum: %(maximum)s)"
                )
                % {"value": plural_count - 1, "maximum": _CSV_MAX_PLURAL_FORMS - 1}
            )
        if require_complete:
            missing = set(range(plural_count)) - set(forms)
            if missing:
                raise CSVMetadataError(
                    gettext("Plural form metadata in CSV file is missing form %d.")
                    % min(missing)
                )

        result = [""] * plural_count
        for index, value in forms.items():
            result[index] = value
        return result

    def _unescape_csv(self, string):
        return CSVUnit.unescape_csv(
            string,
            escape_formulas=CSVFormulaEscaping.get_value(self.file_format_params),
        )

    def _get_plural_group_source(self, group: CSVPluralGroup) -> str:
        first = group["first"]
        return join_plural(
            self._forms_to_list(
                group["source_forms"],
                self._unescape_csv(get_string(first.source)),
            )
        )

    @staticmethod
    def _plural_group_key(unit: WeblateCSVUnit) -> CSVPluralGroupKey:
        import_id_hash = _get_csv_import_id_hash(unit)
        if import_id_hash is None:
            raise CSVMetadataError(
                gettext("Plural form metadata in CSV file requires id_hash.")
            )
        return import_id_hash

    def _build_plural_group(self, group: CSVPluralGroup) -> WeblateCSVUnit:
        first = group["first"]
        source = self._get_plural_group_source(group)
        target_forms = self._forms_to_list(
            group["target_forms"], "", require_complete=True
        )
        target = "" if not any(target_forms) else join_plural(target_forms)

        unit = cast("WeblateCSVUnit", self.store.UnitClass(source))
        unit.target = target
        unit.target_plural_forms = tuple(sorted(group["target_forms"]))
        unit.plural_rows = tuple(group["rows"])
        for attr in (
            "location",
            "id",
            "fuzzy",
            "context",
            "translator_comments",
            "developer_comments",
        ):
            setattr(unit, attr, getattr(first, attr))
        unit.id_hash = format_csv_id_hash(group["import_id_hash"])
        # The synthetic unit replaces the parsed rows. Keep the first row's
        # locator for the API, repository links, and nearby strings.
        unit._line_number = first.line_number  # ruff: ignore[private-member-access]

        return unit

    def _group_csv_units(
        self, source_units: Iterable[WeblateCSVUnit]
    ) -> list[WeblateCSVUnit]:
        units = list(source_units)
        grouped: dict[CSVPluralGroupKey, CSVPluralGroup] = {}
        result: list[WeblateCSVUnit | CSVPluralGroupKey] = []

        for unit in units:
            source_form = _parse_csv_int_metadata(
                unit, CSV_SOURCE_PLURAL_FORM, max_value=_CSV_MAX_PLURAL_FORMS
            )
            target_form = _parse_csv_int_metadata(
                unit, CSV_TARGET_PLURAL_FORM, max_value=_CSV_MAX_PLURAL_FORMS
            )
            if target_form is None:
                if source_form is not None:
                    raise CSVMetadataError(
                        gettext(
                            "Plural form metadata in CSV file requires "
                            "target_plural_form."
                        )
                    )
                result.append(unit)
                continue
            if source_form is None:
                raise CSVMetadataError(
                    gettext(
                        "Plural form metadata in CSV file requires source_plural_form."
                    )
                )

            key = self._plural_group_key(unit)

            if key not in grouped:
                grouped[key] = {
                    "first": unit,
                    "import_id_hash": key,
                    "rows": [],
                    "source_forms": {},
                    "target_forms": {},
                }
                result.append(key)

            group = grouped[key]
            group["rows"].append(unit)
            target_forms = group["target_forms"]
            if target_form in target_forms:
                raise CSVMetadataError(
                    gettext("Duplicate target plural form in CSV file: %s")
                    % target_form
                )

            source_forms = group["source_forms"]
            source = self._unescape_csv(get_string(unit.source))
            if source_form in source_forms:
                if source_forms[source_form] != source:
                    raise CSVMetadataError(
                        gettext("Conflicting source plural form in CSV file: %s")
                        % source_form
                    )
            else:
                source_forms[source_form] = source
            target_forms[target_form] = self._unescape_csv(get_string(unit.target))

        if not grouped:
            return units

        return [
            self._build_plural_group(grouped[item]) if isinstance(item, int) else item
            for item in result
        ]

    def _build_monolingual_unit(self, unit: CSVUnit) -> CSVUnit:
        store_unit = self.find_unit_template(unit.context, unit.source, unit.id_hash)
        template = cast("WeblateCSVUnit", unit.template)
        if store_unit is not None and store_unit.plural_rows:
            template = copy(template)
            template.id_hash = store_unit.id_hash
            template.target_plural_forms = store_unit.target_plural_forms
            template.plural_rows = store_unit.plural_rows
        return self.get_unit_class(self.file_format_params)(self, store_unit, template)

    def _ensure_plural_fieldnames(self) -> None:
        for field in CSV_PLURAL_FIELDNAMES:
            if field not in self.store.fieldnames:
                self.store.fieldnames.append(field)

    def _copy_plural_row_for_target(self, source: WeblateCSVUnit) -> WeblateCSVUnit:
        row = cast("WeblateCSVUnit", self.store.UnitClass(source.source))
        for attr in (
            "location",
            "id",
            "fuzzy",
            "context",
            "translator_comments",
            "developer_comments",
            CSV_SOURCE_PLURAL_FORM,
            CSV_TARGET_PLURAL_FORM,
            CSV_ID_HASH,
        ):
            setattr(row, attr, getattr(source, attr))
        row.target = ""
        return row

    def _has_store_unit(self, unit: WeblateCSVUnit) -> bool:
        return any(existing is unit for existing in self.store.units)

    def _remove_store_unit(self, unit: WeblateCSVUnit) -> None:
        for index, existing in enumerate(self.store.units):
            if existing is unit:
                del self.store.units[index]
                return
        self.store.removeunit(unit)

    def add_unit(self, unit: TranslationUnit) -> None:
        """Add new unit to underlying store."""
        csv_unit = cast("WeblateCSVUnit", unit.unit)
        plural_rows = getattr(csv_unit, "plural_rows", ())
        if not plural_rows:
            super().add_unit(unit)
            return

        self._ensure_plural_fieldnames()
        target_rows: list[WeblateCSVUnit] = []
        for row in plural_rows:
            if self._has_store_unit(row):
                target_row = row
            else:
                target_row = self._copy_plural_row_for_target(row)
            if not self._has_store_unit(target_row):
                self.store.addunit(target_row)
            target_rows.append(target_row)
        csv_unit.plural_rows = tuple(target_rows)
        csv_unit.target_plural_forms = tuple(
            _get_csv_target_plural_form(row) for row in target_rows
        )

    def delete_unit(self, ttkit_unit) -> str | None:
        plural_rows = getattr(ttkit_unit, "plural_rows", ())
        if not plural_rows:
            return super().delete_unit(ttkit_unit)

        for row in plural_rows:
            self._remove_store_unit(row)
        return None

    def get_duplicate_cleanup_units(self) -> list[CSVUnit]:
        return self._get_all_bilingual_units()

    def _get_all_bilingual_units(self) -> list[CSVUnit]:
        return [
            self.get_unit_class(self.file_format_params)(self, unit)
            for unit in self._group_csv_units(self.all_store_units)
        ]

    @cached_property
    def template_units(self) -> list[CSVUnit]:
        return [
            self.get_unit_class(self.file_format_params)(self, None, unit)
            for unit in self._group_csv_units(self.all_store_units)
        ]

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "text/csv"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "csv"

    @staticmethod
    def get_content_and_filename(storefile):
        # Did we get file or filename or file object?
        if hasattr(storefile, "read"):
            filename = getattr(storefile, "name", getattr(storefile, "filename", None))
            content = storefile.read()
            storefile.close()
        else:
            filename = storefile
            content = Path(filename).read_bytes()
        return content, filename

    # pylint: disable-next=arguments-differ
    def parse_store(self, storefile) -> WeblateCSVFile:
        """Parse the store."""
        return self.parse_csv(storefile)

    def parse_csv(self, storefile, *, dialect: str | None = None) -> WeblateCSVFile:
        """Parse CSV file with a dialect."""
        content, filename = self.get_content_and_filename(storefile)

        # Parse file
        store = self.get_store_instance()
        store.parse(
            content,
            sample_length=40000 if dialect is None else None,
            dialect=dialect,
        )
        # Did detection of headers work?
        if store.fieldnames != ["location", "source", "target"]:
            return store

        fileobj = StringIO(
            store.detect_encoding(content, default_encodings=["utf-8", "utf-16"])[0]
        )

        # Try reading header
        reader = csv.reader(fileobj, store.dialect)
        header = next(reader)
        fileobj.close()

        # Check if the file is not two column only, in that case translate-toolkit detection
        # wrongly assumes three column files
        if len(header) != 2:
            return store

        return self.parse_simple_csv(content, filename, header=header)

    def parse_simple_csv(
        self, content, filename, header: list[str] | None = None
    ) -> WeblateCSVFile:
        fieldnames = ["source", "target"]
        # Prefer detected header if available (translate-toolkit PR #5830 adds
        # monolingual CSV support with proper handling of context/id/target columns)
        if header and all(
            field in {"source", "target", "context", "id"} for field in header
        ):
            fieldnames = header
        elif self.is_template or self.template_store:
            fieldnames = ["context", "target"]
        result = self.get_store_instance(fieldnames=fieldnames)
        result.parse(content, sample_length=None)
        result.filename = filename
        return result


class CSVSimpleFormat(CSVFormat):
    # Translators: File format name
    name = gettext_lazy("Simple CSV file")
    format_id = "csv-simple"
    autoload: tuple[str, ...] = ("*.txt",)

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "csv"

    # pylint: disable-next=arguments-differ
    def parse_store(self, storefile):
        """Parse the store."""
        content, filename = self.get_content_and_filename(storefile)

        return self.parse_simple_csv(content, filename)


class YAMLFormat(HierarchicalContextMixin, DictStoreFormat):
    # Translators: File format name
    name = gettext_lazy("YAML file")
    format_id = "yaml"
    loader = ("yaml", "YAMLFile")
    unit_class = MonolingualSimpleUnit
    autoload: tuple[str, ...] = ("*.pyml",)
    empty_file_template = "{}\n"

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "text/yaml"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "yml"


class RubyYAMLFormat(YAMLFormat):
    # Translators: File format name
    name = gettext_lazy("Ruby YAML file")
    format_id = "ruby-yaml"
    loader = ("yaml", "RubyYAMLFile")
    autoload: tuple[str, ...] = ("*.ryml", "*.yml", "*.yaml")
    supports_plural: bool = True
    monolingual = True


class DTDFormat(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("DTD file")
    format_id = "dtd"
    loader = ("dtd", "dtdfile")
    autoload: tuple[str, ...] = ("*.dtd",)
    unit_class = MonolingualSimpleUnit
    empty_file_template = "\n"
    can_add_unit: bool = False
    monolingual = True

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "application/xml-dtd"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "dtd"

    @property
    def all_store_units(self):
        """Wrapper for all store unit filtering out null."""
        return (unit for unit in self.store.units if not unit.isblank())


class SubtitleUnit(MonolingualIDUnit):
    @cached_property
    def source(self):
        if self.template is not None:
            return self.template.source
        return self.unit.source

    @cached_property
    def target(self):
        """Return target string from a Translate Toolkit unit."""
        if not self.has_unit():
            return ""
        return get_string(self.unit.target)

    def is_translated(self):
        """Check whether unit is translated."""
        return self.has_translation()


class SubRipFormat(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("SubRip subtitle file")
    format_id = "srt"
    loader = ("subtitles", "SubRipFile")
    unit_class = SubtitleUnit
    autoload: tuple[str, ...] = ("*.srt",)
    monolingual = True
    autoaddon: ClassVar[dict[str, dict[str, Any]]] = {"weblate.flags.same_edit": {}}
    supports_location = True

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "text/plain"


class MicroDVDFormat(SubRipFormat):
    # Translators: File format name
    name = gettext_lazy("MicroDVD subtitle file")
    format_id = "sub"
    loader = ("subtitles", "MicroDVDFile")
    autoload: tuple[str, ...] = ("*.sub",)


class AdvSubStationAlphaFormat(SubRipFormat):
    # Translators: File format name
    name = gettext_lazy("Advanced SubStation Alpha subtitle file")
    format_id = "ass"
    loader = ("subtitles", "AdvSubStationAlphaFile")
    autoload: tuple[str, ...] = ("*.ass",)


class SubStationAlphaFormat(SubRipFormat):
    # Translators: File format name
    name = gettext_lazy("SubStation Alpha subtitle file")
    format_id = "ssa"
    loader = ("subtitles", "SubStationAlphaFile")
    autoload: tuple[str, ...] = ("*.ssa",)


class FlatXMLFormat(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("Flat XML file")
    format_id = "flatxml"
    limit_parse_units = True
    loader = ("flatxml", "FlatXMLFile")
    monolingual = True
    unit_class = FlatXMLUnit
    empty_file_template = '<?xml version="1.0" encoding="utf-8"?>\n<root></root>'
    supports_flags: bool = True

    @classmethod
    def get_flatxml_store_kwargs(
        cls, file_format_params: FileFormatParams | None
    ) -> dict[str, str | None]:
        params = get_effective_params_for_file_format(cls.format_id, file_format_params)
        return {
            "root_name": params.get("flatxml_root_name"),
            "value_name": params.get("flatxml_value_name"),
            "key_name": params.get("flatxml_key_name"),
        }

    def get_format_class_kwargs(self) -> dict[str, str | None]:
        return self.get_flatxml_store_kwargs(self.file_format_params)

    @classmethod
    def create_new_file(
        cls,
        filename: str,
        language: Language,
        base: str,
        callback: Callable | None = None,
        file_format_params: FileFormatParams | None = None,
    ) -> None:
        if base or cls.format_id != "flatxml":
            super().create_new_file(
                filename, language, base, callback, file_format_params
            )
            return

        store = cls(
            cls.get_class()(**cls.get_flatxml_store_kwargs(file_format_params)),
            file_format_params=file_format_params,
        )
        cls.save_atomic(filename, store.save_content)

    def get_unit_class_kwargs(self):
        params = get_effective_params_for_file_format(
            self.format_id, self.file_format_params
        )
        return {
            "element_name": params.get("flatxml_value_name"),
            "attribute_name": params.get("flatxml_key_name"),
        }


class ResourceDictionaryFormat(FlatXMLFormat):
    # Translators: File format name
    name = gettext_lazy("ResourceDictionary file")
    format_id = "resourcedictionary"
    loader = ("resourcedictionary", "ResourceDictionaryFile")
    check_flags = ("c-sharp-format",)
    language_format = "bcp_legacy"
    empty_file_template = """<ResourceDictionary
  xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
  xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
  xmlns:system="clr-namespace:System;assembly=mscorlib">
</ResourceDictionary>"""


class INIFormat[S: inifile, U: iniunit, T: INIUnit](TTKitFormat[S, U, T]):
    # Translators: File format name
    name = gettext_lazy("INI file")
    format_id = "ini"
    loader = ("ini", "inifile")
    monolingual = True
    unit_class = INIUnit  # type: ignore[assignment]
    empty_file_template = "\n"

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        # INI files do not expose mimetype
        return "text/plain"

    @classmethod
    def extension(cls) -> str:
        """Return most common file extension for format."""
        # INI files do not expose extension
        return "ini"

    def load(
        self,
        storefile: str | IO[bytes],
        template_store: TranslationFormat | None,
    ) -> S:
        store = super().load(storefile, template_store)
        # Adjust store to have translations
        for unit in store.units:
            unit.target = unit.source
            unit.rich_target = unit.rich_source
        return store

    def create_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ):
        unit = super().create_unit(key, source, target)
        unit.location = key
        return unit


class InnoSetupINIFormat(INIFormat):
    # Translators: File format name
    name = gettext_lazy("Inno Setup INI file")
    format_id = "islu"
    loader = ("ini", "inifile")

    @classmethod
    def extension(cls) -> str:
        """Return most common file extension for format."""
        # INI files do not expose extension
        return "islu"

    def get_format_class_kwargs(self):
        return {"dialect": "inno"}


class XWikiUnit(PropertiesUnit):
    """
    Dedicated unit for XWiki.

    Inspired by PropertiesUnit, allow overriding the methods to use the right
    XWikiDialect methods for decoding properties.
    """

    @cached_property
    def source(self):
        # Need to decode property encoded string
        return get_string(quote.xwiki_properties_decode(super().source))

    def _is_missing(self) -> bool:
        # Units listed as "### Missing:" comments are not translated: the
        # value they carry is the source one, to be displayed in the comment.
        return self.has_unit() and self.unit.missing

    @cached_property
    def target(self):
        if self._is_missing():
            return ""
        return super().target

    def is_translated(self):
        return not self._is_missing() and super().is_translated()


class XWikiPropertiesFormat(PropertiesBaseFormat):
    """
    Represents an XWiki Java Properties translation file.

    This format specification is detailed in
    https://dev.xwiki.org/xwiki/bin/view/Community/XWiki%20Translations%20Formats/#HXWikiJavaProperties
    """

    unit_class = XWikiUnit
    name = "XWiki Java Properties"
    format_id = "xwiki-java-properties"
    loader = ("properties", "xwikifile")
    language_format = "linux"
    autoload: tuple[str, ...] = ("*.properties",)
    empty_file_template = None
    can_add_unit: bool = False
    can_delete_unit: bool = False
    set_context_bilingual: bool = True
    supports_plural: bool = True
    supports_descriptions: bool = True

    # Ensure that untranslated units are saved too as missing properties and
    # comments are preserved as in the original source file.
    def save_content(self, handle) -> None:
        current_units = self.all_units

        # We empty the store units since we want to control what we'll serialize
        self.store.units = []

        for unit in current_units:
            # If the translation unit is missing and the current unit is not
            # only about comment.
            if unit.has_content() and not unit.has_unit():
                # Materialize missing units before saving to avoid passing None
                # into Translate Toolkit's addunit() implementation.
                # ruff: ignore[private-member-access]
                unit._unit = copy(unit.mainunit)
                unit.unit.target = unit.mainunit.source
                unit.unit.missing = True
            elif unit.has_content() and unit.unit.missing:
                # Ensure to display in the missing comment the value coming from the source
                unit.unit.target = unit.mainunit.source
                # The flag has been changed after setting the target, let's switch it back to true
                unit.unit.missing = True
            # if the unit was only a comment, we take back the original source file unit
            # to avoid any change.
            elif not unit.has_content():
                # ruff: ignore[private-member-access]
                unit._unit = unit.mainunit
            self.add_unit(unit)

        self.store.serialize(handle)


class XWikiPagePropertiesFormat(XWikiPropertiesFormat):
    """
    Represents an XWiki Page Properties translation file.

    This format specification is detailed in
    https://dev.xwiki.org/xwiki/bin/view/Community/XWiki%20Translations%20Formats/#HXWikiPageProperties
    """

    name = "XWiki Page Properties"
    format_id = "xwiki-page-properties"
    loader = ("properties", "XWikiPageProperties")


class XWikiFullPageFormat(XWikiPagePropertiesFormat):
    """
    Represents an XWiki Full Page translation file.

    This format specification is detailed in
    https://dev.xwiki.org/xwiki/bin/view/Community/XWiki%20Translations%20Formats/#HXWikiFullContentTranslation
    """

    name = "XWiki Full Page"
    format_id = "xwiki-fullpage"
    loader = ("properties", "XWikiFullPage")
    supports_descriptions = False


class TBXUnit[U: tbxunit, F: "TBXFormat"](TTKitUnit[U, F]):
    @classmethod
    def calculate_id_hash(cls, has_template: bool, source: str, context: str) -> int:
        # Preserve the identity used before alternatives were exposed.
        return super().calculate_id_hash(has_template, split_plural(source)[0], context)

    @cached_property
    def source(self):
        terms = self.unit.get_source_terms()
        return get_string([term.text for term in terms]) if terms else super().source

    @cached_property
    def target(self):
        terms = self.unit.get_target_terms()
        return get_string([term.text for term in terms]) if terms else super().target

    @property
    def tbx_flags(self):
        return {"explicit": self.get_flags().format(), "read_only": self.is_readonly()}

    @property
    def tbx_terms(self):
        from dataclasses import asdict, fields  # ruff: ignore[import-outside-top-level]

        concept_notes: set[tuple[tuple[str, Any], ...]] = set()

        def serialize_terms(terms):
            language_notes: set[tuple[tuple[str, Any], ...]] = set()
            result = []
            for term in terms:
                notes = []
                for note in term.notes:
                    serialized = asdict(note)
                    scope = serialized.get("scope", "term")
                    if scope == "concept":
                        seen = concept_notes
                    elif scope == "language":
                        seen = language_notes
                    else:
                        notes.append(serialized)
                        continue
                    key = tuple(serialized.items())
                    if key not in seen:
                        seen.add(key)
                        notes.append(serialized)
                result.append(
                    {
                        **{
                            field.name: getattr(term, field.name)
                            for field in fields(term)
                            if field.name != "notes"
                        },
                        "notes": notes,
                    }
                )
            return result

        return {
            "source": serialize_terms(self.unit.get_source_terms()),
            "target": serialize_terms(self.unit.get_target_terms()),
        }

    def _display_notes(self, *, source=False):
        terms = self.unit.get_source_terms() if source else self.unit.get_target_terms()
        if len(terms) == 1:
            return terms[0].notes
        return self.unit.get_common_notes(source=source)

    @cached_property
    def notes(self):
        return "\n".join(
            dict.fromkeys(
                note.text
                for note in self._display_notes(source=True)
                if note.origin in {"pos", "developer"} or note.category == "Usage note"
            )
        )

    @cached_property
    def context(self):
        return self.unit.xmlelement.get("id") or ""

    def set_target(self, target: str | list[str]) -> None:
        self.unit.set_target_terms([target] if isinstance(target, str) else target)
        self._invalidate_target()
        self.__dict__.pop("source", None)

    def is_translated(self) -> bool:
        return any(split_plural(self.target))

    def set_explanation(self, explanation: str) -> None:
        if explanation != self.explanation:
            self.unit.set_common_note(explanation)
        self.__dict__.pop("explanation", None)

    @cached_property
    def explanation(self) -> str:
        notes = [
            note for note in self.unit.get_common_notes() if note.origin == "translator"
        ]
        local_notes = [note for note in notes if note.scope != "concept"]
        return "\n".join(dict.fromkeys(note.text for note in local_notes or notes))

    def set_source_explanation(self, explanation: str) -> None:
        if explanation != self.source_explanation:
            self.unit.set_common_note(explanation, source=True)
        self.__dict__.pop("source_explanation", None)

    @cached_property
    def source_explanation(self) -> str:
        return "\n".join(
            dict.fromkeys(
                note.text
                for note in self.unit.get_common_notes(source=True)
                if note.origin == "definition" and note.category != "Usage note"
            )
        )

    @cached_property
    def flags(self):
        flags = super().flags
        if self.is_readonly():
            flags.merge("read-only")
        for terms in (self.unit.get_source_terms(), self.unit.get_target_terms()):
            if terms and all(
                (term.administrative_status or "").strip().lower()
                in {"forbidden", "obsolete"}
                for term in terms
            ):
                flags.merge("forbidden")
        return flags


class TBXFormat[S: tbxfile, U: tbxunit, T: TBXUnit](TTKitFormat[S, U, T]):
    # Translators: File format name
    name = gettext_lazy("TermBase eXchange file")
    format_id = "tbx"
    parse_version = 2
    has_multiple_strings = True
    loader = tbxfile  # type: ignore[assignment]
    autoload: tuple[str, ...] = ("*.tbx",)
    empty_file_template = """<?xml version="1.0"?>
<!DOCTYPE martif PUBLIC "ISO 12200:1999A//DTD MARTIF core (DXFcdV04)//EN" "TBXcdv04.dtd">
<martif type="TBX">
    <martifHeader>
        <fileDesc>
            <sourceDesc>
                <p>Weblate Glossary</p>
            </sourceDesc>
        </fileDesc>
    </martifHeader>
    <text>
        <body>
        </body>
    </text>
</martif>"""
    unit_class = TBXUnit  # type: ignore[assignment]
    create_empty_bilingual: bool = True
    can_add_plural_units = True
    use_settarget = True
    monolingual = False
    supports_explanation: bool = True
    supports_descriptions = True
    supports_flags = True
    supports_context = True

    @classmethod
    def supports_remove_duplicate_units(cls) -> bool:
        # Each multivalue concept still corresponds to one removable XML node.
        return cls.can_delete_unit

    def new_unit_from_unit(self, unit):
        result = super().new_unit_from_unit(unit)
        if unit.tbx_terms:
            from weblate.formats.exporters import TBXExporter  # ruff: ignore[import-outside-top-level]

            exporter = TBXExporter(
                translation=unit.translation,
                project=unit.translation.component.project,
                language=unit.translation.language,
                source_language=unit.translation.component.source_language,
            )
            exporter.store_unit_metadata(result.unit, unit)
            result.invalidate_all_caches()
        return result

    def create_unit(self, key, source, target=None):
        sources = [source] if isinstance(source, str) else source
        targets = [target] if isinstance(target, str) else target or []
        unit = self.construct_unit(sources[0] if sources else "")
        if key:
            unit.setid(key)
        unit.set_source_terms(sources, self.source_language)
        unit.set_target_terms(targets, self.language_code)
        return unit

    def __init__(
        self,
        storefile,
        template_store=None,
        language_code: str | None = None,
        source_language: str | None = None,
        is_template: bool = False,
        existing_units: Iterable[Unit] | None = None,
        file_format_params: FileFormatParams | None = None,
        repo_temp_dir: str | Path | None = None,
        *,
        file_validator: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(
            storefile,
            template_store=template_store,
            language_code=language_code,
            is_template=is_template,
            source_language=source_language,
            existing_units=existing_units,
            file_format_params=file_format_params,
            repo_temp_dir=repo_temp_dir,
            file_validator=file_validator,
        )
        # Add language header if not present
        self.store.addheader()


class PropertiesMi18nFormat(PropertiesBaseFormat):
    # Translators: File format name
    name = gettext_lazy("@draggable/i18n lang file")
    format_id = "mi18n-lang"
    empty_file_template = "\n"
    loader = ("properties", "javautf8file")
    language_format = "bcp_legacy"
    check_flags = ("es-format",)
    monolingual = True
    supports_descriptions = True


class CatkeysFormat[S: CatkeysFile, U: CatkeysUnit, T: TTKitUnit](TTKitFormat[S, U, T]):
    # Translators: File format name
    name = gettext_lazy("Haiku catkeys")
    format_id = "catkeys"
    loader = CatkeysFile  # type: ignore[assignment]
    autoload: tuple[str, ...] = ("*.catkeys",)
    unit_class = TTKitUnit  # type: ignore[assignment]
    monolingual = False
    supports_descriptions = True
    supports_context = True

    @classmethod
    def mimetype(cls) -> str:
        return "text/x-catkeys"

    @classmethod
    def extension(cls) -> str:
        return "catkeys"


class StringsdictFormat(ZeroCLDRPluralMixin, DictStoreFormat):
    # Translators: File format name
    name = gettext_lazy("Stringsdict file")
    format_id = "stringsdict"
    loader = ("stringsdict", "StringsDictFile")
    unit_class = MonolingualSimpleUnit
    autoload: tuple[str, ...] = ("*.stringsdict",)
    check_flags = ("objc-format",)
    empty_file_template = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
    <dict>
    </dict>
</plist>
"""

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "application/xml"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "stringsdict"

    def fixup(self, store) -> None:
        if self.language_code:
            store.settargetlanguage(self.language_code)
        elif self.source_language:
            store.settargetlanguage(self.source_language)


class FluentUnit(MonolingualSimpleUnit):
    def set_target(self, target: str | list[str]) -> None:
        old_target = self.unit.target
        old_source = self.unit.source
        super().set_target(target)
        self.unit.source = target
        try:
            self._validate_entry()
        except Exception:
            # Restore previous content
            self.unit.target = old_target
            self.unit.source = old_source
            raise

    def _validate_entry(self) -> None:
        """Ensure the content can be written and read back."""
        msg = gettext("The value is too complex or nested too deeply")
        try:
            # This triggers serialization discovering any syntax issues
            entry = self.unit.to_entry()
        except RecursionError as error:
            raise FluentContentError(msg) from error
        if entry is not None and fluent_ast_is_too_complex(entry):
            raise FluentContentError(msg)
        if entry is not None and fluent_ast_has_empty_pattern(entry):
            raise FluentContentError(
                gettext("The value contains an empty Fluent pattern")
            )

    @cached_property
    def flags(self):
        flags = super().flags
        flags.set_value("fluent-type", self.mainunit.fluent_type)
        return flags


class FluentFormat(TTKitFormat):
    # Translators: File format name
    name = gettext_lazy("Fluent file")
    format_id = "fluent"
    loader = ("fluent", "FluentFile")
    unit_class = FluentUnit
    autoload: tuple[str, ...] = ("*.ftl",)
    empty_file_template = ""
    language_format: str = "bcp"
    check_flags = (
        "fluent-source-syntax",
        "fluent-target-syntax",
        "fluent-parts",
        "fluent-references",
        "fluent-source-inner-html",
        "fluent-target-inner-html",
        # Ignore xml check since we have inner-html checks.
        "ignore-xml-tags",
        "ignore-xml-invalid",
    )
    supports_descriptions = True
    monolingual = True

    @staticmethod
    def mimetype() -> str:
        """Return most common media type for format."""
        return "text/x-fluent"

    @staticmethod
    def extension() -> str:
        """Return most common file extension for format."""
        return "ftl"

    def create_unit(
        self,
        key: str,
        source: str | list[str],
        target: str | list[str] | None = None,
    ):
        unit = super().create_unit(key, source, target)
        unit.source = unit.target
        return unit
