# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.postgres import indexes as postgres_indexes
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext_lazy

from weblate.checks.models import CHECKS
from weblate.trans.actions import ActionEvents
from weblate.trans.mixins import UserDisplayMixin
from weblate.trans.models.backup import BackupAuthorshipMixin
from weblate.trans.models.pending import PendingUnitChange
from weblate.trans.models.source import source_operation
from weblate.utils.antispam import report_spam
from weblate.utils.request import get_ip_address, get_user_agent_raw
from weblate.utils.state import (
    STATE_NEEDS_CHECKING,
    STATE_NEEDS_REWRITING,
    STATE_TRANSLATED,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from django.db.models.base import ModelBase

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.trans.models.unit import Unit


def schedule_comment_stats_update(translation_ids: Iterable[int]) -> None:
    """Queue one stats update for translations affected by a comment deletion."""
    # ruff: ignore[import-outside-top-level]
    from weblate.utils.tasks import update_translation_stats

    pks = list(translation_ids)
    if pks:
        update_translation_stats.delay_on_commit(pks)


class CommentManager(models.Manager["Comment"]):
    @transaction.atomic
    def add(
        self,
        request: AuthenticatedHttpRequest,
        unit: Unit,
        text: str,
        scope: str,
        *,
        user: User | None = None,
        timestamp: datetime | None = None,
    ) -> Comment:
        """Add comment to this unit."""
        if scope == "report":
            with source_operation(unit.translation.component):
                # The workflow may have changed since the caller checked permission.
                authorized = unit.effective_source_unit
                current = (
                    type(unit)
                    .objects.select_related("translation_parent", "source_unit")
                    .only("details", "translation_parent__id", "source_unit__id")
                    .get(pk=unit.pk)
                )
                target = current.effective_source_unit
                if authorized is None or authorized != target:
                    raise PermissionDenied
                locked = type(unit).objects.select_for_update().get(pk=authorized.pk)
                authorized.clear_checks_cache()
                authorized.invalidate_checks_cache()
                return self._add(request, locked, text, scope, user, timestamp)
        unit_scope = unit.source_unit if scope == "global" else unit
        return self._add(request, unit_scope, text, scope, user, timestamp)

    def _add(
        self,
        request: AuthenticatedHttpRequest,
        unit_scope: Unit,
        text: str,
        scope: str,
        user: User | None,
        timestamp: datetime | None,
    ) -> Comment:
        if user is None:
            user = request.user
        actor = getattr(request, "user", user)
        kwargs = {
            "user": user,
            "unit": unit_scope,
            "comment": text,
            "classification": Comment.Classification.SOURCE_ISSUE
            if scope == "report"
            else Comment.Classification.GENERAL,
            "userdetails": {
                "address": get_ip_address(request),
                "agent": get_user_agent_raw(request),
            },
        }
        if timestamp is not None:
            kwargs["timestamp"] = timestamp

        new_comment = self.create(**kwargs)
        user.profile.increase_count("commented")
        unit_scope.change_set.create(
            comment=new_comment,
            action=ActionEvents.COMMENT,
            user=actor,
            author=user,
            details={"comment": text},
            mentions=new_comment.mentions,
        )

        component = unit_scope.translation.component
        user.profile.watch_on_contribution(component.project)

        if scope == "report":
            check = CHECKS.get("source_issue")
            if check is not None and not check.should_skip(unit_scope):
                unit_scope.check_set.update_or_create(
                    name=check.check_id, defaults={"dismissed": False}
                )
                unit_scope.clear_checks_cache()
                unit_scope.invalidate_checks_cache()
                if check.check_id in component.effective_enforced_checks:
                    self.enforce_source_issue(unit_scope, actor)

        return new_comment

    @staticmethod
    def enforce_source_issue(unit_scope: Unit, user: User) -> None:
        if (
            not unit_scope.is_source
            and unit_scope.readonly
            and unit_scope.details.get("translation_parent", {}).get("blocked")
            and unit_scope.original_state >= STATE_TRANSLATED
        ):
            unit_scope.original_state = STATE_NEEDS_REWRITING
            unit_scope.save(update_fields=["original_state"], same_content=True)
            PendingUnitChange.store_unit_change(unit_scope, author=user, user=user)
            unit_scope.generate_change(
                user, user, ActionEvents.MARKED_EDIT, check_new=False
            )
            unit_scope.translation.invalidate_cache()
        elif unit_scope.translated and not unit_scope.readonly:
            unit_scope.translate(
                user,
                unit_scope.get_target_plurals(),
                STATE_NEEDS_CHECKING if unit_scope.is_source else STATE_NEEDS_REWRITING,
                change_action=ActionEvents.MARKED_EDIT,
                propagate=False,
            )


class CommentQuerySet(models.QuerySet["Comment", "Comment"]):
    def open_source_issues(self) -> CommentQuerySet:
        return self.filter(
            classification=Comment.Classification.SOURCE_ISSUE, resolved=False
        )

    def prefetch(self):
        return self.select_related("user", "unit__translation__component__project")

    def order(self):
        return self.order_by("timestamp")

    def delete(self):
        translation_ids = list(
            self.values_list("unit__translation_id", flat=True).distinct()
        )
        result = super().delete()
        schedule_comment_stats_update(translation_ids)
        return result


class Comment(BackupAuthorshipMixin, UserDisplayMixin):
    class Classification(models.TextChoices):
        GENERAL = "general", gettext_lazy("General comment")
        SOURCE_ISSUE = "source_issue", gettext_lazy("Source issue")

    unit = models.ForeignKey("trans.Unit", on_delete=models.deletion.CASCADE)
    comment = models.TextField()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.deletion.CASCADE,
    )
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)
    classification = models.CharField(
        max_length=32, choices=Classification, default=Classification.GENERAL
    )
    resolved = models.BooleanField(default=False, db_index=True)
    userdetails = models.JSONField(default=dict)
    mentions = models.JSONField(default=dict, editable=False)
    mention_users: dict[int, User] | None = None

    objects = CommentManager.from_queryset(CommentQuerySet)()

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        verbose_name = "string comment"
        verbose_name_plural = "string comments"
        # ruff: ignore[mutable-class-default]
        indexes = [
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("comment"), name="gin_trgm_ops"),
                models.F("unit"),
                name="comment_comment_fulltext",
            ),
        ]

    def save(
        self,
        *,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        from weblate.utils.markdown import resolve_mentions  # ruff: ignore[import-outside-top-level]

        if update_fields is not None:
            update_fields = frozenset(update_fields)
        # A full save of an unchanged comment must not rebind a reused name.
        if (
            (update_fields is None or "comment" in update_fields)
            and "comment" not in self.get_deferred_fields()
            and (
                self._state.adding
                or not type(self)
                .objects.using(using or self._state.db)
                .filter(pk=self.pk, comment=self.comment)
                .exists()
            )
        ):
            resolve_mentions([self])
            if update_fields is not None:
                update_fields |= {"mentions"}
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def __str__(self) -> str:
        return f"comment for {self.unit} by {self.user.username if self.user else 'unknown'}"

    @property
    def is_source_issue(self) -> bool:
        return self.classification == self.Classification.SOURCE_ISSUE

    def report_spam(self) -> None:
        if not self.userdetails:
            return
        report_spam(
            self.userdetails["address"], self.userdetails["agent"], self.comment
        )

    def clear_resolved_issue(self) -> None:
        if not self.is_source_issue:
            return
        unit = self.unit
        type(unit).objects.select_for_update().values_list("pk", flat=True).get(
            pk=unit.pk
        )
        unit.clear_checks_cache()
        unit.invalidate_checks_cache()
        if not unit.has_source_issue:
            unit.check_set.filter(name="source_issue").delete()

    @transaction.atomic
    def resolve(self, user: User) -> None:
        self.unit.change_set.create(
            comment=self,
            action=ActionEvents.COMMENT_RESOLVE,
            user=user,
            author=self.user,
            details={"comment": self.comment},
            mentions=self.mentions,
        )
        self.resolved = True
        self.save(update_fields=["resolved"])
        self.clear_resolved_issue()

    @transaction.atomic
    def delete(
        self,
        using: str | None = None,
        keep_parents: bool = False,
        *,
        user: User | None = None,
    ) -> tuple[int, dict[str, int]]:
        translation_id = self.unit.translation_id
        self.unit.change_set.create(
            action=ActionEvents.COMMENT_DELETE,
            user=user,
            author=self.user,
            details={"comment": self.comment},
            mentions=self.mentions,
        )
        result = super().delete(using=using, keep_parents=keep_parents)
        schedule_comment_stats_update([translation_id])
        return result


@receiver(post_delete, sender=Comment)
def clear_deleted_source_issue(
    sender, instance: Comment, origin, **kwargs: object
) -> None:
    """Handle individual, queryset and user-cascade deletions."""
    if (
        instance.is_source_issue
        and not instance.resolved
        and getattr(origin, "model", type(origin)) in {Comment, get_user_model()}
    ):
        instance.clear_resolved_issue()
