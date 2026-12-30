# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import pathlib
import shutil
import tempfile
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, call, patch

from django.core.exceptions import ValidationError
from django.db import transaction
from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.test.utils import override_settings
from lxml import html
from translation_finder import DiscoveryLimit, DiscoveryResult, DiscoveryResults

from weblate.addons.discovery import DiscoveryAddon
from weblate.addons.events import AddonEvent
from weblate.addons.forms import DiscoveryForm
from weblate.addons.models import AddonActivityLog, execute_addon_event
from weblate.auth.models import User
from weblate.trans.actions import ActionEvents
from weblate.trans.discovery import (
    MAX_DETECTED_PRESETS,
    MAX_DISCOVERY_EXCLUSIONS,
    MAX_PRESET_COMPARISONS,
    ComponentDiscovery,
    DetectedDiscoveryPreset,
    build_detected_discovery_preset,
    detect_discovery_presets_from_results,
    get_component_detected_discovery_presets,
    get_detected_discovery_preset_values_key,
    get_detected_discovery_presets_from_results,
    normalize_category_path,
)
from weblate.trans.models import Category, Component
from weblate.trans.tasks import create_component
from weblate.trans.templatetags.translations import format_last_changes_content
from weblate.trans.tests.test_models import RepoTestCase
from weblate.trans.tests.utils import TEST_DATA, create_test_addon, get_test_actor
from weblate.utils.change_origin import acting_user_context, change_origin_context
from weblate.utils.files import remove_tree

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from translation_finder.discovery.result import ResultDict


