# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Automatic detection of file format."""

from __future__ import annotations

import os.path
from contextlib import nullcontext
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from translate.storage import factory
from translate.storage.base import TranslationStore
from translate.storage.base import TranslationUnit as TranslateToolkitUnit
from translate.storage.csvl10n import csvfile
from translate.storage.flatxml import FlatXMLFile
from translate.storage.jsonl10n import JsonFile

from weblate.formats.extraction_limits import (
    MAX_EXTRACTED_BYTES,
    MAX_EXTRACTED_UNITS,
)
from weblate.formats.helpers import NamedBytesIO
from weblate.formats.limits import (
    TranslationLimitError,
    check_translation_size,
    toolkit_unit_limit,
)
from weblate.formats.models import FILE_FORMATS
from weblate.formats.ttkit import (
    BaseTTKitFormat,
    CSVMetadataError,
    TTKitUnit,
    WeblateCSVFile,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable
    from typing import BinaryIO

    from weblate.formats.base import TranslationFormat
    from weblate.trans.file_format_params import FileFormatParams
    from weblate.trans.models import Unit


def detect_filename(filename: str) -> type[TranslationFormat] | None:
    """Filename based format autodetection."""
    name = os.path.basename(filename)
    for pattern, storeclass in FILE_FORMATS.autoload:
        if fnmatch(name, pattern):
            return storeclass
    return None


def formats_iter(
    filename: str, original_format: type[TranslationFormat] | None
) -> Generator[type[TranslationFormat]]:
    # Detect based on the extension
    detected_format = detect_filename(filename)
    if detected_format is not None and detected_format != original_format:
        # Insert detected filename into most probable location. In case the extension
        # matches original, insert it after that as it is more likely that the upload
        # is in the original format (for example if component is monolingual PO file,
        # the uploaded PO file is more likely to be monolingual as well).
        if (
            original_format is not None
            and detected_format.extension() == original_format.extension()
        ):
            yield original_format
            yield detected_format
        else:
            yield detected_format
            if original_format is not None:
                yield original_format
    elif original_format is not None:
        yield original_format

    # Provide fallback to bilingual class in case using monolingual
    if (
        original_format is not None
        and original_format.bilingual_class
        and original_format.bilingual_class != detected_format
    ):
        yield original_format.bilingual_class

    # Fallback to translate-toolkit autodetection
    yield AutodetectFormat


def params_iter(
    file_format: type[TranslationFormat],
    template_store: TranslationFormat | None,
    is_template: bool = False,
) -> Generator[tuple[dict[str, Any], bool]]:
    if file_format.monolingual in {True, None} and (template_store or is_template):
        yield {"template_store": template_store, "is_template": is_template}, True

    if file_format.monolingual in {False, None}:
        yield {}, False


XLIFF_PLACEABLE_FORMATS = frozenset({"xliff", "xliff2"})


def params_for_detected_format(
    filename: str,
    file_format: type[TranslationFormat],
    original_format: type[TranslationFormat] | None,
    file_format_params: FileFormatParams | None,
) -> FileFormatParams | None:
    """
    Return format params for conversion autodetection.

    When the uploaded file is not the component format, use params
    that other than the defaults and that fit that detected format
    instead of the component's params.
    """
    if (
        file_format.format_id in XLIFF_PLACEABLE_FORMATS
        and getattr(original_format, "format_id", None) not in XLIFF_PLACEABLE_FORMATS
    ):
        extension = os.path.splitext(filename)[1]
        placeables_value = (
            "placeables" if extension in {".sdlxliff", ".mxliff"} else "plain"
        )
        return cast(
            "FileFormatParams",
            {**(file_format_params or {}), "xliff_placeables": placeables_value},
        )
    return file_format_params


def try_load(
    filename: str,
    content: bytes,
    original_format: type[TranslationFormat] | None,
    template_store: TranslationFormat | None,
    *,
    language_code: str | None = None,
    source_language: str | None = None,
    is_template: bool = False,
    existing_units: Callable[[], Iterable[Unit]] | Iterable[Unit] | None = None,
    file_format_params: FileFormatParams | None = None,
) -> TranslationFormat:
    """Try to load file by guessing type."""
    check_translation_size(len(content))
    failure = None

    def get_existing_units() -> Iterable[Unit] | None:
        if existing_units is None:
            return None
        if callable(existing_units):
            return existing_units()
        return existing_units

    for file_format in formats_iter(filename, original_format):
        file_format_params = params_for_detected_format(
            filename, file_format, original_format, file_format_params
        )
        for kwargs, validate in params_iter(file_format, template_store, is_template):
            handle = NamedBytesIO(filename, content)
            try:
                result = file_format(
                    handle,
                    language_code=language_code,
                    source_language=language_code
                    if kwargs.get("is_template", False)
                    else source_language,
                    existing_units=get_existing_units()
                    if file_format.needs_existing_units
                    else None,
                    file_format_params=file_format_params,
                    **kwargs,
                )
                result.check_valid()
            except (CSVMetadataError, TranslationLimitError):
                raise
            except Exception as error:
                if failure is None:
                    failure = error
            else:
                # Skip if there is untranslated unit
                # this can easily happen when importing bilingual
                # storage which can be monolingual as well
                if not validate or any(result.iterate_merge("")):
                    return result

    if failure is None:
        msg = "Could not load file."
        raise ValueError(msg)
    raise failure


class AutodetectFormat[S: TranslationStore, U: TranslateToolkitUnit, T: TTKitUnit](
    BaseTTKitFormat[S, U, T]
):
    """
    Automatic detection based on translate-toolkit logic.

    This is last fallback when uploaded file was not correctly parsed before.
    """

    def parse_store(self, storefile: str | BinaryIO) -> S:
        """Directly loads using translate-toolkit."""
        filename = str(getattr(storefile, "name", storefile)).lower()
        compressed = filename.endswith((".gz", ".bz2"))
        limit_parser = False
        if not compressed:
            store_class = factory.getclass(storefile)
            if issubclass(store_class, csvfile):
                return cast("S", WeblateCSVFile.parsefile(storefile))
            limit_parser = issubclass(store_class, (JsonFile, FlatXMLFile))
        with toolkit_unit_limit() if limit_parser else nullcontext():
            return factory.getobject(
                storefile,
                max_decompressed_bytes=MAX_EXTRACTED_BYTES if compressed else None,
                max_units=(
                    min(MAX_EXTRACTED_UNITS, settings.TRANSLATION_MAX_UNITS)
                    if compressed
                    else None
                ),
            )  # type: ignore[return-value]
