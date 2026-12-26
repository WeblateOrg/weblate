# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from rest_framework.pagination import CursorPagination
from rest_framework.settings import api_settings

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from rest_framework.request import Request
    from rest_framework.views import APIView


class StandardPagination(CursorPagination):
    page_size = cast("int", api_settings.PAGE_SIZE)
    page_size_query_param = "page_size"
    max_page_size = 1000
    ordering = "id"

    def get_ordering(
        self, request: Request, queryset: QuerySet, view: APIView | None
    ) -> tuple[str, ...]:
        if view is not None:
            view_ordering = getattr(view, "get_ordering", None)
            if callable(view_ordering):
                ordering = view_ordering()
                if ordering is not None:
                    if isinstance(ordering, str):
                        return (ordering,)
                    return tuple(ordering)
        return super().get_ordering(request, queryset, view)

    def get_paginated_response_schema(self, schema):
        """
        Make the response schema compatible with OpenAPI 3.1 specification.

        As of drf-spectacular[sidecar]==0.30.0, pagination schemas are not
        compatible by default with OpenAPI 3.1.1. This method overrides the default.
        Later updates might fix this issue.

        https://github.com/tfranzel/drf-spectacular/issues/1360
        """
        schema = super().get_paginated_response_schema(schema)
        schema["properties"]["next"].pop("nullable")
        schema["properties"]["previous"].pop("nullable")

        # DRF CursorPagination includes a stray quote in the next-page example.
        schema["properties"]["next"]["example"] = (
            f"http://api.example.org/accounts/?{self.cursor_query_param}=cD00OBY%3D"
        )
        return schema


class LargePagination(StandardPagination):
    page_size = StandardPagination.page_size * 4
    max_page_size = 10000
