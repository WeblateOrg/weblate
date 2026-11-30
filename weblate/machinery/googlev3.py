# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import operator
from contextlib import suppress
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.utils.functional import cached_property
from google.api_core.exceptions import (
    AlreadyExists,
    GoogleAPICallError,
    NotFound,
    RetryError,
    TooManyRequests,
)
from google.cloud import storage  # type: ignore[attr-defined]
from google.cloud.translate_v3 import (
    GcsSource,
    Glossary,
    GlossaryInputConfig,
    TranslateTextGlossaryConfig,
    TranslationServiceClient,
)
from google.oauth2 import service_account
from google.rpc.error_details_pb2 import RetryInfo  # type: ignore[import-untyped]

from .base import (
    MACHINERY_DEFAULT_THRESHOLD,
    GlossaryAlreadyExistsError,
    GlossaryDoesNotExistError,
    GlossaryMachineTranslationMixin,
    XMLMachineTranslationMixin,
)
from .forms import GoogleV3MachineryForm, validate_google_service_account_info
from .google import GoogleBaseTranslation

if TYPE_CHECKING:
    from weblate.auth.models import User
    from weblate.checks.base import Highlight
    from weblate.trans.models import Unit

    from .base import (
        DownloadTranslations,
    )


class GoogleV3Translation(
    XMLMachineTranslationMixin, GoogleBaseTranslation, GlossaryMachineTranslationMixin
):
    """Google Translate API v3 machine translation support."""

    name = "Google Cloud Translation Advanced"
    max_score = 90
    settings_form = GoogleV3MachineryForm

    # estimation, actual limit is 10.4 million (10,485,760) UTF-8 bytes
    glossary_count_limit = 1000

    # Identifier must contain only lowercase letters, digits, or hyphens.
    glossary_name_format = (
        "weblate__{project}__{source_language}__{target_language}__{checksum}"
    )

    @classmethod
    def get_identifier(cls) -> str:
        return "google-translate-api-v3"

    def is_rate_limit_error(self, exc: Exception) -> bool:
        if isinstance(exc, RetryError):
            return self.is_rate_limit_error(exc.cause)
        return isinstance(exc, TooManyRequests) or super().is_rate_limit_error(exc)

    def get_rate_limit_timeout(self, exc: Exception) -> int:
        if isinstance(exc, RetryError):
            return self.get_rate_limit_timeout(exc.cause)
        if isinstance(exc, GoogleAPICallError):
            response = exc.response
            if (
                response is not None
                and hasattr(response, "headers")
                and (delay := self.get_retry_after(response.headers)) is not None
            ):
                return delay
            for detail in exc.details:
                if isinstance(detail, RetryInfo):
                    duration = detail.retry_delay
                    delay = self.parse_retry_delay(
                        str(duration.seconds + duration.nanos / 1_000_000_000)
                    )
                else:
                    # REST transports preserve RetryInfo as a JSON detail.
                    delay = self.parse_retry_info(detail)
                if delay is not None:
                    return delay
        return super().get_rate_limit_timeout(exc)

    @cached_property
    def credentials_info(self) -> dict[str, object]:
        # Existing stored configurations also pass through this boundary.
        try:
            return validate_google_service_account_info(
                json.loads(self.settings["credentials"])
            )
        except ValidationError as error:
            # This exception is persisted to MachineryError, regardless of locale.
            msg = "Google service account credentials have an invalid token URL."
            raise ValueError(msg) from error

    @cached_property
    def client(self):
        credentials = service_account.Credentials.from_service_account_info(
            self.credentials_info
        )
        api_endpoint = "translate.googleapis.com"
        if self.settings["location"].startswith("europe-"):
            api_endpoint = "translate-eu.googleapis.com"
        elif self.settings["location"].startswith("us-"):
            api_endpoint = "translate-us.googleapis.com"
        return TranslationServiceClient(
            credentials=credentials, client_options={"api_endpoint": api_endpoint}
        )

    @cached_property
    def storage_client(self):
        credentials = service_account.Credentials.from_service_account_info(
            self.credentials_info
        )
        return storage.Client(credentials=credentials)

    @cached_property
    def storage_bucket(self):
        return self.storage_client.get_bucket(self.settings["bucket_name"])

    @cached_property
    def parent(self) -> str:
        project = self.settings["project"]
        location = self.settings["location"]
        return f"projects/{project}/locations/{location}"

    def download_languages(self):
        """List of supported languages."""
        response = self.client.get_supported_languages(request={"parent": self.parent})
        return [language.language_code for language in response.languages]

    def download_translations(
        self,
        source_language: str,
        target_language: str,
        text: str,
        unit: Unit | None,
        user: User | None,
        threshold: int = MACHINERY_DEFAULT_THRESHOLD,
    ) -> DownloadTranslations:
        """Download list of possible translations from a service."""
        request = {
            "parent": self.parent,
            "contents": [text],
            "target_language_code": target_language,
            "source_language_code": source_language,
            "mime_type": "text/html",
        }
        glossary_path: str | None = None
        if self.settings.get("bucket_name"):
            glossary_id = self.get_glossary_id(source_language, target_language, unit)
            if glossary_id is not None:
                glossary_path = self.get_glossary_resource_path(glossary_id)
                request["glossary_config"] = TranslateTextGlossaryConfig(
                    glossary=glossary_path
                )

        response = self.client.translate_text(request)

        response_translations = (
            response.glossary_translations if glossary_path else response.translations
        )

        yield {
            "text": response_translations[0].translated_text,
            "quality": self.max_score,
            "service": self.name,
            "source": text,
        }

    def format_replacement(
        self, h_start: int, h_end: int, h_text: str, h_kind: Highlight | Unit | None
    ) -> str:
        """Generate a single replacement."""
        return f'<span translate="no" id="{h_start}">{self.escape_text(h_text)}</span>'

    def cleanup_text(self, text, unit):
        text, replacements = super().cleanup_text(text, unit)

        # Sanitize newlines
        replacement = '<br translate="no">'
        replacements[replacement] = "\n"

        return text.replace("\n", replacement), replacements

    def list_glossaries(self) -> dict[str, str]:
        """Return dictionary with the name/id of the glossary as the key and value."""
        return {
            glossary.display_name: glossary.display_name
            for glossary in self.client.list_glossaries(parent=self.parent)
        }

    def create_glossary(
        self, source_language: str, target_language: str, name: str, tsv: str
    ) -> None:
        """
        Create glossary in the service.

        - Uploads the TSV file to gcs bucket
        - Creates the glossary in the service
        """
        # upload tsv to storage bucket
        glossary_bucket_file = self.storage_bucket.blob(f"{name}.tsv")
        glossary_bucket_file.upload_from_string(
            tsv, content_type="text/tab-separated-values"
        )
        # create glossary
        bucket_name = self.settings["bucket_name"]
        gcs_source = GcsSource(input_uri=f"gs://{bucket_name}/{name}.tsv")
        input_config = GlossaryInputConfig(gcs_source=gcs_source)

        glossary = Glossary(
            name=self.get_glossary_resource_path(name),
            language_pair=Glossary.LanguageCodePair(
                source_language_code=source_language,
                target_language_code=target_language,
            ),
            input_config=input_config,
        )
        try:
            self.client.create_glossary(parent=self.parent, glossary=glossary)
        except AlreadyExists as error:
            raise GlossaryAlreadyExistsError from error

    def delete_glossary(self, glossary_id: str) -> None:
        """Delete the glossary in service and storage bucket."""
        try:
            self.client.delete_glossary(
                name=self.get_glossary_resource_path(glossary_id)
            )
        except NotFound as error:
            raise GlossaryDoesNotExistError from error
        finally:
            with suppress(NotFound):
                #  delete tsv from storage bucket
                glossary_bucket_file = self.storage_bucket.blob(f"{glossary_id}.tsv")
                glossary_bucket_file.delete()

    def delete_oldest_glossary(self) -> None:
        """Delete the oldest glossary if any."""
        glossaries = sorted(
            self.client.list_glossaries(parent=self.parent),
            key=operator.attrgetter("submit_time"),
        )
        if glossaries:
            self.delete_glossary(glossaries[0].display_name)

    def get_glossary_resource_path(self, glossary_name: str):
        """Return the resource path used by the Translation API."""
        return self.client.glossary_path(
            self.settings["project"], self.settings["location"], glossary_name
        )
