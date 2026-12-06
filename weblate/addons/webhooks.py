# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from math import floor
from typing import TYPE_CHECKING, TypedDict

import httpx2
import jsonschema.exceptions
from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext_lazy, override
from drf_spectacular.utils import OpenApiWebhook
from weblate_schemas import load_schema, validate_schema

from weblate.addons.base import ChangeBaseAddon
from weblate.addons.forms import BaseWebhooksAddonForm, WebhooksAddonForm
from weblate.trans.util import split_plural
from weblate.utils.const import WEBHOOKS_SECRET_PREFIX
from weblate.utils.requests import async_open_validated_url, restrict_response_charset
from weblate.utils.site import get_site_url
from weblate.utils.views import key_name

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from django.http import HttpRequest

    from weblate.addons.models import AddonActivityLog
    from weblate.auth.models import User
    from weblate.trans.models import Change

    PayloadType = Mapping[str, int | str | list["PayloadType"] | "PayloadType"]


def standard_webhooks_sign(
    secret: str, msg_id: str, timestamp: datetime, data: str
) -> str:
    # Base 64 encode the secret (without prefix if included)
    whsecret = base64.b64decode(secret.removeprefix(WEBHOOKS_SECRET_PREFIX))

    timestamp_str = str(floor(timestamp.timestamp()))
    to_sign = f"{msg_id}.{timestamp_str}.{data}".encode()
    signature = hmac.new(whsecret, to_sign, hashlib.sha256).digest()
    return f"v1,{base64.b64encode(signature).decode('utf-8')}"


MAX_WEBHOOK_RESPONSE_BODY = 1024 * 1024
MAX_WEBHOOK_RESPONSE_HEADERS = 64 * 1024


class WebhookResponse(TypedDict):
    status_code: int
    content: str
    headers: dict[str, str]


class MessageNotDeliveredError(Exception):
    """Exception raised when a message could not be delivered."""


async def read_webhook_response(response: httpx2.Response) -> WebhookResponse:
    """Read a webhook response within the fixed activity-log limits."""
    header_size = sum(
        len(name) + len(value) + 4 for name, value in response.headers.raw
    )
    if header_size > MAX_WEBHOOK_RESPONSE_HEADERS:
        msg = "Unable to deliver webhook: response headers exceed 64 KiB."
        raise MessageNotDeliveredError(msg)

    # Reject compression before HTTPX can allocate decoded response data.
    if (
        response.headers.get("Content-Encoding", "identity").strip().lower()
        != "identity"
    ):
        msg = "Unable to deliver webhook: encoded response bodies are not supported."
        raise MessageNotDeliveredError(msg)

    content = bytearray()
    async for chunk in response.aiter_bytes():
        if len(content) + len(chunk) > MAX_WEBHOOK_RESPONSE_BODY:
            msg = "Unable to deliver webhook: response body exceeds 1 MiB."
            raise MessageNotDeliveredError(msg)
        content.extend(chunk)

    # Retain HTTPX's charset handling for the bounded response body.
    decoded = httpx2.Response(
        response.status_code,
        content=bytes(content),
        headers={"Content-Type": response.headers.get("Content-Type", "")},
    )
    restrict_response_charset(decoded)
    return {
        "status_code": response.status_code,
        "content": decoded.text,
        "headers": dict(response.headers),
    }


async def send_webhook(
    url: str, headers: dict, payload: PayloadType
) -> WebhookResponse:
    request_headers = httpx2.Headers(headers)
    request_headers["Accept-Encoding"] = "identity"
    try:
        async with async_open_validated_url(
            method="post",
            url=url,
            json=payload,
            headers=request_headers,
            timeout=15,
            raise_for_status=False,
            allow_private_targets=not settings.WEBHOOK_RESTRICT_PRIVATE,
            private_allowlist=settings.WEBHOOK_PRIVATE_ALLOWLIST,
        ) as response:
            return await read_webhook_response(response)
    except ValidationError as error:
        raise MessageNotDeliveredError("; ".join(error.messages)) from error
    except httpx2.TransportError as error:
        msg = "Unable to deliver webhook: could not connect to the remote server."
        raise MessageNotDeliveredError(msg) from error


class JSONWebhookBaseAddon(ChangeBaseAddon):
    verify_configuration = True
    icon = "webhook.svg"
    multiple = True

    def build_webhook_payload(self, change: Change) -> PayloadType:
        raise NotImplementedError

    def build_headers(self, change: Change, payload: PayloadType) -> dict[str, str]:
        return {}

    def render_activity_log(self, activity: AddonActivityLog) -> str:
        result = activity.details.get("result")
        if not isinstance(result, dict) or any(
            not isinstance(part := result.get(key), dict)
            or not isinstance(part.get("headers"), dict)
            for key in ("request", "response")
        ):
            return super().render_activity_log(activity)
        return render_to_string(
            "addons/webhook_log.html",
            {"activity": activity, "details": result},
        )

    def send_message(
        self, change: Change, headers: dict, payload: PayloadType
    ) -> WebhookResponse:
        return async_to_sync(send_webhook)(
            self.instance.configuration["webhook_url"], headers, payload
        )

    def change_event(
        self, change: Change, activity_log_id: int | None = None
    ) -> dict | None:
        """Deliver notification message."""
        with override("en"):
            payload = self.build_webhook_payload(change)
            headers = self.build_headers(change, payload)
            response = self.send_message(change, headers, payload)

            return {
                "request": {
                    "headers": headers,
                    "payload": payload,
                },
                "response": response,
            }


