# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from copy import copy
from enum import StrEnum
from time import thread_time
from typing import TYPE_CHECKING, NamedTuple

from django.conf import settings
from django.contrib.postgres import indexes as postgres_indexes
from django.db import models, transaction
from django.db.models import Sum, Value
from django.db.models.functions import Coalesce
from django.utils.translation import gettext

from weblate.checks.base import alternative_check_deadline
from weblate.checks.models import CHECKS, Check
from weblate.trans.actions import ActionEvents
from weblate.trans.autofixes import fix_target
from weblate.trans.exceptions import (
    SuggestionSimilarToTranslationError,
    SuggestionTooLongError,
)
from weblate.trans.mixins import UserDisplayMixin
from weblate.trans.models.backup import BackupAuthorshipMixin, backup_author_context
from weblate.trans.util import join_plural, split_plural
from weblate.trans.validators import (
    TranslationTextTooLongError,
    get_translation_text_max_length,
)
from weblate.utils import messages
from weblate.utils.antispam import report_spam
from weblate.utils.request import get_ip_address, get_user_agent_raw
from weblate.utils.state import STATE_APPROVED, STATE_TRANSLATED, StringState

if TYPE_CHECKING:
    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.trans.models.unit import Unit


class SuggestionAddResult(StrEnum):
    CREATED = "created"
    DUPLICATE = "duplicate"
    VOTED = "voted"
    SIMILAR = "similar"
    TOO_LONG = "too_long"


class SuggestionCheckResults(NamedTuple):
    checks: list[Check]
    incomplete: bool


class SuggestionDisplayCheck(NamedTuple):
    name: str
    description: str


class SuggestionDisplayResults(NamedTuple):
    checks: list[SuggestionDisplayCheck]
    incomplete: bool


class SuggestionManager(models.Manager["Suggestion"]):
    def add(
        self,
        unit: Unit,
        target: list[str],
        request: AuthenticatedHttpRequest | None,
        vote: bool = False,
        user: User | None = None,
        raise_exception: bool = True,
        *,
        actor: User | None = None,
    ) -> tuple[Suggestion | None, SuggestionAddResult]:
        """Create new suggestion for this unit."""
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import get_anonymous

        max_length = get_translation_text_max_length(unit)
        if any(len(text) > max_length for text in target):
            if raise_exception:
                raise SuggestionTooLongError
            return None, SuggestionAddResult.TOO_LONG

        target_merged = join_plural(target)
        if len(target_merged) > max_length:
            if raise_exception:
                raise SuggestionTooLongError
            return None, SuggestionAddResult.TOO_LONG

        # Apply fixups
        fixups: list[str] = []
        if not unit.translation.is_template:
            target, fixups = fix_target(target, unit)

        target_merged = join_plural(target)
        if len(target_merged) > max_length:
            if raise_exception:
                raise SuggestionTooLongError
            return None, SuggestionAddResult.TOO_LONG

        if user is None:
            user = request.user if request else get_anonymous()

        if unit.translated and unit.target == target_merged:
            if raise_exception:
                raise SuggestionSimilarToTranslationError
            return None, SuggestionAddResult.SIMILAR

        same_suggestion = self.filter(target=target_merged, unit=unit).first()
        if same_suggestion is not None:
            if same_suggestion.user == user or not vote:
                return same_suggestion, SuggestionAddResult.DUPLICATE
            same_suggestion.add_vote(request, Vote.POSITIVE)
            return same_suggestion, SuggestionAddResult.VOTED

        # Create the suggestion
        suggestion = self.create(
            target=target_merged,
            unit=unit,
            user=user,
            userdetails={
                "address": get_ip_address(request),
                "agent": get_user_agent_raw(request),
            },
        )
        suggestion.fixups = fixups

        # Record in change
        change = unit.generate_change(
            actor or user, user, ActionEvents.SUGGESTION, check_new=False, save=False
        )
        change.suggestion = suggestion
        change.target = target_merged
        change.save()

        # Add unit vote
        if vote:
            suggestion.add_vote(request, Vote.POSITIVE)

        # Update suggestion stats
        user.profile.watch_on_contribution(unit.translation.component.project)
        user.profile.increase_count("suggested")

        unit.invalidate_related_cache()

        return suggestion, SuggestionAddResult.CREATED


