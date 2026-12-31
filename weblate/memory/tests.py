# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import tempfile
from datetime import timedelta
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, Mock, PropertyMock, call, patch

from django.core.exceptions import FieldDoesNotExist, FieldError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, models, transaction
from django.db.models import Q
from django.db.models.functions import MD5
from django.db.models.signals import post_save
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from jsonschema import validate
from jsonschema.exceptions import ValidationError as JSONSchemaValidationError
from translate.storage.tmx import tmxunit
from weblate_schemas import load_schema

from weblate.auth.data import SELECTION_ALL, SELECTION_MANUAL
from weblate.auth.models import Group, Permission, Role, User
from weblate.formats.helpers import NamedBytesIO
from weblate.lang.data import FORMULA_WITH_ZERO
from weblate.lang.models import Language, Plural
from weblate.memory.machine import (
    CONTEXT_MATCH_QUALITY,
    DIFFERENT_CONTEXT_PENALTY_FACTOR,
    PENDING_MEMORY_PENALTY_FACTOR,
    WeblateMemory,
)
from weblate.memory.models import (
    MEMORY_IMPORT_BATCH_SIZE,
    MEMORY_LOOKUP_LIMIT,
    MEMORY_LOOKUP_PREFIX_LENGTH,
    Memory,
    MemoryImportError,
    MemoryQuerySet,
    MemoryScope,
    MemoryScopeMigrationState,
    batch_import_entries,
    load_memory_json_data,
    load_memory_tmx_store,
)
from weblate.memory.tasks import (
    MEMORY_COMPONENT_BACKFILL_STATE,
    MEMORY_SCOPE_BACKFILL_STALE_SECONDS,
    MEMORY_SCOPE_BACKFILL_STATE,
    MEMORY_SCOPE_COMPACTION_STALE_SECONDS,
    MEMORY_SCOPE_COMPACTION_STATE,
    MEMORY_UPDATE_LOOKUP_CHUNK_SIZE,
    MemoryGroupEntry,
    backfill_memory_scope_components,
    backfill_memory_scopes,
    cleanup_orphaned_memory,
    compact_memory_scopes,
    get_duplicate_memory_candidate_groups,
    get_group_matching_memory,
    handle_unit_translation_change,
    import_memory,
    resume_memory_component_backfill,
    resume_memory_scope_backfill,
    set_scope_source_project_ids,
    update_memory,
    update_memory_bulk,
    update_memory_statuses,
)
from weblate.memory.utils import (
    CATEGORY_FILE,
    CATEGORY_PRIVATE_OFFSET,
    CATEGORY_SHARED,
)
from weblate.memory.views import MemoryView
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Category, Change, Component, Project
from weblate.trans.tasks import (
    category_removal,
    component_removal,
    delete_collected_component_memory,
    delete_component_memory,
)
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.trans.tests.utils import create_another_user, get_test_actor, get_test_file
from weblate.utils.hash import hash_to_checksum
from weblate.utils.ratelimit import RateLimitHttpRequest
from weblate.utils.state import STATE_APPROVED, STATE_TRANSLATED
from weblate.workspaces.models import Workspace


def add_document(source: str = "Hello", target: str = "Ahoj") -> Memory:
    return Memory.objects.create(
        source_language=Language.objects.get(code="en"),
        target_language=Language.objects.get(code="cs"),
        source=source,
        target=target,
        origin="test",
        legacy_from_file=True,
        legacy_shared=False,
        status=Memory.STATUS_ACTIVE,
    )


class MemoryReadReplicaRouter:
    def db_for_read(self, model: type[models.Model], **_hints: object) -> str | None:
        if model._meta.app_label == "memory":  # ruff: ignore[private-member-access]
            return "memory_db"
        return None

    def db_for_write(self, model: type[models.Model], **_hints: object) -> str | None:
        if model._meta.app_label == "memory":  # ruff: ignore[private-member-access]
            return "default"
        return None


class MemoryReplicaWriteRouter:
    def db_for_read(self, model: type[models.Model], **_hints: object) -> str | None:
        if model._meta.app_label == "memory":  # ruff: ignore[private-member-access]
            return "memory_db"
        return None

    def db_for_write(self, model: type[models.Model], **_hints: object) -> str | None:
        if model._meta.app_label == "memory":  # ruff: ignore[private-member-access]
            return "memory_db"
        return None

    def allow_relation(self, obj1: models.Model, obj2: models.Model) -> bool | None:
        return True


class MemoryParserTest(SimpleTestCase):
    def test_import_batches_bound_text_size(self) -> None:
        entries = [Memory(source="ééé", target="x") for _ in range(3)]
        with patch("weblate.memory.models.MEMORY_IMPORT_BATCH_TEXT_BYTES", 10):
            self.assertEqual(
                [len(batch) for batch in batch_import_entries(entries)], [1, 1, 1]
            )

    def test_import_batches_write_large_entry_alone(self) -> None:
        entries = [Memory(source="x" * 12), Memory(source="y")]
        with patch("weblate.memory.models.MEMORY_IMPORT_BATCH_TEXT_BYTES", 10):
            self.assertEqual(
                [len(batch) for batch in batch_import_entries(entries)], [1, 1]
            )

    def test_load_memory_json_data(self) -> None:
        data = load_memory_json_data(Path(get_test_file("memory.json")).read_bytes())

        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["source"], "Hello")

    def test_load_memory_json_data_invalid_schema(self) -> None:
        with self.assertRaises(JSONSchemaValidationError):
            load_memory_json_data(
                Path(get_test_file("memory-invalid.json")).read_bytes()
            )

    def test_load_memory_tmx_store(self) -> None:
        store = load_memory_tmx_store(
            BytesIO(Path(get_test_file("memory.tmx")).read_bytes())
        )

        self.assertEqual(len(list(store.units)), 1)

    def test_json_entry_limit_precedes_schema_validation(self) -> None:
        with (
            override_settings(TRANSLATION_MAX_UNITS=1),
            patch("jsonschema.validate") as validate_data,
            self.assertRaisesMessage(MemoryImportError, "count of 1 strings"),
        ):
            load_memory_json_data(b"[{}, {}]")
        validate_data.assert_not_called()

    def test_json_schema_error_is_bounded(self) -> None:
        # Rendering the schema error would pretty-print the whole rejected entry
        content = b"[[" + b"[]," * 1000 + b"[]]]"
        with (
            BytesIO(content) as stream,
            patch.object(
                JSONSchemaValidationError, "__str__", side_effect=AssertionError
            ),
            self.assertLogs("weblate.errors", level="WARNING") as logs,
            self.assertRaisesMessage(
                MemoryImportError, "Could not parse JSON file: [[], []"
            ) as raised,
        ):
            Memory.objects.import_json(
                request=None, fileobj=stream, origin="memory.json"
            )
        self.assertLess(len(str(raised.exception)), 400)
        self.assertLess(len("".join(logs.output)), 400)

    def test_json_entry_limit_boundary(self) -> None:
        content = Path(get_test_file("memory.json")).read_bytes()
        with override_settings(TRANSLATION_MAX_UNITS=1):
            self.assertEqual(len(load_memory_json_data(content)), 1)

    @override_settings(TRANSLATION_MAX_SIZE=1)
    def test_import_size_limit_precedes_read(self) -> None:
        for method in ("import_json", "import_tmx", "import_other_format"):
            with (
                self.subTest(method=method),
                BytesIO(b"xx") as stream,
                patch.object(stream, "read", wraps=stream.read) as read,
                self.assertRaisesMessage(MemoryImportError, "1 bytes"),
            ):
                getattr(Memory.objects, method)(
                    request=None, fileobj=stream, origin="memory.json"
                )
            read.assert_not_called()

    def test_json_size_limit_boundary(self) -> None:
        content = Path(get_test_file("memory.json")).read_bytes()
        with override_settings(TRANSLATION_MAX_SIZE=len(content)):
            self.assertEqual(len(load_memory_json_data(content)), 1)
        with (
            override_settings(TRANSLATION_MAX_SIZE=len(content) - 1),
            self.assertRaisesMessage(MemoryImportError, "maximum allowed size"),
        ):
            load_memory_json_data(content)

    def test_tmx_limits_count_units_and_target_variants(self) -> None:
        source = b'<tuv xml:lang="en"><seg>Hello</seg></tuv>'
        target = b'<tuv xml:lang="cs"><seg>Ahoj</seg></tuv>'
        for units, targets in ((1, 1), (2, 1), (1, 2)):
            content = (
                b'<tmx version="1.4"><header srclang="en"/><body>'
                + (b"<tu>" + source + target * targets + b"</tu>") * units
                + b"</body></tmx>"
            )
            with (
                self.subTest(units=units, targets=targets),
                override_settings(TRANSLATION_MAX_UNITS=1),
            ):
                if units == targets == 1:
                    store = load_memory_tmx_store(BytesIO(content))
                    self.assertEqual(len(store.units), 1)
                else:
                    with self.assertRaisesMessage(
                        MemoryImportError, "count of 1 strings"
                    ):
                        load_memory_tmx_store(BytesIO(content))

    def test_import_tmx_missing_header(self) -> None:
        with self.assertRaisesMessage(
            MemoryImportError, "Header missing in the TMX file!"
        ):
            Memory.objects.import_tmx(
                request=None,
                fileobj=BytesIO(
                    b"""<?xml version="1.0" encoding="UTF-8"?>
<tmx version="1.4">
  <body>
    <tu>
      <tuv xml:lang="en"><seg>Hello</seg></tuv>
      <tuv xml:lang="cs"><seg>Ahoj</seg></tuv>
    </tu>
  </body>
</tmx>
"""
                ),
                origin="missing-header.tmx",
            )

    def test_bulk_matching_memory_uses_exact_md5_pairs(self) -> None:
        entries = [
            self.get_memory_group_entry(0, "source 1", "target 1"),
            self.get_memory_group_entry(1, "source 2", "target 2"),
        ]
        statuses = {key: status for _, key, _, status in entries}
        exact_match = self.get_matching_memory("source 1", "target 1")
        cross_pair = self.get_matching_memory("source 1", "target 2")

        memory_objects = MagicMock()
        memory_objects.filter.return_value = [exact_match, cross_pair]
        with patch.object(
            Memory.objects, "using", return_value=memory_objects
        ) as using_mock:
            existing, to_update = get_group_matching_memory(
                ("origin", 1, 2), entries, statuses
            )

        using_mock.assert_called_once_with("default")
        filter_mock = memory_objects.filter
        args, kwargs = filter_mock.call_args
        self.assertNotIn("source__in", kwargs)
        self.assertNotIn("target__in", kwargs)
        self.assertEqual(
            set(kwargs),
            {
                "origin__md5",
                "source_language_id",
                "target_language_id",
            },
        )
        self.assertEqual(kwargs["source_language_id"], 1)
        self.assertEqual(kwargs["target_language_id"], 2)
        self.assert_md5_value(kwargs["origin__md5"], "origin")
        self.assertEqual(
            self.get_query_pairs(args[0]),
            {("source 1", "target 1"), ("source 2", "target 2")},
        )
        self.assertEqual(
            existing["origin", 1, 2, "source 1", "target 1"], {("project", 1)}
        )
        self.assertNotIn(
            ("project", 1), existing["origin", 1, 2, "source 1", "target 2"]
        )
        self.assertEqual(to_update, [exact_match])

    def test_bulk_matching_memory_chunks_exact_md5_pairs(self) -> None:
        entries = [
            self.get_memory_group_entry(position, f"source {position}", "target")
            for position in range(MEMORY_UPDATE_LOOKUP_CHUNK_SIZE + 1)
        ]
        statuses = {key: status for _, key, _, status in entries}

        memory_objects = MagicMock()
        memory_objects.filter.return_value = []
        with patch.object(
            Memory.objects, "using", return_value=memory_objects
        ) as using_mock:
            get_group_matching_memory(("origin", 1, 2), entries, statuses)

        using_mock.assert_called_once_with("default")
        filter_mock = memory_objects.filter
        self.assertEqual(filter_mock.call_count, 2)
        first_args, first_kwargs = filter_mock.call_args_list[0]
        second_args, second_kwargs = filter_mock.call_args_list[1]
        self.assertEqual(
            len(self.get_query_pairs(first_args[0])), MEMORY_UPDATE_LOOKUP_CHUNK_SIZE
        )
        self.assertEqual(len(self.get_query_pairs(second_args[0])), 1)
        self.assert_md5_value(first_kwargs["origin__md5"], "origin")
        self.assert_md5_value(second_kwargs["origin__md5"], "origin")

    def get_memory_group_entry(
        self, position: int, source: str, target: str
    ) -> MemoryGroupEntry:
        return (
            position,
            ("origin", 1, 2, source, target),
            {
                "source_language_id": 1,
                "target_language_id": 2,
                "source": source,
                "context": "",
                "target": target,
                "origin": "origin",
                "add_shared": False,
                "add_workspace": False,
                "add_project": True,
                "add_user": False,
                "user_id": None,
                "workspace_id": None,
                "project_id": 1,
                "unit_state": STATE_TRANSLATED,
            },
            Memory.STATUS_ACTIVE,
        )

    def get_matching_memory(self, source: str, target: str) -> MagicMock:
        project_scope = MagicMock(
            scope=MemoryScope.SCOPE_PROJECT,
            project_id=1,
            source_component_id=None,
        )
        return MagicMock(
            origin="origin",
            source_language_id=1,
            target_language_id=2,
            source=source,
            target=target,
            status=Memory.STATUS_PENDING,
            legacy_user_id=None,
            legacy_project_id=1,
            legacy_shared=False,
            scopes=MagicMock(all=MagicMock(return_value=[project_scope])),
        )

    def get_query_pairs(self, query: Q) -> set[tuple[str, str]]:
        children = query.children if query.connector == "OR" else [query]
        pairs = set()
        for child in children:
            self.assertIsInstance(child, Q)
            lookups = dict(cast("Any", child).children)
            self.assertEqual(set(lookups), {"source__md5", "target__md5"})
            self.assertIsInstance(lookups["source__md5"], MD5)
            self.assertIsInstance(lookups["target__md5"], MD5)
            source = cast("MD5", lookups["source__md5"])
            target = cast("MD5", lookups["target__md5"])
            pairs.add(
                (
                    cast("Any", source.source_expressions[0]).value,
                    cast("Any", target.source_expressions[0]).value,
                )
            )
        return pairs

    def assert_md5_value(self, expression: MD5, value: str) -> None:
        self.assertIsInstance(expression, MD5)
        self.assertEqual(cast("Any", expression.source_expressions[0]).value, value)


class MemoryAdminTest(TestCase):
    def test_workspace_labels_in_scope_changelist(self) -> None:
        user = User.objects.create_superuser(
            "memory-admin", "memory-admin@example.com", password="testpassword"
        )
        self.client.force_login(user)
        verification = self.client.post(
            reverse("first-factor-verify"),
            {"target": "sensitive", "password": "testpassword"},
        )
        self.assertRedirects(
            verification, reverse("profile"), fetch_redirect_response=False
        )
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Memory admin source",
            target="Memory admin target",
        )
        scopes = {}
        for label in ("Zulu memory workspace", "Alpha memory workspace"):
            workspace = Workspace.objects.create(name_managed=True)
            project = Project.objects.create(
                name=label,
                slug=label.replace(" ", "-").lower(),
                workspace=workspace,
                access_control=Project.ACCESS_PUBLIC,
            )
            scopes[label] = MemoryScope.objects.create(
                memory=memory,
                scope=MemoryScope.SCOPE_WORKSPACE,
                workspace=workspace,
                source_project=project,
            )

        url = reverse("admin:memory_memoryscope_changelist")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        changelist = response.context["cl"]
        workspace_filter = next(
            spec
            for spec in changelist.filter_specs
            if getattr(spec, "field_path", None) == "workspace"
        )
        self.assertEqual(
            workspace_filter.lookup_choices,
            [(str(scopes[label].workspace_id), label) for label in sorted(scopes)],
        )
        for label in scopes:
            self.assertContains(
                response, f'<td class="field-workspace_label">{label}</td>', html=True
            )
        with self.assertNumQueries(1):
            labels = [
                changelist.model_admin.workspace_label(scope)
                for scope in changelist.result_list.all()
            ]
        self.assertCountEqual(labels, list(scopes))

        selected = scopes["Alpha memory workspace"]
        response = self.client.get(
            url, {"workspace__id__exact": str(selected.workspace_id)}
        )
        self.assertEqual(list(response.context["cl"].result_list), [selected])