class RepositoryImportDiscoveryTest(SimpleTestCase):
    def test_attached_failed_discovery_cannot_mutate_components(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            pathlib.Path(tempdir, "cs.po").touch()
            discovery = ComponentDiscovery.for_repository_import(
                path=tempdir,
                file_format="po",
                match=r"(?P<language>[^/]*)\.po",
                name_template="{% invalid %}",
                user=MagicMock(),
            )
            self.assertEqual(discovery.matched_components, {})
            attached = discovery.with_component(
                MagicMock(spec=Component, full_path=tempdir)
            )
            self.assertEqual(attached.perform(remove=True), ([], [], [], []))
            self.assertEqual(attached.errors, discovery.errors)

    def test_normalize_category_path(self) -> None:
        self.assertEqual(normalize_category_path(None), ())
        self.assertEqual(normalize_category_path(""), ())
        self.assertEqual(normalize_category_path("///"), ())
        self.assertEqual(normalize_category_path("players/ /to/"), ("players", "to"))

    def test_with_component_retains_discovery_results(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            tempfile.TemporaryDirectory() as component_dir,
        ):
            translation = pathlib.Path(tempdir, "new-component", "cs.po")
            translation.parent.mkdir()
            translation.touch()
            actor = MagicMock()
            discovery = ComponentDiscovery.for_repository_import(
                user=actor,
                path=tempdir,
                file_format="po",
                match=r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
                name_template="{{ component }}",
            )
            expected = discovery.matched_components
            component = MagicMock(spec=Component, full_path=component_dir)

            attached = discovery.with_component(component)

            self.assertIs(attached.component, component)
            self.assertIs(attached.user, actor)
            self.assertEqual(attached.matched_components, expected)

    def test_filters_managed_vcs_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = pathlib.Path(tempdir)
            for filename in (
                ".git/metadata.po",
                ".hg/metadata.po",
                ".svn/metadata.po",
                "nested/.git",
                "translation.po",
            ):
                path = root / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()

            discovery = ComponentDiscovery.for_repository_import(
                path=tempdir,
                file_format="po",
                match=r"(?P<language>[^/]*)\.po",
                name_template="{{ language }}",
            )

            self.assertNotIn(".git/metadata.po", discovery.repository_paths)
            self.assertNotIn(".hg/metadata.po", discovery.repository_paths)
            self.assertNotIn("nested/.git", discovery.repository_paths)
            self.assertIn(".svn/metadata.po", discovery.repository_paths)
            self.assertIn("translation.po", discovery.repository_paths)

    def test_rejects_component_operation(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            discovery = ComponentDiscovery.for_repository_import(
                path=tempdir,
                file_format="po",
                match=r"(?P<language>[^/]*)\.po",
                name_template="{{ language }}",
            )

            with self.assertRaisesRegex(RuntimeError, "does not have a component"):
                discovery.perform()


class ComponentDiscoveryTest(RepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.component = self.create_component()
        self.discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
            name_template="{{ component|title }}",
            language_regex="^(?!xx).+$",
        )

    def test_discovery_job_without_actor_is_rejected(self) -> None:
        match = self.discovery.matched_components["second-po/*.po"]
        with patch("weblate.trans.discovery.create_component.delay_on_commit") as delay:
            self.discovery.create_component(
                self.component,
                match,
                background=True,
                existing_slugs=set(),
                existing_names=set(),
            )
        payload = dict(delay.call_args.kwargs)
        payload.pop("user_id")
        with (
            acting_user_context(None),
            self.assertRaisesMessage(
                ValueError, "Component creation requires an acting user"
            ),
        ):
            create_component(**payload)

    def test_matched_files(self) -> None:
        self.assertEqual(
            sorted(self.discovery.matched_files),
            sorted(
                [
                    "po-brokenlink/cs.po",
                    "po-brokenlink/de.po",
                    "po-brokenlink/it.po",
                    "po-link/cs.po",
                    "po-link/de.po",
                    "po-link/it.po",
                    "po-mono/cs.po",
                    "po-mono/de.po",
                    "po-mono/en.po",
                    "po-mono/it.po",
                    "po/cs.po",
                    "po/de.po",
                    "po/it.po",
                    "second-po/cs.po",
                    "second-po/de.po",
                ]
            ),
        )

    def test_excluded_component_survives_updates(self) -> None:
        self.discovery.perform()
        child = self.component.linked_children.get(filemask="second-po/*.po")
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            name_template="{{ component }}",
            match=self.discovery.match,
            exclude="po/.*\n\nsecond-po/.*",
        )
        self.assertNotIn("second-po/*.po", discovery.matched_components)
        self.assertIn(("second-po/cs.po", "second-po/.*"), discovery.excluded)
        self.assertIn("po-mono/*.po", discovery.matched_components)
        discovery.perform(remove=True)
        child.refresh_from_db()

    def test_exclusion_limit_prevents_changes(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            file_format="po",
            user=get_test_actor(self),
            name_template="{{ component }}",
            match=self.discovery.match,
            exclude="no-match",
        )
        with (
            patch("weblate.trans.discovery.MAX_DISCOVERY_COMPARISONS", 1),
            patch.object(discovery, "cleanup") as cleanup,
        ):
            self.assertEqual(discovery.perform(remove=True), ([], [], [], []))
        self.assertTrue(discovery.limit_exceeded)
        cleanup.assert_not_called()

    def test_path_filter_timeout_prevents_changes(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            file_format="po",
            user=get_test_actor(self),
            name_template="{{ component }}",
            match=self.discovery.match,
            exclude="second-po/.*",
        )
        pattern = MagicMock()
        pattern.fullmatch.side_effect = TimeoutError
        discovery.exclusions = [pattern]
        with patch.object(discovery, "cleanup") as cleanup:
            self.assertEqual(discovery.perform(remove=True), ([], [], [], []))
        self.assertTrue(discovery.limit_exceeded)
        self.assertIn("path filter", discovery.errors[0][1])
        cleanup.assert_not_called()

    def test_format_failure_prevents_changes(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            file_format="po",
            discovery_method="format",
            user=get_test_actor(self),
            name_template="{{ component }}",
        )
        with (
            patch("weblate.trans.discovery.discover", side_effect=OSError),
            patch("weblate.trans.discovery.report_error"),
            patch.object(discovery, "cleanup") as cleanup,
        ):
            self.assertEqual(discovery.perform(remove=True), ([], [], [], []))
        self.assertTrue(discovery.scan_error)
        cleanup.assert_not_called()

    def test_format_scan_incomplete(self) -> None:
        for reason in ("truncated", "sniff_limit_reasons"):
            scan = MagicMock(truncated=False, sniff_limit_reasons=())
            setattr(scan, reason, True)
            discovery = ComponentDiscovery(
                self.component,
                discovery_method="format",
                file_format="po",
                user=get_test_actor(self),
                name_template="{{ component }}",
            )
            with (
                self.subTest(reason=reason),
                patch("weblate.trans.discovery.discover", return_value=scan),
                patch.object(discovery, "cleanup") as cleanup,
            ):
                self.assertEqual(discovery.perform(remove=True), ([], [], [], []))
                self.assertTrue(discovery.limit_exceeded)
                cleanup.assert_not_called()

    def test_format_discovery_preserves_language_filter(self) -> None:
        scan = DiscoveryResults(
            [
                DiscoveryResult(
                    {
                        "file_format": "po",
                        "filemask": "second-po/*.po",
                        "language_regex": "^cs$",
                    }
                )
            ]
        )
        discovery = ComponentDiscovery(
            self.component,
            discovery_method="format",
            file_format="po",
            user=get_test_actor(self),
            name_template="{{ directory }}",
        )
        with patch("weblate.trans.discovery.discover", return_value=scan):
            self.assertEqual(
                discovery.matched_components["second-po/*.po"]["languages"], {"cs"}
            )
            discovery.perform()
        child = self.component.linked_children.get(filemask="second-po/*.po")
        self.assertEqual(child.language_regex, "^cs$")
        self.assertEqual(child.name, "second-po")

    def test_match_timeout(self) -> None:
        with patch(
            "weblate.trans.discovery.regex_match",
            side_effect=TimeoutError,
        ):
            self.assertEqual(self.discovery.matches, [])
        self.assertEqual(len(self.discovery.errors), 1)
        self.assertEqual(
            self.discovery.errors[0][1],
            "The regular expression used to match discovered files is too complex and took too long to evaluate.",
        )

    def test_matched_components(self) -> None:
        self.maxDiff = None
        self.assertEqual(
            self.discovery.matched_components,
            {
                "po/*.po": {
                    "files": {"po/cs.po", "po/de.po", "po/it.po"},
                    "files_langs": (
                        ("po/cs.po", "cs"),
                        ("po/de.po", "de"),
                        ("po/it.po", "it"),
                    ),
                    "languages": {"cs", "de", "it"},
                    "mask": "po/*.po",
                    "name": "Po",
                    "slug": "po",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
                "po-brokenlink/*.po": {
                    "files": {
                        "po-brokenlink/cs.po",
                        "po-brokenlink/de.po",
                        "po-brokenlink/it.po",
                    },
                    "files_langs": (
                        ("po-brokenlink/cs.po", "cs"),
                        ("po-brokenlink/de.po", "de"),
                        ("po-brokenlink/it.po", "it"),
                    ),
                    "languages": {"cs", "de", "it"},
                    "mask": "po-brokenlink/*.po",
                    "name": "Po-Brokenlink",
                    "slug": "po-brokenlink",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
                "po-link/*.po": {
                    "files": {"po-link/cs.po", "po-link/de.po", "po-link/it.po"},
                    "files_langs": (
                        ("po-link/cs.po", "cs"),
                        ("po-link/de.po", "de"),
                        ("po-link/it.po", "it"),
                    ),
                    "languages": {"cs", "de", "it"},
                    "mask": "po-link/*.po",
                    "name": "Po-Link",
                    "slug": "po-link",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
                "po-mono/*.po": {
                    "files": {
                        "po-mono/cs.po",
                        "po-mono/de.po",
                        "po-mono/it.po",
                        "po-mono/en.po",
                    },
                    "files_langs": (
                        ("po-mono/cs.po", "cs"),
                        ("po-mono/de.po", "de"),
                        ("po-mono/en.po", "en"),
                        ("po-mono/it.po", "it"),
                    ),
                    "languages": {"cs", "de", "it", "en"},
                    "mask": "po-mono/*.po",
                    "name": "Po-Mono",
                    "slug": "po-mono",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
                "second-po/*.po": {
                    "files": {"second-po/cs.po", "second-po/de.po"},
                    "files_langs": (
                        ("second-po/cs.po", "cs"),
                        ("second-po/de.po", "de"),
                    ),
                    "languages": {"cs", "de"},
                    "mask": "second-po/*.po",
                    "name": "Second-Po",
                    "slug": "second-po",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
            },
        )

    def test_matched_components_for_filename_language_variants(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        for name in (
            "news_en.md",
            "news_cs.md",
            "guide_en.md",
            "news_pt_BR.md",
            "news_flash_pt_BR.md",
        ):
            (docs / name).write_text(f"# {name}\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"(?:(?P<path>.*/))?(?P<component>.+?)_(?P<language>[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]+)*)\.(?P<extension>[^/.]+)",
            name_template="{{ component }}",
            language_regex="^[^.]+$",
            path=os.fspath(docs),
        )

        self.assertEqual(
            discovery.matched_components,
            {
                "guide_*.md": {
                    "files": {"guide_en.md"},
                    "files_langs": (("guide_en.md", "en"),),
                    "languages": {"en"},
                    "mask": "guide_*.md",
                    "name": "guide",
                    "slug": "guide",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
                "news_*.md": {
                    "files": {
                        "news_cs.md",
                        "news_en.md",
                        "news_pt_BR.md",
                    },
                    "files_langs": (
                        ("news_cs.md", "cs"),
                        ("news_en.md", "en"),
                        ("news_pt_BR.md", "pt_BR"),
                    ),
                    "languages": {"cs", "en", "pt_BR"},
                    "mask": "news_*.md",
                    "name": "news",
                    "slug": "news",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
                "news_flash_*.md": {
                    "files": {"news_flash_pt_BR.md"},
                    "files_langs": (("news_flash_pt_BR.md", "pt_BR"),),
                    "languages": {"pt_BR"},
                    "mask": "news_flash_*.md",
                    "name": "news_flash",
                    "slug": "news_flash",
                    "base_file": "",
                    "new_base": "",
                    "intermediate": "",
                    "category_path": (),
                },
            },
        )

    def test_perform(self) -> None:
        # Preview should not create anything
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = self.discovery.perform(preview=True)
        self.assertEqual(len(created), 4)
        self.assertEqual(len(matched), 0)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 1)

        # Create components
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = self.discovery.perform()
        self.assertEqual(len(created), 4)
        self.assertEqual(len(matched), 0)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 1)

        # Test second call does nothing
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = self.discovery.perform()
        self.assertEqual(len(created), 0)
        self.assertEqual(len(matched), 4)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 1)

        # Remove some files
        repository = self.component.repository
        with repository.lock:
            repository.remove(
                ["po-link", "second-po/cs.po", "second-po/de.po"], "Remove some files"
            )

        # Create new discover as it caches matches
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
            name_template="{{ component|title }}",
            language_regex="^(?!xx).+$",
        )

        # Test component removal preview
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform(
                preview=True, remove=True
            )
        self.assertEqual(len(created), 0)
        self.assertEqual(len(matched), 2)
        self.assertEqual(len(deleted), 2)
        self.assertEqual(len(skipped), 1)

        # Test component removal
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform(remove=True)
        self.assertEqual(len(created), 0)
        self.assertEqual(len(matched), 2)
        self.assertEqual(len(deleted), 2)
        self.assertEqual(len(skipped), 1)

        # Components should be now removed
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform(remove=True)
        self.assertEqual(len(created), 0)
        self.assertEqual(len(matched), 2)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 1)

    def test_perform_disables_unsupported_unit_management(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        for language in ("cs", "en"):
            (docs / f"news_{language}.md").write_text(
                "# News\n\nContent\n", encoding="utf-8"
            )

        self.component.manage_units = True
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"docs/(?P<component>.+?)_(?P<language>[^/.]+)\.md",
            name_template="{{ component }}",
            base_file_template="docs/{{ component }}_en.md",
        )

        created, matched, deleted, skipped = discovery.perform(preview=True)

        self.assertEqual(skipped, [])
        self.assertEqual(matched, [])
        self.assertEqual(deleted, [])
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0]["mask"], "docs/news_*.md")
        component = created[0][1]
        self.assertIsNotNone(component)
        self.assertFalse(component.manage_units)

    def test_perform_creates_component_from_new_base_only(self) -> None:
        pot_dir = pathlib.Path(self.component.full_path) / "locale"
        pot_dir.mkdir(exist_ok=True)
        shutil.copy(
            os.path.join(TEST_DATA, "hello.pot"),
            pot_dir / "hello.pot",
        )

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"locale/(?P<component>[^/]+)\.pot",
            name_template="{{ component }}",
            new_base_template="locale/{{ component }}.pot",
            filemask_template="locale/*/{{ component }}.po",
        )

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform()
        self.assertEqual(skipped, [])
        self.assertEqual(matched, [])
        self.assertEqual(deleted, [])
        self.assertEqual(len(created), 1)
        match, component = created[0]

        self.assertEqual(match["mask"], "locale/*/hello.po")
        self.assertEqual(match["new_base"], "locale/hello.pot")

        self.assertIsNotNone(component)
        self.assertEqual(component.filemask, "locale/*/hello.po")
        self.assertEqual(component.new_base, "locale/hello.pot")

        translations = component.translation_set.select_related("language").all()
        self.assertEqual(translations.count(), 1)
        self.assertTrue(translations[0].is_source)

    def test_perform_creates_component_from_monolingual_base_only(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "news.md").write_text("# News\n\nContent\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"docs/(?P<component>[^/_]+)\.md",
            name_template="{{ component }}",
            base_file_template="docs/{{ component }}.md",
            filemask_template="docs/{{ component }}_*.md",
        )

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform()

        self.assertEqual(skipped, [])
        self.assertEqual(matched, [])
        self.assertEqual(deleted, [])
        self.assertEqual(len(created), 1)

        match, component = created[0]
        self.assertEqual(match["mask"], "docs/news_*.md")
        self.assertEqual(match["base_file"], "docs/news.md")
        self.assertEqual(match["files_langs"], ())
        self.assertIsNotNone(component)
        self.assertEqual(component.template, "docs/news.md")
        self.assertFalse(component.manage_units)

        translations = component.translation_set.select_related("language").all()
        self.assertEqual(translations.count(), 1)
        self.assertTrue(translations[0].is_source)

    def test_create_from_template_disabled(self) -> None:
        pot_dir = pathlib.Path(self.component.full_path) / "locale"
        pot_dir.mkdir(exist_ok=True)
        shutil.copy(os.path.join(TEST_DATA, "hello.pot"), pot_dir / "hello.pot")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"locale/(?P<language>[^/.]+)/(?P<component>[^/]+)\.po",
            name_template="{{ component }}",
            new_base_template="locale/{{ component }}.pot",
            filemask_template="",
        )

        self.assertEqual(discovery.matched_components, {})
        created, matched, deleted, skipped = discovery.perform(preview=True)
        self.assertEqual(created, [])
        self.assertEqual(matched, [])
        self.assertEqual(deleted, [])
        self.assertEqual(skipped, [])

    def test_create_from_template_merges_with_translation_matches(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "news.md").write_text("# News\n\nContent\n", encoding="utf-8")
        (docs / "news_cs.md").write_text("# News\n\nObsah\n", encoding="utf-8")
        (docs / "guide.md").write_text("# Guide\n\nContent\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"docs/(?P<component>[^/_]+)\.md",
            name_template="{{ component }}",
            base_file_template="docs/{{ component }}.md",
            filemask_template="docs/{{ component }}_*.md",
        )

        self.assertEqual(
            set(discovery.matched_components),
            {"docs/news_*.md", "docs/guide_*.md"},
        )
        self.assertEqual(
            discovery.matched_components["docs/news_*.md"]["files_langs"],
            (("docs/news_cs.md", "cs"),),
        )
        self.assertEqual(
            discovery.matched_components["docs/guide_*.md"]["files_langs"],
            (),
        )
        self.assertEqual(
            discovery.matched_components["docs/guide_*.md"]["base_file"],
            "docs/guide.md",
        )

    def test_create_from_template_walks_repository_once(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "news.md").write_text("# News\n\nContent\n", encoding="utf-8")
        (docs / "news_cs.md").write_text("# News\n\nObsah\n", encoding="utf-8")
        (docs / "guide.md").write_text("# Guide\n\nContent\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"docs/(?P<component>[^/_]+)\.md",
            name_template="{{ component }}",
            base_file_template="docs/{{ component }}.md",
            filemask_template="docs/{{ component }}_*.md",
        )

        with patch.object(
            discovery,
            "_iter_repository_paths",
            # ruff: ignore[private-member-access]
            wraps=discovery._iter_repository_paths,
        ) as walk:
            matched = discovery.matched_components

        self.assertEqual(walk.call_count, 1)
        self.assertEqual(
            set(matched),
            {"docs/news_*.md", "docs/guide_*.md"},
        )
        self.assertEqual(
            matched["docs/news_*.md"]["files_langs"],
            (("docs/news_cs.md", "cs"),),
        )

    def test_create_from_template_limits_comparisons(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "news.md").write_text("# News\n", encoding="utf-8")
        (docs / "guide.md").write_text("# Guide\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"docs/(?P<component>[^/_]+)\.md",
            name_template="{{ component }}",
            base_file_template="docs/{{ component }}.md",
            filemask_template="docs/{{ component }}_*.md",
        )

        with patch("weblate.trans.discovery.MAX_DISCOVERY_COMPARISONS", 3):
            self.assertEqual(discovery.matched_components, {})

        self.assertTrue(discovery.limit_exceeded)
        self.assertIn("too many comparisons", discovery.errors[0][1])

    def test_matching_deadline_stops_discovery(self) -> None:
        with patch("weblate.trans.discovery.MAX_DISCOVERY_MATCH_SECONDS", 0):
            self.assertEqual(self.discovery.matched_components, {})
        self.assertTrue(self.discovery.limit_exceeded)
        self.assertIn("took too long", self.discovery.errors[0][1])

    def test_format_exclusions_share_matching_deadline(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            discovery_method="format",
            file_format="po",
            user=get_test_actor(self),
            name_template="{{ component }}",
        )
        discovery.format_results = [
            DiscoveryResult({"file_format": "po", "filemask": "po/*.po"})
        ]
        elapsed = [0.0]
        exclusion = MagicMock()

        def nonmatching_filter(_path: str, *, timeout: float) -> None:
            self.assertGreater(timeout, 0.2)
            elapsed[0] += 0.2

        exclusion.fullmatch.side_effect = nonmatching_filter
        discovery.exclusions = [exclusion] * 8
        with (
            patch("weblate.trans.discovery.monotonic", side_effect=lambda: elapsed[0]),
            patch("weblate.trans.discovery.MAX_DISCOVERY_MATCH_SECONDS", 1),
        ):
            self.assertEqual(discovery.matched_components, {})
        self.assertTrue(discovery.limit_exceeded)
        self.assertIn("took too long", discovery.errors[0][1])
        self.assertLess(exclusion.fullmatch.call_count, len(discovery.exclusions))

    def test_mask_scan_skips_paths_at_other_depths(self) -> None:
        self.discovery.__dict__["repository_paths"] = ["nested/deeper/file.po"]
        with patch("weblate.trans.discovery.regex_match") as matcher:
            self.assertEqual(
                self.discovery._collect_translations_by_mask(  # ruff: ignore[private-member-access]
                    {"*/file_*.po"}, {}, {}
                ),
                {"*/file_*.po": []},
            )
        matcher.assert_not_called()

    def test_discovery_limits_repository_paths(self) -> None:
        with (
            patch("weblate.trans.discovery.MAX_DISCOVERY_PATHS", 1),
            patch.object(
                self.discovery,
                "_iter_repository_paths",
                return_value=iter(("one", "two", "three")),
            ) as walk,
        ):
            self.assertEqual(self.discovery.repository_paths, [])

        walk.assert_called_once_with()
        self.assertTrue(self.discovery.limit_exceeded)
        self.assertIn("too many paths", self.discovery.errors[0][1])

    def test_repository_path_iteration_is_streamed(self) -> None:
        root = pathlib.Path(self.component.full_path)
        for name in ("one", "two", "three"):
            (root / name).touch()

        with patch("weblate.trans.discovery.MAX_DISCOVERY_PATHS", 1):
            self.assertEqual(self.discovery.repository_paths, [])

        self.assertTrue(self.discovery.limit_exceeded)

    def test_repository_paths_exclude_vcs_metadata(self) -> None:
        metadata_dir_name = self.component.repository.metadata_dir_name
        assert metadata_dir_name is not None
        for dirname in (metadata_dir_name, metadata_dir_name.upper()):
            with (
                self.subTest(dirname=dirname),
                tempfile.TemporaryDirectory() as tempdir,
            ):
                root = pathlib.Path(tempdir)
                metadata = root / dirname
                metadata.mkdir()
                (metadata / "translation.po").touch()
                (root / "translation.po").touch()
                discovery = ComponentDiscovery(
                    self.component,
                    user=get_test_actor(self),
                    file_format="po",
                    match=r"(?P<language>[^/]*)\.po",
                    name_template="{{ language }}",
                    path=tempdir,
                )

                self.assertEqual(discovery.repository_paths, ["translation.po"])

    def test_repository_paths_include_foreign_vcs_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            metadata = pathlib.Path(tempdir, ".svn")
            metadata.mkdir()
            (metadata / "translation.po").touch()
            discovery = ComponentDiscovery(
                self.component,
                user=get_test_actor(self),
                file_format="po",
                match=r"(?P<language>[^/]*)\.po",
                name_template="{{ language }}",
                path=tempdir,
            )

            self.assertIn(".svn/translation.po", discovery.repository_paths)

    def test_discovery_limit_prevents_removal(self) -> None:
        self.discovery.limit_exceeded = True
        self.discovery.__dict__["matched_components"] = {}
        with patch.object(self.discovery, "cleanup") as cleanup:
            created, matched, deleted, skipped = self.discovery.perform(remove=True)

        self.assertEqual((created, matched, deleted, skipped), ([], [], [], []))
        cleanup.assert_not_called()

    def test_template_failure_prevents_creation_and_removal(self) -> None:
        for setting in (
            "name_template",
            "base_file_template",
            "new_base_template",
            "intermediate_template",
            "filemask_template",
        ):
            with self.subTest(setting=setting):
                discovery = ComponentDiscovery(
                    self.component,
                    user=get_test_actor(self),
                    file_format="po",
                    match=r"(?P<language>[^/]*)\.po",
                    name_template="{{ language }}",
                )
                setattr(discovery, setting, "{% invalid %}")
                discovery.__dict__["repository_paths"] = ["cs.po", "de.po"]
                with (
                    patch.object(discovery, "cleanup") as cleanup,
                    patch.object(discovery, "create_component") as create,
                ):
                    self.assertEqual(discovery.perform(remove=True), ([], [], [], []))
                self.assertTrue(discovery.template_error)
                self.assertIn(setting, discovery.errors[0][1])
                create.assert_not_called()
                cleanup.assert_not_called()

    def test_runtime_template_failure_discards_partial_discovery(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
            name_template=(
                "{% for a in language %}{% for b in language %}x{% endfor %}{% endfor %}"
            ),
        )
        discovery.__dict__["repository_paths"] = [
            "good/cs.po",
            "bad/" + "a" * 101 + ".po",
        ]
        with patch.object(discovery, "cleanup") as cleanup:
            self.assertEqual(
                discovery.perform(preview=True, remove=True), ([], [], [], [])
            )
        self.assertTrue(discovery.template_error)
        self.assertIn("limit", discovery.errors[0][1])
        self.assertEqual(discovery.matched_components, {})
        cleanup.assert_not_called()

    def test_create_from_template_reports_colliding_masks(self) -> None:
        templates = pathlib.Path(self.component.full_path) / "templates" / "foo"
        templates.mkdir(parents=True)
        (templates / "hello.pot").write_text("msgid\n", encoding="utf-8")
        (templates / "world.pot").write_text("msgid\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"templates/(?P<prefix>[^/]+)/(?P<component>[^/]+)\.pot",
            name_template="{{ component }}",
            new_base_template="templates/{{ prefix }}/{{ component }}.pot",
            filemask_template="templates/{{ prefix }}/*.po",
        )

        self.assertEqual(set(discovery.matched_components), {"templates/foo/*.po"})
        self.assertEqual(len(discovery.errors), 1)
        self.assertIn("templates/foo/*.po", discovery.errors[0][0]["mask"])
        self.assertIn("world", discovery.errors[0][1])

    def test_create_from_template_excludes_base_from_translation_preview(self) -> None:
        docs = pathlib.Path(self.component.full_path) / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "news_en.md").write_text("# News\n\nContent\n", encoding="utf-8")
        (docs / "news_cs.md").write_text("# News\n\nObsah\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=r"docs/(?P<component>[^/]+)_en\.md",
            name_template="{{ component }}",
            base_file_template="docs/{{ component }}_en.md",
            filemask_template="docs/{{ component }}_*.md",
        )

        with patch("weblate.utils.bulk_regex.RegexSession._start") as start_worker:
            matched = discovery.matched_components["docs/news_*.md"]
        start_worker.assert_not_called()
        self.assertEqual(matched["base_file"], "docs/news_en.md")
        self.assertEqual(
            matched["files_langs"],
            (("docs/news_cs.md", "cs"),),
        )

    def test_mask_path_bounds(self) -> None:
        self.assertTrue(
            ComponentDiscovery.path_matches_mask_bounds(
                "docs/news_cs.md",
                ComponentDiscovery.mask_path_bounds("docs/news_*.md"),
            )
        )
        self.assertFalse(
            ComponentDiscovery.path_matches_mask_bounds(
                "docs/news.md",
                ComponentDiscovery.mask_path_bounds("docs/news_*.md"),
            )
        )
        self.assertFalse(
            ComponentDiscovery.path_matches_mask_bounds(
                "other/news_cs.md",
                ComponentDiscovery.mask_path_bounds("docs/news_*.md"),
            )
        )
        # multiple wildcards
        self.assertTrue(
            ComponentDiscovery.path_matches_mask_bounds(
                "docs/en/resources/user_manual_en.md",
                ComponentDiscovery.mask_path_bounds(
                    "docs/*/resources/user_manual_*.md"
                ),
            )
        )

    def test_create_component_with_inherited_settings(self) -> None:
        project = self.component.project
        project.license = "CC-BY-SA-4.0"
        project.commit_message = "Inherited commit message"
        project.save(update_fields=["license", "commit_message"])
        Component.objects.filter(pk=self.component.pk).update(
            license="",
            inherit_license=True,
            commit_message="",
            inherit_commit_message=True,
        )
        self.component.refresh_from_db()
        match = self.discovery.matched_components["second-po/*.po"]

        for preview in (True, False):
            with self.subTest(preview=preview):
                component = self.discovery.create_component(
                    self.component,
                    match,
                    preview=preview,
                    existing_slugs=set(),
                    existing_names=set(),
                )
                if not preview:
                    component.refresh_from_db()
                self.assertEqual(component.license, "")
                self.assertTrue(component.inherit_license)
                self.assertEqual(component.effective_license, "CC-BY-SA-4.0")
                self.assertEqual(component.commit_message, "")
                self.assertTrue(component.inherit_commit_message)
                self.assertEqual(
                    component.effective_commit_message, "Inherited commit message"
                )

        project.license = "MIT"
        project.save(update_fields=["license"])
        component.refresh_from_db()
        self.assertEqual(component.effective_license, "MIT")

    def test_create_component_background_with_inherited_license(self) -> None:
        project = self.component.project
        project.license = "CC-BY-SA-4.0"
        project.save(update_fields=["license"])
        Component.objects.filter(pk=self.component.pk).update(
            license="", inherit_license=True
        )
        self.component.refresh_from_db()
        match = self.discovery.matched_components["second-po/*.po"]

        with patch("weblate.trans.discovery.create_component.delay_on_commit") as delay:
            self.discovery.create_component(
                self.component,
                match,
                background=True,
                existing_slugs=set(),
                existing_names=set(),
            )

        delay.assert_called_once()
        self.assertEqual(delay.call_args.kwargs["user_id"], get_test_actor(self).pk)
        with change_origin_context({"scope": "api"}):
            result = create_component(**delay.call_args.kwargs)
        component = Component.objects.get(pk=result["component"])
        created = component.change_set.get(action=ActionEvents.CREATE_COMPONENT)
        self.assertEqual(created.user, get_test_actor(self))
        self.assertEqual(created.author, created.user)
        self.assertFalse(component.change_set.filter(user=None).exists())
        self.assertEqual(component.license, "")
        self.assertTrue(component.inherit_license)
        self.assertEqual(component.effective_license, "CC-BY-SA-4.0")

        change = component.change_set.get(action=ActionEvents.CREATE_COMPONENT)
        self.assertEqual(change.details, {"change_origin": {"scope": "api"}})
        self.assertEqual(
            change.get_details_display(), ActionEvents.CREATE_COMPONENT.label
        )
        viewer = User(is_superuser=True)
        for in_email in (False, True):
            rendered = render_to_string(
                "snippets/last-changes-content.html",
                format_last_changes_content([change], viewer, in_email=in_email),
            )
            self.assertIn("Component created", rendered)
            self.assertIn("Origin: API", html.fromstring(rendered).text_content())

    def test_create_component_preview_applies_inheritance_defaults(self) -> None:
        self.component.project.license = "GPL-3.0-or-later"
        self.component.project.new_lang = "none"
        self.component.project.save(update_fields=["license", "new_lang"])
        match = self.discovery.matched_components["po/*.po"]

        component = self.discovery.create_component(
            None,
            match,
            preview=True,
            existing_slugs=set(),
            existing_names=set(),
            project=self.component.project,
            source_language=self.component.source_language,
            repo=self.component.repo,
            vcs=self.component.vcs,
            new_lang="none",
            license="MIT",
        )

        self.assertFalse(component.inherit_license)
        self.assertEqual(component.effective_license, "MIT")
        self.assertFalse(component.inherit_new_lang)
        self.assertEqual(component.effective_new_lang, "none")

    def test_create_component_preview_keeps_explicit_value_when_copying(self) -> None:
        self.component.project.license = "GPL-3.0-or-later"
        self.component.project.save(update_fields=["license"])
        Component.objects.filter(pk=self.component.pk).update(
            license="MIT",
            inherit_license=True,
        )
        self.component.refresh_from_db()
        match = self.discovery.matched_components["po/*.po"]

        component = self.discovery.create_component(
            self.component,
            match,
            preview=True,
            existing_slugs=set(),
            existing_names=set(),
            project=self.component.project,
            source_language=self.component.source_language,
            repo=self.component.repo,
            vcs=self.component.vcs,
            license="LGPL-3.0-or-later",
        )

        self.assertFalse(component.inherit_license)
        self.assertEqual(component.effective_license, "LGPL-3.0-or-later")

    def test_create_component_tolerates_missing_copy_from_addons_source(self) -> None:
        source_component = self._create_component(
            "po",
            "po/*.po",
            name="copy-source",
            slug="copy-source",
            project=self.component.project,
        )
        create_test_addon(
            component=source_component,
            name="weblate.gettext.linguas",
            acting_user=get_test_actor(self),
        )
        copy_from = source_component.pk
        source_component.delete()

        result = create_component(
            user_id=get_test_actor(self).pk,
            copy_from=copy_from,
            copy_addons=True,
            in_task=True,
            name="copy-target",
            slug="copy-target",
            project=self.component.project.pk,
            vcs=self.component.vcs,
            repo=self.component.get_repo_link_url(),
            file_format=self.component.file_format,
            filemask=self.component.filemask,
            new_base=self.component.new_base,
            new_lang=self.component.new_lang,
            language_regex=self.component.language_regex,
            source_language=self.component.source_language.pk,
        )

        component = self.component.project.component_set.get(pk=result["component"])
        self.assertEqual(component.slug, "copy-target")
        self.assertFalse(component.addon_set.exists())

    def test_duplicates(self) -> None:
        # Create all components with desired name po
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            match=r"[^/]*(?P<component>po)[^/]*/(?P<language>[^/]*)\.po",
            name_template="{{ component|title }}",
            language_regex="^(?!xx).+$",
            file_format="po",
        )
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform()
        self.assertEqual(len(created), 4)
        self.assertEqual(len(matched), 0)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 1)

    def test_multi_language(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            match=r"localization/(?P<language>[^/]*)/"
            r"(?P<component>[^/]*)\.(?P=language)\.po",
            name_template="{{ component }}",
            file_format="po",
        )
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0]["mask"], "localization/*/component.*.po")
        self.assertEqual(len(matched), 0)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 0)

    def test_skip_reason_rejects_symlinked_auxiliary_file(self) -> None:
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b"outside repository")
        self.addCleanup(os.unlink, handle.name)

        linked_name = "discovery-base.pot"
        linked_path = os.path.join(self.component.full_path, linked_name)
        os.symlink(handle.name, linked_path)

        reason = self.discovery.get_skip_reason(
            {
                "mask": "discovered/*.po",
                "base_file": linked_name,
                "new_base": "",
                "intermediate": "",
                "category_path": (),
            }
        )

        self.assertEqual(reason, "discovery-base.pot (base_file) does not exist.")

    def test_matches_ignore_prefix_collision_symlink_targets(self) -> None:
        repo_path = os.path.realpath(self.component.full_path)
        outside_path = f"{repo_path}_outside"
        os.makedirs(outside_path)
        self.addCleanup(remove_tree, outside_path, True)

        pathlib.Path(os.path.join(outside_path, "cs.po")).write_text(
            'msgid "prefix-collision"\nmsgstr ""\n', encoding="utf-8"
        )

        os.symlink(
            outside_path, os.path.join(self.component.full_path, "prefix-collision")
        )

        self.assertNotIn("prefix-collision/cs.po", self.discovery.matched_files)

    def test_matches_prune_prefix_collision_symlink_directories(self) -> None:
        repo_path = os.path.realpath(self.component.full_path)
        outside_path = f"{repo_path}_outside"
        os.makedirs(outside_path)
        self.addCleanup(remove_tree, outside_path, True)

        os.symlink(
            outside_path, os.path.join(self.component.full_path, "prefix-collision")
        )

        entry = MagicMock()
        entry.name = "prefix-collision"
        entry.path = os.path.join(self.discovery.path, entry.name)
        entry.is_dir.return_value = True

        with patch.object(
            self.discovery,
            "iter_directory_entries",
            return_value=iter((entry,)),
        ) as iter_entries:
            self.assertEqual(self.discovery.matches, [])

        iter_entries.assert_called_once_with(self.discovery.path)

    def test_named_group(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            match=r"(?P<path>[^/]+)/(?P<language>[^/]*)/"
            r"(?P<component>[^/]*)\.(?P=language)\.po",
            name_template="{{ path }}: {{ component }}",
            file_format="po",
        )
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, deleted, skipped = discovery.perform()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0]["mask"], "localization/*/component.*.po")
        self.assertEqual(created[0][0]["name"], "localization: component")
        self.assertEqual(len(matched), 0)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(skipped), 0)


