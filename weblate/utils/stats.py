# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import time
from collections import deque
from datetime import datetime, timedelta
from itertools import batched, chain
from types import GeneratorType
from typing import TYPE_CHECKING, TypedDict, cast

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Length
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property

from weblate.checks.models import CHECKS, Check
from weblate.lang.models import Language
from weblate.trans.checklists import TranslationChecklistMixin
from weblate.trans.mixins import BaseURLMixin
from weblate.trans.util import translation_percent
from weblate.utils.lock import LockScope, WeblateLock
from weblate.utils.random import get_random_identifier
from weblate.utils.site import get_site_url
from weblate.utils.state import (
    FUZZY_STATES,
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.tracing import start_span

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from django.db.models import Model

    from weblate.auth.models import User
    from weblate.trans.models import Category, Change, Component, Project, Translation
    from weblate.trans.models.translation import TranslationQuerySet
    from weblate.workspaces.models import Workspace

StatItem = int | float | str | datetime | None
StatDict = dict[str, StatItem]

STATS_PREFETCH_CHUNK_SIZE = 500


class UnitSnapshot(TypedDict):
    state: int
    num_words: int
    num_chars: int
    active_checks_count: int
    dismissed_checks_count: int
    suggestion_count: int
    label_count: int
    comment_count: int


BASICS = {
    "all",
    "fuzzy",
    "todo",
    "readonly",
    "nottranslated",
    "translated",
    "approved",
    "allchecks",
    "translated_checks",
    "dismissed_checks",
    "suggestions",
    "nosuggestions",
    "comments",
    "approved_suggestions",
    "unlabeled",
    "unapproved",
}
BASIC_KEYS = frozenset(
    (
        *(f"{x}_words" for x in BASICS),
        *(f"{x}_chars" for x in BASICS),
        *BASICS,
        "languages",
        "last_changed",
        "last_author",
        "recent_changes",
        "monthly_changes",
        "total_changes",
        "stats_timestamp",
    )
)
SOURCE_KEYS = frozenset(
    (
        *BASIC_KEYS,
        "source_strings",
        "source_words",
        "source_chars",
    )
)

# TODO: Remove after stats cache versioning prevents pre-5.2 values from
# surviving supported staged upgrades.
OUTDATED_STATS_KEYS = {
    "unapproved",
    "unapproved_chars",
    "unapproved_words",
    "recent_changes",
    "monthly_changes",
    "total_changes",
    "stats_timestamp",
}

SOURCE_MAP = {
    "source_chars": "all_chars",
    "source_words": "all_words",
    "source_strings": "all",
}


def zero_stats(keys: Iterable[str]) -> StatDict:
    stats: StatDict = dict.fromkeys(keys, 0)
    stats["last_changed"] = None
    stats["last_author"] = None
    stats["stats_timestamp"] = 0
    return stats


def yield_stats(queryset) -> Iterable[BaseStats]:
    """
    Yield stats attribute from the iterable.

    This is an effective wrapper to use iterator over queryset
    to generate all stats items.
    """
    yield from (item.stats for item in queryset.iterator())


def prefetch_stats(queryset):
    """Fetch stats from cache for a queryset."""
    # Force evaluating queryset/iterator, we need all objects
    objects = list(queryset)

    # This function can either accept queryset, in which case it is
    # returned with prefetched stats, or iterator, in which case new list
    # is returned.
    # This is needed to allow using such querysets further and to support
    # processing iterator when it is more effective.
    result = objects if isinstance(queryset, (chain, GeneratorType)) else queryset

    # Bail out in case the query is empty
    if not objects:
        return result

    # Use bounded stats prefetch to avoid oversized cache multi-get requests.
    for object_batch in batched(objects, STATS_PREFETCH_CHUNK_SIZE):
        object_batch[0].stats.prefetch_many([item.stats for item in object_batch])

    return result


def iter_prefetch_stats(queryset, chunk_size: int = STATS_PREFETCH_CHUNK_SIZE):
    """Yield objects with statistics prefetched in bounded batches."""
    iterator = queryset.iterator(chunk_size=chunk_size)
    for object_batch in batched(iterator, chunk_size):
        object_batch[0].stats.prefetch_many([item.stats for item in object_batch])
        yield from object_batch


def get_non_glossary_stats(
    stats_obj: ProjectLanguageStats | ProjectStats | GlobalStats,
) -> dict[str, int]:
    """Return a dictionary with all, source_strings, and translated strings count excluding glossary content."""
    result = {
        "all": stats_obj.all,
        "translated": stats_obj.translated,
        "source_strings": getattr(stats_obj, "source_strings", stats_obj.all),
    }

    if isinstance(stats_obj, ProjectLanguageStats):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Translation

        glossaries = Translation.objects.filter(
            language=stats_obj.language,
            component__in=stats_obj.project.all_glossaries,
        ).prefetch()
    elif isinstance(stats_obj, ProjectStats):
        # ruff: ignore[private-member-access]
        glossaries = stats_obj._object.all_glossaries
    elif isinstance(stats_obj, GlobalStats):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Component

        glossaries = Component.objects.filter(is_glossary=True)
    else:
        # other stat types do not concern glossaries
        return result

    for glossary in prefetch_stats(glossaries):
        result["all"] -= glossary.stats.all
        result["translated"] -= glossary.stats.translated
        result["source_strings"] -= getattr(
            glossary.stats, "source_strings", glossary.stats.all
        )

    return result


class BaseStats:
    """Caching statistics calculator."""

    basic_keys = BASIC_KEYS
    is_ghost = False

    def __init__(self, obj) -> None:
        self._object = obj
        self._data: StatDict = {}
        self._loaded: bool = False
        self.last_change_cache: Change | None = None
        self._collected_update_objects: list[BaseStats] | None = None

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}:{self.cache_key}>"

    @property
    def pk(self) -> int:
        return self._object.pk

    def get_absolute_url(self) -> str:
        return self._object.get_absolute_url()

    def get_translate_url(self) -> str:
        return self._object.get_translate_url()

    @property
    def obj(self):
        return self._object

    @property
    def stats(self):
        return self

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def has_cached_data(self) -> bool:
        """Whether basic statistics are available in the cache."""
        self.ensure_loaded()
        return "all" in self._data

    def set_data(self, data: StatDict) -> None:
        self._loaded = True
        self._data = data

    def get_data(self) -> StatDict:
        """
        Return a copy of data including percents.

        Used in stats endpoints.
        """
        self.ensure_loaded()
        percents = [
            "translated_percent",
            "approved_percent",
            "fuzzy_percent",
            "readonly_percent",
            "allchecks_percent",
            "translated_checks_percent",
            "translated_words_percent",
            "approved_words_percent",
            "fuzzy_words_percent",
            "readonly_words_percent",
            "allchecks_words_percent",
            "translated_checks_words_percent",
        ]
        data: StatDict = {
            percent: self.calculate_percent(percent) for percent in percents
        }
        data.update(self._data)
        return data

    @staticmethod
    def prefetch_many(stats) -> None:
        lookup = {i.cache_key: i for i in stats if not i.is_loaded}
        if not lookup:
            return
        data = cache.get_many(lookup.keys())
        for item, value in data.items():
            lookup[item].set_data(value)
        for item in set(lookup.keys()) - set(data.keys()):
            lookup[item].set_data({})

    @cached_property
    def has_review(self) -> bool:
        return True

    @cached_property
    def cache_key(self) -> str:
        return f"stats-{self._object.cache_key}"

    @cached_property
    def lock(self) -> WeblateLock:
        return WeblateLock(
            scope=LockScope.STATS_UPDATE,
            key=self.cache_key,
            timeout=5,
            origin=self.cache_key,
        )

    def remove_stats(self, *names: str) -> None:
        self.ensure_loaded()
        if not self._data:
            return
        changed = False
        for name in names:
            if name in self._data:
                del self._data[name]
                changed = True
        if changed:
            self.save()

    def ensure_loaded(self) -> None:
        """Load from cache if not already done."""
        if not self._loaded:
            self.force_load()

    def force_load(self) -> None:
        """Enforced loading of stats."""
        self.clear()
        self.set_data(self.load())

    def aggregate_get(self, name: str) -> StatItem:
        """
        Fast getter for aggregation.

        - expects data is present
        - expects valid basic keys only
        - maps source keys
        """
        try:
            return self._data[name]
        except KeyError:
            # Handle source_* keys as virtual on translation level for easier aggregation
            if name.startswith("source_"):
                return self._data[SOURCE_MAP[name]]
            # These keys used to be calculated on demand and can be missing
            # from cached stats that survived a staged upgrade.
            if name in OUTDATED_STATS_KEYS:
                return 0
            raise

    def __getattr__(self, name: str):
        if name.startswith("_"):
            msg = f"Invalid stats for {self}: {name}"
            raise AttributeError(msg)

        self.ensure_loaded()

        # Calculate virtual percents
        if name.endswith("_percent"):
            return self.calculate_percent(name)

        if name == "stats_timestamp":
            # Missing timestamp means stale stats; do not rebuild while comparing
            # child and parent freshness during invalidation.
            return self._data.get(name, 0)

        # Virtual fields
        if name == "translated_without_checks":
            return self.translated - self.translated_checks
        if name == "translated_without_checks_words":
            return self.translated_words - self.translated_checks_words
        if name == "translated_without_checks_chars":
            return self.translated_chars - self.translated_checks_chars

        # Calculate missing data
        if name not in self._data:
            # Calculators persist their results, including any nested calculations.
            self.calculate_by_name(name)
            if name not in self._data:
                msg = f"Unsupported stats for {self}: {name}"
                raise AttributeError(msg)

        return self._data[name]

    def calculate_by_name(self, name: str) -> None:
        if name in self.basic_keys:
            self.clear()
            self.calculate_basic()
            self.save()

    def load(self) -> StatDict:
        return cache.get(self.cache_key, {})

    def delete(self):
        return cache.delete(self.cache_key)

    def save(self, update_parents: bool = True) -> None:
        """Save stats to cache."""
        with self.lock:
            cache.set(self.cache_key, self._data, 30 * 86400)

    def get_update_objects(self, *, full: bool = True) -> Generator[BaseStats]:
        yield GlobalStats()

    def collect_update_objects(
        self, *, extra_objects: Iterable[BaseStats] | None = None
    ) -> None:
        """
        Collect update objects.

        This is used on the pre_delete signal as the objects
        cannot be collected once the object is deleted.
        """
        # Use list to force materializing the generator
        objects: Iterable[BaseStats] = self.get_update_objects()
        if extra_objects is not None:
            objects = chain(objects, extra_objects)
        self._collected_update_objects = list(objects)

    def _iterate_update_objects(
        self, *, extra_objects: Iterable[BaseStats] | None = None
    ) -> Generator[BaseStats]:
        """Get list of stats to update."""
        stat_objects: Iterable[BaseStats]
        if self._collected_update_objects is not None:
            stat_objects = self._collected_update_objects
            self._collected_update_objects = None
        else:
            stat_objects = self.get_update_objects()
        if extra_objects:
            stat_objects = chain(stat_objects, extra_objects)

        # Deduplicate overlapping dependency paths while preserving their
        # child-before-parent order.
        unique_stat_objects: dict[str, BaseStats] = {}
        for stat in stat_objects:
            unique_stat_objects.setdefault(stat.cache_key, stat)

        # Prefetch stats data from cache.
        fetched_stat_objects = deque(prefetch_stats(unique_stat_objects.values()))

        # Discard references to no longer needed objects
        while fetched_stat_objects:
            yield fetched_stat_objects.popleft()

    def update_parents(
        self, *, extra_objects: Iterable[BaseStats] | None = None
    ) -> None:
        """Update parent statistics."""
        for stat in self._iterate_update_objects(extra_objects=extra_objects):
            if self.stats_timestamp and self.stats_timestamp <= stat.stats_timestamp:
                self._object.log_debug("skipping update of %s", stat)
            else:
                self._object.log_debug("updating stats %s", stat)
                stat.update_stats()

    def clear(self) -> None:
        """Clear local cache."""
        self._loaded = True
        self._data = {}

    def store(self, key: str, value: StatItem) -> None:
        if value is None and not key.startswith("last_"):
            self._data[key] = 0
        else:
            self._data[key] = value

    def update_stats(self, update_parents: bool = True) -> None:
        self.clear()
        if settings.STATS_LAZY:
            self.save(update_parents=update_parents)
        else:
            self.calculate_basic()
            self.save(update_parents=update_parents)

    def rebuild_under_lock(self) -> None:
        """Publish stats calculated after the previous lock holder finished."""
        with self.lock:
            self.update_stats(update_parents=False)

    def calculate_basic(self) -> None:
        with start_span(op="stats", name=f"CALCULATE {self.cache_key}"):
            self.ensure_loaded()
            self._calculate_basic()

    def _calculate_basic(self) -> None:
        raise NotImplementedError

    def calculate_percent(self, item: str) -> float:
        """Calculate percent value for given item."""
        base = item[:-8]

        if base.endswith("_words"):
            total = self.all_words
        elif base.endswith("_chars"):
            total = self.all_chars
        else:
            total = self.all

        if self.has_review:
            completed = {"approved", "approved_words", "approved_chars"}
        else:
            completed = {"translated", "translated_words", "translated_chars"}

        return translation_percent(
            getattr(self, base), total, zero_complete=(base in completed)
        )

    @property
    def waiting_review_percent(self):
        return self.translated_percent - self.approved_percent - self.readonly_percent

    @property
    def waiting_review(self):
        return self.translated - self.approved - self.readonly

    @property
    def waiting_review_words_percent(self):
        return (
            self.translated_words_percent
            - self.approved_words_percent
            - self.readonly_words_percent
        )

    @property
    def waiting_review_words(self):
        return self.translated_words - self.approved_words - self.readonly_words

    @property
    def waiting_review_chars_percent(self):
        return (
            self.translated_chars_percent
            - self.approved_chars_percent
            - self.readonly_chars_percent
        )

    @property
    def waiting_review_chars(self):
        return self.translated_chars - self.approved_chars - self.readonly_chars


