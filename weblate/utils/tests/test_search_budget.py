# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.db import connection, connections
from django.test import SimpleTestCase, TransactionTestCase
from django.urls import reverse

from weblate.utils.search_budget import (
    RELATED_SEARCH_SQL_MARKER,
    SearchBudget,
    SearchBudgetExceededError,
    activate_search_budget,
    regex_query_budget_session,
    search_budget_session,
)


class SearchBudgetConcurrencyTest(SimpleTestCase):
    def test_overlapping_sessions_keep_cursor_setting_local(self) -> None:
        original_settings = connections["default"].settings_dict
        first_ready = Event()
        second_ready = Event()
        first_finished = Event()

        def first() -> None:
            current = connections["default"]
            with search_budget_session():
                activate_search_budget()
                self.assertIsNot(current.settings_dict, original_settings)
                first_ready.set()
                self.assertTrue(second_ready.wait(5))
            self.assertIs(current.settings_dict, original_settings)
            first_finished.set()

        def second() -> None:
            self.assertTrue(first_ready.wait(5))
            current = connections["default"]
            with search_budget_session():
                activate_search_budget()
                self.assertIsNot(current.settings_dict, original_settings)
                second_ready.set()
                self.assertTrue(first_finished.wait(5))
                self.assertTrue(current.settings_dict["DISABLE_SERVER_SIDE_CURSORS"])
            self.assertIs(current.settings_dict, original_settings)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_result = pool.submit(first)
            second_result = pool.submit(second)
            first_result.result()
            second_result.result()


class SearchBudgetTest(TransactionTestCase):
    def test_variant_query_reuses_active_search_budget(self) -> None:
        with search_budget_session() as search_budget:
            activate_search_budget()
            search_budget.remaining_ms = 0
            with regex_query_budget_session() as variant_budget:
                self.assertIs(variant_budget, search_budget)
                with (
                    self.assertRaises(SearchBudgetExceededError),
                    connection.cursor() as cursor,
                ):
                    cursor.execute("SELECT 'a' ~ 'a'")

    def test_budget_excludes_time_between_queries(self) -> None:
        original_cursor_setting = connection.settings_dict.get(
            "DISABLE_SERVER_SIDE_CURSORS"
        )
        with (
            patch("weblate.utils.search_budget.SEARCH_REGEX_BUDGET_SECONDS", 2),
            # Two 125 ms queries separated by more than the entire budget.
            patch(
                "weblate.utils.search_budget.monotonic",
                side_effect=[0, 0.125, 3, 3.125],
            ),
            search_budget_session() as budget,
        ):
            activate_search_budget()
            self.assertTrue(connection.settings_dict["DISABLE_SERVER_SIDE_CURSORS"])
            with connection.cursor() as cursor:
                cursor.execute("SELECT 'hello' ~ 'h'")
                self.assertTrue(cursor.fetchone()[0])
            self.assertEqual(budget.remaining_ms, 1875)
            with connection.cursor() as cursor:
                cursor.execute("SELECT 'hello' ~ 'h'")
                self.assertTrue(cursor.fetchone()[0])
            self.assertFalse(budget.expired)
            self.assertEqual(budget.remaining_ms, 1750)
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

    def test_related_search_timeout_recovers_connection(self) -> None:
        with (
            patch("weblate.utils.search_budget.SEARCH_REGEX_BUDGET_SECONDS", 0.2),
            search_budget_session(),
        ):
            activate_search_budget(related=True)
            with (
                self.assertRaisesMessage(
                    SearchBudgetExceededError, "Search query is too complex."
                ),
                connection.cursor() as cursor,
            ):
                cursor.execute(f"SELECT pg_sleep(1) {RELATED_SEARCH_SQL_MARKER}")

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
