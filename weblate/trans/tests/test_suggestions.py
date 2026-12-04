# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for suggestion views."""

from __future__ import annotations

from unittest.mock import Mock, patch

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from weblate.auth.results import Denied
from weblate.checks.base import check_alternatives
from weblate.checks.models import CHECKS, Check
from weblate.trans.models import Suggestion, WorkflowSetting
from weblate.trans.models.suggestion import SuggestionCheckResults
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.utils.state import STATE_READONLY


class SuggestionsTest(ReusableViewTestCase):
    def test_slow_check_without_alternatives_marks_display_incomplete(self) -> None:
        self.add_suggestion_1()
        suggestion = Suggestion.objects.get()
        check = Mock(skip_suggestions=False)
        check.check_target.return_value = False
        with (
            patch.object(CHECKS, "target", {"test": check}),
            patch("weblate.trans.models.suggestion.thread_time", side_effect=[0, 1]),
        ):
            result = suggestion._collect_checks(0.5)  # ruff: ignore[private-member-access]

        self.assertTrue(result.incomplete)

    def test_display_description_uses_shared_deadline(self) -> None:
        self.add_suggestion_1()
        suggestion = Suggestion.objects.get()
        check = Check(name="test")

        def describe() -> str:
            list(check_alternatives(["source"], ["target"], lambda _s, _t: True))
            return "description"

        with (
            patch.object(
                Suggestion,
                "_collect_checks",
                return_value=SuggestionCheckResults([check], False),
            ),
            patch.object(Check, "get_plain_description", side_effect=describe),
            patch("weblate.checks.base.thread_time", return_value=float("inf")),
        ):
            result = suggestion.get_display_checks(float("inf"))
        self.assertTrue(result.incomplete)
        self.assertEqual(result.checks, [])

    def test_incomplete_display_checks_are_visible(self) -> None:
        self.add_suggestion_1()
        translate_url = reverse("translate", kwargs=self.kw_translation)
        with patch(
            "weblate.trans.templatetags.translations.SUGGESTION_CHECK_DISPLAY_CPU_SECONDS",
            0,
        ):
            response = self.client.get(f"{translate_url}?offset=1")
        self.assertContains(response, "Some suggestion checks could not be completed.")

    def add_suggestion_1(self):
        return self.edit_unit("Hello, world!\n", "Nazdar svete!\n", suggest="yes")

    def add_suggestion_2(self):
        return self.edit_unit("Hello, world!\n", "Ahoj svete!\n", suggest="yes")

    def test_glossary_suggestion_preserves_explanation_draft(self) -> None:
        self.component.is_glossary = True
        self.component.save(update_fields=["is_glossary"])
        self.make_manager()
        unit = self.change_unit("Ahoj!\n")
        unit.update_explanation("Greeting", self.user)

        for target, explanation in [
            (unit.target, "Informal greeting"),
            ("Nazdar!\n", "Informal greeting"),
            ("Nazdar!\n", ""),
        ]:
            with self.subTest(target=target, explanation=explanation):
                response = self.edit_unit(
                    unit.source, target, explanation=explanation, suggest="yes"
                )
                self.assertContains(
                    response, "Suggestions can only change the translation."
                )
                self.assertContains(response, "To save the explanation directly")
                form = response.context["form"]
                self.assertIn("explanation", form.errors)
                self.assertEqual(form["explanation"].value(), explanation)
                self.assertEqual(form.data["target_0"], target)
                unit.refresh_from_db()
                self.assertEqual(unit.target, "Ahoj!\n")
                self.assertEqual(unit.explanation, "Greeting")
                self.assertFalse(unit.suggestion_set.exists())

        self.edit_unit(
            unit.source,
            "Nazdar!\n",
            explanation="Informal greeting",
            **{"save-stay": "yes"},
        )
        unit.refresh_from_db()
        self.assertEqual(unit.target, "Nazdar!\n")
        self.assertEqual(unit.explanation, "Informal greeting")

    def test_glossary_source_explanation_suggestion(self) -> None:
        self.component.is_glossary = True
        self.component.save(update_fields=["is_glossary"])
        unit = self.get_unit(language="en")
        response = self.edit_unit(
            unit.source,
            unit.target,
            language="en",
            explanation="A greeting",
            suggest="yes",
        )
        self.assertContains(response, "Suggestions can only change the translation.")
        unit.refresh_from_db()
        self.assertEqual(unit.explanation, "")
        self.assertFalse(unit.suggestion_set.exists())

    def test_glossary_translation_only_suggestion(self) -> None:
        self.component.is_glossary = True
        self.component.save(update_fields=["is_glossary"])
        unit = self.get_unit()
        unit.update_explanation("First line\nSecond line", self.user)
        self.edit_unit(
            unit.source,
            "Ahoj!\n",
            explanation="First line\r\nSecond line",
            suggest="yes",
        )
        self.edit_unit(unit.source, "Nazdar!\n", suggest="yes")
        self.assertCountEqual(
            unit.suggestion_set.values_list("target", flat=True),
            ["Ahoj!\n", "Nazdar!\n"],
        )
        unit.refresh_from_db()
        self.assertEqual(unit.explanation, "First line\nSecond line")

    def test_glossary_suggest_only_explanation(self) -> None:
        self.component.is_glossary = True
        self.component.save(update_fields=["is_glossary"])
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            enable_suggestions=True,
            restrict_direct_editing=True,
        )
        unit = self.get_unit()
        response = self.client.get(unit.get_absolute_url(), follow=True)
        self.assertIn("readonly", response.context["form"]["explanation"].as_widget())
        self.assertContains(
            response, "To propose an explanation change, leave a comment."
        )
        response = self.edit_unit(
            unit.source, "Ahoj!\n", explanation="Greeting", suggest="yes"
        )
        self.assertContains(response, "Suggestions can only change the translation.")
        self.assertNotContains(response, "To save the explanation directly")
        self.assertFalse(unit.suggestion_set.exists())

    def test_add(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        # Try empty suggestion (should not be added)
        response = self.edit_unit("Hello, world!\n", "", suggest="yes")
        # We should stay on same message
        self.assert_redirects_offset(response, translate_url, 1)

        # Add first suggestion
        response = self.add_suggestion_1()
        # We should get to second message
        self.assert_redirects_offset(response, translate_url, 2)

        # Add second suggestion
        response = self.add_suggestion_2()
        # We should get to second message
        self.assert_redirects_offset(response, translate_url, 2)

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of suggestions
        self.assertEqual(translation.stats.suggestions, 1)
        self.assert_backend(0)

        # Unit should not be translated
        self.assertEqual(len(unit.all_checks), 0)
        self.assertFalse(unit.translated)
        self.assertFalse(unit.fuzzy)
        self.assertEqual(len(self.get_unit().suggestions), 2)

    def test_add_same(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        # Add first suggestion
        response = self.add_suggestion_1()
        # We should get to second message
        self.assert_redirects_offset(response, translate_url, 2)
        # Add first suggestion
        response = self.add_suggestion_1()
        # We should stay on same message
        self.assert_redirects_offset(response, translate_url, 1)

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")

        # Check number of suggestions
        self.assertEqual(translation.stats.suggestions, 1)
        self.assert_backend(0)

        # Unit should not be translated
        self.assertEqual(len(unit.all_checks), 0)
        self.assertFalse(unit.translated)
        self.assertFalse(unit.fuzzy)
        self.assertEqual(len(self.get_unit().suggestions), 1)

    def test_delete(self, **kwargs) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        # Create two suggestions
        self.add_suggestion_1()
        self.add_suggestion_2()

        # Get ids of created suggestions
        suggestions = self.get_unit().suggestions.values_list("pk", flat=True)
        self.assertEqual(len(suggestions), 2)

        # Delete one of suggestions
        response = self.edit_unit(
            "Hello, world!\n", "", delete=suggestions[0], **kwargs
        )
        self.assert_redirects_offset(response, translate_url, 1)

        # Ensure we have just one
        suggestions = self.get_unit().suggestions.values_list("pk", flat=True)
        self.assertEqual(len(suggestions), 1)

    def test_change_diff_for_deleted_suggestion(self, **kwargs) -> None:
        """
        Check that the diff for deleted suggestion is correctly displayed.

        When a suggestion is deleted, the diff for the deleted suggestion
        should be the same as the corresponding "Suggestion added"
        """
        translate_url = reverse("translate", kwargs=self.kw_translation)
        self.edit_unit("Hello, world!\n", "Nazdar!\n")
        self.add_suggestion_1()
        response = self.client.get(translate_url)
        self.assertNotContains(response, "Suggestion removed")
        # 1st diff occurrence is in the "Suggestions" tab, the 2nd in "History" tab
        self.assertContains(
            response,
            """Nazdar<ins><span class="hlspace"><span class="space-space"> </span></span>svete</ins>!""",
            count=2,
        )

        suggestions = self.get_unit().suggestions.values_list("pk", flat=True)
        self.assertEqual(len(suggestions), 1)
        response = self.edit_unit(
            "Hello, world!\n", "", delete=suggestions[0], **kwargs
        )

        response = self.client.get(translate_url)
        self.assertContains(response, "Suggestion removed", count=1)
        self.assertContains(response, "Suggestion added", count=1)
        # both diff occurrence are in "History" tab,
        # as suggestion is no longer visible in the "Suggestion" tab
        self.assertContains(
            response,
            """Nazdar<ins><span class="hlspace"><span class="space-space"> </span></span>svete</ins>!""",
            count=2,
        )

    def test_delete_spam(self) -> None:
        self.test_delete(spam="1")

    def test_accept_edit(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        # Create suggestion
        self.add_suggestion_1()

        # Get ids of created suggestions
        suggestion = self.get_unit().suggestions[0].pk

        # Accept one of suggestions
        response = self.edit_unit("Hello, world!\n", "", accept_edit=suggestion)
        self.assert_redirects_offset(response, translate_url, 1)

    def test_accept(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        # Create two suggestions
        self.add_suggestion_1()
        self.add_suggestion_2()

        # Get ids of created suggestions
        suggestions = self.get_unit().suggestions
        self.assertEqual(suggestions.count(), 2)

        # Accept one of suggestions
        response = self.edit_unit(
            "Hello, world!\n", "", accept=suggestions.get(target="Ahoj svete!\n").pk
        )
        self.assert_redirects_offset(response, translate_url, 2)

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of suggestions
        self.assertEqual(translation.stats.suggestions, 1)

        # Unit should be translated
        self.assertEqual(len(unit.all_checks), 0)
        self.assertTrue(unit.translated)
        self.assertFalse(unit.fuzzy)
        self.assertEqual(unit.target, "Ahoj svete!\n")
        self.assert_backend(1)
        self.assertEqual(len(self.get_unit().suggestions), 1)

    def test_accept_anonymous(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        self.client.logout()
        # Create suggestions
        self.add_suggestion_1()

        self.client.login(username="testuser", password="testpassword")

        # Get ids of created suggestion
        suggestions = list(self.get_unit().suggestions)
        self.assertEqual(len(suggestions), 1)

        suggestion = suggestions[0]
        if suggestion.user is None:
            msg = "Suggestion user should not be None"
            raise AssertionError(msg)

        user = suggestion.user
        self.assertEqual(user.username, settings.ANONYMOUS_USER_NAME)

        # Accept one of suggestions
        with self.captureOnCommitCallbacks(execute=True):
            response = self.edit_unit("Hello, world!\n", "", accept=suggestions[0].pk)
        self.assert_redirects_offset(response, translate_url, 2)

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of suggestions
        self.assertEqual(translation.stats.suggestions, 0)

        # Unit should be translated
        self.assertEqual(unit.target, "Nazdar svete!\n")

    def test_vote_language(self) -> None:
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            enable_suggestions=True,
            suggestion_voting=True,
            suggestion_autoaccept=0,
        )

        self.assert_vote()

    def test_restrict_direct_editing(self) -> None:
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            enable_suggestions=True,
            restrict_direct_editing=True,
        )
        unit = self.get_unit()

        permission = self.user.has_perm("unit.edit", unit)
        self.assertIsInstance(permission, Denied)
        self.assertEqual(
            permission.reason,
            "Only privileged users can edit strings directly in this language because "
            "of its translation workflow. Add a suggestion instead.",
        )
        self.assertTrue(self.user.has_perm("suggestion.add", unit))

        response = self.client.get(self.translation_url)
        self.assertContains(
            response,
            "Direct translation editing is restricted to privileged users.",
        )
        self.assertContains(response, "Translation suggestions can be made.")
        self.assertNotContains(response, "Translations can be made directly.")
        self.assertContains(self.client.get(unit.get_absolute_url()), permission.reason)

        self.add_suggestion_1()
        self.assertEqual(unit.suggestion_set.count(), 1)
        self.assertFalse(self.get_unit().translated)

        self.project.add_user(self.user, "Administration")
        self.user.clear_permissions_cache()
        self.assertTrue(self.user.has_perm("unit.edit", unit))

    def test_restrict_direct_editing_without_suggestions(self) -> None:
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            enable_suggestions=False,
            restrict_direct_editing=True,
        )
        unit = self.get_unit()

        permission = self.user.has_perm("unit.edit", unit)
        self.assertIsInstance(permission, Denied)
        self.assertEqual(
            permission.reason,
            "Only privileged users can edit strings directly in this language because "
            "of its translation workflow. Ask a project administrator for access.",
        )
        suggestion_permission = self.user.has_perm("suggestion.add", unit)
        self.assertIsInstance(suggestion_permission, Denied)
        self.assertEqual(
            suggestion_permission.reason,
            "Suggestions are turned off for this language. Ask a project administrator "
            "to enable them.",
        )

        response = self.client.get(self.translation_url)
        self.assertContains(
            response,
            "Direct translation editing is restricted to privileged users.",
        )
        self.assertContains(response, "Translation suggestions are turned off.")
        self.assertNotContains(response, "Translations can be made directly.")
        self.assertContains(self.client.get(unit.get_absolute_url()), permission.reason)

        response = self.edit_unit(
            "Hello, world!\n", "Nazdar svete!\n", suggest="yes", follow=True
        )
        self.assertContains(response, suggestion_permission.reason)
        self.assertEqual(unit.suggestion_set.count(), 0)

    def test_suggestion_readonly_denials(self) -> None:
        unit = self.get_unit()
        original_state = unit.state
        unit.state = STATE_READONLY
        unit.save(update_fields=["state"])

        permission = self.user.has_perm("suggestion.add", unit)
        self.assertIsInstance(permission, Denied)
        self.assertEqual(permission.reason, "The string is read-only.")

        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, 'title="The string is read-only."')

        unit.state = original_state
        unit.save(update_fields=["state"])
        translation = unit.translation
        translation.check_flags = "read-only"
        translation.save(update_fields=["check_flags"])
        unit = self.get_unit()

        permission = self.user.has_perm("suggestion.add", unit)
        self.assertIsInstance(permission, Denied)
        self.assertEqual(permission.reason, "The translation is read-only.")

    def test_restrict_direct_editing_allows_voting(self) -> None:
        WorkflowSetting.objects.create(
            project=self.project,
            language=self.translation.language,
            enable_suggestions=True,
            restrict_direct_editing=True,
            suggestion_voting=True,
            suggestion_autoaccept=0,
        )

        self.assert_vote()

    def test_vote(self) -> None:
        self.component.suggestion_voting = True
        self.component.suggestion_autoaccept = 0
        self.component.save()

        self.assert_vote()

    def test_vote_without_autoaccept_keeps_direct_translation(self) -> None:
        self.component.suggestion_voting = True
        self.component.suggestion_autoaccept = 0
        self.component.save()

        self.edit_unit("Hello, world!\n", "Nazdar svete!\n")

        unit = self.get_unit()
        self.assertEqual(unit.target, "Nazdar svete!\n")
        self.assert_backend(1)

    def test_vote_autoaccept_direct_translation_denied(self) -> None:
        self.component.suggestion_voting = True
        self.component.suggestion_autoaccept = 1
        self.component.save()

        response = self.edit_unit("Hello, world!\n", "Nazdar svete!\n", follow=True)

        self.assertContains(
            response,
            "This translation is configured for suggestion voting. Add a suggestion instead of saving a direct translation.",
        )
        self.assertFalse(self.get_unit().translated)
        self.assert_backend(0)

    def test_vote_when_voting_disabled(self) -> None:
        self.add_suggestion_1()
        suggestion_id = self.get_unit().suggestions[0].pk

        response = self.edit_unit(
            "Hello, world!\n", "", upvote=suggestion_id, follow=True
        )

        self.assertContains(response, "Suggestion voting is disabled.")
        suggestion = Suggestion.objects.get(pk=suggestion_id)
        self.assertEqual(suggestion.get_num_votes(), 0)

    def assert_vote(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        self.add_suggestion_1()

        suggestion_id = self.get_unit().suggestions[0].pk

        with self.captureOnCommitCallbacks(execute=True):
            response = self.edit_unit("Hello, world!\n", "", upvote=suggestion_id)
        self.assert_redirects_offset(response, translate_url, 2)

        suggestion = Suggestion.objects.get(pk=suggestion_id)
        self.assertEqual(suggestion.get_num_votes(), 1)

        response = self.edit_unit("Hello, world!\n", "", downvote=suggestion_id)
        self.assert_redirects_offset(response, translate_url, 1)

        suggestion = Suggestion.objects.get(pk=suggestion_id)
        self.assertEqual(suggestion.get_num_votes(), -1)

    def test_vote_autoaccept(self) -> None:
        self.add_suggestion_1()

        translate_url = reverse("translate", kwargs=self.kw_translation)
        self.component.suggestion_voting = True
        self.component.suggestion_autoaccept = 1
        self.component.save()

        suggestion_id = self.get_unit().suggestions[0].pk

        with self.captureOnCommitCallbacks(execute=True):
            response = self.edit_unit("Hello, world!\n", "", upvote=suggestion_id)
        self.assert_redirects_offset(response, translate_url, 2)

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of suggestions
        self.assertEqual(translation.stats.suggestions, 0)

        # Unit should be translated
        self.assertEqual(len(unit.all_checks), 0)
        self.assertTrue(unit.translated)
        self.assertFalse(unit.fuzzy)
        self.assertEqual(unit.target, "Nazdar svete!\n")
        self.assert_backend(1)

    def test_vote_when_same_suggestion(self) -> None:
        translate_url = reverse("translate", kwargs=self.kw_translation)
        self.component.suggestion_voting = True
        self.component.suggestion_autoaccept = 0
        self.component.save()

        # Add the first suggestion as default test-user
        response = self.add_suggestion_1()
        suggestion_id = self.get_unit().suggestions[0].pk
        suggestion = Suggestion.objects.get(pk=suggestion_id)

        # Suggestion get vote from the user that makes suggestion
        self.assertEqual(suggestion.get_num_votes(), 1)

        # Add suggestion as second user
        self.log_as_jane()
        response = self.add_suggestion_1()

        # When adding the same suggestion, we stay on the same page
        self.assert_redirects_offset(response, translate_url, 1)
        suggestion = Suggestion.objects.get(pk=suggestion_id)

        # and the suggestion gets an upvote
        self.assertEqual(suggestion.get_num_votes(), 2)

    def test_rendering_check_isolation(self) -> None:
        """Verify that suggestion checks do not reuse the dirty cache of the unit."""
        # Force SameCheck to ensure the suggestion system actually runs checks.
        self.component.checks = "weblate.checks.same.SameCheck"  # type: ignore[attr-defined]
        self.component.save()

        unit = self.get_unit()

        # Set dirty cache in memory
        unit.check_cache = {"render": "DIRTY_PARENT_CACHE"}

        # Create suggestion
        suggestion = Suggestion.objects.create(
            unit=unit,
            target=unit.source,
            user=self.user,
        )

        # We explicitly assign the dirty unit to the suggestion.
        suggestion.unit = unit

        # Explicitly trigger check calculation
        checks = list(suggestion.get_checks())
        self.assertTrue(checks, "Setup Error: No checks were generated.")

        check_obj = next((check for check in checks if hasattr(check, "unit")), None)
        if check_obj is None:
            msg = "No check with a 'unit' attribute found."
            raise AssertionError(msg)

        fake_unit = check_obj.unit

        # Verification of Isolation
        self.assertTrue(
            hasattr(fake_unit, "check_cache"),
            "Test Failure: Fake unit does not expose 'check_cache' attribute.",
        )

        # We do not check for empty cache ({}) because running checks fills it.
        # We check that the parent's dirt is gone.
        self.assertIsNot(
            fake_unit, unit, "Fake unit should be a different instance/copy"
        )

        self.assertIsNot(
            fake_unit.check_cache,
            unit.check_cache,
            "Isolation Failure: check_cache dictionary is shared by reference.",
        )

        self.assertNotEqual(fake_unit.check_cache.get("render"), "DIRTY_PARENT_CACHE")

        # Ensure the process didn't accidentally wipe the parent's cache
        self.assertEqual(
            unit.check_cache.get("render"),
            "DIRTY_PARENT_CACHE",
            "Integrity Failure: Parent unit cache was wiped during check execution.",
        )


class SuggestionModelTest(TestCase):
    def test_target_list(self) -> None:
        """Test that target_list property correctly splits plurals."""
        sep = "\x1e\x1e"

        suggestion = Suggestion(target="Hello world")
        self.assertEqual(suggestion.target_list, ["Hello world"])

        target_string = f"One apple{sep}Two apples{sep}Five apples"
        suggestion_plural = Suggestion(target=target_string)

        self.assertEqual(
            suggestion_plural.target_list, ["One apple", "Two apples", "Five apples"]
        )

        suggestion_empty = Suggestion(target="")
        self.assertEqual(suggestion_empty.target_list, [""])
