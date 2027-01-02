# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from .base import (
    MACHINERY_DEFAULT_THRESHOLD,
    MachineTranslation,
    MachineTranslationError,
)

if TYPE_CHECKING:
    from argostranslate.translate import ITranslation
    from argostranslate.translate import Language as ArgosLanguage

    from weblate.auth.models import User
    from weblate.trans.models import Unit

    from .base import DownloadTranslations


class ArgosTranslation(MachineTranslation):
    """Offline machine translation using the Argos Translate library."""

    name = "Argos Translate"
    # Matches LibreTranslate, which uses the same models
    max_score = 89
    version_added = "2027.1"
    sends_data_to_third_party = False
    language_map: ClassVar[dict[str, str]] = {
        "nb_NO": "nb",
        "pt_BR": "pb",
        "zh_Hans": "zh",
        "zh_Hant": "zt",
    }

    def get_installed_languages(self) -> list[ArgosLanguage]:
        """Return languages from locally installed language packages."""
        # The import is slow as it loads machine learning libraries, and the
        # library is not installed by default because of its size.
        try:
            # ruff: ignore[import-outside-top-level]
            from argostranslate.translate import get_installed_languages
        except ImportError as error:
            msg = gettext("Could not load Argos Translate: %s") % error
            raise MachineTranslationError(msg) from error

        # This is cached by the library for the lifetime of the process
        return get_installed_languages()

    def get_translation(
        self, source_language: str, target_language: str
    ) -> ITranslation | None:
        """Return installed translation, possibly going through other languages."""
        languages = {
            language.code: language for language in self.get_installed_languages()
        }
        source = languages.get(source_language)
        target = languages.get(target_language)
        if source is None or target is None:
            return None
        return source.get_translation(target)

    def download_languages(self) -> list[str]:
        """List languages with an installed package."""
        return [language.code for language in self.get_installed_languages()]

    def is_supported(self, source_language: str, target_language: str) -> bool:
        """
        Check whether there is an installed package for the language combination.

        Not all combinations of installed languages have to be available. This
        also avoids caching the languages outside the process, so that newly
        installed packages are available after restart.
        """
        return (
            source_language != target_language
            and self.get_translation(source_language, target_language) is not None
        )

    def validate_settings(self) -> None:
        """Validate using any of the installed language packages."""
        try:
            languages = self.get_installed_languages()
        except MachineTranslationError as error:
            raise ValidationError(str(error)) from error
        for source in languages:
            for target in languages:
                if self.is_supported(source.code, target.code):
                    self.validate_source_language = source.code
                    self.validate_target_language = target.code
                    super().validate_settings()
                    return
        raise ValidationError(
            gettext("There are no Argos Translate language packages installed.")
        )

    def download_translations(
        self,
        source_language: str,
        target_language: str,
        text: str,
        unit: Unit | None,
        user: User | None,
        threshold: int = MACHINERY_DEFAULT_THRESHOLD,
    ) -> DownloadTranslations:
        """Translate the text using installed language package."""
        translation = self.get_translation(source_language, target_language)
        if translation is None:
            msg = (
                "Missing Argos Translate language package: "
                f"{source_language} - {target_language}"
            )
            raise MachineTranslationError(msg)

        if translated := translation.translate(text):
            yield {
                "text": translated,
                "quality": self.max_score,
                "service": self.name,
                "source": text,
            }
