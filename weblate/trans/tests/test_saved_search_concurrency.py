# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Concurrent saved-search creation at the schema limit."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import Client, RequestFactory, TransactionTestCase
from django.urls import reverse

from weblate.accounts.import_data import import_user_settings
from weblate.api.serializers import SavedSearchSerializer
from weblate.auth.models import User
from weblate.trans.models import Project, SavedSearch
from weblate.trans.models.saved_search import MAX_SAVED_SEARCHES
from weblate.utils.forms import QueryField

if TYPE_CHECKING:
    from weblate.auth.models import AuthenticatedHttpRequest


class SavedSearchConcurrencyTest(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = User.objects.create_superuser(
            "saved-search-manager", "manager@example.com", "password"
        )
        self.project = Project.objects.create(
            name="Saved search project", slug="saved-search-project"
        )

    def wait_for_blocked_connection(self, pid: int) -> None:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [pid])
                if cursor.fetchone()[0]:
                    return
            sleep(0.01)
        self.fail("The competing saved-search request did not wait for the scope lock")

    @staticmethod
    def current_pid() -> int:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            return cursor.fetchone()[0]

    def test_project_api_and_form_creation_share_lock(self) -> None:
        SavedSearch.objects.bulk_create(
            SavedSearch(project=self.project, name=f"Search {index}", query="a")
            for index in range(MAX_SAVED_SEARCHES - 1)
        )
        api_client = Client()
        api_client.force_login(self.user)
        form_client = Client()
        form_client.force_login(self.user)
        api_url = reverse(
            "api:project-saved-searches", kwargs={"slug": self.project.slug}
        )
        form_url = reverse(
            "project-saved-searches", kwargs={"project": self.project.slug}
        )
        first_validated = Event()
        release = Event()
        waiting_pid: Queue[int] = Queue()
        original_validate_name = SavedSearchSerializer.validate_name

        def pause_after_validation(
            serializer: SavedSearchSerializer, value: str
        ) -> str:
            result = original_validate_name(serializer, value)
            if value == "First":
                first_validated.set()
                self.assertTrue(release.wait(timeout=10))
            return result

        def create_api() -> tuple[int, bytes]:
            close_old_connections()
            try:
                response = api_client.post(
                    api_url,
                    {"name": "First", "query": "a"},
                    content_type="application/json",
                )
                return response.status_code, response.content
            finally:
                connection.close()

        def create_form() -> tuple[int, bytes]:
            close_old_connections()
            try:
                waiting_pid.put(self.current_pid())
                response = form_client.post(form_url, {"name": "Second", "query": "a"})
                return response.status_code, response.content
            finally:
                connection.close()

        with (
            patch.object(
                SavedSearchSerializer, "validate_name", pause_after_validation
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(create_api)
            self.assertTrue(first_validated.wait(timeout=10))
            second = executor.submit(create_form)
            try:
                self.wait_for_blocked_connection(waiting_pid.get(timeout=10))
            finally:
                release.set()
            api_response = first.result(timeout=10)
            form_response = second.result(timeout=10)

        self.assertEqual(api_response[0], 201)
        self.assertEqual(form_response[0], 200)
        self.assertIn(b"at most 50 searches", form_response[1])
        self.assertEqual(self.project.savedsearch_set.count(), MAX_SAVED_SEARCHES)

    def test_user_import_and_form_creation_share_lock(self) -> None:
        SavedSearch.objects.bulk_create(
            SavedSearch(user=self.user, name=f"Search {index}", query="a")
            for index in range(MAX_SAVED_SEARCHES - 1)
        )
        form_client = Client()
        form_client.force_login(self.user)
        form_url = reverse("saved-search-create")
        data = {
            "basic": {},
            "profile": {},
            "saved_searches": [
                {"name": "Imported", "query": "imported", "description": ""}
            ],
        }
        request = cast("AuthenticatedHttpRequest", RequestFactory().post("/"))
        request.user = self.user
        first_locked = Event()
        release = Event()
        waiting_pid: Queue[int] = Queue()
        original_clean = QueryField.clean

        def pause_query(field: QueryField, value: str) -> str:
            if value == "imported":
                first_locked.set()
                self.assertTrue(release.wait(timeout=10))
            return original_clean(field, value)

        def import_search() -> list[str]:
            close_old_connections()
            try:
                return import_user_settings(self.user, data, request=request)
            finally:
                connection.close()

        def create_form() -> tuple[int, bytes]:
            close_old_connections()
            try:
                waiting_pid.put(self.current_pid())
                response = form_client.post(form_url, {"name": "Second", "query": "a"})
                return response.status_code, response.content
            finally:
                connection.close()

        with (
            patch.object(QueryField, "clean", pause_query),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(import_search)
            self.assertTrue(first_locked.wait(timeout=10))
            second = executor.submit(create_form)
            try:
                self.wait_for_blocked_connection(waiting_pid.get(timeout=10))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=10), [])
            form_response = second.result(timeout=10)

        self.assertEqual(form_response[0], 200)
        self.assertIn(b"at most 50 searches", form_response[1])
        self.assertEqual(self.user.savedsearch_set.count(), MAX_SAVED_SEARCHES)