class SuggestionQuerySet(models.QuerySet["Suggestion", "Suggestion"]):
    def order(self):
        return self.order_by("-timestamp")

    def filter_access(self, user: User):
        result = self
        if user.needs_project_filter:
            result = result.filter(
                user.get_project_access_query("unit__translation__component__project")
            )
        if user.needs_component_restrictions_filter:
            result = result.filter(
                user.get_component_access_query("unit__translation__component")
            )
        return result

    def load_votes(self):
        return self.annotate(
            num_votes=Coalesce(
                Sum("vote__value"), Value(0), output_field=models.IntegerField()
            )
        )


class Suggestion(BackupAuthorshipMixin, UserDisplayMixin):
    unit = models.ForeignKey("trans.Unit", on_delete=models.deletion.CASCADE)
    target = models.TextField()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.deletion.CASCADE,
    )
    userdetails = models.JSONField(default=dict)
    timestamp = models.DateTimeField(auto_now_add=True)

    votes = models.ManyToManyField(
        settings.AUTH_USER_MODEL, through="Vote", related_name="user_votes"
    )  # type: ignore[var-annotated]

    objects = SuggestionManager.from_queryset(SuggestionQuerySet)()

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        verbose_name = "string suggestion"
        verbose_name_plural = "string suggestions"
        # ruff: ignore[mutable-class-default]
        indexes = [
            postgres_indexes.GinIndex(
                postgres_indexes.OpClass(models.F("target"), name="gin_trgm_ops"),
                models.F("unit"),
                name="suggestion_target_fulltext",
            ),
        ]

    def __str__(self) -> str:
        return f"suggestion for {self.unit} by {self.user.username if self.user else 'unknown'}"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fixups: list[str] = []

    @transaction.atomic
    def accept(
        self,
        request: AuthenticatedHttpRequest,
        permission: str = "suggestion.accept",
        state: StringState = STATE_TRANSLATED,
    ) -> None:
        from weblate.trans.models.source import source_operation  # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.unit import Unit  # ruff: ignore[import-outside-top-level]

        with source_operation(self.unit.translation.component):
            self.unit = Unit.objects.select_for_update().get(pk=self.unit_id)
            # Keep the vote and suggestion pending when automatic acceptance
            # encounters a string that became read-only.
            if permission == "suggestion.vote" and self.unit.readonly:
                return
            if not request.user.has_perm(permission, self.unit):
                messages.error(request, gettext("Could not accept suggestion!"))
                return

            # Skip if there is no change
            if self.unit.target != self.target or self.unit.state < STATE_TRANSLATED:
                if self.user and not self.user.is_anonymous:
                    author = self.user
                else:
                    author = request.user
                with backup_author_context(
                    self.backup_author_claim_id
                    if self.user is None or self.user.is_anonymous
                    else None,
                    self.unit.translation.component.project_id,
                ) as claimed_author:
                    self.unit.translate(
                        request.user,
                        split_plural(self.target),
                        state,
                        author=claimed_author or author,
                        change_action=ActionEvents.ACCEPT,
                        change_details={"explicit_approval": True}
                        if state == STATE_APPROVED
                        else None,
                    )

            # Delete the suggestion
            self.delete()

    def delete_log(
        self,
        user: User,
        change=ActionEvents.SUGGESTION_DELETE,
        is_spam: bool = False,
        rejection_reason: str = "",
        old: str = "",
    ) -> None:
        """Delete with logging change."""
        if is_spam and self.userdetails:
            report_spam(
                self.userdetails["address"], self.userdetails["agent"], self.target
            )
        self.unit.change_set.create(
            action=change,
            user=user,
            target=self.target,
            author=user,
            details={"rejection_reason": rejection_reason},
            old=old,
        )
        self.delete()

    def delete(self, using=None, keep_parents=False):
        result = super().delete(using=using, keep_parents=keep_parents)
        self.unit.invalidate_related_cache()
        return result

    def get_num_votes(self, *, override: bool = False):
        """Return number of votes."""
        if not override and hasattr(
            self, "num_votes"
        ):  # annotation added via `load_votes``
            return self.num_votes
        return self.vote_set.aggregate(Sum("value"))["value__sum"] or 0

    def add_vote(self, request: AuthenticatedHttpRequest | None, value: int) -> None:
        """Add (or updates) vote for a suggestion."""
        if request is None or not request.user.is_authenticated:
            return

        vote, created = Vote.objects.get_or_create(
            suggestion=self, user=request.user, defaults={"value": value}
        )
        if not created or vote.value != value:
            vote.value = value
            vote.save()

        # Automatic accepting
        required_votes = self.unit.translation.suggestion_autoaccept
        if required_votes and self.get_num_votes(override=True) >= required_votes:
            try:
                self.accept(request, "suggestion.vote")
            except TranslationTextTooLongError as error:
                # The suggestion stays available for manual review
                messages.warning(
                    request,
                    gettext("The suggestion could not be accepted automatically: %s")
                    % error.messages[0],
                )

    def get_checks(self) -> list[Check]:
        """Run all checks when deciding whether a suggestion can be accepted."""
        return self._collect_checks(None).checks

    def get_display_checks(self, deadline: float) -> SuggestionDisplayResults:
        """Bound the work of optional check badges in a rendered page."""
        collected = self._collect_checks(deadline)
        badges: list[SuggestionDisplayCheck] = []
        incomplete = collected.incomplete
        for check in collected.checks:
            if thread_time() >= deadline:
                incomplete = True
                break
            # Detailed diagnostics can rerun every alternative. Badges are
            # optional, so use the check's static description instead.
            check_obj = check.check_obj
            description = (
                str(check_obj.description) if check_obj is not None else str(check.name)
            )
            badges.append(SuggestionDisplayCheck(str(check.get_name()), description))
        return SuggestionDisplayResults(badges, incomplete)

    def _collect_checks(self, deadline: float | None) -> SuggestionCheckResults:
        # Build fake unit to run checks
        fake_unit = copy(self.unit)
        fake_unit.target = self.target
        fake_unit.state = STATE_TRANSLATED
        fake_unit.check_cache = {}
        source = fake_unit.get_effective_source_plurals()
        target = fake_unit.get_target_plurals()

        result: list[Check] = []
        with alternative_check_deadline(deadline) as budget:
            for check, check_obj in CHECKS.target.items():
                if deadline is not None and thread_time() >= deadline:
                    return SuggestionCheckResults(result, True)
                if check_obj.skip_suggestions:
                    continue
                if check_obj.check_target(source, target, fake_unit):
                    result.append(Check(unit=fake_unit, dismissed=False, name=check))
                if deadline is not None and thread_time() >= deadline:
                    return SuggestionCheckResults(result, True)
                if budget is not None and budget.incomplete:
                    return SuggestionCheckResults(result, True)
        return SuggestionCheckResults(result, False)

    @property
    def target_list(self) -> list[str]:
        """
        Target split into a list of plurals.

        Used for populating the translation widgets in the frontend.
        """
        return split_plural(self.target)

    def get_target_plurals(self) -> list[str]:
        return self.target_list


class Vote(models.Model):
    """Suggestion voting."""

    suggestion = models.ForeignKey(
        Suggestion, on_delete=models.deletion.CASCADE, db_index=False
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.deletion.CASCADE
    )
    value = models.SmallIntegerField(default=0)

    POSITIVE = 1
    NEGATIVE = -1

    class Meta:
        required_db_vendor = "postgresql"
        # ruff: ignore[mutable-class-default]
        unique_together = [("suggestion", "user")]
        app_label = "trans"
        verbose_name = "suggestion vote"
        verbose_name_plural = "suggestion votes"

    def __str__(self) -> str:
        return f"{self.value:+d} for {self.suggestion} by {self.user.username}"
