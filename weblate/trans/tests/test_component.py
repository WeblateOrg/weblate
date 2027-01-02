# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for translation models."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, call, patch

import regex
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models import F
from django.template import TemplateSyntaxError
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from translate.storage.base import ParseError

from weblate.auth.models import get_anonymous, setup_project_groups
from weblate.checks.models import Check
from weblate.formats.ttkit import PoFormat
from weblate.formats.txt import AppStoreFormat, MultiparserError
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.alerts.vcs import RepositoryChanges
from weblate.trans.component_copy import replace_component_checkout
from weblate.trans.discovery import ComponentDiscovery
from weblate.trans.exceptions import FileParseError
from weblate.trans.file_format_params import get_default_params_for_file_format
from weblate.trans.models import (
    Category,
    Change,
    CommitPolicyChoices,
    Component,
    PendingUnitChange,
    Project,
    Translation,
    Unit,
    WorkflowSetting,
)
from weblate.trans.models.component import FileMaskTimeoutError, prefetch_tasks
from weblate.trans.repository_context import (
    RepositoryFollowupLockError,
    inline_repository_followups,
)
from weblate.trans.tasks import update_repository_alerts
from weblate.trans.tests.test_models import RepoTestCase
from weblate.trans.tests.test_views import (
    ComponentTestCase,
    FixtureTestCase,
    ViewTestCase,
)
from weblate.trans.tests.utils import (
    TEST_VCS_ALLOW_SCHEMES,
    RepoTestMixin,
    can_lock_repository,
    create_test_user,
    get_optional_path,
    get_test_actor,
)
from weblate.trans.util import join_plural
from weblate.utils.change_origin import acting_user_context, get_acting_user
from weblate.utils.files import PathMatchBudget, remove_tree
from weblate.utils.lock import LockScope, WeblateLockTimeoutError
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_NEEDS_CHECKING,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.tests.network import mock_dns
from weblate.vcs.base import (
    RepositoryCommandError,
    RepositoryError,
    RepositoryInternalError,
    RepositoryRecoveryEvent,
    RepositoryRedirectError,
    RepositoryTemplateError,
)
from weblate.vcs.git import GitMergeRequestBase, GitRepository
from weblate.vcs.github import GitHubInstallation
from weblate.vcs.models import VCS_REGISTRY, GitWorktreeUpdate
from weblate.vcs.worktree import GitUpdateWorktree, Phase, journal_write_connection
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from weblate.auth.models import User

HOST_KEY_MISMATCH_ERROR = """remote: @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@
remote: @    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @
remote: @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@
remote: The fingerprint for the ED25519 key sent by the remote host is
remote: SHA256:iNmxXxZ8bWlHaurIAg+U/F0CnxJ5yEZECKlMeFJcB8E.
remote: Host key for kallithea-scm.org has changed and you have requested strict checking.
remote: Host key verification failed.
"""