class WebhookAddon(JSONWebhookBaseAddon):
    """Class for Webhooks Addon."""

    name = "weblate.webhook.webhook"
    verbose = gettext_lazy("Webhook")
    description = gettext_lazy(
        "Sends notifications to external services based on selected events, following the Standard Webhooks specification."
    )
    version_added = "5.11"
    versions_changed = (
        (
            "5.15",
            "Compliance of the secret length with the specification is now validated.",
        ),
    )

    settings_form = WebhooksAddonForm

    def get_integration_instructions(
        self, user: User, request: HttpRequest | None = None
    ) -> str:
        return render_to_string(
            "addons/webhook_integration.html", {"addon": self, "user": user}
        )

    def build_webhook_payload(self, change: Change) -> PayloadType:
        """Build a Schema-valid payload from change event."""
        data: dict[str, int | str | list] = {
            "change_id": change.id,
            "action": change.get_action_display(),
            "timestamp": change.timestamp.isoformat(),
        }
        if change.target:
            data["target"] = split_plural(change.target)
        if change.old:
            data["old"] = split_plural(change.old)
        if change.unit:
            data["source"] = split_plural(change.unit.source)
            data["context"] = change.unit.context
        if url := change.get_absolute_url():
            data["url"] = url
        if change.author:
            data["author"] = change.author.username
        if change.user:
            data["user"] = change.user.username
        if change.project:
            data["project"] = change.project.slug
        if change.component:
            data["component"] = change.component.slug
        if change.translation:
            data["translation"] = change.translation.language.code
        if change.component and (category := change.component.category):
            categories = []
            while category is not None:
                categories.append(category.slug)
                category = category.category
            if categories:
                data["category"] = categories
        self.validate_payload(data)
        return data

    def build_headers(self, change: Change, payload: PayloadType) -> dict[str, str]:
        """Build headers following Standard Webhooks specifications."""
        webhook_id = change.get_uuid().hex
        attempt_time = timezone.now()
        headers: dict[str, str] = {
            "webhook-timestamp": str(attempt_time.timestamp()),
            "webhook-id": webhook_id,
            "webhook-signature": "",
        }
        if secret := self.instance.configuration.get("secret", ""):
            headers["webhook-signature"] = standard_webhooks_sign(
                secret,
                webhook_id,
                attempt_time,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            )

        return headers

    def validate_payload(self, payload) -> None:
        try:
            validate_schema(payload, "weblate-messaging.schema.json")
        except (
            jsonschema.exceptions.ValidationError,
            jsonschema.exceptions.SchemaError,
        ) as error:
            raise MessageNotDeliveredError from error


change_event_webhook = OpenApiWebhook(
    name="AddonWebhook",
    # The receiver is not a DRF view. A raw operation keeps API error examples
    # from being attached to the outgoing webhook request by our AutoSchema.
    decorator={
        "post": {
            "operationId": "addon_webhook_event",
            "summary": "A webhook event for an add-on",
            "description": "Pushes events to a notification URL.",
            "tags": ["webhooks", "addons"],
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": load_schema("weblate-messaging.schema.json"),
                        "examples": {
                            "TranslationChanged": {
                                "summary": "Translation changed",
                                "value": {
                                    "change_id": 123,
                                    "action": "Translation changed",
                                    "timestamp": "2026-01-01T00:00:00Z",
                                },
                            }
                        },
                    }
                }
            },
            "responses": {"2XX": {"description": "No response body"}},
        },
    },
)


class SlackWebhookAddon(JSONWebhookBaseAddon):
    name = "weblate.webhook.slack"
    verbose = gettext_lazy("Slack Webhooks")
    description = gettext_lazy(
        "Sends notification to a Slack channel based on selected events."
    )
    icon = "slack.svg"
    settings_form = BaseWebhooksAddonForm
    version_added = "5.12"

    def get_integration_instructions(
        self, user: User, request: HttpRequest | None = None
    ) -> str:
        return render_to_string(
            "addons/slack_integration.html", {"addon": self, "user": user}
        )

    def build_webhook_payload(self, change: Change) -> PayloadType:
        message_header = ""
        if change.path_object:
            message_header += f"{key_name(change.path_object)} - "
        message_header += change.get_action_display()
        return {
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": message_header,
                    },
                },
                {
                    "type": "section",
                    "text": {
                        "type": "plain_text",
                        "text": str(change.get_details_display(trusted=True))
                        or "No details",
                    },
                    "accessory": {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "View",
                        },
                        "value": "view-change",
                        "url": get_site_url(change.get_absolute_url()),
                    },
                },
            ]
        }
