# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse

from weblate.utils.search_budget import (
    SearchBudget,
    SearchBudgetExceededError,
    activate_search_budget,
    search_budget_session,
)


class SearchBudgetTest(TransactionTestCase):
    def test_budget_excludes_time_between_queries(self) -> None:
        original_cursor_setting = connection.settings_dict.get(
            "DISABLE_SERVER_SIDE_CURSORS"
        )
        with (
            patch("weblate.utils.search_budget.SEARCH_REGEX_BUDGET_SECONDS", 0.2),
            search_budget_session() as budget,
        ):
            activate_search_budget()
            self.assertTrue(connection.settings_dict["DISABLE_SERVER_SIDE_CURSORS"])
            with (
                patch("weblate.utils.search_budget.monotonic", return_value=1e9),
                connection.cursor() as cursor,
            ):
                cursor.execute("SELECT 'hello' ~ 'h'")
                self.assertTrue(cursor.fetchone()[0])
            self.assertFalse(budget.expired)
        self.assertEqual(
            connection.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS"),
            original_cursor_setting,
        )

    def test_expired_budget_rejects_later_statements(self) -> None:
        budget = SearchBudget(remaining_ms=0)
        with self.assertRaises(SearchBudgetExceededError):
            budget.execute(lambda *_: None, "SELECT 'a' ~ 'a'", None, False, {})

    def test_query_timeout_recovers_connection(self) -> None:
        with (
            patch("weblate.utils.search_budget.SEARCH_REGEX_BUDGET_SECONDS", 0.2),
            search_budget_session(),
        ):
            activate_search_budget()
            with (
                self.assertRaises(SearchBudgetExceededError),
                connection.cursor() as cursor,
            ):
                cursor.execute("SELECT pg_sleep(1), 'a' ~ 'a'")

        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            self.assertEqual(cursor.fetchone()[0], 1)
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "0")

    def test_expensive_regex_returns_search_error(self) -> None:
        with patch("weblate.utils.search_budget.SEARCH_REGEX_BUDGET_SECONDS", 0.2):
            response = self.client.get(
                reverse("api:unit-list"),
                {"q": 'source:r"((a?){10}){100}"'},
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Regular expression is too complex", response.content.decode())
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_search_page_handles_expensive_regex(self) -> None:
        with patch("weblate.utils.search_budget.SEARCH_REGEX_BUDGET_SECONDS", 0.2):
            response = self.client.get("/search/", {"q": 'source:r"((a?){10}){100}"'})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Regular expression is too complex", response.content.decode())