class DummyTranslationStats(BaseStats):
    """
    Dummy stats to report 0 in all cases.

    Used when given language does not exist in a component.
    """

    def __init__(self, obj) -> None:
        super().__init__(obj)
        self.language = obj

    @property
    def pk(self) -> int:
        return 100000 + self.language.pk

    @cached_property
    def cache_key(self) -> str:
        return ""

    def save(self, update_parents: bool = True) -> None:
        return

    def load(self) -> StatDict:
        return {}

    def _calculate_basic(self) -> None:
        self._data = zero_stats(self.basic_keys)


class TranslationStats(BaseStats):
    """Per translation stats."""

    UNIT_DELTA_KEYS = BASIC_KEYS - frozenset(
        {
            "languages",
            "last_changed",
            "last_author",
            "recent_changes",
            "monthly_changes",
            "total_changes",
            "stats_timestamp",
        }
    )

    @cached_property
    def is_source(self):
        return self._object.is_source

    def save(self, update_parents: bool = True) -> None:
        super().save()

        if update_parents:
            self.schedule_parent_update()

    def schedule_parent_update(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.tasks import update_translation_stats_parents

        if settings.CELERY_TASK_ALWAYS_EAGER:
            transaction.on_commit(self.update_parents)
        else:
            pk = self._object.pk
            update_translation_stats_parents.delay_on_commit(pk)

    def get_update_objects(self, *, full: bool = True) -> Generator[BaseStats]:
        translation = self._object
        component = translation.component

        # Language
        yield translation.language.stats

        # Project / language
        yield component.project.stats.get_single_language_stats(translation.language)

        # Linked project and category / language
        for link in component.componentlink_set.select_related("project", "category"):
            yield link.project.stats.get_single_language_stats(translation.language)
            if link.category_id:
                category = link.category
                while category:
                    yield category.stats.get_single_language_stats(translation.language)
                    category = category.category

        # Category / language
        category = component.category
        while category:
            yield category.stats.get_single_language_stats(translation.language)
            category = category.category

        if full:
            # Component
            yield component.stats
            # Component list, category, project and global
            yield from component.stats.get_update_objects()

    @property
    def language(self):
        return self._object.language

    @cached_property
    def has_review(self):
        return self._object.enable_review

    @staticmethod
    def capture_unit_snapshot(unit) -> UnitSnapshot:
        if unit.source_unit_id == unit.pk:
            labels = unit.get_label_count()
        else:
            labels = unit.source_unit.get_label_count()
        return {
            "state": unit.state,
            "num_words": unit.num_words,
            "num_chars": len(unit.effective_source),
            "active_checks_count": len(unit.active_checks),
            "dismissed_checks_count": len(unit.dismissed_checks),
            "suggestion_count": len(unit.suggestions),
            "label_count": labels,
            "comment_count": len(unit.unresolved_comments),
        }

    @staticmethod
    def _update_bucket(
        bucket: dict[str, int],
        prefix: str,
        num_words: int,
        num_chars: int,
        present: bool = True,
    ) -> None:
        if not present:
            return
        bucket[prefix] = bucket.get(prefix, 0) + 1
        bucket[f"{prefix}_words"] = bucket.get(f"{prefix}_words", 0) + num_words
        bucket[f"{prefix}_chars"] = bucket.get(f"{prefix}_chars", 0) + num_chars

    @classmethod
    def snapshot_to_bucket(
        cls, snapshot: UnitSnapshot, *, count: int = 1
    ) -> dict[str, int]:
        """
        Classify units with identical state and relation presence into buckets.

        For grouped query results, count is the number of units and the snapshot
        contains summed word and character counts, not per-unit averages.
        """
        bucket: dict[str, int] = {}
        state = snapshot["state"]
        num_words = snapshot["num_words"]
        num_chars = snapshot["num_chars"]
        has_active_checks = snapshot["active_checks_count"] > 0
        has_dismissed_checks = snapshot["dismissed_checks_count"] > 0
        has_suggestions = snapshot["suggestion_count"] > 0
        has_labels = snapshot["label_count"] > 0
        has_comments = snapshot["comment_count"] > 0

        cls._update_bucket(bucket, "all", num_words, num_chars)
        cls._update_bucket(bucket, "fuzzy", num_words, num_chars, state in FUZZY_STATES)
        cls._update_bucket(
            bucket, "readonly", num_words, num_chars, state == STATE_READONLY
        )
        cls._update_bucket(
            bucket, "translated", num_words, num_chars, state >= STATE_TRANSLATED
        )
        cls._update_bucket(
            bucket, "todo", num_words, num_chars, state < STATE_TRANSLATED
        )
        cls._update_bucket(
            bucket, "nottranslated", num_words, num_chars, state == STATE_EMPTY
        )
        cls._update_bucket(
            bucket, "approved", num_words, num_chars, state == STATE_APPROVED
        )
        cls._update_bucket(
            bucket, "unapproved", num_words, num_chars, state == STATE_TRANSLATED
        )
        cls._update_bucket(bucket, "unlabeled", num_words, num_chars, not has_labels)
        cls._update_bucket(bucket, "allchecks", num_words, num_chars, has_active_checks)
        cls._update_bucket(
            bucket,
            "translated_checks",
            num_words,
            num_chars,
            has_active_checks and state in {STATE_TRANSLATED, STATE_APPROVED},
        )
        cls._update_bucket(
            bucket, "dismissed_checks", num_words, num_chars, has_dismissed_checks
        )
        cls._update_bucket(bucket, "suggestions", num_words, num_chars, has_suggestions)
        cls._update_bucket(
            bucket,
            "nosuggestions",
            num_words,
            num_chars,
            not has_suggestions and state < STATE_TRANSLATED,
        )
        cls._update_bucket(
            bucket,
            "approved_suggestions",
            num_words,
            num_chars,
            has_suggestions and state == STATE_APPROVED,
        )
        cls._update_bucket(bucket, "comments", num_words, num_chars, has_comments)
        # Grouped snapshots already contain summed words and characters, but
        # each populated string counter represents all units in the group.
        if count != 1:
            for key in BASICS.intersection(bucket):
                bucket[key] = count
        return bucket

    def can_apply_delta(self) -> bool:
        self.ensure_loaded()
        return bool(self._data) and all(key in self._data for key in self.basic_keys)

    def get_data_copy(self) -> StatDict:
        self.ensure_loaded()
        return self._data.copy()

    def apply_source_delta(
        self, base_stats_timestamp: StatItem, delta: dict[str, int]
    ) -> bool:
        with self.lock:
            self.set_data(self.load())
            if (
                not self.can_apply_delta()
                or self.stats_timestamp != base_stats_timestamp
            ):
                return False
            for key in tuple(self._data):
                if key.startswith(("check:", "label:")):
                    del self._data[key]
            for key, value in delta.items():
                self.store(key, cast("int", self.aggregate_get(key)) + value)
            self.last_change_cache = None
            self.fetch_last_change()
            self.count_changes()
            self.save(update_parents=False)
            return True

    def _calculate_basic(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Comment, Suggestion, Unit

        values = (
            "state",
            "active_checks_count",
            "dismissed_checks_count",
            "suggestion_count",
            "label_count",
            "comment_count",
        )

        # Only relation presence affects the buckets. Independent Exists
        # expressions avoid joins that multiply unit rows and inflate totals.
        # Clear ordering so it cannot introduce extra grouping columns.
        units = self._object.unit_set.order_by().annotate(
            active_checks_count=Exists(
                Check.objects.filter(unit_id=OuterRef("pk"), dismissed=False)
            ),
            dismissed_checks_count=Exists(
                Check.objects.filter(unit_id=OuterRef("pk"), dismissed=True)
            ),
            suggestion_count=Exists(Suggestion.objects.filter(unit_id=OuterRef("pk"))),
            label_count=Exists(
                Unit.labels.through.objects.filter(unit_id=OuterRef("source_unit_id"))
            ),
            comment_count=Exists(
                Comment.objects.filter(unit_id=OuterRef("pk"), resolved=False)
            ),
        )
        # Group by state and five presence flags, not by word or character count.
        # This bounds the rows sent to Python regardless of translation size and
        # avoids repeating Exists expressions for each conditional bucket sum.
        source = Unit.objects.effective_source_expression(
            custom_sources=bool(
                self._object.component.project.translation_parent_language_ids
            )
        )
        groups = units.values(*values).annotate(
            num_units=Count("pk"),
            num_words=Sum("num_words"),
            num_chars=Sum(Length(source)),
        )

        totals = dict.fromkeys(self.UNIT_DELTA_KEYS, 0)
        for (
            state,
            active_checks_count,
            dismissed_checks_count,
            suggestion_count,
            label_count,
            comment_count,
            num_units,
            num_words,
            num_chars,
        ) in groups.values_list(*values, "num_units", "num_words", "num_chars"):
            bucket = self.snapshot_to_bucket(
                {
                    "state": state,
                    "num_words": num_words,
                    "num_chars": num_chars,
                    "active_checks_count": active_checks_count,
                    "dismissed_checks_count": dismissed_checks_count,
                    "suggestion_count": suggestion_count,
                    "label_count": label_count,
                    "comment_count": comment_count,
                },
                count=num_units,
            )
            for key, value in bucket.items():
                totals[key] += value

        for key, value in totals.items():
            self.store(key, value)

        # There is single language here, but it is aggregated at higher levels
        self.store("languages", 1)

        # Last change timestamp
        self.fetch_last_change()

        self.count_changes()

        # Store timestamp
        self.store("stats_timestamp", time.time())

    def get_last_change_obj(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Change

        # This is set in Change.save
        if self.last_change_cache is not None:
            return self.last_change_cache

        cache_key = Change.get_last_change_cache_key(self._object.pk)
        change_pk = cache.get(cache_key)
        if change_pk == 0:
            # No change
            return None
        if change_pk is not None:
            try:
                return Change.objects.get(pk=change_pk)
            except Change.DoesNotExist:
                pass
        try:
            last_change = self._object.change_set.order()[0]
        except IndexError:
            Change.store_last_change(self._object, None)
            return None
        last_change.update_cache_last_change()
        return last_change

    def fetch_last_change(self) -> None:
        last_change = self.get_last_change_obj()

        if last_change is None:
            self.store("last_changed", None)
            self.store("last_author", None)
        else:
            self.store("last_changed", last_change.timestamp)
            self.store("last_author", last_change.author_id)

    def count_changes(self) -> None:
        if self.last_changed:
            monthly = timezone.now() - timedelta(days=30)
            recently = self.last_changed - timedelta(hours=6)
            changes = self._object.change_set.content().aggregate(
                total=Count("id"),
                recent=Count("id", filter=Q(timestamp__gt=recently)),
                monthly=Count("id", filter=Q(timestamp__gt=monthly)),
            )
            self.store("recent_changes", changes["recent"])
            self.store("monthly_changes", changes["monthly"])
            self.store("total_changes", changes["total"])
        else:
            self.store("recent_changes", 0)
            self.store("monthly_changes", 0)
            self.store("total_changes", 0)

    def calculate_by_name(self, name: str) -> None:
        super().calculate_by_name(name)
        if name.startswith("check:"):
            self.calculate_checks()
        elif name.startswith("label:"):
            self.calculate_labels()

    def calculate_checks(self) -> None:
        """Calculate and cache all per-check totals for this translation."""
        self.ensure_loaded()
        allchecks = {check.url_id for check in CHECKS.values()}
        stats = (
            self._object.unit_set.filter(check__dismissed=False)
            .values("check__name")
            .annotate_stats(
                custom_sources=bool(
                    self._object.component.project.translation_parent_language_ids
                )
            )
        )
        for check, strings, words, chars in stats.values_list(
            "check__name", "strings", "words", "chars"
        ):
            if check is None:
                continue
            check = f"check:{check}"
            self.store(check, strings)
            self.store(f"{check}_words", words)
            self.store(f"{check}_chars", chars)
            allchecks.discard(check)
        for check in allchecks:
            self.store(check, 0)
            self.store(f"{check}_words", 0)
            self.store(f"{check}_chars", 0)
        # Filling missing details does not change totals already held by parents.
        # Underlying edits, rather than these reads, invalidate parent statistics.
        self.save(update_parents=False)

    def calculate_labels(self) -> None:
        """Calculate and cache all per-label totals for this translation."""
        self.ensure_loaded()
        alllabels = set(
            self._object.component.project.label_set.values_list("name", flat=True)
        )
        stats = (
            self._object.unit_set.values("source_unit__labels__name")
            .annotate_stats(
                custom_sources=bool(
                    self._object.component.project.translation_parent_language_ids
                )
            )
            .values_list("source_unit__labels__name", "strings", "words", "chars")
        )

        for label_name, strings, words, chars in stats:
            # The outer join also produces a group for unlabeled units.
            if label_name is None:
                continue
            label = f"label:{label_name}"
            self.store(label, strings)
            self.store(f"{label}_words", words)
            self.store(f"{label}_chars", chars)
            alllabels.discard(label_name)
        for label_name in alllabels:
            label = f"label:{label_name}"
            self.store(label, 0)
            self.store(f"{label}_words", 0)
            self.store(f"{label}_chars", 0)
        self.save(update_parents=False)


class AggregatingStats(BaseStats):
    basic_keys = SOURCE_KEYS
    sum_source_keys = True

    def clear(self) -> None:
        super().clear()
        self.__dict__.pop("aggregated_stats", None)

    def get_child_objects(self) -> Iterable[Model]:
        raise NotImplementedError

    def get_category_objects(self):
        return []

    def calculate_source(self, stats: dict, all_stats: list) -> None:
        return

    @cached_property
    def aggregated_stats(self) -> list[BaseStats]:
        return [
            obj.stats
            for obj in prefetch_stats(
                chain(self.get_child_objects(), self.get_category_objects())
            )
        ]

    def _calculate_basic(self) -> None:
        stats = zero_stats(self.basic_keys)
        all_stats: list[BaseStats] = self.aggregated_stats

        # Ensure all objects have data available so that we can use _dict directly
        for stats_obj in all_stats:
            # ruff: ignore[private-member-access]
            if "all" not in stats_obj._data:
                stats_obj.calculate_basic()
                stats_obj.save()

        for item in self.basic_keys:
            if not self.sum_source_keys and item.startswith("source_"):
                # Handle in calculate_source when logic for source strings differs
                continue

            # Extract all values by dedicated getter
            values = (stats_obj.aggregate_get(item) for stats_obj in all_stats)

            if item == "stats_timestamp":
                stats[item] = max(cast("Generator[float]", values), default=time.time())
            elif item == "last_changed":
                # We need to access values twice here
                values_list = list(values)
                stats[item] = max_last_changed = max(
                    (value for value in values_list if value is not None), default=None
                )
                if max_last_changed is not None:
                    offset = values_list.index(max_last_changed)
                    stats["last_author"] = all_stats[offset].last_author
            elif item == "last_author":
                # The last_author is calculated together with last_changed
                continue
            else:
                stats[item] = sum(cast("Generator[float]", values))

        if not self.sum_source_keys:
            self.calculate_source(stats, all_stats)

        for key, value in stats.items():
            self.store(key, value)


class SingleLanguageStats(AggregatingStats):
    def _calculate_basic(self) -> None:
        super()._calculate_basic()
        self.store("languages", 1)

    def get_single_language_stats(self, language):
        return self

    @cached_property
    def is_source(self):
        return self.obj.is_source


class ParentAggregatingStats(AggregatingStats):
    sum_source_keys = True


class LanguageStats(AggregatingStats):
    def get_child_objects(self):
        return self._object.translation_set.only("id", "language")

    @property
    def language(self):
        return self._object


class ComponentStats(AggregatingStats):
    sum_source_keys = False

    def get_child_objects(self):
        return self._object.translation_set.only("id", "component", "language")

    @cached_property
    def has_review(self):
        return self._object.enable_review

    def calculate_source(self, stats: dict, all_stats: list) -> None:
        """Fetch source info from source translation."""
        for obj in all_stats:
            if obj.is_source:
                stats["source_chars"] = obj.all_chars
                stats["source_words"] = obj.all_words
                stats["source_strings"] = obj.all
                break

    def get_update_objects(self, *, full: bool = True) -> Generator[BaseStats]:
        # Component lists
        yield from yield_stats(self._object.componentlist_set.only("id", "slug"))

        # Projects and categories this component is shared to.
        linked_projects = []
        for link in self._object.componentlink_set.select_related(
            "project__workspace", "category__category__category"
        ):
            linked_projects.append(link.project)
            if link.category_id:
                category = link.category
                while category:
                    yield category.stats
                    category = category.category
            yield link.project.stats

        if self._object.category:
            category = self._object.category
            while category:
                yield category.stats
                category = category.category
        yield self._object.project.stats

        # Workspaces aggregate projects, so update them after every affected
        # project and before the site-wide aggregate.
        for project in (*linked_projects, self._object.project):
            if project.workspace_id:
                yield project.workspace.stats

        # Every project has to be refreshed before the shared global parent.
        yield GlobalStats()

    def get_language_update_objects(self) -> Generator[BaseStats]:
        """Yield language-scoped parents affected by this component."""
        component = self._object
        links = list(
            component.componentlink_set.select_related(
                "project", "category__category__category"
            )
        )
        for translation in self.get_child_objects().select_related("language"):
            language = translation.language
            yield language.stats
            yield component.project.stats.get_single_language_stats(language)
            for link in links:
                yield link.project.stats.get_single_language_stats(language)
                category = link.category
                while category:
                    yield category.stats.get_single_language_stats(language)
                    category = category.category
            category = component.category
            while category:
                yield category.stats.get_single_language_stats(language)
                category = category.category

    def update_language_stats_parents(self) -> None:
        """Update all language-scoped and aggregate parents."""
        self.update_parents(extra_objects=self.get_language_update_objects())

    def update_language_stats(self, *, serialize_stats: bool = False) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.tasks import update_language_stats_parents

        # Update languages
        for translation in prefetch_stats(self.get_child_objects()):
            if serialize_stats:
                translation.stats.rebuild_under_lock()
            else:
                translation.stats.update_stats(update_parents=False)

        # Update our stats
        if serialize_stats:
            self.rebuild_under_lock()
        else:
            self.update_stats()

        # Update all parents
        if settings.CELERY_TASK_ALWAYS_EAGER:
            transaction.on_commit(self.update_language_stats_parents)
        else:
            pk = self._object.pk
            update_language_stats_parents.delay_on_commit(pk)

    def get_language_stats(self):
        component = self._object
        translations = [
            component.reuse_component_for_translation(translation)
            for translation in component.translation_set.select_related("language")
        ]
        factory = component.project.project_languages
        factory.ensure_workflow_settings(
            factory[translation.language] for translation in translations
        )
        for translation in translations:
            translation.__dict__["workflow_settings"] = factory[
                translation.language
            ].workflow_settings
        return (translation.stats for translation in prefetch_stats(translations))

    def get_single_language_stats(self, language):
        try:
            return TranslationStats(self._object.translation_set.get(language=language))
        except ObjectDoesNotExist:
            return DummyTranslationStats(language)


class ProjectLanguageComponent:
    is_glossary = False

    def __init__(self, parent) -> None:
        self.slug = "-"
        self.parent = parent

    @property
    def translation_set(self):
        return self.parent.translation_set

    @property
    def context_label(self):
        return self.translation_set[0].component.context_label

    @property
    def source_language(self):
        return self.translation_set[0].component.source_language


class ProjectLanguage(BaseURLMixin, TranslationChecklistMixin):
    """Wrapper class used in project-language listings and stats."""

    remove_permission = "translation.delete"
    settings_permission = "project.edit"

    def __init__(self, project, language: Language) -> None:
        self.project = project
        self.language = language
        self.component = ProjectLanguageComponent(self)

    def __str__(self) -> str:
        return f"{self.project} - {self.language}"

    @property
    def enable_review(self) -> bool:
        project_review = (
            self.project.source_review
            if self.is_source
            else self.project.translation_review
        )
        if not project_review:
            return False
        if self.workflow_settings is not None:
            return self.workflow_settings.translation_review
        return project_review

    @property
    def enable_suggestions(self) -> bool:
        if self.workflow_settings is not None:
            return self.workflow_settings.enable_suggestions
        return True

    @property
    def restrict_direct_editing(self) -> bool:
        if self.workflow_settings is not None:
            return self.workflow_settings.restrict_direct_editing
        return False

    @property
    def is_readonly(self) -> bool:
        return False

    @property
    def code(self):
        return self.language.code

    @cached_property
    def stats(self):
        return ProjectLanguageStats(self)

    def get_share_url(self) -> str:
        """Return absolute URL usable for sharing."""
        return get_site_url(
            reverse(
                "engage",
                kwargs={"path": self.get_url_path()},
            )
        )

    def get_widgets_url(self) -> str:
        """Return absolute URL for widgets."""
        return f"{self.project.get_widgets_url()}?lang={self.language.code}"

    @cached_property
    def pk(self) -> str:
        return f"{self.project.pk}-{self.language.pk}"

    @cached_property
    def cache_key(self) -> str:
        return f"{self.project.cache_key}-{self.language.pk}"

    def get_url_path(self) -> list[str]:
        return [*self.project.get_url_path(), "-", self.language.code]

    def get_absolute_url(self) -> str:
        return reverse("show", kwargs={"path": self.get_url_path()})

    def get_translate_url(self) -> str:
        return reverse("translate", kwargs={"path": self.get_url_path()})

    @property
    def action_translation_set(self):
        return self.language.translation_set.filter(component__project=self.project)

    @cached_property
    def has_action_translations(self) -> bool:
        return self.action_translation_set.exists()

    @cached_property
    def has_restricted_action_translations(self) -> bool:
        return self.action_translation_set.filter(component__restricted=True).exists()

    def get_translation_set_access(self, user: User) -> list[Translation]:
        """Return translations the user can access."""
        return self._get_translation_set(user)

    def _get_translation_set(self, user: User | None = None) -> list[Translation]:
        all_langs = self.language.translation_set
        if user is not None:
            all_langs = all_langs.filter_access(user)
        all_langs = all_langs.prefetch()
        result = all_langs.filter(component__project=self.project)
        if self.project.has_shared_components:
            result |= all_langs.filter(component__links=self.project)
        result = result.distinct()
        for item in result:
            item.is_shared = (
                None
                if item.component.project == self.project
                else item.component.project
            )
        return sorted(
            result,
            key=lambda trans: (trans.component.priority, trans.component.name.lower()),
        )

    @cached_property
    def translation_set(self) -> list[Translation]:
        return self._get_translation_set()

    @cached_property
    def is_source(self) -> bool:
        return self.language.id in self.project.source_language_ids

    @cached_property
    def change_set(self):
        return self.project.change_set.filter(language=self.language)

    @cached_property
    def workflow_settings(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.workflow import WorkflowSetting

        workflow_settings = WorkflowSetting.objects.filter(
            Q(project=None) | Q(project=self.project),
            language=self.language,
        ).order_by(F("project").desc(nulls_last=True))
        if len(workflow_settings) == 0:
            return None
        # Project specific is first, project NULL is last
        return workflow_settings[0]


class ChecklistStats(SingleLanguageStats):
    def calculate_by_name(self, name: str) -> None:
        super().calculate_by_name(name)
        if name.startswith("check:"):
            self.calculate_checks()
        elif name.startswith("label:"):
            self.calculate_labels()

    def aggregate_stats(self, keys: Iterable[str]) -> None:
        """Aggregate details, calculating missing child details on demand."""
        self.ensure_loaded()
        all_stats: list[BaseStats] = self.aggregated_stats
        suffixes: tuple[str, ...] = ("", "_words", "_chars")
        for key in keys:
            for suffix in suffixes:
                name = f"{key}{suffix}"
                # The attribute might be missing in some corner cases such as
                # when component is shared in different project and calculating
                # label stats.
                values = (getattr(stats_obj, name, 0) for stats_obj in all_stats)
                self.store(name, sum(values))
        self.save()

    def calculate_checks(self) -> None:
        """Aggregate all per-check totals from child statistics."""
        self.aggregate_stats(check.url_id for check in CHECKS.values())

    def calculate_labels(self) -> None:
        """Aggregate all per-label totals from child statistics."""
        self.aggregate_stats(
            f"label:{name}"
            for name in self._object.project.label_set.values_list("name", flat=True)
        )


class ProjectLanguageStats(ChecklistStats):
    def __init__(self, obj: ProjectLanguage) -> None:
        self.language = obj.language
        self.project = obj.project
        super().__init__(obj)
        obj.stats = self

    @cached_property
    def has_review(self):
        return self._object.enable_review

    def get_child_objects(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.component import ComponentLink

        owned = self.project.component_set.values_list("pk", flat=True)
        shared = ComponentLink.objects.filter(project=self.project).values_list(
            "component_id", flat=True
        )
        return self.language.translation_set.filter(
            component_id__in=owned.union(shared)
        ).only("id", "language")


class CategoryLanguage(BaseURLMixin, TranslationChecklistMixin):
    """Wrapper class used in category-language listings and stats."""

    remove_permission = "translation.delete"

    def __init__(self, category: Category, language: Language) -> None:
        self.category = category
        self.language = language
        self.component = ProjectLanguageComponent(self)

    def __str__(self) -> str:
        return f"{self.category} - {self.language}"

    @property
    def project(self) -> Project:
        return self.category.project

    @property
    def enable_review(self) -> bool:
        project_review = (
            self.project.source_review
            if self.is_source
            else self.project.translation_review
        )
        if not project_review:
            return False
        if self.workflow_settings is not None:
            return self.workflow_settings.translation_review
        return project_review

    @property
    def enable_suggestions(self) -> bool:
        return any(
            translation.enable_suggestions for translation in self.translation_set
        )

    @property
    def restrict_direct_editing(self) -> bool:
        if self.workflow_settings is not None:
            return self.workflow_settings.restrict_direct_editing
        return False

    @property
    def is_readonly(self) -> bool:
        return False

    @property
    def code(self):
        return self.language.code

    @property
    def name(self):
        return self.category.name

    @cached_property
    def stats(self):
        return CategoryLanguageStats(self)

    @cached_property
    def pk(self) -> str:
        return f"{self.category.pk}-{self.language.pk}"

    @cached_property
    def cache_key(self) -> str:
        return f"{self.category.cache_key}-{self.language.pk}"

    def get_url_path(self) -> list[str]:
        return [*self.category.get_url_path(), "-", self.language.code]

    def get_widgets_url(self) -> str:
        """Return the project widgets URL with this language selected."""
        return f"{self.category.get_widgets_url()}?lang={self.language.code}"

    def get_absolute_url(self) -> str:
        return reverse("show", kwargs={"path": self.get_url_path()})

    def get_translate_url(self) -> str:
        return reverse("translate", kwargs={"path": self.get_url_path()})

    @property
    def action_translation_set(self):
        return self.language.translation_set.filter(
            component_id__in=self.category.all_component_ids
        )

    @cached_property
    def has_action_translations(self) -> bool:
        return self.action_translation_set.exists()

    @cached_property
    def has_restricted_action_translations(self) -> bool:
        return self.action_translation_set.filter(component__restricted=True).exists()

    def get_translation_set_access(self, user: User) -> list[Translation]:
        """Return translations the user can access."""
        return self._get_translation_set(user)

    def _get_translation_set(self, user: User | None = None) -> list[Translation]:
        translations = self.language.translation_set
        if user is not None:
            translations = translations.filter_access(user)
        result = translations.filter(
            component_id__in=self.category.get_component_ids_with_links()
        ).prefetch()
        for item in result:
            item.is_shared = (
                None
                if item.component.project == self.category.project
                else item.component.project
            )
        return sorted(
            result,
            key=lambda trans: (trans.component.priority, trans.component.name.lower()),
        )

    @cached_property
    def translation_set(self) -> list[Translation]:
        return self._get_translation_set()

    @cached_property
    def is_source(self) -> bool:
        return self.language.id in self.category.source_language_ids

    @cached_property
    def workflow_settings(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.workflow import WorkflowSetting

        workflow_settings = WorkflowSetting.objects.filter(
            Q(project=None) | Q(project=self.project),
            language=self.language,
        ).order_by(F("project").desc(nulls_last=True))
        if len(workflow_settings) == 0:
            return None
        # Project specific is first, project NULL is last
        return workflow_settings[0]

    @cached_property
    def change_set(self):
        return self.language.change_set.for_category(self.category)


class CategoryLanguageStats(ChecklistStats):
    def __init__(self, obj: CategoryLanguage) -> None:
        self.language = obj.language
        self.category = obj.category
        super().__init__(obj)
        obj.stats = self

    @cached_property
    def has_review(self):
        return self._object.enable_review

    def get_category_objects(self):
        return [
            CategoryLanguage(category, self.language)
            for category in self.category.stats.get_category_objects()
        ]

    def get_child_objects(self):
        return self.language.translation_set.filter(
            component_id__in=self.category.get_component_ids_with_links(
                include_descendants=False
            )
        ).only("id", "language")


class CategoryStats(ParentAggregatingStats):
    def get_update_objects(self, *, full: bool = True) -> Generator[BaseStats]:
        if self._object.category:
            yield self._object.category.stats
            yield from self._object.category.stats.get_update_objects()
        else:
            # Project and global
            yield self._object.project.stats
            yield from self._object.project.stats.get_update_objects()

    def get_child_objects(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models.component import Component

        return Component.objects.filter(
            pk__in=self._object.get_component_ids_with_links(include_descendants=False)
        ).only("id", "slug", "category", "check_flags")

    def get_category_objects(self):
        return self._object.category_set.only("id", "slug", "category")

    def get_single_language_stats(self, language):
        return CategoryLanguageStats(CategoryLanguage(self._object, language))

    def get_language_stats(self):
        objects = [
            CategoryLanguage(self._object, language)
            for language in self._object.languages
        ]
        factory = self._object.project.project_languages
        factory.ensure_workflow_settings(factory[obj.language] for obj in objects)
        for obj in objects:
            obj.__dict__["workflow_settings"] = factory[obj.language].workflow_settings
        return prefetch_stats(obj.stats for obj in objects)


class ProjectStats(ParentAggregatingStats):
    @cached_property
    def has_review(self):
        return self._object.enable_review

    def get_child_objects(self):
        own = self._object.component_set.only("id", "project", "check_flags")
        shared = self._object.shared_components.only("id", "project", "check_flags")
        if shared:
            return (own | shared).distinct()
        return own

    def get_update_objects(self, *, full: bool = True) -> Generator[BaseStats]:
        if self._object.workspace_id:
            yield self._object.workspace.stats
        yield GlobalStats()

    def get_single_language_stats(self, language: Language) -> ProjectLanguageStats:
        return ProjectLanguageStats(ProjectLanguage(self._object, language))

    def get_language_stats(self) -> list[ProjectLanguageStats]:
        factory = self._object.project_languages
        objects = factory.preload()
        factory.ensure_workflow_settings(objects)
        return prefetch_stats(obj.stats for obj in objects)

    def _calculate_basic(self) -> None:
        super()._calculate_basic()
        self.store("languages", self._object.get_languages_count())


class WorkspaceLanguage(BaseURLMixin, TranslationChecklistMixin):
    """Workspace language overview and editor scope."""

    def __init__(self, workspace: Workspace, language: Language) -> None:
        self.workspace = workspace
        self.language = language

    def __str__(self) -> str:
        return f"{self.workspace.get_display_name()} - {self.language}"

    @cached_property
    def pk(self) -> str:
        return f"{self.workspace.pk}-{self.language.pk}"

    @cached_property
    def cache_key(self) -> str:
        return f"{self.workspace.cache_key}-{self.language.pk}"

    @cached_property
    def stats(self) -> WorkspaceLanguageStats:
        return WorkspaceLanguageStats(self.workspace, self.language)

    @property
    def enable_review(self) -> bool:
        return self.workspace.stats.has_review

    is_source = False
    is_readonly = False
    project = None

    def get_url_path(self) -> list[str]:
        return [*self.workspace.get_url_path(), "-", self.language.code]

    def get_absolute_url(self) -> str:
        return reverse("show", kwargs={"path": self.get_url_path()})

    def get_translate_url(self) -> str:
        return reverse("translate", kwargs={"path": self.get_url_path()})

    def get_translation_set_access(self, user: User) -> TranslationQuerySet:
        return (
            self.language.translation_set.filter_access(user)
            .for_workspace(self.workspace)
            .distinct()
            .order_by(
                "component__project__name",
                "component__priority",
                "component__name",
                "pk",
            )
            .prefetch()
        )


class WorkspaceStats(ParentAggregatingStats):
    def get_language_stats(self) -> list[WorkspaceLanguageStats]:
        languages = Language.objects.filter(
            Q(translation__component__project__workspace=self._object)
            | Q(translation__component__links__workspace=self._object)
        ).distinct()
        return [
            WorkspaceLanguageStats(self._object, language) for language in languages
        ]

    @cached_property
    def has_review(self):
        if hasattr(self._object, "stats_has_review"):
            return self._object.stats_has_review
        return self._object.projects.filter(
            Q(source_review=True) | Q(translation_review=True)
        ).exists()

    def get_child_objects(self):
        if "projects" in getattr(self._object, "_prefetched_objects_cache", {}):
            return self._object.projects.all()
        return self._object.projects.only("id", "slug")

    def _calculate_basic(self) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Translation

        super()._calculate_basic()
        if self._object.stats_languages is not None:
            self.store("languages", self._object.stats_languages)
            return
        owned_languages = Translation.objects.filter(
            component__project__workspace=self._object
        ).values_list("language_id", flat=True)
        shared_languages = Translation.objects.filter(
            component__links__workspace=self._object
        ).values_list("language_id", flat=True)
        self.store("languages", owned_languages.union(shared_languages).count())


class WorkspaceLanguageStats(ChecklistStats):
    """Aggregate cached project-language statistics without a separate cache."""

    def __init__(self, workspace: Workspace, language: Language) -> None:
        self.workspace = workspace
        self.language = language
        super().__init__(WorkspaceLanguage(workspace, language))
        self._object.stats = self

    @cached_property
    def cache_key(self) -> str:
        return f"stats-{self.workspace.cache_key}-{self.language.pk}"

    @cached_property
    def has_review(self):
        return self.workspace.stats.has_review

    def get_child_objects(self):
        return [
            ProjectLanguage(project, self.language)
            for project in self.workspace.projects.only("id", "slug")
        ]

    def load(self) -> StatDict:
        return {}

    def save(self, update_parents: bool = True) -> None:
        return


class ComponentListStats(ParentAggregatingStats):
    def get_child_objects(self):
        return self._object.components.only(
            "id", "slug", "componentlist", "check_flags"
        )


class GlobalStats(ParentAggregatingStats):
    def __init__(self) -> None:
        super().__init__(None)

    def get_child_objects(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Project

        return Project.objects.only("id", "slug")

    def _calculate_basic(self) -> None:
        super()._calculate_basic()
        self.store("languages", Language.objects.have_translation().count())

    @cached_property
    def cache_key(self) -> str:
        return "stats-global"

    def get_single_language_stats(self, language):
        return LanguageStats(language)

    def get_language_stats(self):
        return prefetch_stats(
            self.get_single_language_stats(language)
            for language in Language.objects.have_translation()
        )

    # The following fields are used in MetricsSerializer in API
    def get_languages(self):
        return Language.objects.count()

    def get_users(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import User

        return User.objects.count()

    def get_projects(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Project

        return Project.objects.count()

    def get_components(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Component

        return Component.objects.count()

    def get_translations(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Translation

        return Translation.objects.count()

    def get_checks(self):
        return Check.objects.count()

    def get_configuration_errors(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.wladmin.models import ConfigurationError

        return ConfigurationError.objects.filter(ignored=False).count()

    def get_suggestions(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import Suggestion

        return Suggestion.objects.count()

    def get_celery_queues(self):
        # ruff: ignore[import-outside-top-level]
        from weblate.utils.celery import get_queue_stats

        return get_queue_stats()

    def get_name(self):
        return settings.SITE_TITLE


def _stats_update_priority(stats: BaseStats) -> tuple[int, int]:
    """Return a stable child-before-parent ordering for topology updates."""
    if isinstance(stats, GlobalStats):
        return (100, 0)
    if isinstance(stats, WorkspaceStats):
        return (95, 0)
    if isinstance(stats, ProjectStats):
        return (90, 0)
    if isinstance(stats, CategoryStats):
        depth = 0
        category = stats.obj.category
        while category:
            depth += 1
            category = category.category
        return (70, -depth)
    if isinstance(stats, ProjectLanguageStats):
        return (60, 0)
    if isinstance(stats, CategoryLanguageStats):
        depth = 0
        category = stats.category.category
        while category:
            depth += 1
            category = category.category
        return (50, -depth)
    return (10, 0)


def _stats_object_deleted(stats: BaseStats) -> bool:
    """Whether stats refer to a model instance deleted before recalculation."""
    if isinstance(stats, CategoryLanguageStats):
        obj = stats.category
    elif isinstance(stats, ProjectLanguageStats):
        obj = stats.project
    else:
        obj = stats.obj
    return (
        obj is not None and getattr(obj, "_state", None) is not None and obj.pk is None
    )


def update_stats_objects(stats_objects: Iterable[BaseStats]) -> None:
    """Recalculate a collected dependency graph once per cache key."""
    unique: dict[str, BaseStats] = {}
    for stats in stats_objects:
        if _stats_object_deleted(stats):
            continue
        unique.setdefault(stats.cache_key, stats)
    for stats in sorted(unique.values(), key=_stats_update_priority):
        stats.update_stats()


class GhostStats(BaseStats):
    basic_keys = SOURCE_KEYS
    is_ghost = True

    def __init__(self, base=None) -> None:
        super().__init__(None)
        self.base = base

    @cached_property
    def pk(self):
        return get_random_identifier()

    def _calculate_basic(self) -> None:
        stats = zero_stats(self.basic_keys)
        if self.base is not None:
            for skey, dkey, tkey in (
                ("source_strings", "all", "todo"),
                ("source_words", "all_words", "todo_words"),
                ("source_chars", "all_chars", "todo_chars"),
            ):
                stats[tkey] = stats[dkey] = getattr(self.base, skey)
        for key, value in stats.items():
            self.store(key, value)

    @cached_property
    def cache_key(self) -> str:
        return "stats-zero"

    def save(self, update_parents: bool = True) -> None:
        pass

    def load(self) -> StatDict:
        return {}

    def get_absolute_url(self) -> str:
        return ""

    def base_obj(self) -> Project | Component:
        raise NotImplementedError


class GhostProjectLanguageStats(GhostStats):
    language: Language
    project: Project
    is_source: bool = False

    def __init__(self, project: Project, language: Language) -> None:
        super().__init__(project.stats)
        self.project = project
        self.language = language

    def base_obj(self):
        return self.project


class GhostCategoryLanguageStats(GhostStats):
    category: Category
    language: Language
    is_source: bool = False

    def __init__(self, category: Category, language: Language) -> None:
        super().__init__(category.stats)
        self.project = category.project
        self.category = category
        self.language = language

    def base_obj(self):
        return self.category