class MemoryModelTest(FixtureTestCase):
    def test_grouped_status_updates_preserve_other_fields(self) -> None:
        self.create_automatic_memory(
            "Unchanged status entry", MemoryScope.SCOPE_PROJECT, project=self.project
        )
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        memories = Memory.objects.bulk_create(
            [
                Memory(
                    source_language=source_language,
                    target_language=target_language,
                    source=f"Grouped status source {index}",
                    target=f"Grouped status target {index}",
                    origin="grouped-status",
                    status=Memory.STATUS_PENDING
                    if index < 1001
                    else Memory.STATUS_ACTIVE,
                )
                for index in range(1002)
            ]
        )
        before = list(Memory.objects.order_by("pk").values())
        for memory in memories:
            memory.status = (
                Memory.STATUS_ACTIVE
                if memory.status == Memory.STATUS_PENDING
                else Memory.STATUS_PENDING
            )
        expected_statuses = {memory.pk: memory.status for memory in memories}
        notifications = Mock()
        post_save.connect(notifications, sender=Memory, weak=False)
        self.addCleanup(post_save.disconnect, notifications, sender=Memory)
        with CaptureQueriesContext(connection) as queries:
            update_memory_statuses(memories)
        self.assertEqual(len(queries), 3)
        for query in queries:
            self.assertTrue(query["sql"].startswith("UPDATE "))
            self.assertNotIn("CASE", query["sql"])
        for row in before:
            if row["id"] in expected_statuses:
                row["status"] = expected_statuses[row["id"]]
        self.assertEqual(list(Memory.objects.order_by("pk").values()), before)
        notifications.assert_not_called()

    def test_grouped_status_updates_empty(self) -> None:
        with self.assertNumQueries(0):
            update_memory_statuses([])

    def test_grouped_status_updates_use_primary_database(self) -> None:
        memory = self.create_automatic_memory(
            "Primary status update", MemoryScope.SCOPE_PROJECT, project=self.project
        )
        memory.status = Memory.STATUS_PENDING
        with (
            override_settings(
                DATABASE_ROUTERS=["weblate.memory.tests.MemoryReplicaWriteRouter"]
            ),
            self.assertNumQueries(1),
        ):
            update_memory_statuses([memory])
        memory.refresh_from_db(using="default")
        self.assertEqual(memory.status, Memory.STATUS_PENDING)

    def test_grouped_status_updates_roll_back(self) -> None:
        write = MemoryQuerySet.update
        for mixed_statuses in (False, True):
            with self.subTest(mixed_statuses=mixed_statuses):
                memories = [
                    self.create_automatic_memory(
                        f"Rollback status {mixed_statuses}-{index}",
                        MemoryScope.SCOPE_PROJECT,
                        project=self.project,
                    )
                    for index in range(3)
                ]
                if mixed_statuses:
                    Memory.objects.filter(pk=memories[-1].pk).update(
                        status=Memory.STATUS_PENDING
                    )
                selected = Memory.objects.filter(
                    pk__in=[memory.pk for memory in memories]
                )
                before = list(selected.order_by("pk").values())
                for memory in memories:
                    memory.status = Memory.STATUS_PENDING
                if mixed_statuses:
                    memories[-1].status = Memory.STATUS_ACTIVE
                calls = 0

                def fail_later_update(
                    queryset: MemoryQuerySet,
                    *,
                    first_id: int = memories[0].pk,
                    **kwargs: object,
                ) -> int:
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        self.assertEqual(
                            Memory.objects.get(pk=first_id).status,
                            Memory.STATUS_PENDING,
                        )
                        msg = "Status write failed"
                        raise DatabaseError(msg)
                    return write(queryset, **kwargs)

                with (
                    self.assertRaisesMessage(DatabaseError, "Status write failed"),
                    transaction.atomic(),
                    patch("weblate.memory.tasks.MEMORY_UPDATE_BATCH_SIZE", 2),
                    patch.object(
                        MemoryQuerySet,
                        "update",
                        autospec=True,
                        side_effect=fail_later_update,
                    ),
                ):
                    update_memory_statuses(memories)
                self.assertEqual(calls, 2)
                self.assertEqual(list(selected.order_by("pk").values()), before)

    def test_fuzzy_candidates_limit_distance_ties(self) -> None:
        memories = [
            self.create_automatic_memory(
                f"Candidate {index}", MemoryScope.SCOPE_PROJECT, project=self.project
            )
            for index in range(MEMORY_LOOKUP_LIMIT + 5)
        ]
        pending_ids = [memory.pk for memory in memories[::2]]
        Memory.objects.filter(pk__in=pending_ids).update(status=Memory.STATUS_PENDING)
        queryset = Memory.objects.filter(pk__in=[memory.pk for memory in memories])

        # Punctuation has no trigrams, so all candidates have equal distance.
        for limit in (0, 3, MEMORY_LOOKUP_LIMIT):
            with self.subTest(limit=limit):
                results = list(queryset.get_fuzzy_candidates("!!!", limit=limit))
                self.assertEqual(len(results), limit)
                self.assertEqual(len({result.pk for result in results}), limit)
                self.assertEqual(
                    results,
                    sorted(results, key=lambda result: (-result.status, result.pk)),
                )

    def test_fuzzy_candidates_select_nearest_visible_entries(self) -> None:
        hidden = [
            self.create_automatic_memory(
                "Hello world", MemoryScope.SCOPE_USER, user=self.user
            )
            for _ in range(MEMORY_LOOKUP_LIMIT + 1)
        ]
        nearest = self.create_automatic_memory(
            "Hello world!", MemoryScope.SCOPE_PROJECT, project=self.project
        )
        MemoryScope.objects.create(memory=nearest, scope=MemoryScope.SCOPE_GLOBAL_FILE)
        farther = self.create_automatic_memory(
            "Hello world again", MemoryScope.SCOPE_PROJECT, project=self.project
        )
        wrong_language = self.create_automatic_memory(
            "Hello world", MemoryScope.SCOPE_PROJECT, project=self.project
        )
        wrong_language.target_language = wrong_language.source_language
        wrong_language.save(update_fields=["target_language"])
        queryset = Memory.objects.filter(
            pk__in=[memory.pk for memory in [*hidden, nearest, farther, wrong_language]]
        ).get_lookup_queryset(
            nearest.source_language, nearest.target_language, None, self.project, False
        )

        self.assertEqual(
            list(queryset.get_fuzzy_candidates("Hello world", limit=1)), [nearest]
        )
        self.assertEqual(
            list(queryset.get_fuzzy_candidates("Hello world")), [nearest, farther]
        )
        self.assertEqual(
            list(
                queryset.filter(pk__in=[hidden[0].pk]).get_fuzzy_candidates(
                    "Hello world"
                )
            ),
            [],
        )

    def project_memory(self, queryset=None):
        if queryset is None:
            queryset = Memory.objects
        return queryset.filter(
            scopes__scope=MemoryScope.SCOPE_PROJECT,
            scopes__project=self.project,
        )

    def test_legacy_memory_owner_fields_are_not_public(self) -> None:
        for field in ("project", "user", "shared", "from_file"):
            with self.assertRaises(FieldDoesNotExist):
                Memory._meta.get_field(field)  # ruff: ignore[private-member-access]

        for lookup in (
            {"project": self.project},
            {"user": self.user},
            {"shared": True},
            {"from_file": True},
        ):
            with self.assertRaises(FieldError):
                Memory.objects.filter(**lookup).exists()

        for obj, attr in ((self.project, "memory_set"), (self.user, "memory_set")):
            with self.assertRaises(AttributeError):
                getattr(obj, attr)

    def import_memory_with_callbacks(
        self, project_id: int, component_id: int | None = None
    ) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            import_memory(project_id, component_id)

    def create_automatic_memory(
        self, source: str, scope: int, **scope_kwargs
    ) -> Memory:
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source=source,
            target=f"{source} target",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=scope,
            source_component=self.component,
            **scope_kwargs,
        )
        return memory

    def test_component_access_filters_automatic_memory_scopes(self) -> None:
        workspace = Workspace.objects.create(
            name="Restricted component memory workspace",
            use_workspace_tm=True,
            contribute_workspace_tm=True,
        )
        Project.objects.filter(pk=self.project.pk).update(
            workspace=workspace,
            use_workspace_tm=True,
            contribute_workspace_tm=True,
            contribute_shared_tm=True,
        )
        self.project.refresh_from_db()
        project_memory = self.create_automatic_memory(
            "Restricted project memory",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        workspace_memory = self.create_automatic_memory(
            "Restricted workspace memory",
            MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        shared_memory = self.create_automatic_memory(
            "Restricted shared memory",
            MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )

        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        self.user.clear_permissions_cache()

        queryset = Memory.objects.filter_type(
            project=self.project,
            use_shared=True,
            use_workspace=True,
            access_user=self.user,
        )
        self.assertNotIn(project_memory, queryset)
        self.assertNotIn(workspace_memory, queryset)
        self.assertNotIn(shared_memory, queryset)
        self.assertNotIn(
            project_memory,
            Memory.objects.filter_type(project=self.project),
        )
        unchecked = Memory.objects.filter_type_unchecked(
            project=self.project,
            use_shared=True,
            use_workspace=True,
        )
        self.assertIn(project_memory, unchecked)
        self.assertIn(workspace_memory, unchecked)
        self.assertIn(shared_memory, unchecked)

        group = Group.objects.create(
            name="Restricted memory component access",
            project_selection=SELECTION_MANUAL,
            language_selection=SELECTION_ALL,
        )
        group.roles.add(Role.objects.get(name="Power user"))
        group.components.add(self.component)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

        queryset = Memory.objects.filter_type(
            project=self.project,
            use_shared=True,
            use_workspace=True,
            access_user=self.user,
        )
        self.assertIn(project_memory, queryset)
        self.assertIn(workspace_memory, queryset)
        self.assertNotIn(shared_memory, queryset)

        destination = Project.objects.create(
            name="Workspace memory destination",
            slug="workspace-memory-destination",
            workspace=workspace,
            use_workspace_tm=True,
        )
        group.projects.add(destination)
        self.user.userblock_set.create(project=self.project)
        self.user.clear_permissions_cache()

        self.assertNotIn(self.component.id, self.user.component_permissions)
        self.assertFalse(self.user.can_access_component(self.component))
        self.assertTrue(self.user.can_access_project(destination))
        queryset = Memory.objects.filter_type(
            project=destination,
            use_workspace=True,
            access_user=self.user,
        )
        self.assertNotIn(workspace_memory, queryset)
        self.assertNotIn(
            workspace_memory,
            Memory.objects.visible_to_user(self.user, alias="default"),
        )

    def test_automatic_memory_scopes_track_component(self) -> None:
        workspace = Workspace.objects.create(
            name="Tracked component memory workspace",
            contribute_workspace_tm=True,
        )
        Project.objects.filter(pk=self.project.pk).update(
            workspace=workspace,
            contribute_workspace_tm=True,
            contribute_shared_tm=True,
        )
        self.project.refresh_from_db()
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")

        update_memory(
            source_language_id=source_language.id,
            target_language_id=target_language.id,
            source="Tracked component source",
            context="",
            target="Tracked component target",
            origin=self.component.full_slug,
            add_shared=True,
            add_workspace=True,
            add_project=True,
            add_user=True,
            user_id=self.user.id,
            workspace_id=workspace.id,
            project_id=self.project.id,
            component_id=self.component.id,
            unit_state=STATE_TRANSLATED,
        )

        self.assertEqual(
            set(
                MemoryScope.objects.filter(
                    memory__source="Tracked component source",
                    source_component=self.component,
                ).values_list("scope", flat=True)
            ),
            {
                MemoryScope.SCOPE_PROJECT,
                MemoryScope.SCOPE_SHARED,
                MemoryScope.SCOPE_USER,
                MemoryScope.SCOPE_WORKSPACE,
            },
        )

    def test_component_restriction_removes_and_rebuilds_shared_memory(self) -> None:
        self.project.contribute_shared_tm = True
        self.project.save(update_fields=["contribute_shared_tm"])
        shared_memory = self.create_automatic_memory(
            "Restriction transition shared memory",
            MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )

        self.component.restricted = True
        self.component.save(update_fields=["restricted"])

        self.assertFalse(Memory.objects.filter(pk=shared_memory.pk).exists())

        self.component.restricted = False
        with patch(
            "weblate.trans.models.component.import_memory.delay_on_commit"
        ) as mocked_import:
            self.component.save(update_fields=["restricted"])

        mocked_import.assert_called_once_with(self.project.id, self.component.id)

    def test_component_restriction_waits_for_legacy_scope_backfill(self) -> None:
        workspace = Workspace.objects.create(name="Legacy restriction workspace")
        project_memory = self.create_automatic_memory(
            "Legacy restricted project memory",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        workspace_memory = self.create_automatic_memory(
            "Legacy restricted workspace memory",
            MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        shared_memory = self.create_automatic_memory(
            "Legacy restricted shared memory",
            MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        legacy_memories = (project_memory, workspace_memory, shared_memory)
        MemoryScope.objects.filter(memory__in=legacy_memories).update(
            source_component=None
        )

        self.component.restricted = True
        self.component.save(update_fields=["restricted"])

        self.assertTrue(Memory.objects.filter(pk=project_memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=workspace_memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=shared_memory.pk).exists())

        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()
        backfill_memory_scope_components()

        self.assertEqual(
            project_memory.scopes.get().source_component_id, self.component.id
        )
        self.assertEqual(
            workspace_memory.scopes.get().source_component_id, self.component.id
        )
        self.assertFalse(Memory.objects.filter(pk=shared_memory.pk).exists())

    def test_partial_save_does_not_apply_unsaved_restriction(self) -> None:
        shared_memory = self.create_automatic_memory(
            "Partial save shared memory",
            MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        self.component.restricted = True
        self.component.priority += 1

        self.component.save(update_fields=["priority"])

        self.component.refresh_from_db()
        self.assertFalse(self.component.restricted)
        self.assertTrue(Memory.objects.filter(pk=shared_memory.pk).exists())

    def test_component_attribution_backfill(self) -> None:
        self.project.contribute_shared_tm = True
        self.project.save(update_fields=["contribute_shared_tm"])
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        restricted_memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Backfilled restricted source",
            target="Backfilled restricted target",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        project_scope = MemoryScope.objects.create(
            memory=restricted_memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=restricted_memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        unresolved_memory = Memory.objects.create(
            source_language=restricted_memory.source_language,
            target_language=restricted_memory.target_language,
            source="Unresolved shared source",
            target="Unresolved shared target",
            origin="removed-project/removed-component",
            status=Memory.STATUS_ACTIVE,
        )
        unresolved_scope = MemoryScope.objects.create(
            memory=unresolved_memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        file_scope = MemoryScope.objects.create(
            memory=restricted_memory,
            scope=MemoryScope.SCOPE_GLOBAL_FILE,
        )
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()

        backfill_memory_scope_components()

        project_scope.refresh_from_db()
        unresolved_scope.refresh_from_db()
        file_scope.refresh_from_db()
        self.assertEqual(project_scope.source_component_id, self.component.id)
        self.assertFalse(
            restricted_memory.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists()
        )
        self.assertIsNone(unresolved_scope.source_component_id)
        self.assertIsNone(file_scope.source_component_id)
        self.assertIn(
            unresolved_memory,
            Memory.objects.filter_type(use_shared=True, access_user=self.user),
        )

    def test_component_attribution_backfill_resolves_renamed_project(self) -> None:
        old_slug = "renamed-memory-project"
        relative_component_path = self.component.full_slug.split("/", 1)[1]
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Renamed component attribution source",
            target="Prejmenovany cil komponenty",
            origin=f"{old_slug}/{relative_component_path}",
            status=Memory.STATUS_ACTIVE,
        )
        project_scope = MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()

        backfill_memory_scope_components()

        project_scope.refresh_from_db()
        self.assertEqual(project_scope.source_component_id, self.component.id)
        self.assertFalse(memory.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists())

    def test_component_attribution_backfill_ignores_moved_project(self) -> None:
        old_project = Project.objects.create(
            name="Old component project",
            slug="old-component-project",
        )
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Moved project attribution source",
            target="Presunuty cil projektu",
            origin=f"{old_project.slug}/{self.component.slug}",
            status=Memory.STATUS_ACTIVE,
        )
        project_scope = MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=old_project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=old_project,
        )
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()

        backfill_memory_scope_components()

        project_scope.refresh_from_db()
        self.assertIsNone(project_scope.source_component_id)
        self.assertTrue(memory.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists())

    def test_component_attribution_ignores_historical_paths(self) -> None:
        old_project = Project.objects.create(
            name="Old path history project",
            slug="old-path-history-project",
        )
        old_component_slug = "old-path-history-component"
        historical_memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Historical project and path pair",
            target="Historicky par projektu a cesty",
            origin=f"{old_project.slug}/{old_component_slug}",
            status=Memory.STATUS_ACTIVE,
        )
        historical_scope = MemoryScope.objects.create(
            memory=historical_memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=old_project,
        )
        unrelated_memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Unrelated project and historical path",
            target="Nesouvisejici projekt a historicka cesta",
            origin=f"{self.project.slug}/{old_component_slug}",
            status=Memory.STATUS_ACTIVE,
        )
        unrelated_scope = MemoryScope.objects.create(
            memory=unrelated_memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()

        backfill_memory_scope_components()

        historical_scope.refresh_from_db()
        self.assertIsNone(historical_scope.source_component_id)
        unrelated_scope.refresh_from_db()
        self.assertIsNone(unrelated_scope.source_component_id)

    def test_component_attribution_backfill_ignores_renamed_path(self) -> None:
        category = Category.objects.create(
            project=self.project,
            name="Current memory category",
            slug="current-memory-category",
        )
        Component.objects.filter(pk=self.component.pk).update(
            category=category,
            restricted=True,
        )
        self.component.refresh_from_db()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Renamed path attribution source",
            target="Prejmenovana cesta komponenty",
            origin=(f"{self.project.slug}/old-memory-category/old-memory-component"),
            status=Memory.STATUS_ACTIVE,
        )
        project_scope = MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()

        backfill_memory_scope_components()

        project_scope.refresh_from_db()
        self.assertIsNone(project_scope.source_component_id)
        self.assertTrue(memory.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists())

    def test_component_attribution_prefers_current_reused_path(self) -> None:
        old_category = Category.objects.create(
            project=self.project,
            name="Reused memory category",
            slug="reused-memory-category",
        )
        current_category = Category.objects.create(
            project=self.project,
            name="Current memory category",
            slug="current-memory-category",
        )
        Component.objects.filter(pk=self.component.pk).update(
            category=current_category,
            restricted=True,
        )
        self.component.refresh_from_db()
        replacement = self.create_link_existing(
            name="Replacement memory component",
            slug=self.component.slug,
            category=old_category,
        )
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Reused current path source",
            target="Nahrazeny cil aktualni cesty",
            origin=replacement.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        project_scope = MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()

        backfill_memory_scope_components()

        project_scope.refresh_from_db()
        self.assertEqual(project_scope.source_component_id, replacement.id)
        self.assertTrue(memory.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists())

    def test_resume_component_attribution_backfill_restarts_for_new_scopes(
        self,
    ) -> None:
        last_memory_id = (
            MemoryScope.objects.order_by("-id").values_list("id", flat=True).first()
            or 0
        )
        state = MemoryScopeMigrationState.objects.create(
            name=MEMORY_COMPONENT_BACKFILL_STATE,
            last_memory_id=last_memory_id,
            completed=True,
        )
        memory = self.create_automatic_memory(
            "Late component backfill scope",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        memory.scopes.update(source_component=None)

        with patch(
            "weblate.memory.tasks.backfill_memory_scope_components.delay"
        ) as mocked_delay:
            resume_memory_component_backfill()

        state.refresh_from_db()
        self.assertEqual(state.last_memory_id, last_memory_id)
        self.assertFalse(state.completed)
        mocked_delay.assert_called_once_with()

    def test_resume_component_attribution_backfill_ignores_terminal_scope(
        self,
    ) -> None:
        memory = self.create_automatic_memory(
            "Terminal component backfill scope",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        memory.origin = "removed-project/removed-component"
        memory.save(update_fields=["origin"])
        memory.scopes.update(source_component=None)
        MemoryScopeMigrationState.objects.filter(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        ).delete()
        backfill_memory_scope_components()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_COMPONENT_BACKFILL_STATE
        )

        with patch(
            "weblate.memory.tasks.backfill_memory_scope_components.delay"
        ) as mocked_delay:
            resume_memory_component_backfill()

        state.refresh_from_db()
        self.assertTrue(state.completed)
        self.assertGreaterEqual(state.last_memory_id, memory.scopes.get().id)
        self.assertIsNone(memory.scopes.get().source_component_id)
        mocked_delay.assert_not_called()

    def test_component_deletion_retains_memory_by_default(self) -> None:
        memories = [
            self.create_automatic_memory(
                "Retained project memory",
                MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ),
            self.create_automatic_memory(
                "Retained shared memory",
                MemoryScope.SCOPE_SHARED,
                source_project=self.project,
            ),
            self.create_automatic_memory(
                "Retained personal memory",
                MemoryScope.SCOPE_USER,
                user=self.user,
            ),
        ]

        self.component.delete()

        self.assertEqual(
            Memory.objects.filter(pk__in=[memory.pk for memory in memories]).count(),
            len(memories),
        )
        self.assertFalse(
            MemoryScope.objects.filter(
                memory__in=memories, source_component__isnull=False
            ).exists()
        )

    def test_component_deletion_retains_unattributed_memory(self) -> None:
        memory = self.create_automatic_memory(
            "Untracked retained component memory",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        memory.scopes.update(source_component=None)
        scope = memory.scopes.get()

        self.component.delete()

        scope.refresh_from_db()
        self.assertIsNone(scope.source_component_id)

    def test_optional_component_memory_deletion_preserves_personal_scope(self) -> None:
        project_memory = self.create_automatic_memory(
            "Deleted component project memory",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        shared_memory = self.create_automatic_memory(
            "Deleted component shared memory",
            MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        personal_memory = self.create_automatic_memory(
            "Preserved component personal memory",
            MemoryScope.SCOPE_USER,
            user=self.user,
        )

        delete_component_memory(self.component)

        self.assertFalse(Memory.objects.filter(pk=project_memory.pk).exists())
        self.assertFalse(Memory.objects.filter(pk=shared_memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=personal_memory.pk).exists())

    def test_optional_component_memory_deletion_removes_current_legacy_origin(
        self,
    ) -> None:
        memory = self.create_automatic_memory(
            "Current legacy component cleanup",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        memory.scopes.update(source_component=None)

        delete_component_memory(self.component)

        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())

    def test_component_removal_deletes_memory_written_after_initial_cleanup(
        self,
    ) -> None:
        late_memories: list[Memory] = []

        def delete_with_late_write(cleanup) -> None:
            delete_collected_component_memory(cleanup)
            if not late_memories:
                late_memories.append(
                    self.create_automatic_memory(
                        "Late component removal memory",
                        MemoryScope.SCOPE_PROJECT,
                        project=self.project,
                    )
                )

        with patch(
            "weblate.trans.tasks.delete_collected_component_memory",
            side_effect=delete_with_late_write,
        ):
            component_removal(self.component.pk, self.user.pk, delete_memory=True)

        self.assertFalse(Memory.objects.filter(pk=late_memories[0].pk).exists())

    def test_optional_component_memory_deletion_preserves_historical_origin(
        self,
    ) -> None:
        category = Category.objects.create(
            project=self.project,
            name="Current cleanup category",
            slug="current-cleanup-category",
        )
        Component.objects.filter(pk=self.component.pk).update(category=category)
        self.component.refresh_from_db()
        Change.objects.create(
            user=get_test_actor(self),
            project=self.project,
            action=ActionEvents.RENAME_PROJECT,
            old="old-cleanup-project",
            target=self.project.slug,
        )
        Change.objects.create(
            user=get_test_actor(self),
            project=self.project,
            action=ActionEvents.RENAME_CATEGORY,
            old="old-cleanup-category",
            target=category.slug,
        )
        Change.objects.create(
            user=get_test_actor(self),
            component=self.component,
            action=ActionEvents.RENAME_COMPONENT,
            old="old-cleanup-component",
            target=self.component.slug,
        )
        memory = self.create_automatic_memory(
            "Historical component cleanup",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        memory.origin = "old-cleanup-project/old-cleanup-category/old-cleanup-component"
        memory.save(update_fields=["origin"])
        memory.scopes.update(source_component=None)

        delete_component_memory(self.component)

        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())

    def test_optional_component_memory_deletion_preserves_moved_project(self) -> None:
        old_project = Project.objects.create(
            name="Old cleanup project",
            slug="old-cleanup-project",
        )
        Change.objects.create(
            user=get_test_actor(self),
            component=self.component,
            action=ActionEvents.MOVE_COMPONENT,
            old=old_project.slug,
            target=self.project.slug,
        )
        memory = self.create_automatic_memory(
            "Moved component cleanup",
            MemoryScope.SCOPE_PROJECT,
            project=old_project,
        )
        memory.origin = f"{old_project.slug}/{self.component.slug}"
        memory.save(update_fields=["origin"])
        memory.scopes.update(source_component=None)

        delete_component_memory(self.component)

        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())

    def create_reused_origin_memory(
        self, source: str, origin: str | None = None
    ) -> list[Memory]:
        """Create memory of a renamed project whose old path is now reused."""
        renamed_project = Project.objects.get_or_create(
            name="Renamed memory project",
            slug="renamed-memory-project",
        )[0]
        result = []
        for scope_kwargs in (
            {"scope": MemoryScope.SCOPE_PROJECT, "project": renamed_project},
            {"scope": MemoryScope.SCOPE_SHARED, "source_project": renamed_project},
        ):
            memory = Memory.objects.create(
                source_language=Language.objects.get(code="en"),
                target_language=Language.objects.get(code="cs"),
                source=source,
                target=f"{source} target",
                origin=origin or self.component.full_slug,
                status=Memory.STATUS_ACTIVE,
            )
            MemoryScope.objects.create(memory=memory, **scope_kwargs)
            result.append(memory)
        return result

    def test_optional_component_memory_deletion_preserves_reused_origin(self) -> None:
        removed = self.create_link_existing(
            name="Reused origin component", slug="reused-origin-component"
        )
        memories = self.create_reused_origin_memory(
            "Reused origin cleanup", removed.full_slug
        )
        legacy = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Reused origin legacy cleanup",
            target="Reused origin legacy cleanup target",
            origin=removed.full_slug,
            legacy_project=memories[0].scopes.get().project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=legacy).delete()
        legacy_unknown = Memory.objects.create(
            source_language=legacy.source_language,
            target_language=legacy.target_language,
            source="Unknown owner legacy cleanup",
            target="Unknown owner legacy cleanup target",
            origin=removed.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=legacy_unknown).delete()
        # Attributed to an existing component which used the path before
        attributed = self.create_automatic_memory(
            "Reused origin attributed cleanup",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        unattributed = self.create_automatic_memory(
            "Reused origin unattributed cleanup",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        unattributed.scopes.update(source_component=None)
        Memory.objects.filter(pk__in=(attributed.pk, unattributed.pk)).update(
            origin=removed.full_slug
        )

        component_removal(removed.pk, self.user.pk, delete_memory=True)

        for memory in (*memories, legacy, legacy_unknown, attributed):
            self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertFalse(Memory.objects.filter(pk=unattributed.pk).exists())

    def test_update_memory_preserves_reused_origin(self) -> None:
        renamed_component = None
        same_project_component = self.create_link_existing(
            name="Other category memory component",
            slug="other-category-memory-component",
        )
        for autoclean_tm, bulk in ((False, False), (False, True), (True, False)):
            with self.subTest(autoclean_tm=autoclean_tm, bulk=bulk):
                source = f"Reused origin update {autoclean_tm} {bulk}"
                memories = self.create_reused_origin_memory(source)
                same_project_memory = self.create_automatic_memory(
                    source, MemoryScope.SCOPE_PROJECT, project=self.project
                )
                same_project_memory.scopes.update(
                    source_component=same_project_component
                )
                if renamed_component is None:
                    renamed_component = self.create_link_existing(
                        name="Renamed memory component",
                        slug="renamed-memory-component",
                        project=memories[0].scopes.get().project,
                    )
                mixed = self.create_automatic_memory(
                    source, MemoryScope.SCOPE_PROJECT, project=self.project
                )
                MemoryScope.objects.create(
                    memory=mixed,
                    scope=MemoryScope.SCOPE_PROJECT,
                    project=memories[0].scopes.get().project,
                    source_component=renamed_component,
                )
                # Personal scopes have no project, only the source component
                personal = Memory.objects.create(
                    source_language=memories[0].source_language,
                    target_language=memories[0].target_language,
                    source=source,
                    target=memories[0].target,
                    origin=self.component.full_slug,
                    status=Memory.STATUS_ACTIVE,
                )
                MemoryScope.objects.create(
                    memory=personal,
                    scope=MemoryScope.SCOPE_USER,
                    user=self.user,
                    source_component=renamed_component,
                )
                unattributed_personal = Memory.objects.create(
                    source_language=memories[0].source_language,
                    target_language=memories[0].target_language,
                    source=source,
                    target=memories[0].target,
                    origin=self.component.full_slug,
                    status=Memory.STATUS_ACTIVE,
                )
                MemoryScope.objects.create(
                    memory=unattributed_personal,
                    scope=MemoryScope.SCOPE_USER,
                    user=self.user,
                )
                unknown_owner = Memory.objects.create(
                    source_language=memories[0].source_language,
                    target_language=memories[0].target_language,
                    source=source,
                    target=memories[0].target,
                    origin=self.component.full_slug,
                    status=Memory.STATUS_ACTIVE,
                )
                MemoryScope.objects.filter(memory=unknown_owner).delete()
                # Unreviewed translation makes matching entries pending, while
                # autoclean applies to active entries only.
                Project.objects.filter(pk=self.project.pk).update(
                    autoclean_tm=autoclean_tm, translation_review=not autoclean_tm
                )
                payload = {
                    "source_language_id": memories[0].source_language_id,
                    "target_language_id": memories[0].target_language_id,
                    "source": source,
                    "context": "",
                    "target": memories[0].target,
                    "origin": self.component.full_slug,
                    "add_shared": False,
                    "add_workspace": False,
                    "add_project": True,
                    "add_user": False,
                    "user_id": None,
                    "workspace_id": None,
                    "project_id": self.project.id,
                    "component_id": self.component.id,
                    "unit_state": STATE_TRANSLATED,
                }

                if bulk:
                    update_memory_bulk([payload])
                else:
                    update_memory(**payload)

                self.assertTrue(Memory.objects.filter(pk=unknown_owner.pk).exists())

                for memory in memories:
                    memory.refresh_from_db()
                    self.assertEqual(memory.status, Memory.STATUS_ACTIVE)
                    self.assertIsNone(memory.scopes.get().source_component_id)
                same_project_memory.refresh_from_db()
                self.assertEqual(same_project_memory.status, Memory.STATUS_ACTIVE)
                self.assertEqual(
                    same_project_memory.scopes.get().source_component_id,
                    same_project_component.id,
                )
                mixed.refresh_from_db()
                self.assertEqual(mixed.status, Memory.STATUS_ACTIVE)
                self.assertEqual(
                    list(mixed.scopes.values_list("project_id", flat=True)),
                    [memories[0].scopes.get().project_id],
                )
                if not autoclean_tm:
                    self.assertTrue(
                        Memory.objects.filter(
                            source=source,
                            status=Memory.STATUS_PENDING,
                            scopes__source_component=self.component,
                            scopes__project=self.project,
                        ).exists()
                    )
                personal.refresh_from_db()
                self.assertEqual(personal.status, Memory.STATUS_ACTIVE)
                self.assertEqual(
                    personal.scopes.get().source_component_id, renamed_component.id
                )
                unattributed_personal.refresh_from_db()
                self.assertEqual(unattributed_personal.status, Memory.STATUS_ACTIVE)
                self.assertIsNone(
                    unattributed_personal.scopes.get().source_component_id
                )
                self.assertTrue(
                    Memory.objects.filter(
                        source=source,
                        scopes__scope=MemoryScope.SCOPE_PROJECT,
                        scopes__project=self.project,
                        scopes__source_component=self.component,
                    ).exists()
                )

    def test_bulk_reused_origin_keeps_project_statuses_separate(self) -> None:
        project_b = Project.objects.create(
            name="Other memory project",
            slug="other-memory-project",
            translation_review=True,
        )
        component_b = self.create_link_existing(
            name="Other memory component",
            slug="other-memory-component",
            project=project_b,
        )
        Project.objects.filter(pk=self.project.pk).update(translation_review=False)
        origin = "reused/origin"
        source = "Shared origin source"
        target = "Shared origin target"
        language = Language.objects.get(code="en")
        translated_language = Language.objects.get(code="cs")
        for project, component, status in (
            (self.project, self.component, Memory.STATUS_ACTIVE),
            (project_b, component_b, Memory.STATUS_PENDING),
        ):
            memory = Memory.objects.create(
                source_language=language,
                target_language=translated_language,
                source=source,
                target=target,
                origin=origin,
                status=status,
            )
            MemoryScope.objects.create(
                memory=memory,
                scope=MemoryScope.SCOPE_PROJECT,
                project=project,
                source_component=component,
            )

        def payload(project: Project, component: Component) -> dict:
            return {
                "source_language_id": language.id,
                "target_language_id": translated_language.id,
                "source": source,
                "target": target,
                "context": "",
                "origin": origin,
                "project_id": project.id,
                "component_id": component.id,
                "workspace_id": None,
                "user_id": None,
                "unit_state": STATE_TRANSLATED,
                "add_project": True,
                "add_shared": False,
                "add_workspace": False,
                "add_user": False,
            }

        with patch.object(
            Component, "full_slug", new_callable=PropertyMock, return_value=origin
        ):
            update_memory_bulk(
                [payload(self.project, self.component), payload(project_b, component_b)]
            )

        self.assertEqual(
            set(
                Memory.objects.filter(source=source).values_list(
                    "scopes__project_id", "status"
                )
            ),
            {
                (self.project.pk, Memory.STATUS_ACTIVE),
                (project_b.pk, Memory.STATUS_PENDING),
            },
        )

    def test_optional_category_memory_deletion_preserves_personal_scope(self) -> None:
        category = Category.objects.create(
            name="Deleted memory category",
            slug="deleted-memory-category",
            project=self.project,
        )
        self.component.category = category
        self.component.save(update_fields=["category"])
        project_memory = self.create_automatic_memory(
            "Deleted category project memory",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        personal_memory = self.create_automatic_memory(
            "Preserved category personal memory",
            MemoryScope.SCOPE_USER,
            user=self.user,
        )

        category_removal(category.pk, self.user.pk, delete_memory=True)

        self.assertFalse(Memory.objects.filter(pk=project_memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=personal_memory.pk).exists())

    def test_category_removal_deletes_memory_written_after_initial_cleanup(
        self,
    ) -> None:
        category = Category.objects.create(
            name="Late memory category",
            slug="late-memory-category",
            project=self.project,
        )
        self.component.category = category
        self.component.save(update_fields=["category"])
        late_memories: list[Memory] = []

        def delete_with_late_write(cleanup) -> None:
            delete_collected_component_memory(cleanup)
            if not late_memories:
                late_memories.append(
                    self.create_automatic_memory(
                        "Late category removal memory",
                        MemoryScope.SCOPE_PROJECT,
                        project=self.project,
                    )
                )

        with patch(
            "weblate.trans.tasks.delete_collected_component_memory",
            side_effect=delete_with_late_write,
        ):
            category_removal(category.pk, self.user.pk, delete_memory=True)

        self.assertFalse(Memory.objects.filter(pk=late_memories[0].pk).exists())

    def test_category_deletion_retains_unattributed_memory(self) -> None:
        category = Category.objects.create(
            name="Retained memory category",
            slug="retained-memory-category",
            project=self.project,
        )
        self.component.category = category
        self.component.save(update_fields=["category"])
        memory = self.create_automatic_memory(
            "Untracked retained category memory",
            MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        memory.scopes.update(source_component=None)
        scope = memory.scopes.get()

        category_removal(category.pk, self.user.pk)

        scope.refresh_from_db()
        self.assertIsNone(scope.source_component_id)

    def handle_unit_translation_change_with_callbacks(self, unit, user) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            handle_unit_translation_change(unit, user)

    def translate_with_callbacks(self, unit, user, target: str, state: int) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            unit.translate(user, target, state)

    def test_machine(self) -> None:
        memory = add_document()
        unit = self.get_unit()
        machine_translation = WeblateMemory({})
        self.assertEqual(
            machine_translation.search(unit, "Hello", None),
            [
                {
                    "quality": CONTEXT_MATCH_QUALITY,
                    "service": "Weblate Translation Memory",
                    "context": "",
                    "origin": "File: test",
                    "source": "Hello",
                    "text": "Ahoj",
                    "original_source": "Hello",
                    "show_quality": True,
                    "delete_url": None,
                }
            ],
        )

        self.user.is_superuser = True
        self.user.save()
        self.assertEqual(
            machine_translation.search(unit, "Hello", self.user),
            [
                {
                    "quality": CONTEXT_MATCH_QUALITY,
                    "service": "Weblate Translation Memory",
                    "context": "",
                    "origin": "File: test",
                    "source": "Hello",
                    "original_source": "Hello",
                    "text": "Ahoj",
                    "show_quality": True,
                    "delete_url": f"/api/memory/{memory.pk}/",
                }
            ],
        )

    def test_machine_labels_compacted_shared_scope_by_visible_scope(self) -> None:
        unit = self.get_unit()
        source_project = Project.objects.create(
            name="Shared memory source",
            slug="shared-memory-source",
            contribute_shared_tm=True,
        )
        self.project.use_shared_tm = True
        self.project.save(update_fields=["use_shared_tm"])
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source=unit.source,
            target="Sdileny kompaktni cil",
            origin="shared-memory-source/component",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=source_project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=source_project,
        )

        suggestions = list(WeblateMemory({}).search(unit, unit.source, None))

        self.assertEqual(suggestions[0]["origin"], f"Shared: {memory.origin}")

    def test_origin_display_labels_compacted_workspace_scope_by_visible_scope(
        self,
    ) -> None:
        workspace = Workspace.objects.create(
            name="Workspace memory source",
            use_workspace_tm=True,
            contribute_workspace_tm=True,
        )
        source_project = Project.objects.create(
            name="Workspace memory source",
            slug="workspace-memory-source",
            workspace=workspace,
            contribute_workspace_tm=True,
        )
        self.project.workspace = workspace
        self.project.use_workspace_tm = True
        self.project.save(update_fields=["workspace", "use_workspace_tm"])
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Workspace compacted source",
            target="Pracovni kompaktni cil",
            origin="workspace-memory-source/component",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=source_project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=source_project,
        )
        memory = Memory.objects.prefetch_scopes().get(pk=memory.pk)

        self.assertEqual(
            memory.get_origin_display(project=self.project, user=None),
            f"Workspace: {memory.origin}",
        )

    def test_machine_personal_memory_does_not_fetch_users(self) -> None:
        unit = self.get_unit()
        language_en = Language.objects.get(code="en")
        language_cs = Language.objects.get(code="cs")
        for index in range(3):
            Memory.objects.create(
                source_language=language_en,
                target_language=language_cs,
                source="Hello",
                target=f"Ahoj {index}",
                origin=f"test {index}",
                legacy_user=self.user,
                status=Memory.STATUS_ACTIVE,
            )

        machine_translation = WeblateMemory({})

        with CaptureQueriesContext(connection) as queries:
            results = machine_translation.search(unit, "Hello", self.user)

        self.assertEqual(len(results), 3)
        self.assertTrue(all(result["delete_url"] for result in results))
        user_queries = [
            query["sql"] for query in queries if '"weblate_auth_user"' in query["sql"]
        ]
        self.assertEqual(user_queries, [])

    def test_machine_batch(self) -> None:
        add_document()
        unit = self.get_unit()
        machine_translation = WeblateMemory({})
        unit.source = "Hello"
        machine_translation.batch_translate([unit])
        machinery = unit.machinery
        del machinery["origin"]
        self.assertEqual(
            machinery, {"quality": [CONTEXT_MATCH_QUALITY], "translation": ["Ahoj"]}
        )

    def test_machine_plurals(self) -> None:
        unit = self.get_unit("Orangutan has %d banana.\n")

        # Use plural with zero
        translation = unit.translation
        language = translation.language
        plural = translation.plural
        translation.plural = language.plural_set.get_or_create(
            source=Plural.SOURCE_CLDR_ZERO,
            defaults={
                "formula": FORMULA_WITH_ZERO[plural.formula],
                "number": plural.number + 1,
            },
        )[0]
        translation.save()

        add_document("Orangutan has banana.", "Orangutan má banán.")
        machine_translation = WeblateMemory({})
        # Use ridiculously low threshold to get matches on all PostgreSQL versions
        # while testing as this behavior differs.
        machine_translation.batch_translate([unit], threshold=1)
        machinery = unit.machinery
        del machinery["origin"]
        self.assertEqual(
            machinery,
            {
                "quality": [89, 91, 89, 89],
                "translation": [
                    "Orangutan má banán.",
                    "Orangutan má banán.",
                    "Orangutan má banán.",
                    "Orangutan má banán.",
                ],
            },
        )

    def make_import_entries(
        self, count: int, *, prefix: str = "Import"
    ) -> list[Memory]:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        return [
            Memory(
                source_language=source_language,
                target_language=target_language,
                source=f"{prefix} {index}",
                target=f"Imported target {index}",
                origin="memory.json",
                context="context",
                status=Memory.STATUS_ACTIVE,
            )
            for index in range(count)
        ]

    def test_import_queries_scale_by_batch(self) -> None:
        query_counts = []
        for count in (1, MEMORY_IMPORT_BATCH_SIZE):
            entries = self.make_import_entries(count, prefix=f"Import {count}")
            with CaptureQueriesContext(connection) as queries:
                processed = Memory.objects.import_entries(
                    entries, user=self.user, project=None, from_file=True
                )
            self.assertEqual(processed, count)
            query_counts.append(len(queries))
        self.assertEqual(query_counts[0], query_counts[1])
        self.assertLessEqual(query_counts[0], 6)
        entries = self.make_import_entries(4, prefix="Multiple batches")
        with (
            patch("weblate.memory.models.MEMORY_IMPORT_BATCH_SIZE", 2),
            CaptureQueriesContext(connection) as queries,
        ):
            Memory.objects.import_entries(
                entries, user=self.user, project=None, from_file=True
            )
        self.assertEqual(len(queries), 2 * query_counts[0])

    def test_import_deduplicates_within_and_across_batches(self) -> None:
        entries = self.make_import_entries(2)
        with patch("weblate.memory.models.MEMORY_IMPORT_BATCH_SIZE", 2):
            count = Memory.objects.import_entries(
                [entries[0], entries[0], entries[1], entries[0]],
                user=self.user,
                project=None,
                from_file=True,
            )
        self.assertEqual(count, 4)
        self.assertEqual(Memory.objects.filter(origin="memory.json").count(), 2)
        with CaptureQueriesContext(connection) as queries:
            count = Memory.objects.import_entries(
                self.make_import_entries(2),
                user=self.user,
                project=None,
                from_file=True,
            )
        self.assertEqual(count, 2)
        self.assertFalse(any("INSERT INTO" in query["sql"] for query in queries))
        self.assertEqual(
            MemoryScope.objects.filter(
                scope=MemoryScope.SCOPE_USER_FILE,
                user=self.user,
                memory__origin="memory.json",
            ).count(),
            2,
        )

    def test_import_reuses_scoped_memory_and_normalizes_legacy_owner(self) -> None:
        entries = self.make_import_entries(1)
        memory = entries[0]
        memory.legacy_project = self.project
        memory.legacy_from_file = True
        memory.save()
        Memory.objects.import_entries(
            self.make_import_entries(1), user=self.user, project=None, from_file=True
        )
        memory.refresh_from_db()
        self.assertIsNone(memory.legacy_project_id)
        self.assertFalse(memory.legacy_from_file)
        self.assertEqual(Memory.objects.filter(origin="memory.json").count(), 1)
        self.assertEqual(
            set(memory.scopes.values_list("scope", flat=True)),
            {MemoryScope.SCOPE_PROJECT_FILE, MemoryScope.SCOPE_USER_FILE},
        )

    def test_import_prefers_destination_scope_over_lower_id(self) -> None:
        first, preferred = [self.make_import_entries(1)[0] for _ in range(2)]
        first.legacy_project = self.project
        first.legacy_from_file = True
        first.save()
        preferred.legacy_user = self.user
        preferred.legacy_from_file = True
        preferred.save()
        Memory.objects.import_entries(
            self.make_import_entries(1), user=self.user, project=None, from_file=True
        )
        self.assertFalse(first.scopes.filter(user=self.user).exists())
        self.assertEqual(Memory.objects.filter(origin="memory.json").count(), 2)

    def test_import_preserves_unscoped_memory_and_distinct_identity(self) -> None:
        unscoped = self.make_import_entries(1)[0]
        unscoped.save()
        entries = self.make_import_entries(3)
        entries[1].source = entries[0].source
        entries[1].target = entries[0].target
        entries[1].context = "other context"
        entries[2].source = entries[0].source
        entries[2].target = entries[0].target
        entries[2].status = Memory.STATUS_PENDING
        Memory.objects.import_entries(
            entries, user=self.user, project=None, from_file=True
        )
        self.assertFalse(unscoped.scopes.exists())
        self.assertEqual(Memory.objects.filter(origin="memory.json").count(), 4)

    @override_settings(
        DATABASE_ROUTERS=["weblate.memory.tests.MemoryReadReplicaRouter"]
    )
    def test_import_uses_write_database(self) -> None:
        entries = self.make_import_entries(1)
        for _ in range(2):
            Memory.objects.import_entries(
                entries, user=self.user, project=None, from_file=True
            )
        self.assertEqual(
            Memory.objects.using("default").filter(origin="memory.json").count(), 1
        )
        self.assertEqual(
            MemoryScope.objects.using("default")
            .filter(user=self.user, scope=MemoryScope.SCOPE_USER_FILE)
            .count(),
            1,
        )

    def test_rejected_import_writes_nothing(self) -> None:
        for filename in ("memory.json", "memory.tmx", "cs.po"):
            content = Path(get_test_file(filename)).read_bytes()
            if filename == "memory.json":
                content = json.dumps(json.loads(content) * 2).encode()
            with (
                self.subTest(filename=filename),
                override_settings(TRANSLATION_MAX_UNITS=1),
                NamedBytesIO(filename, content) as handle,
                self.assertRaisesMessage(MemoryImportError, "maximum allowed count"),
                patch.object(Memory.objects, "import_entries") as write,
            ):
                Memory.objects.import_file(request=None, fileobj=handle, user=self.user)
            write.assert_not_called()

    def test_import_batch_rolls_back_when_scope_write_fails(self) -> None:
        entries = self.make_import_entries(2)
        with (
            patch(
                "weblate.memory.models.MemoryScopeManager.bulk_create_for_memories",
                side_effect=DatabaseError("Scope write failed"),
            ),
            self.assertRaisesMessage(DatabaseError, "Scope write failed"),
        ):
            Memory.objects.import_entries(
                entries, user=self.user, project=None, from_file=True
            )
        self.assertFalse(Memory.objects.filter(origin="memory.json").exists())

    def test_tmx_language_error_precedes_all_writes(self) -> None:
        content = (
            b'<tmx version="1.4"><header srclang="en"/><body>'
            b'<tu><tuv xml:lang="en"><seg>Hello</seg></tuv>'
            b'<tuv xml:lang="cs"><seg>Ahoj</seg></tuv></tu>'
            b'<tu><tuv xml:lang="en"><seg>Hello again</seg></tuv>'
            b'<tuv xml:lang="unknown-language"><seg>Unknown</seg></tuv></tu>'
            b"</body></tmx>"
        )
        with self.assertRaisesMessage(MemoryImportError, "Could not find language"):
            Memory.objects.import_tmx(
                request=None,
                fileobj=BytesIO(content),
                origin="invalid-language.tmx",
                user=self.user,
                from_file=True,
            )
        self.assertFalse(Memory.objects.filter(origin="invalid-language.tmx").exists())

    def test_json_language_lookups_do_not_scale_queries(self) -> None:
        def count_queries(languages: list[str], expected: int) -> int:
            content = json.dumps(
                [
                    {
                        "source_language": "en",
                        "target_language": language,
                        "source": "Hello",
                        "target": "Ahoj",
                        "origin": "test",
                        "category": CATEGORY_FILE,
                    }
                    for language in languages
                ]
            )
            with CaptureQueriesContext(connection) as queries:
                processed = Memory.objects.import_json(
                    request=None,
                    fileobj=BytesIO(content.encode()),
                    origin="languages.json",
                    user=self.user,
                )
            self.assertEqual(processed, expected)
            return len(queries)

        # Repeated and distinct unknown codes, including alias expansion
        self.assertEqual(
            count_queries(["unknown-language"], 0),
            count_queries(
                ["unknown-language"] * 10
                + ["eng_x-r_r+z"] * 10
                + [f"unknown-{i}" for i in range(10)],
                0,
            ),
        )
        # Distinct spellings of a known code
        count_queries(["cs"], 1)
        self.assertEqual(
            count_queries(["cs."], 1),
            count_queries(["cs" + "." * i for i in range(1, 20)], 19),
        )

    def test_tmx_language_lookups_do_not_scale_queries(self) -> None:
        def count_queries(languages: list[str]) -> int:
            content = (
                '<tmx version="1.4"><header srclang="en"/><body><tu>'
                '<tuv xml:lang="en"><seg>Hello</seg></tuv>'
                + "".join(
                    f'<tuv xml:lang="{language}"><seg>Ahoj</seg></tuv>'
                    for language in languages
                )
                + "</tu></body></tmx>"
            )
            with CaptureQueriesContext(connection) as queries:
                processed = Memory.objects.import_tmx(
                    request=None,
                    fileobj=BytesIO(content.encode()),
                    origin="languages.tmx",
                    user=self.user,
                )
            self.assertEqual(processed, 1)
            return len(queries)

        count_queries(["cs"])
        self.assertEqual(
            count_queries(["cs."]),
            count_queries(["cs" + "." * i for i in range(1, 20)]),
        )

    def test_tmx_context_is_read_once_per_unit(self) -> None:
        content = (
            b'<tmx version="1.4"><header srclang="en"/><body><tu>'
            b'<prop type="x-context">example</prop>'
            b'<tuv xml:lang="en"><seg>Hello</seg></tuv>'
            b'<tuv xml:lang="cs"><seg>Ahoj</seg></tuv>'
            b'<tuv xml:lang="de"><seg>Hallo</seg></tuv>'
            b'<tuv xml:lang="fr"><seg>Bonjour</seg></tuv>'
            b"</tu></body></tmx>"
        )
        original_getcontext = tmxunit.getcontext
        with (
            patch.object(
                tmxunit,
                "getcontext",
                autospec=True,
                side_effect=original_getcontext,
            ) as getcontext,
            patch.object(Memory.objects, "import_entries", return_value=3) as write,
        ):
            Memory.objects.import_tmx(
                request=None,
                fileobj=BytesIO(content),
                origin="context.tmx",
                user=self.user,
            )

        getcontext.assert_called_once()
        entries = write.call_args.args[0]
        self.assertEqual(len(entries), 3)
        self.assertEqual({entry.context for entry in entries}, {"example"})

    def test_tmx_expanded_text_limit_precedes_writes(self) -> None:
        source = "x" * 1_000
        content = (
            '<tmx version="1.4"><header srclang="en"/><body><tu>'
            f'<tuv xml:lang="en"><seg>{source}</seg></tuv>'
            + "".join(
                f'<tuv xml:lang="{language}"><seg>target</seg></tuv>'
                for language in ("cs", "de", "fr")
            )
            + "</tu></body></tmx>"
        ).encode()
        with (
            override_settings(TRANSLATION_MAX_SIZE=len(content)),
            patch.object(Memory.objects, "import_entries") as write,
            self.assertRaisesMessage(MemoryImportError, "maximum allowed size"),
        ):
            Memory.objects.import_tmx(
                request=None,
                fileobj=BytesIO(content),
                origin="expanded.tmx",
                user=self.user,
            )
        write.assert_not_called()

    def test_tmx_expanded_multibyte_text_limit_precedes_writes(self) -> None:
        source = "é" * 500
        content = (
            '<tmx version="1.4"><header srclang="en"/><body><tu>'
            f'<tuv xml:lang="en"><seg>{source}</seg></tuv>'
            + "".join(
                f'<tuv xml:lang="{language}"><seg>target</seg></tuv>'
                for language in ("cs", "de")
            )
            + "</tu></body></tmx>"
        ).encode()
        with (
            override_settings(TRANSLATION_MAX_SIZE=len(content)),
            patch.object(Memory.objects, "import_entries") as write,
            self.assertRaisesMessage(MemoryImportError, "maximum allowed size"),
        ):
            Memory.objects.import_tmx(
                request=None,
                fileobj=BytesIO(content),
                origin="multibyte.tmx",
                user=self.user,
            )
        write.assert_not_called()

    @override_settings(TRANSLATION_MAX_SIZE=1)
    def test_import_command_enforces_size_limit(self) -> None:
        with self.assertRaisesMessage(CommandError, "maximum allowed size"):
            call_command("import_memory", get_test_file("memory.json"))

    def do_import_file_command_test(
        self, filename: str, expected_count: int, **cmd_kwargs
    ) -> None:
        call_command("import_memory", filename, **cmd_kwargs)
        self.assertEqual(
            MemoryScope.objects.filter(
                scope=MemoryScope.SCOPE_GLOBAL_FILE,
                memory__status=Memory.STATUS_ACTIVE,
            ).count(),
            expected_count,
        )

    def test_import_tmx_command(self) -> None:
        self.do_import_file_command_test(get_test_file("memory.tmx"), 2)
        scope = (
            MemoryScope.objects.filter(
                scope=MemoryScope.SCOPE_GLOBAL_FILE,
                memory__status=Memory.STATUS_ACTIVE,
            )
            .select_related("memory")
            .first()
        )
        assert scope is not None
        self.assertEqual(scope.memory.context, "Context")

    def test_import_tmx2_command(self) -> None:
        self.do_import_file_command_test(get_test_file("memory2.tmx"), 1)

    def test_imported_memory_status(self) -> None:
        unit = self.get_unit()
        unit.context = "Unit Context"
        unit.save()
        self.project.translation_review = True
        self.project.save()
        machine_translation = WeblateMemory({})
        with tempfile.NamedTemporaryFile(suffix=".json") as temp_file:
            temp_file.write(
                json.dumps(
                    [
                        {
                            "source_language": "en",
                            "target_language": "cs",
                            "source": "Hello, world!\n",
                            "target": "Ahoj!",
                            "origin": "Project",
                            "context": "Unit Context",
                            "category": 1,
                        }
                    ]
                ).encode("utf-8")
            )
            temp_file.flush()
            call_command("import_memory", temp_file.name)
        self.assertEqual(Memory.objects.count(), 1)
        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello, world!\n", origin="File"
        )
        # Imported memory is not pending, so its context match is not penalized
        self.assertEqual(suggestion["quality"], CONTEXT_MATCH_QUALITY)

        unit.context = "Different context"
        unit.save()
        unit.refresh_from_db()
        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello, world!\n", origin="File"
        )
        self.assertEqual(suggestion["quality"], 100)

    def test_machine_context(self) -> None:
        """Memory context is exposed so that the score can be understood."""
        unit = self.get_unit()
        unit.context = "Unit Context"
        unit.save()
        Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Hello",
            target="Ahoj",
            origin="test",
            context="Unit Context",
            legacy_from_file=True,
            legacy_shared=False,
            status=Memory.STATUS_ACTIVE,
        )
        machine_translation = WeblateMemory({})

        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello", origin="File"
        )
        self.assertEqual(suggestion["context"], "Unit Context")
        self.assertEqual(suggestion["quality"], CONTEXT_MATCH_QUALITY)

        # A differing context is still an exact source match, and the context
        # is still exposed, that is what tells the two apart in the UI.
        unit.context = "Different context"
        unit.save()
        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello", origin="File"
        )
        self.assertEqual(suggestion["context"], "Unit Context")
        self.assertEqual(suggestion["quality"], 100)

    def test_machine_context_hidden_for_shared_scope(self) -> None:
        """Context of an entry from another project does not cross over."""
        unit = self.get_unit()
        unit.context = "Different context"
        unit.save()
        source_project = Project.objects.create(
            name="Shared context source",
            slug="shared-context-source",
            contribute_shared_tm=True,
        )
        self.project.use_shared_tm = True
        self.project.save(update_fields=["use_shared_tm"])
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source=unit.source,
            target="Sdileny cil",
            origin="shared-context-source/component",
            context="internal.key.of.other.project",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=source_project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=source_project,
        )

        suggestions = list(WeblateMemory({}).search(unit, unit.source, None))

        self.assertEqual(suggestions[0]["origin"], f"Shared: {memory.origin}")
        self.assertEqual(suggestions[0]["context"], "")
        self.assertEqual(suggestions[0]["quality"], 100)

    def test_machine_context_match_hidden_for_shared_scope(self) -> None:
        """A context hidden from the user is not revealed as a context match."""
        unit = self.get_unit()
        unit.context = "internal.key"
        unit.save()
        source_project = Project.objects.create(
            name="Shared context match source",
            slug="shared-context-match-source",
            contribute_shared_tm=True,
        )
        self.project.use_shared_tm = True
        self.project.save(update_fields=["use_shared_tm"])
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source=unit.source,
            target="Sdileny cil",
            origin="shared-context-match-source/component",
            context="internal.key",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=source_project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=source_project,
        )

        suggestions = list(WeblateMemory({}).search(unit, unit.source, None))

        self.assertEqual(suggestions[0]["context"], "")
        self.assertEqual(suggestions[0]["quality"], 100)

        # The same entry in this project's own memory shows its context, so
        # the match is not hidden either.
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        suggestions = list(WeblateMemory({}).search(unit, unit.source, None))

        self.assertEqual(suggestions[0]["context"], "internal.key")
        self.assertEqual(suggestions[0]["quality"], CONTEXT_MATCH_QUALITY)

    def create_context_memory(
        self, target: str, context: str, status: int = Memory.STATUS_ACTIVE
    ) -> Memory:
        return Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Hello",
            target=target,
            origin="test",
            context=context,
            legacy_from_file=True,
            legacy_shared=False,
            status=status,
        )

    def get_context_unit(self, context: str):
        unit = self.get_unit()
        unit.context = context
        unit.save()
        unit.source = "Hello"
        return unit

    def get_qualities(self, unit, text: str = "Hello") -> dict[str, int]:
        return {
            result["text"]: result["quality"]
            for result in WeblateMemory({}).search(unit, text, None)
        }

    def test_machine_context_match_scores_above_source_match(self) -> None:
        """An exact source match scores 100% whatever its context."""
        unit = self.get_context_unit("Unit Context")
        self.create_context_memory("Ahoj kontext", "Unit Context")
        self.create_context_memory("Ahoj jinde", "Different context")
        self.create_context_memory("Ahoj bez", "")

        self.assertEqual(
            self.get_qualities(unit),
            {
                "Ahoj kontext": CONTEXT_MATCH_QUALITY,
                "Ahoj jinde": 100,
                "Ahoj bez": 100,
            },
        )

    def test_machine_context_match_without_context(self) -> None:
        """A string without context matches entries without context."""
        unit = self.get_context_unit("")
        self.create_context_memory("Ahoj bez", "")
        self.create_context_memory("Ahoj jinde", "Different context")

        self.assertEqual(
            self.get_qualities(unit),
            {"Ahoj bez": CONTEXT_MATCH_QUALITY, "Ahoj jinde": 100},
        )

    def test_machine_context_pending(self) -> None:
        """A pending entry keeps its penalties and is never raised above 100%."""
        unit = self.get_context_unit("Unit Context")
        self.create_context_memory(
            "Ahoj kontext", "Unit Context", Memory.STATUS_PENDING
        )
        self.create_context_memory(
            "Ahoj jinde", "Different context", Memory.STATUS_PENDING
        )

        pending = round(100 * PENDING_MEMORY_PENALTY_FACTOR)
        self.assertEqual(
            self.get_qualities(unit),
            {
                "Ahoj kontext": pending,
                "Ahoj jinde": round(pending * DIFFERENT_CONTEXT_PENALTY_FACTOR),
            },
        )

    def test_machine_context_fuzzy(self) -> None:
        """A partial match with a different context is still ranked lower."""
        unit = self.get_context_unit("Unit Context")
        self.create_context_memory("Ahoj kontext", "Unit Context")
        self.create_context_memory("Ahoj jinde", "Different context")

        similarity = WeblateMemory({}).comparer.similarity("Hello!", "Hello")
        self.assertLess(similarity, 100)
        self.assertEqual(
            self.get_qualities(unit, "Hello!"),
            {
                "Ahoj kontext": similarity,
                "Ahoj jinde": round(similarity * DIFFERENT_CONTEXT_PENALTY_FACTOR),
            },
        )

    def test_machine_batch_context_match(self) -> None:
        """Automatic translation prefers the context match among exact ones."""
        unit = self.get_context_unit("Unit Context")
        # Equal scores keep the last result, so the context match is created
        # between the others: only its score can make it win.
        self.create_context_memory("Ahoj jinde", "Different context")
        self.create_context_memory("Ahoj kontext", "Unit Context")
        self.create_context_memory("Ahoj bez", "")

        WeblateMemory({}).batch_translate([unit])

        self.assertEqual(unit.machinery["translation"], ["Ahoj kontext"])
        self.assertEqual(unit.machinery["quality"], [CONTEXT_MATCH_QUALITY])

    def test_machine_batch_source_match(self) -> None:
        """An exact source match in another context is a 100% match."""
        unit = self.get_context_unit("Unit Context")
        self.create_context_memory("Ahoj jinde", "Different context")

        WeblateMemory({}).batch_translate([unit])

        self.assertEqual(unit.machinery["translation"], ["Ahoj jinde"])
        self.assertEqual(unit.machinery["quality"], [100])

    def test_import_map(self) -> None:
        call_command(
            "import_memory", get_test_file("memory.tmx"), language_map="en_US:en"
        )
        self.assertEqual(Memory.objects.count(), 2)

    def test_dump_command(self) -> None:
        add_document()
        output = StringIO()
        call_command("dump_memory", stdout=output)
        data = json.loads(output.getvalue())
        validate(data, load_schema("weblate-memory.schema.json"))
        self.assertEqual(
            data,
            [
                {
                    "source_language": "en",
                    "target_language": "cs",
                    "source": "Hello",
                    "target": "Ahoj",
                    "origin": "test",
                    "category": CATEGORY_FILE,
                    "status": 1,
                    "context": "",
                }
            ],
        )

    def test_dump_command_expands_compacted_project_scopes(self) -> None:
        other_project = Project.objects.create(
            name="Other dump project", slug="other-dump-project"
        )
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Compacted dump source",
            target="Kompaktni exportovany cil",
            origin="test",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=other_project,
        )

        output = StringIO()
        call_command("dump_memory", stdout=output)
        data = json.loads(output.getvalue())
        entries = [entry for entry in data if entry["source"] == memory.source]

        self.assertEqual(len(entries), 2)
        self.assertEqual(
            {entry["category"] for entry in entries},
            {
                CATEGORY_PRIVATE_OFFSET + self.project.pk,
                CATEGORY_PRIVATE_OFFSET + other_project.pk,
            },
        )

    def test_import_invalid_command(self) -> None:
        # try uploading an unsupported format
        with self.assertRaises(CommandError):
            call_command("import_memory", get_test_file("strings.xml"))
        self.assertEqual(Memory.objects.count(), 0)

    def test_import_json_command(self) -> None:
        self.do_import_file_command_test(get_test_file("memory.json"), 1)

    def test_import_broken_json_command(self) -> None:
        with self.assertRaises(CommandError):
            call_command("import_memory", get_test_file("memory-broken.json"))
        self.assertEqual(Memory.objects.count(), 0)

    def test_import_empty_json_command(self) -> None:
        with self.assertRaises(CommandError):
            call_command("import_memory", get_test_file("memory-empty.json"))
        self.assertEqual(Memory.objects.count(), 0)

    def import_file_with_languages_test(
        self,
        filepath: str,
        source_language: str,
        target_language: str,
        expected_result: int,
    ) -> None:
        """Test memory file upload requiring source and target languages."""
        # check source and target languages are required
        with self.assertRaises(CommandError):
            call_command("import_memory", filepath)
        self.assertEqual(Memory.objects.count(), 0)

        with self.assertRaises(CommandError):
            call_command(
                "import_memory",
                filepath,
                source_language=source_language,
            )
        self.assertEqual(Memory.objects.count(), 0)

        with self.assertRaises(CommandError):
            call_command(
                "import_memory",
                filepath,
                target_language=target_language,
            )
        self.assertEqual(Memory.objects.count(), 0)

        #  check unknown languages raise Error
        with self.assertRaises(CommandError):
            call_command(
                "import_memory",
                filepath,
                source_language=source_language,
                target_language="zzz",
            )
        self.assertEqual(Memory.objects.count(), 0)

        # successful import
        self.do_import_file_command_test(
            filepath,
            expected_result,
            source_language="en",
            target_language="cs",
        )

    def test_import_xliff(self) -> None:
        """Test the import of an XLIFF file."""
        with self.assertRaises(CommandError):
            # no valid entries, only source strings
            call_command(
                "import_memory",
                get_test_file("cs.xliff"),
                source_language="en",
                target_language="cs",
            )

        self.assertEqual(Memory.objects.count(), 0)

        self.import_file_with_languages_test(
            get_test_file("ids-translated.xliff"), "en", "cs", 2
        )

    def test_import_po(self) -> None:
        """Test the import of an GNU PO file."""
        with tempfile.NamedTemporaryFile(suffix=".po") as temp_file:
            temp_file.write(
                rb"""
msgid ""
msgstr ""
"Project-Id-Version: Weblate Hello World 2012\n"
"Report-Msgid-Bugs-To: <noreply@example.net>\n"
"POT-Creation-Date: 2012-03-14 15:54+0100\n"
"PO-Revision-Date: 2013-08-25 15:23+0200\n"
"Last-Translator: testuser <>\n"
"Language-Team: Czech <http://example.com/projects/test/test/cs/>\n"
"Language: cs\n"
"MIME-Version: 1.0\n"
"Content-Type: text/plain; charset=UTF-8\n"
"Content-Transfer-Encoding: 8bit\n"
"Plural-Forms: nplurals=3; plural=(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2;\n"
"X-Generator: Weblate 1.7-dev\n"

#: main.c:11
#, c-format
msgctxt "Greeting"
msgid "Hello, world!\n"
msgstr "Nazdar svete!\n"
"""
            )
            temp_file.flush()
            self.import_file_with_languages_test(temp_file.name, "en", "cs", 1)
        memory = Memory.objects.get()
        self.assertEqual(memory.context, "Greeting")

    def test_import_unsupported_format(self) -> None:
        """Test the import of an unsupported file."""
        with self.assertRaises(CommandError):
            self.import_file_with_languages_test(get_test_file("cs.ts"), "en", "cs", 0)

    def test_import_project(self) -> None:
        self.import_memory_with_callbacks(self.project.id)
        self.assertEqual(Memory.objects.count(), 4)
        self.import_memory_with_callbacks(self.project.id)
        self.assertEqual(Memory.objects.count(), 4)

    def test_import_project_uses_bulk_updates(self) -> None:
        with patch("weblate.memory.tasks.schedule_memory_updates") as mocked_schedule:
            import_memory(self.project.id, self.component.id)

        mocked_schedule.assert_called_once()
        payloads = mocked_schedule.call_args.args[0]
        self.assertTrue(payloads)
        self.assertTrue(
            all(payload["project_id"] == self.project.id for payload in payloads)
        )

    def test_user_contribute_personal_tm(self) -> None:
        self.user.profile.contribute_personal_tm = False
        self.user.profile.save()

        unit = self.get_unit()
        self.translate_with_callbacks(unit, self.user, "Nazdar", STATE_TRANSLATED)
        self.assertEqual(Memory.objects.count(), 2)

        self.user.profile.contribute_personal_tm = True
        self.user.profile.save()
        # enabling personal translation memory doesn't add previously
        # translated units to memory
        self.assertEqual(Memory.objects.count(), 2)

    def test_component_contribute_project_tm(self) -> None:
        unit = self.get_unit()
        component = unit.translation.component
        component.contribute_project_tm = False
        with self.captureOnCommitCallbacks(execute=True):
            component.save()

        unit = self.get_unit()
        self.translate_with_callbacks(unit, self.user, "Nazdar", STATE_TRANSLATED)
        # hello, world! unit X 2 (user memory and shared memory)
        self.assertEqual(Memory.objects.count(), 2)

        component.contribute_project_tm = True
        with self.captureOnCommitCallbacks(execute=True):
            component.save()
        # hello, world! unit X 3 (user, project and shared memory)
        # + other units (try weblate string) in the components
        # 2 translations X 2 (project and shared memory) = total 7
        self.assertEqual(Memory.objects.count(), 7)

    def test_component_project_tm_import_scheduled_only_when_reenabled(self) -> None:
        with patch(
            "weblate.trans.models.component.import_memory.delay_on_commit"
        ) as mocked_import:
            component = self._create_component(
                "po", "po/*.po", name="memory", project=self.project
            )

        mocked_import.assert_not_called()

        component.contribute_project_tm = False
        with patch(
            "weblate.trans.models.component.import_memory.delay_on_commit"
        ) as mocked_import:
            component.save()

        mocked_import.assert_not_called()

        component.contribute_project_tm = True
        with patch(
            "weblate.trans.models.component.import_memory.delay_on_commit"
        ) as mocked_import:
            component.save()

        mocked_import.assert_called_once_with(self.project.id, component.pk)

    def test_component_rename_updates_automatic_memory_origin(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        origin = self.component.full_slug
        project_entry = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Renamed project component",
            target="Prejmenovana projektova komponenta",
            origin=origin,
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        shared_entry = Memory(
            source_language=source_language,
            target_language=target_language,
            source="Renamed component",
            target="Prejmenovana komponenta",
            origin=origin,
            legacy_shared=True,
            status=Memory.STATUS_ACTIVE,
        )
        shared_entry.scope_source_project_id = self.project.id
        shared_entry.save()
        legacy_shared_entry = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Legacy renamed component",
            target="Stara prejmenovana komponenta",
            origin=origin,
            legacy_shared=True,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=legacy_shared_entry).delete()

        self.component.slug = "renamed-memory"
        with patch(
            "weblate.trans.models.component.import_memory.delay_on_commit"
        ) as mocked_import:
            self.component.save()

        new_origin = "/".join(self.component.get_url_path())
        memory_ids = [project_entry.pk, shared_entry.pk]
        self.assertFalse(
            Memory.objects.filter(pk__in=memory_ids, origin=origin).exists()
        )
        project_entry.refresh_from_db()
        shared_entry.refresh_from_db()
        legacy_shared_entry.refresh_from_db()
        self.assertEqual(project_entry.origin, new_origin)
        self.assertEqual(project_entry.legacy_project_id, self.project.id)
        self.assertTrue(
            project_entry.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT, project=self.project
            ).exists()
        )
        self.assertEqual(shared_entry.origin, new_origin)
        self.assertTrue(
            shared_entry.scopes.filter(
                scope=MemoryScope.SCOPE_SHARED, source_project=self.project
            ).exists()
        )
        self.assertEqual(legacy_shared_entry.origin, origin)
        self.assertFalse(legacy_shared_entry.scopes.exists())
        mocked_import.assert_not_called()

    def test_component_rename_preserves_other_component_origin_on_reused_path(
        self,
    ) -> None:
        old_workspace = Workspace.objects.create(
            name="Old reused origin workspace",
            contribute_workspace_tm=True,
        )
        new_workspace = Workspace.objects.create(
            name="New reused origin workspace",
            contribute_workspace_tm=True,
        )
        self.project.workspace = new_workspace
        self.project.contribute_workspace_tm = True
        self.project.save(update_fields=["workspace", "contribute_workspace_tm"])
        self.component.project = self.project
        other_project = Project.objects.create(
            name="Other reused origin project",
            slug="other-reused-origin-project",
            workspace=old_workspace,
        )
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        other_component = self.create_link_existing(
            name="Other memory component",
            slug="other-memory-component",
            project=self.project,
        )
        other_project_component = self.create_link_existing(
            name="Other project memory component",
            slug="other-project-memory-component",
            project=other_project,
        )
        origin = self.component.full_slug
        new_origin = f"{self.project.slug}/renamed-owner"

        def make_entry(source: str, **extra) -> Memory:
            return Memory.objects.create(
                source_language=source_language,
                target_language=target_language,
                source=source,
                target=f"Translated: {source}",
                origin=origin,
                status=Memory.STATUS_ACTIVE,
                **extra,
            )

        own_project = make_entry("Own project")
        other_project_entry = make_entry("Other project")
        legacy_project = make_entry("Legacy project")
        own_shared = make_entry("Own shared")
        other_shared = make_entry("Other shared")
        own_workspace = make_entry("Own workspace")
        other_workspace = make_entry("Other workspace")
        own_user = make_entry("Own personal")
        other_user = make_entry("Other personal")
        unattributed_user = make_entry("Unattributed personal")
        mixed_entry = make_entry("Mixed owner", legacy_project=self.project)
        MemoryScope.objects.filter(memory=mixed_entry).delete()

        MemoryScope.objects.create(
            memory=own_project,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=other_project_entry,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=other_component,
        )
        MemoryScope.objects.create(
            memory=legacy_project,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=None,
        )
        MemoryScope.objects.create(
            memory=own_shared,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=other_shared,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
            source_component=other_component,
        )
        MemoryScope.objects.create(
            memory=own_workspace,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=old_workspace,
            source_project=self.project,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=other_workspace,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=old_workspace,
            source_project=self.project,
            source_component=other_component,
        )
        # Personal scopes are created with source_component only (no source_project).
        MemoryScope.objects.create(
            memory=own_user,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=other_user,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
            source_component=other_component,
        )
        MemoryScope.objects.create(
            memory=unattributed_user,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
            source_component=None,
        )
        # Mixed-owner memory combines self scopes with unrelated scopes.
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=old_workspace,
            source_project=self.project,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_PROJECT,
            project=other_project,
            source_component=other_project_component,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
            source_component=None,
        )

        self.component.rename_automatic_memory_origin(
            origin,
            new_origin,
            self.project.id,
            old_workspace.id,
        )

        for entry in (
            own_project,
            legacy_project,
            own_shared,
            own_workspace,
            own_user,
        ):
            entry.refresh_from_db()
            self.assertEqual(entry.origin, new_origin)

        for entry in (
            other_project_entry,
            other_shared,
            other_workspace,
            other_user,
            unattributed_user,
        ):
            entry.refresh_from_db()
            self.assertEqual(entry.origin, origin)

        self.assertEqual(own_workspace.scopes.get().workspace_id, new_workspace.id)
        self.assertEqual(other_workspace.scopes.get().workspace_id, old_workspace.id)

        mixed_entry.refresh_from_db()
        self.assertEqual(mixed_entry.origin, origin)
        self.assertIsNone(mixed_entry.legacy_project_id)
        self.assertCountEqual(
            mixed_entry.scopes.values_list(
                "scope",
                "project_id",
                "workspace_id",
                "source_project_id",
                "source_component_id",
                "user_id",
            ),
            [
                (
                    MemoryScope.SCOPE_PROJECT,
                    other_project.id,
                    None,
                    None,
                    other_project_component.id,
                    None,
                ),
                (
                    MemoryScope.SCOPE_USER,
                    None,
                    None,
                    None,
                    None,
                    self.user.id,
                ),
            ],
        )
        split_entry = Memory.objects.exclude(pk=mixed_entry.pk).get(
            source="Mixed owner",
            origin=new_origin,
        )
        self.assertCountEqual(
            split_entry.scopes.values_list(
                "scope",
                "project_id",
                "workspace_id",
                "source_project_id",
                "source_component_id",
                "user_id",
            ),
            [
                (
                    MemoryScope.SCOPE_PROJECT,
                    self.project.id,
                    None,
                    None,
                    self.component.id,
                    None,
                ),
                (
                    MemoryScope.SCOPE_WORKSPACE,
                    None,
                    new_workspace.id,
                    self.project.id,
                    self.component.id,
                    None,
                ),
            ],
        )

    def test_component_project_move_clears_legacy_project_owner(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        old_project = self.project
        new_project = Project.objects.create(
            name="Moved memory project", slug="moved-memory-project"
        )
        origin = self.component.full_slug
        new_origin = f"{new_project.slug}/{self.component.slug}"
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Moved project memory",
            target="Presunuta projektova pamet",
            origin=origin,
            legacy_project=old_project,
            status=Memory.STATUS_ACTIVE,
        )

        self.component.project = new_project
        self.component.rename_automatic_memory_origin(
            origin,
            new_origin,
            old_project.id,
            old_project.workspace_id,
        )

        memory.refresh_from_db()
        self.assertEqual(memory.origin, new_origin)
        self.assertIsNone(memory.legacy_project_id)
        self.assertFalse(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=old_project,
            ).exists()
        )
        self.assertTrue(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=new_project,
            ).exists()
        )

        old_project.delete()

        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())

    def test_component_project_move_updates_workspace_scope(self) -> None:
        old_workspace = Workspace.objects.create(
            name="Old moved workspace",
            contribute_workspace_tm=True,
        )
        new_workspace = Workspace.objects.create(
            name="New moved workspace",
            contribute_workspace_tm=True,
        )
        old_project = self.project
        old_project.workspace = old_workspace
        old_project.contribute_workspace_tm = True
        old_project.save(update_fields=["workspace", "contribute_workspace_tm"])
        new_project = Project.objects.create(
            name="Moved workspace project",
            slug="moved-workspace-project",
            workspace=new_workspace,
            contribute_workspace_tm=True,
        )
        origin = self.component.full_slug
        new_origin = f"{new_project.slug}/{self.component.slug}"
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Moved workspace memory",
            target="Presunuta pracovni pamet",
            origin=origin,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=old_project,
            source_project=old_project,
            source_component=self.component,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=old_workspace,
            source_project=old_project,
            source_component=self.component,
        )

        self.component.project = new_project
        self.component.rename_automatic_memory_origin(
            origin,
            new_origin,
            old_project.id,
            old_workspace.id,
        )

        memory.refresh_from_db()
        self.assertEqual(memory.origin, new_origin)
        project_scope = memory.scopes.get(scope=MemoryScope.SCOPE_PROJECT)
        self.assertEqual(project_scope.project_id, new_project.id)
        self.assertEqual(project_scope.source_project_id, new_project.id)
        workspace_scope = memory.scopes.get(scope=MemoryScope.SCOPE_WORKSPACE)
        self.assertEqual(workspace_scope.workspace_id, new_workspace.id)
        self.assertEqual(workspace_scope.source_project_id, new_project.id)

    def test_component_delete_removes_orphaned_scoped_automatic_memory(self) -> None:
        workspace = Workspace.objects.create(name="Orphaned memory workspace")
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        origin = self.component.full_slug
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "origin": origin,
            "status": Memory.STATUS_ACTIVE,
        }
        shared_entry = Memory.objects.create(
            source="Orphaned shared source",
            target="Osiřelý sdílený cíl",
            **values,
        )
        workspace_entry = Memory.objects.create(
            source="Orphaned workspace source",
            target="Osiřelý pracovní cíl",
            **values,
        )
        mixed_entry = Memory.objects.create(
            source="Orphaned mixed source",
            target="Osiřelý smíšený cíl",
            legacy_user=self.user,
            **values,
        )
        MemoryScope.objects.create(
            memory=shared_entry,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=workspace_entry,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )

        self.component.delete_automatic_memory_scopes(
            origin,
            self.project.id,
            workspace.id,
        )

        self.assertFalse(Memory.objects.filter(pk=shared_entry.pk).exists())
        self.assertFalse(Memory.objects.filter(pk=workspace_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=mixed_entry.pk).exists())
        self.assertFalse(
            mixed_entry.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists()
        )
        self.assertTrue(
            mixed_entry.scopes.filter(
                scope=MemoryScope.SCOPE_USER,
                user=self.user,
            ).exists()
        )

    def test_project_delete_queues_orphaned_memory_cleanup(self) -> None:
        with patch(
            "weblate.memory.tasks.cleanup_orphaned_memory.delay_on_commit"
        ) as mocked_cleanup:
            self.project.delete()

        mocked_cleanup.assert_called_once_with()

    @override_settings(
        DATABASE_ROUTERS=["weblate.memory.tests.MemoryReplicaWriteRouter"]
    )
    def test_backfill_memory_scopes_uses_default_database_alias(self) -> None:
        memory = Memory.objects.using("default").create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Backfill routed source",
            target="Doplneny smerovany cil",
            origin=self.component.full_slug,
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.using("default").filter(memory=memory).delete()
        MemoryScopeMigrationState.objects.using("default").all().delete()

        with (
            patch("weblate.memory.tasks.schedule_memory_scope_compaction"),
            patch.object(
                MemoryScope.objects,
                "db_manager",
                wraps=MemoryScope.objects.db_manager,
            ) as db_manager,
        ):
            backfill_memory_scopes()

        db_manager.assert_any_call("default")
        self.assertNotIn(call("memory_db"), db_manager.call_args_list)
        self.assertTrue(
            MemoryScope.objects.using("default")
            .filter(
                memory=memory,
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            )
            .exists()
        )

    def test_resume_memory_scope_backfill_reschedules_stale_state(self) -> None:
        state = MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            last_memory_id=1,
            updated=timezone.now()
            - timedelta(seconds=MEMORY_SCOPE_BACKFILL_STALE_SECONDS + 1),
        )

        with patch("weblate.memory.tasks.backfill_memory_scopes.delay") as mocked_delay:
            resume_memory_scope_backfill()

        mocked_delay.assert_called_once_with()
        state.refresh_from_db()
        self.assertFalse(state.completed)

    def test_resume_memory_scope_backfill_keeps_recent_state(self) -> None:
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE, updated=timezone.now()
        )

        with patch("weblate.memory.tasks.backfill_memory_scopes.delay") as mocked_delay:
            resume_memory_scope_backfill()

        mocked_delay.assert_not_called()

    def test_resume_memory_scope_backfill_without_state_detects_unscoped_rows(
        self,
    ) -> None:
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Resumed unscoped source",
            target="Obnoveny cil",
            origin=self.component.full_slug,
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=memory).delete()

        with patch("weblate.memory.tasks.backfill_memory_scopes.delay") as mocked_delay:
            resume_memory_scope_backfill()

        mocked_delay.assert_called_once_with()

    def test_resume_memory_scope_backfill_without_state_marks_scoped_rows_completed(
        self,
    ) -> None:
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Already scoped source",
            target="Jiz rozsahovy cil",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(memory=memory, scope=MemoryScope.SCOPE_GLOBAL_FILE)

        with (
            patch("weblate.memory.tasks.backfill_memory_scopes.delay") as backfill,
            patch(
                "weblate.memory.tasks.has_duplicate_memory_groups",
                return_value=False,
            ) as has_duplicates,
        ):
            resume_memory_scope_backfill()

        backfill.assert_not_called()
        has_duplicates.assert_called_once_with()
        backfill_state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_BACKFILL_STATE
        )
        self.assertTrue(backfill_state.completed)
        compaction_state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertTrue(compaction_state.completed)

        with (
            patch.object(MemoryQuerySet, "get_has_scope_exists") as has_scope,
            patch("weblate.memory.tasks.has_duplicate_memory_groups") as has_duplicates,
        ):
            resume_memory_scope_backfill()

        has_scope.assert_not_called()
        has_duplicates.assert_not_called()

    def test_resume_memory_scope_backfill_reschedules_completed_compaction(
        self,
    ) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Resumed duplicate source",
            "target": "Obnoveny duplicitni cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        Memory.objects.create(**values)
        Memory.objects.create(**values)
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            completed=True,
        )

        with (
            patch("weblate.memory.tasks.backfill_memory_scopes.delay") as backfill,
            patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact,
        ):
            resume_memory_scope_backfill()

        backfill.assert_not_called()
        compact.assert_called_once_with()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertFalse(state.completed)

    def test_resume_memory_scope_backfill_keeps_completed_without_duplicates(
        self,
    ) -> None:
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            completed=True,
        )

        with (
            patch("weblate.memory.tasks.backfill_memory_scopes.delay") as backfill,
            patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact,
        ):
            resume_memory_scope_backfill()

        backfill.assert_not_called()
        compact.assert_not_called()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertTrue(state.completed)

    def test_resume_memory_scope_backfill_skips_completed_compaction(
        self,
    ) -> None:
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            completed=True,
        )
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_COMPACTION_STATE,
            completed=True,
        )

        with (
            patch("weblate.memory.tasks.has_duplicate_memory_groups") as has_duplicates,
            patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact,
        ):
            resume_memory_scope_backfill()

        has_duplicates.assert_not_called()
        compact.assert_not_called()

    def test_resume_memory_scope_backfill_skips_recent_compaction(
        self,
    ) -> None:
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            completed=True,
        )
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_COMPACTION_STATE,
            completed=False,
            updated=timezone.now(),
        )

        with (
            patch("weblate.memory.tasks.has_duplicate_memory_groups") as has_duplicates,
            patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact,
        ):
            resume_memory_scope_backfill()

        has_duplicates.assert_not_called()
        compact.assert_not_called()

    def test_resume_memory_scope_backfill_recovers_stale_compaction(
        self,
    ) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Stale compaction source",
            "target": "Zastarala kompaktace cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        Memory.objects.create(**values)
        Memory.objects.create(**values)
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            completed=True,
        )
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_COMPACTION_STATE,
            completed=False,
            updated=timezone.now()
            - timedelta(seconds=MEMORY_SCOPE_COMPACTION_STALE_SECONDS + 1),
        )

        with patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact:
            resume_memory_scope_backfill()

        compact.assert_called_once_with()

    def test_project_delete_removes_legacy_shared_scoped_memory(self) -> None:
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Deleted legacy shared source",
            target="Smazany stary sdileny cil",
            origin=self.component.full_slug,
            legacy_shared=True,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=memory).delete()
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )

        self.project.delete()

        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())

    def test_cleanup_orphaned_memory_removes_deleted_project_rows(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        project_entry = Memory.objects.create(
            source="Deleted project source",
            target="Smazany projektovy cil",
            **values,
        )
        mixed_entry = Memory.objects.create(
            source="Deleted mixed source",
            target="Smazany smiseny cil",
            **values,
        )
        project_file_entry = Memory.objects.create(
            source="Deleted project file source",
            target="Smazany projektovy souborovy cil",
            origin="uploaded-memory.tmx",
            source_language=source_language,
            target_language=target_language,
            status=Memory.STATUS_ACTIVE,
        )
        legacy_entry = Memory.objects.create(
            source="Deleted legacy source",
            target="Smazany stary cil",
            legacy_user=self.user,
            **values,
        )
        unrelated_scoped = Memory.objects.create(
            source="Other scoped source",
            target="Jiny rozsahovy cil",
            origin="other-project/component",
            source_language=source_language,
            target_language=target_language,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=project_entry,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
        )
        MemoryScope.objects.create(
            memory=project_file_entry,
            scope=MemoryScope.SCOPE_PROJECT_FILE,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=unrelated_scoped,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
        )

        self.project.delete()
        cleanup_orphaned_memory()

        self.assertFalse(Memory.objects.filter(pk=project_entry.pk).exists())
        self.assertFalse(Memory.objects.filter(pk=project_file_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=mixed_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=legacy_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=unrelated_scoped.pk).exists())
        self.assertFalse(
            mixed_entry.scopes.filter(scope=MemoryScope.SCOPE_PROJECT).exists()
        )
        self.assertTrue(
            mixed_entry.scopes.filter(
                scope=MemoryScope.SCOPE_USER,
                user=self.user,
            ).exists()
        )

    def test_workspace_delete_scope_removes_compacted_workspace_memory(self) -> None:
        workspace = Workspace.objects.create(name="Memory cleanup workspace")
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        workspace_entry = Memory.objects.create(
            source="Workspace cleanup source",
            target="Pracovni uklizeny cil",
            **values,
        )
        mixed_entry = Memory.objects.create(
            source="Mixed workspace cleanup source",
            target="Smiseny pracovni uklizeny cil",
            **values,
        )
        MemoryScope.objects.create(
            memory=workspace_entry,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=mixed_entry,
            scope=MemoryScope.SCOPE_USER,
            user=self.user,
        )

        workspace.delete_workspace_memory_scope()

        self.assertFalse(Memory.objects.filter(pk=workspace_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=mixed_entry.pk).exists())
        self.assertFalse(
            mixed_entry.scopes.filter(scope=MemoryScope.SCOPE_WORKSPACE).exists()
        )
        self.assertTrue(
            mixed_entry.scopes.filter(scope=MemoryScope.SCOPE_USER).exists()
        )

    def test_unscoped_legacy_shared_entry_does_not_block_resharing(self) -> None:
        self.project.contribute_shared_tm = False
        self.project.save(update_fields=["contribute_shared_tm"])
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Legacy shared source"
        origin = self.component.full_slug
        legacy = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source=source,
            target="Starý sdílený cíl",
            origin=origin,
            legacy_shared=True,
            status=Memory.STATUS_ACTIVE,
        )
        self.assertTrue(legacy.scopes.filter(scope=MemoryScope.SCOPE_SHARED).exists())
        MemoryScope.objects.filter(memory=legacy).delete()

        self.project.contribute_shared_tm = True
        self.project.save(update_fields=["contribute_shared_tm"])
        update_memory(
            source_language_id=source_language.id,
            target_language_id=target_language.id,
            source=source,
            context="",
            target="Starý sdílený cíl",
            origin=origin,
            add_shared=True,
            add_workspace=False,
            add_project=False,
            add_user=False,
            user_id=None,
            workspace_id=None,
            project_id=self.project.id,
            unit_state=STATE_TRANSLATED,
        )

        self.assertTrue(
            MemoryScope.objects.filter(
                memory__source=source,
                scope=MemoryScope.SCOPE_SHARED,
            ).exists()
        )

    def test_scope_source_project_uses_project_rename_history(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        old_slug = "old-project-slug"
        Change.objects.create(
            user=get_test_actor(self),
            project=self.project,
            action=ActionEvents.RENAME_PROJECT,
            old=old_slug,
        )
        Change.objects.generate_project_rename_lookup()
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Renamed legacy shared source",
            target="Prejmenovany stary sdileny cil",
            origin=f"{old_slug}/component",
            legacy_shared=True,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=memory).delete()

        set_scope_source_project_ids([memory])
        MemoryScope.objects.create_for_memory(memory)

        self.assertTrue(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_SHARED,
                source_project=self.project,
            ).exists()
        )
        self.assertTrue(
            Memory.objects.filter_type(
                project=self.project,
                use_shared=True,
            )
            .filter(pk=memory.pk)
            .exists()
        )

    def test_update_entry_reuses_compacted_import_scope(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Compacted imported source"
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": source,
            "target": "Kompaktni importovany cil",
            "origin": "compacted-import.tmx",
            "context": "",
            "status": Memory.STATUS_ACTIVE,
        }
        memory = Memory.objects.create(**values)
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT_FILE,
            project=self.project,
        )

        Memory.objects.update_entry(
            user=None,
            project=self.project,
            from_file=True,
            shared=False,
            **values,
        )

        self.assertEqual(Memory.objects.filter(source=source).count(), 1)

        MemoryScope.objects.filter(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT_FILE,
            project=self.project,
        ).delete()
        MemoryScope.objects.create(memory=memory, scope=MemoryScope.SCOPE_GLOBAL_FILE)

        Memory.objects.update_entry(
            user=None,
            project=self.project,
            from_file=True,
            shared=False,
            **values,
        )

        memory.refresh_from_db()
        self.assertEqual(Memory.objects.filter(source=source).count(), 1)
        self.assertTrue(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=self.project,
            ).exists()
        )
        self.assertIsNone(memory.legacy_project_id)
        self.assertFalse(memory.legacy_from_file)

    def test_update_entry_ignores_unbackfilled_legacy_scope(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        target_project = Project.objects.create(
            name="Memory import target", slug="memory-import-target"
        )
        source = "Unbackfilled imported source"
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": source,
            "target": "Nezpetne doplneny importovany cil",
            "origin": "legacy-import.tmx",
            "context": "",
            "status": Memory.STATUS_ACTIVE,
        }
        memory = Memory.objects.create(
            legacy_project=self.project,
            legacy_from_file=True,
            **values,
        )
        MemoryScope.objects.filter(memory=memory).delete()

        Memory.objects.update_entry(
            user=None,
            project=target_project,
            from_file=True,
            shared=False,
            **values,
        )

        memory.refresh_from_db()
        self.assertEqual(Memory.objects.filter(source=source).count(), 2)
        self.assertFalse(memory.scopes.exists())
        scoped_memory = Memory.objects.exclude(pk=memory.pk).get(source=source)
        self.assertTrue(
            scoped_memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=target_project,
            ).exists()
        )
        self.assertIsNone(scoped_memory.legacy_project_id)
        self.assertFalse(scoped_memory.legacy_from_file)

    def test_update_entry_normalizes_reused_legacy_owned_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        legacy_project = Project.objects.create(
            name="Legacy import owner", slug="legacy-import-owner"
        )
        target_project = Project.objects.create(
            name="Memory import target", slug="memory-import-target"
        )
        source = "Reused legacy imported source"
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": source,
            "target": "Znovu pouzity importovany cil",
            "origin": "reused-legacy-import.tmx",
            "context": "",
            "status": Memory.STATUS_ACTIVE,
        }
        memory = Memory.objects.create(
            legacy_project=legacy_project,
            legacy_from_file=True,
            **values,
        )

        Memory.objects.update_entry(
            user=None,
            project=target_project,
            from_file=True,
            shared=False,
            **values,
        )

        memory.refresh_from_db()
        self.assertIsNone(memory.legacy_project_id)
        self.assertIsNone(memory.legacy_user_id)
        self.assertFalse(memory.legacy_shared)
        self.assertFalse(memory.legacy_from_file)
        self.assertEqual(Memory.objects.filter(source=source).count(), 1)
        self.assertTrue(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=legacy_project,
            ).exists()
        )
        self.assertTrue(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=target_project,
            ).exists()
        )

        legacy_project.delete()

        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertTrue(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=target_project,
            ).exists()
        )

    @override_settings(
        DATABASE_ROUTERS=["weblate.memory.tests.MemoryReadReplicaRouter"]
    )
    def test_update_entry_uses_write_database_alias(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        target_project = Project.objects.create(
            name="Memory import target", slug="memory-import-target"
        )
        source = "Routed reused memory source"
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": source,
            "target": "Smerovany znovu pouzity cil",
            "origin": "routed-reused-memory.tmx",
            "context": "",
            "status": Memory.STATUS_ACTIVE,
        }
        memory = Memory.objects.create(legacy_project=self.project, **values)

        Memory.objects.update_entry(
            user=None,
            project=target_project,
            from_file=True,
            shared=False,
            **values,
        )

        memory.refresh_from_db(using="default")
        self.assertEqual(
            Memory.objects.using("default").filter(source=source).count(), 1
        )
        self.assertIsNone(memory.legacy_project_id)
        self.assertTrue(
            MemoryScope.objects.using("default")
            .filter(
                memory=memory,
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=target_project,
            )
            .exists()
        )

    @override_settings(
        DATABASE_ROUTERS=["weblate.memory.tests.MemoryReadReplicaRouter"]
    )
    def test_normalize_legacy_owner_uses_write_database_alias(self) -> None:
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Routed legacy memory source",
            target="Smerovany stary cil",
            origin="routed-legacy-memory.tmx",
            legacy_project=self.project,
            legacy_from_file=True,
            status=Memory.STATUS_ACTIVE,
        )
        memory._state.db = "memory_db"  # ruff: ignore[private-member-access]

        memory.normalize_legacy_owner()

        memory.refresh_from_db(using="default")
        self.assertIsNone(memory.legacy_project_id)
        self.assertFalse(memory.legacy_from_file)

    def test_autoclean_preserves_imported_scope_on_compacted_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Autoclean compacted source"
        origin = self.component.full_slug
        self.project.autoclean_tm = True
        self.project.save(update_fields=["autoclean_tm"])
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source=source,
            target="Stary automaticky cil",
            origin=origin,
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_GLOBAL_FILE,
        )

        update_memory(
            source_language_id=source_language.id,
            target_language_id=target_language.id,
            source=source,
            context="",
            target="Novy automaticky cil",
            origin=origin,
            add_shared=False,
            add_workspace=False,
            add_project=True,
            add_user=False,
            user_id=None,
            workspace_id=None,
            project_id=self.project.id,
            unit_state=STATE_TRANSLATED,
        )

        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertTrue(
            memory.scopes.filter(scope=MemoryScope.SCOPE_GLOBAL_FILE).exists()
        )
        self.assertFalse(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ).exists()
        )
        self.assertTrue(
            Memory.objects.filter(
                source=source,
                target="Novy automaticky cil",
                scopes__scope=MemoryScope.SCOPE_PROJECT,
                scopes__project=self.project,
            ).exists()
        )

    def test_autoclean_preserves_unbackfilled_legacy_file_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Autoclean legacy file source"
        origin = self.component.full_slug
        self.project.autoclean_tm = True
        self.project.save(update_fields=["autoclean_tm"])
        legacy_file = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source=source,
            target="Stary souborovy cil",
            origin=origin,
            legacy_from_file=True,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=legacy_file).delete()

        update_memory(
            source_language_id=source_language.id,
            target_language_id=target_language.id,
            source=source,
            context="",
            target="Novy automaticky cil",
            origin=origin,
            add_shared=False,
            add_workspace=False,
            add_project=True,
            add_user=False,
            user_id=None,
            workspace_id=None,
            project_id=self.project.id,
            unit_state=STATE_TRANSLATED,
        )

        self.assertTrue(Memory.objects.filter(pk=legacy_file.pk).exists())
        legacy_file.refresh_from_db()
        self.assertTrue(legacy_file.legacy_from_file)
        self.assertFalse(legacy_file.scopes.exists())
        self.assertTrue(
            Memory.objects.filter(
                source=source,
                target="Novy automaticky cil",
                scopes__scope=MemoryScope.SCOPE_PROJECT,
                scopes__project=self.project,
            ).exists()
        )

    def test_autoclean_removes_unbackfilled_legacy_automatic_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Autoclean legacy automatic source"
        origin = self.component.full_slug
        self.project.autoclean_tm = True
        self.project.save(update_fields=["autoclean_tm"])
        legacy_automatic = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source=source,
            target="Stary automaticky cil",
            origin=origin,
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.filter(memory=legacy_automatic).delete()

        update_memory(
            source_language_id=source_language.id,
            target_language_id=target_language.id,
            source=source,
            context="",
            target="Novy automaticky cil",
            origin=origin,
            add_shared=False,
            add_workspace=False,
            add_project=True,
            add_user=False,
            user_id=None,
            workspace_id=None,
            project_id=self.project.id,
            unit_state=STATE_TRANSLATED,
        )

        self.assertFalse(Memory.objects.filter(pk=legacy_automatic.pk).exists())
        self.assertTrue(
            Memory.objects.filter(
                source=source,
                target="Novy automaticky cil",
                scopes__scope=MemoryScope.SCOPE_PROJECT,
                scopes__project=self.project,
            ).exists()
        )

    def test_status_update_splits_file_scopes_from_automatic_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Mixed file automatic source"
        target = "Smiseny souborovy automaticky cil"
        origin = self.component.full_slug
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source=source,
            target=target,
            origin=origin,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_GLOBAL_FILE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        update_memory(
            source_language_id=source_language.id,
            target_language_id=target_language.id,
            source=source,
            context="",
            target=target,
            origin=origin,
            add_shared=False,
            add_workspace=False,
            add_project=True,
            add_user=False,
            user_id=None,
            workspace_id=None,
            project_id=self.project.id,
            unit_state=STATE_TRANSLATED,
        )

        memory.refresh_from_db()
        self.assertEqual(memory.status, Memory.STATUS_ACTIVE)
        self.assertTrue(
            memory.scopes.filter(scope=MemoryScope.SCOPE_GLOBAL_FILE).exists()
        )
        self.assertFalse(memory.scopes.filter(scope=MemoryScope.SCOPE_PROJECT).exists())
        automatic_memory = Memory.objects.exclude(pk=memory.pk).get(source=source)
        self.assertEqual(automatic_memory.status, Memory.STATUS_PENDING)
        self.assertTrue(
            automatic_memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ).exists()
        )
        self.assertFalse(
            automatic_memory.scopes.filter(scope=MemoryScope.SCOPE_GLOBAL_FILE).exists()
        )

    def test_bulk_status_update_splits_file_scopes_from_automatic_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Bulk mixed file automatic source"
        target = "Davkovy smiseny cil"
        origin = self.component.full_slug
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source=source,
            target=target,
            origin=origin,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_GLOBAL_FILE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        update_memory_bulk(
            [
                {
                    "source_language_id": source_language.id,
                    "target_language_id": target_language.id,
                    "source": source,
                    "context": "",
                    "target": target,
                    "origin": origin,
                    "add_shared": False,
                    "add_workspace": False,
                    "add_project": True,
                    "add_user": False,
                    "user_id": None,
                    "workspace_id": None,
                    "project_id": self.project.id,
                    "unit_state": STATE_TRANSLATED,
                }
            ]
        )

        memory.refresh_from_db()
        self.assertEqual(memory.status, Memory.STATUS_ACTIVE)
        self.assertTrue(
            memory.scopes.filter(scope=MemoryScope.SCOPE_GLOBAL_FILE).exists()
        )
        self.assertFalse(memory.scopes.filter(scope=MemoryScope.SCOPE_PROJECT).exists())
        automatic_memory = Memory.objects.exclude(pk=memory.pk).get(source=source)
        self.assertEqual(automatic_memory.status, Memory.STATUS_PENDING)
        self.assertTrue(
            automatic_memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ).exists()
        )

    def test_bulk_uses_last_duplicate_status(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Bulk duplicate status source"
        self.project.translation_review = True
        self.project.save(update_fields=["translation_review"])
        payload = {
            "source_language_id": source_language.id,
            "target_language_id": target_language.id,
            "source": source,
            "context": "",
            "target": "Davkovy duplicitni cil",
            "origin": self.component.full_slug,
            "add_shared": False,
            "add_workspace": False,
            "add_project": True,
            "add_user": False,
            "user_id": None,
            "workspace_id": None,
            "project_id": self.project.id,
            "unit_state": STATE_TRANSLATED,
        }

        update_memory_bulk([payload, {**payload, "unit_state": STATE_APPROVED}])

        memory = Memory.objects.get(source=source)
        self.assertEqual(memory.status, Memory.STATUS_ACTIVE)
        self.assertEqual(
            memory.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ).count(),
            1,
        )

        for states, expected in (
            ((STATE_APPROVED, STATE_TRANSLATED), Memory.STATUS_PENDING),
            ((STATE_TRANSLATED, STATE_APPROVED), Memory.STATUS_ACTIVE),
        ):
            with self.subTest(states=states):
                update_memory_bulk(
                    [{**payload, "unit_state": state} for state in states]
                )
                memory.refresh_from_db()
                self.assertEqual(memory.status, expected)
                self.assertEqual(memory.scopes.count(), 1)

    def test_bulk_current_payload_skips_legacy_component_prefetch(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        source = "Bulk current component payload source"
        payload = {
            "source_language_id": source_language.id,
            "target_language_id": target_language.id,
            "source": source,
            "context": "",
            "target": "Davkovy aktualni cil",
            "origin": self.component.full_slug,
            "add_shared": False,
            "add_workspace": False,
            "add_project": True,
            "add_user": False,
            "user_id": None,
            "workspace_id": None,
            "project_id": self.project.id,
            "component_id": self.component.id,
            "unit_state": STATE_TRANSLATED,
        }

        with patch(
            "weblate.trans.models.component.ComponentQuerySet.prefetch"
        ) as mocked_prefetch:
            update_memory_bulk([payload])

        mocked_prefetch.assert_not_called()
        self.assertTrue(Memory.objects.filter(source=source).exists())

    def test_compact_backfills_scopes_before_merging_duplicates(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Compacted source",
            "target": "Kompaktni cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        project_entry = Memory.objects.create(legacy_project=self.project, **values)
        shared_entry = Memory.objects.create(legacy_shared=True, **values)
        MemoryScope.objects.filter(memory__in=(project_entry, shared_entry)).delete()

        compact_memory_scopes()

        memory = Memory.objects.get(source="Compacted source")
        self.assertEqual(
            set(memory.scopes.values_list("scope", flat=True)),
            {MemoryScope.SCOPE_PROJECT, MemoryScope.SCOPE_SHARED},
        )
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertTrue(state.completed)

    def test_compact_memory_scopes_marks_completion_without_duplicates(self) -> None:
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_BACKFILL_STATE,
            completed=True,
        )

        with patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact:
            compact_memory_scopes()

        compact.assert_not_called()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertTrue(state.completed)

    @override_settings(
        DATABASE_ROUTERS=["weblate.memory.tests.MemoryReplicaWriteRouter"]
    )
    def test_compact_memory_scopes_uses_default_database_alias(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Compacted routed source",
            "target": "Kompaktni smerovany cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        Memory.objects.using("default").create(legacy_project=self.project, **values)
        Memory.objects.using("default").create(legacy_shared=True, **values)

        with patch.object(
            MemoryScope.objects,
            "db_manager",
            wraps=MemoryScope.objects.db_manager,
        ) as db_manager:
            compact_memory_scopes()

        db_manager.assert_any_call("default")
        self.assertNotIn(call("memory_db"), db_manager.call_args_list)
        self.assertEqual(
            Memory.objects.using("default")
            .filter(source="Compacted routed source")
            .count(),
            1,
        )

    def test_compact_memory_scopes_advances_cursor_and_queues_next_batch(
        self,
    ) -> None:
        MemoryScopeMigrationState.objects.all().delete()
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        first_values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Cursor compacted source 1",
            "target": "Kompaktni kurzorovy cil 1",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        second_values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Cursor compacted source 2",
            "target": "Kompaktni kurzorovy cil 2",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        first = Memory.objects.create(legacy_project=self.project, **first_values)
        Memory.objects.create(legacy_shared=True, **first_values)
        Memory.objects.create(legacy_project=self.project, **second_values)
        Memory.objects.create(legacy_shared=True, **second_values)

        with (
            patch("weblate.memory.tasks.MEMORY_SCOPE_COMPACTION_BATCH_SIZE", 1),
            patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact,
        ):
            compact_memory_scopes(batch_size=1)

        compact.assert_called_once_with()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertFalse(state.completed)
        self.assertEqual(state.last_memory_id, first.id)
        self.assertEqual(Memory.objects.filter(source=first.source).count(), 1)
        self.assertEqual(
            Memory.objects.filter(source=second_values["source"]).count(), 2
        )

    def test_compact_memory_scopes_keeps_different_exact_identities(self) -> None:
        MemoryScopeMigrationState.objects.all().delete()
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Candidate-only compacted source",
            "target": "Pouze kandidatni kompaktni cil",
            "origin": self.component.full_slug,
        }
        context_entry = Memory.objects.create(
            legacy_project=self.project,
            context="button",
            status=Memory.STATUS_ACTIVE,
            **values,
        )
        status_entry = Memory.objects.create(
            legacy_user=self.user,
            context="button",
            status=Memory.STATUS_PENDING,
            **values,
        )
        other_context_entry = Memory.objects.create(
            legacy_shared=True,
            context="menu",
            status=Memory.STATUS_ACTIVE,
            **values,
        )

        compact_memory_scopes()

        self.assertTrue(Memory.objects.filter(pk=context_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=status_entry.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=other_context_entry.pk).exists())
        self.assertEqual(
            Memory.objects.filter(source="Candidate-only compacted source").count(),
            3,
        )
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertTrue(state.completed)

    def test_duplicate_candidate_cursor_skips_processed_bucket(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        origin = "duplicate-candidate-cursor"
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "target": "Kandidatni kurzorovy cil",
            "origin": origin,
            "status": Memory.STATUS_ACTIVE,
        }
        processed = Memory.objects.create(
            source="Processed candidate source",
            context="context 1",
            legacy_project=self.project,
            **values,
        )
        later = Memory.objects.create(
            source="Later duplicate source",
            context="same context",
            legacy_project=self.project,
            **values,
        )
        Memory.objects.create(
            source="Processed candidate source",
            context="context 2",
            legacy_shared=True,
            **values,
        )
        Memory.objects.create(
            source="Later duplicate source",
            context="same context",
            legacy_shared=True,
            **values,
        )
        Memory.objects.create(
            source="Processed candidate source",
            context="context 3",
            legacy_user=self.user,
            **values,
        )

        groups = get_duplicate_memory_candidate_groups(
            Memory.objects.using("default").filter(origin=origin),
            last_memory_id=processed.id,
            batch_size=10,
        )

        self.assertEqual([group["first_id"] for group in groups], [later.id])

    def test_duplicate_candidate_groups_skip_unique_memory(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        origin = "duplicate-candidate-unique"
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "target": "Kandidatni unikatni cil",
            "origin": origin,
            "status": Memory.STATUS_ACTIVE,
            "legacy_project": self.project,
        }
        Memory.objects.create(source="Unique candidate source", **values)
        duplicate = Memory.objects.create(source="Duplicate candidate source", **values)
        Memory.objects.create(source="Duplicate candidate source", **values)

        groups = get_duplicate_memory_candidate_groups(
            Memory.objects.using("default").filter(origin=origin),
            last_memory_id=0,
            batch_size=10,
        )

        self.assertEqual([group["first_id"] for group in groups], [duplicate.id])

    def test_compact_memory_scopes_resets_cursor_when_duplicates_remain(
        self,
    ) -> None:
        MemoryScopeMigrationState.objects.all().delete()
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Reset compacted source",
            "target": "Resetovany kompaktni cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        first = Memory.objects.create(legacy_project=self.project, **values)
        Memory.objects.create(legacy_shared=True, **values)
        MemoryScopeMigrationState.objects.create(
            name=MEMORY_SCOPE_COMPACTION_STATE,
            last_memory_id=first.id + 100,
        )

        with patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact:
            compact_memory_scopes()

        compact.assert_called_once_with()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertFalse(state.completed)
        self.assertEqual(state.last_memory_id, 0)

    def test_compact_memory_scopes_ignores_legacy_batch_size_kwarg(self) -> None:
        MemoryScopeMigrationState.objects.all().delete()
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        first_values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Legacy batch compacted source 1",
            "target": "Kompaktni cil davky 1",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        second_values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Legacy batch compacted source 2",
            "target": "Kompaktni cil davky 2",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        Memory.objects.create(legacy_project=self.project, **first_values)
        Memory.objects.create(legacy_shared=True, **first_values)
        Memory.objects.create(legacy_project=self.project, **second_values)
        Memory.objects.create(legacy_shared=True, **second_values)

        with patch("weblate.memory.tasks.compact_memory_scopes.delay") as compact:
            compact_memory_scopes(batch_size=1)

        compact.assert_not_called()
        state = MemoryScopeMigrationState.objects.get(
            name=MEMORY_SCOPE_COMPACTION_STATE
        )
        self.assertTrue(state.completed)
        self.assertEqual(
            Memory.objects.filter(source=first_values["source"]).count(), 1
        )
        self.assertEqual(
            Memory.objects.filter(source=second_values["source"]).count(), 1
        )

    def test_compact_preserves_shared_source_projects(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        other_project = Project.objects.create(
            name="Other shared source", slug="other-shared-source"
        )
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Compacted shared source",
            "target": "Kompaktni sdileny cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        first_entry = Memory.objects.create(**values)
        second_entry = Memory.objects.create(**values)
        MemoryScope.objects.create(
            memory=first_entry,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=second_entry,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=other_project,
        )

        compact_memory_scopes()

        memory = Memory.objects.get(source="Compacted shared source")
        self.assertEqual(
            set(
                memory.scopes.filter(scope=MemoryScope.SCOPE_SHARED).values_list(
                    "source_project_id", flat=True
                )
            ),
            {self.project.id, other_project.id},
        )

    def test_compact_preserves_workspace_source_projects(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        workspace = Workspace.objects.create(name="Compacted workspace source")
        other_project = Project.objects.create(
            name="Other workspace source",
            slug="other-workspace-source",
            workspace=workspace,
        )
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Compacted workspace source",
            "target": "Kompaktni pracoviste cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        first_entry = Memory.objects.create(**values)
        second_entry = Memory.objects.create(**values)
        MemoryScope.objects.create(
            memory=first_entry,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=second_entry,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=other_project,
        )

        compact_memory_scopes()

        memory = Memory.objects.get(source="Compacted workspace source")
        self.assertEqual(
            set(
                memory.scopes.filter(scope=MemoryScope.SCOPE_WORKSPACE).values_list(
                    "workspace_id", "source_project_id"
                )
            ),
            {
                (workspace.id, self.project.id),
                (workspace.id, other_project.id),
            },
        )

    def test_compact_normalizes_multi_scope_survivor_owner_fields(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Compacted personal source",
            "target": "Kompaktni osobni cil",
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        project_entry = Memory.objects.create(legacy_project=self.project, **values)
        user_entry = Memory.objects.create(legacy_user=self.user, **values)

        compact_memory_scopes()

        memory = Memory.objects.get(source="Compacted personal source")
        self.assertEqual(memory.pk, project_entry.pk)
        self.assertFalse(Memory.objects.filter(pk=user_entry.pk).exists())
        self.assertIsNone(memory.legacy_project_id)
        self.assertIsNone(memory.legacy_user_id)
        self.assertFalse(memory.legacy_shared)
        self.assertEqual(
            set(memory.scopes.values_list("scope", flat=True)),
            {MemoryScope.SCOPE_PROJECT, MemoryScope.SCOPE_USER},
        )

        self.project.delete()

        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertTrue(
            MemoryScope.objects.filter(
                memory=memory, scope=MemoryScope.SCOPE_USER, user=self.user
            ).exists()
        )

    def test_compact_clears_file_flag_on_multi_scope_survivor(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "source": "Compacted uploaded source",
            "target": "Kompaktni nahrany cil",
            "origin": "compacted-upload.tmx",
            "status": Memory.STATUS_ACTIVE,
            "legacy_from_file": True,
        }
        project_entry = Memory.objects.create(legacy_project=self.project, **values)
        user_entry = Memory.objects.create(legacy_user=self.user, **values)

        compact_memory_scopes()

        memory = Memory.objects.get(source="Compacted uploaded source")
        self.assertEqual(memory.pk, project_entry.pk)
        self.assertFalse(Memory.objects.filter(pk=user_entry.pk).exists())
        self.assertIsNone(memory.legacy_project_id)
        self.assertIsNone(memory.legacy_user_id)
        self.assertFalse(memory.legacy_shared)
        self.assertFalse(memory.legacy_from_file)
        self.assertEqual(
            set(memory.scopes.values_list("scope", flat=True)),
            {MemoryScope.SCOPE_PROJECT_FILE, MemoryScope.SCOPE_USER_FILE},
        )

        memory.save()

        self.assertFalse(
            memory.scopes.filter(scope=MemoryScope.SCOPE_GLOBAL_FILE).exists()
        )

    def test_delete_scope_batches_memory_ids(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "origin": "delete-scope-db-side",
            "status": Memory.STATUS_ACTIVE,
        }
        project_only = Memory.objects.create(
            source="Delete project-only scope",
            target="Smazat pouze projektovy rozsah",
            legacy_project=self.project,
            **values,
        )
        project_user = Memory.objects.create(
            source="Delete project scope with personal fallback",
            target="Smazat projektovy rozsah s osobnim rozsahem",
            legacy_project=self.project,
            **values,
        )
        legacy_unscoped = Memory.objects.create(
            source="Delete legacy unscoped scope",
            target="Smazat stary nerozsahovany zaznam",
            legacy_project=self.project,
            **values,
        )
        MemoryScope.objects.create(
            memory=project_user, scope=MemoryScope.SCOPE_USER, user=self.user
        )
        MemoryScope.objects.filter(memory=legacy_unscoped).delete()

        with (
            patch("weblate.memory.models.MEMORY_SCOPE_DELETE_BATCH_SIZE", 1),
            CaptureQueriesContext(connection) as queries,
        ):
            Memory.objects.filter(origin="delete-scope-db-side").delete_scope(
                Q(scope=MemoryScope.SCOPE_PROJECT, project=self.project)
            )
        self.assertEqual(
            sum('FOR UPDATE OF "memory_memory"' in query["sql"] for query in queries),
            3,
        )

        self.assertFalse(Memory.objects.filter(pk=project_only.pk).exists())
        self.assertFalse(Memory.objects.filter(pk=legacy_unscoped.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=project_user.pk).exists())
        self.assertFalse(
            project_user.scopes.filter(
                scope=MemoryScope.SCOPE_PROJECT, project=self.project
            ).exists()
        )
        self.assertTrue(
            project_user.scopes.filter(
                scope=MemoryScope.SCOPE_USER, user=self.user
            ).exists()
        )

    @override_settings(
        DATABASE_ROUTERS=["weblate.memory.tests.MemoryReadReplicaRouter"]
    )
    def test_delete_scope_uses_write_database_alias(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Delete scope routed source",
            target="Smazat smerovany rozsah",
            origin="delete-scope-routed",
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        queryset = Memory.objects.filter(origin="delete-scope-routed")

        self.assertEqual(queryset.db, "memory_db")

        queryset.delete_scope(Q(scope=MemoryScope.SCOPE_PROJECT, project=self.project))

        self.assertFalse(Memory.objects.using("default").filter(pk=memory.pk).exists())

    def test_filter_type_skips_unbackfilled_legacy_entries(self) -> None:
        workspace = Workspace.objects.create(
            name="Legacy skipped workspace",
            use_workspace_tm=True,
            contribute_workspace_tm=True,
        )
        self.project.workspace = workspace
        self.project.use_workspace_tm = True
        self.project.contribute_workspace_tm = True
        self.project.save(
            update_fields=[
                "workspace",
                "use_workspace_tm",
                "contribute_workspace_tm",
            ]
        )
        other_user = create_another_user("-memory-legacy")
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        values = {
            "source_language": source_language,
            "target_language": target_language,
            "origin": self.component.full_slug,
            "status": Memory.STATUS_ACTIVE,
        }
        workspace_entry = Memory.objects.create(
            source="Legacy workspace source",
            target="Stary pracovni cil",
            **values,
        )
        personal_entry = Memory.objects.create(
            source="Legacy personal source",
            target="Stary osobni cil",
            legacy_user=other_user,
            **values,
        )
        file_entry = Memory.objects.create(
            source="Legacy file source",
            target="Stary souborovy cil",
            legacy_from_file=True,
            **values,
        )
        MemoryScope.objects.filter(
            memory__in=(workspace_entry, personal_entry, file_entry)
        ).delete()

        queryset = Memory.objects.filter_type(
            user=self.user,
            project=self.project,
            use_workspace=True,
        )
        self.assertNotIn("legacy_", str(queryset.values("id").query).lower())
        matches = set(queryset.values_list("id", flat=True))

        self.assertNotIn(workspace_entry.id, matches)
        self.assertNotIn(personal_entry.id, matches)
        self.assertNotIn(file_entry.id, matches)

        lookup_queryset = Memory.objects.lookup(
            source_language,
            target_language,
            "Legacy workspace source",
            self.user,
            self.project,
            True,
            threshold=100,
        )
        self.assertNotIn("legacy_", str(lookup_queryset.values("id").query).lower())

        self.project.add_user(self.user, "Administration")
        visible_queryset = Memory.objects.visible_to_user(self.user, alias="default")
        self.assertNotIn("legacy_", str(visible_queryset.values("id").query).lower())
        visible = set(
            visible_queryset.values_list(
                "id",
                flat=True,
            )
        )

        self.assertNotIn(workspace_entry.id, visible)
        self.assertNotIn(personal_entry.id, visible)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_component_batched_project_tm_update(self) -> None:
        unit = self.get_unit()
        self.translate_with_callbacks(unit, self.user, "Nazdar", STATE_TRANSLATED)
        Memory.objects.all().delete()
        unit.refresh_from_db()
        component = unit.translation.component

        component.start_batched_memory()
        unit.update_translation_memory(needs_user_check=False)
        unit.update_translation_memory(needs_user_check=False)
        self.assertEqual(Memory.objects.count(), 0)

        component.run_batched_memory()
        self.assertEqual(
            MemoryScope.objects.filter(
                scope=MemoryScope.SCOPE_PROJECT, project=self.project
            ).count(),
            1,
        )
        self.assertEqual(
            MemoryScope.objects.filter(scope=MemoryScope.SCOPE_SHARED).count(),
            1,
        )
        self.assertEqual(Memory.objects.count(), 2)

        component.start_batched_memory()
        unit.update_translation_memory(needs_user_check=False)
        component.run_batched_memory()
        self.assertEqual(Memory.objects.count(), 2)

    def test_import_unit(self) -> None:
        unit = self.get_unit()
        self.handle_unit_translation_change_with_callbacks(unit, self.user)
        self.assertEqual(Memory.objects.count(), 0)
        self.handle_unit_translation_change_with_callbacks(unit, self.user)
        self.assertEqual(Memory.objects.count(), 0)
        self.translate_with_callbacks(unit, self.user, "Nazdar", STATE_TRANSLATED)
        self.assertEqual(Memory.objects.count(), 3)
        Memory.objects.all().delete()
        self.handle_unit_translation_change_with_callbacks(unit, self.user)
        self.assertEqual(Memory.objects.count(), 3)
        self.handle_unit_translation_change_with_callbacks(unit, self.user)
        self.assertEqual(Memory.objects.count(), 3)

    def test_memory_status_no_review(self) -> None:
        self.test_memory_status_with_review(translation_review=False)

    def test_memory_status_with_review(self, translation_review: bool = True) -> None:
        self.project.translation_review = translation_review
        self.project.save()
        machine_translation = WeblateMemory({})

        unit = self.get_unit()
        self.translate_with_callbacks(unit, self.user, "Hello", STATE_TRANSLATED)

        # check memory status is created with status pending
        expected_status = (
            Memory.STATUS_PENDING if translation_review else Memory.STATUS_ACTIVE
        )
        self.assertEqual(
            1,
            self.project_memory().filter(status=expected_status).count(),
        )
        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello, world!\n"
        )
        if translation_review:
            # quality is less than 100% because of penalty
            self.assertLess(suggestion["quality"], 100)
        else:
            self.assertEqual(suggestion["quality"], CONTEXT_MATCH_QUALITY)

        if translation_review:
            self.approve_translation(unit, "Hello")

            # check that memory status is updated to active
            self.assertEqual(
                1,
                self.project_memory().filter(status=Memory.STATUS_ACTIVE).count(),
            )
            suggestion = self.search_suggestion(
                machine_translation, unit, "Hello, world!\n"
            )
            self.assertEqual(suggestion["quality"], CONTEXT_MATCH_QUALITY)

            # mark the translation as needing editing
            self.approve_translation(unit, "Hello", review="10")

            # check that memory status is updated to pending
            self.assertEqual(
                1,
                self.project_memory().filter(status=Memory.STATUS_PENDING).count(),
            )
            suggestion = self.search_suggestion(
                machine_translation, unit, "Hello, world!\n"
            )
            self.assertLess(suggestion["quality"], 100)

    def approve_translation(self, unit, target: str, review: str = "30") -> None:
        unit.refresh_from_db()
        # allow user to approve translations
        self.project.add_user(self.user, "Administration")
        params = {
            "checksum": unit.checksum,
            "contentsum": hash_to_checksum(unit.content_hash),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "initial_state": str(unit.state),
            "target_0": target,
            "review": review,
        }
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(unit.translation.get_translate_url(), params, follow=True)

    def search_suggestion(
        self,
        mt,
        unit,
        source: str,
        user=None,
        text: str | None = None,
        origin: str = "Project",
    ) -> dict:
        results = mt.search(unit, source, user)
        if origin != "File":
            origin = f"{origin}: {self.component.full_slug}"
        results = [r for r in results if origin in r["origin"]]
        if text:
            results = [r for r in results if text in r["text"]]
        return results[0]

    def test_pending_memory_autoclean(self, autoclean_active: bool = False) -> None:
        self.import_memory_with_callbacks(self.project.id)
        imported_memory_ids = [m.pk for m in Memory.objects.all()]
        initial_memory_count = len(imported_memory_ids)
        not_imported_memory_qs = Memory.objects.exclude(id__in=imported_memory_ids)

        # create a translation with review enabled
        self.project.translation_review = True
        self.project.save()
        machine_translation = WeblateMemory({})

        unit = self.get_unit()
        self.translate_with_callbacks(unit, self.user, "Hello 1", STATE_TRANSLATED)

        # check memory status is created with status pending
        self.assertEqual(
            1,
            self.project_memory(not_imported_memory_qs)
            .filter(context=unit.context, status=Memory.STATUS_PENDING)
            .count(),
        )

        # check that suggestion quality is less than 100% because of penalty
        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello, world!\n"
        )
        self.assertLess(suggestion["quality"], 100)

        # another user submits a translation
        self.translate_with_callbacks(
            unit, self.anotheruser, "Hello 2", STATE_TRANSLATED
        )
        self.assertEqual(
            2,
            self.project_memory(not_imported_memory_qs)
            .filter(context=unit.context, status=Memory.STATUS_PENDING)
            .count(),
        )
        for suggestion in machine_translation.search(unit, "Hello, world!\n", None):
            self.assertLess(suggestion["quality"], 100)

        # approve one translation, check that only 1 memory left with status active
        self.approve_translation(unit, "Hello 1")

        self.assertEqual(
            1,
            self.project_memory(not_imported_memory_qs)
            .filter(context=unit.context, status=Memory.STATUS_ACTIVE)
            .count(),
        )
        suggestion = self.search_suggestion(
            machine_translation, unit, "Hello, world!\n", text="Hello 1"
        )
        self.assertEqual(suggestion["quality"], CONTEXT_MATCH_QUALITY)

        if not autoclean_active:
            # check that the other pending memory has not been deleted
            self.assertEqual(
                1,
                self.project_memory(not_imported_memory_qs)
                .filter(context=unit.context, status=Memory.STATUS_PENDING)
                .count(),
            )
            for suggestion in machine_translation.search(unit, "Hello, world!\n", None):
                if suggestion["text"] == "Hello 2\n":  # ignore imported entries
                    self.assertLess(suggestion["quality"], 100)

        # check that imported memory entries were not affected by autoclean
        self.assertEqual(
            initial_memory_count,
            Memory.objects.filter(pk__in=imported_memory_ids).count(),
        )

    def test_pending_memory_autoclean_active(self) -> None:
        self.project.autoclean_tm = True
        self.project.save()
        self.test_pending_memory_autoclean(autoclean_active=True)

    def test_clean_memory_command(
        self, autoclean_tm: bool = False, translation_review: bool = False
    ) -> None:
        self.project.autoclean_tm = autoclean_tm
        self.project.save()

        self.import_memory_with_callbacks(self.project.id)
        excepted_deleted_count = 0

        unit = self.get_unit()

        self.project.translation_review = translation_review
        self.project.save()

        self.translate_with_callbacks(unit, self.user, "Hello 1", STATE_TRANSLATED)
        self.translate_with_callbacks(
            unit, self.anotheruser, "Hello 2", STATE_TRANSLATED
        )

        if translation_review:
            self.approve_translation(unit, "Hello 1")
            if not autoclean_tm:
                excepted_deleted_count += 3  # 1 for each [project, user, shared]

        total_memory_count = Memory.objects.count()
        call_command("cleanup_memory")
        self.assertEqual(
            Memory.objects.all().count(), total_memory_count - excepted_deleted_count
        )

    def test_clean_memory_command_with_translation_review_no_autoclean(self) -> None:
        self.test_clean_memory_command(autoclean_tm=False, translation_review=True)

    def test_clean_memory_command_with_translation_review_and_autoclean(self) -> None:
        self.test_clean_memory_command(autoclean_tm=True, translation_review=True)

    def test_clean_memory_command_no_translation_review_with_autoclean(self) -> None:
        self.test_clean_memory_command(autoclean_tm=True, translation_review=False)

    def test_memory_context(
        self, autoclean_tm: bool = False, translation_review: bool = False
    ) -> None:
        self.project.translation_review = translation_review
        self.project.autoclean_tm = autoclean_tm
        self.project.save()
        machine_translation = WeblateMemory({})

        # check that quality of suggestion is inferior if contexts differ
        unit = self.get_unit()
        unit2 = self.translation.unit_set.create(
            context="Different context",
            source=unit.source,
            source_unit=unit.source_unit,
            id_hash=1001,
            position=1001,
        )
        self.translate_with_callbacks(
            unit, self.user, "Hello no context", STATE_TRANSLATED
        )
        self.translate_with_callbacks(
            unit2, self.user, "Hello with context", STATE_TRANSLATED
        )

        if translation_review:
            self.approve_translation(unit, "Hello no context")
            self.approve_translation(unit2, "Hello with context")

        suggestions = machine_translation.search(unit, unit.source, None)
        # ruff: ignore[unnecessary-iterable-allocation-for-first-element]
        with_context = [s for s in suggestions if "Hello with context" in s["text"]][0]
        # ruff: ignore[unnecessary-iterable-allocation-for-first-element]
        no_context = [s for s in suggestions if "Hello no context" in s["text"]][0]
        self.assertLess(with_context["quality"], no_context["quality"])

        # check that memory with different context is not affected by autoclean
        if autoclean_tm:
            self.translate_with_callbacks(
                unit, self.user, "New translation", STATE_TRANSLATED
            )
            self.approve_translation(unit, "New translation")
            suggestions = machine_translation.search(unit, unit.source, None)

            self.assertFalse(
                [s for s in suggestions if "Hello no context" in s["text"]]
            )
            self.assertTrue([s for s in suggestions if "New translation" in s["text"]])
            self.assertTrue(
                [s for s in suggestions if "Hello with context" in s["text"]]
            )

    def test_memory_context_with_review_no_autoclean(self) -> None:
        self.test_memory_context(False, True)

    def test_memory_context_with_review_and_autoclean(self) -> None:
        self.test_memory_context(True, True)

    def test_memory_context_no_review_with_autoclean(self) -> None:
        self.test_memory_context(True, False)


class MemoryViewTest(FixtureTestCase):
    def grant_memory_manage(self) -> None:
        role = Role.objects.create(name="Global memory manager")
        role.permissions.add(Permission.objects.get(codename="memory.manage"))
        group = Group.objects.create(name="Global memory managers")
        group.roles.add(role)
        self.user.groups.add(group)
        self.user.clear_permissions_cache()

    def create_workspace_memory(self):
        workspace = Workspace.objects.create(
            name="Managed memory workspace",
            use_workspace_tm=True,
            contribute_workspace_tm=True,
        )
        workspace.add_owner(self.user)
        self.project.workspace = workspace
        self.project.contribute_workspace_tm = True
        self.project.save(update_fields=["workspace", "contribute_workspace_tm"])
        self.user.clear_permissions_cache()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Workspace management source",
            target="Workspace management target",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
            source_component=self.component,
        )
        return workspace, memory

    def test_workspace_memory_management(self) -> None:
        workspace, _memory = self.create_workspace_memory()

        response = self.client.get(
            reverse("memory", kwargs={"workspace": workspace.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["num_entries"], 1)
        self.assertContains(response, f"Number of entries for {workspace.name}")
        self.assertContains(response, "Use workspace translation memory")
        self.assertContains(response, "Contribute to workspace translation memory")
        self.assertNotIn("upload_form", response.context)
        self.assertNotIn("upload_url", response.context)

    def test_workspace_memory_management_requires_workspace_edit(self) -> None:
        workspace = Workspace.objects.create(name="Protected memory workspace")

        response = self.client.get(
            reverse("memory", kwargs={"workspace": workspace.pk})
        )

        self.assertEqual(response.status_code, 404)

    def test_workspace_memory_download_is_scope_filtered(self) -> None:
        workspace, memory = self.create_workspace_memory()
        other_workspace = Workspace.objects.create(name="Other memory workspace")
        unrelated = Memory.objects.create(
            source_language=memory.source_language,
            target_language=memory.target_language,
            source="Unrelated workspace source",
            target="Unrelated workspace target",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=unrelated,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=other_workspace,
            source_project=self.project,
        )

        response = self.client.get(
            reverse("memory-download", kwargs={"workspace": workspace.pk})
        )

        self.assertEqual(
            [entry["source"] for entry in response.json()],
            [memory.source],
        )
        self.assertEqual(response.json()[0]["category"], 0)

    def test_workspace_memory_delete_removes_only_workspace_scope(self) -> None:
        workspace, memory = self.create_workspace_memory()
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        response = self.client.post(
            reverse("memory-delete", kwargs={"workspace": workspace.pk}),
            {"confirm": "1"},
            follow=True,
        )

        self.assertContains(response, "Entries were deleted.")
        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertFalse(
            MemoryScope.objects.filter(
                memory=memory,
                scope=MemoryScope.SCOPE_WORKSPACE,
                workspace=workspace,
            ).exists()
        )
        self.assertTrue(
            MemoryScope.objects.filter(
                memory=memory,
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ).exists()
        )

    def test_workspace_memory_delete_removes_unattributed_origin(self) -> None:
        workspace, memory = self.create_workspace_memory()
        memory.origin = "old-project/removed-component"
        memory.save(update_fields=["origin"])
        memory.scopes.update(source_component=None)

        response = self.client.post(
            reverse("memory-delete", kwargs={"workspace": workspace.pk}),
            {"confirm": "1", "origin": memory.origin},
            follow=True,
        )

        self.assertContains(response, "Entries were deleted.")
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())

    def test_workspace_memory_rebuild_preserves_unattributed_component(self) -> None:
        workspace, memory = self.create_workspace_memory()
        relative_path = self.component.full_slug.partition("/")[2]
        memory.origin = f"old-project/{relative_path}"
        memory.save(update_fields=["origin"])
        memory.scopes.update(source_component=None)
        other_project = Project.objects.create(
            name="Unselected workspace memory project",
            slug="unselected-workspace-memory-project",
            workspace=workspace,
            contribute_workspace_tm=True,
        )
        other_component = self.create_link_existing(
            name="Unselected workspace memory component",
            slug=self.component.slug,
            project=other_project,
        )
        other_memory = Memory.objects.create(
            source_language=memory.source_language,
            target_language=memory.target_language,
            source="Unselected workspace memory source",
            target="Unselected workspace memory target",
            origin=other_component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        other_scope = MemoryScope.objects.create(
            memory=other_memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=other_project,
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1", "origin": self.component.full_slug},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=other_memory.pk).exists())
        other_scope.refresh_from_db()
        self.assertIsNone(other_scope.source_component_id)
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_workspace_memory_rebuilds_accessible_contributing_components(
        self,
    ) -> None:
        workspace, memory = self.create_workspace_memory()
        Project.objects.create(
            name="Contributing workspace project",
            slug="contributing-workspace-project",
            workspace=workspace,
            contribute_workspace_tm=True,
        )
        Project.objects.create(
            name="Noncontributing workspace project",
            slug="noncontributing-workspace-project",
            workspace=workspace,
            contribute_workspace_tm=False,
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_workspace_memory_rebuild_skips_restricted_components(self) -> None:
        workspace, memory = self.create_workspace_memory()
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        self.user.clear_permissions_cache()

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_not_called()

    def test_workspace_memory_rebuild_preserves_inaccessible_component(self) -> None:
        workspace, memory = self.create_workspace_memory()
        private_project = Project.objects.create(
            name="Private workspace project",
            slug="private-workspace-project",
            workspace=workspace,
            contribute_workspace_tm=True,
            access_control=Project.ACCESS_PRIVATE,
        )
        private_component = self.create_link_existing(
            name="Private workspace component",
            slug="private-workspace-component",
            project=private_project,
        )
        private_memory = Memory.objects.create(
            source_language=memory.source_language,
            target_language=memory.target_language,
            source="Private workspace source",
            target="Soukromy cil pracovniho prostoru",
            origin=private_component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=private_memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=private_project,
            source_component=private_component,
        )
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.can_access_component(private_component))

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=private_memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_workspace_memory_rebuild_preserves_accessible_unattributed_scope(
        self,
    ) -> None:
        workspace, memory = self.create_workspace_memory()
        memory.scopes.update(source_component=None)

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_workspace_memory_rebuild_superuser_removes_tracked_scope(self) -> None:
        workspace, memory = self.create_workspace_memory()
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.user.clear_permissions_cache()

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_workspace_memory_rebuild_global_manager_includes_restricted(self) -> None:
        workspace, memory = self.create_workspace_memory()
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        self.grant_memory_manage()

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs={"workspace": workspace.pk}),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_origin_counts_use_single_query(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        entries = [
            Memory.objects.create(
                source_language=source_language,
                target_language=target_language,
                source=f"Origin query source {scope}",
                target=f"Origin query target {scope}",
                origin="mixed-origin",
                status=Memory.STATUS_ACTIVE,
            )
            for scope in (
                MemoryScope.SCOPE_USER,
                MemoryScope.SCOPE_USER_FILE,
            )
        ]
        for entry, scope in zip(
            entries,
            (MemoryScope.SCOPE_USER, MemoryScope.SCOPE_USER_FILE),
            strict=True,
        ):
            MemoryScope.objects.create(
                memory=entry,
                scope=scope,
                user=self.user,
            )

        view = MemoryView()
        view.objects = {"user": self.user}
        with CaptureQueriesContext(connection) as queries:
            origins = view.get_origins()

        # ruff: ignore[private-member-access]
        memory_table = Memory._meta.db_table
        origin_queries = [
            query["sql"]
            for query in queries
            if (f'FROM "{memory_table}"' in query["sql"] and "GROUP BY" in query["sql"])
        ]
        self.assertEqual(len(origin_queries), 1, "\n".join(origin_queries))
        mixed_origins = [
            origin for origin in origins if origin["origin"] == "mixed-origin"
        ]
        self.assertEqual(
            [origin["id__count"] for origin in mixed_origins],
            [1, 1],
        )

    def upload_file(
        self,
        name,
        prefix: str = "",
        source_language: Language | None = None,
        target_language: Language | None = None,
        **kwargs,
    ):
        with open(get_test_file(name), "rb") as handle:
            data: dict[str, Any] = {"file": handle}
            if source_language:
                data |= {"source_language": source_language}
            if target_language:
                data |= {"target_language": target_language}

            return self.client.post(
                reverse(f"{prefix}memory-upload", **kwargs),
                data,
                follow=True,
            )

    @override_settings(TRANSLATION_UPLOAD_MAX_SIZE=1)
    def test_upload_too_big(self) -> None:
        handle = BytesIO(b"xx")
        handle.name = "memory.tmx"
        response = self.client.post(
            reverse("memory-upload"),
            {"file": handle},
            follow=True,
        )

        self.assertContains(response, "Uploaded translation file is too big.")

    def test_upload_rate_limit_precedes_form_parsing(self) -> None:
        with (
            patch("weblate.memory.views.check_rate_limit", return_value=False) as limit,
            patch("weblate.memory.views.UploadView.get_form") as form,
            patch.object(Memory.objects, "import_file") as import_file,
        ):
            response = self.client.post(reverse("memory-upload"), {}, follow=True)
        self.assertContains(response, "Too many uploads, please try again later.")
        self.assertEqual(limit.call_args.args[0], "upload")
        form.assert_not_called()
        import_file.assert_not_called()

    def test_upload_permission_denied_does_not_consume_rate_budget(self) -> None:
        with patch("weblate.memory.views.check_rate_limit") as limit:
            response = self.client.post(reverse("manage-memory-upload"), {})
        self.assertEqual(response.status_code, 403)
        limit.assert_not_called()

    @override_settings(RATELIMIT_UPLOAD_ATTEMPTS=1)
    def test_upload_shares_translation_rate_budget(self) -> None:
        limiter = RateLimitHttpRequest("upload", user=self.user)
        self.assertFalse(limiter.is_limit_exceeded()[0])
        with patch.object(Memory.objects, "import_file") as import_file:
            response = self.upload_file("memory.json")
        self.assertContains(response, "Too many uploads, please try again later.")
        import_file.assert_not_called()

    @override_settings(RATELIMIT_UPLOAD_ATTEMPTS=1)
    def test_upload_superuser_rate_exemption(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        limiter = RateLimitHttpRequest("upload", user=self.user)
        self.assertFalse(limiter.is_limit_exceeded()[0])
        self.assertTrue(limiter.is_limit_exceeded()[0])
        with patch.object(Memory.objects, "import_file", return_value=1) as import_file:
            self.upload_file("memory.json")
        import_file.assert_called_once()

    @override_settings(TRANSLATION_MAX_SIZE=1)
    def test_upload_parser_size_limit(self) -> None:
        response = self.upload_file("memory.json")
        self.assertContains(response, "maximum allowed size of 1 bytes")

    def test_upload_reports_active_entry(self) -> None:
        unit = self.get_unit()
        target = "Uploaded active translation"
        handle = BytesIO(
            json.dumps(
                [
                    {
                        "source_language": "en",
                        "target_language": "cs",
                        "source": unit.source,
                        "target": target,
                        "origin": "Uploaded",
                        "context": unit.context,
                        "category": CATEGORY_FILE,
                    }
                ]
            ).encode()
        )
        handle.name = "active.json"

        response = self.client.post(
            reverse("memory-upload"),
            {"file": handle},
            follow=True,
        )

        self.assertContains(response, "Processed 1 active translation memory entry.")
        memory = Memory.objects.filter_type(user=self.user).get(target=target)
        self.assertEqual(memory.status, Memory.STATUS_ACTIVE)
        results = WeblateMemory({}).search(unit, unit.source, self.user)
        result = next(result for result in results if result["text"] == target)
        self.assertEqual(result["quality"], CONTEXT_MATCH_QUALITY)

    def test_status_counts(self) -> None:
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        for status in (Memory.STATUS_ACTIVE, Memory.STATUS_PENDING):
            memory = Memory.objects.create(
                source_language=source_language,
                target_language=target_language,
                source=f"Status count source {status}",
                target=f"Status count target {status}",
                origin="status-count",
                status=status,
            )
            MemoryScope.objects.create(
                memory=memory,
                scope=MemoryScope.SCOPE_USER,
                user=self.user,
            )

        unrelated = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Unrelated status count source",
            target="Unrelated status count target",
            origin="status-count",
            status=Memory.STATUS_PENDING,
        )
        MemoryScope.objects.create(
            memory=unrelated,
            scope=MemoryScope.SCOPE_GLOBAL_FILE,
        )

        response = self.client.get(reverse("memory"))

        entries = Memory.objects.filter_type(user=self.user)
        self.assertEqual(response.context["num_entries"], entries.count())
        self.assertEqual(
            response.context["active_entries"],
            entries.filter(status=Memory.STATUS_ACTIVE).count(),
        )
        self.assertEqual(
            response.context["pending_entries"],
            entries.filter(status=Memory.STATUS_PENDING).count(),
        )
        self.assertContains(response, "Active entries")
        self.assertContains(response, "Pending entries")

    def test_memory(
        self, match="Number of your entries", fail=False, prefix: str = "", **kwargs
    ) -> None:
        is_project_scoped = "kwargs" in kwargs and "project" in kwargs["kwargs"]
        # Test wipe without confirmation
        response = self.client.get(reverse(f"{prefix}memory-delete", **kwargs))
        self.assertRedirects(response, reverse(f"{prefix}memory", **kwargs))

        response = self.client.post(reverse(f"{prefix}memory-delete", **kwargs))
        self.assertRedirects(response, reverse(f"{prefix}memory", **kwargs))

        # Test rebuild without confirmation
        if is_project_scoped:
            response = self.client.get(reverse(f"{prefix}memory-rebuild", **kwargs))
            self.assertRedirects(response, reverse(f"{prefix}memory", **kwargs))

        # Test list
        response = self.client.get(reverse(f"{prefix}memory", **kwargs))
        self.assertContains(response, match)

        # Test upload
        response = self.upload_file("memory.tmx", prefix=prefix, **kwargs)
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(
                response, "Processed 2 active translation memory entries."
            )

        # Test download
        response = self.client.get(reverse(f"{prefix}memory-download", **kwargs))
        validate(response.json(), load_schema("weblate-memory.schema.json"))

        # Test download
        response = self.client.get(
            reverse(f"{prefix}memory-download", **kwargs), {"format": "tmx"}
        )
        self.assertContains(response, "<tmx")
        response = self.client.get(
            reverse(f"{prefix}memory-download", **kwargs),
            {"format": "tmx", "origin": "memory.tmx"},
        )
        self.assertContains(response, "<tmx")
        response = self.client.get(
            reverse(f"{prefix}memory-download", **kwargs), {"format": "json"}
        )
        validate(response.json(), load_schema("weblate-memory.schema.json"))

        # Test wipe
        count = Memory.objects.count()
        response = self.client.post(
            reverse(f"{prefix}memory-delete", **kwargs),
            {"confirm": "1", "origin": "invalid"},
            follow=True,
        )
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(response, "Entries were deleted")
            self.assertEqual(count, Memory.objects.count())
            response = self.client.post(
                reverse(f"{prefix}memory-delete", **kwargs),
                {"confirm": "1"},
                follow=True,
            )
            self.assertContains(response, "Entries were deleted")
            self.assertGreater(count, Memory.objects.count())

        # Test rebuild
        if is_project_scoped:
            response = self.client.post(
                reverse(f"{prefix}memory-rebuild", **kwargs),
                {"confirm": "1", "origin": "invalid"},
                follow=True,
            )
            self.assertContains(response, "Permission Denied", status_code=403)
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse(f"{prefix}memory-rebuild", **kwargs),
                    {"confirm": "1", "origin": self.component.full_slug},
                    follow=True,
                )
            if fail:
                self.assertContains(response, "Permission Denied", status_code=403)
            else:
                self.assertContains(
                    response,
                    "Translation memory entries created from current translations",
                )
                self.assertEqual(4, Memory.objects.count())
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        reverse(f"{prefix}memory-rebuild", **kwargs),
                        {"confirm": "1"},
                        follow=True,
                    )
                self.assertContains(
                    response,
                    "Translation memory entries created from current translations",
                )
                self.assertEqual(4, Memory.objects.count())

        # Test invalid upload
        response = self.upload_file("cs.json", **kwargs)
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(response, "Could not parse JSON file")

        # Test invalid upload
        response = self.upload_file("memory-broken.json", **kwargs)
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(response, "Could not parse JSON file")

        # Test invalid upload
        response = self.upload_file("memory-invalid.json", **kwargs)
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(response, "Could not parse JSON file")

        # Test upload a file that requires source and target languages
        response = self.upload_file("ids-translated.xliff", **kwargs)
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(
                response,
                "Source language and target language must be specified for this file format",
            )

        en = Language.objects.get(code="en")
        cs = Language.objects.get(code="cs")
        response = self.upload_file(
            "ids-translated.xliff",
            source_language=en.id,
            target_language=cs.id,
            **kwargs,
        )
        if fail:
            self.assertContains(response, "Permission Denied", status_code=403)
        else:
            self.assertContains(
                response, "Processed 2 active translation memory entries."
            )

    def test_memory_project(self) -> None:
        self.test_memory("Number of entries for Test", True, kwargs=self.kw_project)

    def test_memory_project_superuser(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        self.test_memory("Number of entries for Test", False, kwargs=self.kw_project)

    def test_rebuild_preserves_unattributed_compacted_automatic_scopes(self) -> None:
        self.project.add_user(self.user, "Administration")
        workspace = Workspace.objects.create(name="Memory rebuild workspace")
        self.project.workspace = workspace
        self.project.save(update_fields=["workspace"])
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Rebuild stale scope",
            target="Prestaveny stary rozsah",
            origin=("old-project/" + self.component.full_slug.partition("/")[2]),
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_WORKSPACE,
            workspace=workspace,
            source_project=self.project,
        )
        other_component = self.create_link_existing(
            name="Unselected project memory component",
            slug="unselected-project-memory-component",
        )
        other_memory = Memory.objects.create(
            source_language=memory.source_language,
            target_language=memory.target_language,
            source="Unselected project memory source",
            target="Unselected project memory target",
            origin=other_component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        other_scope = MemoryScope.objects.create(
            memory=other_memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs=self.kw_project),
                {"confirm": "1", "origin": self.component.full_slug},
                follow=True,
            )

        self.assertContains(
            response, "Translation memory entries created from current translations"
        )
        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=other_memory.pk).exists())
        other_scope.refresh_from_db()
        self.assertIsNone(other_scope.source_component_id)
        mocked_import.assert_called_once_with(
            project_id=self.project.id, component_id=self.component.id
        )

    def test_delete_preserves_inaccessible_scope_on_compacted_entry(self) -> None:
        role = Role.objects.create(name="Project memory deletion")
        role.permissions.add(Permission.objects.get(codename="memory.delete"))
        group = Group.objects.create(name="Project memory managers")
        group.roles.add(role)
        group.projects.add(self.project)
        self.user.groups.add(group)
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("memory.delete", self.project))
        self.assertFalse(self.user.has_perm("project.edit", self.project))
        self.assertFalse(self.user.can_access_component(self.component))
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Compacted hidden automatic scope",
            target="Skryty automaticky rozsah",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        automatic_scope = MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=self.component,
        )
        file_scope = MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT_FILE,
            project=self.project,
        )

        response = self.client.post(
            reverse("memory-delete", kwargs=self.kw_project),
            {"confirm": "1"},
            follow=True,
        )

        self.assertContains(response, "Entries were deleted")
        self.assertTrue(MemoryScope.objects.filter(pk=automatic_scope.pk).exists())
        self.assertFalse(MemoryScope.objects.filter(pk=file_scope.pk).exists())

    def test_project_admin_rebuild_includes_restricted_components(self) -> None:
        self.project.add_user(self.user, "Administration")
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        self.user.clear_permissions_cache()

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs=self.kw_project),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        mocked_import.assert_called_once_with(
            project_id=self.project.pk, component_id=self.component.pk
        )

    def test_project_memory_delete_removes_unattributed_origin(self) -> None:
        self.project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Unattributed project deletion source",
            target="Neprirazeny cil odstraneni projektu",
            origin="old-project/removed-component",
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        response = self.client.post(
            reverse("memory-delete", kwargs=self.kw_project),
            {"confirm": "1", "origin": memory.origin},
            follow=True,
        )

        self.assertContains(response, "Entries were deleted.")
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())

    def test_project_rebuild_preserves_accessible_unattributed_scope(self) -> None:
        self.project.add_user(self.user, "Administration")
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Untracked project rebuild source",
            target="Nesledovany cil prestavby projektu",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs=self.kw_project),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertTrue(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_project_rebuild_superuser_removes_tracked_scope(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.user.clear_permissions_cache()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Superuser rebuild source",
            target="Spravcovsky prestaveny cil",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=self.component,
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs=self.kw_project),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_project_rebuild_global_manager_includes_restricted(self) -> None:
        self.project.add_user(self.user, "Administration")
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        self.grant_memory_manage()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Global manager restricted rebuild source",
            target="Globalni spravce omezeny cil",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
            source_component=self.component,
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs=self.kw_project),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(
            response,
            "Translation memory entries created from current translations",
        )
        self.assertFalse(Memory.objects.filter(pk=memory.pk).exists())
        mocked_import.assert_called_once_with(
            project_id=self.project.id,
            component_id=self.component.id,
        )

    def test_rebuild_preserves_uploaded_entries(self) -> None:
        self.project.add_user(self.user, "Administration")
        response = self.client.get(reverse("memory", kwargs=self.kw_project))
        initial_rebuild_count = response.context["rebuild_entries_count"]
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        file_memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Uploaded rebuild source",
            target="Uploaded rebuild target",
            origin="uploaded.tmx",
            legacy_project=self.project,
            legacy_from_file=True,
            status=Memory.STATUS_ACTIVE,
        )
        compacted_memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Compacted rebuild source",
            target="Compacted rebuild target",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=compacted_memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=compacted_memory,
            scope=MemoryScope.SCOPE_PROJECT_FILE,
            project=self.project,
        )

        response = self.client.get(reverse("memory", kwargs=self.kw_project))
        rebuild_count = response.context["rebuild_entries_count"]
        self.assertEqual(rebuild_count, initial_rebuild_count + 1)
        self.assertContains(
            response,
            f"Rebuilding in the background will replace {rebuild_count} "
            "translation memory "
            f"{'entry' if rebuild_count == 1 else 'entries'}",
        )

        with patch("weblate.memory.views.import_memory.delay") as mocked_import:
            response = self.client.post(
                reverse("memory-rebuild", kwargs=self.kw_project),
                {"confirm": "1"},
                follow=True,
            )

        self.assertContains(response, "Uploaded entries were preserved.")
        self.assertTrue(Memory.objects.filter(pk=file_memory.pk).exists())
        self.assertTrue(Memory.objects.filter(pk=compacted_memory.pk).exists())
        self.assertTrue(
            MemoryScope.objects.filter(
                memory=compacted_memory,
                scope=MemoryScope.SCOPE_PROJECT,
                project=self.project,
            ).exists()
        )
        self.assertTrue(
            MemoryScope.objects.filter(
                memory=compacted_memory,
                scope=MemoryScope.SCOPE_PROJECT_FILE,
                project=self.project,
            ).exists()
        )
        mocked_import.assert_called_once_with(
            project_id=self.project.id, component_id=self.component.id
        )

    def test_global_memory_superuser(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        self.test_memory("Number of uploaded shared entries", False, prefix="manage-")
        # Download all entries
        response = self.client.get(
            reverse("manage-memory-download"),
            {"format": "json", "kind": "all"},
        )
        validate(response.json(), load_schema("weblate-memory.schema.json"))
        # Download shared entries
        response = self.client.get(
            reverse("manage-memory-download"),
            {"format": "json", "kind": "shared"},
        )
        validate(response.json(), load_schema("weblate-memory.schema.json"))

    def test_shared_memory_download_uses_shared_category(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        source_language = Language.objects.get(code="en")
        target_language = Language.objects.get(code="cs")
        memory = Memory.objects.create(
            source_language=source_language,
            target_language=target_language,
            source="Shared download source",
            target="Sdileny stazeny cil",
            origin=self.component.full_slug,
            legacy_project=self.project,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
        )

        response = self.client.get(
            reverse("manage-memory-download"),
            {"format": "json", "kind": "shared"},
        )

        self.assertEqual(response.json()[0]["category"], CATEGORY_SHARED)

    def test_shared_memory_download_excludes_restricted_components(self) -> None:
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.project.contribute_shared_tm = True
        self.project.save(update_fields=["contribute_shared_tm"])
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Restricted shared download source",
            target="Omezeny sdileny cil",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_SHARED,
            source_project=self.project,
            source_component=self.component,
        )

        response = self.client.get(
            reverse("manage-memory-download"),
            {"format": "json", "kind": "shared"},
        )

        self.assertNotIn(memory.source, {entry["source"] for entry in response.json()})

    def test_global_memory_download_all_expands_compacted_scopes(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        other_project = Project.objects.create(
            name="Other download project", slug="other-download-project"
        )
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Global all download source",
            target="Globalni stazeny cil",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=other_project,
        )

        response = self.client.get(
            reverse("manage-memory-download"),
            {"format": "json", "kind": "all"},
        )
        entries = [
            entry for entry in response.json() if entry["source"] == memory.source
        ]

        self.assertEqual(len(entries), 2)
        self.assertEqual(
            {entry["category"] for entry in entries},
            {
                CATEGORY_PRIVATE_OFFSET + self.project.pk,
                CATEGORY_PRIVATE_OFFSET + other_project.pk,
            },
        )

    def test_project_memory_download_uses_project_category(self) -> None:
        self.user.is_superuser = True
        self.user.save()
        other_project = Project.objects.create(
            name="Other project download category",
            slug="other-project-download-category",
        )
        memory = Memory.objects.create(
            source_language=Language.objects.get(code="en"),
            target_language=Language.objects.get(code="cs"),
            source="Project download source",
            target="Projektovy stazeny cil",
            origin=self.component.full_slug,
            status=Memory.STATUS_ACTIVE,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=other_project,
        )
        MemoryScope.objects.create(
            memory=memory,
            scope=MemoryScope.SCOPE_PROJECT,
            project=self.project,
        )

        response = self.client.get(
            reverse("memory-download", kwargs=self.kw_project),
            {"format": "json"},
        )
        entries = [
            entry for entry in response.json() if entry["source"] == memory.source
        ]

        self.assertEqual(len(entries), 1)
        self.assertEqual(
            entries[0]["category"], CATEGORY_PRIVATE_OFFSET + self.project.pk
        )

    def test_memory_download_rejects_invalid_language_filter(self) -> None:
        self.user.is_superuser = True
        self.user.save()

        response = self.client.get(
            reverse("manage-memory-download"),
            {"format": "json", "source_language": "invalid"},
        )

        self.assertEqual(response.status_code, 404)

    def test_upload_unsupported_file(self) -> None:
        response = self.upload_file("cs.ts")
        self.assertContains(
            response, "Error in parameter file: File extension “ts” is not allowed."
        )
        self.assertContains(
            response, "Allowed extensions are: json, tmx, xliff, po, csv."
        )


class ThresholdTestCase(SimpleTestCase):
    def test_search(self) -> None:
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x", 10), 0.7, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 50, 10), 0.73, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 500, 10), 0.76, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("<" * 50 + "x" * 50 + ">" * 50, 10),
            0.73,
            delta=0.01,
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("🩸", 10),
            0.7,
            delta=0.01,
        )

    def test_auto(self) -> None:
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x", 80), 0.97, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 50, 80), 0.96, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 500, 80), 0.98, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("<" * 50 + "x" * 50 + ">" * 50, 80),
            0.96,
            delta=0.01,
        )

    def test_machine(self) -> None:
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x", 75), 0.97, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 50, 75), 0.96, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 500, 75), 0.97, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("<" * 50 + "x" * 50 + ">" * 50, 75),
            0.96,
            delta=0.01,
        )

    def test_machine_exact(self) -> None:
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x", 100), 1.0, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 50, 100), 1.0, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("x" * 500, 100), 1.0, delta=0.01
        )
        self.assertAlmostEqual(
            Memory.objects.threshold_to_similarity("<" * 50 + "x" * 50 + ">" * 50, 100),
            1.0,
            delta=0.01,
        )

    def test_minimum_similarity_short_strings(self) -> None:
        self.assertEqual(Memory.objects.minimum_similarity("Username", 75), 0.92)
        self.assertEqual(Memory.objects.minimum_similarity("Display name", 75), 0.9)
        self.assertAlmostEqual(
            Memory.objects.minimum_similarity("x" * 50, 75), 0.76, delta=0.01
        )
        self.assertEqual(Memory.objects.minimum_similarity("x", 100), 1.0)