class ComponentTest(RepoTestCase):
    """Component object testing."""

    def test_checkout_copy_shares_only_source(self) -> None:
        source = self.create_component()
        target = self.create_po(name="copy-target", project=source.project)

        def copy(*args, **kwargs) -> None:
            self.assertTrue(can_lock_repository(source.pk, shared=True))
            self.assertFalse(can_lock_repository(source.pk))
            self.assertFalse(can_lock_repository(target.pk, shared=True))

        with patch(
            "weblate.trans.component_copy.shutil.copytree", side_effect=copy
        ) as copytree:
            self.assertTrue(replace_component_checkout(target, source))
        copytree.assert_called_once()
        self.assertTrue(can_lock_repository(target.pk))
        self.assertTrue(can_lock_repository(source.pk))

    def test_checkout_copy_rejects_same_path(self) -> None:
        component = self.create_component()
        with self.assertRaises(ValidationError):
            replace_component_checkout(component, component)
        self.assertTrue(pathlib.Path(component.full_path, ".git").is_dir())

    def test_ensure_local_repository_skips_remote_and_linked_repositories(self) -> None:
        for vcs, repo in (
            ("git", "https://example.com/repository.git"),
            ("local", "weblate://project/source"),
        ):
            with self.subTest(vcs=vcs, repo=repo):
                component = Component(vcs=vcs, repo=repo)
                component.ensure_local_repository()
                self.assertNotIn("repository", component.__dict__)

    def test_commit_pending_without_changes_does_not_fetch_bot(self) -> None:
        component = self.create_component()
        with patch("weblate.auth.models.User.objects.get_or_create_bot") as get_bot:
            self.assertTrue(component.commit_pending("test", None))
        get_bot.assert_not_called()

    def test_commit_pending_uses_linked_project_policy(self) -> None:
        component = self.create_component()
        project = component.project
        project.commit_policy = CommitPolicyChoices.WITHOUT_NEEDS_EDITING
        project.save()
        other_project = self.create_project(
            name="Other",
            slug="other",
            commit_policy=CommitPolicyChoices.APPROVED_ONLY,
            translation_review=True,
        )
        linked = Component.objects.create(
            project=other_project,
            name="Linked",
            slug="linked",
            repo=component.get_repo_link_url(),
            file_format="po",
            filemask="po-duplicates/*.dpo",
        )
        translation = linked.translation_set.get(language_code="cs")
        WorkflowSetting.objects.create(
            project=other_project,
            language=translation.language,
            translation_review=False,
        )
        user = create_test_user()
        owner_unit = component.translation_set.get(
            language_code="cs"
        ).unit_set.order_by("pk")[0]
        owner_unit.translate(user, "Owner needs editing\n", STATE_FUZZY)
        unit = translation.unit_set.order_by("pk")[0]
        unit.translate(user, "Linked needs editing\n", STATE_FUZZY)
        reviewed_translation = linked.translation_set.get(language_code="de")
        reviewed = reviewed_translation.unit_set.order_by("pk")[0]
        reviewed.translate(user, "First translation\n", STATE_TRANSLATED)
        reviewed.translate(user, "Approved translation\n", STATE_APPROVED)
        reviewed.translate(user, "Unapproved update\n", STATE_FUZZY)

        eligible = PendingUnitChange.objects.for_component(
            component, apply_filters=True, include_linked=True
        )
        self.assertEqual(eligible.filter(unit=unit).count(), 1)
        self.assertFalse(eligible.filter(unit=owner_unit).exists())
        self.assertEqual(
            list(
                eligible.filter(unit=reviewed)
                .order_by("timestamp")
                .values_list("state", flat=True)
            ),
            [STATE_TRANSLATED, STATE_APPROVED],
        )
        self.assertTrue(
            PendingUnitChange.objects.find_committable_components(hours=0)
            .filter(pk=component.pk)
            .exists()
        )
        component.commit_pending("test", user)
        self.assertFalse(PendingUnitChange.objects.filter(unit=unit).exists())
        self.assertTrue(PendingUnitChange.objects.filter(unit=owner_unit).exists())
        self.assertEqual(PendingUnitChange.objects.filter(unit=reviewed).count(), 1)
        for changed, expected in (
            (unit, "Linked needs editing\n"),
            (reviewed, "Approved translation\n"),
        ):
            fresh = Translation.objects.get(pk=changed.translation_id)
            stored, _ = fresh.store.find_unit(changed.context, changed.source)
            self.assertEqual(stored.target, expected)
        self.assertFalse(
            PendingUnitChange.objects.find_committable_components(hours=0)
            .filter(pk=component.pk)
            .exists()
        )

    def test_commit_pending_preloads_workflows(self) -> None:
        component = self.create_component()
        project = component.project
        project.commit_policy = CommitPolicyChoices.APPROVED_ONLY
        project.translation_review = True
        project.source_review = True
        project.save()
        other_project = self.create_project(
            name="Other",
            slug="other",
            commit_policy=CommitPolicyChoices.APPROVED_ONLY,
            translation_review=True,
            source_review=False,
        )
        linked = Component.objects.create(
            project=other_project,
            name="Linked",
            slug="linked",
            repo=component.get_repo_link_url(),
            file_format="po",
            filemask="po-duplicates/*.dpo",
        )
        czech = Language.objects.get(code="cs")
        german = Language.objects.get(code="de")
        WorkflowSetting.objects.create(language=czech, translation_review=False)
        WorkflowSetting.objects.create(language=german, translation_review=False)
        local = WorkflowSetting.objects.create(
            project=project, language=czech, translation_review=True
        )
        user = create_test_user()
        translations = list(
            Translation.objects.filter(component__in=[component, linked])
        )
        self.assertGreaterEqual(len(translations), 4)
        for translation in translations:
            PendingUnitChange.objects.create(
                unit=translation.unit_set.order_by("pk")[0],
                author=user,
                state=STATE_APPROVED,
            )

        # Start with a fresh component and project-language cache, as background
        # commits do. Check the actual instances passed into the commit loop.
        component = Component.objects.get(pk=component.pk)
        seen = set()

        def check_workflow(translation, reason, author) -> bool:
            with self.assertNumQueries(0):
                setting = translation.workflow_settings
                review = translation.enable_review
            if translation.is_source or translation.language_id == czech.pk:
                expected = translation.component.project_id == project.pk
            else:
                expected = translation.language_id != german.pk
            self.assertEqual(review, expected, translation.full_slug)
            if translation.component.project_id == project.pk:
                if translation.language_id == czech.pk:
                    self.assertEqual(setting, local)
                elif translation.is_source:
                    self.assertIsNone(setting)
                    self.assertIs(translation, component.source_translation)
            seen.add(translation.pk)
            return False

        with (
            patch.object(
                Translation,
                "_commit_pending",
                autospec=True,
                side_effect=check_workflow,
            ),
            CaptureQueriesContext(connection) as queries,
        ):
            component.commit_pending("test", user)
        self.assertEqual(seen, {translation.pk for translation in translations})
        workflow_queries = [
            query
            for query in queries
            if query["sql"].startswith('SELECT "trans_workflowsetting".')
        ]
        self.assertEqual(len(workflow_queries), 2)

    def test_prefetch_tasks_preserves_page(self) -> None:
        component = self.create_po()
        page = Paginator(
            Component.objects.filter(pk=component.pk).order_by("pk"), 1
        ).page(1)

        self.assertIs(prefetch_tasks(page), page)
        self.assertEqual(list(page), [component])

    def test_select_for_update_uses_component_only_no_key_lock(self) -> None:
        queryset = Component.objects.select_for_update()

        self.assertTrue(queryset.query.select_for_update)
        self.assertEqual(queryset.query.select_for_update_of, ("self",))
        self.assertTrue(queryset.query.select_for_no_key_update)

    def test_handle_repository_recovery_records_change_and_clears_alert(self) -> None:
        component = self.create_component()
        component.add_alert("RepositoryOperationFailure", error="failed")

        component.handle_repository_recovery(
            [RepositoryRecoveryEvent(operation="rebase", details={"branch": "main"})]
        )

        change = component.change_set.get(action=ActionEvents.REPO_CLEANUP)
        self.assertEqual(
            change.details,
            {
                "recovery": True,
                "operation": "rebase",
                "branch": "main",
                "change_origin": {"scope": "system"},
            },
        )
        self.assertFalse(
            component.alert_set.filter(name="RepositoryOperationFailure").exists()
        )

    def test_persist_repository_redirect_uses_repository_bot(self) -> None:
        component = self.create_component()
        old_url = "https://redirect-secret:@git.example/owner/repo"
        canonical_url = "https://redirect-secret:@git.example/owner/repo.git"
        Component.objects.filter(pk=component.pk).update(repo=old_url)
        component.repo = old_url
        repository = component.repository

        with patch.object(repository, "configure_remote") as configure_remote:
            changed = component.persist_repository_redirect(
                "repo",
                RepositoryRedirectError(old_url, canonical_url, 301),
            )

        self.assertTrue(changed)
        component.refresh_from_db()
        self.assertEqual(component.repo, canonical_url)
        configure_remote.assert_called_once_with(
            canonical_url,
            component.push,
            component.branch,
        )
        change = component.change_set.get(
            action=ActionEvents.COMPONENT_SETTING_CHANGE,
            target="repo",
        )
        self.assertEqual(change.user.username, "weblate:repository")
        self.assertEqual(change.author.username, "weblate:repository")
        self.assertEqual(change.user.full_name, "Repository maintenance")
        self.assertEqual(
            change.details,
            {
                "field": "repo",
                "old": "https://git.example/owner/repo",
                "target": "https://git.example/owner/repo.git",
                "automatic": True,
                "reason": "http_redirect",
                "change_origin": {"scope": "system"},
            },
        )

    def test_validate_update_stages_repository_redirect(self) -> None:
        component = self.create_component()
        saved_url = component.repo
        original_url = "https://git.example/owner/repo"
        canonical_url = f"{original_url}.git"
        component.repo = original_url
        component.branch = "redirected"
        component.drop_repository_cache()
        repository = component.repository
        repository.__dict__["last_remote_revision"] = None
        repository.last_output = ""

        with (
            patch.object(
                component,
                "update_remote_repository",
                side_effect=[
                    (
                        None,
                        RepositoryRedirectError(
                            original_url,
                            canonical_url,
                            301,
                        ),
                    ),
                    (None, None),
                ],
            ) as update_remote,
            patch.object(repository, "configure_remote") as configure_remote,
        ):
            updated = component.update_remote_branch(validate=True)

        self.assertTrue(updated)
        self.assertEqual(update_remote.call_count, 2)
        self.assertEqual(component.repo, canonical_url)
        self.assertEqual(
            component.repository_redirect_changes,
            [("repo", original_url, canonical_url)],
        )
        self.assertEqual(Component.objects.get(pk=component.pk).repo, saved_url)
        configure_remote.assert_called_once_with(
            canonical_url,
            component.push,
            component.branch,
        )

    def test_handle_repository_recovery_failure_adds_alert(self) -> None:
        component = self.create_component()

        component.handle_repository_recovery_failure(
            RepositoryError(128, "fatal: rebase abort failed")
        )

        alert = component.alert_set.get(name="RepositoryOperationFailure")
        self.assertIn("fatal: rebase abort failed", alert.details["error"])

    def test_clean_lock_recovery_clears_stale_failure_alert(self) -> None:
        component = self.create_component()
        component.add_alert("RepositoryOperationFailure", error="failed")
        repository = component.repository
        recover_lock_session = Mock(return_value=[])

        with (
            patch.object(repository, "recover_lock_session", recover_lock_session),
            repository.lock,
        ):
            pass

        recover_lock_session.assert_called_once_with()
        self.assertFalse(
            component.alert_set.filter(name="RepositoryOperationFailure").exists()
        )

    def test_reset_bypasses_failed_repository_recovery(self) -> None:
        component = self.create_component()
        repository = component.repository

        def reset_repository_to_remote(request, user, *, keep_changes: bool) -> str:
            with repository.lock:
                return "old"

        with (
            patch.object(
                repository,
                "recover_lock_session",
                side_effect=RepositoryError(128, "fatal: rebase abort failed"),
            ) as recover_lock_session,
            patch.object(
                component,
                "reset_repository_to_remote",
                side_effect=reset_repository_to_remote,
            ),
        ):
            self.assertTrue(component.do_reset(None))

        recover_lock_session.assert_not_called()

    def test_inline_reset_marks_followup_lock_contention(self) -> None:
        component = self.create_component()
        lock_timeout = WeblateLockTimeoutError("locked", lock=component.lock)

        with (
            self.assertRaises(RepositoryFollowupLockError) as raised,
            patch.object(
                component, "reset_repository_to_remote", return_value="previous-head"
            ),
            patch(
                "weblate.trans.tasks.perform_component_commit",
                side_effect=lock_timeout,
            ),
            inline_repository_followups(),
        ):
            component.do_reset(None, keep_changes=True)

        self.assertEqual(raised.exception.followup, "reset-keep")
        self.assertEqual(raised.exception.previous_head, "previous-head")

    def test_inline_update_marks_followup_lock_contention(self) -> None:
        component = self.create_component()
        lock_timeout = WeblateLockTimeoutError("locked", lock=component.lock)

        with (
            self.assertRaises(RepositoryFollowupLockError) as raised,
            patch.object(component, "store_background_task"),
            patch.object(component, "configure_repo"),
            patch.object(component, "update_remote_branch", return_value=True),
            patch.object(component, "configure_branch"),
            patch.object(component, "repo_needs_merge", return_value=True),
            patch.object(component, "needs_commit_upstream", return_value=False),
            patch.object(component, "update_branch", return_value=True),
            patch.object(component, "finish_update", side_effect=lock_timeout),
            inline_repository_followups(),
        ):
            component.do_update(None)

        self.assertEqual(raised.exception.followup, "pull")

    def verify_component(
        self,
        component: Component,
        translations: int,
        lang: str | None = None,
        units: int = 0,
        unit: str = "Hello, world!\n",
        source_units: int | None = None,
    ) -> None:
        if source_units is None:
            source_units = units
        # Validation
        component.full_clean()
        # Correct path
        self.assertTrue(os.path.exists(component.full_path))
        # Count translations
        self.assertEqual(component.translation_set.count(), translations)
        if lang is not None:
            # Grab translation
            translation = component.translation_set.get(language_code=lang)
            # Count units in it
            self.assertEqual(translation.unit_set.count(), units)
            # Check whether unit exists
            if units:
                self.assertTrue(
                    translation.unit_set.filter(source=unit).exists(),
                    msg="Unit not found, all units: {}".format(
                        "\n".join(translation.unit_set.values_list("source", flat=True))
                    ),
                )
            # Verify that units have valid link to source (non-self)
            if lang != component.source_language.code:
                self.assertFalse(
                    translation.unit_set.filter(source_unit_id=F("id")).exists()
                )

        if component.has_template():
            self.assertEqual(component.source_translation.filename, component.template)
        # Count units in the source language
        self.assertEqual(component.source_translation.unit_set.count(), units)
        # Count translated units in the source language
        self.assertEqual(
            component.source_translation.unit_set.filter(
                state__gte=STATE_TRANSLATED
            ).count(),
            source_units,
        )
        # Verify that source units have valid link to source
        self.assertFalse(
            component.source_translation.unit_set.exclude(
                source_unit_id=F("id")
            ).exists()
        )

    def test_create(self) -> None:
        component = self.create_component()
        self.verify_component(component, 4, "cs", 4)
        self.assertTrue(os.path.exists(component.full_path))
        unit = Unit.objects.get(
            source="Hello, world!\n", translation__language__code="en"
        )
        self.assertEqual(unit.state, STATE_READONLY)
        self.assertEqual(unit.target, "Hello, world!\n")
        unit = Unit.objects.get(
            source="Hello, world!\n", translation__language__code="cs"
        )
        self.assertEqual(unit.state, STATE_EMPTY)

    def test_direct_create_explicit_license_disables_inheritance(self) -> None:
        project = self.create_project()
        repo = self.format_test_repo_url(self.git_repo_path)

        with override_settings(CREATE_GLOSSARIES=self.CREATE_GLOSSARIES):
            component = Component.objects.create(
                name="Licensed",
                slug="licensed",
                project=project,
                repo=repo,
                push=repo,
                branch=VCS_REGISTRY["git"].get_remote_branch(repo),
                filemask="po/*.po",
                file_format="po",
                new_lang="contact",
                push_on_commit=False,
                license="GPL-3.0-or-later",
            )

        self.assertFalse(component.inherit_license)
        self.assertEqual(component.effective_license, "GPL-3.0-or-later")

    def test_create_dot(self) -> None:
        component = self._create_component("po", "./po/*.po")
        self.verify_component(component, 4, "cs", 4)
        self.assertTrue(os.path.exists(component.full_path))
        self.assertEqual("po/*.po", component.filemask)

    def test_create_iphone(self) -> None:
        component = self.create_iphone()
        self.verify_component(component, 2, "cs", 4)

    def test_create_ts(self) -> None:
        component = self.create_ts("-translated")
        self.verify_component(component, 2, "cs", 4)

        unit = Unit.objects.get(
            source__startswith="Orangutan", translation__language_code="cs"
        )
        self.assertTrue(unit.is_plural)
        self.assertFalse(unit.translated)
        self.assertFalse(unit.fuzzy)

        unit = Unit.objects.get(
            source__startswith="Hello", translation__language_code="cs"
        )
        self.assertFalse(unit.is_plural)
        self.assertTrue(unit.translated)
        self.assertFalse(unit.fuzzy)
        self.assertEqual(unit.target, "Hello, world!\n")

        unit = Unit.objects.get(
            source__startswith="Thank ", translation__language_code="cs"
        )
        self.assertFalse(unit.is_plural)
        self.assertFalse(unit.translated)
        self.assertTrue(unit.fuzzy)
        self.assertEqual(unit.target, "Thanks")

    def test_create_ts_mono(self) -> None:
        component = self.create_ts_mono()
        self.verify_component(component, 2, "cs", 4)

    def test_create_appstore(self) -> None:
        component = self.create_appstore()
        self.verify_component(
            component, 2, "cs", 3, "Weblate - continuous localization"
        )

    def test_appstore_validates_nested_files(self) -> None:
        component = self.create_appstore()
        translation = component.source_translation
        metadata_path = pathlib.Path(translation.get_filename())
        linked_path = metadata_path / "linked.txt"
        outside_path = pathlib.Path(component.full_path).with_name(
            f"{component.slug}-outside"
        )
        outside_path.mkdir()
        self.addCleanup(remove_tree, outside_path, True)
        secret_path = outside_path / "secret"
        secret_path.write_text("TOPSECRET\n", encoding="utf-8")
        linked_path.symlink_to(secret_path)

        with self.assertRaisesMessage(
            MultiparserError, "Invalid symbolic link in a repository."
        ):
            translation.load_store()

        linked_path.unlink()
        outside_directory = outside_path / "antifeatures"
        outside_directory.mkdir()
        (outside_directory / "tracking.txt").write_text("TOPSECRET\n", encoding="utf-8")
        linked_directory = metadata_path / "antifeatures"
        linked_directory.symlink_to(outside_directory, target_is_directory=True)

        with self.assertRaisesMessage(
            MultiparserError, "Invalid symbolic link in a repository."
        ):
            translation.load_store()

        linked_directory.unlink()
        linked_path.symlink_to(pathlib.Path(component.full_path, ".git", "config"))
        with self.assertRaisesMessage(
            MultiparserError,
            "File path is in a restricted location in the repository.",
        ):
            translation.load_store()

        linked_path.unlink()
        shared_path = pathlib.Path(component.full_path, "shared-metadata")
        shared_path.write_text("Repository content\n", encoding="utf-8")
        linked_path.symlink_to(shared_path)

        store = translation.load_store()
        self.assertIn("Repository content", [unit.text for unit in store.store.units])

    def test_appstore_parse_version(self) -> None:
        component = self.create_appstore()
        translation = component.source_translation
        with patch.object(AppStoreFormat, "parse_version", 0):
            translation.store_hash()

        translation.refresh_from_db()
        self.assertTrue(translation.check_sync())
        translation.refresh_from_db()
        self.assertTrue(translation.revision.split(",", maxsplit=1)[0].endswith(":1"))

    def test_po_parse_version(self) -> None:
        component = self.create_component()
        translation = component.translation_set.get(language_code="cs")
        with patch.object(PoFormat, "parse_version", 0):
            translation.store_hash()

        translation.refresh_from_db()
        self.assertTrue(translation.check_sync())
        translation.refresh_from_db()
        self.assertTrue(translation.revision.split(",", maxsplit=1)[0].endswith(":1"))

    def test_create_po_pot(self) -> None:
        component = self._create_component("po", "po/*.po", new_base="po/project.pot")
        self.verify_component(component, 4, "cs", 4)
        unit = Unit.objects.get(
            source="Hello, world!\n", translation__language__code="en"
        )
        self.assertEqual(unit.state, STATE_READONLY)
        self.assertEqual(unit.target, "Hello, world!\n")
        unit = Unit.objects.get(
            source="Hello, world!\n", translation__language__code="cs"
        )
        self.assertEqual(unit.state, STATE_EMPTY)

    def test_is_gettext_po_template_pot(self) -> None:
        component = self.create_po(new_base="po/project.pot")

        self.assertTrue(component.is_gettext_po_template())

    def test_is_gettext_po_template_po_excluded_by_language_regex(self) -> None:
        component = self._create_component(
            "po",
            "locale/*/LC_MESSAGES/django.po",
            new_base="locale/en/LC_MESSAGES/django.po",
            language_regex="^(?!en$).+$",
        )

        self.assertTrue(component.is_gettext_po_template())

    def test_is_gettext_po_template_po_included_by_language_regex(self) -> None:
        component = self._create_component(
            "po",
            "locale/*/LC_MESSAGES/django.po",
            new_base="locale/en/LC_MESSAGES/django.po",
        )

        self.assertFalse(component.is_gettext_po_template())

    def test_is_gettext_po_template_po_outside_filemask(self) -> None:
        component = self.create_po(new_base="locale/en/LC_MESSAGES/django.po")

        self.assertFalse(component.is_gettext_po_template())

    def test_is_gettext_po_template_non_po_component(self) -> None:
        component = self.create_po()
        component.file_format = "json"
        component.new_base = "po/project.pot"

        self.assertFalse(component.is_gettext_po_template())

    def test_is_gettext_po_template_invalid_language_regex(self) -> None:
        component = self._create_component(
            "po",
            "locale/*/LC_MESSAGES/django.po",
            new_base="locale/en/LC_MESSAGES/django.po",
            language_regex="^(?!en$).+$",
        )
        component.language_regex = "[-"

        self.assertFalse(component.is_gettext_po_template())

    def test_create_po_template(self) -> None:
        component = self._create_component(
            "po",
            "locale/*/LC_MESSAGES/django.po",
            new_base="locale/en/LC_MESSAGES/django.po",
            language_regex="^(?!en$).+$",
        )
        base = pathlib.Path(component.full_path)
        en_filename = base / "locale" / "en" / "LC_MESSAGES" / "django.po"
        cs_filename = base / "locale" / "cs" / "LC_MESSAGES" / "django.po"
        en_filename.parent.mkdir(parents=True, exist_ok=True)
        cs_filename.parent.mkdir(parents=True, exist_ok=True)
        en_filename.write_text(
            'msgid ""\n'
            'msgstr ""\n'
            '"Project-Id-Version: test\\n"\n'
            '"Language: en\\n"\n'
            '"Content-Type: text/plain; charset=UTF-8\\n"\n'
            '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n'
            "\n"
            "#: example.py:1\n"
            'msgid "Hello"\n'
            'msgstr ""\n',
            encoding="utf-8",
        )
        cs_filename.write_text(
            'msgid ""\n'
            'msgstr ""\n'
            '"Project-Id-Version: test\\n"\n'
            '"Language: cs\\n"\n'
            '"Content-Type: text/plain; charset=UTF-8\\n"\n'
            '"Plural-Forms: nplurals=3; '
            'plural=(n==1) ? 0 : (n>=2 && n<=4) ? 1 : 2;\\n"\n'
            "\n"
            "#: example.py:1\n"
            'msgid "Hello"\n'
            'msgstr "Ahoj"\n',
            encoding="utf-8",
        )

        component.create_translations_immediate(force=True)
        component.refresh_from_db()
        component.__dict__.pop("source_translation", None)

        self.verify_component(component, 2, "cs", 1, "Hello")
        self.assertEqual(component.source_translation.filename, component.new_base)

    def test_create_filtered(self) -> None:
        component = self._create_component("po", "po/*.po", language_regex="^cs$")
        self.verify_component(component, 2, "cs", 4)

    def test_create_po(self) -> None:
        component = self.create_po()
        self.verify_component(component, 4, "cs", 4)

    def test_create_srt(self) -> None:
        component = self.create_srt()
        self.verify_component(component, 2, "cs", 4, "Hello, world!")

    @override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
    def test_create_po_mercurial(self) -> None:
        component = self.create_po_mercurial()
        self.verify_component(component, 4, "cs", 4)

    def test_create_po_branch(self) -> None:
        component = self.create_po_branch()
        self.verify_component(component, 4, "cs", 4)

    @override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
    def test_create_po_mercurial_branch(self) -> None:
        component = self.create_po_mercurial_branch()
        self.verify_component(component, 4, "cs", 4)

    def test_create_po_push(self) -> None:
        component = self.create_po_push()
        self.verify_component(component, 4, "cs", 4)

    @override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
    def test_create_po_svn(self) -> None:
        component = self.create_po_svn()
        self.verify_component(component, 4, "cs", 4)

    def test_create_po_empty(self) -> None:
        component = self.create_po_empty()
        self.verify_component(component, 1, "en", 4)
        unit = Unit.objects.get(source="Hello, world!\n")
        self.assertEqual(unit.state, STATE_READONLY)
        self.assertEqual(unit.target, "Hello, world!\n")

    def test_create_po_link(self) -> None:
        component = self.create_po_link()
        self.assertEqual(
            set(component.translation_set.values_list("language_code", flat=True)),
            {"en", "cs", "de", "it"},
        )
        self.verify_component(component, 4, "cs", 4)

    def test_create_po_mono(self) -> None:
        component = self.create_po_mono()
        self.verify_component(component, 4, "cs", 4)

    def test_create_android(self) -> None:
        component = self.create_android()
        self.verify_component(component, 2, "cs", 4)

    def test_create_android_broken(self) -> None:
        component = self.create_android(suffix="-broken")
        self.verify_component(component, 1, "en", 4)

    def test_create_json(self) -> None:
        component = self.create_json()
        self.verify_component(component, 2, "cs", 4)

    def test_create_json_mono(self) -> None:
        component = self.create_json_mono()
        self.verify_component(component, 2, "cs", 4)

    def test_create_json_nested(self) -> None:
        component = self.create_json_mono(suffix="nested")
        self.verify_component(component, 2, "cs", 4)

    def test_create_json_webextension(self) -> None:
        component = self.create_json_webextension()
        self.verify_component(component, 2, "cs", 4)

    def test_create_json_intermediate(self) -> None:
        component = self.create_json_intermediate()
        # The English one should have source from intermediate
        # Only 3 source units are "translated" here
        self.verify_component(component, 2, "en", 4, "Hello world!\n", source_units=3)
        # For Czech the English source string should be used
        self.verify_component(component, 2, "cs", 4, source_units=3)
        # Verify source strings are loaded from correct file
        translation = component.translation_set.get(language_code="cs")
        self.assertEqual(
            translation.unit_set.get(context="hello").source, "Hello, world!\n"
        )
        self.assertEqual(
            translation.unit_set.get(context="thanks").source,
            "Thank you for using Weblate.",
        )
        # Verify source units
        unit = component.source_translation.unit_set.get(context="hello")
        self.assertEqual(unit.source, "Hello world!\n")
        self.assertEqual(unit.target, "Hello, world!\n")

    def test_component_screenshot_filemask(self) -> None:
        component = self._create_component(
            "json", "intermediate/*.json", screenshot_filemask="screenshots/*.png"
        )
        self.assertEqual(component.screenshot_filemask, "screenshots/*.png")

    def test_switch_json_intermediate(self) -> None:
        component = self._create_component(
            "json",
            "intermediate/*.json",
            "intermediate/dev.json",
            language_regex="^cs$",
        )
        translation = component.translation_set.get(language_code="cs")
        self.assertEqual(
            translation.unit_set.get(context="hello").source, "Hello world!\n"
        )
        self.assertEqual(
            translation.unit_set.get(context="thanks").source,
            "Thanks for using Weblate.",
        )
        component.intermediate = "intermediate/dev.json"
        component.template = "intermediate/en.json"
        component.save()
        translation = component.translation_set.get(language_code="cs")
        self.assertEqual(
            translation.unit_set.get(context="hello").source, "Hello, world!\n"
        )
        self.assertEqual(
            translation.unit_set.get(context="thanks").source,
            "Thank you for using Weblate.",
        )

    def test_create_json_intermediate_empty(self) -> None:
        # This should automatically create empty English file
        component = self.create_json_intermediate_empty()
        # The English one should have source from intermediate and no translated units
        self.verify_component(component, 1, "en", 4, "Hello world!\n", source_units=0)

    def test_create_joomla(self) -> None:
        component = self.create_joomla()
        self.verify_component(component, 3, "cs", 4)

    def test_create_ini(self) -> None:
        component = self.create_ini()
        self.verify_component(component, 2, "cs", 4, "Hello, world!\\n")

    def test_create_tsv_simple(self) -> None:
        component = self._create_component("csv-simple", "tsv/*.txt")
        self.verify_component(component, 2, "cs", 4, "Hello, world!")

    def test_create_tsv_simple_iso(self) -> None:
        component = self._create_component(
            "csv-simple",
            "tsv/*.txt",
            file_format_params={"csv_simple_encoding": "iso-8859-1"},
        )
        self.verify_component(component, 2, "cs", 4, "Hello, world!")

    def test_create_csv(self) -> None:
        component = self.create_csv()
        self.verify_component(component, 2, "cs", 4)

    def test_create_csv_mono(self) -> None:
        component = self.create_csv_mono()
        self.verify_component(component, 2, "cs", 4)

    def test_create_php_mono(self) -> None:
        component = self.create_php_mono()
        self.verify_component(component, 2, "cs", 4)

    def test_create_tsv(self) -> None:
        component = self.create_tsv()
        self.verify_component(component, 2, "cs", 4, "Hello, world!")

    def test_create_java(self) -> None:
        component = self.create_java()
        self.verify_component(component, 3, "cs", 4)

    def test_create_xliff(self) -> None:
        component = self.create_xliff()
        self.verify_component(component, 2, "cs", 4)

    def test_create_xliff_complex(self) -> None:
        component = self.create_xliff("complex")
        self.verify_component(component, 2, "cs", 4)

    def test_create_xliff_mono(self) -> None:
        component = self.create_xliff_mono()
        self.verify_component(component, 2, "cs", 4)

    def test_create_xliff_dph(self) -> None:
        component = self.create_xliff(
            "DPH", source_language=Language.objects.get(code="cs")
        )
        self.verify_component(component, 2, "en", 9, "DPH")

    def test_create_xliff_empty(self) -> None:
        component = self.create_xliff(
            "EMPTY", source_language=Language.objects.get(code="cs")
        )
        self.verify_component(component, 2, "en", 6, "DPH")

    def test_create_xliff_resname(self) -> None:
        component = self.create_xliff(
            "Resname", source_language=Language.objects.get(code="cs")
        )
        self.verify_component(component, 2, "en", 2, "Hi")

    def test_create_xliff_only_resname(self) -> None:
        component = self.create_xliff("only-resname")
        self.verify_component(component, 2, "cs", 4)

    def test_create_resx(self) -> None:
        component = self.create_resx()
        self.verify_component(component, 2, "cs", 4)

    def test_create_yaml(self) -> None:
        component = self.create_yaml()
        self.verify_component(component, 2, "cs", 4)

    def test_create_ruby_yaml(self) -> None:
        component = self.create_ruby_yaml()
        self.verify_component(component, 2, "cs", 4)

    def test_create_dtd(self) -> None:
        component = self.create_dtd()
        self.verify_component(component, 2, "cs", 4)

    def test_create_html(self) -> None:
        component = self.create_html()
        self.verify_component(component, 2, "cs", 4, unit="Hello, world!")

    def test_create_idml(self) -> None:
        component = self.create_idml()
        self.verify_component(
            component,
            1,
            "en",
            5,
            unit="""<g id="0"><g id="1">THE HEADLINE HERE</g></g>""",
        )

    def test_create_odt(self) -> None:
        component = self.create_odt()
        self.verify_component(component, 2, "cs", 4, unit="Hello, world!")

    def test_create_winrc(self) -> None:
        component = self.create_winrc()
        self.verify_component(component, 2, "cs-CZ", 4)

    def test_create_tbx(self) -> None:
        component = self.create_tbx()
        self.verify_component(component, 2, "cs", 5, unit="address bar")

        translation = component.translation_set.get(language_code="cs")
        unit = translation.unit_set.get(
            source=join_plural(["application", "application program"])
        )
        self.assertEqual(unit.get_target_plurals(), ["aplikace", "aplikační program"])
        self.assertEqual(
            unit.source_unit.explanation,
            "a computer program designed for a specific task or use",
        )

    def test_link(self) -> None:
        component = self.create_link()
        self.verify_component(component, 4, "cs", 4)

    def test_flags(self) -> None:
        """Translation flags validation."""
        component = self.create_component()
        component.full_clean()

        component.check_flags = "ignore-inconsistent"
        component.full_clean()

        component.check_flags = "rst-text,ignore-inconsistent"
        component.full_clean()

        component.check_flags = "nonsense"
        with self.assertRaisesMessage(
            ValidationError,
            'Invalid translation flag: "nonsense"',
        ):
            component.full_clean()

        component.check_flags = "rst-text,ignore-nonsense"
        with self.assertRaisesMessage(
            ValidationError,
            'Invalid translation flag: "ignore-nonsense"',
        ):
            component.full_clean()

    def test_lang_code_template(self) -> None:
        component = Component(project=Project())
        component.filemask = "Solution/Project/Resources.*.resx"
        component.template = "Solution/Project/Resources.resx"
        self.assertEqual(
            component.get_lang_code("Solution/Project/Resources.resx"), "en"
        )

    def test_switch_branch(self) -> None:
        component = self.create_po()
        # Switch to translation branch
        self.verify_component(component, 4, "cs", 4)
        component.branch = "translations"
        component.filemask = "translations/*.po"
        component.clean()
        with self.captureOnCommitCallbacks(execute=True):
            component.save()
        self.verify_component(component, 4, "cs", 4)
        # Switch back to main branch
        component.branch = "main"
        component.filemask = "po/*.po"
        component.clean()
        with self.captureOnCommitCallbacks(execute=True):
            component.save()
        self.verify_component(component, 4, "cs", 4)

    @override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
    def test_switch_branch_mercurial(self) -> None:
        component = self.create_po_mercurial()
        # Switch to translation branch
        self.verify_component(component, 4, "cs", 4)
        component.branch = "translations"
        component.filemask = "translations/*.po"
        component.clean()
        component.save()
        self.verify_component(component, 4, "cs", 4)
        # Switch back to default branch
        component.branch = "default"
        component.filemask = "po/*.po"
        component.clean()
        component.save()
        self.verify_component(component, 4, "cs", 4)

    def test_update_checks(self) -> None:
        """Setting of check_flags changes checks for related units."""
        with self.captureOnCommitCallbacks(execute=True):
            component = self.create_component()
        self.assertEqual(Check.objects.count(), 3)
        check = Check.objects.filter(name="same")[0]
        component.check_flags = f"ignore-{check.name}"
        with self.captureOnCommitCallbacks(execute=True):
            component.save()
        self.assertEqual(Check.objects.count(), 0)

    def test_category_update_checks(self) -> None:
        """Moving to category changes checks inherited by related units."""
        with self.captureOnCommitCallbacks(execute=True):
            component = self.create_component()
        self.assertEqual(Check.objects.count(), 3)
        check = Check.objects.filter(name="same")[0]
        category = component.project.category_set.create(
            name="Checks", slug="checks", check_flags=f"ignore-{check.name}"
        )

        component.category = category
        with self.captureOnCommitCallbacks(execute=True):
            component.save(update_fields=["category"])

        self.assertEqual(Check.objects.count(), 0)

    def test_create_symlinks(self) -> None:
        component = self._create_component("po", "po-brokenlink/*.po")
        # - xx should not be present as it is a symlink to existing translation
        # - fr should not be present as it is a symlink out of tree
        self.assertEqual(
            set(component.translation_set.values_list("language_code", flat=True)),
            {"en", "cs", "de", "it"},
        )
        self.verify_component(component, 4, "cs", 4)

    def test_restricted_component_filename_validation_message(self) -> None:
        component = self.create_po()
        filename = os.path.join(component.full_path, ".git/config")

        with self.assertRaisesMessage(
            ValidationError,
            "File path is in a restricted location in the repository.",
        ):
            component.check_file_is_valid(filename)

    def test_excluded_component_filename_validation_allowed(self) -> None:
        component = self.create_po()
        filename = os.path.join(component.full_path, "dist/appstream/messages.pot")

        self.assertEqual(component.check_file_is_valid(filename), filename)

    def test_symlink_component_filename_validation_message(self) -> None:
        component = self.create_po()
        outside_path = pathlib.Path(component.full_path).with_name(
            f"{component.slug}-outside"
        )
        outside_path.mkdir()
        self.addCleanup(remove_tree, outside_path, True)
        (outside_path / "secrets.po").write_text("TOPSECRET\n", encoding="utf-8")

        link_path = pathlib.Path(component.full_path, "outside-link")
        os.symlink(outside_path, link_path)

        with self.assertRaisesMessage(
            ValidationError,
            "Invalid symbolic link in a repository.",
        ):
            component.check_file_is_valid(str(link_path / "secrets.po"))

    @override_settings(
        GITHUB_CREDENTIALS={
            "api.github.com": {
                "username": "test",
                "token": "token",
            }
        }
    )
    def test_vcs_validation(self) -> None:
        component = self.create_po_push()

        component.vcs = "github"

        # check push branch cannot be empty when push URL is set
        component.push_branch = ""
        with (
            patch("weblate.trans.models.Component.sync_git_repo", return_value=None),
            self.assertRaises(ValidationError) as cm,
        ):
            component.clean()
        self.assertIn(
            "Push branch cannot be empty when using pull/merge requests",
            str(cm.exception),
        )

        # check push and pull branch cannot be the same when push URL is set
        component.push_branch = "main"
        with (
            patch("weblate.trans.models.Component.sync_git_repo", return_value=None),
            self.assertRaises(ValidationError) as cm,
        ):
            component.clean()
        self.assertIn(
            "Pull and push branches cannot be the same when using pull/merge requests",
            str(cm.exception),
        )

        # valid settings
        component.push_branch = "branch"
        component.clean()

    @override_settings(
        GITHUB_CREDENTIALS={"api.github.com": {"username": "test", "token": "token"}}
    )
    def test_push_branch_change_revalidates_merge_request_settings(self) -> None:
        component = self.create_po_push()
        component.vcs = "github"
        component.push = "git@github.com:WeblateOrg/test.git"
        component.push_branch = "translations"
        component.vcs_params = {"create_merge_request": True}
        component.save(update_fields=["vcs", "push", "push_branch", "vcs_params"])

        component.push_branch = ""
        with self.assertRaisesMessage(
            ValidationError,
            "Push branch cannot be empty when using pull/merge requests",
        ):
            component.clean()

    def test_github_app_validation_requires_branch_and_clears_push(self) -> None:
        component = self.create_po()
        component.vcs = "github-app"
        component.repo = "https://github.com/test-org/repo.git"
        component.branch = ""
        component.push = "https://example.com/other/repo.git"
        component.push_branch = "translations"

        with self.assertRaises(ValidationError) as cm:
            component.clean_repo()

        self.assertIn(
            "Repository branch is required for this integration.",
            str(cm.exception),
        )
        self.assertEqual(component.push, "")
        self.assertEqual(component.push_branch, "")

        component.branch = "main"
        component.push = "https://example.com/other/repo.git"
        component.push_branch = "translations"
        workspace = Workspace.objects.create(name="GitHub App component")
        component.project.workspace = workspace
        component.project.save(update_fields=["workspace"])
        GitHubInstallation.objects.create(
            installation_id="12345",
            target_type="Organization",
            target_login="test-org",
            workspace=workspace,
            repositories=[{"full_name": "test-org/repo"}],
        )
        with patch.object(Component, "validate_repository_access", return_value=None):
            component.clean_repo()

        self.assertEqual(component.push, "")
        self.assertEqual(component.push_branch, "")

    def test_invalid_git_branch_validation(self) -> None:
        component = self.create_po()
        component.branch = "--orphan"

        with (
            patch.object(Component, "sync_git_repo") as sync_git_repo,
            self.assertRaises(ValidationError) as cm,
        ):
            component.clean()

        self.assertIn("Invalid repository branch", str(cm.exception))
        sync_git_repo.assert_not_called()

    def test_invalid_git_push_branch_validation(self) -> None:
        component = self.create_po_push()
        component.push_branch = "--orphan"

        with (
            patch.object(Component, "sync_git_repo") as sync_git_repo,
            self.assertRaises(ValidationError) as cm,
        ):
            component.clean()

        self.assertIn("Invalid push branch", str(cm.exception))
        sync_git_repo.assert_not_called()

    def test_invalid_gerrit_branch_full_ref_validation(self) -> None:
        if "gerrit" not in VCS_REGISTRY:
            self.skipTest("Gerrit not supported")
        component = self.create_po()
        component.vcs = "gerrit"
        component.branch = "refs/heads/main"

        with (
            patch("weblate.trans.models.Component.sync_git_repo", return_value=None),
            self.assertRaises(ValidationError) as cm,
        ):
            component.clean()

        error = str(cm.exception)
        self.assertIn("Invalid repository branch", error)
        self.assertIn("Use main instead of refs/heads/main", error)

    def test_gerrit_branch_allows_push_options(self) -> None:
        if "gerrit" not in VCS_REGISTRY:
            self.skipTest("Gerrit not supported")
        component = self.create_po()
        component.vcs = "gerrit"
        component.branch = "main%topic=l10n"

        with patch("weblate.trans.models.Component.sync_git_repo", return_value=None):
            component.clean()

    def test_invalid_gerrit_push_branch_full_ref_validation(self) -> None:
        if "gerrit" not in VCS_REGISTRY:
            self.skipTest("Gerrit not supported")
        component = self.create_po_push()
        component.vcs = "gerrit"
        component.push_branch = "refs/for/main"

        with (
            patch("weblate.trans.models.Component.sync_git_repo", return_value=None),
            self.assertRaises(ValidationError) as cm,
        ):
            component.clean()

        error = str(cm.exception)
        self.assertIn("Invalid push branch", error)
        self.assertIn("Use main instead of refs/for/main", error)

    def test_gerrit_push_branch_allows_push_options(self) -> None:
        if "gerrit" not in VCS_REGISTRY:
            self.skipTest("Gerrit not supported")
        component = self.create_po_push()
        component.vcs = "gerrit"
        component.push_branch = "main%topic=l10n"

        with patch("weblate.trans.models.Component.sync_git_repo", return_value=None):
            component.clean()

    def _test_maintenance(self, component: Component) -> None:
        self.verify_component(component, 4, "cs", 4)
        with component.repository.lock:
            component.repository.maintenance()
        component.create_translations_immediate(force=True)
        self.verify_component(component, 4, "cs", 4)
        with component.repository.lock:
            component.repository.cleanup()
        component.create_translations_immediate(force=True)
        self.verify_component(component, 4, "cs", 4)

    def test_maintenance_po(self) -> None:
        component = self.create_po()
        self._test_maintenance(component)

    def test_maintenance_po_branch(self) -> None:
        component = self.create_po_branch()
        self._test_maintenance(component)

    @override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
    def test_maintenance_po_mercurial(self) -> None:
        component = self.create_po_mercurial()
        self._test_maintenance(component)

    @override_settings(VCS_ALLOW_SCHEMES=TEST_VCS_ALLOW_SCHEMES)
    def test_maintenance_po_mercurial_branch(self) -> None:
        component = self.create_po_mercurial_branch()
        self._test_maintenance(component)


