# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for comment views."""

from __future__ import annotations

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from weblate.accounts.utils import remove_user
from weblate.auth.data import SELECTION_ALL
from weblate.auth.models import Group, User, UserBlock
from weblate.trans.actions import ActionEvents
from weblate.trans.models import Change, Comment, Project, Unit
from weblate.trans.models.comment import schedule_comment_stats_update
from weblate.trans.tests.test_views import FixtureTestCase
from weblate.utils.markdown import MAX_MENTION_USERS, render_markdown, resolve_mentions


class CommentViewTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.translation = self.component.translation_set.get(language_code="cs")

    def test_comment_form_preview(self) -> None:
        unit = self.get_unit()
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(
            response, f'data-preview-url="{reverse("js-markdown-preview")}"'
        )
        self.assertContains(response, 'id="id_comment-preview"')

    def test_add_target_comment(self) -> None:
        unit = self.get_unit()

        # Add comment
        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.id}),
            {"comment": "New target testing comment", "scope": "translation"},
        )
        self.assertRedirects(response, unit.get_absolute_url())

        # Check it is shown on page
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, "New target testing comment")

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of comments
        self.assertTrue(unit.has_comment)
        self.assertEqual(translation.stats.comments, 1)

    def test_persistent_mentions(self) -> None:
        unit = self.get_unit()
        target = User.objects.create_user("original", "original@example.org")
        text = "@Original @original @later"
        self.client.post(
            reverse("comment", kwargs={"pk": unit.pk}),
            {"comment": text, "scope": "translation"},
        )
        comment = Comment.objects.get(unit=unit, comment=text)
        self.assertEqual(comment.mentions, {"original": target.pk})
        change = Change.objects.get(comment=comment, action=ActionEvents.COMMENT)
        target.username = "renamed"
        target.save()
        replacement = User.objects.create_user("original")
        later = User.objects.create_user("later")
        comment.resolve(self.user)
        comment.refresh_from_db()
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, f'href="{target.get_absolute_url()}"')
        self.assertContains(response, "@Original</a>")
        self.assertNotContains(response, f'href="{replacement.get_absolute_url()}"')
        self.assertNotContains(response, f'href="{later.get_absolute_url()}"')
        remove_user(target, None)
        target.refresh_from_db()
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, f'href="{target.get_absolute_url()}"')
        self.assertContains(response, 'title="Deleted User">@Original</a>')
        comment.delete(user=self.user)
        change.refresh_from_db()
        deletion = Change.objects.get(
            unit=unit, action=ActionEvents.COMMENT_DELETE, details__comment=text
        )
        for event in (change, deletion):
            rendered = str(event.get_details_display(viewer=self.user))
            self.assertIn(target.get_absolute_url(), rendered)
            self.assertIn("@Original</a>", rendered)
            self.assertNotIn(replacement.get_absolute_url(), rendered)
        target.delete()
        self.assertNotIn("href=", str(change.get_details_display(viewer=self.user)))

    def test_batch_mentions(self) -> None:
        target = User.objects.create_user("İ")
        other = User.objects.create_user("another-mention")
        text = " ".join(f"@candidate{i}" for i in range(MAX_MENTION_USERS))
        first = Comment(comment=f"{text} @another-mention")
        second = Comment(comment="@İ @another-mention @Another-Mention")
        resolve_mentions([first, second])
        self.assertEqual(first.mentions, {})
        self.assertEqual(
            second.mentions, {"İ".lower(): target.pk, "another-mention": other.pk}
        )

    def test_mention_edit(self) -> None:
        comment = Comment.objects.create(unit=self.get_unit(), comment="@future")
        target = User.objects.create_user("future")
        comment.save()
        comment.refresh_from_db()
        self.assertEqual(comment.mentions, {})
        self.assertNotIn(
            "href=", render_markdown(comment.comment, mentions=comment.mentions)
        )
        comment.comment = "Hello @Future"
        comment.save(update_fields=["comment"])
        comment.refresh_from_db()
        self.assertEqual(comment.mentions, {"future": target.pk})

    def test_add_long_comment(self) -> None:
        unit = self.get_unit()

        # Add comment which is 1000 characters long, but is using \r\n as newlines
        # which makes it too long. This happens in the browser as it counts newline
        # as a single character, but posts it as \r\n.
        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.id}),
            {"comment": "123456789\r\n" * 100, "scope": "translation"},
        )
        self.assertRedirects(response, unit.get_absolute_url())

        # Check it is shown on page
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, "123456789")

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of comments
        self.assertTrue(unit.has_comment)
        self.assertEqual(translation.stats.comments, 1)

    def test_add_source_comment(self) -> None:
        unit = self.get_unit()

        # Add comment
        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.id}),
            {"comment": "New source testing comment", "scope": "global"},
        )
        self.assertRedirects(response, unit.get_absolute_url())

        # Check it is shown on page
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, "New source testing comment")

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of comments
        self.assertFalse(unit.has_comment)
        self.assertEqual(translation.stats.comments, 0)

    def test_add_source_report(self) -> None:
        unit = self.get_unit()

        # Add comment
        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.id}),
            {"comment": "New issue testing comment", "scope": "report"},
        )
        self.assertRedirects(response, unit.get_absolute_url())

        # Check it is shown on page
        response = self.client.get(unit.get_absolute_url())
        self.assertNotContains(response, "New source testing comment")

        # Enable reviews
        self.project.source_review = True
        self.project.save(update_fields=["source_review"])

        # Add comment
        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.id}),
            {"comment": "New issue testing comment", "scope": "report"},
        )
        self.assertRedirects(response, unit.get_absolute_url())

        # Check it is shown on page
        response = self.client.get(unit.get_absolute_url())
        self.assertContains(response, "New issue testing comment")
        self.assertContains(response, "Reported source issue")
        source = unit.source_unit
        self.assertFalse(source.labels.filter(name="Source needs review").exists())
        self.assertTrue(source.comment_set.get().is_source_issue)
        self.assertTrue(source.check_set.filter(name="source_issue").exists())

        # Reload from database
        unit = self.get_unit()
        translation = self.component.translation_set.get(language_code="cs")
        # Check number of comments
        self.assertFalse(unit.has_comment)
        self.assertEqual(translation.stats.comments, 0)

    def test_source_issue_lifecycle(self) -> None:
        unit = self.get_unit()
        source = unit.source_unit
        original_state = source.state
        request = self.get_request()
        first = Comment.objects.add(request, unit, "First", "report")
        check = source.check_set.get(name="source_issue")
        check.set_dismiss(recurse=False)
        second = Comment.objects.add(request, unit, "Second", "report")
        Comment.objects.add(request, unit, "Discussion", "global")
        check.refresh_from_db()
        self.assertFalse(check.dismissed)
        source.refresh_from_db()
        source.run_checks()
        self.assertEqual(source.state, original_state)
        self.assertTrue(
            source.translation.unit_set.search("check:source_issue")
            .filter(pk=source.pk)
            .exists()
        )
        first.resolve(self.user)
        self.assertTrue(source.check_set.filter(pk=check.pk).exists())
        second.delete(user=self.user)
        self.assertFalse(source.check_set.filter(pk=check.pk).exists())
        third = Comment.objects.add(request, unit, "Third", "report")
        third.resolve(self.user)
        self.assertFalse(source.check_set.filter(name="source_issue").exists())
        fourth = Comment.objects.add(request, unit, "Fourth", "report")
        Comment.objects.filter(pk=fourth.pk).delete()
        self.assertFalse(source.check_set.filter(name="source_issue").exists())

    def test_source_issue_ignore_flags(self) -> None:
        source = self.get_unit().source_unit
        request = self.get_request()

        def recheck(flags: str) -> Unit:
            Unit.objects.filter(pk=source.pk).update(extra_flags=flags)
            current = Unit.objects.prefetch_all_checks().get(pk=source.pk)
            current.run_checks()
            return current

        for flag in ("ignore-source-issue", "ignore-all-checks"):
            with self.subTest(flag=flag):
                first = Comment.objects.add(request, source, "First", "report")
                checks = source.check_set.filter(name="source_issue")
                check = checks.get()
                check.set_dismiss(recurse=False)
                recheck("")
                check.refresh_from_db()
                self.assertTrue(check.dismissed)
                recheck(flag)
                self.assertFalse(checks.exists())
                restored = recheck("")
                self.assertTrue(restored.has_check("source_issue"))
                first.resolve(self.user)

                ignored = recheck(flag)
                second = Comment.objects.add(request, ignored, "Second", "report")
                self.assertFalse(checks.exists())
                self.assertTrue(recheck("").has_check("source_issue"))
                recheck(flag)
                second.resolve(self.user)
                self.assertFalse(recheck("").has_check("source_issue"))

    def test_delete_comment(self, **kwargs) -> None:
        unit = self.get_unit()
        self.make_manager()

        # Add comment
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("comment", kwargs={"pk": unit.id}),
                {"comment": "New target testing comment", "scope": "translation"},
            )
        self.assertRedirects(response, unit.get_absolute_url())
        translation = unit.translation.__class__.objects.get(pk=unit.translation_id)
        self.assertEqual(translation.stats.comments, 1)

        comment = Comment.objects.all()[0]
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("delete-comment", kwargs={"pk": comment.pk}), kwargs
            )
        self.assertRedirects(response, unit.get_absolute_url())
        translation = unit.translation.__class__.objects.get(pk=unit.translation_id)
        self.assertEqual(translation.stats.comments, 0)

    def test_spam_comment(self) -> None:
        self.test_delete_comment(spam=1)

    def test_queryset_delete_comment_updates_stats(self) -> None:
        unit = self.get_unit()
        with self.captureOnCommitCallbacks(execute=True):
            comment = Comment.objects.create(
                unit=unit, comment="Delete in queryset", user=self.anotheruser
            )
        translation = unit.translation.__class__.objects.get(pk=unit.translation_id)
        self.assertEqual(translation.stats.comments, 1)

        with self.captureOnCommitCallbacks(execute=True):
            Comment.objects.filter(pk=comment.pk).delete()

        translation = unit.translation.__class__.objects.get(pk=unit.translation_id)
        self.assertEqual(translation.stats.comments, 0)

    def test_comment_stats_update_is_coalesced(self) -> None:
        with patch(
            "weblate.utils.tasks.update_translation_stats.delay_on_commit"
        ) as update:
            schedule_comment_stats_update(range(201))

        update.assert_called_once_with(list(range(201)))

    def test_user_comment_cascade_updates_stats_once(self) -> None:
        unit = self.get_unit()
        comment_user = User.objects.create_user(
            "comment-owner", "comment-owner@example.com"
        )
        comment_user_id = comment_user.pk
        Comment.objects.bulk_create(
            [
                Comment(unit=unit, comment=f"User comment {index}", user=comment_user)
                for index in range(5)
            ]
        )

        with patch(
            "weblate.utils.tasks.update_translation_stats.delay_on_commit"
        ) as update:
            comment_user.delete()

        update.assert_called_once_with([unit.translation_id])
        self.assertFalse(Comment.objects.filter(user_id=comment_user_id).exists())

    def test_unit_comment_cascade_does_not_queue_comment_stats(self) -> None:
        unit = self.get_unit()
        Comment.objects.bulk_create(
            [Comment(unit=unit, comment=f"Unit comment {index}") for index in range(5)]
        )

        with patch(
            "weblate.utils.tasks.update_translation_stats.delay_on_commit"
        ) as update:
            unit.delete()

        update.assert_not_called()

    def test_resolve_comment(self) -> None:
        unit = self.get_unit()
        self.make_manager()

        # Add comment
        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.id}),
            {"comment": "New target testing comment", "scope": "translation"},
        )

        comment = Comment.objects.all()[0]
        response = self.client.post(
            reverse("resolve-comment", kwargs={"pk": comment.pk})
        )
        self.assertRedirects(response, unit.get_absolute_url())

        comment.refresh_from_db()
        self.assertTrue(comment.resolved)
        self.assertFalse(comment.unit.has_comment)

    def test_comment_views_hide_private_unit_and_comment(self) -> None:
        self.project.access_control = Project.ACCESS_PRIVATE
        self.project.save(update_fields=["access_control"])
        self.user.clear_permissions_cache()

        unit = self.get_unit()
        comment = Comment.objects.create(
            user=self.anotheruser, unit=unit, comment="Hidden comment"
        )

        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.pk}),
            {"comment": "Probe comment", "scope": "translation"},
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("delete-comment", kwargs={"pk": comment.pk})
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("resolve-comment", kwargs={"pk": comment.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_comment_views_hide_blocked_project_for_all_projects_user(self) -> None:
        group = Group.objects.create(
            name="All projects comments", project_selection=SELECTION_ALL
        )
        self.user.groups.add(group)
        UserBlock.objects.create(user=self.user, project=self.project)
        self.user.clear_permissions_cache()

        unit = self.get_unit()
        comment = Comment.objects.create(
            user=self.anotheruser, unit=unit, comment="Blocked comment"
        )

        response = self.client.post(
            reverse("comment", kwargs={"pk": unit.pk}),
            {"comment": "Probe comment", "scope": "translation"},
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("delete-comment", kwargs={"pk": comment.pk})
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse("resolve-comment", kwargs={"pk": comment.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_translate_comment_queries_do_not_scale_with_comment_count(self) -> None:
        unit = self.get_unit()
        self.make_manager()

        def render_queries() -> int:
            for _unused in range(2):
                session = self.client.session
                session.clear()
                session.save()
                response = self.client.get(
                    unit.translation.get_translate_url(),
                    {"checksum": unit.checksum},
                )
                self.assertEqual(response.status_code, 200)

            session = self.client.session
            session.clear()
            session.save()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(
                    unit.translation.get_translate_url(),
                    {"checksum": unit.checksum},
                )
            self.assertEqual(response.status_code, 200)
            return len(queries)

        Comment.objects.filter(unit__in=(unit, unit.source_unit)).delete()
        Comment.objects.create(
            unit=unit,
            comment=f"Comment 0 @{self.user.username}",
            user=self.anotheruser,
        )
        baseline_queries = render_queries()

        Comment.objects.filter(unit__in=(unit, unit.source_unit)).delete()
        for index in range(5):
            Comment.objects.create(
                unit=unit,
                comment=f"Comment {index} @{self.user.username}",
                user=self.anotheruser,
            )

        self.assertEqual(render_queries(), baseline_queries)