class LookupPolicyTest(SimpleTestCase):
    def test_filter_type_scopes_file_entries_to_global_pool(self) -> None:
        filtered = MagicMock()
        user = MagicMock()
        project = MagicMock()

        with (
            patch.dict("weblate.memory.models.settings.DATABASES", {"default": {}}),
            patch.object(
                MemoryQuerySet, "filter_scope", return_value=filtered
            ) as filter_scope,
        ):
            result = Memory.objects.filter_type(
                user=user,
                project=project,
                use_shared=True,
                from_file=True,
            )

        self.assertIs(result, filtered)
        (scope_query,) = filter_scope.call_args.args
        component_access = MemoryQuerySet.get_component_access_query(None)
        expected_scope = (
            Q(pk__isnull=True)
            | Q(scope=MemoryScope.SCOPE_GLOBAL_FILE)
            | (
                Q(
                    scope=MemoryScope.SCOPE_SHARED,
                    source_project__contribute_shared_tm=True,
                )
                & MemoryQuerySet.get_shared_component_access_query()
            )
            | (Q(scope=MemoryScope.SCOPE_PROJECT, project=project) & component_access)
            | Q(scope=MemoryScope.SCOPE_PROJECT_FILE, project=project)
            | Q(scope=MemoryScope.SCOPE_USER, user=user)
            | Q(scope=MemoryScope.SCOPE_USER_FILE, user=user)
        )
        self.assertEqual(scope_query.deconstruct(), expected_scope.deconstruct())

    def test_lookup_prefetch_scopes_uses_memory_database_alias(self) -> None:
        with patch.dict(
            "weblate.memory.models.settings.DATABASES",
            {"default": {}, "memory_db": {}},
        ):
            queryset = Memory.objects.filter_type(from_file=True)

        with patch.object(
            MemoryScope.objects, "using", wraps=MemoryScope.objects.using
        ) as using_mock:
            queryset.prefetch_scopes()

        self.assertEqual(queryset.db, "memory_db")
        using_mock.assert_called_once_with("memory_db")

    def test_get_fuzzy_candidates_orders_by_prefix_distance(self) -> None:
        text = "x" * MEMORY_LOOKUP_PREFIX_LENGTH + "suffix"
        queryset = Memory.objects.all().get_fuzzy_candidates(text)

        self.assertEqual(queryset.query.order_by, ("match_distance", "-status", "pk"))
        annotation = queryset.query.annotations["match_distance"]
        self.assertEqual(
            annotation.get_source_expressions()[1].value,
            text[:MEMORY_LOOKUP_PREFIX_LENGTH],
        )
        self.assertEqual(queryset.query.high_mark, MEMORY_LOOKUP_LIMIT)
        candidate_query = cast("Any", queryset.query.where.children[0]).rhs
        self.assertEqual(candidate_query.order_by, ("match_distance",))
        self.assertEqual(candidate_query.high_mark, MEMORY_LOOKUP_LIMIT)

    def test_get_full_source_fuzzy_candidates_caps_backoff_results(self) -> None:
        text = "x" * (MEMORY_LOOKUP_PREFIX_LENGTH + 1)
        first_candidate = MagicMock()
        first_candidate.pk = 1
        second_candidate = MagicMock()
        second_candidate.pk = 2

        def build_search(candidates):
            filtered = MagicMock()
            annotated = filtered.annotate.return_value
            ordered = annotated.order_by.return_value
            ordered.__getitem__.return_value = candidates
            return filtered, ordered

        queryset = MagicMock()
        queryset.db = "default"
        queryset.threshold_to_similarity.return_value = 0.96
        queryset.minimum_similarity.return_value = 0.9
        first_filtered, first_ordered = build_search([first_candidate])
        queryset.filter.return_value = first_filtered

        excluded_queryset = MagicMock()
        second_filtered, second_ordered = build_search([second_candidate])
        excluded_queryset.filter.return_value = second_filtered
        queryset.exclude.return_value = excluded_queryset

        with patch("weblate.memory.models.adjust_similarity_threshold") as adjust:
            results = list(
                MemoryQuerySet.get_full_source_fuzzy_candidates(
                    queryset, text, threshold=75, limit=2
                )
            )

        self.assertEqual(results, [first_candidate, second_candidate])
        self.assertEqual(adjust.call_count, 2)
        first_ordered.__getitem__.assert_called_once_with(slice(None, 2))
        second_ordered.__getitem__.assert_called_once_with(slice(None, 1))
        queryset.exclude.assert_called_once_with(pk__in=[first_candidate.pk])

    def test_get_scored_fuzzy_candidates_falls_back_for_saturated_long_candidates(
        self,
    ) -> None:
        text = "x" * (MEMORY_LOOKUP_PREFIX_LENGTH + 1)
        prefix_candidates = []
        for index in range(MEMORY_LOOKUP_LIMIT):
            candidate = MagicMock()
            candidate.pk = index
            candidate.source = f"{text[:MEMORY_LOOKUP_PREFIX_LENGTH]} low {index}"
            prefix_candidates.append(candidate)
        accepted = MagicMock()
        accepted.pk = MEMORY_LOOKUP_LIMIT + 1
        accepted.source = f"{text[:MEMORY_LOOKUP_PREFIX_LENGTH]} accepted"

        queryset = MagicMock()
        queryset.get_fuzzy_candidates.return_value = prefix_candidates
        queryset.get_full_source_fuzzy_candidates.return_value = [accepted]

        def scorer(candidate) -> int:
            if candidate is accepted:
                return 95
            return 80

        results = MemoryQuerySet.get_scored_fuzzy_candidates(
            queryset, text, scorer, threshold=75
        )

        self.assertEqual(results[0], (95, accepted))
        self.assertEqual(len(results), MEMORY_LOOKUP_LIMIT)
        self.assertNotIn(
            id(prefix_candidates[-1]),
            {id(candidate) for _quality, candidate in results},
        )
        queryset.get_full_source_fuzzy_candidates.assert_called_once_with(
            text,
            threshold=75,
            exclude_ids=[candidate.pk for candidate in prefix_candidates],
            limit=MEMORY_LOOKUP_LIMIT,
        )

    def test_get_scored_fuzzy_candidates_skips_fallback_for_exact_quality(self) -> None:
        text = "x" * (MEMORY_LOOKUP_PREFIX_LENGTH + 1)
        prefix_candidates = []
        for index in range(MEMORY_LOOKUP_LIMIT):
            candidate = MagicMock()
            candidate.pk = index
            candidate.source = f"{text[:MEMORY_LOOKUP_PREFIX_LENGTH]} low {index}"
            prefix_candidates.append(candidate)

        queryset = MagicMock()
        queryset.get_fuzzy_candidates.return_value = prefix_candidates

        def scorer(candidate) -> int:
            if candidate is prefix_candidates[0]:
                return 100
            return 80

        results = MemoryQuerySet.get_scored_fuzzy_candidates(
            queryset, text, scorer, threshold=75
        )

        self.assertEqual(results[0], (100, prefix_candidates[0]))
        queryset.get_full_source_fuzzy_candidates.assert_not_called()

    def test_get_scored_fuzzy_candidates_skips_unsaturated_fallback(self) -> None:
        text = "x" * (MEMORY_LOOKUP_PREFIX_LENGTH + 1)
        candidate = MagicMock()
        candidate.pk = 1
        candidate.source = f"{text[:MEMORY_LOOKUP_PREFIX_LENGTH]} low"

        queryset = MagicMock()
        queryset.get_fuzzy_candidates.return_value = [candidate]

        results = MemoryQuerySet.get_scored_fuzzy_candidates(
            queryset, text, lambda _result: 60, threshold=75
        )

        self.assertEqual(results, [])
        queryset.get_full_source_fuzzy_candidates.assert_not_called()

    def test_get_best_fuzzy_match_exact_threshold_uses_exact_query(self) -> None:
        match = MagicMock()
        queryset = MagicMock()
        filtered_queryset = MagicMock()
        ordered_queryset = MagicMock()
        queryset.filter.return_value = filtered_queryset
        filtered_queryset.order_by.return_value = ordered_queryset
        ordered_queryset.first.return_value = match

        result = MemoryQuerySet.get_best_fuzzy_match(
            queryset, "Username", lambda _candidate: 0, threshold=100
        )

        self.assertEqual(result, match)
        queryset.filter.assert_called_once_with(source="Username")
        filtered_queryset.order_by.assert_called_once_with("-status", "id")

    def test_lookup_uses_shared_fuzzy_candidates(self) -> None:
        base = MagicMock()
        typed_base = MagicMock()
        base.prefetch_scopes.return_value = base
        base.filter.return_value = typed_base
        typed_base.get_fuzzy_candidates.return_value = []

        with patch.object(
            MemoryQuerySet, "filter_type", return_value=base
        ) as filter_type:
            results = Memory.objects.lookup("en", "cs", "Username", None, None, False)

        self.assertEqual(list(results), [])
        filter_type.assert_called_once_with(
            user=None,
            access_user=None,
            additional_component_access=None,
            project=None,
            use_shared=False,
            from_file=True,
            use_workspace=True,
        )
        base.prefetch_scopes.assert_called_once_with()
        base.filter.assert_called_once_with(
            source_language="en",
            target_language="cs",
        )
        typed_base.get_fuzzy_candidates.assert_called_once_with("Username")

    def test_weblate_memory_uses_scored_model_candidates(self) -> None:
        text = "x" * (MEMORY_LOOKUP_PREFIX_LENGTH + 1)
        accepted = MagicMock()
        accepted.pk = MEMORY_LOOKUP_LIMIT + 1
        accepted.id = accepted.pk
        accepted.source = f"{text[:MEMORY_LOOKUP_PREFIX_LENGTH]} accepted"
        accepted.target = "Prijata dlouha shoda"
        accepted.status = Memory.STATUS_ACTIVE
        accepted.context = ""
        accepted.get_origin_display.return_value = "Project: test"

        project = MagicMock()
        project.use_shared_tm = False
        unit = MagicMock()
        unit.context = ""
        unit.translation.component.project = project

        queryset = MagicMock()
        queryset.get_scored_fuzzy_candidates.return_value = [(95, accepted)]

        service = WeblateMemory({})
        with patch.object(
            Memory.objects, "get_lookup_queryset", return_value=queryset
        ) as get_lookup_queryset:
            results = list(
                service.download_translations(
                    "en", "cs", text, unit, None, threshold=75
                )
            )

        self.assertEqual(results[0]["text"], accepted.target)
        get_lookup_queryset.assert_called_once_with(
            "en",
            "cs",
            None,
            project,
            False,
            additional_component_access=None,
        )
        queryset.get_scored_fuzzy_candidates.assert_called_once()
        call_args = queryset.get_scored_fuzzy_candidates.call_args
        self.assertEqual(call_args.args[0], text)
        self.assertEqual(call_args.kwargs, {"threshold": 75})

    def test_weblate_memory_exact_threshold_uses_exact_lookup(self) -> None:
        text = "x" * (MEMORY_LOOKUP_PREFIX_LENGTH + 1)
        candidate = MagicMock()
        candidate.pk = 1
        candidate.id = candidate.pk
        candidate.source = text
        candidate.target = "Prijata shoda"
        candidate.status = Memory.STATUS_ACTIVE
        candidate.context = ""
        candidate.get_origin_display.return_value = "Project: test"

        project = MagicMock()
        project.use_shared_tm = False
        unit = MagicMock()
        unit.context = ""
        unit.translation.component.project = project

        queryset = MagicMock()
        queryset.filter.return_value = [candidate]

        service = WeblateMemory({})
        with (
            patch.object(Memory.objects, "get_lookup_queryset", return_value=queryset),
            patch.object(service.comparer, "similarity", return_value=100),
        ):
            results = list(
                service.download_translations(
                    "en", "cs", text, unit, None, threshold=100
                )
            )

        self.assertEqual(results[0]["text"], candidate.target)
        queryset.filter.assert_called_once_with(source=text)
        queryset.get_scored_fuzzy_candidates.assert_not_called()

    def test_lookup_exact_threshold_uses_single_exact_probe(self) -> None:
        base = MagicMock()
        typed_base = MagicMock()
        base.prefetch_scopes.return_value = base
        base.filter.return_value = typed_base
        typed_base.filter.return_value = []

        with patch.object(
            MemoryQuerySet, "filter_type", return_value=base
        ) as filter_type:
            results = Memory.objects.lookup(
                "en", "cs", "Username", None, None, False, 100
            )

        self.assertEqual(list(results), [])
        filter_type.assert_called_once_with(
            user=None,
            access_user=None,
            additional_component_access=None,
            project=None,
            use_shared=False,
            from_file=True,
            use_workspace=True,
        )
        base.prefetch_scopes.assert_called_once_with()
        base.filter.assert_called_once_with(
            source_language="en",
            target_language="cs",
        )
        typed_base.filter.assert_called_once_with(source="Username")