class AutoAddonTest(RepoTestCase):
    CREATE_GLOSSARIES = True

    @override_settings(
        DEFAULT_ADDONS={
            # Invalid addon name
            "weblate.invalid.invalid": {},
            # Duplicate (installed by file format)
            "weblate.flags.same_edit": {},
            # Not compatible
            "weblate.gettext.mo": {},
            # Missing params
            "weblate.removal.comments": {},
            # Correct
            "weblate.autotranslate.autotranslate": {
                "mode": "suggest",
                "q": "state:<translated",
                "auto_source": "mt",
                "component": "",
                "engines": ["weblate-translation-memory"],
                "threshold": "80",
            },
        }
    )
    def test_create_autoaddon(self) -> None:
        self.configure_mt()
        component = self.create_idml()
        self.assertEqual(
            set(component.addon_set.values_list("name", flat=True)),
            {
                "weblate.flags.same_edit",
                "weblate.autotranslate.autotranslate",
                "weblate.cleanup.generic",
            },
        )

    @override_settings(
        DEFAULT_ADDONS={
            "weblate.gettext.msgmerge": {},
        }
    )
    def test_create_autoaddon_msgmerge(self) -> None:
        component = self.create_po(new_base="po/project.pot")
        self.assertEqual(
            set(component.addon_set.values_list("name", flat=True)),
            {"weblate.gettext.msgmerge"},
        )
        self.assertEqual(component.count_repo_outgoing, 1)


class ComponentDeleteTest(RepoTestCase):
    """Component object deleting testing."""

    def test_delete(self) -> None:
        component = self.create_component()
        self.assertTrue(os.path.exists(component.full_path))
        component.delete()
        self.assertFalse(os.path.exists(component.full_path))
        self.assertEqual(0, Component.objects.count())

    def test_delete_link(self) -> None:
        component = self.create_link()
        main_project = Component.objects.get(slug="test")
        self.assertTrue(os.path.exists(main_project.full_path))
        component.delete()
        self.assertTrue(os.path.exists(main_project.full_path))

    def test_delete_all(self) -> None:
        component = self.create_component()
        self.assertTrue(os.path.exists(component.full_path))
        Component.objects.all().delete()
        self.assertFalse(os.path.exists(component.full_path))

    def test_delete_with_checks(self) -> None:
        """Test deleting of component with checks works."""
        component = self.create_component()
        # Introduce missing source string check. This can happen when adding new check
        # on upgrade or similar situation.
        unit = Unit.objects.filter(check__isnull=False)[0].source_unit
        unit.source = "Test..."
        unit.save(update_fields=["source"])
        self.assertEqual(unit.check_set.filter(name="ellipsis").delete()[0], 1)
        component.delete()


class ComponentChangeTest(RepoTestCase):
    """Component object change testing."""

    def test_changed_setup_preserves_pending_commit_revision(self) -> None:
        component = self.create_component()
        translation = component.translation_set.get(language_code="cs")
        unit = translation.unit_set.first()
        self.assertIsNotNone(unit)
        initial_revision = component.repository.last_revision

        unit.translate(create_test_user(), "Changed translation", STATE_TRANSLATED)
        component.edit_template = not component.edit_template
        component.save()

        component.refresh_from_db()
        current_revision = component.repository.last_revision
        self.assertNotEqual(initial_revision, current_revision)
        self.assertEqual(component.local_revision, current_revision)
        expected_processed = current_revision
        if version := component.file_format_cls.parse_version:
            expected_processed = f"{current_revision}:{version}"
        self.assertEqual(component.processed_revision, expected_processed)

    def test_changed_setup_preserves_check_settings(self) -> None:
        component = self.create_component()
        component.edit_template = not component.edit_template
        component.check_flags = "ignore-inconsistent"

        with (
            patch.object(
                Component, "schedule_update_checks", autospec=True
            ) as schedule_update_checks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            component.save()

        schedule_update_checks.assert_called_once_with(component, update_state=True)

    def test_file_format_params_change_forces_rescan(self) -> None:
        component = self._create_component("markdown", "*.md")
        component.file_format_params = {
            **component.file_format_params,
            "md_no_placeholders": True,
        }

        with (
            patch.object(Component, "commit_pending", autospec=True) as commit_pending,
            patch.object(
                Component, "create_translations", autospec=True, return_value=False
            ) as create_translations,
        ):
            component.save(update_fields=["file_format_params"])

        commit_pending.assert_called_once()
        self.assertEqual(commit_pending.call_args.args[1:], ("changed setup", None))
        create_translations.assert_called_once_with(
            component, force=True, changed_template=False
        )

    def test_equivalent_file_format_params_change_skips_rescan(self) -> None:
        component = self.create_po()
        default_params = get_default_params_for_file_format(component.file_format)

        with (
            patch.object(Component, "commit_pending", autospec=True) as commit_pending,
            patch.object(
                Component, "create_translations", autospec=True, return_value=False
            ) as create_translations,
        ):
            for file_format_params in (
                default_params,
                {**default_params, "po_line_wrap": "77"},
            ):
                component.file_format_params = file_format_params
                component.save(update_fields=["file_format_params"])

        commit_pending.assert_not_called()
        create_translations.assert_not_called()

    def test_rename(self) -> None:
        link_component = self.create_link()
        self.assertIsNotNone(link_component.linked_component)
        component = cast("Component", link_component.linked_component)
        self.enterContext(acting_user_context(get_test_actor(self)))
        self.assertTrue(Component.objects.filter(repo="weblate://test/test").exists())

        old_path = component.full_path
        self.assertTrue(os.path.exists(old_path))
        self.assertTrue(
            os.path.exists(
                component.translation_set.get(language_code="cs").get_filename()
            )
        )
        component.slug = "changed"
        component.save()
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(component.full_path))
        self.assertTrue(
            os.path.exists(
                component.translation_set.get(language_code="cs").get_filename()
            )
        )

        self.assertTrue(
            Component.objects.filter(repo="weblate://test/changed").exists()
        )
        self.assertFalse(Component.objects.filter(repo="weblate://test/test").exists())

    def test_unlink_clean(self) -> None:
        """Test changing linked component to real repo based one."""
        component = self.create_link()
        component.repo = cast("Component", component.linked_component).repo
        component.clean()
        component.save()

    def test_unlink(self) -> None:
        """Test changing linked component to real repo based one."""
        component = self.create_link()
        component.repo = cast("Component", component.linked_component).repo
        component.save()

    def test_change_project(self) -> None:
        component = self.create_component()

        # Check current path exists
        old_path = component.full_path
        self.assertTrue(os.path.exists(old_path))

        # Create target project
        second = Project.objects.create(
            name="Test2", slug="test2", web="https://weblate.org/"
        )

        # Move component
        component.project = second
        component.save()

        # Check new path exists
        new_path = component.full_path
        self.assertTrue(os.path.exists(new_path))

        # Check paths differ
        self.assertNotEqual(old_path, new_path)

    def test_change_project_preserves_unit_labels(self) -> None:
        component = self.create_component()
        original = component.project
        destination = self.create_project(name="Destination", slug="destination")
        other = self.create_po(name="Other", project=original)
        unit = component.source_translation.unit_set.earliest("pk")
        other_unit = other.source_translation.unit_set.earliest("pk")
        missing = original.label_set.create(
            name="Missing", color="blue", description="Needs a translation"
        )
        shared = original.label_set.create(name="Shared", color="green")
        conflict = original.label_set.create(name="Review", color="red")
        existing = destination.label_set.create(name="Shared", color="green")
        different = destination.label_set.create(name="Review", color="blue")
        occupied = destination.label_set.create(name="Review (test)", color="red")
        unit.labels.add(missing, shared, conflict)
        other_unit.labels.add(missing, conflict)

        with self.fixture_actor_context():
            component.project = destination
            component.save(update_fields=["project"])

        self.assertTrue(
            Unit.objects.filter(pk=unit.pk)
            .search(missing.filter_name, project=destination)
            .exists()
        )
        copied = destination.label_set.get(name="Missing")
        renamed = destination.label_set.get(name="Review (test 2)")
        self.assertEqual(copied.description, missing.description)
        self.assertEqual(copied.color, missing.color)
        self.assertEqual(renamed.color, conflict.color)
        self.assertCountEqual(unit.labels.all(), [copied, existing, renamed])
        self.assertCountEqual(other_unit.labels.all(), [missing, conflict])
        self.assertCountEqual(
            destination.label_set.all(),
            [copied, existing, different, occupied, renamed],
        )

    def test_change_to_mono(self) -> None:
        """Test switching to monolingual format on the fly."""
        component = self._create_component("po", "po-mono/*.po")
        self.assertEqual(component.translation_set.count(), 4)
        component.file_format = "po-mono"
        component.template = "po-mono/en.po"
        component.save()
        self.assertEqual(component.translation_set.count(), 4)

    def test_autolock(self) -> None:
        component = self.create_component()
        start = component.change_set.count()

        component.add_alert("MergeFailure")
        self.assertTrue(component.locked)
        # Locked event, alert added
        self.assertEqual(component.change_set.count() - start, 2)

        change = component.change_set.get(action=ActionEvents.LOCK)
        self.assertEqual(
            change.details, {"auto": True, "change_origin": {"scope": "system"}}
        )
        self.assertEqual(change.get_action_display(), "Component locked")
        self.assertEqual(
            change.get_details_display(),
            "The component was automatically locked because of an alert.",
        )

        component.add_alert("UpdateFailure")
        self.assertTrue(component.locked)
        # No other locked event, alert added
        self.assertEqual(component.change_set.count() - start, 3)

        component.delete_alert("UpdateFailure")
        self.assertTrue(component.locked)
        # No other locked event
        self.assertEqual(component.change_set.count() - start, 3)

        component.delete_alert("MergeFailure")
        self.assertFalse(component.locked)
        # Unlocked event
        self.assertEqual(component.change_set.count() - start, 4)

    def test_successful_push_unlocks_with_stale_component(self) -> None:
        component = self.create_component()
        stale_component = Component.objects.get(pk=component.pk)

        component.add_alert("PushFailure")
        self.assertTrue(component.locked)
        self.assertFalse(stale_component.locked)

        with patch.object(stale_component.repository, "push") as mocked_push:
            self.assertTrue(
                stale_component.push_repo(None, stale_component.get_push_user(None))
            )

        mocked_push.assert_called_once_with(stale_component.push_branch)
        stale_component.refresh_from_db()
        self.assertFalse(stale_component.locked)
        change = stale_component.change_set.latest("id")
        self.assertEqual(change.action, ActionEvents.UNLOCK)
        self.assertTrue(change.auto_status)

    def test_autolock_preserves_manual_lock(self) -> None:
        component = self.create_component()
        component.add_alert("PushFailure")
        component.do_lock(user=None, lock=False)
        component.do_lock(user=None)

        component.delete_alert("PushFailure")

        component.refresh_from_db()
        self.assertTrue(component.locked)
        change = component.change_set.latest("id")
        self.assertEqual(change.action, ActionEvents.LOCK)
        self.assertFalse(change.auto_status)

    def test_absent_locking_alert_does_not_lock_component(self) -> None:
        component = self.create_component()

        with patch.object(
            Component.objects,
            "get_for_update",
            wraps=Component.objects.get_for_update,
        ) as get_for_update:
            component.delete_alert("PushFailure")

        get_for_update.assert_not_called()

    def test_do_lock_rolls_back_when_change_save_fails(self) -> None:
        component = self.create_component()

        with (
            self.assertRaisesMessage(RuntimeError, "change save failed"),
            patch(
                "weblate.trans.models.component.Change.save",
                autospec=True,
                side_effect=RuntimeError("change save failed"),
            ),
        ):
            component.do_lock(user=None)

        component.refresh_from_db()
        self.assertFalse(component.locked)
        self.assertFalse(component.change_set.filter(action=ActionEvents.LOCK).exists())

    def test_linked_autolock_uses_main_setting(self) -> None:
        component = self.create_po(name="main-autolock")
        self.component = component
        self.project = component.project
        linked_component = self.create_link_existing(
            name="Linked autolock", slug="linked-autolock"
        )
        component.auto_lock_error = False
        component.save(update_fields=["auto_lock_error"])
        linked_component.auto_lock_error = True
        linked_component.save(update_fields=["auto_lock_error"])

        component.add_alert("MergeFailure")

        component.refresh_from_db()
        linked_component.refresh_from_db()
        self.assertFalse(component.locked)
        self.assertFalse(linked_component.locked)

    def test_linked_push_if_needed_uses_main_setting(self) -> None:
        self.component = self.create_po(name="main-push")
        self.project = self.component.project
        linked_component = self.create_link_existing(
            name="Linked push", slug="linked-push"
        )
        self.component.push_on_commit = True
        self.component.save(update_fields=["push_on_commit"])
        linked_component.push_on_commit = False
        linked_component.save(update_fields=["push_on_commit"])
        linked_component = Component.objects.get(pk=linked_component.pk)

        with (
            patch.object(Component, "can_push", return_value=True),
            patch.object(Component, "repo_needs_push", return_value=True),
            patch.object(Component, "do_push") as mock_do_push,
        ):
            linked_component.push_if_needed(do_update=False)

        mock_do_push.assert_called_once_with(None, force_commit=False, do_update=False)

    def test_linked_autolock_locks_child_from_main_setting(self) -> None:
        component = self.create_po(name="main-autolock-child")
        self.component = component
        self.project = component.project
        linked_component = self.create_link_existing(
            name="Linked autolock child", slug="linked-autolock-child"
        )
        component.auto_lock_error = True
        component.save(update_fields=["auto_lock_error"])
        linked_component.auto_lock_error = False
        linked_component.save(update_fields=["auto_lock_error"])

        component.add_alert("MergeFailure")

        component.refresh_from_db()
        linked_component.refresh_from_db()
        self.assertTrue(component.locked)
        self.assertTrue(linked_component.locked)


class ComponentResetTransactionTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        self.clone_test_repos()
        super().setUp()

    def test_reset_opens_transaction(self) -> None:
        component = self.create_component()
        unit = Unit.objects.filter(translation__component=component).first()
        self.assertIsNotNone(unit)
        unit.details["disk_state"] = {}
        unit.save(update_fields=["details"], only_save=True)

        self.assertTrue(connection.get_autocommit())
        self.assertTrue(component.do_reset())

        unit.refresh_from_db()
        self.assertNotIn("disk_state", unit.details)


class ComponentBranchUpdateTransactionTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clone_test_repos()

    def test_pull_can_fetch_fix_for_invalid_published_template(self) -> None:
        component = self.create_json_mono()
        actor = get_test_actor(self)
        self.assertTrue(connection.get_autocommit())
        initial_revision = component.processed_revision
        with TemporaryDirectory() as workdir, acting_user_context(actor):
            upstream = GitRepository.clone(
                self.format_test_repo_url(self.git_repo_path), workdir, component.branch
            )
            template = pathlib.Path(workdir, component.template)
            with upstream.lock:
                template.write_text("{", encoding="utf-8")
                upstream.commit("Break template", files=[component.template])
                broken_revision = upstream.get_last_revision()
                upstream.push("")
            component = Component.objects.get(pk=component.pk)
            with self.assertRaises(FileParseError):
                component.do_update()
            component.refresh_from_db()
            self.assertEqual(component.local_revision, broken_revision)
            self.assertEqual(component.processed_revision, initial_revision)

            with upstream.lock:
                template.write_text(
                    '{"recovered": "Recovered source"}', encoding="utf-8"
                )
                upstream.commit("Fix template", files=[component.template])
                fixed_revision = upstream.get_last_revision()
                upstream.push("")
            component = Component.objects.get(pk=component.pk)
            self.assertTrue(component.do_update())
        component.refresh_from_db()
        self.assertEqual(component.local_revision, fixed_revision)
        self.assertEqual(
            component.processed_revision, component.versioned_revision(fixed_revision)
        )
        self.assertTrue(
            component.source_translation.unit_set.filter(
                source="Recovered source"
            ).exists()
        )


class ComponentHistoryMoveTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clone_test_repos()
        self.component = self.create_component()
        self.destination = self.create_project(name="Destination", slug="destination")

    def test_background_discovery_does_not_wait_for_category_rename(self) -> None:
        discovery = ComponentDiscovery(
            self.component,
            user=get_test_actor(self),
            file_format="po",
            match=r"(?P<component>[^/]*)/(?P<language>[^/]*)\.po",
            name_template="{{ component|title }}",
            language_regex="^(?!xx).+$",
        )

        match = discovery.matched_components["second-po/*.po"]
        other = connection.copy()
        self.addCleanup(other.close)
        with other.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(%s, %s)",
                [LockScope.CATEGORY_TREE.value, self.component.project_id],
            )
            self.assertTrue(cursor.fetchone()[0])

        def discover() -> None:
            discovery.create_component(
                self.component,
                match,
                background=True,
                existing_slugs=set(),
                existing_names=set(),
            )

        with self.component.repository.lock, transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '5s'")
            with (
                override_settings(CELERY_TASK_ALWAYS_EAGER=False),
                patch("weblate.trans.discovery.create_component.delay") as delay,
            ):
                discover()
                self.assertEqual(
                    delay.call_args.kwargs["repo"], self.component.get_repo_link_url()
                )
            with (
                override_settings(CELERY_TASK_ALWAYS_EAGER=True),
                self.assertRaises(WeblateLockTimeoutError),
            ):
                discover()

    def test_category_waits_for_component_checkout(self) -> None:
        proposed = Component(
            name="Proposed",
            slug="proposed",
            project=self.destination,
            source_language=self.component.source_language,
            repo=self.component.repo,
        )
        category_pid: Queue[int] = Queue()

        def create_category() -> None:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    category_pid.put(cursor.fetchone()[0])
                Category.objects.create(
                    project=self.destination, name="Category", slug=proposed.slug
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with (
                transaction.atomic(),
                patch.object(Component, "_clean_repo_with_deadline"),
            ):
                proposed.clean_repo()
                pending = executor.submit(create_category)
                pid = category_pid.get(timeout=10)
                deadline = monotonic() + 10
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        if pending.done():
                            pending.result()
                            self.fail("Category claimed the pending checkout")
                        cursor.execute(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid]
                        )
                        if cursor.fetchone()[0]:
                            break
                        sleep(0.01)
                    else:
                        self.fail("Category did not wait for checkout validation")
                proposed.create_path()
                (pathlib.Path(proposed.full_path) / "translation.po").touch()
            with self.assertRaisesMessage(
                ValidationError, "already exists and is not empty"
            ):
                pending.result(timeout=10)
        self.assertFalse(
            Category.objects.filter(
                project=self.destination, slug=proposed.slug
            ).exists()
        )

    def test_move_and_stale_history_writes(self) -> None:
        actor = get_test_actor(self)
        original = self.component.project
        self.component.category = self.create_category(original)
        with self.fixture_actor_context():
            self.component.save(update_fields=["category"])
        destination_category = self.create_category(self.destination)
        stale = Component.objects.select_related("project", "category").get(
            pk=self.component.pk
        )
        earlier = stale.change_set.create(action=ActionEvents.LOCK, user=actor)
        writer_pid: Queue[int] = Queue()

        def write_history() -> int:
            try:
                pending = Change(component=stale, action=ActionEvents.LOCK, user=actor)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    writer_pid.put(cursor.fetchone()[0])
                pending.save()
                return pending.pk
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic(), acting_user_context(actor):
                self.component.project = self.destination
                self.component.category = destination_category
                self.component.save(update_fields=["project", "category"])
                future = executor.submit(write_history)
                try:
                    pid = writer_pid.get(timeout=5)
                except Empty:
                    if future.done():
                        future.result()
                    self.fail("The history writer did not publish its backend PID")
                deadline = monotonic() + 5
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        if future.done():
                            future.result()
                            self.fail(
                                "The history writer finished before the move committed"
                            )
                        cursor.execute(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid]
                        )
                        if cursor.fetchone()[0]:
                            break
                        sleep(0.01)
                    else:
                        self.fail("The history writer did not wait for the move")
            concurrent_id = future.result(timeout=10)
        bulk = Change(component=stale, action=ActionEvents.LOCK, user=actor)
        Change.objects.bulk_create([bulk])
        original.delete()
        self.assertCountEqual(
            self.destination.change_set.filter(
                pk__in=[earlier.pk, concurrent_id, bulk.pk],
                category=destination_category,
            ).values_list("pk", flat=True),
            [earlier.pk, concurrent_id, bulk.pk],
        )

    def test_history_after_category_move_within_project(self) -> None:
        actor = get_test_actor(self)
        category = self.create_category(self.component.project)
        for destination in (category, None):
            with self.subTest(destination=destination), acting_user_context(actor):
                stale = Component.objects.select_related("project", "category").get(
                    pk=self.component.pk
                )
                self.component.category = destination
                self.component.save(update_fields=["category"])
                move = self.component.change_set.get(
                    action=ActionEvents.MOVE_COMPONENT,
                    old=stale.category.slug if stale.category else "",
                    target=destination.slug if destination else "",
                )
                single = stale.change_set.create(action=ActionEvents.LOCK, user=actor)
                bulk = Change(component=stale, action=ActionEvents.LOCK, user=actor)
                Change.objects.bulk_create([bulk])
                self.assertCountEqual(
                    self.component.change_set.filter(
                        pk__in=[move.pk, single.pk, bulk.pk], category=destination
                    ).values_list("pk", flat=True),
                    [move.pk, single.pk, bulk.pk],
                )

    def test_failed_move_rolls_back_history_and_labels(self) -> None:
        original_id = self.component.project_id
        change = self.component.change_set.create(
            action=ActionEvents.LOCK, user=get_test_actor(self)
        )
        unit = self.component.source_translation.unit_set.earliest("pk")
        label = self.component.project.label_set.create(name="Review", color="red")
        unit.labels.add(label)
        self.component.project = self.destination
        with (
            self.fixture_actor_context(),
            patch.object(
                Component, "check_rename", side_effect=RuntimeError("rename failed")
            ),
            self.assertRaisesMessage(RuntimeError, "rename failed"),
        ):
            self.component.save(update_fields=["project"])
        self.component.refresh_from_db()
        change.refresh_from_db()
        self.assertEqual(self.component.project_id, original_id)
        self.assertEqual(change.project_id, original_id)
        self.assertCountEqual(unit.labels.all(), [label])
        self.assertFalse(self.destination.label_set.exists())