class ComponentDiscoveryCategoryTest(RepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.component = self.create_component()
        self._create_fabric_layout()

    def _create_fabric_layout(self) -> None:
        root = pathlib.Path(self.component.full_path)
        source = root / "players/path/to/file.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("# source\n", encoding="utf-8")
        for lang in ("cs", "de"):
            translation = root / f"translated/{lang}/players/path/to/file.md"
            translation.parent.mkdir(parents=True, exist_ok=True)
            translation.write_text(f"# {lang}\n", encoding="utf-8")

    def _discovery(self) -> ComponentDiscovery:
        return ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=(
                r"translated/(?P<language>[^/]+)/"
                r"(?P<category>players/(?:.+/)*)(?P<component>[^/]+)\.md"
            ),
            name_template="{{ component }}",
            base_file_template="{{ category }}{{ component }}.md",
            language_regex="^[^.]+$",
        )

    def test_reporter_regex_creates_nested_categories(self) -> None:
        discovery = self._discovery()
        match = discovery.matched_components["translated/*/players/path/to/file.md"]
        self.assertEqual(match["category_path"], ("players", "path", "to"))
        self.assertEqual(match["base_file"], "players/path/to/file.md")

        category_count = Category.objects.count()
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created = discovery.perform(preview=True)[0]
        self.assertEqual(Category.objects.count(), category_count)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0]["category_path"], ("players", "path", "to"))

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created = discovery.perform()[0]
        self.assertEqual(len(created), 1)
        component = created[0][1]
        self.assertIsNotNone(component)
        assert component is not None
        self.assertEqual(
            tuple(component.category.get_url_path()),  # type: ignore[union-attr]
            (self.component.project.slug, "players", "path", "to"),
        )
        self.assertEqual(component.slug, "file")
        self.assertEqual(
            Category.objects.filter(project=self.component.project).count(), 3
        )

    def test_depth_overflow_skips_without_creating_categories(self) -> None:
        root = pathlib.Path(self.component.full_path)
        deep = root / "translated/en/players/path/to/extra"
        deep.mkdir(parents=True, exist_ok=True)
        (deep / "file.md").write_text("# deep\n", encoding="utf-8")
        (root / "players/path/to/extra/file.md").parent.mkdir(
            parents=True, exist_ok=True
        )
        (root / "players/path/to/extra/file.md").write_text(
            "# source\n", encoding="utf-8"
        )

        discovery = self._discovery()
        category_count = Category.objects.count()
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, _matched, _deleted, skipped = discovery.perform()
        self.assertEqual(len(created), 1)
        self.assertEqual(len(skipped), 1)
        self.assertIn("Category path exceeds the maximum nesting depth", skipped[0][1])
        self.assertEqual(Category.objects.count(), category_count + 3)
        self.assertFalse(Category.objects.filter(slug="extra").exists())

    def test_same_slug_in_different_categories(self) -> None:
        root = pathlib.Path(self.component.full_path)
        for category in (
            ("players/a/"),
            ("guides/"),
        ):
            source = root / category / "installing.md"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("# source\n", encoding="utf-8")
            translation = root / "translated" / "de" / category / "installing.md"
            translation.parent.mkdir(parents=True, exist_ok=True)
            translation.write_text("# de\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=(
                r"translated/(?P<language>[^/]+)/"
                r"(?P<category>.+?/)(?P<component>installing)\.md"
            ),
            name_template="{{ component }}",
            base_file_template="{{ category }}{{ component }}.md",
            language_regex="^[^.]+$",
        )
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created = discovery.perform()[0]
        self.assertEqual(len(created), 2)
        slugs = {component.slug for _, component in created if component is not None}
        self.assertEqual(slugs, {"installing"})

    def test_existing_child_not_moved(self) -> None:
        discovery = self._discovery()
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            discovery.perform()
        child = Component.objects.get(
            linked_component=self.component,
            filemask="translated/*/players/path/to/file.md",
        )
        original_category = child.category_id
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            _, matched, _, _ = discovery.perform()
        child.refresh_from_db()
        self.assertEqual(len(matched), 1)
        self.assertEqual(child.category_id, original_category)

    def test_existing_child_does_not_create_categories(self) -> None:
        legacy_discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=(
                r"translated/(?P<language>[^/]+)/"
                r"(?P<path>players/(?:.+/)*)(?P<component>[^/]+)\.md"
            ),
            name_template="{{ component }}",
            base_file_template="{{ path }}{{ component }}.md",
            language_regex="^[^.]+$",
        )
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created = legacy_discovery.perform()[0]
        self.assertEqual(len(created), 1)
        child = created[0][1]
        assert child is not None
        self.assertEqual(child.category_id, self.component.category_id)

        category_count = Category.objects.count()
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, matched, _deleted, skipped = self._discovery().perform()

        self.assertEqual(created, [])
        self.assertEqual(skipped, [])
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0][1], child)
        self.assertEqual(Category.objects.count(), category_count)

    def test_failed_component_creation_does_not_create_categories(self) -> None:
        discovery = self._discovery()
        category_count = Category.objects.count()
        project_categories = Category.objects.filter(
            project=self.component.project
        ).count()
        players = pathlib.Path(self.component.project.full_path) / "players"

        with (
            patch.object(
                discovery,
                "create_component",
                side_effect=ValidationError("Invalid component"),
            ),
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
        ):
            created, _matched, _deleted, skipped = discovery.perform()

        self.assertEqual(created, [])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(Category.objects.count(), category_count)
        self.assertFalse(players.exists())

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            created, _matched, _deleted, skipped = discovery.perform()

        self.assertEqual(len(created), 1)
        self.assertEqual(skipped, [])
        self.assertEqual(
            Category.objects.filter(project=self.component.project).count(),
            project_categories + 3,
        )
        self.assertTrue((players / "path" / "to").is_dir())

    def test_failed_component_creation_keeps_existing_category_directory(
        self,
    ) -> None:
        discovery = self._discovery()
        players = pathlib.Path(self.component.project.full_path) / "players"
        players.mkdir()

        with (
            patch.object(
                discovery,
                "create_component",
                side_effect=ValidationError("Invalid component"),
            ),
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
        ):
            created, _matched, _deleted, skipped = discovery.perform()

        self.assertEqual(created, [])
        self.assertEqual(len(skipped), 1)
        self.assertFalse(
            Category.objects.filter(
                project=self.component.project, slug="players"
            ).exists()
        )
        self.assertTrue(players.is_dir())
        self.assertEqual(list(players.iterdir()), [])

    def test_failed_category_path_creation_leaves_partial_directory(self) -> None:
        discovery = self._discovery()
        players = pathlib.Path(self.component.project.full_path) / "players"
        players.mkdir()
        partial = players / "path" / "incomplete"
        original_create_path = Category.create_path

        def create_path(category: Category) -> bool:
            if category.slug == "path":
                partial.parent.mkdir(parents=True, exist_ok=True)
                partial.mkdir()
                message = "category path creation failed"
                raise OSError(message)
            return original_create_path(category)

        with (
            patch.object(
                Category, "create_path", autospec=True, side_effect=create_path
            ),
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.assertRaises(OSError),
        ):
            discovery.perform()

        self.assertFalse(
            Category.objects.filter(
                project=self.component.project, slug="players"
            ).exists()
        )
        self.assertTrue(players.is_dir())
        self.assertTrue(partial.is_dir())

    def test_required_license_uses_parent_license(self) -> None:
        project = self.component.project
        project.license = "MIT"
        project.inherit_license = False
        project.save(update_fields=["license", "inherit_license"])
        # blank is fixed when the model is imported, so mirror a process
        # started with LICENSE_REQUIRED enabled.
        # ruff: ignore[private-member-access]
        field = Category._meta.get_field("license")
        old_blank = field.blank
        field.blank = False
        try:
            with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
                created, _matched, _deleted, skipped = self._discovery().perform()
        finally:
            field.blank = old_blank

        self.assertEqual(skipped, [])
        self.assertEqual(len(created), 1)
        component = created[0][1]
        self.assertIsNotNone(component)
        assert component is not None
        category = component.category
        self.assertIsNotNone(category)
        assert category is not None
        self.assertEqual(category.license, "")
        self.assertTrue(category.inherit_license)
        self.assertEqual(category.effective_license, "MIT")

    @patch("weblate.trans.discovery.create_component.delay_on_commit")
    def test_background_category_respects_queued_component_slug(
        self, delay_on_commit: MagicMock
    ) -> None:
        root = pathlib.Path(self.component.full_path)
        for relative in (
            "guides/install.md",
            "translated/de/guides/install.md",
            "guides/install/intro.md",
            "translated/de/guides/install/intro.md",
        ):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# text\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=(
                r"translated/(?P<language>[^/]+)/"
                r"(?P<category>guides/(?:.*/)*)(?P<component>[^/]+)\.md"
            ),
            name_template="{{ component }}",
            base_file_template="{{ category }}{{ component }}.md",
            language_regex="^[^.]+$",
        )
        discovery.repository_paths = [
            "translated/de/guides/install.md",
            "guides/install.md",
            "translated/de/guides/install/intro.md",
            "guides/install/intro.md",
        ]

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            preview_created, _matched, _deleted, preview_skipped = discovery.perform(
                preview=True
            )
            created, _matched, _deleted, skipped = discovery.perform(background=True)

        self.assertEqual(
            [match["slug"] for match, _component in preview_created], ["install"]
        )
        self.assertEqual(preview_skipped[0][0]["slug"], "intro")
        self.assertEqual(len(created), 1)
        self.assertIsNone(created[0][1])
        self.assertEqual(delay_on_commit.call_count, 1)
        self.assertEqual(delay_on_commit.call_args.kwargs["slug"], "install")
        self.assertEqual(len(skipped), 1)
        self.assertIn("install", skipped[0][1])
        self.assertTrue(
            Category.objects.filter(
                project=self.component.project, slug="guides"
            ).exists()
        )
        self.assertFalse(
            Category.objects.filter(
                project=self.component.project, slug="install"
            ).exists()
        )

    @patch("weblate.trans.discovery.create_component.delay_on_commit")
    def test_background_creation_queues_after_commit(
        self, delay_on_commit: MagicMock
    ) -> None:
        discovery = self._discovery()
        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            discovery.perform(background=True)
        delay_on_commit.assert_called_once()
        self.assertIn("category_id", delay_on_commit.call_args.kwargs)

    @patch("weblate.trans.discovery.create_component.delay_on_commit")
    def test_background_validation_error_keeps_queued_slug_reservations(
        self, delay_on_commit: MagicMock
    ) -> None:
        root = pathlib.Path(self.component.full_path)
        for name in ("other", "extra"):
            source = root / "players/path/to" / f"{name}.md"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("# source\n", encoding="utf-8")
            translation = root / "translated/de/players/path/to" / f"{name}.md"
            translation.parent.mkdir(parents=True, exist_ok=True)
            translation.write_text("# de\n", encoding="utf-8")

        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="markdown",
            match=(
                r"translated/(?P<language>[^/]+)/"
                r"(?P<category>players/(?:.+/)*)(?P<component>[^/]+)\.md"
            ),
            name_template="shared",
            base_file_template="{{ category }}{{ component }}.md",
            language_regex="^[^.]+$",
        )
        original_create = discovery.create_component
        create_calls = 0

        def create_and_fail_second(*args: object, **kwargs: object) -> Component | None:
            nonlocal create_calls
            create_calls += 1
            if create_calls == 2:
                msg = "Invalid component"
                raise ValidationError(msg)
            return original_create(*args, **kwargs)

        with (
            patch.object(
                discovery, "create_component", side_effect=create_and_fail_second
            ),
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
        ):
            created, _matched, _deleted, skipped = discovery.perform(background=True)

        self.assertEqual(create_calls, 3)
        self.assertEqual(len(created), 2)
        self.assertEqual(len(skipped), 1)
        queued = [
            (call.kwargs["category_id"], call.kwargs["slug"])
            for call in delay_on_commit.call_args_list
        ]
        self.assertEqual(len(queued), 2)
        self.assertEqual(len(set(queued)), 2)
        self.assertEqual(
            {slug for _category_id, slug in queued}, {"shared", "shared-1"}
        )

    def test_preview_uses_existing_target_category_settings(self) -> None:
        project = self.component.project
        project.instructions = ""
        project.new_lang = "contact"
        project.inherit_new_lang = False
        project.save(update_fields=["instructions", "new_lang", "inherit_new_lang"])
        Component.objects.filter(pk=self.component.pk).update(inherit_new_lang=True)
        self.component.refresh_from_db()

        parent = Category.objects.create(
            name="players",
            slug="players",
            project=project,
            new_lang="url",
            inherit_new_lang=False,
        )

        def assert_preview_and_create_skip() -> None:
            discovery = self._discovery()
            category_count = Category.objects.count()
            with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
                preview_created, _matched, _deleted, preview_skipped = (
                    discovery.perform(preview=True)
                )
                created, _matched, _deleted, skipped = discovery.perform()
            self.assertEqual(preview_created, [])
            self.assertEqual(len(preview_skipped), 1)
            self.assertIn("instruction URL", preview_skipped[0][1])
            self.assertEqual(created, [])
            self.assertEqual(len(skipped), 1)
            self.assertIn("instruction URL", skipped[0][1])
            self.assertEqual(Category.objects.count(), category_count)

        # Partial path: only the ancestor exists.
        assert_preview_and_create_skip()

        for name in ("path", "to"):
            parent = Category.objects.create(
                name=name,
                slug=name,
                project=project,
                category=parent,
                inherit_new_lang=True,
            )
        # Full path: the target category already exists.
        assert_preview_and_create_skip()

    def test_reuses_category_created_by_concurrent_discovery(self) -> None:
        Category.objects.create(
            name="players",
            slug="players",
            project=self.component.project,
        )
        discovery = self._discovery()
        original_filter = Category.objects.filter
        original_identifiers = ComponentDiscovery._level_identifiers  # ruff: ignore[private-member-access]
        players_lookups = 0
        stale_identifiers = True

        def hide_walker_lookup(*args: object, **kwargs: object) -> QuerySet[Category]:
            nonlocal players_lookups
            queryset = original_filter(*args, **kwargs)
            if kwargs.get("slug") == "players" and kwargs.get("project") == (
                self.component.project
            ):
                players_lookups += 1
                if players_lookups == 2:
                    return queryset.none()
            return queryset

        def stale_identifiers_once(
            project: object, category_id: object
        ) -> tuple[set[str], set[str]]:
            nonlocal stale_identifiers
            if stale_identifiers:
                stale_identifiers = False
                return set(), set()
            return original_identifiers(project, category_id)

        with (
            patch.object(Category.objects, "filter", side_effect=hide_walker_lookup),
            patch.object(
                ComponentDiscovery,
                "_level_identifiers",
                side_effect=stale_identifiers_once,
            ),
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
        ):
            created, _matched, _deleted, skipped = discovery.perform()

        self.assertGreaterEqual(players_lookups, 2)
        self.assertEqual(skipped, [])
        self.assertEqual(len(created), 1)
        self.assertEqual(
            Category.objects.filter(
                project=self.component.project, slug="players"
            ).count(),
            1,
        )
        component = created[0][1]
        self.assertIsNotNone(component)
        assert component is not None
        self.assertEqual(component.category.slug, "to")  # type: ignore[union-attr]

    def test_category_creation_waits_for_repository_unlock(self) -> None:
        discovery = self._discovery()
        with (
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
            self.component.repository.lock,
        ):
            discovery.perform()
            self.assertFalse(
                Category.objects.filter(
                    project=self.component.project, slug="players"
                ).exists()
            )
        self.assertTrue(
            Category.objects.filter(
                project=self.component.project, slug="players"
            ).exists()
        )

    def test_deferred_discovery_error_does_not_escape_repository_lock(self) -> None:
        discovery = self._discovery()
        real_perform = ComponentDiscovery.perform

        def perform_raises_when_deferred(
            discovery_self: ComponentDiscovery, *args: object, **kwargs: object
        ) -> tuple[list, list, list, list]:
            if discovery_self._category_writes_deferred:  # ruff: ignore[private-member-access]
                msg = "deferred failed"
                raise RuntimeError(msg)
            return real_perform(discovery_self, *args, **kwargs)

        with (
            patch.object(ComponentDiscovery, "perform", autospec=True) as perform_mock,
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
            self.component.repository.lock,
        ):
            perform_mock.side_effect = perform_raises_when_deferred
            discovery.perform()

    @patch("weblate.trans.discovery.create_component.delay_on_commit")
    def test_deferred_discovery_rescans_new_match_after_unlock(
        self, delay_on_commit: MagicMock
    ) -> None:
        discovery = self._discovery()
        root = pathlib.Path(self.component.full_path)
        with (
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
            self.component.repository.lock,
        ):
            discovery.perform(background=True)
            second_source = root / "players/path/to/second.md"
            second_source.parent.mkdir(parents=True, exist_ok=True)
            second_source.write_text("# second source\n", encoding="utf-8")
            second_translation = root / "translated/de/players/path/to/second.md"
            second_translation.parent.mkdir(parents=True, exist_ok=True)
            second_translation.write_text("# de second\n", encoding="utf-8")

        self.assertEqual(delay_on_commit.call_count, 2)
        queued_slugs = {call.kwargs["slug"] for call in delay_on_commit.call_args_list}
        self.assertEqual(queued_slugs, {"file", "second"})

    def test_deferred_category_writes_wait_for_transaction_commit(self) -> None:
        discovery = self._discovery()
        original_tree_lock = Category.category_tree_lock
        tree_lock_calls = 0

        def track_tree_lock(project_id: int, *, using: str = "default") -> object:
            nonlocal tree_lock_calls
            tree_lock_calls += 1
            return original_tree_lock(project_id, using=using)

        with (
            patch.object(Category, "category_tree_lock", side_effect=track_tree_lock),
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            with self.component.repository.lock:
                discovery.perform()
            self.assertEqual(tree_lock_calls, 0)
        self.assertGreaterEqual(tree_lock_calls, 1)

    def test_deferred_discovery_leaves_addon_activity_pending(self) -> None:
        addon = DiscoveryAddon.create(
            acting_user=get_test_actor(self),
            component=self.component,
            configuration={**self._discovery().configuration, "remove": False},
            run=False,
        )
        with (
            override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES),
            self.captureOnCommitCallbacks(execute=True),
            self.component.repository.lock,
        ):
            execute_addon_event(
                addon.instance,
                self.component,
                self.component,
                AddonEvent.EVENT_POST_UPDATE,
                "post_update",
                (self.component, "", False, [], True),
            )
            activity = AddonActivityLog.objects.filter(addon=addon.instance).latest(
                "pk"
            )
            self.assertEqual(activity.status, AddonActivityLog.Status.PENDING)

        activity.refresh_from_db()
        self.assertEqual(activity.status, AddonActivityLog.Status.SUCCESS)


