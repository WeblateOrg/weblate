# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Locking of glossary flags shared by all languages of an entry."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from typing import TYPE_CHECKING
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase
from django.urls import reverse

from weblate.trans.models import Unit
from weblate.trans.tests.utils import RepoTestMixin, clear_users_cache, create_test_user

if TYPE_CHECKING:
    from weblate.auth.models import User


class GlossaryFlagsLockTest(RepoTestMixin, TransactionTestCase):
    CREATE_GLOSSARIES = True

    def setUp(self) -> None:
        clear_users_cache()
        self.addCleanup(clear_users_cache)
        self.clone_test_repos()
        super().setUp()
        self.component = self.create_component()
        self.glossary = self.component.project.glossaries[0]
        self.user = create_test_user()
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])

        german = self.glossary.translation_set.get(language__code="de")
        german.add_unit(None, "context", "source", "Quelle", author=self.user)
        self.source = self.glossary.source_translation.unit_set.get(source="source")
        self.german = self.source.unit_set.get(translation__language__code="de")
        self.italian = self.glossary.translation_set.get(language__code="it")
        self.italian_unit = Unit.objects.get(
            translation__component=self.component,
            translation__language__code="it",
            source="Thank you for using Weblate.",
        )

    def get_client(self) -> Client:
        client = Client()
        client.force_login(self.user)
        return client

    def wait_for_blocked_connection(self, pid: int) -> None:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [pid])
                if cursor.fetchone()[0]:
                    return
            sleep(0.01)
        self.fail("Adding the term did not wait for the Tools edit")

    def test_add_checks_flags_committed_by_tools_edit(self) -> None:
        """Adding a term to Italian sees German marked forbidden meanwhile."""
        edited = Event()
        release = Event()
        adding_pid: Queue[int] = Queue()
        original = Unit.update_extra_flags

        def update_extra_flags(
            unit: Unit,
            extra_flags: str,
            user: User,
            save: bool = True,
            *,
            enforce_permissions: bool = True,
        ) -> None:
            original(
                unit,
                extra_flags,
                user,
                save,
                enforce_permissions=enforce_permissions,
            )
            if unit.pk == self.german.pk:
                # Keep the Tools edit transaction, and its locks, open
                edited.set()
                if not release.wait(10):
                    msg = "Tools edit was not released"
                    raise TimeoutError(msg)

        def tools_edit() -> int:
            close_old_connections()
            try:
                return (
                    self.get_client()
                    .post(
                        reverse("edit_context", kwargs={"pk": self.german.pk}),
                        {"addflag": "forbidden", "scope": "translation"},
                    )
                    .status_code
                )
            finally:
                connection.close()

        def add_term() -> dict:
            close_old_connections()
            try:
                client = self.get_client()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    adding_pid.put(cursor.fetchone()[0])
                return client.post(
                    reverse(
                        "js-add-glossary", kwargs={"unit_id": self.italian_unit.pk}
                    ),
                    {
                        "context": "context",
                        "source_0": "source",
                        "target_0": "fonte",
                        "translation": self.italian.pk,
                        "existing_glossary_source": self.source.pk,
                        "read_only": 1,
                    },
                ).json()
            finally:
                connection.close()

        with (
            patch.object(Unit, "update_extra_flags", update_extra_flags),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            tools = executor.submit(tools_edit)
            try:
                self.assertTrue(edited.wait(10))
                adding = executor.submit(add_term)
                self.wait_for_blocked_connection(adding_pid.get(timeout=10))
            finally:
                release.set()
            self.assertEqual(tools.result(timeout=30), 302)
            content = adding.result(timeout=30)

        self.assertEqual(content["responseCode"], 400, content)
        self.assertIn(
            "cannot be both untranslatable and forbidden", content["responseDetails"]
        )
        self.source.refresh_from_db()
        self.german.refresh_from_db()
        self.assertEqual(self.source.extra_flags, "")
        self.assertEqual(self.german.extra_flags, "forbidden")
        self.assertFalse(
            self.source.unit_set.filter(translation__language__code="it").exists()
        )
