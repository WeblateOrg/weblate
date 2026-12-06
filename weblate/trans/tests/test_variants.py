# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for variants."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

from django.apps import apps
from django.db import connection
from django.urls import reverse

from weblate.trans.models import Unit, Variant
from weblate.trans.tests.test_views import ViewTestCase

if TYPE_CHECKING:
    from weblate.trans.models import Component


class VariantTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_android()

    def add_variants(self, suffix: str = "") -> None:
        request = self.get_request()
        translation = self.component.source_translation
        translation.add_unit(request, f"bar{suffix}", "Default string", None)
        translation.add_unit(request, "barMin", "Min string", None)
        translation.add_unit(request, "barShort", "Short string", None)

    def test_edit_component(self, suffix: str = "") -> None:
        self.add_variants()
        self.assertEqual(Variant.objects.count(), 0)
        self.component.variant_regex = "(Min|Short|Max)$"
        self.component.save()
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 6)
        self.component.variant_regex = ""
        self.component.save()
        self.assertEqual(Variant.objects.count(), 0)

    def test_add_units(self, suffix: str = "") -> None:
        self.component.variant_regex = "(Min|Short|Max)$"
        self.component.save()
        self.assertEqual(Variant.objects.count(), 0)
        self.add_variants(suffix)
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 6)

    def test_edit_component_suffix(self) -> None:
        self.test_edit_component("Max")

    def test_variant_regex_only_runs_in_bounded_engine(self) -> None:
        self.add_variants()
        # PostgreSQL does not accept Python named groups. Saving this regex
        # must not send it to the database for matching.
        self.component.variant_regex = r"(?P<variant>Min|Short)$"
        self.component.save()
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 6)

    def test_zero_width_variant_match(self) -> None:
        self.add_variants()
        self.component.variant_regex = r"(?=barMin)"
        self.component.save()
        variant = Variant.objects.get()
        self.assertEqual(variant.key, "barMin")
        self.assertEqual(variant.unit_set.count(), 2)
        self.assertTrue(variant.regex_matches_key)
        matching = self.component.source_translation.unit_set.get(context="barMin")
        for query in ("has:variant", "has:shaping"):
            with self.subTest(query=query):
                self.assertTrue(
                    Unit.objects.filter(pk=matching.pk)
                    .search(query, project=self.component.project)
                    .exists()
                )

    def test_regex_base_unit_is_not_a_search_variant(self) -> None:
        self.add_variants()
        self.component.variant_regex = "Min$"
        self.component.save()
        variant = Variant.objects.get()
        self.assertFalse(variant.regex_matches_key)
        base = self.component.source_translation.unit_set.get(context="bar")
        self.assertEqual(base.variant_id, variant.pk)
        self.assertFalse(
            Unit.objects.filter(pk=base.pk)
            .search("has:variant", project=self.component.project)
            .exists()
        )

    def test_existing_zero_width_variant_is_backfilled(self) -> None:
        variant = Variant.objects.create(
            component=self.component, key="barMin", variant_regex=r"(?=barMin)"
        )
        unmatched = Variant.objects.create(
            component=self.component, key="bar", variant_regex="Min$"
        )
        invalid = Variant.objects.create(
            component=self.component, key="invalid", variant_regex="("
        )
        migration = import_module(
            "weblate.trans.migrations.0128_variant_regex_matches_key"
        )

        with self.assertLogs(migration.LOGGER.name, level="WARNING") as logs:
            migration.mark_matching_variant_keys(apps, Mock(connection=connection))

        variant.refresh_from_db()
        unmatched.refresh_from_db()
        invalid.refresh_from_db()
        self.assertTrue(variant.regex_matches_key)
        self.assertFalse(unmatched.regex_matches_key)
        self.assertFalse(invalid.regex_matches_key)
        self.assertIn(str(invalid.pk), logs.output[0])

    def test_variant_link_cleared_after_context_change(self) -> None:
        self.add_variants()
        self.component.variant_regex = "Min$"
        self.component.save()
        translation = self.component.source_translation
        unit = translation.unit_set.get(context="barMin")
        self.assertIsNotNone(unit.variant_id)
        unit.trigger_update_variants = False
        unit.context = "other"
        unit.save(run_checks=False, sync_terminology=False)
        unit.refresh_from_db()
        self.assertIsNone(unit.variant_id)

    def test_variant_link_cleared_after_bulk_context_change(self) -> None:
        self.add_variants()
        self.component.variant_regex = "Min$"
        self.component.save()
        unit = self.component.source_translation.unit_set.get(context="barMin")
        self.assertIsNotNone(unit.variant_id)

        # A repository update can change contexts without calling Unit.save().
        type(unit).objects.filter(pk=unit.pk).update(context="other")
        self.component.update_variants()

        unit.refresh_from_db()
        self.assertIsNone(unit.variant_id)

    def test_variant_scan_timeout_keeps_existing_links(self) -> None:
        self.add_variants()
        self.component.variant_regex = "Min$"
        self.component.save()
        variant = Variant.objects.get()
        linked_ids = set(variant.unit_set.values_list("pk", flat=True))
        matcher = Mock()
        matcher.search.side_effect = TimeoutError

        with (
            patch("weblate.trans.models.component.compile_regex", return_value=matcher),
            patch("weblate.trans.models.component.report_error"),
        ):
            self.component.update_variants()

        self.assertEqual(set(variant.unit_set.values_list("pk", flat=True)), linked_ids)

    def test_add_units_suffix(self) -> None:
        self.test_add_units("Max")

    def test_variants_inner(self) -> None:
        self.component.variant_regex = "_(SCRTEXT_S|SCRTEXT_M|SCRTEXT_L|REPTEXT|DDTEXT)"
        self.component.save()
        units = (
            "DTEL_ABSD_DE_INTEND_POSTBACKGR_SCRTEXT_M_00001",
            "DTEL_ABSD_DE_INTEND_POSTBACKGR_REPTEXT_00001",
            "DTEL_ABSD_DE_INTEND_POSTBACKGR_SCRTEXT_L_00001",
            "DTEL_ABSD_DE_INTEND_POSTBACKGR_SCRTEXT_S_00001",
            "DTEL_ABSD_DE_INTEND_POSTBACKGR_DDTEXT_00001",
        )
        request = self.get_request()
        translation = self.component.source_translation
        for key in units:
            translation.add_unit(request, key, "Test string", None)
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 10)

    def test_variants_flag(self, code: str = "en") -> None:
        self.add_variants()
        self.assertEqual(Variant.objects.count(), 0)
        translation = self.component.translation_set.get(language_code=code)

        unit = translation.unit_set.get(context="barMin")
        unit.extra_flags = "variant:'Default string'"
        unit.save()
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 4)

        unit = translation.unit_set.get(context="barShort")
        unit.extra_flags = "variant:'Default string'"
        unit.save()
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 6)

        unit = translation.unit_set.get(context="barMin")
        unit.extra_flags = ""
        unit.save()
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 4)

        unit = translation.unit_set.get(context="barShort")
        unit.extra_flags = ""
        unit.save()
        self.assertEqual(Variant.objects.count(), 0)

    def test_variants_flag_delete(self, code: str = "en") -> None:
        self.add_variants()
        self.assertEqual(Variant.objects.count(), 0)
        translation = self.component.translation_set.get(language_code=code)

        unit = translation.unit_set.get(context="barMin")
        unit.extra_flags = "variant:'Default string'"
        unit.save()
        self.assertEqual(Variant.objects.count(), 1)
        self.assertEqual(Variant.objects.get().unit_set.count(), 4)

        translation.delete_unit(None, unit)
        self.assertEqual(Variant.objects.count(), 0)

    def test_variants_flag_translation(self) -> None:
        self.test_variants_flag("cs")

    def test_add_variant_unit(self) -> None:
        self.make_manager()
        translation = self.component.translation_set.get(language_code="cs")
        source = self.component.translation_set.get(language_code="en")
        base = source.unit_set.get(source="Thank you for using Weblate.")
        response = self.client.post(
            reverse("new-unit", kwargs={"path": source.get_url_path()}),
            {
                "context": "variantial",
                "source_0": "Source",
                "variant": base.id,
            },
            follow=True,
        )
        self.assertContains(response, "New string has been added")

        unit = translation.unit_set.get(context="variantial")
        self.assertEqual(
            unit.source_unit.extra_flags,
            f'variant:"{base.source}"',
        )
        variants = unit.defined_variants.all()
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0].unit_set.count(), 4)
        self.assertEqual(Variant.objects.count(), 1)

        base = source.unit_set.get(source="Hello, world!\n")
        response = self.client.post(
            reverse("new-unit", kwargs={"path": source.get_url_path()}),
            {"context": "variant2", "source_0": "Source", "variant": base.id},
            follow=True,
        )
        self.assertContains(response, "New string has been added")
        unit = translation.unit_set.get(context="variant2")
        self.assertEqual(unit.source_unit.extra_flags, r'variant:"Hello, world!\n"')
        variants = unit.defined_variants.all()
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0].unit_set.count(), 4)
        self.assertEqual(Variant.objects.count(), 2)