class ComponentAlertConcurrencyTest(RepoTestMixin, TransactionTestCase):
    def setUp(self) -> None:
        self.clone_test_repos()
        super().setUp()

    def test_alert_addition_is_serialized_with_automatic_unlock(self) -> None:
        component = self.create_component()
        component.add_alert("PushFailure")
        delete_ready = Event()
        add_started = Event()
        original_do_lock = Component.do_lock

        def coordinated_do_lock(
            instance, user, lock: bool = True, auto: bool = False
        ) -> None:
            if not lock:
                delete_ready.set()
                self.assertTrue(add_started.wait(5))
            original_do_lock(instance, user, lock=lock, auto=auto)

        def delete_alert() -> None:
            close_old_connections()
            try:
                Component.objects.get(pk=component.pk).delete_alert("PushFailure")
            finally:
                connection.close()

        def add_alert() -> None:
            self.assertTrue(delete_ready.wait(5))
            add_started.set()
            close_old_connections()
            try:
                Component.objects.get(pk=component.pk).add_alert("MergeFailure")
            finally:
                connection.close()

        with (
            patch.object(
                Component,
                "do_lock",
                autospec=True,
                side_effect=coordinated_do_lock,
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            delete_future = executor.submit(delete_alert)
            add_future = executor.submit(add_alert)
            delete_future.result(timeout=10)
            add_future.result(timeout=10)

        component.refresh_from_db()
        self.assertTrue(component.locked)
        self.assertFalse(component.alert_set.filter(name="PushFailure").exists())
        self.assertTrue(component.alert_set.filter(name="MergeFailure").exists())
        changes = list(
            component.change_set.filter(
                action__in=(ActionEvents.LOCK, ActionEvents.UNLOCK)
            ).order_by("-id")[:2]
        )
        self.assertEqual(
            [change.action for change in changes],
            [ActionEvents.LOCK, ActionEvents.UNLOCK],
        )
        self.assertTrue(all(change.auto_status for change in changes))

    def test_linked_alert_propagation_is_serialized_with_deletion(self) -> None:
        component = self.create_component()
        self.component = component
        self.project = component.project
        linked_component = self.create_link_existing()
        component._add_alert(  # ruff: ignore[private-member-access]
            "MergeFailure"
        )
        child_add_started = Event()
        delete_started = Event()
        original_add_alert = Component._add_alert  # ruff: ignore[private-member-access]

        def coordinated_add_alert(
            instance, alert: str, noupdate: bool = False, **details
        ) -> None:
            if instance.pk == linked_component.pk:
                child_add_started.set()
                self.assertTrue(delete_started.wait(5))
            original_add_alert(instance, alert, noupdate=noupdate, **details)

        def add_alert() -> None:
            close_old_connections()
            try:
                Component.objects.get(pk=component.pk).add_alert("MergeFailure")
            finally:
                connection.close()

        def delete_alert() -> None:
            self.assertTrue(child_add_started.wait(5))
            delete_started.set()
            close_old_connections()
            try:
                Component.objects.get(pk=component.pk).delete_alert("MergeFailure")
            finally:
                connection.close()

        with (
            patch.object(
                Component,
                "_add_alert",
                autospec=True,
                side_effect=coordinated_add_alert,
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            add_future = executor.submit(add_alert)
            delete_future = executor.submit(delete_alert)
            add_future.result(timeout=10)
            delete_future.result(timeout=10)

        component.refresh_from_db()
        linked_component.refresh_from_db()
        self.assertFalse(component.locked)
        self.assertFalse(linked_component.locked)
        self.assertFalse(component.alert_set.filter(name="MergeFailure").exists())
        self.assertFalse(
            linked_component.alert_set.filter(name="MergeFailure").exists()
        )


class ComponentValidationTest(RepoTestCase):
    """Component object validation testing."""

    def setUp(self) -> None:
        super().setUp()
        self.component = self.create_component()
        # Ensure we have correct component
        self.component.full_clean()

    def configure_github_app_component(self, *, push: str = "") -> None:
        workspace = Workspace.objects.create(name="GitHub App validation")
        self.component.project.workspace = workspace
        self.component.project.save(update_fields=["workspace"])
        GitHubInstallation.objects.create(
            installation_id="12345",
            target_type="Organization",
            target_login="test-org",
            workspace=workspace,
            repositories=[
                {"full_name": "test-org/repo"},
                {"full_name": "test-org/other"},
            ],
        )
        Component.objects.filter(pk=self.component.pk).update(
            vcs="github-app",
            repo="https://github.com/test-org/repo.git",
            branch="main",
            push=push,
            push_branch="translations" if push else "",
        )
        self.component.refresh_from_db()

    def test_commit_message(self) -> None:
        """Invalid commit message."""
        self.component.commit_message = "{% if %}"
        with self.assertRaises(ValidationError):
            self.component.full_clean()

    def test_filemask(self) -> None:
        """Invalid mask."""
        self.component.filemask = "foo/x.po"
        with self.assertRaisesMessage(
            ValidationError, "File mask does not contain * as a language placeholder!"
        ):
            self.component.full_clean()

    def test_filemask_timeout(self) -> None:
        with (
            patch.object(
                self.component, "_match_filemask", side_effect=FileMaskTimeoutError
            ),
            self.assertRaisesMessage(
                ValidationError,
                "The file mask is too complex and took too long to evaluate.",
            ),
        ):
            self.component.full_clean()

    def test_filemask_traversal_limit(self) -> None:
        with (
            patch(
                "weblate.trans.models.component.PathMatchBudget",
                return_value=PathMatchBudget(max_work=0),
            ),
            self.assertRaisesMessage(
                ValidationError,
                "The file mask is too complex and took too long to evaluate.",
            ) as raised,
        ):
            self.component.full_clean()
        self.assertIn("filemask", raised.exception.message_dict)

    def test_filemask_traversal_limit_during_scan(self) -> None:
        with (
            patch(
                "weblate.trans.models.component.PathMatchBudget",
                side_effect=lambda: PathMatchBudget(max_work=0),
            ),
            patch("weblate.trans.models.component.report_error") as report_error,
        ):
            with self.assertRaises(FileMaskTimeoutError):
                self.component.get_mask_matches()
            with self.assertRaises(FileMaskTimeoutError):
                self.component.get_mask_matches(raise_on_timeout=True)
        report_error.assert_called_once()

    def test_filemask_deadline_during_match_processing(self) -> None:
        def get_lang_code(path: str) -> str:
            self.assertEqual(path, "po/cs.po")
            clock.return_value = 11
            return "cs"

        with (
            patch("weblate.utils.files.monotonic", return_value=0) as clock,
            patch(
                "weblate.trans.models.component.PathMatchBudget",
                return_value=PathMatchBudget(deadline=10),
            ),
            patch(
                "weblate.trans.models.component.bounded_glob",
                return_value=[os.path.join(self.component.full_path, "po/cs.po")],
            ),
            patch.object(self.component, "get_lang_code", side_effect=get_lang_code),
            self.assertRaisesMessage(FileMaskTimeoutError, "deadline"),
        ):
            self.component.get_mask_matches(raise_on_timeout=True)

    def test_filemask_match_timeout(self) -> None:
        with (
            patch(
                "weblate.trans.models.component.regex_match", side_effect=TimeoutError
            ),
            self.assertRaises(FileMaskTimeoutError),
        ):
            self.component.get_lang_code("po/cs.po", validate=True)

    def test_filemask_timeout_during_scan(self) -> None:
        with (
            patch(
                "weblate.trans.models.component.bounded_glob",
                return_value=[os.path.join(self.component.full_path, "po/cs.po")],
            ),
            patch.object(
                self.component, "get_lang_code", side_effect=FileMaskTimeoutError
            ),
            patch("weblate.trans.models.component.report_error") as report_error,
        ):
            with self.assertRaises(FileMaskTimeoutError):
                self.component.get_mask_matches()
            with self.assertRaises(FileMaskTimeoutError):
                self.component.get_mask_matches(raise_on_timeout=True)
        report_error.assert_called_once()

    def test_filemask_timeout_during_changed_file_check(self) -> None:
        with (
            patch.object(
                self.component, "_match_filemask", side_effect=FileMaskTimeoutError
            ),
            patch("weblate.trans.models.component.report_error") as report_error,
        ):
            self.assertTrue(self.component.uses_changed_files(["other.po"]))
        report_error.assert_called_once()

    def test_screenshot_filemask(self) -> None:
        """Invalid screenshot filemask."""
        self.component.screenshot_filemask = "foo/x.png"
        with self.assertRaisesMessage(
            ValidationError, "File mask does not contain * as a language placeholder!"
        ):
            self.component.full_clean()

    def test_no_matches(self) -> None:
        """Not matching mask."""
        self.component.filemask = "foo/*.po"
        with self.assertRaisesMessage(
            ValidationError, "The file mask did not match any files."
        ):
            self.component.full_clean()

    def test_fileformat(self) -> None:
        """Unknown file format."""
        self.component.file_format = "i18next"
        self.component.filemask = "invalid/*.invalid"
        with self.assertRaisesMessage(
            ValidationError, "Could not parse 2 matched files."
        ):
            self.component.full_clean()

    def test_incompatible_template_settings_skip_repository_fetch(self) -> None:
        self.component.repo = "https://example.com/repo.git"
        self.component.template = "po/base.po"

        with (
            patch.object(Component, "sync_git_repo") as sync_git_repo,
            self.assertRaisesMessage(
                ValidationError,
                "You can not use a base file for bilingual translation.",
            ),
        ):
            self.component.clean()

        sync_git_repo.assert_not_called()

    def test_missing_monolingual_template_skips_repository_fetch(self) -> None:
        self.component.repo = "https://example.com/repo.git"
        self.component.file_format = "po-mono"
        self.component.template = ""

        with (
            patch.object(Component, "sync_git_repo") as sync_git_repo,
            self.assertRaisesMessage(
                ValidationError,
                "You can not use a monolingual translation without a base file.",
            ),
        ):
            self.component.clean()

        sync_git_repo.assert_not_called()

    @mock_dns("example.com", unresolved_hosts=("component",))
    def test_repoweb(self) -> None:
        """Invalid repoweb format."""
        self.component.repoweb = "http://{{foo}}/{{bar}}/%72"
        with self.assertRaisesMessage(ValidationError, 'Undefined variable: "foo"'):
            self.component.full_clean()
        self.component.repoweb = "http://{{ component_name }}/{{ filename }}/%72"
        with self.assertRaisesMessage(ValidationError, "Enter a valid URL"):
            self.component.full_clean()
        self.component.repoweb = (
            "http://example.com/{{ component_name }}/{{ filename }}/%72"
        )
        self.assertIsNone(self.component.full_clean())
        self.component.repoweb = ""

    def test_link_incomplete(self) -> None:
        """Incomplete link."""
        self.component.repo = "weblate://foo"
        self.component.push = ""
        with self.assertRaisesMessage(
            ValidationError,
            "Invalid link to a Weblate project, use weblate://project/component.",
        ):
            self.component.full_clean()

    def test_link_nonexisting(self) -> None:
        """Link to non existing project."""
        self.component.repo = "weblate://foo/bar"
        self.component.push = ""
        with self.assertRaisesMessage(
            ValidationError,
            "Invalid link to a Weblate project, use weblate://project/component.",
        ):
            self.component.full_clean()

    def test_link_self(self) -> None:
        """Link pointing to self."""
        self.component.repo = "weblate://test/test"
        self.component.push = ""
        with self.assertRaisesMessage(
            ValidationError,
            "Invalid link to a Weblate project, cannot link it to itself!",
        ):
            self.component.full_clean()

    def test_existing_link_owner_cannot_become_link(self) -> None:
        self.project = self.component.project
        original_repo = self.component.repo
        self.create_link_existing(
            name="Repository child",
            slug="repository-child",
            project=self.component.project,
        )
        target = self.create_po(name="Other repository", project=self.component.project)
        self.component.repo = target.get_repo_link_url()
        self.component.push = ""
        self.component.branch = ""
        with self.assertRaisesMessage(
            ValidationError, "Other components already link to this repository."
        ):
            self.component.clean_repo_link()
        # A concurrent child may be created after form validation. The save
        # boundary must recheck the link before persisting it.
        with self.assertRaisesMessage(
            ValidationError, "Other components already link to this repository."
        ):
            self.component.save(update_fields=["repo", "push", "branch"])
        self.assertEqual(
            Component.objects.get(pk=self.component.pk).repo, original_repo
        )

    def test_private_repo_rejected(self) -> None:
        self.component.repo = "https://private.example/repo.git"
        with (
            patch("weblate.trans.models.component.Component.sync_git_repo"),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            self.component.full_clean()
        self.assertIn("internal or non-public address", str(error.exception))

    def test_rejected_repository_url_keeps_checkout_remote(self) -> None:
        """Field validation must stop before model cleanup changes Git config."""
        config = pathlib.Path(self.component.full_path, ".git", "config")
        original = config.read_text(encoding="utf-8")

        for field in ("repo", "push"):
            with self.subTest(field=field):
                component = Component.objects.get(pk=self.component.pk)
                setattr(component, field, "https://private.example/repo.git")
                component.filemask = "po-mono/*.po"
                with (
                    patch(
                        "weblate.utils.outbound._bounded_getaddrinfo",
                        return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
                    ),
                    self.assertRaises(ValidationError) as error,
                ):
                    component.full_clean()
                self.assertIn("internal or non-public address", str(error.exception))
                self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_private_push_rejected(self) -> None:
        self.component.push = "https://private.example/repo.git"
        with (
            patch("weblate.trans.models.component.Component.sync_git_repo"),
            patch(
                "weblate.utils.outbound._bounded_getaddrinfo",
                return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
            ),
            self.assertRaises(ValidationError) as error,
        ):
            self.component.full_clean()
        self.assertIn("internal or non-public address", str(error.exception))

    @mock_dns("github.com")
    def test_github_app_rejects_locked_repository_field_changes(self) -> None:
        self.configure_github_app_component()

        for field, value in (
            ("repo", "https://github.com/test-org/other.git"),
            ("vcs", "git"),
        ):
            with self.subTest(field=field):
                component = Component.objects.get(pk=self.component.pk)
                setattr(component, field, value)

                with self.assertRaises(ValidationError) as error:
                    component.full_clean()

                self.assertIn(field, error.exception.message_dict)
                self.assertIn(
                    "managed by the repository integration", str(error.exception)
                )

    @mock_dns("github.com", "example.com")
    def test_github_app_clears_locked_push_fields(self) -> None:
        self.configure_github_app_component(push="https://example.com/other/repo.git")

        with patch.object(Component, "validate_repository_access", return_value=None):
            self.component.full_clean()

        self.assertEqual(self.component.push, "")
        self.assertEqual(self.component.push_branch, "")

    @mock_dns("github.com", "example.com")
    def test_github_app_rejects_locked_push_field_changes(self) -> None:
        self.configure_github_app_component()

        self.component.push = "https://example.com/other/repo.git"
        with self.assertRaises(ValidationError) as error:
            self.component.full_clean()

        self.assertIn("push", error.exception.message_dict)
        self.assertIn("managed by the repository integration", str(error.exception))

    def create_unrelated_git_repo(self, branch: str) -> str:
        path = self.get_repo_path("unrelated-repo.git")
        if os.path.exists(path):
            remove_tree(path)
        self.addCleanup(remove_tree, path, True)

        GitRepository.create_blank_repository(path)
        repository = GitRepository(
            path, branch=GitRepository.default_branch, local=True
        )
        with repository.lock:
            repository.config_update(
                ("user", "name", "Test"), ("user", "email", "test@example.net")
            )
            pathlib.Path(path, "README.md").write_text("Unrelated\n", encoding="utf-8")
            repository.commit(
                "Initial commit",
                "Test <test@example.net>",
                timezone.now(),
                ["README.md"],
            )
            if branch != GitRepository.default_branch:
                repository.execute(["branch", branch], remote_op="none")
        return self.format_test_repo_url(path)

    def test_repository_url_with_unrelated_history_rejected(self) -> None:
        if self.component.repository.is_shallow():
            with self.component.repository.lock:
                self.component.repository.unshallow()

        self.component.repo = self.create_unrelated_git_repo(self.component.branch)

        with self.assertRaises(ValidationError) as error:
            self.component.clean()

        error_text = str(error.exception)
        self.assertIn("Could not update repository", error_text)
        self.assertIn("does not share common history", error_text)

    def test_repository_compatibility_requires_setup_unchanged(self) -> None:
        old = Component.objects.get(pk=self.component.pk)
        changed_settings = {
            "template": "po/base.po",
            "intermediate": "po/intermediate.po",
            "new_base": "po/new.pot",
            "file_format": "po-mono",
            "file_format_params": {"key_separator": "_"},
        }

        for field, value in changed_settings.items():
            with self.subTest(field=field):
                component = Component.objects.get(pk=self.component.pk)
                setattr(component, field, value)
                self.assertFalse(component.can_validate_repository_compatibility(old))

    def test_repository_url_with_template_change_validates_worktree(self) -> None:
        new_repo_path = self._copy_test_repo("test-repo-moved.git", self.git_repo_path)
        self.addCleanup(remove_tree, new_repo_path, True)
        new_repo = self.format_test_repo_url(new_repo_path)
        self.component.repo = new_repo
        self.component.push = new_repo
        self.component.template = "po/base.po"

        with (
            patch.object(
                Component, "sync_git_repo", return_value=True
            ) as sync_git_repo,
            patch.object(
                Component, "validate_repository_compatibility"
            ) as validate_repository_compatibility,
            patch.object(Component, "clean_template_settings"),
            patch.object(Component, "clean_template"),
            patch.object(Component, "clean_new_lang"),
            patch.object(Component, "get_mask_matches", return_value=[]),
            patch.object(Component, "clean_lang_codes"),
            patch.object(Component, "clean_files"),
        ):
            self.component.clean()

        sync_git_repo.assert_called_once_with(validate=True, skip_push=True)
        validate_repository_compatibility.assert_not_called()

    def test_push_url_change_skips_pull_history_validation(self) -> None:
        self.component.push = "https://example.com/repo.git"

        with (
            patch.object(
                GitRepository, "validate_push_url", autospec=True
            ) as validate_push_url,
            patch.object(
                Component, "validate_repository_compatibility"
            ) as validate_repository_compatibility,
            patch.object(Component, "sync_git_repo") as sync_git_repo,
        ):
            self.component.clean()

        validate_push_url.assert_called_once()
        self.assertEqual(validate_push_url.call_args.args[1], self.component.push)
        validate_repository_compatibility.assert_not_called()
        sync_git_repo.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_repository_url_saved_when_post_save_merge_fails(self) -> None:
        new_repo_path = self._copy_test_repo("test-repo-moved.git", self.git_repo_path)
        self.addCleanup(remove_tree, new_repo_path, True)
        new_repo = self.format_test_repo_url(new_repo_path)
        self.component.repo = new_repo
        self.component.push = new_repo

        with (
            patch.object(
                Component,
                "update_branch",
                return_value=None,
            ),
            patch.object(Component, "create_translations") as create_translations,
        ):
            self.component.save()

        create_translations.assert_not_called()
        self.component.refresh_from_db()
        self.assertEqual(self.component.repo, new_repo)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_repository_url_saved_when_post_save_fetch_fails(self) -> None:
        new_repo_path = self._copy_test_repo("test-repo-moved.git", self.git_repo_path)
        self.addCleanup(remove_tree, new_repo_path, True)
        new_repo = self.format_test_repo_url(new_repo_path)
        self.component.repo = new_repo
        self.component.push = new_repo

        with (
            patch.object(Component, "update_remote_branch", return_value=False),
            patch.object(Component, "update_branch") as update_branch,
            patch.object(Component, "create_translations") as create_translations,
        ):
            self.component.save()

        update_branch.assert_not_called()
        create_translations.assert_not_called()
        self.component.refresh_from_db()
        self.assertEqual(self.component.repo, new_repo)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_setup_rescan_skipped_when_post_save_fetch_fails(self) -> None:
        new_repo_path = self._copy_test_repo("test-repo-moved.git", self.git_repo_path)
        self.addCleanup(remove_tree, new_repo_path, True)
        new_repo = self.format_test_repo_url(new_repo_path)
        self.component.repo = new_repo
        self.component.push = new_repo
        self.component.template = "po/base.po"

        with (
            patch.object(Component, "update_remote_branch", return_value=False),
            patch.object(Component, "update_branch") as update_branch,
            patch.object(Component, "create_translations") as create_translations,
            patch.object(
                Component, "create_template_if_missing"
            ) as create_template_if_missing,
        ):
            self.component.save()

        update_branch.assert_not_called()
        create_template_if_missing.assert_not_called()
        create_translations.assert_not_called()

    def test_validation_mono(self) -> None:
        self.component.project.delete()
        project = self.create_po_mono()
        # Correct project
        project.full_clean()
        # Not existing file
        project.template = "not-existing"
        with self.assertRaisesMessage(ValidationError, "File does not exist."):
            project.full_clean()

    def test_validation_language_re(self) -> None:
        self.component.language_regex = "[-"
        with self.assertRaises(ValidationError):
            self.component.full_clean()

    def test_validation_language_re_timeout(self) -> None:
        with (
            patch.object(self.component, "get_lang_code", return_value="cs"),
            patch(
                "weblate.trans.models.component.regex_match",
                side_effect=TimeoutError,
            ),
            self.assertRaisesMessage(
                ValidationError,
                "The regular expression is too complex and took too long to evaluate.",
            ),
        ):
            self.component.full_clean()

    def test_validation_newlang(self) -> None:
        self.component.new_base = "po/project.pot"
        self.component.save()

        self.component.full_clean()

        self.component.new_lang = "add"
        self.component.save()

        # Check that it doesn't warn about not supported format
        self.component.full_clean()

        self.component.file_format = "po"
        self.component.save()

        # Clean class cache
        del self.component.__dict__["file_format"]

        # With correct format it should validate
        self.component.full_clean()

    def prepare_i18next_base_component(self, source_language_code: str) -> Component:
        project_slug = f"i18next-{source_language_code}"
        component = self._create_component(
            "i18next",
            "i18next/*.json",
            "i18next/en.json",
            project=self.create_project(
                name=f"I18next {source_language_code}",
                slug=project_slug,
            ),
            source_language=Language.objects.get(code=source_language_code),
        )
        i18next_dir = pathlib.Path(component.full_path) / "i18next"
        (i18next_dir / "base.json").write_text(
            (i18next_dir / "en.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        component.template = "i18next/base.json"
        component.drop_template_store_cache()
        return component

    def test_validation_i18next_base_uses_configured_source_language(self) -> None:
        component = self.prepare_i18next_base_component("en_devel")

        component.full_clean()

    def test_validation_i18next_base_still_rejects_plain_english_collision(
        self,
    ) -> None:
        component = self.prepare_i18next_base_component("en")

        with self.assertRaisesMessage(
            ValidationError,
            "There is more than one file for English language:",
        ):
            component.full_clean()

    def test_validation_intermediate_uses_configured_source_language(self) -> None:
        component = self._create_component(
            "json",
            "intermediate/*.json",
            "intermediate/en.json",
            project=self.create_project(
                name="Intermediate en_devel",
                slug="intermediate-en-devel",
            ),
            source_language=Language.objects.get(code="en_devel"),
            intermediate="intermediate/dev.json",
        )

        component.full_clean()

    def test_lang_code(self) -> None:
        project = Project(language_aliases="xx:cs")
        component = Component(project=project)
        component.filemask = "Solution/Project/Resources.*.resx"
        # Pure extraction
        self.assertEqual(
            component.get_lang_code("Solution/Project/Resources.es-mx.resx"), "es-mx"
        )
        # No match
        self.assertEqual(component.get_lang_code("Solution/Project/Resources.resx"), "")
        # Language aliases
        self.assertEqual(
            component.get_lang_code("Solution/Project/Resources.xx.resx"), "xx"
        )
        self.assertEqual(component.get_language_alias("xx"), "cs")
        with self.assertRaisesMessage(
            ValidationError,
            "The language code for "
            '"Solution/Project/Resources.resx"'
            " is empty, please check the file mask.",
        ):
            component.clean_lang_codes(
                [
                    "Solution/Project/Resources.resx",
                    "Solution/Project/Resources.de.resx",
                    "Solution/Project/Resources.es.resx",
                    "Solution/Project/Resources.es-mx.resx",
                    "Solution/Project/Resources.fr.resx",
                    "Solution/Project/Resources.fr-fr.resx",
                ]
            )

    def test_generated_filemask_without_regex_worker(self) -> None:
        component = Component(project=Project(), source_language=Language(code="en"))
        prefix = (
            "xwiki-platform-core/xwiki-platform-appwithinminutes/"
            "xwiki-platform-appwithinminutes-ui/src/main/resources/"
            "AppWithinMinutes/ClassTranslationsGenerator"
        )
        component.filemask = f"{prefix}.*.xml"
        component.template = f"{prefix}.xml"

        with patch("weblate.utils.bulk_regex.RegexSession._start") as start_worker:
            self.assertEqual(component.get_lang_code(f"{prefix}.fr.xml"), "fr")
            self.assertEqual(
                component.get_lang_code(component.template, validate=True), "en"
            )
        start_worker.assert_not_called()

    def test_lang_code_double(self) -> None:
        component = Component(project=Project())
        component.filemask = "path/*/resources/MessagesBundle_*.properties"
        self.assertIsInstance(component.filemask_re, regex.Pattern)
        self.assertEqual(
            component.get_lang_code(
                "path/pt/resources/MessagesBundle_pt_BR.properties"
            ),
            "pt_BR",
        )
        self.assertEqual(
            component.get_lang_code("path/el/resources/MessagesBundle_el.properties"),
            "el",
        )

    def test_lang_code_plus(self) -> None:
        component = Component(project=Project())
        component.filemask = "po/*/pages/C_and_C++.po"
        self.assertEqual(
            component.get_lang_code("po/cs/pages/C_and_C++.po"),
            "cs",
        )


class ComponentPushOnUpdateTest(RepoTestCase):
    """Test pushing after a repository update."""

    def setUp(self) -> None:
        super().setUp()
        self.component = self.create_component()
        self.component.merge_style = "merge"
        self.component.push_on_commit = True
        self.component.save()
        # Weblate commit which is not upstream, as after a squash merge.
        with self.component.repository.lock:
            pathlib.Path(self.component.full_path, "README.md").write_text(
                "Local\n", encoding="utf-8"
            )
            self.component.repository.commit("Local", files=["README.md"])

    def add_upstream_commit(self, *, translation: bool) -> None:
        with TemporaryDirectory() as workdir:
            repository = GitRepository.clone(
                self.format_test_repo_url(self.git_repo_path),
                workdir,
                self.component.branch,
            )
            if translation:
                # Changes a file matching the filemask.
                filename = "po/sk.po"
                shutil.copy(
                    pathlib.Path(workdir, "po/cs.po"), pathlib.Path(workdir, filename)
                )
            else:
                filename = "upstream"
                pathlib.Path(workdir, filename).write_text(
                    "Upstream\n", encoding="utf-8"
                )
            with repository.lock:
                repository.commit(
                    "Upstream", "Test <test@example.com>", timezone.now(), [filename]
                )
                repository.push("")

    def disable_push_on_update(self) -> None:
        self.component.push_on_update = False
        self.component.save(update_fields=["push_on_update"])

    def test_pushes_by_default(self) -> None:
        self.add_upstream_commit(translation=False)
        previous_head = self.component.repository.last_revision
        actor = get_test_actor(self)
        with acting_user_context(actor), self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(self.component.do_update())
        self.assertFalse(self.component.repo_needs_push())
        merge = self.component.change_set.get(
            action=ActionEvents.MERGE,
            details__previous_head=previous_head,
        )
        self.assertEqual(merge.user, actor)
        self.assertEqual(merge.author, actor)
        self.assertEqual(merge.details["new_head"], self.component.local_revision)

    def test_upstream_change_does_not_push(self) -> None:
        self.disable_push_on_update()
        self.add_upstream_commit(translation=False)
        self.assertTrue(self.component.do_update())
        self.assertTrue(self.component.repo_needs_push())

    def test_upstream_translation_change_does_not_push(self) -> None:
        # Upstream changes to translation files, such as the squash merge of a
        # Weblate pull request, make Weblate look for pending changes.
        self.disable_push_on_update()
        self.add_upstream_commit(translation=True)
        needs_commit_upstream = self.component.needs_commit_upstream
        results: list[bool] = []

        def record_needs_commit_upstream() -> bool:
            results.append(needs_commit_upstream())
            return results[-1]

        with patch.object(
            self.component,
            "needs_commit_upstream",
            side_effect=record_needs_commit_upstream,
        ):
            self.assertTrue(self.component.do_update())
        self.assertEqual(results, [True])
        self.assertTrue(self.component.repo_needs_push())

    def test_committed_translations_are_pushed(self) -> None:
        self.disable_push_on_update()
        unit = self.component.translation_set.get(language_code="cs").unit_set.all()[0]
        unit.translate(create_test_user(), "Translated\n", STATE_TRANSLATED)
        self.add_upstream_commit(translation=True)
        self.assertTrue(self.component.do_update())
        self.assertFalse(self.component.repo_needs_push())

    def test_lock_contention_keeps_push_decision(self) -> None:
        self.disable_push_on_update()
        self.add_upstream_commit(translation=False)
        lock_timeout = WeblateLockTimeoutError("locked", lock=self.component.lock)
        with (
            self.assertRaises(RepositoryFollowupLockError) as raised,
            patch.object(
                self.component, "create_translations", side_effect=lock_timeout
            ),
            inline_repository_followups(),
        ):
            self.component.do_update()
        self.assertEqual(raised.exception.followup, "pull-skip-push")


class ComponentErrorTest(RepoTestCase):
    """Test for error handling."""

    def setUp(self) -> None:
        super().setUp()
        self.component = self.create_ts_mono()
        # Change to invalid push URL
        self.component.repo = "file:/dev/null"
        self.component.push = "file:/dev/null"
        self.component.save()

    def test_failed_update(self) -> None:
        self.assertFalse(self.component.do_update())

    def test_update_pushes_before_reraising_parse_error(self) -> None:
        error = FileParseError("parse failed")

        with (
            patch.object(self.component, "configure_repo"),
            patch.object(self.component, "update_remote_branch", return_value=True),
            patch.object(self.component, "configure_branch"),
            patch.object(self.component, "repo_needs_merge", return_value=True),
            patch.object(self.component, "needs_commit_upstream", return_value=False),
            patch.object(self.component, "update_branch", return_value=True),
            patch.object(self.component, "create_translations", side_effect=error),
            patch.object(self.component, "push_if_needed") as push_if_needed,
            self.assertRaises(FileParseError) as context,
        ):
            self.component.do_update()

        self.assertIs(context.exception, error)
        push_if_needed.assert_called_once_with(do_update=False)

    def test_push_pushes_before_reraising_update_parse_error(self) -> None:
        error = FileParseError("parse failed")

        with (
            patch.object(self.component, "can_push", return_value=True),
            patch.object(self.component, "repo_needs_push", return_value=True),
            patch.object(self.component, "do_update", side_effect=error),
            patch.object(self.component, "push_if_needed") as push_if_needed,
            self.assertRaises(FileParseError) as context,
        ):
            self.component.do_push(None, force_commit=False)

        self.assertIs(context.exception, error)
        push_if_needed.assert_called_once_with(do_update=False)

    def test_failed_update_remote(self) -> None:
        self.assertFalse(self.component.update_remote_branch())

    def test_failed_push(self) -> None:
        self.enterContext(acting_user_context(None))
        testfile = os.path.join(self.component.full_path, "README.md")
        with open(testfile, "a", encoding="utf-8") as handle:
            handle.write("CHANGE")
        with self.component.repository.lock:
            self.component.repository.commit("test", files=["README.md"])
        self.assertFalse(self.component.do_push(None))
        change = self.component.change_set.get(action=ActionEvents.FAILED_PUSH)
        self.assertIsNotNone(change.user)
        self.assertEqual(change.user.username, "weblate:push")
        self.assertTrue(change.user.is_bot)
        self.assertEqual(change.user.full_name, "Background push")

    def test_push_exposes_acting_user_to_repository(self) -> None:
        user = create_test_user()
        request = SimpleNamespace(user=user)
        previous_acting_user = get_acting_user()
        acting_users = []

        def push_repo(*_args, **_kwargs):
            acting_users.append(get_acting_user())
            return True

        with (
            patch.object(self.component, "can_push", return_value=True),
            patch.object(self.component, "repo_needs_push", return_value=True),
            patch.object(self.component, "push_repo", side_effect=push_repo),
        ):
            result = self.component.do_push(
                request, force_commit=False, do_update=False
            )

        self.assertTrue(result)
        self.assertEqual(acting_users, [user])
        self.assertEqual(get_acting_user(), previous_acting_user)

    def test_failed_reset(self) -> None:
        # Corrupt Git database so that reset fails
        remove_tree(os.path.join(self.component.full_path, ".git", "objects", "pack"))
        self.component.repository.clean_revision_cache()
        self.assertFalse(self.component.do_reset(None))

    def test_invalid_templatename(self) -> None:
        self.component.template = "foo.bar"
        self.component.drop_template_store_cache()

        with self.assertRaises(FileParseError):
            # pylint: disable-next=pointless-statement
            self.component.template_store  # ruff: ignore[useless-expression]

        with self.assertRaises(ValidationError):
            self.component.clean()

    def test_invalid_filename(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")
        translation.filename = "foo.bar"
        with self.assertRaises(FileParseError):
            # pylint: disable-next=pointless-statement
            translation.store  # ruff: ignore[useless-expression]
        with self.assertRaises(ValidationError):
            translation.clean()

    def test_invalid_storage(self) -> None:
        testfile = os.path.join(self.component.full_path, "ts-mono", "cs.ts")
        with open(testfile, "a", encoding="utf-8") as handle:
            handle.write("CHANGE")
        translation = self.component.translation_set.get(language_code="cs")
        with self.assertRaises(FileParseError):
            # pylint: disable-next=pointless-statement
            translation.store  # ruff: ignore[useless-expression]
        with self.assertRaises(ValidationError):
            translation.clean()

    def test_invalid_template_storage(self) -> None:
        testfile = os.path.join(self.component.full_path, "ts-mono", "en.ts")
        with open(testfile, "a", encoding="utf-8") as handle:
            handle.write("CHANGE")
        self.component.drop_template_store_cache()

        with self.assertRaises(FileParseError):
            # pylint: disable-next=pointless-statement
            self.component.template_store  # ruff: ignore[useless-expression]
        with self.assertRaises(ValidationError):
            self.component.clean()

    def test_template_store_translate_parse_error_is_not_reported(self) -> None:
        self.component.drop_template_store_cache()

        with (
            patch.object(
                self.component, "load_template_store", side_effect=ParseError("invalid")
            ),
            patch("weblate.trans.models.component.report_error") as report_error,
            self.assertRaises(FileParseError),
        ):
            # pylint: disable-next=pointless-statement
            self.component.template_store  # ruff: ignore[useless-expression]

        report_error.assert_not_called()

    def test_template_store_unexpected_error_is_reported(self) -> None:
        self.component.drop_template_store_cache()

        with (
            patch.object(
                self.component,
                "load_template_store",
                side_effect=ValueError("unexpected"),
            ),
            patch("weblate.trans.models.component.report_error") as report_error,
            self.assertRaises(FileParseError),
        ):
            # pylint: disable-next=pointless-statement
            self.component.template_store  # ruff: ignore[useless-expression]

        report_error.assert_called_once_with(
            "Template parse error", project=self.component.project
        )

    def test_change_source_language(self) -> None:
        self.component.source_language = Language.objects.get(code="cs")
        with self.assertRaises(ValidationError):
            self.component.clean()

    def test_create_translations_queues_outside_celery_task(self) -> None:
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch("weblate.trans.models.component.current_task", None),
            patch.object(self.component, "create_translations_immediate") as immediate,
            patch.object(self.component, "queue_background_task") as queue_task,
        ):
            self.assertFalse(self.component.create_translations(force=True))

        immediate.assert_not_called()
        queue_task.assert_called_once()

    def test_create_translations_runs_immediately_inside_repository_task(self) -> None:
        request = SimpleNamespace(user=None)

        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch.object(
                self.component, "create_translations_immediate", return_value=True
            ) as immediate,
            patch.object(self.component, "queue_background_task") as queue_task,
            inline_repository_followups(),
        ):
            self.assertTrue(
                self.component.create_translations(force=True, request=request)
            )

        immediate.assert_called_once_with(
            force=True,
            force_scan=False,
            langs=None,
            request=request,
            user=None,
            changed_template=False,
            from_link=False,
            change=None,
            preserve_pending_units=False,
        )
        queue_task.assert_not_called()

    def test_create_translations_propagates_repository_lock_timeout(self) -> None:
        lock_timeout = WeblateLockTimeoutError("locked", lock=self.component.lock)
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch.object(
                self.component,
                "create_translations_immediate",
                side_effect=lock_timeout,
            ) as immediate,
            patch.object(self.component, "queue_background_task") as queue_task,
            inline_repository_followups(),
            self.assertRaises(WeblateLockTimeoutError),
        ):
            self.component.create_translations(force=True)

        immediate.assert_called_once()
        queue_task.assert_not_called()

    def test_create_translations_runs_immediately_inside_celery_task(self) -> None:
        task = SimpleNamespace(request=SimpleNamespace(id="task-id"))
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch("weblate.trans.models.component.current_task", task),
            patch.object(
                self.component, "create_translations_immediate", return_value=True
            ) as immediate,
            patch.object(self.component, "queue_background_task") as queue_task,
        ):
            self.assertTrue(self.component.create_translations(force=True))

        immediate.assert_called_once()
        queue_task.assert_not_called()

    def test_create_translations_queues_after_celery_lock_timeout(self) -> None:
        task = SimpleNamespace(request=SimpleNamespace(id="task-id"))
        lock_timeout = WeblateLockTimeoutError("locked", lock=self.component.lock)
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch("weblate.trans.models.component.current_task", task),
            patch.object(
                self.component,
                "create_translations_immediate",
                side_effect=lock_timeout,
            ) as immediate,
            patch.object(self.component, "queue_background_task") as queue_task,
        ):
            self.assertFalse(self.component.create_translations(force=True))

        immediate.assert_called_once()
        queue_task.assert_called_once()

    def test_queue_commit_pending_deduplicates_repository_tasks(self) -> None:
        cache.delete(self.component.commit_task_key)
        cache.delete(self.component.commit_task_reschedule_key)

        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch("weblate.trans.models.component.uuid", return_value="commit-task-id"),
            patch("weblate.trans.tasks.perform_commit.apply_async") as apply_async,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.component.queue_commit_pending("commit")
            self.component.queue_commit_pending("commit")

        apply_async.assert_called_once_with(
            args=(self.component.pk, "commit"),
            kwargs={
                "user_id": None,
                "force_scan": False,
                "previous_head": None,
            },
            task_id="commit-task-id",
        )
        self.assertEqual(cache.get(self.component.commit_task_key), "commit-task-id")
        self.assertEqual(
            cache.get(self.component.commit_task_reschedule_key),
            {
                "reason": "commit",
                "user_id": None,
                "force_scan": False,
                "previous_head": None,
                "origin": {"scope": "system"},
                "acting_user_id": cast("User", get_acting_user()).pk,
            },
        )
        self.component.delete_commit_task()
        self.assertIsNone(cache.get(self.component.commit_task_reschedule_key))

    def test_queue_commit_pending_does_not_reopen_finished_task(self) -> None:
        cache.delete(self.component.commit_task_key)
        cache.delete(self.component.commit_task_reschedule_key)

        def delete_commit_task(*args, **kwargs) -> None:
            self.component.delete_commit_task()

        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch("weblate.trans.models.component.uuid", return_value="commit-task-id"),
            patch(
                "weblate.trans.tasks.perform_commit.apply_async",
                side_effect=delete_commit_task,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.component.queue_commit_pending("commit")

        self.assertIsNone(cache.get(self.component.commit_task_key))
        self.assertIsNone(cache.get(self.component.commit_task_reschedule_key))


class PendingChangeCleanupTest(SimpleTestCase):
    def test_delete_successful_pending_changes_batches_lookup(self) -> None:
        success_times = {unit_id: timezone.now() for unit_id in range(1001)}

        def filter_pending_changes(**kwargs):
            queryset = Mock()
            queryset.values_list.return_value.iterator.return_value = iter(())
            return queryset

        with patch(
            "weblate.trans.models.translation.PendingUnitChange.objects.filter",
            side_effect=filter_pending_changes,
        ) as pending_filter:
            Translation.delete_successful_pending_changes(success_times)

        self.assertEqual(pending_filter.call_count, 2)
        self.assertEqual(
            len(pending_filter.call_args_list[0].kwargs["unit_id__in"]),
            1000,
        )
        self.assertEqual(
            len(pending_filter.call_args_list[1].kwargs["unit_id__in"]),
            1,
        )


class FileSyncPendingUnitOptimizationTest(ComponentTestCase):
    def test_inline_file_sync_marks_post_commit_lock_contention(self) -> None:
        lock_timeout = WeblateLockTimeoutError("locked", lock=self.component.lock)

        with (
            self.assertRaises(RepositoryFollowupLockError),
            patch(
                "weblate.trans.tasks.perform_component_commit",
                side_effect=lock_timeout,
            ),
            inline_repository_followups(),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.component.do_file_sync(self.get_request())

        self.assertTrue(PendingUnitChange.objects.filter(unit=self.get_unit()).exists())

    def test_file_sync_creates_pending_changes_from_unit_values(self) -> None:
        unit = self.get_unit()
        Unit.objects.filter(pk=unit.source_unit_id).update(
            explanation="Source explanation"
        )
        unit.change_set.create(
            action=ActionEvents.CHANGE, user=self.user, author=self.user
        )
        unit.refresh_from_db()
        source_explanation = Unit.objects.get(pk=unit.source_unit_id).explanation

        with patch.object(Component, "queue_background_task", autospec=True):
            self.assertTrue(
                self.component.do_file_sync(self.get_request(), do_commit=False)
            )

        pending = PendingUnitChange.objects.get(unit=unit)
        self.assertEqual(pending.author, self.user)
        self.assertEqual(pending.target, unit.target)
        self.assertEqual(pending.explanation, unit.explanation)
        self.assertEqual(pending.state, unit.state)
        self.assertEqual(pending.source_unit_explanation, source_explanation)
        self.assertEqual(
            pending.automatically_translated, unit.automatically_translated
        )

        unit.refresh_from_db()
        self.assertEqual(
            unit.details["disk_state"],
            Unit.get_disk_state(
                target=unit.target,
                state=unit.state,
                explanation=unit.explanation,
                automatically_translated=unit.automatically_translated,
            ),
        )

    def test_file_sync_without_disk_state_keeps_unit_details(self) -> None:
        unit = self.get_unit()
        original_details = unit.details.copy()

        self.assertTrue(
            self.component.do_file_sync(
                self.get_request(),
                do_commit=False,
                store_disk_state=False,
            )
        )

        unit.refresh_from_db()
        self.assertEqual(unit.details, original_details)
        self.assertTrue(PendingUnitChange.objects.filter(unit=unit).exists())

    def test_file_sync_keeps_existing_disk_state(self) -> None:
        unit = self.get_unit()
        disk_state = Unit.get_disk_state(
            target="Original target",
            state=STATE_TRANSLATED,
            explanation="Original explanation",
            automatically_translated=True,
        )
        Unit.objects.filter(pk=unit.pk).update(details={"disk_state": disk_state})

        self.assertTrue(
            self.component.do_file_sync(self.get_request(), do_commit=False)
        )

        unit.refresh_from_db()
        self.assertEqual(unit.details["disk_state"], disk_state)


class AddNewLanguageTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_po_new_base(new_lang="add")

    def test_add_language_validates_and_uses_base_under_lock(self) -> None:
        language = Language.objects.get(code="fa")
        get_base = self.component.get_new_base_filename
        add_language = self.component.file_format_cls.add_language
        base_lock_states: list[bool] = []

        def get_locked_base() -> str | None:
            base_lock_states.append(self.component.repository.lock.is_locked)
            return get_base()

        def add_from_base(*args, **kwargs) -> None:
            self.assertTrue(base_lock_states[-1])
            self.assertTrue(self.component.repository.lock.is_locked)
            add_language(*args, **kwargs)

        with (
            patch.object(self.component, "get_new_base_filename", get_locked_base),
            patch.object(
                self.component.file_format_cls,
                "add_language",
                side_effect=add_from_base,
            ) as add,
        ):
            translation = self.component.add_new_language(language, self.get_request())

        add.assert_called_once()
        self.assertIsNotNone(translation)


class ExistingLanguageFileTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_po_new_base(new_lang="add")

    def test_existing_file_is_not_registered_as_translation(self) -> None:
        language = Language.objects.get(code="fa")
        filename = self.component.file_format_cls.get_language_filename(
            self.component.filemask, "fa"
        )
        path = pathlib.Path(self.component.full_path, filename)
        shutil.copyfile(cast("str", self.component.get_new_base_filename()), path)

        self.assertIsNone(self.component.add_new_language(language, self.get_request()))
        self.assertTrue(path.exists())
        self.assertFalse(
            self.component.translation_set.filter(language=language).exists()
        )


class AddLanguageTemplateRaceTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self._create_component(
            "html",
            "html/*.html",
            "html/en.html",
            "html/en.html",
            new_lang="add",
            edit_template=False,
            manage_units=False,
        )

    def test_template_swapped_while_waiting_for_lock(self) -> None:
        language = Language.objects.get(code="fa")
        template_name = self.component.get_template_filename()
        self.assertIsNotNone(template_name)
        template = pathlib.Path(cast("str", template_name))
        base = pathlib.Path(self.component.full_path, "new.html")
        shutil.copyfile(template, base)
        self.component.new_base = "new.html"
        self.assertEqual(self.component.get_new_base_filename(), str(base))
        ensure_repository = self.component.ensure_local_repository

        with TemporaryDirectory() as directory:
            outside = pathlib.Path(directory, "secret.txt")
            outside.write_text("private data", encoding="utf-8")

            def swap_template() -> None:
                ensure_repository()
                template.unlink()
                template.symlink_to(outside)

            with patch.object(
                self.component, "ensure_local_repository", side_effect=swap_template
            ):
                self.assertIsNone(
                    self.component.add_new_language(
                        language, self.get_request(), create_translations=False
                    )
                )

        self.assertFalse(
            self.component.translation_set.filter(language=language).exists()
        )


class ExistingIntermediateLanguageFileTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_po_mono(new_lang="add")

    def test_create_missing_template_holds_checkout_lock(self) -> None:
        owner = self.component
        linked = Component(
            project=self.project,
            repo=owner.get_repo_link_url(),
            linked_component=owner,
            source_language=owner.source_language,
            file_format="po-mono",
        )
        for component in (owner, linked):
            with self.subTest(saved=bool(component.pk)):
                component.new_base = "po-mono/en.po"
                component.intermediate = "po-mono/cs.po"
                component.template = "po-mono/missing.po"

                def check_path(filename, validate=component.check_file_is_valid):
                    self.assertTrue(owner.repository.lock.is_locked)
                    return validate(filename)

                def check_write(*args, **kwargs):
                    self.assertTrue(owner.repository.lock.is_locked)

                def check_commit(**kwargs):
                    self.assertTrue(owner.repository.lock.is_locked)

                with (
                    patch.object(
                        component, "check_file_is_valid", side_effect=check_path
                    ) as check,
                    patch.object(
                        component.file_format_cls,
                        "add_language",
                        side_effect=check_write,
                    ) as add,
                    patch.object(
                        component, "commit_files", side_effect=check_commit
                    ) as commit,
                ):
                    component.create_template_if_missing()

                self.assertCountEqual(
                    [pathlib.Path(args[0]).name for args, _ in check.call_args_list],
                    ["missing.po", "en.po", "cs.po", "en.po"],
                )
                add.assert_called_once()
                self.assertEqual(commit.call_count, int(bool(component.pk)))
                self.assertFalse(owner.repository.lock.is_locked)

    def test_eligibility_parses_template_and_base_under_read_lock(self) -> None:
        component = self.component
        component.new_base = "po-mono/en.po"
        load_template = component.load_template_store
        validate_base = component.file_format_cls.is_valid_base_for_new

        def check_template():
            self.assertTrue(component.repository.lock.is_read_locked)
            return load_template()

        def check_base(*args, **kwargs):
            self.assertEqual(
                component.repository.lock.is_read_locked, not kwargs["fast"]
            )
            return validate_base(*args, **kwargs)

        with (
            patch.object(
                component, "load_template_store", side_effect=check_template
            ) as template,
            patch.object(
                component.file_format_cls,
                "is_valid_base_for_new",
                side_effect=check_base,
            ) as base,
        ):
            self.assertTrue(component.can_add_new_language(self.user, fast=True))
            template.assert_not_called()
            self.assertTrue(component.can_add_new_language(self.user))
            template.assert_called_once()
        self.assertEqual(base.call_count, 2)
        self.assertFalse(component.repository.lock.is_read_locked)

    def test_settings_validate_matches_and_parse_under_checkout_lock(self) -> None:
        component = self.component
        component.edit_template = True
        matches = component.get_mask_matches
        clean_files = component.clean_files

        def check_lock() -> None:
            self.assertTrue(component.repository.lock.is_read_locked)
            self.assertEqual(
                component.repository.lock.is_locked, bool(component.intermediate)
            )

        def check_matches(**kwargs):
            check_lock()
            return matches(**kwargs)

        def check_files(filenames):
            check_lock()
            return clean_files(filenames)

        with (
            patch.object(
                component, "get_mask_matches", side_effect=check_matches
            ) as match,
            patch.object(component, "clean_files", side_effect=check_files) as parse,
        ):
            component.clean()
            component.intermediate = "po-mono/cs.po"
            component.clean()
        self.assertEqual(match.call_count, 2)
        self.assertEqual(parse.call_count, 2)
        self.assertFalse(component.repository.lock.is_read_locked)

    def test_new_language_page_reports_busy_checkout(self) -> None:
        repository_lock = self.component.repository.lock
        error = WeblateLockTimeoutError(
            "repository locked", lock=repository_lock.lock_object
        )
        self.client.force_login(self.user)
        with patch.object(type(repository_lock), "read", side_effect=error):
            response = self.client.get(
                reverse("new-language", kwargs={"path": self.component.get_url_path()})
            )

        self.assertContains(
            response, "Could not obtain the repository lock", status_code=423
        )

    def test_existing_language_file_can_be_used_and_cleared_as_intermediate(
        self,
    ) -> None:
        language = Language.objects.get(code="en_devel")
        translation = self.component.add_new_language(
            language, self.get_request(), show_messages=False
        )

        self.assertIsNotNone(translation)
        translation = cast("Translation", translation)
        self.assertEqual(translation.filename, "po-mono/en_devel.po")
        self.assertTrue(os.path.exists(cast("str", translation.get_filename())))

        self.component.intermediate = translation.filename
        self.component.save()
        component = Component.objects.get(pk=self.component.pk)

        self.assertEqual(component.intermediate, "po-mono/en_devel.po")
        self.assertNotIn("po-mono/en_devel.po", component.get_mask_matches())
        self.assertFalse(component.translation_set.filter(language=language).exists())

        component.intermediate = ""
        component.save()
        component = Component.objects.get(pk=component.pk)

        self.assertEqual(component.intermediate, "")
        self.assertIn("po-mono/en_devel.po", component.get_mask_matches())
        restored = component.translation_set.get(language=language)
        self.assertEqual(restored.filename, "po-mono/en_devel.po")
        self.assertFalse(
            component.translation_set.get(language_code="cs")
            .unit_set.filter(state=STATE_READONLY)
            .exists()
        )

    def test_clearing_intermediate_restores_readonly_target_state(self) -> None:
        component = self.create_json_intermediate(
            project=self.create_project(
                name="Intermediate state",
                slug="intermediate-state",
            )
        )
        source_unit = component.source_translation.unit_set.get(source="Hello world!\n")
        target_unit = source_unit.unit_set.get(translation__language_code="cs")
        self.assertNotEqual(target_unit.state, STATE_READONLY)

        source_unit.translate(
            get_test_actor(self), "Hello, world!\n", STATE_NEEDS_CHECKING
        )
        target_unit.refresh_from_db()
        self.assertEqual(target_unit.state, STATE_READONLY)

        component.intermediate = ""
        component.save()
        component = Component.objects.get(pk=component.pk)
        target_unit = component.translation_set.get(language_code="cs").unit_set.get(
            context="hello"
        )

        self.assertNotEqual(target_unit.state, STATE_READONLY)


class ResetReapplyMissingTranslationFileTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_po_new_base(new_lang="add")

    def setUp(self) -> None:
        super().setUp()
        self.de_translation = self.ensure_translation("de")
        self.local_missing_translation_contents: dict[int, bytes] = {}

    def ensure_translation(self, language_code: str) -> Translation:
        language = Language.objects.get(code=language_code)
        if not self.component.translation_set.filter(language=language).exists():
            self.assertIsNotNone(
                self.component.add_new_language(
                    language, self.get_request(), show_messages=False
                )
            )
        return self.component.translation_set.get(language=language)

    def prepare_missing_translation_file(
        self,
        translation: Translation,
        *,
        target: str | None = None,
        commit_to_remote: bool = False,
    ) -> None:
        if target is not None:
            self.change_unit(target, translation=translation)

        filename = cast("str", translation.get_filename())
        with translation.component.repository.lock:
            if commit_to_remote:
                self.local_missing_translation_contents[translation.pk] = pathlib.Path(
                    filename
                ).read_bytes()
                translation.component.repository.remove(
                    [translation.filename],
                    f"Remove {translation.language.name} translation",
                )
                translation.component.repository.push(translation.component.push_branch)
            else:
                pathlib.Path(filename).unlink(missing_ok=True)

    def restore_local_missing_translation_files(
        self, *translations: Translation
    ) -> None:
        with self.component.repository.lock:
            for translation in translations:
                filename = cast("str", translation.get_filename())
                pathlib.Path(filename).write_bytes(
                    self.local_missing_translation_contents[translation.pk]
                )
                translation.component.repository.execute(
                    ["add", "--force", "--", translation.filename],
                    remote_op="none",
                )

    def test_file_sync_recreates_missing_translation_file(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        filename = cast("str", self.de_translation.get_filename())
        self.assertFalse(os.path.exists(filename))

        def assert_file_restored_before_queue(*_args, **_kwargs) -> None:
            self.assertTrue(os.path.exists(filename))

        can_restore = self.component.can_restore_missing_translation_file

        def check_restore_under_lock() -> bool:
            self.assertTrue(self.component.repository.lock.is_locked)
            return can_restore()

        with (
            patch.object(
                self.component,
                "can_restore_missing_translation_file",
                side_effect=check_restore_under_lock,
            ) as check_restore,
            patch.object(
                Component,
                "queue_background_task",
                autospec=True,
                side_effect=assert_file_restored_before_queue,
            ) as mock_queue,
        ):
            self.assertTrue(self.component.do_file_sync(self.get_request()))

        self.assertTrue(os.path.exists(filename))
        check_restore.assert_called_once()
        mock_queue.assert_called_once()
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )

        self.assertTrue(self.component.commit_pending("file-sync", self.user))
        self.de_translation.drop_store_cache()
        self.de_translation.check_sync(force=True)
        self.assertEqual(
            self.get_unit(language="de", translation=self.de_translation).target,
            "Hallo Welt!\n",
        )

    def test_file_sync_keeps_pending_changes_when_restore_fails(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        filename = cast("str", self.de_translation.get_filename())
        request = self.get_request()

        with (
            patch.object(
                Component, "can_restore_missing_translation_file", return_value=False
            ),
            patch.object(self.component.repository, "reset") as mock_reset,
            patch.object(self.component.repository, "cleanup_files") as mock_cleanup,
            patch.object(
                Component, "queue_background_task", autospec=True
            ) as mock_queue,
        ):
            self.assertFalse(self.component.do_file_sync(request))

        self.assertFalse(os.path.exists(filename))
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        mock_reset.assert_not_called()
        mock_cleanup.assert_not_called()
        mock_queue.assert_not_called()
        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("File synchronization could not recreate", messages[0])
        self.assertNotIn("Reset the repository", messages[0])

    def test_file_sync_restore_failure_does_not_reset_repository(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        request = self.get_request()
        restore_error = OSError("restore failed")

        with (
            patch.object(
                Component,
                "restore_missing_translation_file",
                autospec=True,
                side_effect=restore_error,
            ),
            patch.object(self.component.repository, "reset") as mock_reset,
            patch.object(self.component.repository, "cleanup_files") as mock_cleanup,
            patch("weblate.trans.models.component.report_error") as mock_report_error,
            patch.object(
                Component, "queue_background_task", autospec=True
            ) as mock_queue,
        ):
            self.assertFalse(self.component.do_file_sync(request))

        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        mock_reset.assert_not_called()
        mock_cleanup.assert_called_once_with()
        mock_queue.assert_not_called()
        mock_report_error.assert_called_once_with(
            "Could not recreate missing translation file during file sync",
            project=self.component.project,
            exception=restore_error,
        )
        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("File synchronization could not recreate", messages[0])
        self.assertNotIn("Reset the repository", messages[0])

    def test_file_sync_rolls_back_partial_missing_translation_restore(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        it_translation = self.ensure_translation("it")
        self.prepare_missing_translation_file(
            it_translation,
            target="Ciao mondo!\n",
            commit_to_remote=True,
        )
        start_rev = self.component.repository.last_revision

        restore_file = Component.restore_missing_translation_file
        restore_calls = 0
        lock_states = []

        def fail_second_restore(component, translation, **kwargs) -> None:
            nonlocal restore_calls

            lock_states.append(component.repository.lock.is_locked)
            restore_calls += 1
            if restore_calls == 2:
                msg = "restore failed"
                raise OSError(msg)
            restore_file(component, translation, **kwargs)

        request = self.get_request()
        with (
            patch.object(
                Component,
                "restore_missing_translation_file",
                autospec=True,
                side_effect=fail_second_restore,
            ),
            patch.object(
                Component, "queue_background_task", autospec=True
            ) as mock_queue,
        ):
            self.assertFalse(self.component.do_file_sync(request))

        self.component.repository.clean_revision_cache()
        self.assertEqual(start_rev, self.component.repository.last_revision)
        self.assertEqual(self.component.repository.count_outgoing(), 0)
        mock_queue.assert_not_called()
        self.assertEqual(lock_states, [True, True])

        for translation in (self.de_translation, it_translation):
            self.assertFalse(os.path.exists(cast("str", translation.get_filename())))
            self.assertTrue(
                PendingUnitChange.objects.filter(unit__translation=translation).exists()
            )

        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("File synchronization could not recreate", messages[0])
        self.assertNotIn("Reset the repository", messages[0])

    def test_file_sync_restore_failure_cleans_uncommitted_artifacts(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        filename = cast("str", self.de_translation.get_filename())
        addon_file = os.path.join(self.component.full_path, "po", "restore-extra.mo")
        start_rev = self.component.repository.last_revision

        def fail_commit(translation, *args, **kwargs) -> bool:
            pathlib.Path(addon_file).write_text("artifact", encoding="utf-8")
            translation.addon_commit_files.append(addon_file)
            msg = "commit failed"
            raise OSError(msg)

        request = self.get_request()
        with (
            patch.object(
                Translation,
                "git_commit",
                autospec=True,
                side_effect=fail_commit,
            ),
            patch("weblate.trans.models.component.translation_post_add.send"),
            patch.object(
                Component, "queue_background_task", autospec=True
            ) as mock_queue,
        ):
            self.assertFalse(self.component.do_file_sync(request))

        self.component.repository.clean_revision_cache()
        self.assertEqual(start_rev, self.component.repository.last_revision)
        self.assertEqual(self.component.repository.count_outgoing(), 0)
        self.assertFalse(os.path.exists(filename))
        self.assertFalse(os.path.exists(addon_file))
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        mock_queue.assert_not_called()

        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("File synchronization could not recreate", messages[0])
        self.assertNotIn("Reset the repository", messages[0])

    def test_file_sync_ignores_uncommittable_missing_translation_file(self) -> None:
        self.project.commit_policy = CommitPolicyChoices.APPROVED_ONLY
        self.project.translation_review = True
        self.project.save()
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        filename = cast("str", self.de_translation.get_filename())

        with (
            patch.object(
                Component, "restore_missing_translation_file", autospec=True
            ) as mock_restore,
            patch.object(
                Component, "queue_background_task", autospec=True
            ) as mock_queue,
        ):
            self.assertTrue(self.component.do_file_sync(self.get_request()))

        self.assertFalse(os.path.exists(filename))
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        mock_restore.assert_not_called()
        mock_queue.assert_called_once()

    def test_file_sync_without_commit_does_not_restore_missing_translation_file(
        self,
    ) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        filename = cast("str", self.de_translation.get_filename())

        with patch.object(
            Component, "restore_pending_translation_files", autospec=True
        ) as mock_restore:
            self.assertTrue(
                self.component.do_file_sync(
                    self.get_request(),
                    do_commit=False,
                    store_disk_state=False,
                )
            )

        self.assertFalse(os.path.exists(filename))
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        mock_restore.assert_not_called()

    def test_reset_keep_recreates_missing_translation_file(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        self.restore_local_missing_translation_files(self.de_translation)
        self.assertTrue(os.path.exists(cast("str", self.de_translation.get_filename())))

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )

        self.de_translation.refresh_from_db()
        self.assertTrue(os.path.exists(cast("str", self.de_translation.get_filename())))
        self.assertFalse(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        self.assertEqual(
            self.get_unit(language="de", translation=self.de_translation).target,
            "Hallo Welt!\n",
        )

    def test_reset_keep_recreates_missing_translation_file_for_vcs_user(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        self.restore_local_missing_translation_files(self.de_translation)
        self.project.access_control = Project.ACCESS_PROTECTED
        setup_project_groups(self, self.project)
        self.component.new_lang = "contact"
        self.component.save(update_fields=["new_lang"])
        self.project.add_user(self.user, "VCS")

        self.assertTrue(self.user.has_perm("vcs.reset", self.component))
        self.assertFalse(self.user.has_perm("component.edit", self.component))
        self.assertTrue(os.path.exists(cast("str", self.de_translation.get_filename())))

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )

        self.de_translation.refresh_from_db()
        self.assertTrue(os.path.exists(cast("str", self.de_translation.get_filename())))
        self.assertFalse(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        self.assertEqual(
            self.get_unit(language="de", translation=self.de_translation).target,
            "Hallo Welt!\n",
        )

    def test_reset_keep_reports_missing_translation_file_without_creation_support(
        self,
    ) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        self.restore_local_missing_translation_files(self.de_translation)
        self.component.new_base = "po/missing.pot"
        self.component.save(update_fields=["new_base"])

        request = self.get_request()
        self.assertFalse(self.component.do_reset(request, keep_changes=True))

        self.de_translation.refresh_from_db()
        self.assertFalse(
            os.path.exists(cast("str", self.de_translation.get_filename()))
        )
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )

        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("configure the component", messages[0])
        self.assertIn(self.de_translation.filename, messages[0])

    def test_reset_keep_reports_invalid_restore_configuration_validation_error(
        self,
    ) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        self.restore_local_missing_translation_files(self.de_translation)

        request = self.get_request()
        with patch.object(
            Component,
            "can_restore_missing_translation_file",
            autospec=True,
            side_effect=ValidationError("Invalid new translation base path."),
        ):
            self.assertFalse(self.component.do_reset(request, keep_changes=True))

        self.de_translation.refresh_from_db()
        self.assertFalse(
            os.path.exists(cast("str", self.de_translation.get_filename()))
        )
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )

        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("Pending changes were kept", messages[0])
        self.assertIn(self.de_translation.filename, messages[0])

    def test_reset_keep_rolls_back_partial_missing_translation_restore(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
            commit_to_remote=True,
        )
        self.component.push_on_commit = True
        self.component.save(update_fields=["push_on_commit"])
        it_translation = self.ensure_translation("it")
        self.prepare_missing_translation_file(
            it_translation,
            target="Ciao mondo!\n",
            commit_to_remote=True,
        )
        self.restore_local_missing_translation_files(
            self.de_translation, it_translation
        )

        restore_file = Component.restore_missing_translation_file
        restore_calls = 0

        def fail_second_restore(component, translation, **kwargs) -> None:
            nonlocal restore_calls

            restore_calls += 1
            if restore_calls == 2:
                msg = "restore failed"
                raise OSError(msg)
            restore_file(component, translation, **kwargs)

        request = self.get_request()
        with patch.object(
            Component,
            "restore_missing_translation_file",
            autospec=True,
            side_effect=fail_second_restore,
        ):
            self.assertFalse(self.component.do_reset(request, keep_changes=True))

        self.de_translation.refresh_from_db()
        it_translation.refresh_from_db()
        for translation in (self.de_translation, it_translation):
            self.assertFalse(os.path.exists(cast("str", translation.get_filename())))
            self.assertTrue(
                PendingUnitChange.objects.filter(unit__translation=translation).exists()
            )

        self.assertEqual(self.component.repository.count_outgoing(), 0)

        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("Pending changes were kept", messages[0])

    def test_restore_pending_translation_files_checks_component_once(self) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        it_translation = self.ensure_translation("it")
        self.prepare_missing_translation_file(
            it_translation,
            target="Ciao mondo!\n",
        )

        original_can_restore = Component.can_restore_missing_translation_file

        with (
            patch.object(
                Component, "drop_template_store_cache", autospec=True
            ) as mock_drop,
            patch.object(
                Component,
                "can_restore_missing_translation_file",
                autospec=True,
                side_effect=original_can_restore,
            ) as mock_can_restore,
            patch.object(
                Component, "restore_missing_translation_file", autospec=True
            ) as mock_restore,
            patch.object(Component, "send_post_commit_signal", autospec=True),
        ):
            self.assertTrue(
                self.component.restore_pending_translation_files(
                    request=self.get_request(),
                    user=self.user,
                )
            )

        self.assertEqual(mock_drop.call_count, 1)
        self.assertEqual(mock_can_restore.call_count, 1)
        self.assertEqual(mock_restore.call_count, 2)

    def test_restore_missing_translation_file_uses_repository_lock(self) -> None:
        self.prepare_missing_translation_file(self.de_translation)
        lock_states: list[bool] = []

        get_filename = self.de_translation.get_filename

        def get_locked_filename():
            lock_states.append(self.component.repository.lock.is_locked)
            return get_filename()

        def record_add_language(*args, **kwargs) -> None:
            lock_states.append(self.component.repository.lock.is_locked)

        def record_git_commit(*args, **kwargs) -> bool:
            lock_states.append(self.component.repository.lock.is_locked)
            return True

        self.assertFalse(self.component.repository.lock.is_locked)
        with (
            patch.object(
                self.de_translation, "get_filename", side_effect=get_locked_filename
            ),
            patch.object(
                self.component.file_format_cls,
                "add_language",
                side_effect=record_add_language,
            ),
            patch.object(
                Translation,
                "git_commit",
                autospec=True,
                side_effect=record_git_commit,
            ),
            patch("weblate.trans.models.component.translation_post_add.send"),
        ):
            self.component.restore_missing_translation_file(
                self.de_translation, user=self.user
            )

        self.assertEqual(lock_states, [True, True, True])

    def test_restore_missing_translation_file_preserves_post_add_on_silent_commit(
        self,
    ) -> None:
        self.prepare_missing_translation_file(self.de_translation)
        with (
            patch.object(self.component.file_format_cls, "add_language"),
            patch.object(Translation, "git_commit", autospec=True) as mock_commit,
            patch(
                "weblate.trans.models.component.translation_post_add.send"
            ) as mock_send,
        ):
            self.component.restore_missing_translation_file(
                self.de_translation,
                user=self.user,
                signals=False,
            )

        mock_send.assert_called_once_with(
            sender=self.component.__class__, translation=self.de_translation
        )
        mock_commit.assert_called_once()
        self.assertFalse(mock_commit.call_args.kwargs["signals"])

    def test_restore_missing_translation_file_can_skip_post_add_signal(self) -> None:
        self.prepare_missing_translation_file(self.de_translation)
        with (
            patch.object(self.component.file_format_cls, "add_language"),
            patch.object(Translation, "git_commit", autospec=True) as mock_commit,
            patch(
                "weblate.trans.models.component.translation_post_add.send"
            ) as mock_send,
        ):
            self.component.restore_missing_translation_file(
                self.de_translation,
                user=self.user,
                send_post_add_signal=False,
            )

        mock_send.assert_not_called()
        mock_commit.assert_called_once()
        self.assertTrue(mock_commit.call_args.kwargs["signals"])

    def test_restore_pending_translation_files_handles_atomic_start_failure(
        self,
    ) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )

        class FailingAtomic:
            def __enter__(self):
                msg = "atomic failed"
                raise OSError(msg)

            def __exit__(self, exc_type, exc, tb) -> bool:
                return False

        request = self.get_request()
        with (
            patch(
                "weblate.trans.models.component.transaction.atomic",
                return_value=FailingAtomic(),
            ),
            patch.object(self.component.repository, "reset") as mock_reset,
            patch.object(self.component.repository, "cleanup_files") as mock_cleanup,
            patch.object(
                Component, "restore_missing_translation_file", autospec=True
            ) as mock_restore,
        ):
            self.assertFalse(
                self.component.restore_pending_translation_files(
                    request=request,
                    user=self.user,
                )
            )

        self.de_translation.refresh_from_db()
        self.assertFalse(
            os.path.exists(cast("str", self.de_translation.get_filename()))
        )
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )
        mock_restore.assert_not_called()
        mock_reset.assert_called_once_with()
        mock_cleanup.assert_called_once_with()

        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn(self.de_translation.filename, messages[0])
        self.assertIn("Pending changes were kept", messages[0])

    def test_restore_pending_translation_files_cleans_failed_restore_artifacts(
        self,
    ) -> None:
        self.prepare_missing_translation_file(
            self.de_translation,
            target="Hallo Welt!\n",
        )
        addon_file = os.path.join(self.component.full_path, "po", "restore-extra.mo")

        def fail_commit(translation, *args, **kwargs) -> bool:
            pathlib.Path(addon_file).write_text("artifact", encoding="utf-8")
            translation.addon_commit_files.append(addon_file)
            msg = "commit failed"
            raise OSError(msg)

        request = self.get_request()
        with (
            self.component.repository.lock,
            patch.object(
                Translation,
                "git_commit",
                autospec=True,
                side_effect=fail_commit,
            ),
            patch("weblate.trans.models.component.translation_post_add.send"),
        ):
            self.assertFalse(
                self.component.restore_pending_translation_files(
                    request=request,
                    user=self.user,
                )
            )

        self.de_translation.refresh_from_db()
        self.assertTrue(os.path.exists(cast("str", self.de_translation.get_filename())))
        self.assertFalse(os.path.exists(addon_file))
        self.assertTrue(
            PendingUnitChange.objects.filter(
                unit__translation=self.de_translation
            ).exists()
        )

    def test_handle_restore_pending_translation_failure_without_translation(
        self,
    ) -> None:
        request = self.get_request()
        restore_error = OSError("atomic failed")
        with (
            patch.object(self.component.repository, "reset") as mock_reset,
            patch.object(self.component.repository, "cleanup_files") as mock_cleanup,
            patch("weblate.trans.models.component.report_error") as mock_report_error,
        ):
            self.assertFalse(
                self.component.handle_restore_pending_translation_failure(
                    request=request,
                    missing_translations=[],
                    current_translation=None,
                    error=restore_error,
                )
            )

        mock_reset.assert_called_once_with()
        mock_cleanup.assert_called_once_with()
        mock_report_error.assert_called_once_with(
            "Could not recreate missing translation file during reset",
            project=self.component.project,
            exception=restore_error,
        )
        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("Pending changes were kept", messages[0])


class ResetDiscardRevisionTest(ComponentTestCase):
    def assert_removed_translation_change(self, filename: str) -> None:
        change = Change.objects.get(
            component=self.component,
            action=ActionEvents.REMOVE_TRANSLATION,
            target=filename,
        )
        self.assertEqual(change.user, self.user)
        self.assertEqual(change.author, self.user)
        self.assertEqual(change.project, self.project)
        self.assertIsNone(change.translation_id)

    def test_reset_updates_stored_local_revision(self) -> None:
        start_rev = self.component.repository.last_revision
        self.component.add_alert("RepositoryOperationFailure", error="failed")

        self.change_unit("Ahoj svete!\n")
        self.component.commit_pending("test", self.user)

        self.component.refresh_from_db()
        stale_rev = self.component.local_revision
        self.assertNotEqual(start_rev, stale_rev)
        self.assertEqual(stale_rev, self.component.repository.last_revision)
        cache_key = RepositoryChanges.cache_key(self.component)
        self.addCleanup(cache.delete, cache_key)
        update_repository_alerts(self.component, threshold=25)
        self.assertIsNotNone(cache.get(cache_key))

        self.assertTrue(self.component.do_reset(self.get_request()))

        self.assertIsNone(cache.get(cache_key))
        self.component.refresh_from_db()
        self.assertEqual(start_rev, self.component.repository.last_revision)
        self.assertEqual(start_rev, self.component.local_revision)
        self.assertFalse(
            self.component.alert_set.filter(name="RepositoryOperationFailure").exists()
        )

    def test_file_scan_removes_stale_translation_with_change(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")
        filename = translation.filename
        pathlib.Path(cast("str", translation.get_filename())).unlink()

        with patch(
            "weblate.glossary.tasks.cleanup_stale_glossaries.delay_on_commit"
        ) as cleanup_stale_glossaries:
            self.assertTrue(
                self.component.create_translations_immediate(
                    force=True, request=self.get_request()
                )
            )

        self.assertFalse(
            self.component.translation_set.filter(language_code="cs").exists()
        )
        self.assert_removed_translation_change(filename)
        self.assertFalse(self.project.has_language(Language.objects.get(code="cs")))
        cleanup_stale_glossaries.assert_called_once_with(self.project.id)

    def test_reset_removes_upstream_deleted_translation_with_change(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")
        filename = translation.filename

        with self.component.repository.lock:
            self.component.repository.remove([filename], "Remove Czech translation")
            self.component.repository.push(self.component.push_branch)

        self.assertTrue(
            self.component.translation_set.filter(language_code="cs").exists()
        )

        self.assertTrue(self.component.do_reset(self.get_request()))

        self.assertFalse(
            self.component.translation_set.filter(language_code="cs").exists()
        )
        self.assert_removed_translation_change(filename)
        self.assertFalse(self.project.has_language(Language.objects.get(code="cs")))


class TranslationRemoveRevisionTest(ComponentTestCase):
    def test_remove_reuses_prepared_message(self) -> None:
        translation = self.component.translation_set.get(language_code="de")
        message = translation.get_commit_message(
            self.user.get_author_name(), self.component.effective_delete_message
        )
        with patch.object(
            translation,
            "get_commit_message",
            side_effect=RepositoryTemplateError("delete message", "Changed context"),
        ):
            translation.remove(self.user, commit_message=message)
        self.assertFalse(Translation.objects.filter(pk=translation.pk).exists())
        self.assertEqual(
            message.strip(),
            self.component.repository.get_revision_info(
                self.component.repository.get_last_revision()
            )["message"].strip(),
        )

    def test_invalid_delete_message_preserves_translation(self) -> None:
        translation = self.component.translation_set.get(language_code="de")
        self.component.delete_message = "{% invalid %}"
        self.component.inherit_delete_message = False
        head = self.component.repository.last_revision
        filename = get_optional_path(translation.get_filename())
        with self.assertRaises(RepositoryTemplateError):
            translation.remove(self.user)
        self.assertTrue(Translation.objects.filter(pk=translation.pk).exists())
        self.assertTrue(filename.exists())
        self.assertEqual(self.component.repository.last_revision, head)

    def test_remove_resolves_cached_filenames_under_checkout_lock(self) -> None:
        translation = self.component.translation_set.get(language_code="de")
        filename = translation.filenames[0]
        repository = translation.component.repository
        validate = translation.component.check_file_is_valid

        def check_path(path):
            self.assertTrue(repository.lock.is_locked)
            return validate(path)

        with patch.object(
            translation.component, "check_file_is_valid", side_effect=check_path
        ) as check:
            translation.remove(self.user)

        self.assertGreaterEqual(check.call_args_list.count(call(filename)), 2)
        self.assertFalse(pathlib.Path(filename).exists())
        self.assertFalse(repository.lock.is_locked)

    def test_remove_updates_stored_local_revision(self) -> None:
        translation = self.component.translation_set.get(language_code="de")
        self.component.store_local_revision()
        self.component.refresh_from_db()
        start_rev = self.component.local_revision

        translation.remove(self.user)

        self.component.refresh_from_db()
        self.assertNotEqual(start_rev, self.component.local_revision)
        self.assertEqual(
            self.component.local_revision, self.component.repository.last_revision
        )

    def test_remove_creates_change(self) -> None:
        translation = self.component.translation_set.get(language_code="de")
        filename = translation.filename

        translation.remove(self.user)

        change = Change.objects.get(
            component=self.component,
            action=ActionEvents.REMOVE_TRANSLATION,
            target=filename,
        )
        self.assertEqual(change.user, self.user)
        self.assertEqual(change.author, self.user)
        self.assertEqual(change.project, self.project)
        self.assertIsNone(change.translation_id)


class LastCommitLookupTest(ComponentTestCase):
    def test_get_last_commit_keeps_stale_local_revision_unchanged(self) -> None:
        self.component.local_revision = "--output=unexpected"
        self.component.save(update_fields=["local_revision"])

        with patch.object(self.component.repository, "get_revision_info") as lookup:
            self.assertIsNone(self.component.get_last_commit())
        lookup.assert_not_called()

        self.component.refresh_from_db()
        self.assertEqual("--output=unexpected", self.component.local_revision)


class UpdateBranchRevisionTest(ComponentTestCase):
    def test_worktree_conflicts_leave_live_translation_downloadable(self) -> None:
        repo = self.component.repository
        root = pathlib.Path(repo.path)
        conflict = root / "worktree-conflict.txt"
        overflow_conflicts = [
            root / f"worktree-other conflict-{index:02}.txt" for index in range(20)
        ]
        conflicting_files = [conflict, *overflow_conflicts]
        conflict_names = [path.name for path in conflicting_files]
        local_only = root / "worktree-local-only.txt"
        script = root / "worktree-script.bat"
        attributes = root / ".gitattributes"
        with repo.lock:
            branch = repo.get_current_branch()
            for path in conflicting_files:
                path.write_text("Base\n")
            script.write_bytes(b"Base script\r\n")
            with attributes.open("a", encoding="utf-8") as handle:
                handle.write(f"\n/{script.name} -text\n")
            repo.commit(
                "Common base",
                files=[*conflict_names, script.name, attributes.name],
            )
            repo.execute(["checkout", "--detach"], remote_op="none")
            for path in conflicting_files:
                path.write_text("Upstream\n")
            repo.commit("Upstream change", files=conflict_names)
            repo.execute(
                ["update-ref", f"refs/remotes/{repo.get_remote_branch_name()}", "HEAD"],
                remote_op="none",
            )
            repo.execute(["checkout", branch], remote_op="none")
            for path in conflicting_files:
                path.write_text("Local\n")
            local_only.write_text("Local only\n")
            script.write_bytes(b"Local script\r\n")
            repo.commit(
                "Local changes",
                files=[*conflict_names, local_only.name, script.name],
            )
            original = repo.get_last_revision()

        execute = GitUpdateWorktree.execute

        def reproduce_abort_failure(worktree, args, **kwargs):
            try:
                return execute(worktree, args, **kwargs)
            except RepositoryCommandError:
                if args[0] == "merge":
                    with (worktree.checkout / attributes.name).open(
                        "a", encoding="utf-8"
                    ) as handle:
                        handle.write(f"/{script.name} text eol=crlf\n")
                    scratch_script = worktree.checkout / script.name
                    scratch_script.write_bytes(scratch_script.read_bytes())
                    with self.assertRaisesRegex(
                        RepositoryCommandError,
                        "Entry 'worktree-script.bat' not uptodate",  # codespell:ignore uptodate
                    ):
                        execute(worktree, ["merge", "--abort"])
                raise

        self.client.force_login(self.user)
        for method, action in (
            ("merge", ActionEvents.FAILED_MERGE),
            ("rebase", ActionEvents.FAILED_REBASE),
        ):
            with (
                self.subTest(method=method),
                patch.object(GitUpdateWorktree, "execute", reproduce_abort_failure),
            ):
                self.assertIsNone(
                    self.component.update_branch(
                        method=method, user=self.user, raise_update_errors=False
                    )
                )
                change = self.component.change_set.get(action=action, user=self.user)
                self.assertIn(conflict.name, change.details["status"])
                self.assertIn(f"new file: {local_only.name}", change.details["status"])
                alert = self.component.alert_set.get(name="MergeFailure")
                self.assertIn(conflict.name, alert.details["error"])
                self.assertEqual(
                    alert.details["conflicts"],
                    {
                        "paths": conflict_names[:20],
                        "total": 21,
                    },
                )
                self.assertEqual(repo.get_last_revision(), original)
                self.assertIsNone(repo.get_interrupted_operation())
                self.assertFalse(GitUpdateWorktree(repo).directory.exists())
                response = self.client.get(
                    reverse("download", kwargs=self.kw_translation)
                )
                self.addCleanup(response.close)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    b"".join(response.streaming_content),
                    (root / self.translation.filename).read_bytes(),
                )

    def publish_checkout_without_reconciling(
        self, *, legacy: bool = False
    ) -> tuple[GitUpdateWorktree, str, str]:
        repo = cast("GitRepository", self.component.repository)
        worktree = GitUpdateWorktree(repo)

        def clear_test_journal() -> None:
            with journal_write_connection() as alias:
                GitWorktreeUpdate.objects.using(alias).filter(
                    pk=repo.lock.name
                ).delete()

        self.addCleanup(clear_test_journal)
        root = pathlib.Path(repo.path)
        with repo.lock:
            branch = repo.get_current_branch()
            original = repo.get_last_revision()
            repo.execute(["checkout", "--detach"], remote_op="none")
            filename = self.translation.filename
            with (root / filename).open("a", encoding="utf-8") as handle:
                handle.write('\nmsgid "Recovered source"\nmsgstr "Recovered target"\n')
            repo.commit("Upstream change", files=[filename])
            result = repo.get_last_revision()
            repo.execute(
                ["update-ref", f"refs/remotes/{repo.get_remote_branch_name()}", result],
                remote_op="none",
            )
            repo.execute(["checkout", branch], remote_op="none")
            repo.merge()
            # Simulate a worker stopping just after Git installed the result.
            if legacy:
                worktree.directory.mkdir(parents=True)
                worktree.marker.write_text(
                    json.dumps({"branch": branch, "result": result.strip()}),
                    encoding="utf-8",
                )
            else:
                worktree.create_journal(branch, original.strip())
                worktree.advance_journal(Phase.PUBLISHING, result=result.strip())
            self.assertEqual(self.component.local_revision, original)
        return worktree, original, result

    def test_project_save_keeps_error_when_releasing_repository_lock(self) -> None:
        def release(exc_type, exc_value, traceback):
            if exc_type is None:
                msg = "Could not release the repository lock"
                raise RuntimeError(msg)

        def fail_save(old, stack, *args, **kwargs):
            stack.push(release)
            msg = "Could not save project"
            raise IntegrityError(msg)

        with (
            patch.object(
                self.project, "_save_project_with_checks", side_effect=fail_save
            ),
            self.assertRaisesMessage(IntegrityError, "Could not save project"),
        ):
            self.project.save()

    def test_project_rename_rollback_preserves_legacy_publication(self) -> None:
        worktree, original, result = self.publish_checkout_without_reconciling(
            legacy=True
        )
        other = Project.objects.create(name="Existing slug", slug="existing-slug")
        self.project.slug = other.slug
        with self.assertRaises(IntegrityError):
            self.project.save(update_fields=["slug"])
        self.project.refresh_from_db()
        self.component.refresh_from_db()
        self.assertEqual(self.component.local_revision, original)
        history = self.component.change_set.filter(
            action=ActionEvents.REPO_CLEANUP,
            details__operation="branch-update-publication",
        )
        self.assertFalse(history.exists())
        self.assertTrue(
            GitWorktreeUpdate.objects.get(
                pk=worktree.repository.lock.name
            ).legacy_checkout
        )
        self.assertFalse(worktree.marker.exists())
        with transaction.atomic():
            with self.component.repository.lock:
                self.component.refresh_from_db()
                self.assertEqual(self.component.local_revision, result)
                self.assertEqual(history.count(), 1)
            transaction.set_rollback(True)

    def test_move_preserves_revision_recovered_before_save(self) -> None:
        worktree, original, result = self.publish_checkout_without_reconciling()
        original_path = pathlib.Path(self.component.full_path)
        moved_path = original_path.with_name("moved-after-recovery")
        with transaction.atomic():
            try:
                self.component.slug = moved_path.name
                self.component.save()
                self.component.refresh_from_db()
                self.assertEqual(self.component.local_revision, result)
                self.assertNotEqual(self.component.local_revision, original)
                self.assertFalse(worktree.pending())
            finally:
                if moved_path.exists():
                    moved_path.rename(original_path)
            transaction.set_rollback(True)

    def test_pull_imports_checkout_that_was_published_before_interruption(self) -> None:
        worktree, original, result = self.publish_checkout_without_reconciling()
        repo = worktree.repository
        history = self.component.change_set.filter(
            action=ActionEvents.REPO_CLEANUP,
            details__operation="branch-update-publication",
        )
        with transaction.atomic():
            with repo.lock:
                self.assertFalse(worktree.pending())
                self.assertEqual(history.count(), 1)
                self.assertEqual(
                    Component.objects.values_list("local_revision", flat=True).get(
                        pk=self.component.pk
                    ),
                    result,
                )
            transaction.set_rollback(True)
        self.assertEqual(
            GitWorktreeUpdate.objects.get(pk=repo.lock.name).phase, Phase.VERIFIED
        )
        self.assertFalse(history.exists())
        self.component.refresh_from_db()
        self.assertEqual(self.component.local_revision, original)
        with (
            transaction.atomic(),
            patch.object(self.component, "update_remote_branch", return_value=True),
            patch.object(self.component, "push_if_needed") as push,
        ):
            self.assertTrue(self.component.do_update())
            self.assertEqual(history.count(), 1)
            push.assert_not_called()
            self.assertFalse(worktree.directory.exists())
            self.assertEqual(self.component.local_revision, result)
            self.assertEqual(
                self.component.processed_revision,
                self.component.versioned_revision(result),
            )
            self.assertEqual(
                self.translation.unit_set.get(source="Recovered source").target,
                "Recovered target",
            )
            # Release the journal row before the autocommit fixture cleanup.
            transaction.set_rollback(True)

    def test_publication_recovery_retries_after_later_git_commit(self) -> None:
        worktree, original, result = self.publish_checkout_without_reconciling()
        repo = worktree.repository
        history = self.component.change_set.filter(
            action=ActionEvents.REPO_CLEANUP,
            details__operation="branch-update-publication",
        )
        with transaction.atomic():
            with repo.lock:
                self.assertEqual(self.component.local_revision, result)
                self.assertEqual(history.count(), 1)
                (pathlib.Path(repo.path) / "later.txt").write_text(
                    "Later change\n", encoding="utf-8"
                )
                self.assertTrue(repo.commit("Later change", files=["later.txt"]))
                later_revision = repo.get_last_revision()
                self.assertNotEqual(later_revision, result)
            transaction.set_rollback(True)

        self.component.refresh_from_db()
        self.assertEqual(self.component.local_revision, original)
        self.assertFalse(history.exists())
        self.assertEqual(
            GitWorktreeUpdate.objects.get(pk=repo.lock.name).phase, Phase.VERIFIED
        )
        with transaction.atomic():
            with repo.lock.read():
                self.component.refresh_from_db()
                self.assertEqual(self.component.local_revision, later_revision)
                self.assertEqual(history.count(), 1)
                self.assertFalse(worktree.pending())
            transaction.set_rollback(True)

    def test_branch_update_failure_history_uses_untranslated_message(self) -> None:
        error = RepositoryInternalError(
            1, "repository_branch_update_dirty", params={"paths": "README.md"}
        )
        with patch(
            "weblate.trans.models.component.gettext",
            side_effect=lambda message: f"Localized {message}",
        ):
            self.assertTrue(self.component.error_text(error).startswith("Localized "))
            self.component.record_failed_branch_update(
                ActionEvents.FAILED_MERGE, error, "previous", self.user
            )
        change = self.component.change_set.get(action=ActionEvents.FAILED_MERGE)
        self.assertEqual(change.target, error.get_message())
        self.assertEqual(change.details["error"], error.get_message())

    def test_invalid_merge_message_does_not_start_or_abort_merge(self) -> None:
        self.component.merge_message = "{% invalid %}"
        self.component.inherit_merge_message = False
        with (
            override_settings(DEBUG=True),
            patch.object(self.component.repository, "merge") as merge,
            patch("weblate.utils.errors.record_error") as report,
        ):
            self.assertIsNone(
                self.component.update_branch(method="merge", raise_update_errors=False)
            )
        merge.assert_not_called()
        report.assert_not_called()
        self.assertTrue(self.component.alert_set.filter(name="MergeFailure").exists())

    def test_update_branch_treats_stale_local_revision_as_update(self) -> None:
        current_head = self.component.repository.last_revision
        self.component.local_revision = ""
        self.component.processed_revision = current_head
        self.component.save(update_fields=["local_revision", "processed_revision"])

        with patch.object(
            Component, "trigger_post_update", autospec=True
        ) as mock_trigger:
            self.assertTrue(self.component.update_branch())

        self.component.refresh_from_db()
        self.assertEqual(current_head, self.component.local_revision)
        mock_trigger.assert_called_once()


class CleanupRevisionTest(ComponentTestCase):
    def test_cleanup_updates_stored_local_revision_when_head_changes(self) -> None:
        with (
            patch.object(
                Component,
                "try_get_local_head_revision",
                autospec=True,
                return_value="old",
            ),
            patch.object(
                Component,
                "get_local_head_revision",
                autospec=True,
                return_value="new",
            ),
            patch.object(
                Component, "store_local_revision", autospec=True
            ) as mock_store,
            patch.object(self.component.repository, "cleanup") as mock_cleanup,
        ):
            self.assertTrue(self.component.do_cleanup(self.get_request()))

        mock_cleanup.assert_called_once_with()
        mock_store.assert_called_once_with(self.component)

    def test_cleanup_error_updates_stored_local_revision_when_head_changes(
        self,
    ) -> None:
        request = self.get_request()
        with (
            patch.object(
                Component,
                "try_get_local_head_revision",
                autospec=True,
                return_value="old",
            ),
            patch.object(
                Component,
                "get_local_head_revision",
                autospec=True,
                return_value="new",
            ),
            patch.object(
                Component, "store_local_revision", autospec=True
            ) as mock_store,
            patch.object(
                self.component.repository,
                "cleanup",
                side_effect=RepositoryError(128, "cleanup failed"),
            ) as mock_cleanup,
        ):
            self.assertFalse(self.component.do_cleanup(request))

        mock_cleanup.assert_called_once_with()
        mock_store.assert_called_once_with(self.component)
        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("Could not clean the repository", messages[0])

    def test_cleanup_reports_post_cleanup_head_read_failure(self) -> None:
        request = self.get_request()
        with (
            patch.object(
                Component,
                "try_get_local_head_revision",
                autospec=True,
                return_value="old",
            ),
            patch.object(
                Component,
                "get_local_head_revision",
                autospec=True,
                side_effect=RepositoryError(128, "broken HEAD"),
            ),
            patch.object(self.component.repository, "cleanup") as mock_cleanup,
            patch.object(
                Component, "store_local_revision", autospec=True
            ) as mock_store,
        ):
            self.assertFalse(self.component.do_cleanup(request))

        mock_cleanup.assert_called_once_with()
        mock_store.assert_not_called()
        messages = [message.message for message in get_messages(request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("Could not clean the repository", messages[0])


class LinkedResetDiskStateTest(ComponentTestCase):
    def create_component(self) -> Component:
        return self.create_link()

    def test_reset_keep_clears_disk_state_for_linked_components(self) -> None:
        unit = self.get_unit(translation=self.translation)
        unit.translate(self.user, "Ahoj svete!", STATE_TRANSLATED)
        unit.refresh_from_db()
        self.assertIn("disk_state", unit.details)

        with patch.object(Component, "queue_background_task", autospec=True):
            self.assertTrue(
                self.component.do_reset(self.get_request(), keep_changes=True)
            )

        unit.refresh_from_db()
        self.assertNotIn("disk_state", unit.details)
        self.assertTrue(
            PendingUnitChange.objects.for_component(
                cast("Component", self.component.linked_component),
                apply_filters=False,
                include_linked=True,
            )
            .filter(unit=unit)
            .exists()
        )

    def test_restore_pending_translation_files_signals_linked_component(self) -> None:
        root_component = cast("Component", self.component.linked_component)
        self.change_unit("Ahoj svete!\n", translation=self.translation)
        with root_component.repository.lock:
            pathlib.Path(cast("str", self.translation.get_filename())).unlink(
                missing_ok=True
            )

        with (
            patch.object(
                Component, "can_restore_missing_translation_file", return_value=True
            ),
            patch.object(Component, "restore_missing_translation_file", autospec=True),
            patch.object(
                Component, "send_post_commit_signal", autospec=True
            ) as mock_signal,
        ):
            self.assertTrue(
                root_component.restore_pending_translation_files(
                    request=self.get_request(),
                    user=self.user,
                )
            )

        mock_signal.assert_called_once_with(self.component, store_hash=False)


class ComponentHostKeyHandlingTest(SimpleTestCase):
    def test_non_pinned_host_uses_openssh_alias_for_key_lookup(self) -> None:
        repository = Mock(
            validate_remote_url=Mock(
                return_value=SimpleNamespace(
                    scheme="ssh",
                    hostname="alias.example",
                    port=22,
                    ssh_username="git",
                    ssh_explicit_port=None,
                    requires_pinning=False,
                )
            )
        )
        component = SimpleNamespace(
            repository=repository,
            repo="git@alias.example:repo.git",
            push="",
            log_info=Mock(),
        )
        connection_mock = SimpleNamespace(
            hostname="real.example", port=2222, host_key_alias="host-key-alias"
        )
        with (
            patch(
                "weblate.trans.models.component.resolve_ssh_connection",
                return_value=connection_mock,
            ),
            patch(
                "weblate.trans.models.component.has_host_key", return_value=False
            ) as has_host_key,
            patch("weblate.trans.models.component.add_host_key") as add_host_key,
        ):
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        has_host_key.assert_called_once_with("real.example", 2222, "host-key-alias")
        add_host_key.assert_called_once_with(
            None,
            "real.example",
            2222,
            host_key_alias="host-key-alias",
            restrict_private=False,
            validated_addresses=None,
        )

    def test_existing_push_host_is_not_rescanned_for_new_repository_host(self) -> None:
        repository = Mock()
        repository.validate_remote_url.side_effect = [
            SimpleNamespace(
                scheme="ssh",
                hostname="new.example",
                port=22,
                addresses=("192.0.2.1",),
                requires_pinning=True,
            ),
            SimpleNamespace(
                scheme="ssh",
                hostname="pinned.example",
                port=22,
                addresses=("192.0.2.2",),
                requires_pinning=True,
            ),
        ]
        component = SimpleNamespace(
            repository=repository,
            repo="git@new.example:repo.git",
            push="git@pinned.example:repo.git",
            log_info=Mock(),
        )
        with (
            patch(
                "weblate.trans.models.component.has_host_key",
                side_effect=[False, True],
            ) as has_host_key,
            patch("weblate.trans.models.component.add_host_key") as add_host_key,
        ):
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        self.assertEqual(
            has_host_key.call_args_list,
            [call("new.example", 22, None), call("pinned.example", 22, None)],
        )
        add_host_key.assert_called_once_with(
            None,
            "new.example",
            22,
            restrict_private=True,
            validated_addresses=("192.0.2.1",),
        )

    def test_ssh_destination_error_logs_sensitive_detail(self) -> None:
        repository = Mock(
            validate_remote_url=Mock(
                return_value=SimpleNamespace(
                    scheme="ssh",
                    hostname="alias.example",
                    ssh_username="git",
                    ssh_explicit_port=None,
                    requires_pinning=False,
                )
            )
        )
        component = SimpleNamespace(
            repository=repository,
            repo="git@alias.example:repo.git",
            push="",
            log_info=Mock(),
        )
        with (
            patch(
                "weblate.trans.models.component.resolve_ssh_connection",
                side_effect=ValidationError("Invalid SSH configuration"),
            ),
            patch("weblate.trans.models.component.add_host_key") as add_host_key,
        ):
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        component.log_info.assert_any_call(
            "could not resolve SSH host key destination: %s",
            "Invalid SSH configuration",
            sensitive=True,
            public_message="could not resolve SSH host key destination",
        )
        add_host_key.assert_not_called()

    def test_add_host_key_skips_invalid_remote(self) -> None:
        repository = Mock(
            validate_remote_url=Mock(
                side_effect=RepositoryError(0, "repository URL is no longer allowed")
            )
        )
        component = SimpleNamespace(
            repository=repository,
            repo="git@private.example:owner/repo.git",
            push="",
            log_info=Mock(),
            error_text=Mock(
                return_value="Fetching VCS repository from fork.example is not allowed."
            ),
        )

        with patch("weblate.trans.models.component.add_host_key") as add_host_key:
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        repository.validate_remote_url.assert_called_once_with(component.repo)
        add_host_key.assert_not_called()
        self.assertNotIn("private.example", str(component.log_info.call_args_list))

    def test_add_host_key_does_not_log_rejected_fork_hostname(self) -> None:
        fork_url = "git@fork.example:owner/repo.git"
        repository = Mock(spec=GitMergeRequestBase)
        repository.get_fork_push_url.return_value = fork_url
        repository.validate_remote_url.side_effect = [
            SimpleNamespace(scheme="https"),
            RepositoryError(
                0, "Fetching VCS repository from fork.example is not allowed."
            ),
        ]
        component = SimpleNamespace(
            repository=repository,
            repo="https://upstream.example/owner/repo.git",
            push="",
            log_info=Mock(),
            error_text=Mock(
                return_value="Fetching VCS repository from fork.example is not allowed."
            ),
        )

        with patch("weblate.trans.models.component.add_host_key") as add_host_key:
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        repository.validate_remote_url.assert_has_calls(
            [call(component.repo), call(fork_url)]
        )
        add_host_key.assert_not_called()
        component.log_info.assert_any_call(
            "skipping SSH key for invalid repository URL: %s",
            "Fetching VCS repository from fork.example is not allowed.",
            sensitive=True,
            public_message="skipping SSH key for invalid repository URL",
        )

    def test_add_host_key_uses_generated_fork_remote(self) -> None:
        fork_url = "git@fork.example:owner/repo.git"
        repository = Mock(spec=GitMergeRequestBase)
        repository.get_fork_push_url.return_value = fork_url
        repository.validate_remote_url.side_effect = [
            SimpleNamespace(scheme="https"),
            SimpleNamespace(
                scheme="ssh",
                hostname="fork.example",
                port=22,
                addresses=("93.184.216.34",),
                requires_pinning=True,
            ),
        ]
        component = SimpleNamespace(
            repository=repository,
            repo="https://upstream.example/owner/repo.git",
            push="",
            log_info=Mock(),
            error_text=Mock(
                return_value="Fetching VCS repository from fork.example is not allowed."
            ),
        )

        with patch("weblate.trans.models.component.add_host_key") as add_host_key:
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        self.assertEqual(
            repository.validate_remote_url.call_args_list,
            [
                call(component.repo),
                call(fork_url),
            ],
        )
        repository.get_fork_push_url.assert_called_once_with()
        add_host_key.assert_called_once_with(
            None,
            "fork.example",
            22,
            restrict_private=True,
            validated_addresses=("93.184.216.34",),
        )
        component.log_info.assert_any_call(
            "adding SSH host key for %s:%s",
            "fork.example",
            22,
            sensitive=True,
            public_message="adding SSH host key",
        )

    def test_add_host_key_uses_effective_validated_destination(self) -> None:
        target = SimpleNamespace(
            scheme="ssh",
            hostname="alias.example",
            connection_hostname="effective.example",
            port=2222,
            addresses=("93.184.216.34", "2001:4860:4860::8888"),
            requires_pinning=True,
        )
        component = SimpleNamespace(
            repository=Mock(
                validate_remote_url=Mock(return_value=target),
            ),
            repo="git@alias.example:repo.git",
            push="",
            log_info=Mock(),
            error_text=Mock(
                return_value="Fetching VCS repository from fork.example is not allowed."
            ),
        )

        with patch("weblate.trans.models.component.add_host_key") as add_host_key:
            Component.add_ssh_host_key(component)  # type: ignore[arg-type]

        component.repository.validate_remote_url.assert_called_once_with(component.repo)
        add_host_key.assert_called_once_with(
            None,
            "alias.example",
            2222,
            restrict_private=True,
            validated_addresses=("93.184.216.34", "2001:4860:4860::8888"),
        )
        component.log_info.assert_any_call(
            "adding SSH host key for %s:%s",
            "alias.example",
            2222,
            sensitive=True,
            public_message="adding SSH host key",
        )

    def test_error_text_preserves_newlines(self) -> None:
        component = SimpleNamespace(
            repo="ssh://git@example.com/private/repo.git",
            push="",
            full_path="/srv/weblate/data/vcs/test",
        )

        error_text = Component.error_text(
            component,  # type: ignore[arg-type]
            RepositoryError(
                255,
                (
                    "Problem running 'git remote update gerrit'\n"
                    "Fetching gerrit\n"
                    "Host key verification failed.\n"
                    "/srv/weblate/data/vcs/test/.git/index.lock"
                ),
            ),
        )

        self.assertIn(
            "Problem running 'git remote update gerrit'\nFetching gerrit", error_text
        )
        self.assertIn("\nHost key verification failed.\n", error_text)
        self.assertIn(".../.git/index.lock", error_text)

    def test_validate_repository_compatibility_retries_tofu(self) -> None:
        error = RepositoryError(
            255,
            "No ED25519 host key is known for example.com.\n"
            "Host key verification failed.\n",
        )
        component = SimpleNamespace(
            repository=Mock(
                validate_pull_url=Mock(),
                validate_push_url=Mock(),
                validate_remote_compatibility=Mock(side_effect=[error, None]),
            ),
            repo="ssh://git@example.com/repo.git",
            push="",
            branch="main",
            error_text=Mock(return_value=error.get_message()),
            add_ssh_host_key=Mock(),
        )

        Component.validate_repository_compatibility(component)  # type: ignore[arg-type]

        component.repository.validate_pull_url.assert_called_with(component.repo)
        component.repository.validate_push_url.assert_not_called()
        self.assertEqual(
            component.repository.validate_remote_compatibility.call_args_list,
            [
                ((component.repo, component.branch),),
                ((component.repo, component.branch),),
            ],
        )
        component.add_ssh_host_key.assert_called_once_with()

    def test_handle_update_error_host_key_validation(self) -> None:
        component = SimpleNamespace(
            add_ssh_host_key=Mock(),
            ssh_host_key_error=Component.ssh_host_key_error,
        )

        for error, retry, message in (
            (
                HOST_KEY_MISMATCH_ERROR,
                True,
                "The SSH host key for the repository has changed. A server administrator must verify the new fingerprint before replacing the stored host key.",
            ),
            (
                "Host key verification failed.",
                False,
                "Could not verify the SSH host key. A server administrator must verify and add it.",
            ),
        ):
            with self.subTest(error=error):
                with self.assertRaises(ValidationError) as cm:
                    Component.handle_update_error(component, error, retry)  # type: ignore[arg-type]
                component.add_ssh_host_key.assert_not_called()
                self.assertEqual(cm.exception.message_dict["repo"], [message])

    def test_repo_needs_push_host_key_mismatch_skips_tofu_retry(self) -> None:
        error = RepositoryError(255, HOST_KEY_MISMATCH_ERROR)
        component = SimpleNamespace(
            repository=Mock(needs_push=Mock(side_effect=error)),
            error_text=Mock(return_value=HOST_KEY_MISMATCH_ERROR),
            get_repository_alert_details=Mock(
                return_value={
                    "error": HOST_KEY_MISMATCH_ERROR,
                    "diagnoses": [{"code": "ssh_host_key_mismatch"}],
                }
            ),
            add_alert=Mock(),
            add_ssh_host_key=Mock(),
            push_branch="main",
            project=Mock(),
        )

        with patch("weblate.trans.models.component.report_error") as mocked_report:
            self.assertFalse(
                Component.repo_needs_push(component)  # type: ignore[arg-type]
            )

        component.add_ssh_host_key.assert_not_called()
        component.get_repository_alert_details.assert_called_once_with(error)
        component.add_alert.assert_called_once_with(
            "PushFailure",
            error=HOST_KEY_MISMATCH_ERROR,
            diagnoses=[{"code": "ssh_host_key_mismatch"}],
        )
        mocked_report.assert_called_once()


class LinkedEditTest(ViewTestCase):
    def create_component(self) -> Component:
        return self.create_link()

    def test_linked(self) -> None:
        # Grab current revision
        start_rev = self.component.repository.last_revision

        # Translate all units
        for unit in Unit.objects.iterator():
            if not unit.is_source:
                unit.translate(self.user, "test", STATE_TRANSLATED)

        # No commit now
        self.assertEqual(start_rev, self.component.repository.last_revision)

        # Commit pending changes
        self.component.commit_pending("test", None)
        self.assertNotEqual(start_rev, self.component.repository.last_revision)
        self.assertEqual(4, self.component.repository.count_outgoing())


class ComponentEditTest(ViewTestCase):
    """Test for error handling."""

    @staticmethod
    def remove_units(store) -> None:
        store.store.units = []
        store.save()

    def test_unit_disappear(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")

        if self.component.has_template():
            self.remove_units(self.component.template_store)
        self.remove_units(translation.store)

        # Clean class cache
        self.component.drop_template_store_cache()
        translation.drop_store_cache()

        unit = translation.unit_set.all()[0]

        self.assertTrue(unit.translate(self.user, ["Empty"], STATE_TRANSLATED))


class ComponentEditMonoTest(ComponentEditTest):
    """Test for error handling."""

    def create_component(self) -> Component:
        return self.create_ts_mono()

    @staticmethod
    def remove_units(store) -> None:
        store.store.parse(store.store.XMLskeleton.replace("\n", "").encode())
        store.save()

    def test_unit_add(self) -> None:
        translation = self.component.translation_set.get(language_code="cs")

        self.remove_units(translation.store)

        # Clean class cache
        translation.drop_store_cache()

        unit = translation.unit_set.all()[0]

        self.assertTrue(unit.translate(self.user, ["Empty"], STATE_TRANSLATED))

    def test_readonly(self) -> None:
        source = self.component.translation_set.get(language_code="en")

        # The source string is always translated
        self.assertEqual(source.unit_set.all()[0].state, STATE_TRANSLATED)

        self.component.edit_template = False
        self.component.save()

        # It should be now read-only
        self.assertEqual(source.unit_set.all()[0].state, STATE_READONLY)


class ComponentKeyFilterTest(ViewTestCase):
    """Test the key filtering implementation in Component."""

    KEY_FILTER = "^tr"

    def create_component(self) -> Component:
        return self.create_android(key_filter=self.KEY_FILTER)

    def test_get_key_filter_re(self) -> None:
        self.assertEqual(self.component.key_filter_re.pattern, self.KEY_FILTER)

    def test_get_filtered_result(self) -> None:
        for translation in self.component.translation_set.all():
            with self.subTest(language=translation.language_code):
                self.assertQuerySetEqual(
                    translation.unit_set.values_list("context", flat=True), ["try"]
                )

    def test_change_key_filter(self) -> None:
        self.component.key_filter = "^th"
        self.component.save()
        self.assertEqual(self.component.key_filter_re.pattern, "^th")
        translations = self.component.translation_set.all()
        for translation in translations:
            units = translation.unit_set.all()
            self.assertEqual(units.count(), 1)
            self.assertEqual(units.all()[0].context, "thanks")

        self.component.key_filter = ""
        self.component.save()
        self.assertEqual(self.component.key_filter_re.pattern, "")
        translations = self.component.translation_set.all()
        for translation in translations:
            units = translation.unit_set.all()
            self.assertEqual(len(units), 4)

    def test_bilingual_component(self) -> None:
        project = self.component.project
        component = self.create_po(
            name="Bilingual Test", project=project, key_filter="^tr"
        )
        # Save should remove it
        self.assertEqual(component.key_filter, "")
        self.assertEqual(component.key_filter_re.pattern, "")

        # Verify validation will reject it
        component.key_filter = "^tr"
        with self.assertRaisesMessage(
            ValidationError,
            "To use the key filter, the file format must be monolingual.",
        ):
            component.clean()


class ComponentJSONKeyFilterTest(ComponentKeyFilterTest):
    """Test filtering for formats supporting both monolingual and bilingual use."""

    KEY_FILTER = "^(?!(hello|orangutan|thanks)$).+$"

    def create_component(self) -> Component:
        return self.create_json_mono(key_filter=self.KEY_FILTER)


class ComponentRepoWebTestCase(FixtureTestCase):
    def test_linked_children_hidden_in_file_links(self) -> None:
        visible = self.create_github_repo_link()
        hidden = self.create_link_existing(
            name="Hidden linked component", slug="hidden-linked-component"
        )
        Component.objects.filter(pk=hidden.pk).update(restricted=True)
        hidden.refresh_from_db()
        visible.refresh_from_db()
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.can_access_component(hidden))
        self.assertTrue(self.user.can_access_component(visible))
        template = (
            "https://editor.example/?"
            "{% for child in component_linked_children %}"
            "{{ child.full_name }}{% endfor %}"
        )
        Component.objects.filter(pk=self.component.pk).update(repoweb=template)
        self.assertEqual(
            visible.get_repoweb_link("test.py", "42", user=self.user),
            "https://editor.example/?",
        )
        self.assertEqual(
            visible.get_repoweb_link(
                "test.py", "42", template, user=self.user, editor_template=True
            ),
            "https://editor.example/?",
        )

    def test_editor_link_omits_inaccessible_repository_owner(self) -> None:
        visible = self.create_github_repo_link()
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        visible.refresh_from_db()
        self.user.clear_permissions_cache()
        self.assertFalse(self.user.can_access_component(self.component))
        self.assertTrue(self.user.can_access_component(visible))
        self.assertFalse(self.user.has_perm("meta:vcs.view", visible))

        benign = "https://editor.example/{{ filename }}#{{ line }}/{{ branch }}"
        self.assertEqual(
            visible.get_repoweb_link(
                "test.py", "42", benign, user=self.user, editor_template=True
            ),
            "https://editor.example/test.py#42/",
        )
        self.assertIsNone(
            visible.get_repoweb_link(
                "test.py",
                "42",
                "https://editor.example/{{ project_slug }}/{{ component_slug }}/{{ branch }}",
                user=self.user,
                editor_template=True,
            )
        )

        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.user.clear_permissions_cache()
        self.assertEqual(
            visible.get_repoweb_link(
                "test.py", "42", benign, user=self.user, editor_template=True
            ),
            "https://editor.example/test.py#42/main",
        )

    def test_editor_link_hides_branch_for_legacy_chain(self) -> None:
        self.component.repo = "https://github.com/example/private-repo.git"
        Component.objects.filter(pk=self.component.pk).update(repo=self.component.repo)
        middle = self.create_link_existing(name="Middle link", slug="middle-link")
        visible = self.create_link_existing(name="Visible link", slug="visible-link")
        # Simulate a chain stored before save-time link validation was added.
        Component.objects.filter(pk=visible.pk).update(
            repo=middle.get_repo_link_url(), linked_component=middle
        )
        Component.objects.filter(pk=self.component.pk).update(restricted=True)
        self.component.refresh_from_db()
        middle.refresh_from_db()
        # A previous permission lookup on the original instance can retain
        # its direct repository owner after the database-only link update.
        visible = Component.objects.get(pk=visible.pk)
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.can_access_component(visible))
        self.assertTrue(self.user.can_access_component(middle))
        self.assertFalse(self.user.can_access_component(self.component))
        self.assertFalse(self.user.has_perm("meta:vcs.view", visible))

        template = "https://editor.example/{{ filename }}#{{ line }}/{{ branch }}"
        self.assertEqual(
            visible.get_repoweb_link(
                "test.py", "42", template, user=self.user, editor_template=True
            ),
            "https://editor.example/test.py#42/",
        )

    def test_invalid_template_omits_link(self) -> None:
        for template in ("{% invalid %}", "{{ filename|invalid }}"):
            with self.subTest(template=template):
                self.component.repoweb = template
                self.assertIsNone(self.get_url())

    def test_render_limit_omits_link(self) -> None:
        self.component.repoweb = "https://example.com/{{ filename }}"
        with patch(
            "weblate.trans.models.component.render_template",
            side_effect=TemplateSyntaxError("Template output exceeds its size limit."),
        ) as render:
            self.assertIsNone(self.get_url())
        render.assert_called_once()

    def test_unexpected_render_failure_propagates(self) -> None:
        self.component.repoweb = "https://example.com/{{ filename }}"
        with (
            patch(
                "weblate.trans.models.component.render_template",
                side_effect=RuntimeError("bug"),
            ),
            self.assertRaisesMessage(RuntimeError, "bug"),
        ):
            self.get_url()

    def get_url(self) -> str | None:
        return self.component.get_repoweb_link("test.py", "42", user=self.user)

    def test_provided(self) -> None:
        self.component.repoweb = (
            "https://example.com/{{branch}}/f/{{filename}}#_{{line}}"
        )
        self.assertEqual("https://example.com/main/f/test.py#_42", self.get_url())

    def test_blank(self) -> None:
        self.assertIsNone(self.get_url())

    def test_translations_provided(self) -> None:
        self.component.repoweb = (
            "https://example.com/source/{{branch}}/f/{{filename}}#_{{line}}"
        )
        self.component.repoweb_translations = (
            "https://example.com/translations/{{branch}}/f/{{filename}}#_{{line}}"
        )
        self.assertEqual(
            "https://example.com/source/main/f/test.py#_42",
            self.component.get_repoweb_link("test.py", "42", user=self.user),
        )
        self.assertEqual(
            "https://example.com/translations/main/f/test.po#_1",
            self.component.get_repoweb_link(
                "test.po", "1", user=self.user, is_translation=True
            ),
        )

    def test_translations_fallback(self) -> None:
        self.component.repoweb = (
            "https://example.com/source/{{branch}}/f/{{filename}}#_{{line}}"
        )
        self.assertEqual(
            "https://example.com/source/main/f/test.po#_1",
            self.component.get_repoweb_link(
                "test.po", "1", user=self.user, is_translation=True
            ),
        )

    def test_repo_link_generation_bitbucket(self) -> None:
        """Test changing repo attribute to check repo generation links."""
        self.component.repo = "ssh://git@bitbucket.org/marcus/project-x.git"
        self.assertEqual(
            self.component.get_bitbucket_git_repoweb_template(),
            "https://bitbucket.org/marcus/project-x/blob/{{branch}}/{{filename}}#{{line}}",
        )

        self.component.repo = "git@bitbucket.org:marcus/project-x.git"
        self.assertEqual(
            self.component.get_bitbucket_git_repoweb_template(),
            "https://bitbucket.org/marcus/project-x/blob/{{branch}}/{{filename}}#{{line}}",
        )

        self.assertEqual(
            "https://bitbucket.org/marcus/project-x/blob/main/test.py#42",
            self.get_url(),
        )

    def test_repo_link_generation_github(self) -> None:
        """Test changing repo attribute to check repo generation links."""
        self.component.repo = "git://github.com/marcus/project-x.git"
        self.assertEqual(
            self.component.get_github_repoweb_template(),
            "https://github.com/marcus/project-x/blob/{{branch}}/{{filename}}#L{{line}}",
        )

        self.component.repo = "git@github.com:marcus/project-x.git"
        self.assertEqual(
            self.component.get_github_repoweb_template(),
            "https://github.com/marcus/project-x/blob/{{branch}}/{{filename}}#L{{line}}",
        )

        self.assertEqual(
            "https://github.com/marcus/project-x/blob/main/test.py#L42", self.get_url()
        )

    def create_github_repo_link(self) -> Component:
        self.component.repo = "https://github.com/marcus/project-x.git"
        Component.objects.filter(pk=self.component.pk).update(repo=self.component.repo)
        return self.create_link_existing(
            name="Linked repository browser",
            slug="linked-repository-browser",
        )

    def test_repo_link_generation_linked_github_with_user(self) -> None:
        """Test generated repository browser links for linked repositories."""
        component = self.create_github_repo_link()

        self.assertEqual(
            "https://github.com/marcus/project-x/blob/main/test.py#L42",
            component.get_repoweb_link("test.py", "42", user=self.user),
        )

    def test_repo_link_generation_linked_github_with_acting_user(self) -> None:
        """Test generated repository browser links delegate acting user."""
        component = self.create_github_repo_link()
        self.enterContext(acting_user_context(self.user))

        self.assertEqual(
            "https://github.com/marcus/project-x/blob/main/test.py#L42",
            component.get_repoweb_link("test.py", "42"),
        )

    def test_repo_link_generation_pagure(self) -> None:
        """Test changing repo attribute to check repo generation links."""
        self.component.repo = "https://pagure.io/f/ATEST"
        self.assertEqual(
            self.component.get_pagure_repoweb_template(),
            "https://pagure.io/f/ATEST/blob/{{branch}}/f/{{filename}}/#_{{line}}",
        )

        self.assertEqual(
            "https://pagure.io/f/ATEST/blob/main/f/test.py/#_42", self.get_url()
        )

    def test_repo_link_generation_azure(self) -> None:
        """Test changing repo attribute to check repo generation links."""
        self.component.repo = "f@vs-ssh.visualstudio.com:v3/f/c/ATEST"
        self.assertEqual(
            self.component.get_azure_repoweb_template(),
            "https://dev.azure.com/f/c/_git/ATEST/blob/{{branch}}/{{filename}}#L{{line}}",
        )

        self.component.repo = "git@ssh.dev.azure.com:v3/f/c/ATEST"
        self.assertEqual(
            self.component.get_azure_repoweb_template(),
            "https://dev.azure.com/f/c/_git/ATEST/blob/{{branch}}/{{filename}}#L{{line}}",
        )

        self.component.repo = "https://f.visualstudio.com/c/_git/ATEST"
        self.assertEqual(
            self.component.get_azure_repoweb_template(),
            "https://dev.azure.com/f/c/_git/ATEST/blob/{{branch}}/{{filename}}#L{{line}}",
        )

        self.assertEqual(
            "https://dev.azure.com/f/c/_git/ATEST/blob/main/test.py#L42",
            self.get_url(),
        )

    def test_repo_link_generation_azure_omits_credentials(self) -> None:
        token = "test-token"
        self.component.repo = f"https://user:{token}@f.visualstudio.com/c/_git/ATEST"
        expected = "https://dev.azure.com/f/c/_git/ATEST/blob/main/test.py#L42"

        self.assertEqual(self.get_url(), expected)
        self.assertEqual(
            self.component.get_repoweb_link("test.py", "42", user=get_anonymous()),
            expected,
        )
        self.assertNotIn(token, expected)

        self.component.repo = "https://dev.azure.com/f/c/_git/ATEST"
        self.assertEqual(self.get_url(), expected)
