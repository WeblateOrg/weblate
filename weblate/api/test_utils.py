# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Mapping


class PaginatedResponse(Protocol):
    content: bytes
    status_code: int


class PaginatedClient(Protocol):
    def get(self, path: str) -> PaginatedResponse: ...


def collect_paginated_results(
    client: PaginatedClient, response: PaginatedResponse
) -> list[object]:
    """Return every result from a paginated API response, following ``next``."""
    results: list[object] = []
    current = response
    while True:
        payload = cast("Mapping[str, object]", json.loads(current.content))
        results.extend(cast("list[object]", payload["results"]))
        next_url = payload["next"]
        if not next_url:
            return results
        current = client.get(cast("str", next_url))
        if current.status_code != 200:
            msg = f"Unexpected status code {current.status_code} while following pagination"
            raise AssertionError(msg)
