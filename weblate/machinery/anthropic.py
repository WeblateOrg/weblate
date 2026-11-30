# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, ClassVar

from .base import MachineryRateLimitError, MachineTranslationError
from .forms import AnthropicMachineryForm
from .llm import BaseLLMTranslation


class AnthropicTranslation(BaseLLMTranslation):
    """
    Anthropic Claude machine translation integration.

    Configurable machine translation interface that uses Anthropic's
    Claude language models.
    """

    name = "Anthropic"
    # Requests and tokens are limited per minute.
    # https://platform.claude.com/docs/en/api/rate-limits
    rate_limit_window = 60
    default_api_url = "https://api.anthropic.com"
    trusted_error_hosts: ClassVar[set[str]] = {"api.anthropic.com"}
    end_point = "v1/messages"
    settings_form = AnthropicMachineryForm
    version_added = "5.16"

    def get_model(self) -> str:
        if self.settings["model"] == "custom":
            return self.settings["custom_model"]
        return self.settings["model"]

    def get_headers(self) -> dict[str, str]:
        """Add Anthropic-specific authentication headers."""
        return {
            "x-api-key": self.settings["key"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    def check_failure(self, response: httpx2.Response) -> None:
        if response.status_code == 429:
            message = self.get_error_detail(response) or "Rate limit exceeded"
            raise MachineryRateLimitError(message, response=response)
        super().check_failure(response)

    def fetch_llm_translations(
        self, prompt: str, content: str, previous_content: str, previous_response: str
    ) -> str | None:
        model = self.get_traced_model()
        response = self.request_llm(
            self.get_chat_url(),
            model,
            partial(
                self.get_chat_payload,
                model,
                prompt,
                content,
                previous_content,
                previous_response,
            ),
        )
        return self.parse_chat_response(self.parse_json_response(response))

    async def afetch_llm_translations(
        self, prompt: str, content: str, previous_content: str, previous_response: str
    ) -> str | None:
        model = await self.aget_traced_model()
        response = await self.arequest_llm(
            self.get_chat_url(),
            model,
            partial(
                self.get_chat_payload,
                model,
                prompt,
                content,
                previous_content,
                previous_response,
            ),
        )
        return self.parse_chat_response(self.parse_json_response(response))

    def supports_structured_output(self, model: str) -> bool:
        # Servers behind a custom API URL may not support JSON schemas, and the
        # custom model names are unknown.
        known_models = {
            name
            for name, _label in self.settings_form.MODEL_CHOICES
            if name != "custom"
        }
        return (
            self.get_chat_url()
            == self.join_api_url(self.default_api_url, self.end_point)
            and model in known_models
        )

    def get_structured_output_parameters(self) -> dict[str, object]:
        return {
            "output_config": {
                "format": {
                    "type": "json_schema",
                    "schema": self.get_structured_output_schema(),
                }
            }
        }

    def get_chat_payload(
        self,
        model: str,
        prompt: str,
        content: str,
        previous_content: str,
        previous_response: str,
        structured: bool = False,
    ) -> dict:
        if structured:
            prompt, previous_response = self.get_structured_messages(
                prompt, previous_response
            )
        system: str | list[dict[str, object]] = prompt
        if self.prompt_cache:
            # Prompt caching has to be requested per content block. Marking the
            # system prompt as a cache prefix pays off in batch translation,
            # where many requests share it within the cache lifetime.
            system = [
                {
                    "type": "text",
                    "text": prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        payload: dict[str, object] = {
            "model": model,
            "max_tokens": self.settings.get("max_tokens", 4096),
            "system": system,
            "messages": [
                {"role": "user", "content": previous_content},
                {"role": "assistant", "content": previous_response},
                {"role": "user", "content": content},
            ],
        }
        if structured:
            payload.update(self.get_structured_output_parameters())
        return payload

    def get_chat_url(self) -> str:
        base_url = (self.settings.get("base_url") or self.default_api_url).rstrip("/")
        # The endpoint carries the API version, so strip it from the base URL
        # to accept configurations which spell it out there as well.
        version = self.end_point.partition("/")[0]
        if base_url.endswith(f"/{version}"):
            base_url = base_url[: -len(version) - 1]
        return self.join_api_url(base_url, self.end_point)

    @staticmethod
    def parse_chat_response(response_data: object) -> str:
        if not isinstance(response_data, dict):
            msg = "Invalid service response: expected a JSON object."
            raise MachineTranslationError(msg)

        content_blocks = response_data.get("content")
        if not isinstance(content_blocks, list):
            msg = 'Invalid service response: expected "content" to be a list.'
            raise MachineTranslationError(msg)
        if not content_blocks:
            msg = "Service response did not contain an assistant message."
            raise MachineTranslationError(msg)

        invalid_block = False
        for block in content_blocks:
            if not isinstance(block, dict):
                invalid_block = True
            elif block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    return text
                msg = "Assistant message did not contain text content."
                raise MachineTranslationError(msg)

        if invalid_block:
            msg = "Invalid service response: expected content blocks to be objects."
            raise MachineTranslationError(msg)
        msg = "Assistant message did not contain text content."
        raise MachineTranslationError(msg)


if TYPE_CHECKING:
    import httpx2