class DetectedDiscoveryPresetTest(SimpleTestCase):
    @staticmethod
    def make_discovery_result(
        *,
        name: str = "",
        filemask: str = "",
        template: str = "",
        file_format: str = "",
        intermediate: str = "",
        new_base: str = "",
        language_regex: str = "",
    ) -> DiscoveryResult:
        data: dict[str, object] = {}
        if name:
            data["name"] = name
        if filemask:
            data["filemask"] = filemask
        if template:
            data["template"] = template
        if file_format:
            data["file_format"] = file_format
        if intermediate:
            data["intermediate"] = intermediate
        if new_base:
            data["new_base"] = new_base
        if language_regex:
            data["language_regex"] = language_regex

        result = DiscoveryResult(cast("ResultDict", data))
        result.meta = {"priority": 1000, "origin": None}
        return result

    def test_exclusion_form_validation(self) -> None:
        for exclude, error in (
            ("foo\n\n[", "Line 3"),
            ("foo\n" * (MAX_DISCOVERY_EXCLUSIONS + 1), "at most"),
        ):
            with self.subTest(exclude=exclude):
                form = DiscoveryForm(
                    None,
                    MagicMock(documentation_build=True),
                    data={
                        "discovery_method": "format",
                        "file_format": "po",
                        "name_template": "{{ path }}",
                        "exclude": exclude,
                    },
                )
                self.assertIn(error, form.errors["exclude"][0])

    def test_nested_format_and_regex_presets(self) -> None:
        sources = [
            "core/one/src/main/resources/XWiki/EditTranslations",
            "core/two/ui/src/main/resources/Panels/Translations",
            "distribution/tour/src/main/resources/Tour/Code/Translations",
        ]
        other = "core/two/ui/src/main/resources/Panels/EditTranslations.xml"
        results = DiscoveryResults(
            [
                self.make_discovery_result(
                    file_format="xwiki-page-properties",
                    filemask=stem + ".*.xml",
                    template=stem + ".xml",
                    new_base=stem + ".xml",
                )
                for stem in sources
            ]
        )
        with tempfile.TemporaryDirectory() as tempdir:
            component = self.make_mock_component()
            component.full_path = tempdir
            root = pathlib.Path(tempdir)
            for stem in sources:
                path = root / (stem + ".xml")
                path.parent.mkdir(parents=True)
                path.touch()
            (root / other).touch()
            (root / (sources[0] + ".cs.xml")).touch()
            with patch("weblate.trans.discovery.discover", return_value=results):
                detected = get_component_detected_discovery_presets(component)
            self.assertFalse(detected.truncated)
            by_format, by_regex = detected.presets
            self.assertEqual(by_format["values"]["discovery_method"], "format")
            self.assertTrue(by_regex["reusable"])
            self.assertEqual(by_regex["values"]["exclude"], other.replace(".", r"\."))
            for preset in (by_format, by_regex):
                form = DiscoveryForm(
                    None, MagicMock(documentation_build=True), data=preset["values"]
                )
                self.assertTrue(form.is_valid(), form.errors)
                discovery = ComponentDiscovery(
                    component, **ComponentDiscovery.extract_kwargs(form.cleaned_data)
                )
                with patch("weblate.trans.discovery.discover", return_value=results):
                    matches = discovery.matched_components
                self.assertEqual(set(matches), {stem + ".*.xml" for stem in sources})
                self.assertEqual(
                    len({m["name"] for m in matches.values()}), len(sources)
                )
                self.assertEqual(matches[sources[0] + ".*.xml"]["languages"], {"cs"})
                self.assertEqual(matches[sources[1] + ".*.xml"]["files"], set())
            future = root / "core/new/src/main/resources/Test/NewTranslations.xml"
            future.parent.mkdir(parents=True)
            future.touch()
            discovery = ComponentDiscovery(
                component, **ComponentDiscovery.extract_kwargs(by_regex["values"])
            )
            self.assertIn(
                "core/new/src/main/resources/Test/NewTranslations.*.xml",
                discovery.matched_components,
            )

    def test_nested_preset_falls_back_to_exact_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            component = self.make_mock_component()
            component.full_path = tempdir
            results = DiscoveryResults()
            for index in range(15):
                stem = f"module{index}/resources/Test{index}Translations"
                source = pathlib.Path(tempdir, stem + ".xml")
                source.parent.mkdir(parents=True)
                source.touch()
                if index < 2:
                    results.append(
                        self.make_discovery_result(
                            file_format="xwiki-page-properties",
                            filemask=stem + ".*.xml",
                            template=stem + ".xml",
                        )
                    )
            with patch("weblate.trans.discovery.discover", return_value=results):
                detected = get_component_detected_discovery_presets(component)
            _, exact = detected.presets
            self.assertFalse(exact["reusable"])
            self.assertNotIn("exclude", exact["values"])
            self.assertEqual(exact["source_count"], 2)

    def test_format_filters_and_template_variables(self) -> None:
        results = DiscoveryResults(
            [
                self.make_discovery_result(
                    file_format="po", filemask="app/*.po", new_base="app/source.pot"
                ),
                self.make_discovery_result(file_format="po", filemask="test/*.po"),
                self.make_discovery_result(file_format="po", filemask="app/other/*.po"),
                self.make_discovery_result(file_format="json", filemask="app/*.json"),
            ]
        )
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch("weblate.trans.discovery.discover", return_value=results),
        ):
            discovery = ComponentDiscovery(
                self.make_mock_component(),
                path=tempdir,
                discovery_method="format",
                file_format="po",
                include="app/.*",
                exclude=r"app/other/\*\.po",
                name_template="{{ directory }} {{ filename }} {{ stem }} {{ path }}",
            )
            self.assertEqual(set(discovery.matched_components), {"app/*.po"})
            self.assertEqual(
                discovery.matched_components["app/*.po"]["name"],
                "app source.pot source app/source.pot",
            )

    def test_source_preset_matches_nested_and_future_modules(self) -> None:
        results = [
            self.make_discovery_result(
                file_format="properties",
                filemask=f"modules/{module}/i18n/messages_*.properties",
                template=f"modules/{module}/i18n/messages.properties",
            )
            for module in ("first", "nested/second")
        ]
        (preset,) = get_detected_discovery_presets_from_results(results)
        self.assertTrue(preset.get("reusable"))
        form = DiscoveryForm(
            None, MagicMock(documentation_build=True), data=preset["values"]
        )
        self.assertTrue(form.is_valid(), form.errors)

        with tempfile.TemporaryDirectory() as tempdir:
            root = pathlib.Path(tempdir)
            for module in ("first", "nested/second", "deeper/nested/future"):
                base = root / "modules" / module / "i18n/messages.properties"
                base.parent.mkdir(parents=True)
                base.touch()
            first = "modules/first/i18n/messages_cs.properties"
            (root / first).touch()
            discovery = ComponentDiscovery.for_repository_import(
                path=tempdir, **ComponentDiscovery.extract_kwargs(preset["values"])
            )
            future = "modules/deeper/nested/future/i18n/messages_*.properties"
            first_mask = "modules/first/i18n/messages_*.properties"
            # Unrelated paths must not consume the per-mask comparison budget.
            with patch("weblate.trans.discovery.MAX_DISCOVERY_COMPARISONS", 4):
                matches = discovery.matched_components
            self.assertFalse(discovery.limit_exceeded, discovery.errors)
            self.assertEqual(len(matches), 3)
            self.assertEqual(matches[future]["name"], "future")
            self.assertEqual(matches[future]["files_langs"], ())
            self.assertEqual(matches[first_mask]["files_langs"], ((first, "cs"),))

    def test_source_presets_pin_paths_when_formats_share_filename_convention(
        self,
    ) -> None:
        layouts = {
            "json": ("modules/first", "modules/nested/second"),
            "json-nested": ("modules/third", "modules/nested/fourth"),
        }
        results = [
            self.make_discovery_result(
                file_format=file_format,
                filemask=f"{module}/i18n/messages.*.json",
                template=f"{module}/i18n/messages.json",
                new_base=f"{module}/i18n/messages.json",
            )
            for file_format, modules in layouts.items()
            for module in modules
        ]
        presets = get_detected_discovery_presets_from_results(results)
        self.assertEqual(len(presets), 2)

        with tempfile.TemporaryDirectory() as tempdir:
            root = pathlib.Path(tempdir)
            for module in (*layouts["json"], *layouts["json-nested"], "modules/new"):
                base = root / module / "i18n/messages.json"
                base.parent.mkdir(parents=True)
                base.touch()
            for preset in presets:
                self.assertFalse(preset.get("reusable"))
                values = preset["values"]
                form = DiscoveryForm(
                    None, MagicMock(documentation_build=True), data=values
                )
                self.assertTrue(form.is_valid(), form.errors)
                discovery = ComponentDiscovery.for_repository_import(
                    path=tempdir, **ComponentDiscovery.extract_kwargs(values)
                )
                self.assertEqual(
                    set(discovery.matched_components),
                    {
                        f"{module}/i18n/messages.*.json"
                        for module in layouts[values["file_format"]]
                    },
                )
                for mask, match in discovery.matched_components.items():
                    expected_base = mask.replace(".*.json", ".json")
                    self.assertEqual(match["base_file"], expected_base)
                    self.assertEqual(match["new_base"], expected_base)

    def test_source_preset_skips_conflicting_source_layouts(self) -> None:
        results = [
            self.make_discovery_result(
                file_format="properties",
                filemask=f"modules/{module}/i18n/messages_*.properties",
                template=f"modules/{module}/i18n/messages.properties",
            )
            for module in ("first", "nested/second")
        ]
        conflicting = self.make_discovery_result(
            file_format="properties",
            filemask="modules/conflict/i18n/messages-*.properties",
            template="modules/conflict/i18n/messages.properties",
        )
        ambiguous = self.make_discovery_result(
            file_format="properties",
            filemask="modules/conflict/i18n/messages_*.properties",
            template="modules/conflict/i18n/messages.properties",
        )
        for extra in ([conflicting], [conflicting, ambiguous]):
            with self.subTest(extra=extra):
                (preset,) = [
                    preset
                    for preset in get_detected_discovery_presets_from_results(
                        [*results, *extra]
                    )
                    if "source_count" in preset
                ]
                self.assertFalse(preset.get("reusable"))
                self.assertEqual(
                    preset["examples"],
                    (
                        "modules/first/i18n/messages.properties",
                        "modules/nested/second/i18n/messages.properties",
                    ),
                )

    def test_exact_source_presets_batch_long_patterns(self) -> None:
        results = [
            self.make_discovery_result(
                file_format="markdown",
                filemask=f"docs/{index:02d}-{'m' * 170}_*.md",
                template=f"docs/{index:02d}-{'m' * 170}.md",
            )
            for index in range(50)
        ]
        presets = get_detected_discovery_presets_from_results(results)
        self.assertGreater(len(presets), 1)
        self.assertEqual(sum(preset.get("source_count", 0) for preset in presets), 50)
        for preset in presets:
            form = DiscoveryForm(
                None, MagicMock(documentation_build=True), data=preset["values"]
            )
            self.assertTrue(form.is_valid(), form.errors)

    def test_detected_presets_deduplicate_discovery_results(self) -> None:
        first = self.make_discovery_result(
            file_format="aresource",
            filemask="android/values-*/strings.xml",
            template="android/values/strings.xml",
        )
        second = self.make_discovery_result(
            file_format="aresource",
            filemask="android-not-synced/values-*/strings.xml",
            template="android-not-synced/values/strings.xml",
        )

        with patch("weblate.utils.bulk_regex.RegexSession._start") as start_worker:
            presets = get_detected_discovery_presets_from_results(
                [first, first.copy(), second, second.copy()]
            )
            (preset,) = presets
            self.assertEqual(
                DiscoveryForm.render_detected_ui_examples(preset),
                ("*/values-*/strings.xml",),
            )
            self.assertEqual(
                DiscoveryForm.render_preset_template_label(
                    preset["values"]["base_file_template"]
                ),
                "*/values/strings.xml",
            )
        start_worker.assert_not_called()

        self.assertEqual(len(presets), 1)
        self.assertEqual(
            presets[0]["values"]["match"],
            r"(?P<component>[^/]*)/values\-(?P<language>[^/.]*)/strings\.xml",
        )
        self.assertEqual(
            presets[0]["values"]["base_file_template"],
            "{{ component }}/values/strings.xml",
        )

    def test_editable_discovery_match_uses_preflight(self) -> None:
        match = r"translations/(?P<component>[^/]+)/(?P<language>[^/]+)\.po"
        with patch("weblate.utils.regex._check_compile") as preflight:
            ComponentDiscovery.for_repository_import(
                path=".",
                file_format="po",
                match=match,
                name_template="{{ component }}",
                user=MagicMock(),
            )
        preflight.assert_called_once_with(f"^{match}$", 0)

    def test_detected_presets_bound_large_compatible_group(self) -> None:
        results = [
            self.make_discovery_result(
                file_format="po", filemask=f"component-{index:04d}/*.po"
            )
            for index in range(4096)
        ]
        with patch(
            "weblate.trans.discovery.build_detected_discovery_preset",
            return_value=None,
        ) as build:
            detected = detect_discovery_presets_from_results(results)

        self.assertEqual(build.call_count, 8128)
        self.assertLess(build.call_count, MAX_PRESET_COMPARISONS)
        self.assertEqual(detected.presets, [])
        self.assertTrue(detected.truncated)

    def test_detected_presets_share_comparison_budget_across_groups(self) -> None:
        results = [
            self.make_discovery_result(
                file_format="po", filemask=f"{group}/{group}/component-{index:03d}/*.po"
            )
            for group in ("early", "late")
            for index in range(128)
        ]
        with patch(
            "weblate.trans.discovery.build_detected_discovery_preset",
            return_value=None,
        ) as build:
            detected = detect_discovery_presets_from_results(results)

        self.assertEqual(build.call_count, MAX_PRESET_COMPARISONS)
        self.assertTrue(detected.truncated)
        first_groups = {
            call_args.args[0]["filemask"].split("/", 1)[0]
            for call_args in build.call_args_list[:2]
        }
        self.assertEqual(first_groups, {"early", "late"})

    def test_detected_presets_warn_when_mask_is_too_long(self) -> None:
        detected = detect_discovery_presets_from_results(
            [
                self.make_discovery_result(
                    file_format="po", filemask=f"{'long' * 128}/*.po"
                )
            ]
        )

        self.assertEqual(detected.presets, [])
        self.assertTrue(detected.truncated)

    def test_detected_presets_limit_output(self) -> None:
        results = [
            self.make_discovery_result(
                file_format="po", filemask=f"component-{index:03d}/*.po"
            )
            for index in range(12)
        ]
        example = build_detected_discovery_preset(results[0], results[1])
        self.assertIsNotNone(example)
        if example is None:
            self.fail("Expected a detected preset")

        def build_unique(
            first: DiscoveryResult, second: DiscoveryResult
        ) -> DetectedDiscoveryPreset:
            return {
                "examples": (first["filemask"], second["filemask"]),
                "values": {
                    **example["values"],
                    "match": f"{first['filemask']}:{second['filemask']}",
                },
            }

        with patch(
            "weblate.trans.discovery.build_detected_discovery_preset",
            side_effect=build_unique,
        ):
            detected = detect_discovery_presets_from_results(results)

        self.assertEqual(len(detected.presets), MAX_DETECTED_PRESETS)
        self.assertTrue(detected.truncated)

    def test_detected_presets_preserve_language_regex(self) -> None:
        first = self.make_discovery_result(
            file_format="po",
            filemask="django/conf/locale/*/LC_MESSAGES/messages.po",
            new_base="django/conf/locale/en/LC_MESSAGES/messages.po",
            language_regex="^(?!en$).+$",
        )
        second = self.make_discovery_result(
            file_format="po",
            filemask="djangojs/conf/locale/*/LC_MESSAGES/messages.po",
            new_base="djangojs/conf/locale/en/LC_MESSAGES/messages.po",
            language_regex="^(?!en$).+$",
        )

        presets = get_detected_discovery_presets_from_results([first, second])

        self.assertEqual(len(presets), 1)
        self.assertEqual(presets[0]["values"]["language_regex"], "^(?!en$).+$")

    def test_detected_presets_do_not_combine_different_language_regexes(self) -> None:
        first = self.make_discovery_result(
            file_format="po",
            filemask="django/conf/locale/*/LC_MESSAGES/messages.po",
            new_base="django/conf/locale/en/LC_MESSAGES/messages.po",
            language_regex="^(?!en$).+$",
        )
        second = self.make_discovery_result(
            file_format="po",
            filemask="djangojs/conf/locale/*/LC_MESSAGES/messages.po",
            new_base="djangojs/conf/locale/en_GB/LC_MESSAGES/messages.po",
            language_regex="^(?!en_GB$).+$",
        )

        presets = get_detected_discovery_presets_from_results([first, second])

        self.assertEqual(presets, [])

    def test_detected_presets_keep_filename_suffix_from_translation_finder_cases(
        self,
    ) -> None:
        first = self.make_discovery_result(
            file_format="po",
            filemask="translations/manual/*/regexp.po",
            new_base="translations/manual/regexp.pot",
        )
        second = self.make_discovery_result(
            file_format="po",
            filemask="translations/manual/*/regexp_quick_reference.po",
            new_base="translations/manual/regexp_quick_reference.pot",
        )

        presets = get_detected_discovery_presets_from_results([first, second])

        self.assertEqual(len(presets), 1)
        self.assertEqual(
            presets[0]["values"]["match"],
            r"translations/manual/(?P<language>[^/.]*)/(?P<component>[^/]*)\.po",
        )
        self.assertEqual(
            presets[0]["values"]["new_base_template"],
            "translations/manual/{{ component }}.pot",
        )

    def test_detected_presets_cover_docs_filename_language_example(self) -> None:
        first = self.make_discovery_result(
            file_format="markdown",
            filemask="docs/news_*.md",
        )
        second = self.make_discovery_result(
            file_format="markdown",
            filemask="docs/guide_*.md",
        )

        presets = get_detected_discovery_presets_from_results([first, second])

        self.assertEqual(len(presets), 1)
        self.assertEqual(
            presets[0]["values"]["match"],
            r"docs/(?P<component>[^/]*)_(?P<language>[^/.]*)\.md",
        )
        self.assertEqual(
            presets[0]["values"]["name_template"],
            "{{ component }}",
        )

    def test_detected_presets_cover_translation_finder_locales_examples(self) -> None:
        first = self.make_discovery_result(
            file_format="po",
            filemask="locales/*/messages.po",
            new_base="locales/messages.pot",
        )
        second = self.make_discovery_result(
            file_format="po",
            filemask="locales/*/other.po",
            new_base="locales/other.pot",
        )

        presets = get_detected_discovery_presets_from_results([first, second])

        self.assertEqual(len(presets), 1)
        self.assertEqual(
            presets[0]["values"]["match"],
            r"locales/(?P<language>[^/.]*)/(?P<component>[^/]*)\.po",
        )
        self.assertEqual(
            presets[0]["values"]["new_base_template"],
            "locales/{{ component }}.pot",
        )

    def test_detected_presets_skip_ambiguous_generic_and_variant_pairs(self) -> None:
        first = self.make_discovery_result(
            file_format="csv",
            filemask="weblate/trans/tests/data/*.csv",
        )
        second = self.make_discovery_result(
            file_format="csv",
            filemask="weblate/trans/tests/data/*-mono.csv",
        )

        preset = build_detected_discovery_preset(first, second)

        self.assertIsNone(preset)

    def test_detected_presets_trim_common_word_fragments_to_separators(self) -> None:
        first = self.make_discovery_result(
            file_format="po",
            filemask="weblate/trans/tests/data/*-simple.po",
            new_base="weblate/trans/tests/data/hello-charset.pot",
        )
        second = self.make_discovery_result(
            file_format="po",
            filemask="weblate/trans/tests/data/*-three.po",
            new_base="weblate/trans/tests/data/hello-charset.pot",
        )

        preset = build_detected_discovery_preset(first, second)

        self.assertIsNotNone(preset)
        if preset is None:
            self.fail("Expected a detected preset")
        self.assertEqual(
            preset["values"]["match"],
            r"weblate/trans/tests/data/(?P<language>[^/.]*)\-(?P<component>[^/]*)\.po",
        )

    def test_detected_presets_skip_dot_suffix_variants_in_same_segment(self) -> None:
        first = self.make_discovery_result(
            file_format="ini",
            filemask="weblate/trans/tests/data/*.ini",
        )
        second = self.make_discovery_result(
            file_format="ini",
            filemask="weblate/trans/tests/data/*.joomla.ini",
        )

        preset = build_detected_discovery_preset(first, second)

        self.assertIsNone(preset)

    def test_component_detected_presets_fallback_to_eager_scan(self) -> None:
        component = self.make_mock_component()
        discovered = [
            self.make_discovery_result(
                file_format="aresource",
                filemask="android/values-*/strings.xml",
                template="android/values/strings.xml",
            ),
            self.make_discovery_result(
                file_format="aresource",
                filemask="android-not-synced/values-*/strings.xml",
                template="android-not-synced/values/strings.xml",
            ),
        ]

        with patch(
            "weblate.trans.discovery.discover",
            side_effect=[DiscoveryResults(), DiscoveryResults(discovered)],
        ) as mocked:
            presets = get_component_detected_discovery_presets(component)

        self.assertEqual(len(presets.presets), 1)
        self.assertEqual(presets.presets[0]["values"]["file_format"], "aresource")
        self.assertFalse(presets.truncated)
        self.assertEqual(
            mocked.call_args_list,
            [
                call(
                    component.full_path,
                    source_language=component.source_language.code,
                ),
                call(
                    component.full_path,
                    source_language=component.source_language.code,
                    eager=True,
                    hint=component.filemask,
                ),
            ],
        )

    def test_component_detected_presets_preserve_truncation(self) -> None:
        component = self.make_mock_component()
        results = [
            self.make_discovery_result(file_format="po", filemask="first/*.po"),
            self.make_discovery_result(file_format="po", filemask="second/*.po"),
        ]
        truncated = (DiscoveryLimit.RESULTS,)
        for scans in (
            [DiscoveryResults(results, limit_reasons=truncated)],
            [
                DiscoveryResults(limit_reasons=truncated),
                DiscoveryResults(results),
            ],
            [
                DiscoveryResults(),
                DiscoveryResults(results, limit_reasons=truncated),
            ],
            [DiscoveryResults(limit_reasons=truncated), DiscoveryResults()],
        ):
            with (
                self.subTest(scans=scans),
                patch("weblate.trans.discovery.discover", side_effect=scans) as mocked,
            ):
                detected = get_component_detected_discovery_presets(component)
                self.assertTrue(detected.truncated)
                self.assertEqual(bool(detected.presets), bool(scans[-1]))
                self.assertEqual(mocked.call_count, len(scans))

    def test_detected_preset_key_matches_builtin_equivalent_po_layout(self) -> None:
        first = self.make_discovery_result(
            file_format="po",
            filemask="*/application.po",
        )
        second = self.make_discovery_result(
            file_format="po",
            filemask="*/other.po",
        )

        presets = get_detected_discovery_presets_from_results([first, second])

        self.assertEqual(len(presets), 1)
        self.assertEqual(
            get_detected_discovery_preset_values_key(presets[0]["values"]),
            get_detected_discovery_preset_values_key(
                DiscoveryForm.PRESETS[DiscoveryForm.PRESET_FOLDER_PER_LANGUAGE]
            ),
        )

    @staticmethod
    def make_mock_component():
        class MockSourceLanguage:
            code = "en"

        class MockProject:
            pass

        class MockComponent:
            full_path = "mock-component"
            filemask = "po/*.po"
            source_language = MockSourceLanguage()
            project = MockProject()

        return MockComponent()
