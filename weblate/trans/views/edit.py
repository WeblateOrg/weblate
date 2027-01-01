# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import contextlib
import json
import time
from functools import cached_property
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TypedDict, cast

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, F, IntegerField, Q, Value, When
from django.db.models.functions import MD5, Lower
from django.http import (
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from weblate.accounts.visibility import can_view_contributor
from weblate.auth.results import PermissionResult
from weblate.checks.models import CHECKS, get_display_checks
from weblate.glossary.forms import TermForm
from weblate.glossary.models import fetch_glossary_terms, get_glossary_terms
from weblate.glossary.term_review import can_propose_term, get_glossary_matches
from weblate.machinery.base import allows_target_language
from weblate.screenshots.forms import ScreenshotForm
from weblate.trans.actions import ACTIONS_EDIT_TARGET, ACTIONS_FILE_TARGET, ActionEvents
from weblate.trans.exceptions import (
    FileParseError,
    SuggestionSimilarToTranslationError,
    SuggestionTooLongError,
)
from weblate.trans.formatting import (
    try_linkify_filename,
    unit_state_class,
    unit_state_title,
)
from weblate.trans.forms import (
    AutoForm,
    ChecksumForm,
    CommentForm,
    ContextForm,
    MergeForm,
    PositionSearchForm,
    RevertForm,
    SourceEditForm,
    TranslationForm,
    UnitFlagsForm,
    ZenTranslationForm,
    get_new_unit_form,
)
from weblate.trans.models import (
    Category,
    Comment,
    Component,
    Suggestion,
    SuggestionAddResult,
    Translation,
    Unit,
    Vote,
)
from weblate.trans.models.unit import fill_in_source_translation
from weblate.trans.tasks import auto_translate
from weblate.trans.util import PLURAL_SEPARATOR, redirect_next, render
from weblate.trans.validators import (
    SUGGESTION_REJECTION_REASON_LENGTH,
    TranslationTextTooLongError,
)
from weblate.utils import messages
from weblate.utils.antispam import is_spam
from weblate.utils.celery import sanitize_task_result, store_task_metadata
from weblate.utils.errors import log_handled_exception
from weblate.utils.hash import hash_to_checksum
from weblate.utils.html import format_html_join_comma, list_to_tuples
from weblate.utils.lock import WeblateLockTimeoutError
from weblate.utils.messages import get_message_kind
from weblate.utils.ratelimit import (
    check_rate_limit,
    revert_rate_limit,
    session_ratelimit_post,
)
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.stats import CategoryLanguage, ProjectLanguage, WorkspaceLanguage
from weblate.utils.tracing import start_span
from weblate.utils.views import (
    UnitScope,
    parse_path,
    parse_path_units,
    show_form_errors,
)
from weblate.vcs.base import RepositoryTemplateError
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Iterator

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.trans.models import (
        Project,
    )
    from weblate.trans.models.unit import UnitFlagAction, UnitQuerySet

SESSION_SEARCH_CACHE_TTL = 1800
ZEN_PAGE_SIZE = 20
SUGGESTION_ACTIONS = (
    "accept",
    "accept_edit",
    "accept_approve",
    "delete",
    "spam",
    "upvote",
    "downvote",
)
DELETE_UNIT_LOCKED_MESSAGE = gettext_lazy(
    "Could not remove the string because another background operation is in progress. Please try again later."
)


class SearchResult(TypedDict, total=False):
    form: PositionSearchForm
    offset: int
    query: str
    url: str
    items: Any
    key: str
    name: str
    ids: list[int]
    total: int | None
    ttl: int
    last_viewed_unit_id: int | None
    last_section: bool


class _SearchBase(Protocol):
    @property
    def cache_key(self) -> str: ...

    def get_absolute_url(self) -> str: ...


class TranslateUnitResult(NamedTuple):
    search_result: SearchResult
    num_results: int
    offset: int
    unit: Unit


class SearchSnapshot(NamedTuple):
    ids: list[int]
    offset: int
    total: int | None
    last_section: bool


class CachedSearchSnapshot(NamedTuple):
    key: str
    session_data: SearchResult
    unit_ids: list[int]
    ttl: int


def display_fixups(request: AuthenticatedHttpRequest, fixups: list[str]) -> None:
    messages.info(
        request,
        format_html(
            "{} {}",
            ngettext(
                "The following fix-up was applied to the translation:",
                "The following fix-ups were applied to the translation:",
                len(fixups),
            ),
            format_html_join_comma("{}", list_to_tuples(fixups)),
        ),
    )


def show_unit_edit_denied(
    request: AuthenticatedHttpRequest, permission: bool | PermissionResult
) -> None:
    reason = permission.reason if isinstance(permission, PermissionResult) else ""
    messages.error(
        request,
        reason or gettext("You do not have permission to save translations."),
    )


def format_newly_failing_checks_message(check_names: set[str]) -> str:
    ordered_checks = [CHECKS[check].name for check in sorted(check_names)]
    return ngettext(
        "The translation has been saved, however there is a newly failing check: {checks}",
        "The translation has been saved, however there are some newly failing checks: {checks}",
        len(ordered_checks),
    ).format(checks=format_html_join_comma("{}", list_to_tuples(ordered_checks)))


def get_other_units(user: User, unit: Unit):
    """Return other units to show while translating."""
    with start_span(op="unit.others", name=f"{unit.pk}"):
        result: dict[str, Any] = {
            "total": 0,
            "skipped": False,
            "same": [],
            "matching": [],
            "context": [],
            "source": [],
            "other": [],
        }

        allow_merge = False
        untranslated = False
        translation = unit.translation
        component = translation.component
        custom_sources = bool(component.project.translation_parent_language_ids)
        propagation = component.allow_translation_propagation
        same = None
        any_propagated = False

        query_match_source = Q(
            check_source__lower__md5=MD5(Lower(Value(unit.effective_source)))
        )
        query_match_context = Q(context__lower__md5=MD5(Lower(Value(unit.context))))

        if unit.effective_source and unit.context:
            match = Q(check_source=unit.effective_source) & Q(context=unit.context)
            if component.has_template():
                query = query_match_source | query_match_context
            else:
                query = query_match_source
        elif unit.effective_source:
            match = Q(check_source=unit.effective_source) & Q(context="")
            query = query_match_source
        elif unit.context:
            match = Q(context=unit.context)
            query = query_match_context
        else:
            return result

        source_language = Q(check_source_language=unit.effective_source_language.pk)
        query &= source_language
        match &= source_language
        matches = query
        if unit.target:
            target_matches = Q(target__lower__md5=MD5(Lower(Value(unit.target)))) & Q(
                state__gte=STATE_TRANSLATED
            )
            matches = query | target_matches

        units = (
            Unit.objects.filter_access(user)
            .filter(
                translation__component__project=component.project,
                translation__language=translation.language,
            )
            .with_effective_source(custom_sources=custom_sources, select=False)
            .filter(matches)
            .alias(
                matches_current=Case(
                    When(match, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .prefetch()
            .prefetch_source()
            .order_by("-matches_current")
        )

        # Use memory_db for the query in case it exists. This is supposed
        # to be a read-only replica for offloading expensive translation
        # queries.
        if "memory_db" in settings.DATABASES:
            units = units.using("memory_db")

        max_units = 20
        units_limited = units[:max_units].fill_in_source_translation()
        units_count = len(units_limited)

        # Is it only this unit?
        if units_count == 1:
            return result

        if units_count == max_units:
            # Get the real units count from the database
            units_count = units.count()

        result["skipped"] = units_count > max_units

        for item in units_limited:
            same_source = (
                item.effective_source == unit.effective_source
                and item.effective_source_language.pk
                == unit.effective_source_language.pk
                and (
                    not custom_sources
                    or (
                        item.effective_source_plural.number,
                        item.effective_source_plural.formula,
                        item.effective_source_plural.type,
                    )
                    == (
                        unit.effective_source_plural.number,
                        unit.effective_source_plural.formula,
                        unit.effective_source_plural.type,
                    )
                )
            )
            item.differently_translated = item.translated and item.target != unit.target
            item.allow_merge = (
                item.differently_translated
                and not item.translation_parent_blocked
                and (translation.is_source or same_source)
            )
            item.is_propagated = (
                propagation
                and not item.translation_parent_blocked
                and item.translation.component.allow_translation_propagation
                and item.translation.plural_id == translation.plural_id
                and same_source
                and item.context == unit.context
            )
            if item.pk != unit.pk:
                any_propagated |= item.is_propagated
            untranslated |= not item.translated
            allow_merge |= item.allow_merge
            if item.pk == unit.pk:
                same = item
                result["same"].append(item)
            elif same_source and item.context == unit.context:
                result["matching"].append(item)
            elif same_source:
                result["source"].append(item)
            elif item.context == unit.context:
                result["context"].append(item)
            else:
                result["other"].append(item)

        # Slightly different logic to allow applying current translation to
        # the propagated strings
        if same is not None and any_propagated:
            same.allow_merge = (
                (untranslated or allow_merge) and same.translated and propagation
            )
            allow_merge |= same.allow_merge

        result["total"] = sum(
            len(result[x]) for x in ("matching", "source", "context", "other")
        )
        result["allow_merge"] = allow_merge

        return result


def cleanup_session(session, delete_all: bool = False) -> None:
    """Delete old search results from session storage."""
    now = int(time.time())
    keys = list(session.keys())
    for key in keys:
        if not key.startswith("search_"):
            continue
        value = session[key]
        ttl = value.get("ttl") if isinstance(value, dict) else None
        if delete_all or not isinstance(ttl, int) or ttl < now:
            del session[key]


class SearchNavigation:
    """Resolve stable translation navigation from a session search snapshot."""

    MUTABLE_SORTS = frozenset({"last_updated", "num_failing_checks", "target"})

    @staticmethod
    def get_ttl() -> int:
        """Return expiration timestamp for cached search state."""
        return int(time.time()) + SESSION_SEARCH_CACHE_TTL

    @staticmethod
    def get_session_key(base: _SearchBase, search_url: str) -> str:
        """Return the session key for cached search state."""
        return f"search_{base.cache_key}_{search_url}"

    @staticmethod
    def get_session_data(session, session_key: str) -> SearchResult | None:
        """Return typed search session data if the stored value is usable."""
        session_data = session.get(session_key)
        if not isinstance(session_data, dict):
            return None
        return cast("SearchResult", session_data)

    @classmethod
    def refresh_session(cls, session, session_key: str, session_data: SearchResult):
        """Refresh a search session entry TTL."""
        ttl = cls.get_ttl()
        session_data["ttl"] = ttl
        session[session_key] = session_data
        return ttl

    @staticmethod
    def _get_unit_ids(session_data: SearchResult) -> list[int] | None:
        """Return a valid list of unit IDs from search session data."""
        unit_ids = session_data.get("ids")
        if not isinstance(unit_ids, list) or not all(
            isinstance(pk, int) for pk in unit_ids
        ):
            return None
        return unit_ids

    @staticmethod
    def _get_ids_snapshot(
        unit_ids: list[int], offset: int, page_size: int
    ) -> SearchSnapshot | None:
        """Return a stable page from a full ordered unit ID list."""
        if offset < 1:
            offset = max(len(unit_ids) - page_size + 1, 1)
        page_offset = offset - 1
        page_ids = unit_ids[page_offset : page_offset + page_size + 1]
        if not page_ids:
            return None
        return SearchSnapshot(
            ids=page_ids,
            offset=offset,
            total=len(unit_ids),
            last_section=len(page_ids) <= page_size,
        )

    @staticmethod
    def get_order_insensitive_items(
        items: object,
    ) -> tuple[tuple[str, str], ...] | None:
        """Return search parameters without the current ordering."""
        if not isinstance(items, (list, tuple)):
            return None
        result = []
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return None
            name, value = item
            if not isinstance(name, str) or not isinstance(value, str):
                return None
            if name != "sort_by":
                result.append((name, value))
        return tuple(result)

    @staticmethod
    def get_last_viewed_unit_id(session_data: SearchResult | None) -> int | None:
        """Return a valid last viewed unit ID from search session data."""
        if session_data is None:
            return None
        last_viewed_unit_id = session_data.get("last_viewed_unit_id")
        if isinstance(last_viewed_unit_id, int):
            return last_viewed_unit_id
        return None

    def __init__(
        self,
        base: _SearchBase,
        navigation_project: Project | None,
        unit_set: UnitQuerySet,
        request: AuthenticatedHttpRequest,
        *,
        blank: bool = False,
        use_cache: bool = True,
    ) -> None:
        self.base = base
        self.navigation_project = navigation_project
        self.unit_set = unit_set
        self.request = request
        self.blank = blank
        self.use_cache = use_cache
        self.recovered = False
        self.refreshing = False

        self.form = PositionSearchForm(
            request=request, data=request.GET, show_builder=False, obj=base
        )
        self.form_valid = self.form.is_valid()
        if self.form_valid:
            self.cleaned_data = self.form.cleaned_data
            self.search_url = self.form.urlencode()
            self.search_query = self.form.cleaned_data["q"]
            self.search_name = str(self.form.get_name())
            self.search_items = self.form.items()
        else:
            self.cleaned_data = {}
            show_form_errors(request, self.form)
            self.search_url = ""
            self.search_query = ""
            self.search_name = ""
            self.search_items = ()
        self.order_insensitive_search_items = self.get_order_insensitive_items(
            self.search_items
        )
        self.offset = self.cleaned_data.get("offset", 1)
        self.session_key = self.get_session_key(base, self.search_url)

    @cached_property
    def custom_sources(self) -> bool:
        """Use canonical source shortcuts only for a known single translation."""
        return not isinstance(self.base, Translation) or bool(
            self.base.component.project.translation_parent_language_ids
        )

    @property
    def query_string(self) -> str:
        return self.cleaned_data.get("q", "")

    @property
    def can_use_session_snapshot(self) -> bool:
        return self.use_cache and not self.refreshing and "offset" in self.request.GET

    @property
    def can_use_bounded_page_lookup(self) -> bool:
        return not self.query_string and not self.has_mutable_sort

    @property
    def has_mutable_sort(self) -> bool:
        sort_by = self.cleaned_data.get("sort_by", "")
        return any(
            choice.lstrip("-") in self.MUTABLE_SORTS
            for choice in sort_by.split(",")
            if choice
        )

    def get_ordered_units(self):
        """Perform the ordered search."""
        return self.unit_set.search(
            self.query_string,
            project=self.navigation_project,
            glossary_scope=(
                None if isinstance(self.base, Translation) else self.unit_set
            ),
            custom_sources=self.custom_sources,
            user=self.request.user,
        ).order_by_request(
            self.cleaned_data, self.base, custom_sources=self.custom_sources
        )

    def get_ordered_unit_ids(self) -> list[int]:
        """Perform the ordered search and return the full unit ID snapshot."""
        return list(self.get_ordered_units().values_list("id", flat=True))

    def get_matching_full_snapshots(self) -> Iterator[CachedSearchSnapshot]:
        """Yield cached full snapshots for the same search ignoring ordering."""
        prefix = f"search_{self.base.cache_key}_"
        session_keys = list(self.request.session.keys())
        for key in session_keys:
            if not key.startswith(prefix):
                continue
            session_data = self.get_session_data(self.request.session, key)
            if session_data is None or session_data.get("query") != self.search_query:
                continue
            if (
                self.get_order_insensitive_items(session_data.get("items"))
                != self.order_insensitive_search_items
            ):
                continue
            unit_ids = self._get_unit_ids(session_data)
            ttl = session_data.get("ttl")
            if unit_ids is not None and isinstance(ttl, int):
                yield CachedSearchSnapshot(key, session_data, unit_ids, ttl)

    def get_cached_snapshot_sort_key(
        self, snapshot: CachedSearchSnapshot
    ) -> tuple[int, bool]:
        """Sort cached snapshots by freshness, preferring current key on ties."""
        return snapshot.ttl, snapshot.key == self.session_key

    def get_latest_cached_full_snapshot(self) -> CachedSearchSnapshot | None:
        """Return the newest full snapshot for the same search."""
        if not self.can_use_session_snapshot:
            return None
        return max(
            self.get_matching_full_snapshots(),
            key=self.get_cached_snapshot_sort_key,
            default=None,
        )

    def notify_recovery(self) -> None:
        """Explain why navigation no longer uses the previous results."""
        if not self.recovered:
            messages.info(
                self.request,
                gettext(
                    "Your previous search results are no longer available. "
                    "The results have been refreshed."
                ),
            )
            self.recovered = True

    def refresh_results(self, *, page_size: int) -> HttpResponse:
        """Replace all sort variants and redirect to reusable navigation."""
        cleanup_session(self.request.session)
        for snapshot in self.get_matching_full_snapshots():
            del self.request.session[snapshot.key]
        self.offset = 1
        self.refreshing = True
        result = self.page(include_count=True, page_size=page_size)
        if isinstance(result, HttpResponse):
            return result
        return HttpResponseRedirect(f"?{self.search_url}&offset=1")

    def get_reordered_cached_session_data(
        self, source: CachedSearchSnapshot, *, reset_offset_to_last_viewed: bool
    ) -> SearchResult | None:
        """Reuse a cached ID list when only ordering changed."""
        unit_ids = list(
            self.unit_set.filter(pk__in=source.unit_ids)
            .order_by_request(
                self.cleaned_data, self.base, custom_sources=self.custom_sources
            )
            .values_list("id", flat=True)
        )
        if not unit_ids:
            return None

        last_viewed_unit_id = self.get_last_viewed_unit_id(source.session_data)
        if reset_offset_to_last_viewed and last_viewed_unit_id is not None:
            with contextlib.suppress(ValueError):
                self.offset = unit_ids.index(last_viewed_unit_id) + 1

        session_data = self.make_session_data(
            unit_ids,
            self.get_ttl(),
            last_viewed_unit_id,
        )
        if self.use_cache:
            self.request.session[self.session_key] = session_data
        return session_data

    def make_session_metadata(
        self, ttl: int, last_viewed_unit_id: int | None = None
    ) -> SearchResult:
        """Build shared search session metadata."""
        return {
            "query": self.search_query,
            "url": self.search_url,
            "items": self.search_items,
            "key": self.session_key,
            "name": self.search_name,
            "ttl": ttl,
            "last_viewed_unit_id": last_viewed_unit_id,
        }

    def make_lightweight_session_data(
        self,
        session_data: SearchResult | None,
        ttl: int,
    ) -> SearchResult:
        """Store search metadata without materializing all unit IDs."""
        return self.make_session_metadata(
            ttl, self.get_last_viewed_unit_id(session_data)
        )

    def make_session_data(
        self, unit_ids: list[int], ttl: int, last_viewed_unit_id: int | None = None
    ) -> SearchResult:
        session_data = self.make_session_metadata(ttl, last_viewed_unit_id)
        session_data["ids"] = unit_ids
        return session_data

    def load_data(
        self, *, reset_offset_to_last_viewed: bool = False, anchor: Unit | None = None
    ) -> HttpResponse | SearchResult:
        """Load a cached full snapshot or perform and store a new search."""
        cleanup_session(self.request.session)

        cached = self.get_latest_cached_full_snapshot()
        if cached is not None:
            if cached.key == self.session_key:
                self.refresh_session(
                    self.request.session, self.session_key, cached.session_data
                )
                return cached.session_data
            session_data = self.get_reordered_cached_session_data(
                cached,
                reset_offset_to_last_viewed=reset_offset_to_last_viewed,
            )
            if session_data is not None:
                return session_data

        if self.can_use_session_snapshot:
            self.notify_recovery()
        unit_ids = self.get_ordered_unit_ids()
        if anchor is not None and anchor.pk not in unit_ids:
            unit_ids.insert(0, anchor.pk)
        if not unit_ids and not self.blank:
            messages.warning(self.request, gettext("No strings found!"))
            return redirect(
                f"{self.base.get_absolute_url()}?q={self.query_string}#search"
            )

        ttl = self.get_ttl()
        session_data = self.make_session_data(unit_ids, ttl)
        if self.use_cache:
            self.request.session[self.session_key] = session_data
        return session_data

    def limited_page(
        self, *, include_count: bool, page_size: int
    ) -> HttpResponse | SearchResult:
        """Return one page without materializing the full result ID list."""
        cleanup_session(self.request.session)
        session_data = self.get_session_data(self.request.session, self.session_key)
        ordered_units = self.get_ordered_units()
        if session_data is None and self.can_use_session_snapshot:
            self.notify_recovery()

        total = None
        if include_count or self.offset < 1:
            total = ordered_units.count()
            if not total and not self.blank:
                messages.warning(self.request, gettext("No strings found!"))
                return redirect(
                    f"{self.base.get_absolute_url()}?q={self.query_string}#search"
                )
            if self.offset < 1:
                self.offset = max(total - page_size + 1, 1)
            elif self.recovered and self.offset > total:
                self.offset = 1

        offset = self.offset - 1
        unit_ids = list(
            ordered_units.values_list("id", flat=True)[offset : offset + page_size + 1]
        )
        if not unit_ids and self.offset <= 1 and not self.blank:
            messages.warning(self.request, gettext("No strings found!"))
            return redirect(
                f"{self.base.get_absolute_url()}?q={self.query_string}#search"
            )

        ttl = self.get_ttl()
        session_data = self.make_lightweight_session_data(session_data, ttl)
        if self.use_cache:
            self.request.session[self.session_key] = session_data
        return self.make_result(
            session_data,
            ids=unit_ids[:page_size],
            include_total=include_count,
            total=total,
            last_section=len(unit_ids) <= page_size,
        )

    def make_result(
        self,
        session_data: SearchResult,
        *,
        ids: list[int] | None = None,
        offset: int | None = None,
        total: int | None = None,
        include_total: bool = False,
        last_section: bool | None = None,
    ) -> SearchResult:
        """Build the search result context shared by translate and zen views."""
        result: SearchResult = {
            "form": self.form,
            "offset": self.offset if offset is None else offset,
            "query": session_data.get("query", self.search_query),
            "url": session_data.get("url", self.search_url),
            "items": session_data.get("items", self.search_items),
            "key": self.session_key,
            "name": session_data.get("name", self.search_name),
            "ids": (self._get_unit_ids(session_data) or []) if ids is None else ids,
            "ttl": session_data["ttl"],
            "last_viewed_unit_id": session_data.get("last_viewed_unit_id"),
        }
        if include_total:
            result["total"] = total
        if last_section is not None:
            result["last_section"] = last_section
        return result

    def search(self) -> HttpResponse | SearchResult:
        """Perform search or return cached full search results."""
        with start_span(op="unit.search", name=self.search_url):
            data = self.load_data()
            if isinstance(data, HttpResponse):
                return data
            return self.make_result(data)

    def page(
        self, *, include_count: bool = False, page_size: int = ZEN_PAGE_SIZE
    ) -> HttpResponse | SearchResult:
        """Return one stable page of unit IDs from the cached full snapshot."""
        with start_span(op="unit.search", name=self.search_url):
            if page_size == 1 and self.can_use_bounded_page_lookup:
                return self.limited_page(
                    include_count=include_count, page_size=page_size
                )
            data = self.load_data(reset_offset_to_last_viewed=page_size == 1)
            if isinstance(data, HttpResponse):
                return data
            unit_ids = self._get_unit_ids(data)
            if unit_ids is None:
                return self.make_result(
                    data,
                    ids=[],
                    include_total=include_count,
                    total=0 if include_count else None,
                    last_section=True,
                )
            if self.recovered and self.offset > len(unit_ids):
                self.offset = 1
            snapshot = self._get_ids_snapshot(unit_ids, self.offset, page_size)
            if snapshot is None:
                return self.make_result(
                    data,
                    ids=[],
                    include_total=include_count,
                    total=len(unit_ids) if include_count else None,
                    last_section=True,
                )
            return self.make_result(
                data,
                ids=snapshot.ids[:page_size],
                offset=snapshot.offset,
                include_total=include_count,
                total=snapshot.total if include_count else None,
                last_section=snapshot.last_section,
            )

    def get_legacy_post_unit_id(self) -> int | None:
        """Disambiguate older forms using their still-valid cached position."""
        if not self.can_use_session_snapshot or not self.form_valid:
            return None
        cleanup_session(self.request.session)
        data = self.get_session_data(self.request.session, self.session_key)
        ids = self._get_unit_ids(data) if data is not None else None
        if ids is not None and 0 < self.offset <= len(ids):
            return ids[self.offset - 1]
        if (
            data is not None
            and "ids" not in data
            and self.can_use_bounded_page_lookup
            and self.offset > 0
        ):
            return next(
                iter(
                    self.get_ordered_units().values_list("id", flat=True)[
                        self.offset - 1 : self.offset
                    ]
                ),
                None,
            )
        return None

    def post_unit(self, unit: Unit) -> tuple[SearchResult, int] | None:
        """Resolve POST navigation around the submitted string."""
        if not self.form_valid or self.offset < 1:
            return None
        with start_span(op="unit.search", name=self.search_url):
            if self.can_use_bounded_page_lookup:
                result = self.limited_post_unit(unit)
                if result is not None:
                    return result
            data = self.load_data(anchor=unit)
            if isinstance(data, HttpResponse):
                return None
            unit_ids = self._get_unit_ids(data)
            if unit_ids is None:
                return None
            if unit.pk not in unit_ids:
                unit_ids.insert(0, unit.pk)
                self.request.session[self.session_key] = data
                self.notify_recovery()
            self.offset = unit_ids.index(unit.pk) + 1
            snapshot = self._get_ids_snapshot(unit_ids, self.offset, 1)
            if snapshot is None:
                return None
            return (
                self.make_result(
                    data,
                    ids=snapshot.ids[:1],
                    offset=snapshot.offset,
                    include_total=True,
                    total=snapshot.total,
                    last_section=snapshot.last_section,
                ),
                snapshot.total or 0,
            )

    def limited_post_unit(self, unit: Unit) -> tuple[SearchResult, int] | None:
        """Resolve POST context without materializing all result IDs."""
        cleanup_session(self.request.session)
        session_data = self.get_session_data(self.request.session, self.session_key)
        ordered_units = self.get_ordered_units()
        unit_ids = list(
            ordered_units.values_list("id", flat=True)[
                self.offset - 1 : self.offset + 1
            ]
        )
        if not unit_ids or unit_ids[0] != unit.id:
            return None

        total = ordered_units.count()
        ttl = self.get_ttl()
        session_data = self.make_lightweight_session_data(session_data, ttl)
        if self.use_cache:
            self.request.session[self.session_key] = session_data
        return (
            self.make_result(
                session_data,
                ids=unit_ids[:1],
                include_total=True,
                total=total,
                last_section=len(unit_ids) <= 1,
            ),
            total,
        )


def get_checksum_unit_set(unit_set: UnitQuerySet) -> UnitQuerySet:
    """Load relations needed by translation POST handling."""
    return unit_set.select_related(
        "translation",
        "translation__language",
        "translation__plural",
        "translation__component",
        "translation__component__project",
        "translation__component__source_language",
        "source_unit",
        "source_unit__translation",
        "source_unit__translation__language",
        "source_unit__translation__plural",
        "source_unit__translation__component",
        "source_unit__translation__component__project",
        "source_unit__translation__component__source_language",
    )


def perform_suggestion(unit, form, request: AuthenticatedHttpRequest) -> bool:
    """Handle suggestion saving."""
    if not form.cleaned_data["target"][0]:
        messages.error(request, gettext("Your suggestion is empty!"))
        # Stay on same entry
        return False
    suggestion_permission = request.user.has_perm("suggestion.add", unit)
    if not suggestion_permission:
        # Need privilege to add
        messages.error(
            request,
            getattr(suggestion_permission, "reason", "")
            or gettext("You do not have permission to add suggestions."),
        )
        # Stay on same entry
        return False
    # Spam check for unauthenticated users
    if not request.user.is_authenticated and is_spam(
        request, form.cleaned_data["target"]
    ):
        messages.error(request, gettext("Your suggestion has been identified as spam!"))
        return False

    # Create the suggestion
    try:
        suggestion, result = Suggestion.objects.add(
            unit,
            form.cleaned_data["target"],
            request,
            request.user.has_perm("suggestion.vote", unit),
            raise_exception=True,
        )
    except SuggestionSimilarToTranslationError:
        messages.error(
            request, gettext("Your suggestion is similar to the current translation!")
        )
        return False
    except SuggestionTooLongError:
        messages.error(request, gettext("Translation text too long!"))
        return False
    if result == SuggestionAddResult.DUPLICATE:
        messages.error(request, gettext("Your suggestion already exists!"))
    elif result == SuggestionAddResult.CREATED and suggestion and suggestion.fixups:
        display_fixups(request, suggestion.fixups)
    return result == SuggestionAddResult.CREATED


def perform_translation(unit, form, request: AuthenticatedHttpRequest) -> bool:
    """Handle translation and stores it to a backend."""
    user = request.user
    profile = user.profile
    component = unit.translation.component
    project = component.project
    # Alternative translations handling
    add_alternative = "add_alternative" in request.POST

    # Update explanation for glossary
    change_explanation = (
        component.is_glossary and unit.explanation != form.cleaned_data["explanation"]
    )
    # Save
    try:
        saved = unit.translate(
            user,
            form.cleaned_data["target"],
            form.cleaned_data["state"],
            change_details={"explicit_approval": True}
            if form.cleaned_data["state"] == STATE_APPROVED
            else None,
            request=request,
            add_alternative=add_alternative,
            expected_source_hash=form.cleaned_data["contentsum"],
            expected_state=form.cleaned_data["initial_state"],
        )
    except ValidationError as error:
        form.add_error(None, error)
        show_form_errors(request, form)
        return False
    # Make sure explanation is saved
    if change_explanation:
        saved |= unit.update_explanation(form.cleaned_data["explanation"], user)

    # Warn about applied fixups
    if unit.fixups:
        display_fixups(request, unit.fixups)

    # No change edit - should we skip to next entry
    if not saved:
        revert_rate_limit("translate", request)
        return True

    # Auto subscribe user
    if not profile.all_languages:
        language = unit.translation.language
        profile.languages.add(language)
        messages.info(
            request,
            gettext(
                "Added %(language)s to your translated languages. "
                "You can adjust them in the settings."
            )
            % {"language": language},
        )
    if profile.watch_on_contribution(project):
        messages.info(
            request,
            gettext(
                "Added %(project)s to your watched projects. "
                "You can adjust this behavior in the settings."
            )
            % {"project": project},
        )

    # Get new set of checks
    oldchecks = unit.updated_old_checks_names
    if oldchecks is None:
        oldchecks = unit.all_checks_names
    newchecks = unit.all_checks_names

    # Did we introduce any new failures?
    if (
        saved
        and form.cleaned_data["state"] >= STATE_TRANSLATED
        and (
            # Any new checks?
            newchecks > oldchecks
            or
            # Any enforced check?
            (
                component.effective_enforced_checks
                and newchecks & set(component.effective_enforced_checks)
            )
        )
    ):
        # Show message to user
        messages.error(
            request,
            format_newly_failing_checks_message(newchecks),
        )
        # Stay on same entry
        return False

    return not add_alternative


@session_ratelimit_post("translate", logout_user=False)
def handle_translate(
    request: AuthenticatedHttpRequest, unit, this_unit_url, next_unit_url
):
    """Save translation or suggestion to database and backend."""
    form = TranslationForm(request.user, unit, request.POST)
    if not form.is_valid():
        show_form_errors(request, form)
        return form

    go_next = True

    if "suggest" in request.POST:
        go_next = perform_suggestion(unit, form, request)
    elif not (edit_permission := request.user.has_perm("unit.edit", unit)):
        if request.user.has_perm("meta:unit.flag", unit):
            unit.update_explanation(form.cleaned_data["explanation"], request.user)
        else:
            show_unit_edit_denied(request, edit_permission)
    else:
        go_next = perform_translation(unit, form, request)
        if form.errors:
            return form

    # Redirect to next entry
    if "save-stay" not in request.POST and go_next:
        return HttpResponseRedirect(next_unit_url)
    return HttpResponseRedirect(this_unit_url)


def handle_merge(
    unit: Unit, request: AuthenticatedHttpRequest, next_unit_url: str
) -> HttpResponseRedirect | None:
    """Handle unit merging against the current, locked destination."""
    from weblate.trans.models.source import source_operation  # ruff: ignore[import-outside-top-level]

    with source_operation(unit.translation.component):
        unit = get_object_or_404(Unit.objects.select_for_update(), pk=unit.pk)
        mergeform = MergeForm(request.user, unit, request.POST)
        if not mergeform.is_valid():
            show_form_errors(request, mergeform)
            return None

        merged = mergeform.cleaned_data["merge_unit"]

        edit_permission = request.user.has_perm("unit.edit", unit)
        if not edit_permission:
            show_unit_edit_denied(request, edit_permission)
            return None

        # Store unit
        state = merged.state
        if state == STATE_READONLY or (
            state == STATE_APPROVED
            and (
                not unit.translation.enable_review
                or not request.user.has_perm("unit.review", unit)
            )
        ):
            state = STATE_TRANSLATED
        try:
            unit.translate(request.user, merged.get_target_plurals(), state)
        except TranslationTextTooLongError as error:
            messages.error(request, error.messages[0])
            return None
        # Redirect to next entry
        return HttpResponseRedirect(next_unit_url)


def handle_revert(
    unit: Unit, request: AuthenticatedHttpRequest, next_unit_url: str
) -> HttpResponseRedirect | None:
    from weblate.trans.models.source import source_operation  # ruff: ignore[import-outside-top-level]

    with source_operation(unit.translation.component):
        unit = get_object_or_404(Unit.objects.select_for_update(), pk=unit.pk)
        revertform = RevertForm(unit, request.POST)
        if not revertform.is_valid():
            show_form_errors(request, revertform)
            return None

        change = revertform.cleaned_data["revert_change"]

        edit_permission = request.user.has_perm("unit.edit", unit)
        if not edit_permission:
            show_unit_edit_denied(request, edit_permission)
            return None

        if not change.revert(
            request.user, change_action=ActionEvents.REVERT, request=request
        ):
            messages.error(request, gettext("Could not revert the selected change."))
            return None
        # Redirect to next entry
        return HttpResponseRedirect(next_unit_url)


def check_suggest_permissions(
    request: AuthenticatedHttpRequest, mode, unit, suggestion
) -> bool:
    """Check permission for suggestion handling."""
    user = request.user
    if mode in {"accept", "accept_edit", "accept_approve"}:
        accept_permission = user.has_perm("suggestion.accept", unit)
        if not accept_permission:
            messages.error(
                request,
                getattr(accept_permission, "reason", "")
                or gettext("You do not have permission to accept suggestions."),
            )
            return False
        if mode == "accept_approve" and not (
            review_permission := user.has_perm("unit.review", unit)
        ):
            messages.error(
                request,
                getattr(review_permission, "reason", "")
                or gettext("You do not have permission to approve translations."),
            )
            return False
    elif mode in {"delete", "spam"}:
        if not user.has_perm("suggestion.delete", suggestion):
            messages.error(
                request, gettext("You do not have privilege to delete suggestions!")
            )
            return False
    elif mode in {"upvote", "downvote"} and not (
        vote_permission := user.has_perm("suggestion.vote", unit)
    ):
        reason = (
            vote_permission.reason
            if isinstance(vote_permission, PermissionResult)
            else ""
        )
        messages.error(
            request,
            reason or gettext("You do not have permission to vote for suggestions."),
        )
        return False
    return True


def perform_suggestion_action(
    request: AuthenticatedHttpRequest, unit: Unit
) -> str | None:
    """Apply the suggestion action requested in POST data."""
    # Parse suggestion ID
    mode = next((param for param in SUGGESTION_ACTIONS if param in request.POST), None)
    if mode is None:
        messages.error(request, gettext("Invalid suggestion!"))
        return None

    # Fetch suggestion
    try:
        suggestion = Suggestion.objects.get(pk=int(request.POST[mode]), unit=unit)
    except (Suggestion.DoesNotExist, ValueError):
        messages.error(request, gettext("Invalid suggestion!"))
        return None

    # Permissions check
    if not check_suggest_permissions(request, mode, unit, suggestion):
        return None

    # Perform operation
    if mode in {"accept", "accept_edit", "accept_approve"}:
        try:
            suggestion.accept(
                request,
                state=STATE_APPROVED if mode == "accept_approve" else STATE_TRANSLATED,
            )
        except TranslationTextTooLongError as error:
            messages.error(request, error.messages[0])
            return None
    elif mode in {"delete", "spam"}:
        rejection_reason = request.POST.get("rejection", "")
        if len(rejection_reason) > SUGGESTION_REJECTION_REASON_LENGTH:
            messages.error(request, gettext("Rejection reason is too long!"))
            return None
        suggestion.delete_log(
            request.user,
            is_spam=mode == "spam",
            rejection_reason=rejection_reason,
            old=unit.target,
        )
    elif mode == "upvote":
        suggestion.add_vote(request, Vote.POSITIVE)
    elif mode == "downvote":
        suggestion.add_vote(request, Vote.NEGATIVE)

    return mode


def handle_suggestions(
    request: AuthenticatedHttpRequest, unit, this_unit_url, next_unit_url
):
    """Handle suggestion deleting/accepting in the full editor."""
    mode = perform_suggestion_action(request, unit)
    if mode in {"accept", "accept_approve", "upvote"}:
        return HttpResponseRedirect(next_unit_url)
    return HttpResponseRedirect(this_unit_url)


def handle_component_shift_notice(
    request: AuthenticatedHttpRequest, unit_set, search_result, unit
) -> None:
    """Show a warning when sequential navigation moves to another component."""
    last_viewed_unit_id = search_result.get("last_viewed_unit_id")
    if last_viewed_unit_id:
        try:
            previous_unit = unit_set.get(pk=last_viewed_unit_id)
        except Unit.DoesNotExist:
            previous_unit = None
        if (
            previous_unit is not None
            and unit.translation.component != previous_unit.translation.component
        ):
            messages.warning(
                request,
                gettext("You have shifted from %(previous)s to %(current)s.")
                % {
                    "previous": previous_unit.translation.full_slug,
                    "current": unit.translation.full_slug,
                },
            )

    search_result["last_viewed_unit_id"] = unit.id
    session_key = search_result.get("key")
    if not session_key:
        return
    session_result = SearchNavigation.get_session_data(request.session, session_key)
    if session_result is None:
        session_result = cast("SearchResult", {})
    session_result["last_viewed_unit_id"] = unit.id
    SearchNavigation.refresh_session(request.session, session_key, session_result)


def get_addable_glossaries(unit, user):
    """Return visible and addable glossaries for the unit."""
    if unit.translation.component.hide_glossary_matches:
        return [], []

    glossaries = list(
        unit.translation.get_glossaries().filter(
            component__source_language=unit.effective_source_language
        )
    )
    if not user.has_perm("glossary.add", unit.translation.component.project):
        return glossaries, []

    addable_ids = [
        glossary.pk
        for glossary in glossaries
        if glossary.component.manage_units and user.has_perm("unit.add", glossary)
    ]
    return glossaries, addable_ids


def get_addterm_glossaries(addable_ids):
    """Return glossary queryset for the add-term form."""
    return (
        Translation.objects.filter(pk__in=addable_ids, component__manage_units=True)
        .prefetch()
        .order()
    )


def prepare_glossary_terms(units: list[Unit], *, full: bool = False) -> None:
    """Prepare glossary matches using each unit's owning project."""
    units_by_project: dict[int, list[Unit]] = {}
    for unit in units:
        unit.glossary_terms = []
        component = unit.translation.component
        if not component.hide_glossary_matches:
            units_by_project.setdefault(component.project_id, []).append(unit)

    for project_units in units_by_project.values():
        if project_units[0].translation.component.project.glossaries:
            fetch_glossary_terms(project_units, full=full)


def get_translate_unit(
    request: AuthenticatedHttpRequest,
    obj: _SearchBase,
    navigation_project: Project | None,
    unit_set: UnitQuerySet,
) -> HttpResponse | TranslateUnitResult:
    """Resolve search results and current unit for the translate view."""
    navigation = SearchNavigation(obj, navigation_project, unit_set, request)
    if (
        request.method == "GET"
        and request.GET.get("refresh") == "1"
        and navigation.form_valid
    ):
        return navigation.refresh_results(page_size=1)
    if request.method == "POST":
        payload = request.GET if "merge" in request.POST else request.POST
        checksum_units = get_checksum_unit_set(unit_set)
        if (
            not payload.get("unit_id")
            and (cached_id := navigation.get_legacy_post_unit_id()) is not None
        ):
            checksum_units = checksum_units.filter(pk=cached_id)
        checksum_form = ChecksumForm(checksum_units, payload, require_unique=True)
        if not checksum_form.is_valid():
            show_form_errors(request, checksum_form)
            return redirect(obj)
        unit = checksum_form.cleaned_data["unit"]
        search_data = navigation.post_unit(unit)
        if search_data is None:
            return redirect(obj)
        post_result, post_count = search_data
        return TranslateUnitResult(post_result, post_count, post_result["offset"], unit)

    use_fast_search = request.method == "GET" and not request.GET.get("checksum")
    if use_fast_search:
        search_result = navigation.page(include_count=True, page_size=1)
    else:
        search_result = navigation.search()

    # Handle redirects
    if isinstance(search_result, HttpResponse):
        return search_result

    # Get number of results
    num_results = (
        cast("int", search_result["total"])
        if use_fast_search
        else len(search_result["ids"])
    )

    # Search offset
    offset = search_result["offset"]

    # Checksum unit access
    payload = request.GET or request.POST
    if payload.get("checksum"):
        checksum_form = ChecksumForm(get_checksum_unit_set(unit_set), payload)
        if checksum_form.is_valid():
            unit = checksum_form.cleaned_data["unit"]
            try:
                offset = search_result["ids"].index(unit.id) + 1
            except ValueError:
                offset = 0
        else:
            offset = 0
        if not offset:
            messages.warning(request, gettext("No strings found!"))
            return redirect(obj)
    else:
        # Check boundaries
        if not 0 < offset <= num_results:
            messages.info(request, gettext("The translation has come to an end."))
            # Delete search
            if search_result["key"] in request.session:
                del request.session[search_result["key"]]
            return redirect(obj)

        # Grab actual unit
        try:
            unit_id = search_result["ids"][0 if use_fast_search else offset - 1]
            unit = unit_set.get(pk=unit_id)
        except Unit.DoesNotExist:
            # Can happen when using SID for other translation
            messages.error(request, gettext("Invalid search string!"))
            return redirect(obj)

    return TranslateUnitResult(search_result, num_results, offset, unit)


def get_editor_contributors(
    unit: Unit, viewer: User
) -> tuple[User | None, User | None]:
    if not can_view_contributor(viewer, unit):
        return None, None

    target_actions = ACTIONS_EDIT_TARGET | ACTIONS_FILE_TARGET
    if unit.is_source:
        target_actions.add(ActionEvents.SOURCE_CHANGE)
    history = unit.change_set.order_by("-timestamp", "-pk")
    edited = Q(action__in=target_actions) & ~Q(old=F("target"))
    # NEW_UNIT snapshots the initial target in both old and target.
    created_with_text = Q(action=ActionEvents.NEW_UNIT) & ~Q(
        target__regex=rf"^({PLURAL_SEPARATOR})*$"
    )
    edit = (
        history.filter(edited | created_with_text)
        .select_related("author")
        .only("unit_id", "author")
        .first()
    )
    translator = edit.author if edit else None
    if not unit.approved:
        return translator, None

    # The latest target or state transition bounds the current approval,
    # even when a file import restores previously approved text.
    state_actions = target_actions | {
        ActionEvents.SOURCE_CHANGE,
        ActionEvents.ENFORCED_CHECK,
    }
    changed_state = Q(
        action__in=state_actions, details__has_keys=["state", "old_state"]
    ) & ~Q(details__state=F("details__old_state"))
    legacy_approval = Q(action=ActionEvents.APPROVE) & ~Q(details__has_key="old_state")
    revision = (
        history.filter(edited | changed_state | legacy_approval | created_with_text)
        .select_related("user")
        .only("unit_id", "user", "action", "details", "target")
        .first()
    )
    if (
        revision is None
        or revision.target != unit.target
        or revision.action not in ACTIONS_EDIT_TARGET
    ):
        return translator, None

    if revision.action == ActionEvents.APPROVE or (
        revision.details.get("state") == STATE_APPROVED
        and (
            revision.action == ActionEvents.NEW_UNIT
            or revision.details.get("old_state", STATE_APPROVED) != STATE_APPROVED
            or revision.details.get("explicit_approval") is True
        )
    ):
        return translator, revision.user
    return translator, None


def get_unit_tools(unit: Unit, user: User) -> dict[str, list[UnitFlagAction] | bool]:
    actions = unit.get_flag_actions(user)
    can_delete = bool(user.has_perm("unit.delete", unit))
    return {
        "actions": actions,
        "source_actions": [action for action in actions if action.scope == "source"],
        "translation_actions": [
            action for action in actions if action.scope == "translation"
        ],
        "can_delete": can_delete,
        "can_delete_source": can_delete and unit.is_source,
        "can_delete_translation": can_delete and not unit.is_source,
    }


@transaction.atomic
def translate(request: AuthenticatedHttpRequest, path: list[str]) -> HttpResponse:
    """Translate, suggest and search view."""
    obj, unit_set, context = parse_path_units(
        request,
        path,
        (Translation, ProjectLanguage, CategoryLanguage, WorkspaceLanguage),
        scope=UnitScope.EFFECTIVE,
    )

    user = request.user

    search_data = get_translate_unit(request, obj, context.get("project"), unit_set)
    if isinstance(search_data, HttpResponse):
        return search_data
    search_result = search_data.search_result
    num_results = search_data.num_results
    offset = search_data.offset
    unit = search_data.unit
    unit_project = unit.translation.component.project

    handle_component_shift_notice(request, unit_set, search_result, unit)

    # Some URLs we will most likely use
    base_unit_url = f"{obj.get_translate_url()}?{search_result['url']}&offset="
    this_unit_url = base_unit_url + str(offset)
    next_unit_url = base_unit_url + str(offset + 1)

    response = None

    if request.method == "POST" and "revert" in request.POST:
        response = handle_revert(unit, request, this_unit_url)

    elif request.method == "POST" and "merge" not in request.POST:
        if not set(SUGGESTION_ACTIONS).isdisjoint(request.POST):
            # Handle accepting/deleting suggestions
            response = handle_suggestions(request, unit, this_unit_url, next_unit_url)
        else:
            # Handle translation
            response = handle_translate(request, unit, this_unit_url, next_unit_url)

    # Handle translation merging
    elif "merge" in request.POST:
        response = handle_merge(unit, request, next_unit_url)

    # Keep submitted text when validation fails, including after cache recovery.
    form = None
    if isinstance(response, TranslationForm):
        form = response
        # The current source is shown, but the target still contains the draft.
        # Preserve its translationsum and initial_state so retrying cannot
        # bypass a conflict.
        form_data = request.POST.copy()
        for name in ("unit_id", "checksum", "contentsum"):
            form_data[name] = form.initial[name]
        form.data = form_data
        response = None

    # Pass possible redirect further
    if response is not None:
        return response

    # Show secondary languages for signed in users
    secondary = unit.get_secondary_units(user) if user.is_authenticated else None

    # Prepare form
    if form is None:
        form = TranslationForm(user, unit)

    screenshot_form = None
    if user.has_perm("screenshot.add", unit.translation):
        screenshot_form = ScreenshotForm(
            unit.translation.component,
            user,
            initial={"translation": unit.translation},
        )

    glossaries, addable_glossary_ids = get_addable_glossaries(unit, user)
    addterm_form = None
    if addable_glossary_ids:
        addterm_form = TermForm(
            unit,
            user,
            glossaries=get_addterm_glossaries(addable_glossary_ids),
            filter_permissions=False,
        )
    prepare_glossary_terms([unit], full=True)
    last_translator, last_approver = get_editor_contributors(unit, user)

    return render(
        request,
        "translate.html",
        {
            "path_object": obj,
            "this_unit_url": this_unit_url,
            "first_unit_url": f"{base_unit_url}1",
            "last_unit_url": base_unit_url + str(num_results),
            "next_section_url": base_unit_url
            + str(offset + user.profile.nearby_strings),
            "prev_section_url": base_unit_url
            + str(max(1, offset - user.profile.nearby_strings)),
            "next_unit_url": next_unit_url,
            "prev_unit_url": base_unit_url + str(offset - 1),
            "object": obj,
            "project": context.get("project"),
            "unit_project": unit_project,
            "component": obj.component if isinstance(obj, Translation) else None,
            "unit": unit,
            "last_translator": last_translator,
            "last_approver": last_approver,
            "nearby": unit.nearby(user.profile.nearby_strings),
            "nearby_keys": unit.nearby_keys(user.profile.nearby_strings),
            "can_go_next_section": offset + user.profile.nearby_strings <= num_results,
            "others": (
                get_other_units(user, unit) if user.is_authenticated else {"total": 0}
            ),
            "search_url": search_result["url"],
            "query_params": QueryDict(search_result["url"]),
            "search_query": search_result["query"],
            "offset": offset,
            "filter_count": num_results,
            "filter_pos": offset,
            "form": form,
            "comment_form": CommentForm(
                unit.translation,
                initial={"scope": "global" if unit.is_source else "translation"},
            ),
            "context_form": ContextForm(
                instance=unit.source_unit, user=user, include_flags=False
            ),
            "source_edit_form": SourceEditForm(unit, user)
            if user.has_perm("meta:unit.edit_source", unit)
            else None,
            "flags_form": UnitFlagsForm(unit=unit, user=user),
            "unit_tools": get_unit_tools(unit, user),
            "search_form": search_result["form"].reset_offset(),
            "can_refresh_search": True,
            "secondary": secondary,
            "locked": unit.translation.component.locked,
            "glossary": get_glossary_terms(unit, full=True),
            "glossaries": glossaries,
            "addterm_form": addterm_form,
            "proposal_glossaries": [
                glossary for glossary in glossaries if can_propose_term(user, glossary)
            ],
            "last_changes": unit.change_set.prefetch().recent(skip_preload="unit"),
            "other_languages_count": max(unit.source_unit.unit_set.count() - 1, 0),
            "screenshots": (unit.source_unit.screenshots.all() | unit.screenshots.all())
            .distinct()
            .order(),
            "display_checks": list(get_display_checks(unit)),
            "comments_to_check": unit.unresolved_comments,
            "machinery_services": json.dumps(
                [
                    selector
                    for selector, configuration in unit_project.get_machinery_settings().items()
                    if allows_target_language(
                        configuration, unit.translation.language.code
                    )
                ]
            ),
            "new_unit_form": get_new_unit_form(
                unit.translation, user, initial={"variant": unit.pk}
            ),
            "screenshot_form": screenshot_form,
            "translation_file_link": lambda: try_linkify_filename(
                unit.translation.filename,
                unit.translation.filename,
                str(unit.line_number) if unit.line_number is not None else "1",
                unit,
                user,
                is_translation=True,
            ),
        },
    )


@require_POST
@login_required
def auto_translation(request: AuthenticatedHttpRequest, path):
    obj = parse_path(
        request, path, (Translation, Component, Category, ProjectLanguage, Workspace)
    )
    update_locked = False
    translation_id: int | None = None
    component_id: int | None = None
    category_id: int | None = None
    project_id: int | None = None
    language_id: int | None = None
    workspace_id: str | None = None

    match obj:
        case Translation():
            translation = obj
            project = translation.component.project
            autoform = AutoForm(translation.component, request.user, request.POST)
            update_locked = translation.component.locked
            translation_id = translation.id
        case Component():
            component = obj
            project = component.project
            autoform = AutoForm(component, request.user, request.POST)
            update_locked = component.locked
            component_id = component.id
        case Category():
            category = obj
            project = category.project
            autoform = AutoForm(category.project, request.user, request.POST)
            update_locked = category.component_set.filter(locked=True).exists()
            category_id = category.id
        case ProjectLanguage():
            project = obj.project
            autoform = AutoForm(project, request.user, request.POST)
            update_locked = project.locked
            project_id = project.id
            language_id = obj.language.id
        case Workspace():
            autoform = AutoForm(obj, request.user, request.POST)
            update_locked = not (
                Translation.objects.filter_access(request.user)
                .filter(component__project__workspace=obj, component__locked=False)
                .exclude_source()
                .exists()
            )
            workspace_id = str(obj.pk)
        case _:  # pragma: no cover
            msg = "Unsupported object for auto translation"
            raise PermissionDenied(msg)

    permission = request.user.has_perm("translation.auto", obj)
    if not permission:
        reason = getattr(permission, "reason", "")
        if update_locked and reason:
            messages.error(request, reason)
            return redirect(obj)
        raise PermissionDenied

    if update_locked:
        messages.error(
            request,
            gettext(
                "Automatic translation cannot be started because the target is locked."
            ),
        )
        return redirect(obj)

    if not autoform.is_valid():
        show_form_errors(request, autoform)
        return redirect(obj)

    if settings.CELERY_TASK_ALWAYS_EAGER:
        result = auto_translate(
            translation_id=translation_id,
            component_id=component_id,
            category_id=category_id,
            project_id=project_id,
            language_id=language_id,
            workspace_id=workspace_id,
            user_id=request.user.id,
            mode=autoform.cleaned_data["mode"],
            q=autoform.cleaned_data["q"],
            auto_source=autoform.cleaned_data["auto_source"],
            source_component_id=autoform.cleaned_data["component"],
            engines=autoform.cleaned_data["engines"],
            threshold=autoform.cleaned_data["threshold"],
        )
        failed = result.get("_automatic_translation_failed") or result.get("errors")
        result = sanitize_task_result("", result, request.user)
        if failed:
            messages.error(request, result["message"])
        else:
            messages.success(request, result["message"])
        for error in result.get("errors", []):
            messages.error(request, error)
        for warning in result.get("warnings", []):
            messages.warning(request, warning)
    else:
        task = auto_translate.delay(
            translation_id=translation_id,
            component_id=component_id,
            category_id=category_id,
            project_id=project_id,
            language_id=language_id,
            workspace_id=workspace_id,
            user_id=request.user.id,
            mode=autoform.cleaned_data["mode"],
            q=autoform.cleaned_data["q"],
            auto_source=autoform.cleaned_data["auto_source"],
            source_component_id=autoform.cleaned_data["component"],
            engines=autoform.cleaned_data["engines"],
            threshold=autoform.cleaned_data["threshold"],
        )
        store_task_metadata(
            task.id,
            component_id=component_id,
            translation_id=translation_id,
            user_id=request.user.id,
        )
        messages.success(
            request, gettext("Automatic translation in progress"), f"task:{task.id}"
        )

    return redirect(obj)


@login_required
@transaction.atomic
@session_ratelimit_post("comment", logout_user=False)
def comment(request: AuthenticatedHttpRequest, pk):
    """Add new comment."""
    unit = get_object_or_404(Unit.objects.filter_access(request.user), pk=pk)

    if not request.user.has_perm("comment.add", unit.translation):
        raise PermissionDenied

    form = CommentForm(unit.translation, request.POST)

    if form.is_valid():
        text = form.cleaned_data["comment"]
        scope = form.cleaned_data["scope"]
        if scope == "report" and (
            unit.effective_source_unit is None
            or not request.user.has_perm(
                "comment.add", unit.effective_source_unit.translation
            )
        ):
            raise PermissionDenied
        Comment.objects.add(request, unit, text, scope)
        messages.success(request, gettext("Posted new comment"))
    else:
        show_form_errors(request, form)
        messages.error(request, gettext("Could not add comment!"))

    return redirect_next(request.POST.get("next"), unit)


@login_required
@require_POST
@transaction.atomic
def delete_comment(request: AuthenticatedHttpRequest, pk):
    """Delete comment."""
    comment_obj = get_object_or_404(
        Comment.objects.filter(unit__in=Unit.objects.filter_access(request.user)),
        pk=pk,
    )

    if not request.user.has_perm("comment.delete", comment_obj):
        raise PermissionDenied

    fallback_url = comment_obj.unit.get_absolute_url()

    if "spam" in request.POST:
        comment_obj.report_spam()
    comment_obj.delete(user=request.user)
    messages.info(request, gettext("Comment has been deleted."))

    return redirect_next(request.POST.get("next"), fallback_url)


@login_required
@require_POST
@transaction.atomic
def resolve_comment(request: AuthenticatedHttpRequest, pk):
    """Resolve comment."""
    comment_obj = get_object_or_404(
        Comment.objects.filter(unit__in=Unit.objects.filter_access(request.user)),
        pk=pk,
    )

    if not request.user.has_perm("comment.resolve", comment_obj):
        raise PermissionDenied

    fallback_url = comment_obj.unit.get_absolute_url()

    comment_obj.resolve(user=request.user)
    messages.info(request, gettext("Comment has been resolved."))

    return redirect_next(request.POST.get("next"), fallback_url)


def get_zen_unitdata(
    obj,
    navigation_project,
    unit_set,
    request: AuthenticatedHttpRequest,
    *,
    include_count=False,
):
    """Load unit data for zen mode."""
    # Search results
    navigation = SearchNavigation(obj, navigation_project, unit_set, request)
    if request.GET.get("refresh") == "1" and navigation.form_valid:
        return navigation.refresh_results(page_size=ZEN_PAGE_SIZE), None
    if (
        not include_count
        and navigation.can_use_session_snapshot
        and request.headers.get("X-Requested-With") == "XMLHttpRequest"
    ):
        # Appending a different snapshot can duplicate or skip rows already shown.
        cleanup_session(request.session)
        if navigation.get_latest_cached_full_snapshot() is None:
            return HttpResponse(status=409), None
    search_result = navigation.page(
        include_count=include_count, page_size=ZEN_PAGE_SIZE
    )

    # Handle redirects
    if isinstance(search_result, HttpResponse):
        return search_result, None

    units = unit_set.prefetch_full(suggestion_details=True).get_ordered(
        search_result["ids"]
    )
    fill_in_source_translation(units)
    prepare_glossary_terms(units)

    form_actions: dict[int, str] = {}
    suggestion_urls: dict[int, dict[str, str]] = {}

    def get_form_action(unit):
        try:
            return form_actions[unit.translation_id]
        except KeyError:
            form_action = reverse(
                "save_zen",
                kwargs={
                    "path": obj.get_url_path()
                    if isinstance(obj, WorkspaceLanguage)
                    else unit.translation.get_url_path()
                },
            )
            form_actions[unit.translation_id] = form_action
            return form_action

    def get_suggestion_urls(unit):
        try:
            return suggestion_urls[unit.translation_id]
        except KeyError:
            urls = get_zen_suggestion_urls(
                unit, scope=obj if isinstance(obj, WorkspaceLanguage) else None
            )
            suggestion_urls[unit.translation_id] = urls
            return urls

    unitdata = [
        {
            "unit": unit,
            "secondary": (
                unit.get_secondary_units(request.user)
                if request.user.is_authenticated
                and request.user.profile.secondary_in_zen
                else None
            ),
            "form": ZenTranslationForm(
                request.user,
                unit,
                form_action=get_form_action(unit),
            ),
            "suggestion_urls": get_suggestion_urls(unit),
            "offset": search_result["offset"] + pos,
            "glossary": get_glossary_terms(unit),
        }
        for pos, unit in enumerate(units)
    ]

    return search_result, unitdata


def get_zen_suggestion_urls(
    unit: Unit, *, scope: WorkspaceLanguage | None = None
) -> dict[str, str]:
    """Return endpoint URLs used by the Zen suggestions form of a unit."""
    path = (
        scope.get_url_path() if scope is not None else unit.translation.get_url_path()
    )
    return {
        "suggestion_url": reverse("zen_suggestion", kwargs={"path": path}),
        "unit_url": reverse("zen_unit", kwargs={"path": path}),
    }


def zen(request: AuthenticatedHttpRequest, path):
    """Zen mode view."""
    obj, unit_set, context = parse_path_units(
        request,
        path,
        (Translation, ProjectLanguage, CategoryLanguage, WorkspaceLanguage),
        scope=UnitScope.EFFECTIVE,
    )
    navigation_project = context.get("project")

    search_result, unitdata = get_zen_unitdata(
        obj, navigation_project, unit_set, request, include_count=True
    )

    # Handle redirects
    if isinstance(search_result, HttpResponse):
        return search_result

    state_components = (
        navigation_project.component_set.filter_access(request.user).prefetch()
        if navigation_project is not None
        and isinstance(obj, (ProjectLanguage, CategoryLanguage))
        else ()
    )

    return render(
        request,
        "zen.html",
        {
            "object": obj,
            "path_object": obj,
            "project": navigation_project,
            "component": obj.component if isinstance(obj, Translation) else None,
            "state_components": state_components,
            "unitdata": unitdata,
            "search_query": search_result["query"],
            "filter_count": search_result["total"],
            "filter_pos": search_result["offset"],
            "last_section": search_result["last_section"],
            "search_url": search_result["url"],
            "query_params": QueryDict(search_result["url"]),
            "offset": search_result["offset"],
            "search_form": search_result["form"].reset_offset(),
            "can_refresh_search": True,
            "is_zen": True,
        },
    )


def load_zen(request: AuthenticatedHttpRequest, path):
    """Load additional units for zen editor."""
    obj, unit_set, context = parse_path_units(
        request,
        path,
        (Translation, ProjectLanguage, CategoryLanguage, WorkspaceLanguage),
        scope=UnitScope.EFFECTIVE,
    )
    navigation_project = context.get("project")

    search_result, unitdata = get_zen_unitdata(
        obj, navigation_project, unit_set, request
    )

    # Handle redirects
    if isinstance(search_result, HttpResponse):
        return search_result

    return render(
        request,
        "zen-units.html",
        {
            "object": obj,
            "path_object": obj,
            "project": navigation_project,
            "component": obj.component if isinstance(obj, Translation) else None,
            "unitdata": unitdata,
            "search_query": search_result["query"],
            "query_params": QueryDict(search_result["url"]),
            "last_section": search_result["last_section"],
        },
    )


@login_required
@require_POST
@transaction.atomic
def save_zen(request: AuthenticatedHttpRequest, path):
    """Save handler for zen mode."""
    if not check_rate_limit("translate", request):
        messages.error(
            request,
            gettext(
                "Your request was rejected because you have performed too many operations recently."
            )
            + " "
            + gettext("Please try again later."),
        )
        zen_messages, state = collect_zen_messages(request)
        return JsonResponse(
            {"messages": zen_messages, "state": state, "translationsum": ""}
        )

    obj, unit_set, _context = parse_path_units(
        request,
        path,
        (Translation, ProjectLanguage, CategoryLanguage, WorkspaceLanguage),
        scope=UnitScope.EFFECTIVE,
    )

    checksum_form = ChecksumForm(unit_set, request.POST)
    if not checksum_form.is_valid():
        show_form_errors(request, checksum_form)
        return HttpResponseBadRequest("Invalid checksum")

    unit = checksum_form.cleaned_data["unit"]
    translationsum = ""

    form = TranslationForm(request.user, unit, request.POST)
    if not form.is_valid():
        show_form_errors(request, form)
    elif not (edit_permission := request.user.has_perm("unit.edit", unit)):
        if request.user.has_perm("meta:unit.flag", unit):
            unit.update_explanation(form.cleaned_data["explanation"], request.user)
        else:
            show_unit_edit_denied(request, edit_permission)
    else:
        perform_translation(unit, form, request)

        if not form.errors:
            translationsum = hash_to_checksum(unit.get_target_hash())

    zen_messages, state = collect_zen_messages(request)
    response: dict[str, Any] = {
        "messages": zen_messages,
        "state": state,
        "translationsum": translationsum,
        "initial_state": unit.state if translationsum else None,
        "unit_state_class": unit_state_class(unit) if unit else "",
        "unit_state_title": unit_state_title(unit) if unit else "",
    }
    if translationsum and unit.suggestion_set.exists():
        _unit, suggestions_html = render_zen_suggestions(
            request,
            unit_set,
            unit,
            scope=obj if isinstance(obj, WorkspaceLanguage) else None,
        )
        response["suggestions_html"] = suggestions_html
        response["has_suggestions"] = bool(suggestions_html)

    return JsonResponse(data=response)


def collect_zen_messages(request) -> tuple[list[dict[str, str]], str]:
    """Drain message storage into a JSON-serializable list plus overall state."""
    storage = get_messages(request)
    if not storage:
        return [], "success"
    result = [
        {"tags": m.tags, "kind": get_message_kind(m.tags), "text": m.message}
        for m in storage
    ]
    tags = {m.tags for m in storage}
    if "error" in tags:
        state = "danger"
    elif "warning" in tags:
        state = "warning"
    elif "info" in tags:
        state = "info"
    else:
        state = "success"
    return result, state


def render_zen_suggestions(
    request: AuthenticatedHttpRequest,
    unit_set: UnitQuerySet,
    unit: Unit,
    *,
    scope: WorkspaceLanguage | None = None,
) -> tuple[Unit, str]:
    """Render the Zen suggestions block of a unit against its current target."""
    unit = unit_set.prefetch_full(suggestion_details=True).get(pk=unit.pk)
    if not unit.suggestions:
        return unit, ""
    return unit, render_to_string(
        "snippets/zen-suggestions.html",
        {"unit": unit, **get_zen_suggestion_urls(unit, scope=scope)},
        request=request,
    )


def render_zen_unit_response(
    request: AuthenticatedHttpRequest,
    unit_set: UnitQuerySet,
    unit: Unit,
    *,
    mode: str | None = None,
    scope: WorkspaceLanguage | None = None,
    sync_target: bool,
    previous_target_hash: int | None = None,
) -> JsonResponse:
    """Build the JSON payload used to resync a Zen row in place."""
    unit, suggestions_html = render_zen_suggestions(
        request, unit_set, unit, scope=scope
    )
    if previous_target_hash is not None:
        sync_target = sync_target or unit.get_target_hash() != previous_target_hash
    zen_messages, state = collect_zen_messages(request)
    return JsonResponse(
        data={
            "messages": zen_messages,
            "state": state,
            "mode": mode,
            "checksum": unit.checksum,
            "suggestions_html": suggestions_html,
            "has_suggestions": bool(unit.suggestions),
            "unit_state_class": unit_state_class(unit),
            "unit_state_title": unit_state_title(unit),
            "translationsum": hash_to_checksum(unit.get_target_hash()),
            "target": unit.get_target_plurals() if sync_target else None,
            "review": str(unit.state) if sync_target else None,
            "initial_state": unit.state if sync_target else None,
            "fuzzy": unit.fuzzy,
        }
    )


@login_required
@require_POST
@transaction.atomic
def zen_suggestion(request: AuthenticatedHttpRequest, path):
    """Handle a suggestion action from the Zen editor."""
    obj, unit_set, _context = parse_path_units(
        request,
        path,
        (Translation, ProjectLanguage, CategoryLanguage, WorkspaceLanguage),
        scope=UnitScope.EFFECTIVE,
    )

    checksum_form = ChecksumForm(unit_set, request.POST)
    if not checksum_form.is_valid():
        show_form_errors(request, checksum_form)
        return HttpResponseBadRequest("Invalid checksum")

    unit = checksum_form.cleaned_data["unit"]
    target_hash = unit.get_target_hash()
    mode = perform_suggestion_action(request, unit)

    return render_zen_unit_response(
        request,
        unit_set,
        unit,
        mode=mode,
        scope=obj if isinstance(obj, WorkspaceLanguage) else None,
        sync_target=mode in {"accept", "accept_edit", "accept_approve"},
        previous_target_hash=target_hash,
    )


@login_required
def zen_unit(request: AuthenticatedHttpRequest, path):
    """Return the current state of a unit for the Zen editor."""
    obj, unit_set, _context = parse_path_units(
        request,
        path,
        (Translation, ProjectLanguage, CategoryLanguage, WorkspaceLanguage),
        scope=UnitScope.EFFECTIVE,
    )

    checksum_form = ChecksumForm(unit_set, request.GET)
    if not checksum_form.is_valid():
        show_form_errors(request, checksum_form)
        return HttpResponseBadRequest("Invalid checksum")

    return render_zen_unit_response(
        request,
        unit_set,
        checksum_form.cleaned_data["unit"],
        scope=obj if isinstance(obj, WorkspaceLanguage) else None,
        sync_target=True,
    )


@require_POST
@login_required
def new_unit(request: AuthenticatedHttpRequest, path):
    translation = parse_path(request, path, (Translation,))
    if not request.user.has_perm("unit.add", translation):
        raise PermissionDenied

    form = get_new_unit_form(translation, request.user, request.POST)
    if translation.component.is_glossary:
        if form.is_valid():
            try:
                created_unit = translation.add_unit(request, **form.save_kwargs())
            except ValidationError as error:
                form.add_error(None, error)
            except WeblateLockTimeoutError:
                form.add_error(
                    None, gettext("The component is busy. Please try again.")
                )
            else:
                messages.success(request, gettext("New string has been added."))
                return redirect(created_unit)
        source = form.cleaned_data.get("source")
        return render(
            request,
            "glossary/term_form.html",
            {
                "object": translation,
                "form": form,
                "glossary_translation": translation,
                "matches": get_glossary_matches(translation, source) if source else [],
                "can_propose": can_propose_term(request.user, translation),
            },
            status=400,
        )
    if not form.is_valid():
        show_form_errors(request, form)
    else:
        try:
            created_unit = translation.add_unit(request, **form.as_kwargs())
        except WeblateLockTimeoutError:
            messages.error(
                request,
                gettext(
                    "Could not add the string because another background operation is "
                    "in progress. Please try again later."
                ),
            )
            return redirect(translation)
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, message)
            return redirect(translation)
        messages.success(request, gettext("New string has been added."))
        return redirect(created_unit)

    return redirect(translation)


@login_required
@require_POST
def edit_source_unit(request: AuthenticatedHttpRequest, unit_id):
    from weblate.trans.source_edit import edit_source  # ruff: ignore[import-outside-top-level]

    unit = get_object_or_404(Unit.objects.filter_access(request.user), pk=unit_id)
    if not request.user.has_perm("meta:unit.edit_source", unit):
        raise PermissionDenied
    form = SourceEditForm(unit, request.user, request.POST)
    if form.is_valid():
        try:
            edit_source(unit, request.user, **form.cleaned_data)
        except ValidationError as error:
            if hasattr(error, "message_dict"):
                for field, errors in error.message_dict.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, error)
        except WeblateLockTimeoutError:
            form.add_error(None, gettext("The component is busy. Please try again."))
        else:
            cleanup_session(request.session, delete_all=True)
            unit.refresh_from_db()
            messages.success(request, gettext("Source string updated."))
            return redirect(unit)
    return render(
        request,
        "trans/source_edit.html",
        {"unit": unit, "form": form, "object": unit.translation},
        status=400,
    )


@login_required
@require_POST
@transaction.atomic
def delete_unit(request: AuthenticatedHttpRequest, unit_id):
    """Delete unit."""
    unit = get_object_or_404(Unit.objects.filter_access(request.user), pk=unit_id)

    if not request.user.has_perm("unit.delete", unit):
        raise PermissionDenied

    try:
        unit.translation.delete_unit(request, unit)
    except WeblateLockTimeoutError:
        messages.error(request, DELETE_UNIT_LOCKED_MESSAGE)
        return redirect(unit)
    except RepositoryTemplateError as error:
        log_handled_exception("Could not remove the string")
        messages.error(
            request,
            gettext("Could not remove the string: %s") % error.get_message(gettext),
        )
        return redirect(unit)
    except FileParseError as error:
        unit.translation.component.update_import_alerts(delete=False)
        messages.error(request, gettext("Could not remove the string: %s") % error)
        return redirect(unit)
    messages.success(request, gettext("String was removed."))
    # Remove cached search results as we've just removed one of the unit there
    cleanup_session(request.session, delete_all=True)
    return redirect_next(request.POST.get("next"), unit.translation)
