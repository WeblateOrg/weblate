# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for glossary manipulations."""

from __future__ import annotations

import csv
import json
import os
from copy import deepcopy
from io import BytesIO, StringIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, PropertyMock, patch

from celery.exceptions import Retry
from django.core.cache import cache
from django.db import transaction
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse
from django.utils.translation import override as translation_override
from lxml import etree

from weblate.auth.models import Group, Role
from weblate.checks.glossary import GlossaryCheck
from weblate.checks.parser import MAX_FLAG_SEPARATORS
from weblate.formats.ttkit import TBXFormat, TBXUnit
from weblate.glossary.models import (
    GlossaryTermProposal,
    fetch_glossary_terms,
    get_glossary_terms,
    get_glossary_tsv,
    get_glossary_tuples,
)
from weblate.glossary.tasks import (
    cleanup_stale_glossaries,
    get_stale_glossary_translations,
    sync_glossary_languages,
    sync_terminology,
)
from weblate.lang.models import Language
from weblate.machinery.llm import BaseLLMTranslation
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.base import AlertSeverity
from weblate.trans.alerts.config import (
    GlossaryStringManagementDisabled,
    RestrictedGlossary,
)
from weblate.trans.alerts.registry import update_alerts
from weblate.trans.backups import ProjectBackup
from weblate.trans.forms import ContextForm, UnitFlagsForm
from weblate.trans.models import (
    Component,
    PendingUnitChange,
    Project,
    Unit,
    WorkflowSetting,
)
from weblate.trans.tasks import component_after_save
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.trans.tests.utils import get_test_file
from weblate.trans.util import join_plural
from weblate.trans.validators import MAX_NEW_TEXT_LENGTH
from weblate.utils.change_origin import acting_user_context
from weblate.utils.files import remove_tree
from weblate.utils.hash import calculate_hash
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.state import STATE_EMPTY, STATE_READONLY, STATE_TRANSLATED
from weblate.utils.xml import PARSER
from weblate.vcs.base import LocalRepositoryInitializationConflictError
from weblate.vcs.git import LocalRepository

if TYPE_CHECKING:
    from weblate.trans.models import Translation

TEST_TBX = get_test_file("terms.tbx")
TEST_CSV = get_test_file("terms.csv")
TEST_CSV_HEADER = get_test_file("terms-header.csv")
TEST_PO = get_test_file("terms.po")

LONG = """

<div><b>Game Settings</b> can be found by pressing your device's
Menu Button.</div>

<p>________________</p>
<h1>Interface Icons</h1>

<div><b>The Chest</b><img alt=chest src=chest.png /></div>
<p>Quickslots [Long press the pouches inside to assign items for instant
use]</p>

<div><b>The Hero</b><img alt=hero src=char_hero.png /></div>
<p>Menu [Overview, Quests, Skills &amp; Inventory *]</p>
<p>* (While in inventory, press an item for information &amp; long press for
more options)</p>

<div><b>The Enemy</b><img alt=monster src=monster.png /></div>
<p>Information [Appears during Combat]</p>



<p>________________</p>
<h1>Combat</h1>

<p>Actions taken during battle cost AP...</p>

<div><b>Attacking</b> - [3AP] *</div>
<img alt=attacking src=doubleattackexample.png />
<p>* (Equipping Gear &amp; Using Items may alter AP &amp; usage cost)</p>

<div><b>Using Items</b> - [5AP]</div>
<div><b>Fleeing</b> - [6AP]</div>



<p>________________</p>
<h1>Advanced Combat</h1>

<div>During Combat, long press a tile adjacent to the Hero...</div>

<div><b>To Flee</b></div>
<p>(chosen tile is highlighted - Attack Button changes to Move)</p>
<img alt=flee src=flee_example.png />
<p>[flee mode activated - Long press enemy to re-enter combat]</p>

<div><b>To Change Targets</b></div>
<p>(the red target highlight shifts between enemies)</p>
<p>[the target has been changed]</p>

"""


def unit_sources_and_positions(units):
    return {(unit.source, unit.glossary_positions) for unit in units}


def tbx_source_contexts(filename: str) -> list[tuple[str, str | None]]:
    """Return stored TBX source terms grouped by termEntry id."""
    root = etree.parse(filename, PARSER).getroot()
    xml_lang = "{http://www.w3.org/XML/1998/namespace}lang"
    result = []
    for term_entry in root.findall(".//termEntry"):
        context = term_entry.get("id") or ""
        source = None
        for lang_set in term_entry.findall("langSet"):
            if lang_set.get(xml_lang) != "en":
                continue
            term = lang_set.find(".//term")
            if term is not None:
                source = term.text
                break
        result.append((context, source))
    return result


def duplicate_tbx_source_term(filename: str, source: str) -> None:
    tree = etree.parse(filename, PARSER)
    root = tree.getroot()
    body = root.find("./text/body")
    if body is None:
        msg = "TBX body is missing"
        raise AssertionError(msg)
    xml_lang = "{http://www.w3.org/XML/1998/namespace}lang"
    snippet = None
    for term_entry in body.findall("termEntry"):
        for lang_set in term_entry.findall("langSet"):
            term = lang_set.find(".//term")
            if (
                lang_set.get(xml_lang) == "en"
                and term is not None
                and term.text == source
            ):
                snippet = term_entry
                break
        if snippet is not None:
            break
    if snippet is None:
        msg = f"{source} term is missing"
        raise AssertionError(msg)
    for _unused in range(2):
        body.insert(0, deepcopy(snippet))
    tree.write(filename, encoding="utf-8", xml_declaration=True)


class GlossaryTest(ReusableViewTestCase):
    """Testing of glossary manipulations."""

    CREATE_GLOSSARIES: bool = True

    def setUp(self) -> None:
        super().setUp()
        self.glossary_component = self.project.glossaries[0]
        self.glossary = self.glossary_component.translation_set.get(
            language=self.get_translation().language
        )

    def test_sync_languages_initializes_local_repository(self) -> None:
        component = self.glossary_component
        language = self.get_translation().language
        component.translation_set.filter(language=language).delete()
        remove_tree(component.full_path)

        with acting_user_context(self.user):
            sync_glossary_languages(component.pk, component)

        translation = component.translation_set.get(language=language)
        filename = Path(component.full_path, translation.filename)
        self.assertTrue(component.repository.is_valid())
        self.assertTrue(filename.is_file())
        content = filename.read_bytes()
        revision = component.repository.get_last_revision()

        git_dir = os.path.join(component.full_path, ".git")
        exists = os.path.exists

        def stale_exists(path: str) -> bool:
            return path != git_dir and exists(path)

        # The kernel still reports EEXIST even when this client cannot see .git.
        with (
            patch.object(os.path, "exists", side_effect=stale_exists),
            patch.object(
                LocalRepository,
                "has_initialized_checkout",
                wraps=LocalRepository.has_initialized_checkout,
            ) as probe,
            acting_user_context(self.user),
        ):
            self.run_glossary_after_save()

        probe.assert_called_once_with(component.full_path)
        self.assertEqual(filename.read_bytes(), content)
        self.assertEqual(component.repository.get_last_revision(), revision)
        self.assertFalse(component.repository.needs_commit())

    def run_glossary_after_save(self, *, retries: int = 0) -> None:
        component_after_save.apply(
            args=(self.glossary_component.pk,),
            kwargs={
                "changed_git": True,
                "changed_setup": True,
                "changed_template": False,
                "changed_variant": False,
                "changed_enforced_checks": False,
                "skip_push": True,
                "create": True,
            },
            retries=retries,
            throw=True,
        )

    def test_after_save_retries_when_local_checkout_is_not_yet_visible(self) -> None:
        component = self.glossary_component
        revision = component.repository.get_last_revision()
        git_dir = os.path.join(component.full_path, ".git")
        exists = os.path.exists
        visible = False

        def stale_exists(path: str) -> bool:
            return (visible or path != git_dir) and exists(path)

        with (
            patch.object(os.path, "exists", side_effect=stale_exists),
            patch.object(
                LocalRepository, "has_initialized_checkout", return_value=False
            ) as probe,
            acting_user_context(self.user),
        ):
            with self.assertRaises(Retry):
                self.run_glossary_after_save()
            visible = True
            self.run_glossary_after_save(retries=1)

        probe.assert_called_once_with(component.full_path)
        self.assertEqual(component.repository.get_last_revision(), revision)

    def test_after_save_preserves_uninitialized_directory_at_retry_limit(self) -> None:
        root = Path(self.glossary_component.full_path)
        remove_tree(root)
        root.mkdir()
        sentinel = root / "working-file"
        sentinel.write_bytes(b"preserve")
        max_retries = component_after_save.max_retries
        if max_retries is None:
            self.fail("Expected a bounded retry policy.")

        with (
            acting_user_context(self.user),
            self.assertRaises(LocalRepositoryInitializationConflictError),
        ):
            self.run_glossary_after_save(retries=max_retries)

        self.assertEqual(sentinel.read_bytes(), b"preserve")
        self.assertFalse((root / ".git").exists())

    def test_add_language_initializes_local_repository(self) -> None:
        component = self.glossary_component
        language = self.get_translation().language
        component.translation_set.filter(language=language).delete()
        remove_tree(component.full_path)

        with acting_user_context(self.user):
            translation = component.add_new_language(language, None)

        if translation is None:
            self.fail("Expected the new glossary translation to be created.")
        self.assertTrue(component.repository.is_valid())
        self.assertTrue(Path(component.full_path, translation.filename).is_file())
        self.assertFalse(component.repository.needs_commit())

    def test_configure_local_repository_rechecks_after_lock(self) -> None:
        component = self.glossary_component
        remove_tree(component.full_path)
        original_enter = type(component.repository.lock).__enter__
        initialized = False

        def enter_after_initialization(lock) -> None:
            nonlocal initialized
            if not initialized:
                initialized = True
                # Another initializer completes before this caller gets its lock.
                with patch.object(type(lock), "__enter__", original_enter):
                    component.configure_repo(pull=False)
                Path(component.full_path, "sentinel").write_bytes(b"preserve")
            original_enter(lock)

        with patch.object(
            type(component.repository.lock), "__enter__", enter_after_initialization
        ):
            component.configure_repo(pull=False)

        self.assertEqual(
            Path(component.full_path, "sentinel").read_bytes(), b"preserve"
        )
        self.assertTrue(component.repository.is_valid())

    def import_file(self, filename, **kwargs):
        with open(filename, "rb") as handle:
            params = {"file": handle, "method": "add"}
            params.update(kwargs)
            return self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                params,
            )

    def add_term(
        self, source, target, context="", extra_flags="", target_flags=""
    ) -> None:
        id_hash = calculate_hash(source, context)
        source_unit = self.glossary_component.source_translation.unit_set.create(
            source=source,
            target=source,
            context=context,
            id_hash=id_hash,
            position=1,
            state=STATE_TRANSLATED,
            extra_flags=extra_flags,
        )
        self.glossary.unit_set.create(
            source=source,
            target=target,
            context=context,
            source_unit=source_unit,
            id_hash=id_hash,
            position=1,
            state=STATE_TRANSLATED,
            extra_flags=target_flags,
        )
        self.glossary.invalidate_cache()

    def test_restricted_glossary_is_inactive(self) -> None:
        edited = self.get_unit()
        self.add_term(edited.source, "Confidential term")

        self.assertEqual(len(get_glossary_terms(edited)), 1)
        self.assertIn("Confidential term", get_glossary_tsv(edited.translation))
        old_tsv_key = self.project.get_glossary_tsv_cache_key(
            edited.effective_source_language, edited.translation.language
        )
        self.assertIn(self.glossary_component, self.project.glossaries)
        self.assertIn(self.glossary_component, self.project.all_glossaries)

        self.enterContext(acting_user_context(self.user))
        self.glossary_component.restricted = True
        with self.captureOnCommitCallbacks(execute=True):
            self.glossary_component.save(update_fields=["restricted"])

        edited.glossary_terms = None
        new_tsv_key = self.project.get_glossary_tsv_cache_key(
            edited.effective_source_language, edited.translation.language
        )
        self.assertNotEqual(new_tsv_key, old_tsv_key)
        cache.set(old_tsv_key, "Confidential term", 3600)
        self.assertEqual(get_glossary_terms(edited), [])
        self.assertEqual(get_glossary_tsv(edited.translation), "")
        self.assertNotIn(self.glossary_component, self.project.glossaries)
        self.assertIn(self.glossary_component, self.project.all_glossaries)
        glossary_count = self.project.component_set.filter(is_glossary=True).count()
        self.component.create_glossary()
        self.assertEqual(
            self.project.component_set.filter(is_glossary=True).count(), glossary_count
        )

        self.glossary_component.restricted = False
        with self.captureOnCommitCallbacks(execute=True):
            self.glossary_component.save(update_fields=["restricted"])

        edited.glossary_terms = None
        self.assertEqual(len(get_glossary_terms(edited)), 1)
        self.assertIn("Confidential term", get_glossary_tsv(edited.translation))
        self.assertIn(self.glossary_component, self.project.glossaries)

    def test_restricted_glossary_terminology_sync_is_inactive(self) -> None:
        self.glossary_component.restricted = True
        with (
            patch("weblate.glossary.tasks.sync_glossary_languages") as sync_languages,
            patch(
                "weblate.trans.models.translation.Translation.sync_terminology"
            ) as sync_terms,
        ):
            result = sync_terminology(
                self.glossary_component.pk, self.glossary_component
            )

        self.assertEqual(result, {"component": self.glossary_component.pk})
        sync_languages.assert_not_called()
        sync_terms.assert_not_called()

    @override_settings(DEFAULT_RESTRICTED_COMPONENT=True)
    def test_automatically_created_restricted_glossary_is_inactive(self) -> None:
        glossary = self.project.scratch_create_component(
            "Restricted glossary",
            "restricted-glossary",
            self.component.source_language,
            "tbx",
            has_template=False,
            is_glossary=True,
            acting_user=self.user,
        )

        self.assertTrue(glossary.restricted)
        self.assertIn(glossary, self.project.all_glossaries)
        self.assertNotIn(glossary, self.project.glossaries)
        update_alerts(glossary, {"RestrictedGlossary"})
        self.assertTrue(glossary.alert_set.filter(name="RestrictedGlossary").exists())

    def test_restricted_glossary_alert(self) -> None:
        component = self.glossary_component
        self.assertFalse(RestrictedGlossary.check_component(component))

        component.restricted = True
        self.assertTrue(RestrictedGlossary.check_component(component))
        update_alerts(component, {"RestrictedGlossary"})
        alert = component.alert_set.get(name="RestrictedGlossary")
        self.assertEqual(alert.severity, AlertSeverity.WARNING)
        self.assertFalse(alert.can_user_dismiss(self.user))

        component.is_glossary = False
        update_alerts(component, {"RestrictedGlossary"})
        self.assertFalse(component.alert_set.filter(name="RestrictedGlossary").exists())

    def test_custom_source_glossary_discovery_and_tsv(self) -> None:
        self.add_term("Hello", "Ahoj")
        term = self.glossary.unit_set.get(source="Hello")
        german = Language.objects.get(code="de")
        parent_translation = self.glossary_component.translation_set.get(
            language=german
        )
        parent = parent_translation.unit_set.create(
            source=term.source,
            target="Hallo",
            context=term.context,
            source_unit=term.source_unit,
            id_hash=term.id_hash,
            position=term.position,
            state=STATE_TRANSLATED,
        )
        edited = self.get_unit()
        edited_parent = self.component.translation_set.get(
            language=german
        ).unit_set.get(id_hash=edited.id_hash)
        edited_parent.translate(self.user, "Hallo world", STATE_TRANSLATED)
        with self.captureOnCommitCallbacks(execute=True):
            WorkflowSetting.objects.create(
                project=self.project,
                language=self.glossary.language,
                source_language=german,
            )
            term.refresh_from_db()
            term.translate(self.user, "Ahoj", STATE_TRANSLATED)
        edited = Unit.objects.get(pk=edited.pk)
        matches = get_glossary_terms(edited)
        self.assertEqual([match.pk for match in matches], [term.pk])
        self.assertEqual(matches[0].glossary_positions, ((0, 5),))
        self.assertEqual(
            [record["text"] for record in matches[0].glossary_sources], ["Hallo"]
        )
        self.assertEqual(
            GlossaryCheck().check_single(edited.effective_source, "Wrong term", edited),
            {"Hallo"},
        )
        self.assertEqual(
            GlossaryCheck().check_single(edited.effective_source, "Ahoj", edited), set()
        )
        self.assertEqual(
            BaseLLMTranslation._get_glossary_entries(  # ruff: ignore[private-member-access]
                [edited]
            )[0]["source"],
            "Hallo",
        )
        self.assertIn(
            "Hallo\tAhoj", get_glossary_tsv(edited.translation, source_language=german)
        )
        self.assertNotIn(
            "Hello\tAhoj", get_glossary_tsv(edited.translation, source_language=german)
        )
        self.assertEqual(list(get_glossary_tuples([term])), [("Hello", "Ahoj")])
        # Parent edits refresh the index and generated machinery glossary.
        with self.captureOnCommitCallbacks(execute=True):
            parent.translate(self.user, "GutenTag", STATE_TRANSLATED)
            term.refresh_from_db()
            term.translate(self.user, "Ahoj", STATE_TRANSLATED)
            edited_parent.translate(self.user, "GutenTag world", STATE_TRANSLATED)
        edited = Unit.objects.get(pk=edited.pk)
        matches = get_glossary_terms(edited)
        self.assertEqual([match.pk for match in matches], [term.pk])
        self.assertEqual(
            [record["text"] for record in matches[0].glossary_sources], ["GutenTag"]
        )
        self.assertIn(
            "GutenTag\tAhoj",
            get_glossary_tsv(edited.translation, source_language=german),
        )
        self.assertNotIn(
            "Hallo\tAhoj", get_glossary_tsv(edited.translation, source_language=german)
        )
        with self.captureOnCommitCallbacks(execute=True):
            parent.delete()
        edited = Unit.objects.get(pk=edited.pk)
        self.assertEqual(get_glossary_terms(edited), [])
        self.assertEqual(
            get_glossary_tsv(edited.translation, source_language=german), ""
        )

    def make_glossary_language_stale(
        self, language_code: str, source: str | None = None
    ) -> Translation:
        language = Language.objects.get(code=language_code)
        self.component.translation_set.filter(language=language).delete()
        glossary = self.glossary_component.translation_set.get(language=language)
        if source is not None:
            with self.captureOnCommitCallbacks(execute=True):
                glossary.add_unit(None, "", source, source, author=self.user)
        return glossary

    def assert_unused_glossary_language_alert(self, *language_codes: str) -> None:
        if not language_codes:
            self.assertFalse(
                self.glossary_component.alert_set.filter(
                    name="UnusedGlossaryLanguage"
                ).exists()
            )
            return

        alert = self.glossary_component.alert_set.get(name="UnusedGlossaryLanguage")
        self.assertEqual(
            {
                occurrence["language_code"]
                for occurrence in alert.details["occurrences"]
            },
            set(language_codes),
        )

    def test_import(self) -> None:
        """Test for importing of TBX into glossary."""

        def change_term() -> None:
            term = self.glossary.unit_set.get(target="podpůrná vrstva")
            term.target = "zkouška sirén"
            term.save()

        show_url = self.glossary.get_absolute_url()

        # Import file
        response = self.import_file(TEST_TBX)

        # Check correct response
        self.assertRedirects(response, show_url)

        # Check number of imported objects
        self.assertEqual(self.glossary.unit_set.count(), 164)

        # Change single term
        change_term()

        # Import file again with orverwriting
        self.import_file(TEST_TBX, method="translate", conflicts="replace-translated")

        # Check number of imported objects
        self.assertEqual(self.glossary.unit_set.count(), 164)
        self.assertTrue(
            self.glossary.unit_set.filter(target="podpůrná vrstva").exists()
        )

        # Change single term
        change_term()

        # Import file again with adding
        self.import_file(TEST_TBX)

        # Check number of imported objects
        self.assertEqual(self.glossary.unit_set.count(), 164)

        self.assertFalse(
            self.glossary.unit_set.filter(target="podpůrná vrstva").exists()
        )

    def test_import_tbx_source_alternatives(self) -> None:
        content = b"""<martif type="TBX"><text><body><termEntry id="multi-source" weblate-flags="max-length:50">
<descrip type="Translation needed">No</descrip><descrip type="definition">A program.</descrip><note from="custom">Concept note</note>
<langSet xml:lang="en"><tig id="source-full"><term>application</term></tig><tig id="source-short"><term>app</term></tig></langSet>
<langSet xml:lang="cs"><note from="translator">Language note</note><tig id="target-full"><term>aplikace</term><termNote type="administrativeStatus">forbidden</termNote><note from="custom">Term note</note></tig><tig id="target-short"><term>program</term><termNote type="administrativeStatus">forbidden</termNote></tig></langSet>
</termEntry></body></text></martif>"""
        expected: TBXUnit = TBXFormat(
            BytesIO(content), source_language="en", language_code="cs"
        ).content_units[0]
        with BytesIO(content) as handle:
            handle.name = "alternatives.tbx"
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {"file": handle, "method": "add"},
            )
        self.assertRedirects(response, self.glossary.get_absolute_url())
        unit = self.glossary.unit_set.get(context="multi-source")
        self.assertEqual(unit.get_source_plurals(), ["application", "app"])
        self.assertEqual(unit.get_target_plurals(), ["aplikace", "program"])
        self.glossary.commit_pending("test", self.user)
        self.glossary.drop_store_cache()
        stored, _ = self.glossary.store.find_unit(unit.context, unit.source)
        self.assertEqual(stored.source, unit.source)
        self.assertEqual(stored.target, unit.target)
        self.assertEqual(unit.tbx_terms, expected.tbx_terms)
        self.assertEqual(stored.tbx_terms, expected.tbx_terms)
        self.assertIn("forbidden", unit.all_flags)
        self.assertIn("forbidden", stored.flags)
        self.assertIn("read-only", unit.all_flags)
        self.assertTrue(stored.is_readonly())
        self.assertEqual(stored.flags.get_value("max-length"), 50)

    def test_import_tbx_duplicate_source_alternatives(self) -> None:
        content = b"""<martif type="TBX"><text><body>
<termEntry><langSet xml:lang="en"><tig><term>application</term></tig><tig><term>app</term></tig></langSet><langSet xml:lang="cs"><tig><term>aplikace</term></tig></langSet></termEntry>
<termEntry><langSet xml:lang="en"><tig><term>application</term></tig><tig><term>program</term></tig></langSet><langSet xml:lang="cs"><tig><term>program</term></tig></langSet></termEntry>
<termEntry id="distinct"><langSet xml:lang="en"><tig><term>application</term></tig><tig><term>tool</term></tig></langSet><langSet xml:lang="cs"><tig><term>nastroj</term></tig></langSet></termEntry>
</body></text></martif>"""
        count = self.glossary.unit_set.count()
        with BytesIO(content) as handle:
            handle.name = "duplicates.tbx"
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {"file": handle, "method": "add"},
            )
        self.assertRedirects(response, self.glossary.get_absolute_url())
        self.assertEqual(self.glossary.unit_set.count(), count + 2)
        unit = self.glossary.unit_set.get(source=join_plural(["application", "app"]))
        self.assertEqual(unit.target, "aplikace")
        self.assertEqual(
            self.glossary.unit_set.get(context="distinct").target, "nastroj"
        )
        self.glossary.commit_pending("test", self.user)
        self.glossary.drop_store_cache()
        stored, _ = self.glossary.store.find_unit(unit.context, unit.source)
        self.assertEqual(stored.source, unit.source)
        self.assertEqual(stored.target, unit.target)

    def test_import_tbx_updates_existing_source_metadata(self) -> None:
        source_translation = self.glossary_component.source_translation
        other_translation = self.glossary_component.translation_set.exclude(
            pk__in=[source_translation.pk, self.glossary.pk]
        ).first()
        assert other_translation is not None
        other_translation.add_unit(
            None, "shared", "application", "application", author=self.user
        )
        self.glossary_component.unload_sources()
        content = b"""<martif type="TBX"><text><body><termEntry id="shared" weblate-flags="max-length:50">
<note from="custom">Concept note</note>
<langSet xml:lang="en"><tig id="full"><term>application</term></tig><tig id="short"><term>app</term><termNote type="administrativeStatus">obsolete</termNote><note from="custom">Alias note</note></tig></langSet>
<langSet xml:lang="cs"><tig><term>aplikace</term></tig></langSet>
</termEntry></body></text></martif>"""
        parsed: TBXUnit = TBXFormat(
            BytesIO(content), source_language="en", language_code="cs"
        ).content_units[0]
        with BytesIO(content) as handle:
            handle.name = "shared.tbx"
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {"file": handle, "method": "add"},
            )
        self.assertRedirects(response, self.glossary.get_absolute_url())
        source = source_translation.unit_set.get(context="shared")
        self.assertEqual(source.get_source_plurals(), ["application", "app"])
        self.assertEqual(source.tbx_terms["source"], parsed.tbx_terms["source"])
        self.assertEqual(source.tbx_terms["target"], parsed.tbx_terms["source"])
        self.assertEqual(source.details["tbx_flags"], parsed.tbx_flags)
        self.assertEqual(source.note, parsed.notes)

    def test_import_tbx_existing_source_requires_permission(self) -> None:
        source_translation = self.glossary_component.source_translation
        other_translation = self.glossary_component.translation_set.get(
            language__code="de"
        )
        other_translation.add_unit(
            None, "shared", "application", "Anwendung", author=self.user
        )
        self.glossary_component.unload_sources()
        self.limit_user_to_glossary_language()
        content = b"""<martif type="TBX"><text><body><termEntry id="shared">
<descrip type="Translation needed">No</descrip>
<note from="custom">Concept note</note>
<langSet xml:lang="en"><tig><term>application</term></tig><tig><term>app</term></tig></langSet>
<langSet xml:lang="cs"><tig><term>aplikace</term></tig></langSet>
</termEntry></body></text></martif>"""
        with BytesIO(content) as handle:
            handle.name = "shared.tbx"
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {"file": handle, "method": "add"},
            )
        self.assertRedirects(response, self.glossary.get_absolute_url())
        self.assertTrue(self.glossary.unit_set.filter(context="shared").exists())
        source = source_translation.unit_set.get(context="shared")
        self.assertEqual(source.get_source_plurals(), ["application"])
        self.assertEqual(source.flags, "")
        self.assertEqual(source.note, "")
        self.assertNotIn("tbx_terms", source.details)
        other = other_translation.unit_set.get(context="shared")
        self.assertFalse(other.readonly)
        self.assertEqual(other.state, STATE_TRANSLATED)

    def test_import_tbx_empty_dnt(self) -> None:
        content = b"""<martif type="TBX"><text><body><termEntry id="empty-dnt">
<descrip type="Translation needed">No</descrip>
<langSet xml:lang="en"><tig><term>Brand</term></tig></langSet>
</termEntry></body></text></martif>"""
        with BytesIO(content) as handle:
            handle.name = "dnt.tbx"
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {"file": handle, "method": "add"},
            )
        self.assertRedirects(response, self.glossary.get_absolute_url())
        unit = self.glossary.unit_set.get(context="empty-dnt")
        self.assertFalse(unit.target)
        self.assertTrue(unit.readonly)
        self.assertEqual(unit.state, STATE_READONLY)

    def import_tbx_content(self, content: bytes, name: str) -> None:
        self.make_manager()
        with BytesIO(content) as handle:
            handle.name = name
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {
                    "file": handle,
                    "method": "add",
                    "author_name": self.user.full_name,
                    "author_email": self.user.email,
                },
            )
        self.assertRedirects(response, self.glossary.get_absolute_url())

    def get_synced_glossary_translations(self) -> list[Translation]:
        """Return the glossary translations except the source and the editor one."""
        source_translation = self.glossary_component.source_translation
        return list(
            self.glossary_component.translation_set.exclude(
                pk__in=[source_translation.pk, self.glossary.pk]
            )
        )

    def test_import_tbx_source_only_term_stays_translatable(self) -> None:
        siblings = self.get_synced_glossary_translations()
        if not siblings:
            self.skipTest("The fixture glossary has no third language.")
        self.import_tbx_content(
            b"""<martif type="TBX"><text><body>
<termEntry id="source-only" weblate-flags="terminology">
<langSet xml:lang="en"><tig><term>Example term</term></tig></langSet>
</termEntry></body></text></martif>""",
            "source-only.tbx",
        )
        source = self.glossary_component.source_translation.unit_set.get(
            context="source-only"
        )
        # The source language of a bilingual file is read-only because it
        # cannot be edited there, which must not make the term itself
        # untranslatable in the other languages.
        self.assertTrue(source.readonly)
        self.assertFalse(source.untranslatable)
        for translation in siblings:
            synced = translation.unit_set.get(id_hash=source.id_hash)
            self.assertEqual(synced.state, STATE_EMPTY)
            self.assertFalse(synced.readonly)

    def test_import_tbx_dnt_term_stays_readonly_in_all_languages(self) -> None:
        siblings = self.get_synced_glossary_translations()
        if not siblings:
            self.skipTest("The fixture glossary has no third language.")
        self.import_tbx_content(
            b"""<martif type="TBX"><text><body>
<termEntry id="brand" weblate-flags="terminology">
<descrip type="Translation needed">No</descrip>
<langSet xml:lang="en"><tig><term>Brand</term></tig></langSet>
</termEntry></body></text></martif>""",
            "dnt.tbx",
        )
        brand = self.glossary_component.source_translation.unit_set.get(context="brand")
        self.assertTrue(brand.untranslatable)
        for translation in siblings:
            self.assertEqual(
                translation.unit_set.get(id_hash=brand.id_hash).state, STATE_READONLY
            )

    def test_create_source_alternatives(self) -> None:
        sources = ["application", "app"]
        targets = ["aplikace", "program"]
        self.glossary.validate_new_unit_data("multi-source", sources, targets)
        unit = self.glossary.add_unit(
            None, "multi-source", sources, targets, author=self.user
        )
        assert unit is not None
        self.glossary.commit_pending("test", self.user)
        self.glossary.drop_store_cache()
        unit.refresh_from_db()
        self.assertEqual(unit.get_source_plurals(), sources)
        self.assertEqual(unit.get_target_plurals(), targets)
        stored, _ = self.glossary.store.find_unit(unit.context, unit.source)
        self.assertEqual(stored.source, unit.source)
        self.assertEqual(stored.target, unit.target)

    def test_import_csv(self) -> None:
        # Import file
        response = self.import_file(TEST_CSV)

        # Check correct response
        self.assertRedirects(response, self.glossary.get_absolute_url())

        self.client.get(self.glossary.get_absolute_url())

        # Check number of imported objects
        self.assertEqual(self.glossary.unit_set.count(), 163)

    def test_import_csv_header(self) -> None:
        # Import file
        response = self.import_file(TEST_CSV_HEADER)

        # Check correct response
        self.assertRedirects(response, self.glossary.get_absolute_url())

        # Check number of imported objects
        self.assertEqual(self.glossary.unit_set.count(), 163)

    def test_import_po(self) -> None:
        # Import file
        response = self.import_file(TEST_PO)

        # Check correct response
        self.assertRedirects(response, self.glossary.get_absolute_url())

        # Check number of imported objects
        self.assertEqual(self.glossary.unit_set.count(), 164)

    def test_multivalue_alias_lookup(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term(
                join_plural(["salutation", "hello"]), join_plural(["ahoj", "nazdar"])
            )
        unit = self.get_unit("Hello, world!\n")
        matches = get_glossary_terms(unit)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].matched_sources, ("hello",))
        self.assertEqual(
            [term["text"] for term in matches[0].glossary_targets], ["ahoj", "nazdar"]
        )
        self.assertEqual(list(get_glossary_tuples(matches)), [("hello", "ahoj")])
        unit.source = "A salutation: hello"
        unit.glossary_terms = None
        matches = get_glossary_terms(unit)
        self.assertEqual(len(matches), 1)
        self.assertEqual(set(matches[0].matched_sources or ()), {"salutation", "hello"})
        self.assertEqual(len(matches[0].glossary_positions), 2)

    def test_excessive_glossary_matches_are_ignored(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank", "děkujeme")
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "thank " * 9
        unit.glossary_terms = None

        with patch("weblate.glossary.models.MAX_GLOSSARY_MATCHES", 8):
            self.assertEqual(get_glossary_terms(unit), [])

    def test_excessive_glossary_coverage_is_ignored(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank", "děkujeme")
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "thank thank"
        unit.glossary_terms = None

        with patch("weblate.glossary.models.MAX_GLOSSARY_MATCH_COVERAGE", 9):
            self.assertEqual(get_glossary_terms(unit), [])

    def test_glossary_match_budget_is_per_source(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank", "děkujeme")
        dense = self.get_unit("Thank you for using Weblate.")
        sparse = self.get_unit("Hello, world!")
        dense.source = "thank " * 9
        sparse.source = "thank"

        with patch("weblate.glossary.models.MAX_GLOSSARY_MATCHES", 8):
            fetch_glossary_terms([dense, sparse])

        self.assertEqual(dense.glossary_terms, [])
        self.assertEqual(
            unit_sources_and_positions(sparse.glossary_terms),
            {("thank", ((0, 5),))},
        )

    def test_native_matcher_is_not_called_when_source_exceeds_budget(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank", "děkujeme")
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "thank " * 9
        unit.glossary_terms = None

        with (
            patch("weblate.glossary.models.MAX_GLOSSARY_NATIVE_MATCHES", 8),
            patch(
                "weblate.trans.models.project.Project.glossary_automaton",
                new_callable=PropertyMock,
            ) as automaton,
        ):
            self.assertEqual(get_glossary_terms(unit), [])
            automaton.return_value.find_matches_as_indexes.assert_not_called()

    def test_distinct_lengths_bound_native_matcher(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank", "děkujeme")
            self.add_term("hello", "ahoj")
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "thank"
        unit.glossary_terms = None
        matcher = Mock()
        matcher.find_matches_as_indexes.side_effect = (
            self.project.glossary_automaton.find_matches_as_indexes
        )

        with (
            patch("weblate.glossary.models.MAX_GLOSSARY_NATIVE_MATCHES", 10),
            patch(
                "weblate.trans.models.project.Project.glossary_automaton",
                new_callable=PropertyMock,
                return_value=matcher,
            ),
        ):
            self.assertEqual(
                unit_sources_and_positions(get_glossary_terms(unit)),
                {("thank", ((0, 5),))},
            )
        matcher.find_matches_as_indexes.assert_called_once_with(
            "thank", overlapping=True
        )

    def test_shorter_partial_match_does_not_hide_whole_word(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("web", "web")
            self.add_term("weblate", "weblate")
            self.add_term("foo", "foo")
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "weblate"
        unit.glossary_terms = None

        with patch("weblate.glossary.models.MAX_GLOSSARY_NATIVE_MATCHES", 14):
            self.assertEqual(
                unit_sources_and_positions(get_glossary_terms(unit)),
                {("weblate", ((0, 7),))},
            )

    def test_get_terms(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("hello", "ahoj")
            self.add_term("thank", "děkujeme")

        unit = self.get_unit("Thank you for using Weblate.")
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)), {("thank", ((0, 5),))}
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank", "díky", "other")
        unit.glossary_terms = None
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)), {("thank", ((0, 5),))}
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("thank you", "děkujeme vám")
        unit.glossary_terms = None
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {
                ("thank", ((0, 5),)),
                ("thank you", ((0, 9),)),
            },
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term(
                "thank you for using Weblate", "děkujeme vám za použití Weblate"
            )
        unit.glossary_terms = None
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {
                ("thank", ((0, 5),)),
                ("thank you", ((0, 9),)),
                ("thank you for using Weblate", ((0, 27),)),
            },
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("web", "web")
        unit.glossary_terms = None
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {
                ("thank", ((0, 5),)),
                ("thank you", ((0, 9),)),
                ("thank you for using Weblate", ((0, 27),)),
            },
        )

    def test_untranslatable_term_label(self) -> None:
        """Only terms flagged read-only are labelled, also in the source language."""
        with translation_override("en"):
            with self.captureOnCommitCallbacks(execute=True):
                self.add_term("hello", "ahoj")
                self.add_term("world", "svět", extra_flags="read-only")
            label = "This term should not be translated."

            # Source strings of a bilingual glossary inherit read-only from the
            # translation, which must not make every term untranslatable.
            source_glossary = self.glossary_component.source_translation
            self.assertTrue(source_glossary.is_readonly)
            plain = source_glossary.unit_set.get(source="hello")
            flagged = source_glossary.unit_set.get(source="world")
            self.assertIn("read-only", plain.all_flags)
            self.assertFalse(plain.untranslatable)
            self.assertTrue(flagged.untranslatable)

            source_unit = self.get_unit(language=self.component.source_language.code)
            for term, expected in ((plain, False), (flagged, True)):
                rendered = render_to_string(
                    "snippets/glossary-row.html",
                    {"item": term, "unit": source_unit, "glossary_row_class": ""},
                )
                self.assertEqual(label in rendered, expected)

            for language in ("cs", self.component.source_language.code):
                with self.subTest(language=language):
                    unit = self.get_unit(language=language)
                    response = self.client.get(
                        unit.translation.get_translate_url(),
                        {"checksum": unit.checksum},
                    )
                    self.assertContains(
                        response, "ahoj" if language == "cs" else "hello"
                    )
                    self.assertContains(response, label, count=1)

    def test_untranslatable_term_cannot_be_discarded(self) -> None:
        """A source-wide read-only term stays untranslatable in every language."""
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term(
                "world",
                "planeta",
                extra_flags="read-only",
                target_flags="discard:read-only",
            )
        term = self.glossary.unit_set.get(source="world")
        self.assertIn("read-only", term.all_flags)
        self.assertTrue(term.untranslatable)
        self.assertEqual(list(get_glossary_tuples([term])), [("world", "world")])

        with translation_override("en"):
            unit = self.get_unit()
            response = self.client.get(
                unit.translation.get_translate_url(), {"checksum": unit.checksum}
            )
        self.assertContains(response, "This term should not be translated.")
        self.assertNotContains(response, "planeta")

    def test_substrings(self) -> None:
        self.add_term("reach", "dojet")
        self.add_term("breach", "prolomit")
        unit = self.get_unit()
        unit.source = "Reach summit"
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)), {("reach", ((0, 5),))}
        )

    def test_phrases(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("Destructive Breach", "x")
            self.add_term("Flame Breach", "x")
            self.add_term("Frost Breach", "x")
            self.add_term("Icereach", "x")
            self.add_term("Reach", "x")
            self.add_term("Reachable", "x")
            self.add_term("Skyreach", "x")
        unit = self.get_unit()
        unit.source = "During invasion from the Reach. Town burn, prior records lost.\n"
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {("Reach", ((25, 30),))},
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("Town", "x")
        unit.glossary_terms = None
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {
                ("Town", ((32, 36),)),
                ("Reach", ((25, 30),)),
            },
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.add_term("The Reach", "x")
        unit.glossary_terms = None
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {("Town", ((32, 36),)), ("Reach", ((25, 30),)), ("The Reach", ((21, 30),))},
        )

    def get_long_unit(self):
        unit = self.get_unit()
        unit.source = LONG
        unit.save()
        return unit

    def test_get_long(self) -> None:
        """Test parsing long source string."""
        unit = self.get_long_unit()
        self.assertEqual(unit_sources_and_positions(get_glossary_terms(unit)), set())

    def test_stoplist(self) -> None:
        unit = self.get_long_unit()
        self.add_term("the blue", "modrý")
        self.add_term("the red", "červený")
        unit.glossary_terms = None

        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {("the red", ((1287, 1294),))},
        )

    def test_get_dash(self) -> None:
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "Nordrhein-Westfalen"
        self.add_term("Nordrhein-Westfalen", "Northrhine Westfalia")
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {("Nordrhein-Westfalen", ((0, 19),))},
        )

    def test_get_single(self) -> None:
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "thank"
        self.add_term("thank", "díky")
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)), {("thank", ((0, 5),))}
        )

    def test_get_newline(self) -> None:
        unit = self.get_unit("Thank you for using Weblate.")
        unit.source = "Thank you for using Weblate.\nThank you again."
        self.add_term("thank", "díky")
        self.assertEqual(
            unit_sources_and_positions(get_glossary_terms(unit)),
            {("thank", ((0, 5), (29, 34)))},
        )

    def limit_user_to_glossary_language(self) -> None:
        """Make the user a glossary manager for the Czech language only."""
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save()
        self.project.add_user(self.user, "Glossary")
        self.user.team_memberships.get(
            group__defining_project=self.project
        ).set_limit_languages([self.glossary.language], actor=self.user)
        self.user.clear_permissions_cache()

    def do_add_unit(
        self, language: str = "cs", expected_status: int = 200, **kwargs
    ) -> dict:
        unit = self.get_unit("Thank you for using Weblate.", language=language)
        glossary = self.glossary_component.translation_set.get(
            language=unit.translation.language
        )
        # Add term
        response = self.client.post(
            reverse("js-add-glossary", kwargs={"unit_id": unit.pk}),
            {
                "context": "context",
                "source_0": "source",
                "target_0": "překlad",
                "translation": glossary.pk,
                "auto_context": 1,
                **kwargs,
            },
        )
        content = response.json()
        self.assertEqual(content["responseCode"], expected_status, content)
        return content

    def test_add(self) -> None:
        """Test for adding term from translate page."""
        start = Unit.objects.count()
        self.do_add_unit()
        # Should be added to the source and translation only
        self.assertEqual(Unit.objects.count(), start + 2)

    def test_add_translation_does_not_translate_other_languages(self) -> None:
        self.do_add_unit(language="cs")
        units = Unit.objects.filter(
            translation__component=self.glossary_component, source="source"
        )
        self.assertEqual(units.count(), 2)
        self.assertEqual(
            set(units.values_list("translation__language__code", "target")),
            {("en", "source"), ("cs", "překlad")},
        )

    def test_add_source_does_not_translate_other_languages(self) -> None:
        self.make_manager()
        self.do_add_unit(language="en")
        units = Unit.objects.filter(
            translation__component=self.glossary_component, source="source"
        )
        self.assertEqual(units.count(), self.glossary_component.translation_set.count())
        self.assertEqual(
            set(
                units.exclude(
                    translation=self.glossary_component.source_translation
                ).values_list("target", "state")
            ),
            {("", STATE_EMPTY)},
        )

    def test_add_existing(self) -> None:
        """Test for adding term from translate page while there is existing one."""
        glossary = self.glossary_component.translation_set.get(
            language=self.translation.language
        )
        glossary.add_unit(None, "", "Thank", "Díky", author=self.user)
        start = Unit.objects.count()
        self.do_add_unit()
        # Should be added to the source and translation only
        self.assertEqual(Unit.objects.count(), start + 2)

    def test_add_existing_keeps_shared_source(self) -> None:
        """Test adding term to a language does not change the shared source."""
        self.do_add_unit(language="de")
        source = self.glossary_component.source_translation.unit_set.get(
            source="source"
        )
        Unit.objects.filter(pk=source.pk).update(explanation="Source explanation")
        self.limit_user_to_glossary_language()
        self.assertTrue(self.user.has_perm("unit.add", self.glossary))
        self.assertFalse(self.user.has_perm("meta:unit.flag", source))

        # Flags of the existing source string can not be changed
        url = reverse("new-unit", kwargs={"path": self.glossary.get_url_path()})
        params = {
            "context": "context",
            "source_0": "source",
            "target_0": "překlad",
            "existing_glossary_source": source.pk,
        }
        response = self.client.post(url, {**params, "read_only": "1"}, follow=True)
        self.assertContains(
            response,
            "You do not have permission to edit string flags.",
            status_code=400,
        )
        self.assertFalse(self.glossary.unit_set.filter(source="source").exists())

        # Adding the string does not change the source string
        response = self.client.post(url, params, follow=True)
        self.assertContains(response, "New string has been added.")
        self.assertTrue(self.glossary.unit_set.filter(source="source").exists())
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "")
        self.assertEqual(source.explanation, "Source explanation")
        self.assertEqual(
            source.unit_set.get(translation__language__code="de").state,
            STATE_TRANSLATED,
        )

        # Users allowed to edit the source string can still extend its flags,
        # the explanation belongs to the added translation
        self.make_manager()
        self.user.clear_permissions_cache()
        self.do_add_unit(
            language="it",
            read_only=1,
            explanation="Italian explanation",
            existing_glossary_source=source.pk,
        )
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "read-only")
        self.assertEqual(source.explanation, "Source explanation")
        self.assertEqual(
            source.unit_set.get(translation__language__code="it").explanation,
            "Italian explanation",
        )

    def test_add_existing_tracks_shared_flags(self) -> None:
        """Test extending flags of an existing source string is stored in history."""
        self.do_add_unit(language="de")
        source = self.glossary_component.source_translation.unit_set.get(
            source="source"
        )
        german = source.unit_set.get(translation__language__code="de")
        self.make_manager()
        self.do_add_unit(language="it", read_only=1, existing_glossary_source=source.pk)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "read-only")
        for unit in (source, german):
            change = unit.change_set.get(action=ActionEvents.EXTRA_FLAGS)
            self.assertEqual(
                (change.user, change.author, change.old, change.target),
                (self.user, self.user, "", "read-only"),
            )

    def test_add_terminology(self) -> None:
        start = Unit.objects.count()
        self.do_add_unit(expected_status=403, terminology=1)
        self.make_manager()
        self.do_add_unit(terminology=1)
        # Should be added to all languages
        self.assertEqual(Unit.objects.count(), start + 4)

    def test_terminology_flag_writes_require_permission(self) -> None:
        team = Group.objects.create(name="Glossary source editors")
        team.projects.add(self.project)
        team.roles.set(Role.objects.filter(name__in=["Edit source", "Power user"]))
        self.user.groups.add(team)
        self.user.clear_permissions_cache()
        self.add_term("Permission term", "Term")
        source = self.glossary_component.source_translation.unit_set.get(
            source="Permission term"
        )
        self.assertFalse(self.user.has_perm("glossary.terminology", source.translation))
        url = reverse("edit_context", kwargs={"pk": source.pk})
        response = self.client.post(url, {"addflag": "terminology", "scope": "source"})
        self.assertEqual(response.status_code, 403)
        for form in (
            UnitFlagsForm({"source_flags": "terminology"}, unit=source, user=self.user),
            ContextForm(
                {"explanation": "", "extra_flags": "terminology"},
                instance=source,
                user=self.user,
            ),
        ):
            self.assertFalse(form.is_valid())
            self.assertIn(
                "You do not have permission to create terminology.", str(form.errors)
            )
        response = self.client.patch(
            reverse("api:unit-detail", kwargs={"pk": source.pk}),
            json.dumps({"extra_flags": "terminology"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "")
        self.make_manager()
        response = self.client.post(url, {"addflag": "terminology", "scope": "source"})
        self.assertEqual(response.status_code, 302)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "terminology")

    def test_terminology_upload_requires_permission(self) -> None:
        content = b"""<martif type="TBX"><text><body>
<termEntry id="permission-term" weblate-flags="terminology"><langSet xml:lang="en"><tig><term>Protected terminology</term></tig></langSet><langSet xml:lang="cs"><tig><term>Terminologie</term></tig></langSet></termEntry>
</body></text></martif>"""
        with BytesIO(content) as handle:
            handle.name = "terminology.tbx"
            response = self.client.post(
                reverse("upload", kwargs={"path": self.glossary.get_url_path()}),
                {"file": handle, "method": "add"},
                follow=True,
            )
        self.assertContains(
            response, "You do not have permission to create terminology."
        )
        self.assertFalse(
            self.glossary_component.source_translation.unit_set.filter(
                source="Protected terminology"
            ).exists()
        )

    def test_add_untranslatable(self) -> None:
        start = Unit.objects.count()
        self.do_add_unit(read_only=1)
        # Should be added to all languages
        self.assertEqual(Unit.objects.count(), start + 2)
        unit = Unit.objects.get(source="source", translation__language__code="cs")
        self.assertEqual(unit.state, STATE_READONLY)
        self.assertEqual(unit.target, "")

    def test_add_untranslatable_forbidden(self) -> None:
        content = self.do_add_unit(expected_status=403, read_only=1, forbidden=1)
        self.assertIn(
            "cannot be both untranslatable and forbidden", content["responseDetails"]
        )
        self.assertFalse(Unit.objects.filter(source="source").exists())

        # The form for adding a string in the glossary rejects it as well
        self.make_manager()
        url = reverse("new-unit", kwargs={"path": self.glossary.get_url_path()})
        response = self.client.post(
            url,
            {
                "context": "context",
                "source_0": "source",
                "target_0": "překlad",
                "read_only": "1",
                "forbidden": "1",
            },
        )
        self.assertContains(
            response, "cannot be both untranslatable and forbidden", status_code=400
        )
        self.assertFalse(Unit.objects.filter(source="source").exists())

    def test_add_existing_untranslatable_forbidden(self) -> None:
        self.do_add_unit(language="de", read_only=1)
        source = self.glossary_component.source_translation.unit_set.get(
            source="source"
        )
        self.make_manager()

        # Flags are shared by all languages of the entry
        for status, flags in (
            (400, {"forbidden": 1}),
            (403, {"read_only": 1, "forbidden": 1}),
        ):
            content = self.do_add_unit(
                language="it",
                expected_status=status,
                existing_glossary_source=source.pk,
                **flags,
            )
            self.assertIn(
                "cannot be both untranslatable and forbidden",
                content["responseDetails"],
            )
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "read-only")
        self.assertFalse(
            source.unit_set.filter(translation__language__code="it").exists()
        )

    def test_add_existing_untranslatable_to_forbidden_translation(self) -> None:
        self.do_add_unit(language="de")
        source = self.glossary_component.source_translation.unit_set.get(
            source="source"
        )
        source.unit_set.filter(translation__language__code="de").update(
            extra_flags="forbidden"
        )
        self.make_manager()

        content = self.do_add_unit(
            language="it",
            expected_status=400,
            read_only=1,
            existing_glossary_source=source.pk,
        )
        self.assertIn(
            "cannot be both untranslatable and forbidden", content["responseDetails"]
        )
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "")

        # Flags that do not conflict can still be added
        self.do_add_unit(language="it", forbidden=1, existing_glossary_source=source.pk)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, "forbidden")

    def test_add_terminology_existing_at_flag_limit(self) -> None:
        self.make_manager()
        self.do_add_unit(language="it")
        source = self.glossary_component.source_translation.unit_set.get(
            source="source"
        )
        flags = "placeholders" + ":word" * MAX_FLAG_SEPARATORS
        Unit.objects.filter(pk=source.pk).update(extra_flags=flags)

        response = self.client.post(
            reverse("new-unit", kwargs={"path": self.glossary.get_url_path()}),
            {
                "context": source.context,
                "source_0": source.source,
                "target_0": "překlad",
                "existing_glossary_source": source.pk,
                "terminology": "1",
            },
        )
        self.assertContains(response, "unquoted commas and colons", status_code=400)
        source.refresh_from_db()
        self.assertEqual(source.extra_flags, flags)
        self.assertFalse(self.glossary.unit_set.filter(source_unit=source).exists())

    def test_add_terminology_existing(self) -> None:
        self.make_manager()
        start = Unit.objects.count()
        # Add unit to other translation
        self.do_add_unit(language="it")
        # Add terminology to translation where unit does not exist
        source = self.glossary_component.source_translation.unit_set.get(
            source="source"
        )
        self.do_add_unit(terminology=1, existing_glossary_source=source.pk)
        # Should be added to all languages
        self.assertEqual(Unit.objects.count(), start + 4)

    def test_add_duplicate(self) -> None:
        self.do_add_unit()
        self.do_add_unit(expected_status=403)
        self.do_add_unit(context="other", expected_status=400)
        self.do_add_unit(
            context="other", glossary_meaning=1, explanation="Different meaning"
        )
        sources = self.glossary_component.source_translation.unit_set.filter(
            source="source"
        )
        self.assertEqual(
            set(sources.values_list("context", flat=True)), {"context", "other"}
        )

    def test_curated_term_proposal_with_translation(self) -> None:
        component = self.glossary_component
        Component.objects.filter(pk=component.pk).update(glossary_term_review=True)
        origin = component.source_translation
        source = "Proposed term"
        units = component.source_translation.unit_set.filter(source=source)
        self.do_add_unit(source_0=source, expected_status=400)
        self.assertFalse(units.exists())
        propose_url = reverse(
            "glossary-propose-term", kwargs={"path": self.glossary.get_url_path()}
        )
        review_url = reverse(
            "glossary-review-terms", kwargs={"path": origin.get_url_path()}
        )
        payload = {
            "source": source,
            "context": "",
            "explanation": "A definition",
            "target": "Navržený výraz",
        }
        self.assertEqual(self.client.get(propose_url).status_code, 200)
        for expected in (302, 200):
            self.assertEqual(
                self.client.post(propose_url, payload).status_code, expected
            )
        proposal = GlossaryTermProposal.objects.get(component=component, source=source)
        self.assertFalse(units.exists())
        self.assertEqual(
            self.client.post(
                review_url, {"proposal": proposal.pk, "action": "approve"}
            ).status_code,
            403,
        )

        reviewer = self.anotheruser
        reviewer.groups.add(Group.objects.get(name="Managers"))
        self.project.add_user(reviewer, "Administration")
        self.client.force_login(reviewer)
        response = self.client.post(
            review_url, {"proposal": proposal.pk, "action": "approve"}, follow=True
        )
        self.assertRedirects(response, review_url)
        self.assertContains(response, "Glossary term approved.")
        term = units.get()
        self.assertEqual(term.explanation, "A definition")
        creation = term.change_set.get(action=ActionEvents.NEW_UNIT)
        self.assertEqual((creation.user, creation.author), (reviewer, self.user))
        self.assertEqual(
            set(term.unit_set.values_list("translation_id", flat=True)),
            set(component.translation_set.values_list("pk", flat=True)),
        )
        suggestion = self.glossary.unit_set.get(source_unit=term).suggestion_set.get()
        self.assertEqual(
            (suggestion.user, suggestion.target), (self.user, payload["target"])
        )
        self.assertFalse(GlossaryTermProposal.objects.filter(pk=proposal.pk).exists())

    def test_curated_glossary_api(self) -> None:
        component = self.glossary_component
        url = reverse(
            "api:component-detail",
            kwargs={"project__slug": self.project.slug, "slug": component.api_slug},
        )
        payload = {"glossary_term_review": True}
        response = self.client.patch(url, payload, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Component.objects.get(pk=component.pk).glossary_term_review)

        contributor = self.user
        reviewer = self.anotheruser
        reviewer.groups.add(Group.objects.get(name="Managers"))
        self.project.add_user(reviewer, "Administration")
        self.client.force_login(reviewer)
        response = self.client.patch(url, payload, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(response.json()["glossary_term_review"], True)

        self.client.force_login(contributor)
        units_url = reverse(
            "api:translation-units",
            kwargs={
                "language__code": self.glossary.language.code,
                "component__slug": component.api_slug,
                "component__project__slug": self.project.slug,
            },
        )
        entry = {"source": ["New API term"], "target": ["Výraz"]}
        response = self.client.post(units_url, entry, content_type="application/json")
        self.assertContains(
            response, "Propose this source term for review", status_code=400
        )
        self.assertFalse(
            component.source_translation.unit_set.filter(
                source=entry["source"][0]
            ).exists()
        )

        other = component.translation_set.get(language__code="de")
        entry["source"] = ["Known to another glossary language"]
        other.add_unit(None, "", entry["source"][0], "Ausdruck", author=reviewer)
        response = self.client.post(units_url, entry, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self.glossary.unit_set.get(source=entry["source"][0]).target,
            entry["target"][0],
        )

    def test_curated_glossary_upload_requires_source_permission(self) -> None:
        component = self.glossary_component
        Component.objects.filter(pk=component.pk).update(glossary_term_review=True)
        content = b"""<martif type="TBX"><text><body><termEntry id="new-source">
<langSet xml:lang="en"><tig><term>New source</term></tig></langSet>
<langSet xml:lang="cs"><tig><term>New target</term></tig></langSet>
</termEntry></body></text></martif>"""
        url = reverse("upload", kwargs={"path": self.glossary.get_url_path()})
        for method in ("add", "replace"):
            with self.subTest(method=method), BytesIO(content) as handle:
                handle.name = "new-source.tbx"
                response = self.client.post(
                    url, {"file": handle, "method": method}, follow=True
                )
                self.assertContains(response, "Propose this source term for review")
                self.assertFalse(
                    component.source_translation.unit_set.filter(
                        source="New source"
                    ).exists()
                )

        self.add_term("New source", "Old target", context="new-source")
        with BytesIO(content) as handle:
            handle.name = "new-source.tbx"
            self.client.post(url, {"file": handle, "method": "replace"}, follow=True)
        self.assertEqual(
            self.glossary.unit_set.get(source="New source").target, "New target"
        )

    def test_backup_curated_glossary(self) -> None:
        component = self.glossary_component
        Component.objects.filter(pk=component.pk).update(glossary_term_review=True)
        origin = component.source_translation
        source = "Term awaiting review"
        proposal = GlossaryTermProposal.objects.create(
            component=component,
            user=self.user,
            target_translation=self.glossary,
            source=source,
            target="Navržený výraz",
            id_hash=origin.get_new_unit_id_hash(source, ""),
        )

        backup = ProjectBackup()
        backup.backup_project(self.project)
        restore = ProjectBackup(backup.filename)
        restore.validate()
        project = restore.restore(
            project_name="Restored curated glossary",
            project_slug="restored-curated-glossary",
            user=self.user,
        )

        restored = project.component_set.get(slug=component.slug)
        self.assertTrue(restored.glossary_term_review)
        self.assertFalse(
            project.component_set.get(slug=self.component.slug).glossary_term_review
        )
        restored_proposal = GlossaryTermProposal.objects.get(component=restored)
        self.assertEqual(restored_proposal.user, proposal.user)
        self.assertEqual(restored_proposal.target, proposal.target)
        self.assertEqual(
            restored_proposal.target_translation,
            restored.translation_set.get(language=self.glossary.language),
        )
        self.assertFalse(
            restored.source_translation.unit_set.filter(source=source).exists()
        )

    def test_managed_tbx_remove_duplicate_terms_operation(self) -> None:
        self.make_manager()
        self.do_add_unit(
            language="it",
            context="",
            source_0="Snippet",
            target_0="Snippet",
            terminology=1,
        )
        self.glossary_component.commit_pending("test", None)

        filename = self.glossary.get_filename()
        if filename is None:
            self.fail("Glossary translation file is missing")
        other_glossary = self.glossary_component.translation_set.get(
            language__code="it"
        )
        other_filename = other_glossary.get_filename()
        if other_filename is None:
            self.fail("Italian glossary translation file is missing")

        duplicate_tbx_source_term(filename, "Snippet")
        duplicate_tbx_source_term(other_filename, "Snippet")

        self.glossary_component.create_translations_immediate(
            force=True, request=self.get_request()
        )
        alert = self.glossary_component.alert_set.get(name="DuplicateString")
        rendered = alert.render(self.user)
        cleanup_url = reverse(
            "remove_duplicate_units", kwargs={"path": self.glossary.get_url_path()}
        )
        repository_response = self.client.get(
            reverse("git_status", kwargs={"path": self.glossary.get_url_path()})
        )
        self.assertContains(repository_response, "File management")
        self.assertContains(repository_response, cleanup_url)
        self.assertIn(cleanup_url, rendered)

        unit = self.glossary.unit_set.get(source="Snippet")
        self.assertTrue(unit.translate(self.user, "Úryvek", STATE_TRANSLATED))
        self.assertEqual(
            PendingUnitChange.objects.for_translation(
                self.glossary, apply_filters=False
            ).count(),
            1,
        )
        pending = PendingUnitChange.objects.for_translation(
            self.glossary, apply_filters=False
        ).get()
        self.assertEqual(pending.target, "Úryvek")
        self.assertEqual(
            PendingUnitChange.objects.for_translation(
                self.glossary, apply_filters=True
            ).count(),
            1,
        )
        self.do_add_unit(
            context="",
            source_0="Pending snippet",
            target_0="Čekající",
            terminology=1,
        )
        pending_add_unit = self.glossary.unit_set.get(source="Pending snippet")
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit=pending_add_unit, add_unit=True
            ).exists()
        )
        duplicate_language_occurrence = {
            "language_code": self.glossary.language.code,
            "codes": f"{self.glossary.language_code}, duplicate",
            "filenames": f"{self.glossary.filename}, duplicate.tbx",
        }
        self.glossary_component.add_alert(
            "DuplicateLanguage", occurrences=[duplicate_language_occurrence]
        )

        response = self.client.post(cleanup_url)
        self.assertRedirects(response, f"{self.glossary.get_absolute_url()}#repository")
        alert = self.glossary_component.alert_set.get(name="DuplicateString")
        self.assertEqual(
            {
                occurrence["language_code"]
                for occurrence in alert.details["occurrences"]
            },
            {other_glossary.language.code},
        )
        duplicate_language_alert = self.glossary_component.alert_set.get(
            name="DuplicateLanguage"
        )
        self.assertEqual(
            duplicate_language_alert.details["occurrences"],
            [duplicate_language_occurrence],
        )
        self.assertEqual(
            PendingUnitChange.objects.for_translation(
                self.glossary, apply_filters=False
            ).count(),
            2,
        )
        self.assertTrue(Unit.objects.filter(pk=pending_add_unit.pk).exists())
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit=pending_add_unit, add_unit=True
            ).exists()
        )
        self.assertEqual(
            [
                context
                for context, source in tbx_source_contexts(filename)
                if source == "Snippet"
            ],
            [""],
        )

        self.glossary_component.commit_pending("test", self.user)
        self.assertEqual(
            PendingUnitChange.objects.for_translation(
                self.glossary, apply_filters=False
            ).count(),
            0,
        )

        self.assertEqual(
            [
                context
                for context, source in tbx_source_contexts(filename)
                if source == "Snippet"
            ],
            [""],
        )

        file_content = Path(filename).read_text(encoding="utf-8")
        self.assertEqual(file_content.count("<term>Snippet</term>"), 1)
        self.assertEqual(file_content.count("<term>Úryvek</term>"), 1, file_content)
        self.assertEqual(file_content.count("<term>Pending snippet</term>"), 1)
        self.assertEqual(file_content.count("<term>Čekající</term>"), 1, file_content)

    def test_file_cleanup_skips_alert_refresh_without_reparse(self) -> None:
        store = self.glossary.store
        with (
            patch.object(store, "remove_duplicate_units", return_value=[]),
            patch.object(store, "save"),
            patch.object(self.glossary, "git_commit", return_value=True),
            patch.object(self.glossary, "handle_store_change", return_value=False),
            patch.object(self.glossary, "update_single_file_import_alerts") as update,
        ):
            self.assertTrue(self.glossary.do_remove_duplicate_units(self.get_request()))
        update.assert_not_called()

    def test_file_cleanup_keeps_parse_alert_after_failed_reparse(self) -> None:
        store = self.glossary.store
        occurrence = {
            "language_code": self.glossary.language.code,
            "error": "Broken file",
            "filename": self.glossary.filename,
        }
        self.glossary_component.alerts_trigger = {"ParseError": [occurrence]}
        with (
            patch.object(store, "remove_duplicate_units", return_value=[]),
            patch.object(store, "save"),
            patch.object(self.glossary, "git_commit", return_value=True),
            patch.object(self.glossary, "handle_store_change", return_value=False),
        ):
            self.assertTrue(self.glossary.do_remove_duplicate_units(self.get_request()))

        alert = self.glossary_component.alert_set.get(name="ParseError")
        self.assertEqual(alert.details["occurrences"], [occurrence])

    def test_duplicate_pending_add_entries_commit_once(self) -> None:
        self.do_add_unit(context="")
        pending = PendingUnitChange.objects.get(
            unit__translation=self.glossary, unit__source="source"
        )
        self.assertEqual(pending.unit.context, "")

        PendingUnitChange.objects.create(
            unit=pending.unit,
            author=pending.author,
            target=pending.target,
            explanation=pending.explanation,
            source_unit_explanation=pending.source_unit_explanation,
            state=pending.state,
            add_unit=True,
        )

        self.glossary_component.commit_pending("test", None)

        filename = self.glossary.get_filename()
        if filename is None:
            self.fail("Glossary translation file is missing")
        file_content = Path(filename).read_text(encoding="utf-8")
        self.assertEqual(file_content.count("<term>source</term>"), 1)
        self.assertEqual(file_content.count("<term>překlad</term>"), 1)

    def test_pending_add_replay_commits_once(self) -> None:
        self.do_add_unit(context="")
        pending = PendingUnitChange.objects.get(
            unit__translation=self.glossary, unit__source="source"
        )
        self.assertEqual(pending.unit.context, "")

        # Simulate a retry after the pending add was already written to the file,
        # but the pending row was not deleted yet.
        self.glossary.update_units(
            [pending], self.glossary.store, self.user.get_author_name()
        )
        self.glossary.drop_store_cache()

        self.glossary_component.commit_pending("test", None)

        filename = self.glossary.get_filename()
        if filename is None:
            self.fail("Glossary translation file is missing")
        file_content = Path(filename).read_text(encoding="utf-8")
        self.assertEqual(file_content.count("<term>source</term>"), 1)
        self.assertEqual(file_content.count("<term>překlad</term>"), 1)

    def test_add_locked(self) -> None:
        unit = self.get_unit("Thank you for using Weblate.")
        with patch(
            "weblate.trans.models.translation.Translation.add_unit",
            side_effect=WeblateLockTimeoutError("locked", lock=self.component.lock),
        ):
            response = self.client.post(
                reverse("js-add-glossary", kwargs={"unit_id": unit.pk}),
                {
                    "context": "context",
                    "source_0": "source",
                    "target_0": "překlad",
                    "translation": self.glossary.pk,
                    "auto_context": 1,
                },
            )

        content = response.json()
        self.assertEqual(content["responseCode"], 423)
        self.assertIn("another background operation", content["responseDetails"])

    def test_add_result_escapes_html(self) -> None:
        unit = self.get_unit("Thank you for using Weblate.")
        response = self.client.post(
            reverse("js-add-glossary", kwargs={"unit_id": unit.pk}),
            {
                "context": "context",
                "source_0": "<script>alert(1)</script>",
                "target_0": '<img/src=x/onerror=1>"x="y',
                "translation": self.glossary.pk,
                "auto_context": 1,
            },
        )
        content = response.json()
        self.assertEqual(content["responseCode"], 200)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content["results"])
        self.assertIn("&lt;img/src=x/onerror=1&gt;&quot;x=&quot;y", content["results"])
        self.assertNotIn("<script>", content["results"])
        self.assertNotIn('<img/src=x/onerror=1>"x="y', content["results"])

    def test_terminology(self) -> None:
        start = Unit.objects.count()

        # Add single term
        with self.captureOnCommitCallbacks(execute=True):
            self.do_add_unit()

        # Verify it has been added to single language (+ source)
        unit = self.glossary_component.source_translation.unit_set.get(source="source")
        self.assertEqual(Unit.objects.count(), start + 2)
        self.assertEqual(unit.unit_set.count(), 2)

        # Enable language consistency
        self.assertEqual(unit.unit_set.count(), 2)
        self.assertEqual(Unit.objects.count(), start + 2)

        # Make it terminology
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            unit.translation.component.unload_sources()
            unit.extra_flags = "terminology"
            unit.save()

        # Verify it has been added to all languages
        self.assertEqual(Unit.objects.count(), start + 4)
        self.assertEqual(unit.unit_set.count(), 4)

        # Verify stats have been updated
        glossary_component = type(self.glossary_component).objects.get(
            pk=self.glossary_component.pk
        )
        with self.captureOnCommitCallbacks(execute=True):
            glossary_component.invalidate_cache()
        translation = glossary_component.translation_set.get(language_code="de")
        self.assertEqual(translation.stats.all, translation.unit_set.count())

        # Terminology sync should be no-op now
        sync_terminology(unit.translation.component.id, unit.translation.component)
        self.assertEqual(Unit.objects.count(), start + 4)
        self.assertEqual(unit.unit_set.count(), 4)

    def test_terminology_sync_oversized_term(self) -> None:
        """Terms already stored in the glossary are not limited when synced."""
        oversized = "B" * (MAX_NEW_TEXT_LENGTH + 1)
        # Stored directly as the repository content is not limited
        self.add_term(oversized, "Ahoj")
        # Updated directly as saving terminology flag triggers the sync
        Unit.objects.filter(
            translation=self.glossary_component.source_translation, source=oversized
        ).update(extra_flags="terminology")

        # The terms are only stored in the database, not in the files
        with patch(
            "weblate.trans.models.translation.Translation._add_unit_locked"
        ) as add_unit:
            sync_terminology(self.glossary_component.id, self.glossary_component)

        self.assertTrue(add_unit.called)
        for call in add_unit.call_args_list:
            self.assertEqual(call.args[2], [oversized])

    def test_string_management_alert_local(self) -> None:
        component = self.glossary_component
        self.assertFalse(GlossaryStringManagementDisabled.check_component(component))
        component.manage_units = False
        self.assertTrue(GlossaryStringManagementDisabled.check_component(component))
        component.is_glossary = False
        self.assertFalse(GlossaryStringManagementDisabled.check_component(component))
        component.is_glossary = True
        component.manage_units = True
        self.do_add_unit()
        component.manage_units = False
        self.assertTrue(GlossaryStringManagementDisabled.check_component(component))

    def test_string_management_alert_remote(self) -> None:
        self.do_add_unit()
        component = self.glossary_component
        component.manage_units = False
        for repo in ("https://example.com/glossary.git", "weblate://test/test"):
            with self.subTest(repo=repo):
                component.vcs = "git"
                component.repo = repo
                component.linked_component = (
                    self.component if component.is_repo_link else None
                )
                self.assertFalse(
                    GlossaryStringManagementDisabled.check_component(component)
                )
                self.glossary.unit_set.update(extra_flags="terminology")
                self.assertFalse(
                    GlossaryStringManagementDisabled.check_component(component)
                )
                sources = component.source_translation.unit_set
                sources.update(extra_flags="terminology")
                self.assertTrue(
                    GlossaryStringManagementDisabled.check_component(component)
                )
                sources.update(extra_flags="")
                self.assertFalse(
                    GlossaryStringManagementDisabled.check_component(component)
                )

    def test_string_management_alert_linked_glossary(self) -> None:
        for owner in (self.component, self.glossary_component):
            with self.subTest(owner=owner.slug):
                linked = self.create_link_existing(
                    name=f"Terms {owner.slug}",
                    slug=f"terms-{owner.slug}",
                    repo=owner.get_repo_link_url(),
                    is_glossary=True,
                )
                linked.manage_units = False
                with acting_user_context(self.user):
                    linked.save(update_fields=["manage_units"])
                name = GlossaryStringManagementDisabled.__name__
                update_alerts(linked, {name})
                alerts = linked.alert_set.filter(name=name)
                self.assertEqual(alerts.exists(), owner.is_repo_local)
                if owner.is_repo_local:
                    self.assertIn(
                        "This glossary has no remote repository",
                        alerts.get().obj.render(self.user),
                    )

    def test_string_management_alert_inherited_flags(self) -> None:
        self.do_add_unit()
        component = self.glossary_component
        for field in ("flags", "extra_flags", "translation", "component"):
            with self.subTest(field=field):
                if field in {"flags", "extra_flags"}:
                    model = component.source_translation.unit_set
                    values: dict[str, str] = {field: "terminology"}
                elif field == "translation":
                    model = component.translation_set.filter(
                        pk=component.source_translation.pk
                    )
                    values = {"check_flags": "terminology"}
                else:
                    model = type(component).objects.filter(pk=component.pk)
                    values = {"check_flags": "terminology"}
                model.update(**values)
                current = type(component).objects.get(pk=component.pk)
                current.vcs = "git"
                current.repo = "https://example.com/glossary.git"
                current.manage_units = False
                self.assertTrue(
                    GlossaryStringManagementDisabled.check_component(current)
                )
                model.update(**dict.fromkeys(values, ""))

    def test_string_management_alert_dismissal(self) -> None:
        self.do_add_unit()
        component = self.glossary_component
        component.manage_units = False
        self.enterContext(acting_user_context(self.user))
        component.save(update_fields=["manage_units"])
        name = "GlossaryStringManagementDisabled"
        update_alerts(component, {name})
        alert = component.alert_set.get(name=name)
        self.assertEqual(alert.severity, AlertSeverity.WARNING)
        self.assertFalse(alert.is_problem)
        self.assertTrue(alert.dismiss(self.user, "Maintained separately"))

        component.source_translation.unit_set.update(extra_flags="terminology")
        update_alerts(component, {name})
        alert.refresh_from_db()
        self.assertTrue(alert.is_dismissed)

        component.vcs = "git"
        component.repo = "https://example.com/glossary.git"
        update_alerts(component, {name})
        alert.refresh_from_db()
        self.assertFalse(alert.is_dismissed)

        component.source_translation.unit_set.update(extra_flags="")
        update_alerts(component, {name})
        self.assertFalse(component.alert_set.filter(name=name).exists())
        component.vcs = "local"
        component.repo = "local:"
        update_alerts(component, {name})
        alert = component.alert_set.get(name=name)
        self.assertFalse(alert.is_dismissed)
        component.manage_units = True
        update_alerts(component, {name})
        self.assertFalse(component.alert_set.filter(name=name).exists())

    def test_string_management_alert_render(self) -> None:
        component = self.glossary_component
        component.manage_units = False
        self.enterContext(acting_user_context(self.user))
        component.save(update_fields=["manage_units"])
        name = "GlossaryStringManagementDisabled"
        update_alerts(component, {name})
        alert = component.alert_set.get(name=name)
        self.assertFalse(alert.can_user_dismiss(self.user))
        self.assertNotIn("Configure", alert.obj.render(self.user))
        self.make_manager()
        self.user.clear_permissions_cache()
        self.assertTrue(alert.can_user_dismiss(self.user))
        rendered = alert.obj.render(self.user)
        self.assertIn("This glossary has no remote repository", rendered)
        self.assertIn(
            reverse("settings", kwargs={"path": component.get_url_path()})
            + "#translation",
            rendered,
        )
        self.assertIn(
            "#glossary-terminology",
            alert.obj.get_documentation_url(component, self.user),
        )
        alert.component.vcs = "git"
        alert.component.repo = "https://example.com/glossary.git"
        self.assertIn(
            "This glossary contains terms marked as terminology",
            alert.obj.render(self.user),
        )

    def test_terminology_explanation_sync(self) -> None:
        self.make_manager()
        unit = self.get_unit("Thank you for using Weblate.")
        # Add terms
        response = self.client.post(
            reverse("js-add-glossary", kwargs={"unit_id": unit.pk}),
            {
                "source_0": "source 1",
                "target_0": "target 1",
                "translation": self.glossary.pk,
                "explanation": "explained 1",
                "terminology": "1",
                "auto_context": 1,
            },
        )
        content = json.loads(response.content.decode())
        self.assertEqual(content["responseCode"], 200)

        response = self.client.post(
            reverse("js-add-glossary", kwargs={"unit_id": unit.pk}),
            {
                "source_0": "source 2",
                "target_0": "target 2",
                "translation": self.glossary.pk,
                "explanation": "explained 2",
                "terminology": "1",
                "auto_context": 1,
            },
        )
        content = json.loads(response.content.decode())
        self.assertEqual(content["responseCode"], 200)

        glossary_units = Unit.objects.filter(
            translation__component=self.glossary.component
        )

        self.assertEqual(self.glossary.unit_set.count(), 2)
        self.assertEqual(
            glossary_units.count(), 2 * self.glossary.component.translation_set.count()
        )

        self.assertEqual(
            set(
                glossary_units.filter(translation__language_code="cs").values_list(
                    "explanation", flat=True
                )
            ),
            {"explained 1", "explained 2"},
        )
        self.assertEqual(
            set(
                glossary_units.filter(translation__language_code="en").values_list(
                    "explanation", flat=True
                )
            ),
            {""},
        )

    def test_tsv(self) -> None:
        # Import file
        self.import_file(TEST_CSV)

        tsv_data = get_glossary_tsv(self.get_translation())

        handle = StringIO(tsv_data)

        reader = csv.reader(handle, "excel-tab")
        lines = list(reader)
        self.assertEqual(len(lines), 163)
        self.assertTrue(all(len(line) == 2 for line in lines))

    def test_stale_glossaries_cleanup(self) -> None:
        # setup: make glossary managed outside weblate
        self.glossary_component.repo = "git://example.com/test/project.git"
        self.glossary_component.save()

        initial_count = self.glossary_component.translation_set.count()

        # check glossary not deleted because it has a valid translation
        cleanup_stale_glossaries(self.project.id)
        self.assertEqual(self.glossary_component.translation_set.count(), initial_count)

        # delete translation: should trigger cleanup_stale_glossary task
        german = Language.objects.get(code="de")
        self.component.translation_set.get(language=german).remove(self.user)

        cleanup_stale_glossaries(self.project.id)
        self.assertEqual(self.glossary_component.translation_set.count(), initial_count)

        # make glossary managed by weblate
        self.glossary_component.repo = "local:"
        self.glossary_component.save()

        # check that one glossary has been deleted
        cleanup_stale_glossaries(self.project.id)
        self.assertEqual(
            self.glossary_component.translation_set.count(), initial_count - 1
        )

    def test_stale_glossary_translations(self) -> None:
        self.assertFalse(get_stale_glossary_translations(self.project).exists())

        self.make_glossary_language_stale("de")

        self.assertEqual(
            list(
                get_stale_glossary_translations(self.project).values_list(
                    "language_code", flat=True
                )
            ),
            ["de"],
        )

        self.enterContext(acting_user_context(self.user))
        self.glossary_component.restricted = True
        with self.captureOnCommitCallbacks(execute=True):
            self.glossary_component.save(update_fields=["restricted"])

        self.assertFalse(get_stale_glossary_translations(self.project).exists())
        cleanup_stale_glossaries(self.project)
        self.assertTrue(
            self.glossary_component.translation_set.filter(language_code="de").exists()
        )

        self.component.delete()

        self.assertFalse(get_stale_glossary_translations(self.project).exists())

    def test_unused_glossary_language_alert(self) -> None:
        glossary = self.make_glossary_language_stale("de", "unused de")

        cleanup_stale_glossaries(self.project.id)

        self.assertTrue(
            self.glossary_component.translation_set.filter(pk=glossary.pk).exists()
        )
        self.assert_unused_glossary_language_alert()

        update_alerts(self.glossary_component, {"UnusedGlossaryLanguage"})

        self.assert_unused_glossary_language_alert("de")
        alert = self.glossary_component.alert_set.get(name="UnusedGlossaryLanguage")
        removal_url = f"{glossary.get_absolute_url()}#organize"

        self.assertFalse(self.user.has_perm("translation.delete", glossary))
        self.assertNotIn(removal_url, alert.render(self.user))

        self.make_manager()
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("translation.delete", glossary))
        self.assertIn(removal_url, alert.render(self.user))

    def test_unused_glossary_language_alert_missing_translation(self) -> None:
        glossary = self.make_glossary_language_stale("de", "unused de")
        update_alerts(self.glossary_component, {"UnusedGlossaryLanguage"})
        alert = self.glossary_component.alert_set.get(name="UnusedGlossaryLanguage")
        removal_url = f"{glossary.get_absolute_url()}#organize"

        glossary.delete()
        self.make_manager()
        self.user.clear_permissions_cache()

        rendered = alert.render(self.user)
        self.assertIn("<td>de</td>", rendered)
        self.assertNotIn(removal_url, rendered)

    def test_unused_glossary_language_alert_ignores_blank_local_glossary(self) -> None:
        self.make_glossary_language_stale("de")

        update_alerts(self.glossary_component, {"UnusedGlossaryLanguage"})

        self.assert_unused_glossary_language_alert()

    def test_unused_glossary_language_alert_ignores_matching_language(self) -> None:
        update_alerts(self.glossary_component, {"UnusedGlossaryLanguage"})

        self.assert_unused_glossary_language_alert()

    def test_unused_glossary_language_alert_ignores_glossary_only_project(self) -> None:
        self.component.delete()

        update_alerts(self.glossary_component, {"UnusedGlossaryLanguage"})

        self.assert_unused_glossary_language_alert()

    def test_unused_glossary_language_alert_updates_on_removal(self) -> None:
        czech_glossary = self.make_glossary_language_stale("cs", "unused cs")
        german_glossary = self.make_glossary_language_stale("de", "unused de")
        update_alerts(self.glossary_component, {"UnusedGlossaryLanguage"})
        self.assert_unused_glossary_language_alert("cs", "de")

        with self.captureOnCommitCallbacks(execute=True):
            german_glossary.remove(self.user)

        self.assert_unused_glossary_language_alert("cs")

        with self.captureOnCommitCallbacks(execute=True):
            czech_glossary.remove(self.user)

        self.assert_unused_glossary_language_alert()

    def test_prohibited_initial_character(self) -> None:
        """Test that a prohibited initial character in views."""
        self.make_manager()
        response = self.client.post(
            reverse("new-unit", kwargs={"path": self.glossary.get_url_path()}),
            {
                "source_0": "=prohibited",
                "target_0": "target",
                "terminology": "on",
                "new-unit-form-type": "singular",
            },
            follow=True,
        )
        self.assertContains(response, "Prohibited initial character")
        self.assertContains(response, "New string has been added.")

        # add ignore flag, check warning is gone
        unit = self.glossary.unit_set.get(source="=prohibited")
        response = self.client.post(
            reverse("edit_context", kwargs={"pk": unit.pk}),
            {
                "next": reverse("translate", kwargs={"path": unit.get_url_path()}),
                "explanation": "",
                "extra_flags": "terminology,ignore-prohibited-initial-character",
            },
            follow=True,
        )
        self.assertNotContains(response, "Prohibited initial character")

    def removal_test(
        self,
        translation: Translation,
        *,
        commit: bool = False,
        expected_source: int = 0,
        **kwargs,
    ) -> None:
        self.make_manager()
        self.assertEqual(translation.unit_set.count(), 0)
        self.do_add_unit(**kwargs)
        if commit:
            self.glossary_component.commit_pending("test", None)
        self.assertEqual(translation.unit_set.count(), 1)
        unit = translation.unit_set.get(source="source")
        translation.delete_unit(None, unit)
        self.assertEqual(translation.unit_set.count(), 0)
        self.assertEqual(
            self.glossary_component.source_translation.unit_set.count(), expected_source
        )

        # Verify that reparsing will not bring the unit back
        self.glossary_component.create_translations_immediate(force=True)
        # For terminology strings, the string will reappear here
        self.assertEqual(translation.unit_set.count(), expected_source)
        self.assertEqual(
            self.glossary_component.source_translation.unit_set.count(), expected_source
        )

    def test_string_removal(self) -> None:
        self.removal_test(self.glossary)

    def test_source_string_removal(self) -> None:
        self.removal_test(self.glossary_component.source_translation)

    def test_string_removal_terminology(self) -> None:
        self.removal_test(self.glossary, terminology=1, expected_source=1)

    def test_source_string_removal_terminology(self) -> None:
        self.removal_test(self.glossary_component.source_translation, terminology=1)

    def test_string_removal_commit(self) -> None:
        self.removal_test(self.glossary, commit=True)

    def test_source_string_removal_commit(self) -> None:
        self.removal_test(self.glossary_component.source_translation, commit=True)
