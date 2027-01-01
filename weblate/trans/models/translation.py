# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import codecs
import os
import shutil
import tempfile
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC
from itertools import batched, chain
from pathlib import Path
from time import monotonic
from typing import (
    TYPE_CHECKING,
    BinaryIO,
    Literal,
    NotRequired,
    Self,
    TypedDict,
    cast,
    overload,
)

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError, IntegrityError, models, transaction
from django.db.models import F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.db.models.signals import post_save
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.text import Truncator
from django.utils.translation import gettext, ngettext
from translate.storage.fluent import FluentContentError
from translate.storage.xml_extract.generate import InvalidPOPlaceablesError

from weblate.auth.bots import InternalBot
from weblate.checks.flags import Flags
from weblate.checks.models import CHECKS, Check
from weblate.checks.save import save_failure_fingerprint
from weblate.formats.auto import try_load
from weblate.formats.base import (
    MAX_DECLARED_LANGUAGES,
    TranslationFormat,
    UnitNotFoundError,
    UpdateError,
)
from weblate.formats.helpers import CONTROLCHARS, NamedBytesIO
from weblate.formats.limits import translation_max_size
from weblate.formats.source_edit import clone_for_edit, edit_identity, find_identity
from weblate.lang.models import Language, Plural, validate_language_code
from weblate.trans.actions import ActionEvents
from weblate.trans.checklists import TranslationChecklistMixin
from weblate.trans.defines import FILENAME_LENGTH
from weblate.trans.exceptions import (
    FailedCommitError,
    FileParseError,
    LanguageMismatchError,
    PluralFormsMismatchError,
    is_expected_parse_error,
)
from weblate.trans.file_format_params import (
    GettextLastTranslator,
    GettextReportMsgidBugsTo,
    GettextSetLanguageTeamHeader,
)
from weblate.trans.mixins import CacheKeyMixin, LockMixin, LoggerMixin, URLMixin
from weblate.trans.models.backup import (
    apply_backup_authorship,
    backup_author_context,
)
from weblate.trans.models.change import Change
from weblate.trans.models.pending import PendingUnitChange
from weblate.trans.models.source import (
    current_source_workflows,
    source_operation,
    source_operation_method,
    source_project_gate,
)
from weblate.trans.models.suggestion import Suggestion, SuggestionAddResult
from weblate.trans.models.unit import UNIT_METADATA_UPDATE_FIELDS, Unit, UnitQuerySet
from weblate.trans.propagation import (
    propagation_filter,
    propagation_uses_custom_sources,
)
from weblate.trans.repository_context import repository_changes
from weblate.trans.signals import (
    component_post_update,
    translation_post_remove,
    vcs_pre_commit,
)
from weblate.trans.util import (
    is_plural,
    join_plural,
    sanitize_backend_error_message,
    split_plural,
)
from weblate.trans.validators import (
    MAX_NEW_TEXT_LENGTH,
    TranslationTextTooLongError,
    iter_nested_strings,
    validate_check_flags,
    validate_multivalue_size,
    validate_new_text_length,
    validate_translation_text_length,
)
from weblate.utils import messages
from weblate.utils.change_origin import (
    acting_user_context,
    capture_change_origin,
    get_acting_user,
)
from weblate.utils.errors import log_handled_exception, report_error, report_message
from weblate.utils.files import get_repo_temp_dir
from weblate.utils.html import format_html_join_comma
from weblate.utils.limited_command import MSGMERGE_TIMEOUT
from weblate.utils.regex import regex_match
from weblate.utils.render import render_repository_template
from weblate.utils.site import get_site_url
from weblate.utils.state import (
    STATE_APPROVED,
    STATE_EMPTY,
    STATE_FUZZY,
    STATE_READONLY,
    STATE_TRANSLATED,
)
from weblate.utils.stats import GhostStats, TranslationStats
from weblate.utils.tracing import start_span
from weblate.utils.version import GIT_VERSION

SINGLE_FILE_IMPORT_ALERTS = {"DuplicateString", "ParseError"}

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from contextlib import AbstractContextManager
    from datetime import datetime

    from weblate.auth.models import AuthenticatedHttpRequest, User
    from weblate.formats.base import TranslationUnit
    from weblate.formats.ttkit import TBXUnit
    from weblate.trans.source_snapshot import MissingSourceCache
    from weblate.utils.state import (
        StringState,
    )
    from weblate.workspaces.models import Workspace

    from .component import Component
    from .project import Project

UploadResult = tuple[int, int, int, int]
MAX_SUGGESTION_UPLOAD_UNITS = 20_000


@dataclass
class UploadNotFoundLog:
    """Count unmatched strings without retaining the entire uploaded content."""

    count: int = 0
    strings: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return self.count

    def append(self, source: str) -> None:
        self.count += 1
        if len(self.strings) < 8:
            self.strings.append(source)


def read_translation_upload(fileobj: BinaryIO) -> bytes:
    max_size = min(settings.TRANSLATION_UPLOAD_MAX_SIZE, translation_max_size())
    size = getattr(fileobj, "size", None)
    if size is not None and size > max_size:
        raise ValidationError(gettext("Uploaded translation file is too big."))

    content = fileobj.read(max_size + 1)
    if len(content) > max_size:
        raise ValidationError(gettext("Uploaded translation file is too big."))
    return content


class NewUnitParams(TypedDict):
    context: NotRequired[str]
    source: str | list[str]
    target: NotRequired[str | list[str] | None]
    auto_context: NotRequired[bool]
    extra_flags: NotRequired[str | None]
    explanation: NotRequired[str]
    state: NotRequired[int | None]
    skip_existing: NotRequired[bool]


class NewUnitSaveParams(NewUnitParams):
    glossary_meaning: NotRequired[bool]
    existing_glossary_source: NotRequired[int | None]


class ActiveChangeGroup(TypedDict):
    changes: list[PendingUnitChange]
    units: set[int]


def read_stored_content(pounit: TranslationUnit) -> tuple[object, ...]:
    """Read stored content of a unit which might have been modified."""
    pounit.invalidate_all_caches()
    return pounit.get_stored_content()


def _select_uploaded_merge_units(
    unit_set: UnitQuerySet,
    edits: list[tuple[int, tuple[bool, TranslationUnit]]],
    *,
    overwrite: bool,
) -> tuple[list[Unit | None], dict[int, int]]:
    """Choose one uploaded entry per stored string, favoring exact matches."""
    matches: list[Unit | None] = []
    selected: dict[int, tuple[int, bool]] = {}
    for index, (_, uploaded) in edits:
        try:
            matched = unit_set.get_unit(uploaded)
        except Unit.DoesNotExist:
            matches.append(None)
            continue
        matches.append(matched)
        exact = (
            matched.source == uploaded.source and matched.context == uploaded.context
        ) or getattr(uploaded, "import_id_hash", None) == matched.id_hash
        previous = selected.get(matched.pk)
        if (
            previous is None
            or (exact and not previous[1])
            or (exact == previous[1] and overwrite)
        ):
            selected[matched.pk] = (index, exact)
    return matches, {pk: index for pk, (index, _) in selected.items()}


def normalize_translation_check_flags(check_flags: str, *, needs_readonly: bool) -> str:
    """Normalize auto-managed translation flags while preserving user flags."""
    flags = Flags(check_flags)
    if needs_readonly:
        flags.merge("read-only")
    else:
        flags.remove("read-only")
    return flags.format_for_storage()


class TranslationManager(models.Manager):
    def check_sync(
        self,
        component,
        lang,
        code,
        path,
        *,
        force=False,
        request: AuthenticatedHttpRequest | None = None,
        user: User | None = None,
        change=None,
        preserve_pending_units: bool = False,
    ):
        """Parse translation meta info and updates translation object."""
        translation, _created = component.translation_set.get_or_create(
            language=lang,
            defaults={"filename": path, "language_code": code, "plural": lang.plural},
        )
        if translation.filename != path or translation.language_code != code:
            force = True
            translation.filename = path
            translation.language_code = code
            translation.save(update_fields=["filename", "language_code"])
        force |= translation.sync_readonly_check_flag()
        translation.check_sync(
            force,
            request=request,
            change=change,
            author=user,
            preserve_pending_units=preserve_pending_units,
        )
        return translation


class TranslationQuerySet(models.QuerySet["Translation", "Translation"]):
    def delete(self):
        project_ids = self.values_list("component__project_id", flat=True).distinct()
        with source_project_gate(project_ids, using=self.db):
            return super().delete()

    def prefetch(self, *, defer_huge: bool = True, alerts: bool = True):
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.models import (
            Component,
        )

        component_prefetch: str | models.Prefetch
        component_project: str | models.Prefetch
        category: str | models.Prefetch
        category_project: str | models.Prefetch
        parent_category: str | models.Prefetch
        parent_category_project: str | models.Prefetch
        grandparent_category: str | models.Prefetch
        grandparent_category_project: str | models.Prefetch
        if defer_huge:
            from weblate.trans.models import (  # ruff: ignore[import-outside-top-level]
                Category,
                Project,
            )

            component_prefetch = models.Prefetch(
                "component", queryset=Component.objects.defer_huge()
            )
            component_project = models.Prefetch(
                "component__project", queryset=Project.objects.defer_huge()
            )
            category = models.Prefetch(
                "component__category", queryset=Category.objects.defer_huge()
            )
            category_project = models.Prefetch(
                "component__category__project", queryset=Project.objects.defer_huge()
            )
            parent_category = models.Prefetch(
                "component__category__category",
                queryset=Category.objects.defer_huge(),
            )
            parent_category_project = models.Prefetch(
                "component__category__category__project",
                queryset=Project.objects.defer_huge(),
            )
            grandparent_category = models.Prefetch(
                "component__category__category__category",
                queryset=Category.objects.defer_huge(),
            )
            grandparent_category_project = models.Prefetch(
                "component__category__category__category__project",
                queryset=Project.objects.defer_huge(),
            )
        else:
            component_prefetch = "component"
            component_project = "component__project"
            category = "component__category"
            category_project = "component__category__project"
            parent_category = "component__category__category"
            parent_category_project = "component__category__category__project"
            grandparent_category = "component__category__category__category"
            grandparent_category_project = (
                "component__category__category__category__project"
            )

        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import Workspace

        workspaces = Workspace.objects.with_display_names()
        if defer_huge:
            workspaces = workspaces.defer_huge()
        return self.prefetch_related(
            component_prefetch,
            component_project,
            models.Prefetch("component__project__workspace", queryset=workspaces),
            category,
            category_project,
            parent_category,
            parent_category_project,
            grandparent_category,
            grandparent_category_project,
        ).prefetch_meta(alerts=alerts)

    def prefetch_meta(self, *, alerts: bool = True):
        from weblate.trans.models import (  # ruff: ignore[import-outside-top-level]
            Component,
            Project,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.workspaces.models import (
            Workspace,
        )

        result = self.prefetch_related(
            "language",
            models.Prefetch(
                "component__linked_component",
                queryset=Component.objects.defer_huge(),
            ),
            models.Prefetch(
                "component__linked_component__project",
                queryset=Project.objects.defer_huge(),
            ),
            models.Prefetch(
                "component__linked_component__project__workspace",
                queryset=Workspace.objects.defer_huge(),
            ),
        )
        if alerts:
            result = result.prefetch_related("component__alert_set")
        return result

    def prefetch_plurals(self):
        return self.prefetch_related("language__plural_set")

    def for_workspace(self, workspace: Workspace) -> Self:
        """Select translations owned by or linked into the workspace."""
        return self.filter(
            Q(component__project__workspace=workspace)
            | Q(component__links__workspace=workspace)
        )

    def filter_access(self, user: User):
        """Filter translations by visibility, not by an action permission."""
        result = self
        if user.needs_project_filter:
            result = result.filter(user.get_project_access_query("component__project"))
        if user.needs_component_restrictions_filter:
            result = result.filter(user.get_component_access_query("component"))
        return result

    def filter_permission_scope(self, user: User, permission: str):
        """Filter translations by component and language role scope."""
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.scope import get_permission_scope_query

        query = get_permission_scope_query(
            user, permission, component_path="component", language_path="language_id"
        )
        return self.filter(query)

    def order(self):
        return self.order_by(
            "component__priority",
            "component__project__name",
            "component__name",
            "language__name",
            "language__code",
        )

    def exclude_source(self):
        """
        Exclude source translations.

        Database equivalent of Translation.is_source property.
        """
        return self.exclude(language=F("component__source_language"))

    def with_review(self) -> TranslationQuerySet:
        """Return translations whose effective workflow enables reviews."""
        from weblate.trans.models.workflow import (  # ruff: ignore[import-outside-top-level]
            WorkflowSetting,
        )

        workflow = WorkflowSetting.objects.filter(
            Q(project=None) | Q(project=OuterRef("component__project_id")),
            language=OuterRef("language_id"),
        ).order_by(F("project").desc(nulls_last=True))
        source = Q(language=F("component__source_language"))
        return self.alias(
            workflow_review=Coalesce(
                Subquery(workflow.values("translation_review")[:1]), Value(True)
            )
        ).filter(
            (source & Q(component__project__source_review=True))
            | (~source & Q(component__project__translation_review=True)),
            workflow_review=True,
        )


class Translation(
    models.Model,
    URLMixin,
    LoggerMixin,
    CacheKeyMixin,
    LockMixin,
    TranslationChecklistMixin,
):
    component = models.ForeignKey(
        "trans.Component", on_delete=models.deletion.CASCADE, db_index=False
    )
    language = models.ForeignKey(Language, on_delete=models.deletion.CASCADE)
    plural = models.ForeignKey(Plural, on_delete=models.deletion.CASCADE)
    revision = models.CharField(max_length=200, default="", blank=True)
    filename = models.CharField(max_length=FILENAME_LENGTH)

    language_code = models.CharField(max_length=50, default="", blank=True)

    check_flags = models.TextField(
        verbose_name="Translation flags",
        default="",
        validators=[validate_check_flags],
        blank=True,
    )

    objects = TranslationManager.from_queryset(TranslationQuerySet)()

    remove_permission = "translation.delete"
    settings_permission = "component.edit"

    class Meta:
        required_db_vendor = "postgresql"
        app_label = "trans"
        unique_together = [("component", "language")]  # ruff: ignore[mutable-class-default]
        verbose_name = "translation"
        verbose_name_plural = "translations"

    def __str__(self) -> str:
        return f"{self.component} — {self.language}"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.stats = TranslationStats(self)
        self.addon_commit_files: list[str] = []
        self.reason = ""
        self._invalidate_scheduled = False
        self._completion_recorded = False
        self._suppress_cache_invalidation_depth = 0
        self._stats_delta_requires_full_rebuild = False
        self.update_changes: list[Change] = []
        self.pending_unit_changes: list[PendingUnitChange] = []
        # Strings which could not be propagated everywhere during a batch update
        self.batch_propagation_failures: int = 0
        # Project backup integration
        self.original_id = -1

        self.create_unit_change_action = ActionEvents.NEW_UNIT_REPO
        self.update_unit_change_action = ActionEvents.STRING_REPO_UPDATE

    @property
    def code(self):
        return self.language.code

    def log_hook(
        self,
        level,
        msg,
        *args,
        sensitive: bool = False,
        public_message: str | None = None,
        dependencies: tuple[Component, ...] = (),
    ) -> None:
        has_exception = any(isinstance(arg, BaseException) for arg in args)
        sensitive = sensitive or has_exception
        if (
            sensitive
            and public_message is None
            and (has_exception or level in {"WARNING", "ERROR"})
        ):
            public_message = (
                "An operation reported a warning."
                if level == "WARNING"
                else "An operation failed."
            )
        self.component.store_log(
            self.full_slug,
            msg,
            *args,
            origin_component=self.component,
            sensitive=sensitive,
            public_message=public_message,
            dependencies=dependencies,
        )

    @property
    def project(self) -> Project:
        return self.component.project

    @cached_property
    def is_template(self) -> bool:
        """
        Check whether this is template translation.

        This means that translations should be propagated as sources to others.
        """
        return (
            self.component.has_template() and self.filename == self.component.template
        )

    @cached_property
    def is_source(self) -> bool:
        """
        Check whether this is source strings.

        This means that translations should be propagated as sources to others.
        """
        return self.language_id == self.component.source_language_id

    @cached_property
    def all_flags(self) -> Flags:
        """Return parsed list of flags."""
        return Flags(self.component.all_flags, self.check_flags)

    @cached_property
    def is_readonly(self) -> bool:
        return "read-only" in self.all_flags

    def parse_check_flags(self) -> Flags:
        return Flags(self.check_flags)

    def has_readonly_flag(self) -> bool:
        return "read-only" in self.parse_check_flags()

    def get_flags_without_readonly(self) -> Flags:
        result = self.parse_check_flags()
        result.remove("read-only")
        return result

    def sync_readonly_check_flag(self, *, save: bool = True) -> bool:
        """Synchronize the auto-managed read-only flag."""
        if not (self.is_source or self.is_template):
            return False
        check_flags = normalize_translation_check_flags(
            self.check_flags,
            needs_readonly=self.source_editing_disabled,
        )
        if self.check_flags == check_flags:
            return False
        self.check_flags = check_flags
        self.__dict__.pop("all_flags", None)
        self.__dict__.pop("is_readonly", None)
        if save:
            self.save(update_fields=["check_flags"])
        return True

    def clean(self) -> None:
        """Validate that filename exists and can be opened using translate-toolkit."""
        filename = self.get_filename()
        if filename is None:
            # Should not actually happen
            msg = "Translation without a filename!"
            raise ValidationError(msg)
        if not os.path.exists(filename):
            raise ValidationError(
                gettext(
                    "Filename %s not found in repository! To add new "
                    "translation, add language file into repository."
                )
                % self.filename
            )
        try:
            self.load_store()
        except Exception as error:
            raise ValidationError(
                gettext("Could not parse file %(file)s: %(error)s")
                % {"file": self.filename, "error": str(error)}
            ) from error

    def get_url_path(self) -> tuple[str, ...]:
        return (*self.component.get_url_path(), self.language.code)

    def get_language_team_header(self) -> str:
        return f"{self.language.name} <{get_site_url(self.get_absolute_url())}>"

    def get_widgets_url(self) -> str:
        """Return absolute URL for widgets."""
        return f"{self.component.project.get_widgets_url()}?lang={self.language.code}&component={self.component.pk}"

    def get_share_url(self) -> str:
        """Return absolute URL usable for sharing."""
        return get_site_url(
            reverse(
                "engage",
                kwargs={"path": [self.component.project.slug, "-", self.language.code]},
            )
        )

    def get_translate_url(self) -> str:
        return reverse("translate", kwargs={"path": self.get_url_path()})

    def get_filename(self) -> str | None:
        """Return validated absolute filename."""
        if not self.filename:
            return None
        filename = os.path.join(self.component.full_path, self.filename)

        # Throws an exception in case of error
        return self.component.check_file_is_valid(filename)

    def load_store(self, fileobj=None, force_intermediate=False):
        """Load translate-toolkit storage from disk."""
        # Use intermediate store as template for source translation
        with start_span(op="translation.load_store", name=self.get_filename()):
            if force_intermediate or (self.is_template and self.component.intermediate):
                template = self.component.intermediate_store
            else:
                template = self.component.template_store
            if fileobj is None:
                fileobj = self.get_filename()
                if fileobj is None:
                    msg = "Attempt to parse store without a filename."
                    raise ValueError(msg)
            elif self.is_template:
                template = self.component.load_template_store(
                    NamedBytesIO(fileobj.name, fileobj.read())
                )
                fileobj.seek(0)
            return self.component.file_format_cls(
                fileobj,
                template,
                language_code=self.language_code,
                source_language=self.language_code
                if self.component.has_template()
                else self.component.source_language.code,
                is_template=self.is_template,
                existing_units=self.unit_set.all(),
                file_format_params=self.component.file_format_params,
                repo_temp_dir=self.component.repository.get_repo_temp_dir(create=False),
                file_validator=self.component.check_file_is_valid,
            )

    @cached_property
    def store(self) -> TranslationFormat:
        """Return translate-toolkit storage object for a translation."""
        try:
            return self.load_store()
        except FileParseError:
            raise
        except Exception as exc:
            if not is_expected_parse_error(exc):
                report_error(
                    "Translation parse error",
                    project=self.component.project,
                    print_tb=True,
                )
            self.component.handle_parse_error(exc, self)
            raise

    def pre_process_unit(
        self,
        *,
        dbunits: dict[int, Unit],
        id_hash: int,
        unit: TranslationUnit,
        pos: int,
    ) -> Unit:
        try:
            newunit = dbunits[id_hash]
            is_new = False
        except KeyError:
            newunit = Unit(translation=self, id_hash=id_hash, state=-1)
            newunit.fill_new_unit_cache()
            is_new = True

        newunit.store_unit_attributes(
            unit=unit, pos=pos, created=is_new, id_hash=id_hash
        )
        return newunit

    def units_check_lock(self) -> AbstractContextManager[object]:
        """Hold the check boundary lock once per file instead of per unit."""
        if self.is_source or not (CHECKS.get("inconsistent") or CHECKS.get("reused")):
            return nullcontext()

        from weblate.checks.locks import check_project_read_lock  # ruff: ignore[import-outside-top-level]

        return check_project_read_lock(self.component)

    def update_units_from_store_locked(
        self, *, user: User | None, author: User | None
    ) -> tuple[dict[int, Unit], dict[int, Unit]]:
        """Update units from store while holding the check lock."""
        with self.units_check_lock():
            try:
                return self.update_units_from_store(user=user, author=author)
            except FileParseError as error:
                # Raise it after leaving the lock, its transaction would roll
                # back the parse error change recorded while parsing
                parse_error = error
        raise parse_error

    def update_units_from_store(  # ruff: ignore[complex-structure]
        self, *, user: User | None, author: User | None
    ) -> tuple[dict[int, Unit], dict[int, Unit]]:
        if user is None:
            user = self.component.get_update_user(None)
        store = self.store
        translation_store = None

        try:
            store_units = store.content_units
        except ValueError as error:
            raise FileParseError(str(error)) from error

        self.log_info(
            "processing %s, %s, %d strings",
            self.filename,
            self.reason,
            len(store_units),
        )

        # Store plural
        plural = store.get_plural(self.language)
        if plural != self.plural:
            self.plural = plural
            self.save(update_fields=["plural"])

        # Select all current units for update
        dbunits = {
            unit.id_hash: unit
            for unit in self.unit_set.prefetch_bulk().select_for_update()
        }
        pending_identities = {
            store.get_unit_class(store.file_format_params).calculate_id_hash(
                store.has_template or store.is_template, disk["source"], disk["context"]
            ): unit
            for unit in dbunits.values()
            if (disk := unit.details.get("disk_identity")) is not None
        }
        updated: dict[int, Unit] = {}
        duplicates: list[Unit] = []
        metadata_updates: dict[int, Unit] = {}

        # Process based on intermediate store if available
        if self.component.intermediate:
            translation_store = store
            store = self.load_store(force_intermediate=True)
            try:
                store_units = store.content_units
            except ValueError as error:
                raise FileParseError(str(error)) from error

        for pos, unit in enumerate(store_units):
            # Use translation store if exists and if it contains the string
            if translation_store is not None:
                try:
                    translated_unit, created = translation_store.find_unit(
                        unit.context, unit.source
                    )
                except UnitNotFoundError:
                    pass
                else:
                    if translated_unit and not created:
                        unit = translated_unit
                    else:
                        # Patch unit to have matching source
                        unit.source = translated_unit.source
            if self.component.has_template() and self.component.key_filter:
                try:
                    key_filter_match = regex_match(
                        self.component.key_filter_re, unit.context
                    )
                except TimeoutError:
                    report_error(
                        "Component key filter regex timed out",
                        project=self.component.project,
                    )
                    self.component.log_warning(
                        "key filter regex timed out, skipping: %s (%s)",
                        unit.context,
                        repr(unit.source),
                    )
                    continue
                if key_filter_match is None:
                    # This is where the key filtering take place
                    self.log_info(
                        "Doesn't match with key_filter, skipping: %s (%s)",
                        unit.context,
                        repr(unit.source),
                    )
                    continue

            try:
                id_hash = unit.id_hash
            except Exception as error:
                self.component.handle_parse_error(error, self)

            if id_hash in pending_identities:
                preserved = pending_identities[id_hash]
                updated[preserved.id_hash] = preserved
                continue

            # Check for possible duplicate units
            if id_hash in updated:
                newunit = updated[id_hash]
                self.log_warning(
                    "duplicate string to translate: %s (%s)",
                    newunit,
                    repr(newunit.source),
                )
                duplicates.append(newunit)
                continue

            # Collect source strings
            newunit = self.pre_process_unit(
                dbunits=dbunits,
                id_hash=id_hash,
                unit=unit,
                pos=pos + 1,
            )

            # Store current unit ID
            updated[id_hash] = newunit

        # Create source strings
        if not self.is_source and not self.component.template:
            with start_span(op="component.bulk_create_source", name=self.full_slug):
                self.component.bulk_create_sources(
                    [
                        newunit.unit_attributes
                        for newunit in updated.values()
                        if newunit.unit_attributes is not None
                    ],
                    create_unit_change_action=self.create_unit_change_action,
                    user=author or user,
                )

        # Resolve new units' dependency sources together before saving the batch.
        self.prefetch_new_unit_parents(updated.values())

        # Create/update translations
        for newunit in updated.values():
            if "disk_identity" in newunit.details:
                continue
            with start_span(
                op="unit.update_from_unit",
                name=f"{self.full_slug}:{newunit.unit_attributes['pos']}",
            ):
                newunit.update_from_unit(
                    user=user,
                    author=author,
                    metadata_updates=metadata_updates,
                )

        if metadata_updates:
            metadata_timestamp = timezone.now()
            for unit in metadata_updates.values():
                unit.last_updated = metadata_timestamp
            using = self._state.db or "default"
            with transaction.atomic(using=using, savepoint=False):
                for batch in batched(metadata_updates.values(), 500):
                    Unit.objects.using(using)._bulk_update_values(  # ruff: ignore[private-member-access]
                        list(batch), UNIT_METADATA_UPDATE_FIELDS
                    )
            update_fields = frozenset(UNIT_METADATA_UPDATE_FIELDS)
            for unit in metadata_updates.values():
                post_save.send(
                    sender=Unit,
                    instance=unit,
                    created=False,
                    raw=False,
                    using=unit._state.db,  # ruff: ignore[private-member-access]
                    update_fields=update_fields,
                )

        # Trigger duplicate alerts
        for newunit in duplicates:
            self.component.trigger_alert(
                "DuplicateString",
                language_code=self.language.code,
                source=newunit.source,
                unit_pk=newunit.pk,
            )

        return dbunits, updated

    def prefetch_new_unit_parents(self, units: Iterable[Unit]) -> None:
        """Preload sources for new units in a single translation import."""
        new_units = [unit for unit in units if unit.pk is None]
        if not new_units or not self.has_custom_source:
            return
        parent_translation = self.effective_source_translation
        parents = (
            {
                parent.id_hash: parent
                for parent in parent_translation.unit_set.filter(
                    id_hash__in=[unit.id_hash for unit in new_units]
                )
                .prefetch()
                .prefetch_source()
            }
            if parent_translation is not None
            else {}
        )
        missing_sources: MissingSourceCache = {}
        for unit in new_units:
            unit.prefetched_translation_parent = parents.get(unit.id_hash)
            unit.prefetched_missing_sources = missing_sources

    @repository_changes
    @source_operation_method
    def check_sync(
        self,
        force: bool = False,
        request: AuthenticatedHttpRequest | None = None,
        change: int | None = None,
        author: User | None = None,
        preserve_pending_units: bool = False,
    ) -> bool:
        """Check whether database is in sync with git and possibly updates."""
        with start_span(op="translation.check_sync", name=self.full_slug):
            if change is None:
                change = ActionEvents.UPDATE
            user = (
                request.user if request is not None else author
            ) or self.component.get_update_user(request)

            details = {
                "filename": self.filename,
            }
            self.update_changes = []

            # Check if we're not already up to date
            try:
                new_revision = self.get_git_blob_hash()
            except FileNotFoundError:
                self.reason = ""
                return False
            except Exception as exc:
                report_error("Translation parse error", project=self.component.project)
                self.component.handle_parse_error(exc, self)
            if not self.revision:
                self.reason = "new file"
            elif self.revision != new_revision:
                self.reason = "content changed"

                # Include changed filename in the details
                old_parts = self.revision.split(",")
                new_parts = new_revision.split(",")
                if len(old_parts) == len(new_parts):
                    filenames = self.get_hash_filenames()
                    for i, old_part in enumerate(old_parts):
                        if old_part != new_parts[i]:
                            details["filename"] = filenames[i][
                                len(self.component.full_path) :
                            ].lstrip("/")
                            break

            elif force:
                self.reason = "check forced"
            else:
                self.reason = ""
                return False
            details["reason"] = self.reason

            self.component.check_template_valid()

            try:
                dbunits, updated = self.update_units_from_store_locked(
                    user=user, author=author
                )
            except FileParseError as error:
                if not is_expected_parse_error(error):
                    report_error(
                        "Could not parse file on update",
                        project=self.component.project,
                    )
                self.log_warning("skipping update due to parse error: %s", error)
                self.store_update_changes()
                return False

            # Delete stale units
            stale = set(dbunits) - set(updated)
            stale -= {
                key for key, unit in dbunits.items() if "disk_identity" in unit.details
            }
            if stale and preserve_pending_units:
                stale -= set(
                    PendingUnitChange.objects.for_translation(self, apply_filters=False)
                    .filter(add_unit=True, unit__id_hash__in=stale)
                    .values_list("unit__id_hash", flat=True)
                )
            if stale:
                self.log_info("deleting %d stale strings", len(stale))
                self.unit_set.filter(id_hash__in=stale).delete()
                self.component.needs_cleanup = True

            # We should also do cleanup on source strings tracking objects

            # Update revision and stats
            self.store_hash(parsed=True)

            # Store change entry
            self.update_changes.append(
                Change(
                    translation=self,
                    action=change,
                    user=user,
                    author=author,
                    details=details,
                )
            )

            self.store_update_changes()

            # Invalidate keys cache
            transaction.on_commit(capture_change_origin(self.invalidate_keys))
            self.log_info("updating completed")

        # Use up to date list as prefetch for source
        if self.is_source:
            self.component.preload_sources(updated)

        # Unload the store, this is intentionally in a way that it would break
        # further consumers as no further consumer is expected after this and
        # we do not want to parse the file again.
        self.__dict__["store"] = None
        if (
            not self.component.batch_checks
            and self.component.project.translation_parent_language_ids
        ):
            from weblate.trans.models.source import reconcile_component_parents  # ruff: ignore[import-outside-top-level]

            reconcile_component_parents(self.component)
        return True

    def store_update_changes(self) -> None:
        # Save change
        Change.objects.bulk_create(self.update_changes, batch_size=500)
        self.update_changes.clear()
        # Save pending unit changes
        PendingUnitChange.objects.bulk_create(self.pending_unit_changes, batch_size=500)
        self.pending_unit_changes.clear()

    def do_update(
        self, request: AuthenticatedHttpRequest | None = None, method: str | None = None
    ):
        return self.component.do_update(request, method=method)

    def do_push(self, request: AuthenticatedHttpRequest | None = None):
        return self.component.do_push(request)

    @staticmethod
    def supports_remove_duplicate_units(component: Component) -> bool:
        return component.file_format_cls.supports_remove_duplicate_units()

    @staticmethod
    def supports_cleanup_unused(component: Component) -> bool:
        return component.has_template() and (
            component.file_format_cls.can_delete_unit
            or component.file_format_cls.cleanup_unused
            != TranslationFormat.cleanup_unused
        )

    @staticmethod
    def supports_remove_obsolete_units(component: Component) -> bool:
        return component.file_format_cls.supports_remove_obsolete_units

    def _do_file_cleanup(
        self,
        request: AuthenticatedHttpRequest | None,
        operation: Callable[[TranslationFormat], list[str] | None],
        no_changes_message: str,
    ) -> bool:
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import (
            get_anonymous,
        )

        if not self.filename:
            messages.info(request, no_changes_message)
            return False

        user = get_acting_user() or (request.user if request else None)
        if user is None:
            user = get_anonymous()

        component = self.component
        with component.repository.lock:
            store = self.store
            extra_files = operation(store)
            if extra_files is None:
                messages.info(request, no_changes_message)
                return False

            previous_revision = component.repository.last_revision
            self.addon_commit_files.extend(extra_files)
            store.save()
            self.drop_store_cache()
            self.git_commit(
                user,
                user.get_author_name(),
                store_hash=False,
                log_author=user,
            )
            reparsed = self.handle_store_change(
                request, user, previous_revision, preserve_pending_units=True
            )
            if not self.is_source:
                if reparsed:
                    self.update_single_file_import_alerts()
                elif "ParseError" in component.alerts_trigger:
                    self.update_single_file_import_alerts({"ParseError"})
                else:
                    component.alerts_trigger = {}
        return True

    def _is_current_import_alert_occurrence(self, occurrence: dict) -> bool:
        language_code = occurrence.get("language_code")
        if language_code is not None:
            return language_code == self.language.code
        filename = occurrence.get("filename")
        return filename is not None and filename == self.filename

    def update_single_file_import_alerts(
        self, alert_names: set[str] | None = None
    ) -> None:
        """Refresh import alerts after a single translation file was parsed."""
        # ruff: ignore[import-outside-top-level]
        from weblate.trans.alerts.registry import (
            get_import_alerts,
        )

        if alert_names is None:
            alert_names = SINGLE_FILE_IMPORT_ALERTS
        component = self.component
        for alert_name in get_import_alerts() & alert_names:
            occurrences = component.alerts_trigger.pop(alert_name, [])
            try:
                alert = component.alert_set.get(name=alert_name)
            except ObjectDoesNotExist:
                if occurrences:
                    component.add_alert(alert_name, occurrences=occurrences)
                continue

            existing = alert.details.get("occurrences")
            if not isinstance(existing, list):
                if occurrences:
                    component.add_alert(alert_name, occurrences=occurrences)
                continue

            updated = [
                occurrence
                for occurrence in existing
                if not self._is_current_import_alert_occurrence(occurrence)
            ]
            updated.extend(occurrences)
            if updated:
                component.add_alert(alert_name, occurrences=updated)
            else:
                component.delete_alert(alert_name)
        component.alerts_trigger = {}

    @transaction.atomic
    def do_remove_duplicate_units(
        self, request: AuthenticatedHttpRequest | None = None
    ) -> bool:
        if not self.supports_remove_duplicate_units(self.component):
            messages.info(
                request,
                gettext(
                    "Removing duplicate strings is not supported for this file format."
                ),
            )
            return False
        return self._do_file_cleanup(
            request,
            lambda store: store.remove_duplicate_units(),
            gettext("No duplicate strings were found in the translation file."),
        )

    @transaction.atomic
    def do_cleanup_unused(
        self, request: AuthenticatedHttpRequest | None = None
    ) -> bool:
        if not self.supports_cleanup_unused(self.component):
            messages.info(
                request,
                gettext(
                    "Cleanup of unused strings is not supported for this file format."
                ),
            )
            return False
        return self._do_file_cleanup(
            request,
            lambda store: store.cleanup_unused(),
            gettext("No unused strings were found in the translation file."),
        )

    @transaction.atomic
    def do_remove_obsolete_units(
        self, request: AuthenticatedHttpRequest | None = None
    ) -> bool:
        if not self.supports_remove_obsolete_units(self.component):
            messages.info(
                request,
                gettext(
                    "Removing obsolete strings is not supported for this file format."
                ),
            )
            return False
        return self._do_file_cleanup(
            request,
            lambda store: store.remove_obsolete_units(),
            gettext("No obsolete strings were found in the translation file."),
        )

    def can_push(self) -> bool:
        return self.component.can_push()

    def has_push_configuration(self) -> bool:
        return self.component.has_push_configuration()

    def get_hash_filenames(self) -> list[str]:
        """Return filenames to include in the hash."""
        component = self.component
        filenames = [self.get_filename()]

        if filename := component.get_template_filename():
            # Include template
            filenames.append(filename)

            if filename := component.get_intermediate_filename():
                # Include intermediate language as it might add new strings
                filenames.append(filename)

        return filenames

    def get_git_blob_hash(self) -> str:
        """Return current VCS blob hash for file."""
        get_object_hash = self.component.repository.get_object_hash
        filenames = self.get_hash_filenames()
        hashes = [get_object_hash(filename) for filename in filenames]
        if version := self.component.file_format_cls.parse_version:
            hashes[0] = f"{hashes[0]}:{version}"
        return ",".join(hashes)

    def store_hash(self, *, parsed: bool = False) -> None:
        """Store the current hash without marking legacy pending edits as reparsed."""
        revision = self.get_git_blob_hash()
        version = self.component.file_format_cls.parse_version
        if (
            version
            and not parsed
            and not self.revision.split(",", maxsplit=1)[0].endswith(f":{version}")
        ):
            revision = revision.replace(f":{version}", "", 1)
        self.revision = revision
        self.save(update_fields=["revision"])

    def get_last_author(self):
        """Return last author of change done in Weblate."""
        if not self.stats.last_author:
            return None
        from weblate.auth.models import User  # ruff: ignore[import-outside-top-level]

        return User.objects.get(pk=self.stats.last_author).get_visible_name()

    @transaction.atomic
    def commit_pending(self, reason: str, user: User | None, skip_push: bool = False):
        """Commit any pending changes."""
        if not self.needs_commit():
            return False
        return self.component.commit_pending(reason, user, skip_push=skip_push)

    @transaction.atomic
    @source_operation_method
    def _commit_pending(self, reason: str, user: User | None) -> bool:
        """
        Commit pending translation.

        Assumptions:

        - repository lock is held
        - the source translation needs to be committed first
        - signals and alerts are updated by the caller
        - repository push is handled by the caller
        """
        if not self.filename:
            return self._commit_pending_without_filename()
        return self._commit_pending_with_filename(reason, user)

    def _commit_pending_without_filename(self) -> bool:
        """Discard uncommittable pending changes for missing file translations."""
        pending_changes_qs = PendingUnitChange.objects.for_translation(
            self, apply_filters=True
        )
        pending_changes_count = pending_changes_qs.count()
        report_message(
            "Attempted to commit translation without filename",
            project=self.component.project,
            extra_log=f"translation={self.full_slug}, pending_changes={pending_changes_count}",
        )
        pending_changes = list(pending_changes_qs.values_list("unit_id", flat=True))
        if pending_changes:
            pending_unit_ids = set(pending_changes)
            pending_changes_qs.delete()
            remaining_pending_unit_ids = set(
                PendingUnitChange.objects.filter(
                    unit_id__in=pending_unit_ids
                ).values_list("unit_id", flat=True)
            )
            units_to_clear = pending_unit_ids - remaining_pending_unit_ids
            if units_to_clear:
                Unit.objects.filter(id__in=units_to_clear).clear_disk_state()
            self.log_error(
                "discarding %d pending changes due to missing filename",
                len(pending_unit_ids),
                sensitive=False,
            )
        self.log_error("skipping commit due to missing filename", sensitive=False)
        return False

    def _commit_pending_with_filename(self, reason: str, user: User | None) -> bool:
        """Commit pending changes when translation file exists."""
        try:
            store = self.store
        except FileParseError as error:
            if not is_expected_parse_error(error):
                report_error(
                    "Could not parse file on commit", project=self.component.project
                )
            self.log_error("skipping commit due to error: %s", error)
            return False

        try:
            store.ensure_index()
        except ValueError as error:
            report_error(
                "Could not parse file on commit", project=self.component.project
            )
            self.log_error("skipping commit due to error: %s", error)
            return False

        pending_changes = list(
            PendingUnitChange.objects.for_translation(self, apply_filters=True)
            .select_related("unit__source_unit", "author")
            .order_by("timestamp")
            .select_for_update()
        )

        if not pending_changes:
            return False

        # The query restricts units to this translation. Reuse its relations
        # and component add-on cache for per-unit saves and signals.
        for change in pending_changes:
            change.unit.translation = self

        self.log_info(
            "committing %d pending changes (%s)", len(pending_changes), reason
        )

        all_changes_status = {}
        was_committed = False
        units_to_clear_disk_state = set()  # Track units for disk_state clearing

        failed_identity_units: set[int] = set()
        commit_groups = self._group_changes_by_author(pending_changes)
        for author, changes in commit_groups:
            changes = [
                change
                for change in changes
                if change.unit_id not in failed_identity_units
            ]
            if not changes:
                continue
            with backup_author_context(
                changes[0].backup_author_claim_id,
                self.component.project_id,
                author_id=author.pk,
            ) as claimed_author:
                author = claimed_author or author
                author_name = author.get_author_name()
                timestamp = max(change.timestamp for change in changes)

                # Flush the grouped pending changes for this author
                changes_status, written = self.update_units(
                    changes, store, author_name, recovery_changes=pending_changes
                )
                all_changes_status.update(changes_status)
                failed_identity_units.update(
                    change.unit_id
                    for change in changes
                    if "identity" in change.metadata
                    and not changes_status.get(change.pk, False)
                )

                # Track successful units
                for change in changes:
                    if changes_status.get(change.pk):
                        units_to_clear_disk_state.add(change.unit_id)

                # Commit even when nothing was written now: the file might hold
                # changes from a failed earlier attempt, and add-ons can update
                # their files based on the database state.
                if any(changes_status.values()):
                    was_committed |= self.git_commit(
                        user,
                        author_name,
                        timestamp,
                        skip_push=True,
                        signals=False,
                        update_contributor=written,
                        log_author=author,
                    )

        # Short-circuit when no changes were processed
        if not any(all_changes_status.values()):
            return False

        # A pending change can be deleted from the database:
        # 1. Always, if it has been applied successfully.
        # 2. If it failed to apply, it can be removed only if a newer pending
        #    change targeting the same unit has since been successfully applied.
        # In some cases, a previously failed change may be resolved by a subsequent
        # change to the unit. Failed pending changes are not retried on every commit
        # attempt and hence may be absent from the list of pending changes being
        # currently processed. Hence, we track the latest timestamp up to which
        # changes to a unit have been applied successfully and delete all pending
        # changes for the unit until that timestamp.
        success_times: dict[int, datetime] = {}
        for change in pending_changes:
            if all_changes_status.get(change.pk):
                prev = success_times.get(change.unit_id)
                if prev is None or change.timestamp > prev:
                    success_times[change.unit_id] = change.timestamp

        self.delete_successful_pending_changes(success_times)
        self.clear_committed_disk_states(units_to_clear_disk_state)

        # Update stats (the translated flag might have changed)
        self.invalidate_cache()

        # Make sure template cache is purged upon commit
        self.drop_store_cache()

        return was_committed

    @staticmethod
    def delete_successful_pending_changes(success_times: dict[int, datetime]) -> None:
        """Delete applied pending changes in bounded batches."""
        pending_to_delete = []
        for unit_ids in batched(success_times, 1000):
            for pk, unit_id, timestamp in (
                PendingUnitChange.objects.filter(unit_id__in=unit_ids)
                .values_list("pk", "unit_id", "timestamp")
                .iterator(chunk_size=1000)
            ):
                if timestamp <= success_times[unit_id]:
                    pending_to_delete.append(pk)
                    if len(pending_to_delete) >= 1000:
                        Translation.delete_pending_save_checks(pending_to_delete)
                        PendingUnitChange.objects.filter(
                            pk__in=pending_to_delete
                        ).delete()
                        pending_to_delete.clear()

        if pending_to_delete:
            Translation.delete_pending_save_checks(pending_to_delete)
            PendingUnitChange.objects.filter(pk__in=pending_to_delete).delete()

    @staticmethod
    def delete_pending_save_checks(pending_ids: list[int]) -> None:
        checks = Check.objects.filter(
            name="save_failed", metadata__pending_change_id__in=pending_ids
        )
        unit_ids = list(checks.values_list("unit_id", flat=True))
        if not unit_ids:
            return
        checks.delete()
        for unit in Unit.objects.filter(pk__in=unit_ids).select_related(
            "translation__component__project",
            "source_unit__translation__component__project",
        ):
            unit.source_unit.run_checks()
            unit.translation.invalidate_cache()

    @staticmethod
    def clear_committed_disk_states(units_to_clear_disk_state: set[int]) -> None:
        """Clear disk states for units that no longer have pending changes."""
        units_with_remaining_changes = set()
        for unit_ids in batched(units_to_clear_disk_state, 1000):
            units_with_remaining_changes.update(
                PendingUnitChange.objects.filter(unit_id__in=unit_ids).values_list(
                    "unit_id", flat=True
                )
            )

        units_to_actually_clear = (
            units_to_clear_disk_state - units_with_remaining_changes
        )
        for unit_ids in batched(units_to_actually_clear, 1000):
            Unit.objects.filter(id__in=unit_ids).clear_disk_state()

    @staticmethod
    def _group_changes_by_author(
        pending_changes: list[PendingUnitChange],
    ) -> list[tuple[User, list[PendingUnitChange]]]:
        """
        Organize pending changes into groups where each group represents the set of changes that can be safely committed together.

        Assuming pending_changes is sorted by timestamp in ascending order, the changes are
        grouped according to the following logic:

        1. Maintain active groups per author in a dict ({author_id: {"changes": [...], "units": {...}}})
        2. For each pending change, check if the unit conflicts with ANY active group EXCEPT the change author's own group.
        3. If conflict found: finalize conflicting group(s)
        4. Add change to the author's existing group or create a new one if needed

        Example:
            Consider the following changes were made in chronological order:

            - A1: Author 1 edits Unit A -> Group 1: Author1
            - A2: Author 2 edits Unit A -> Unit A conflicts -> Finalize Group 1, start Group 2: Author2
            - B3: Author 1 edits Unit B -> No conflicts -> Start Group 3: Author1
            - C4: Author 2 edits Unit C -> No conflicts -> Add to Group 2: Author2
            - B5: Author 1 edits Unit B -> conflicts with own change -> Do not break group, Add to Group 3: Author1
            - D6: Author 1 edits Unit D -> No conflicts -> Add to Group 3: Author1

        Result:
            - Commit 1: Author1 [A1]
            - Commit 2: Author2 [A2, C4]
            - Commit 3: Author1 [B3, B5, D6]

        """
        # Separate anonymous claims so a later acceptance can attribute each
        # database history entry without rewriting somebody else's authorship.
        author_map = {
            (change.author.id, change.backup_author_claim_id): change.author
            for change in pending_changes
            if change.author
        }

        active_groups: dict[tuple[int, int | None], ActiveChangeGroup] = {}
        finalized_groups = []

        for change in pending_changes:
            unit_id = change.unit.id
            author_id = (change.author.id, change.backup_author_claim_id)

            conflicting_authors = []
            for other_author_id, group_data in active_groups.items():
                if unit_id in group_data["units"] and author_id != other_author_id:
                    conflicting_authors.append(other_author_id)

            for conflicting_author_id in conflicting_authors:
                group_data = active_groups.pop(conflicting_author_id)
                author = author_map[conflicting_author_id]
                finalized_groups.append((author, group_data["changes"]))

            if author_id in active_groups:
                active_groups[author_id]["changes"].append(change)
                active_groups[author_id]["units"].add(unit_id)
            else:
                active_groups[author_id] = {"changes": [change], "units": {unit_id}}

        for author_id, group_data in active_groups.items():
            author = author_map[author_id]
            finalized_groups.append((author, group_data["changes"]))

        return finalized_groups

    def get_commit_message(self, author: str, template: str, **kwargs):
        """Format commit message based on project configuration."""
        return render_repository_template(
            template,
            setting="delete message",
            translation=self,
            author=author,
            **kwargs,
        )

    def _is_handled_fluent_content_error(self, error: Exception) -> bool:
        return self.component.file_format == "fluent" and isinstance(
            error, FluentContentError
        )

    def _log_unit_update_failure(self, unit: Unit, error: Exception) -> None:
        if self._is_handled_fluent_content_error(error):
            log_handled_exception(
                "Could not update unit",
                extra_log=(
                    f"format=fluent, translation={self.full_slug}, "
                    f"unit={unit.pk}, context={unit.context!r}"
                ),
            )
            return
        report_error(
            "Could not update unit",
            project=self.component.project,
            exception=error,
        )

    @source_operation_method
    def _mark_failed_unit(self, unit: Unit) -> Unit:
        """Demote a failed save and block translations which depend on it."""
        from weblate.trans.models.source import propagate_parent_change  # ruff: ignore[import-outside-top-level]

        current = (
            Unit.objects.select_related("source_unit")
            .select_for_update()
            .get(pk=unit.pk)
        )
        current.translation = self
        if current.translation_parent_blocked:
            unit.state = STATE_READONLY
            unit.original_state = STATE_FUZZY
            Unit.objects.filter(pk=unit.pk).update(
                state=STATE_READONLY, original_state=STATE_FUZZY
            )
        else:
            unit.state = STATE_FUZZY
            Unit.objects.filter(pk=unit.pk).update(state=STATE_FUZZY)
        propagate_parent_change(self, unit.pk)
        return current

    @transaction.atomic
    def _store_failed_unit_update(
        self,
        unit: Unit,
        pending_change: PendingUnitChange,
        error: Exception,
        *,
        blocking: bool = False,
    ) -> None:
        current = self._mark_failed_unit(unit)
        message = self.component.get_parse_error_message(error)
        if pending_change.metadata.get("last_failed") is None:
            actor = pending_change.get_actor()
            # Legacy pending edits may predate actor tracking. Keep their
            # diagnostic without inventing an initiating account.
            if actor is not None:
                unit.change_set.create(
                    action=ActionEvents.SAVE_FAILED,
                    user=actor,
                    author=pending_change.author,
                    target=message,
                )

        check_obj = CHECKS.get("save_failed")
        identity = pending_change.metadata.get("identity")
        if (
            check_obj is not None
            and not check_obj.should_skip(current)
            and pending_change.target == current.target
            and pending_change.explanation == current.explanation
            and pending_change.source_unit_explanation
            == current.source_unit.explanation
            and pending_change.automatically_translated
            == current.automatically_translated
            and (
                identity is None
                or identity == {"source": current.source, "context": current.context}
            )
        ):
            fingerprint = save_failure_fingerprint(current)
            check, created = current.check_set.get_or_create(name="save_failed")
            if created or check.metadata.get("fingerprint") != fingerprint:
                check.dismissed = False
            check.metadata = {
                "error": message,
                "pending_change_id": pending_change.pk,
                "fingerprint": fingerprint,
            }
            check.save(update_fields=["metadata", "dismissed"])
            current.clear_checks_cache()
            current.invalidate_checks_cache()
            unit.clear_checks_cache()
            unit.invalidate_checks_cache()
            current.source_unit.clear_checks_cache()
            current.source_unit.invalidate_checks_cache()
            current.source_unit.run_checks()
            self.invalidate_cache()

        pending_change.metadata.update(
            {
                "last_failed": timezone.now().isoformat(),
                "failed_revision": self.revision,
                "weblate_version": GIT_VERSION,
                "blocking_unit": blocking or "identity" in pending_change.metadata,
            }
        )
        pending_change.save()

    @staticmethod
    def update_pending_store_unit(
        pounit: TranslationUnit, unit: Unit, pending_change: PendingUnitChange
    ) -> None:
        if unit.translation.component.file_format == "tbx" and unit.tbx_terms:
            # TBX alternatives are independent terms, not gettext plurals.
            pounit.set_target(split_plural(pending_change.target))
        elif (
            unit.translation.component.file_format == "tbx"
            and "tbx_terms" not in unit.details
            and not unit.is_plural
        ):
            # Edits queued before the first upgrade reparse only address the
            # first term. Preserve alternatives that were not exposed then.
            pounit.set_target([pending_change.target, *split_plural(pounit.target)[1:]])
        elif unit.is_plural:
            pounit.set_target(unit.get_target_plurals())
        else:
            pounit.set_target(pending_change.target)
        pounit.set_explanation(pending_change.explanation)
        pounit.set_source_explanation(pending_change.source_unit_explanation)

    def find_or_add_pending_store_unit(
        self, store: TranslationFormat, unit: Unit
    ) -> tuple[TranslationUnit, bool]:
        try:
            pounit, add = store.find_unit(unit.context, unit.source)
        except UnitNotFoundError:
            return store.new_unit_from_unit(unit), True
        if add:
            store.add_unit(pounit)
        return pounit, add

    def find_or_restore_pending_store_unit(
        self, store: TranslationFormat, unit: Unit
    ) -> tuple[TranslationUnit, bool, bool]:
        """Find a pending unit, recreating it only for supported local stores."""
        try:
            pounit, add = store.find_unit(unit.context, unit.source)
        except UnitNotFoundError:
            if not (
                self.component.effective_repo_component.is_repo_local
                and self.component.file_format_cls.can_add_unit
                and (
                    not unit.is_plural
                    or self.component.file_format_cls.supports_adding_plural_units()
                )
            ):
                raise
            pounit, add = self.find_or_add_pending_store_unit(store, unit)
            return pounit, add, add
        return pounit, add, False

    def prepare_pending_store_unit(
        self, store: TranslationFormat, unit: Unit, pending_change: PendingUnitChange
    ) -> tuple[TranslationUnit, bool, bool] | None:
        try:
            # A lookup can clone a template unit in preparation for adding it.
            store.validate_pending_target(unit.source, pending_change.target)
            return self.find_or_restore_pending_store_unit(store, unit)
        except InvalidPOPlaceablesError as error:
            self._log_unit_update_failure(unit, error)
            self._store_failed_unit_update(unit, pending_change, error)
        except UnitNotFoundError:
            # Keep changes pending when the unit cannot be restored.
            report_error(
                "String disappeared",
                project=self.component.project,
                skip_error_reporting=True,
            )
            self._store_failed_unit_update(
                unit,
                pending_change,
                UnitNotFoundError("Could not find string in the translation file"),
                blocking=True,
            )
        return None

    @property
    def count_pending_units(self):
        """Count of units with pending changes."""
        qs = PendingUnitChange.objects.for_translation(self, apply_filters=True)
        return qs.distinct("unit_id").count()

    def needs_commit(self) -> bool:
        """Check whether there are some not committed changes."""
        return self.count_pending_units > 0

    def repo_needs_merge(self):
        return self.component.repo_needs_merge()

    def repo_needs_push(self):
        return self.component.repo_needs_push()

    @cached_property
    def filenames(self) -> list[str]:
        if not self.filename:
            return []
        if self.component.file_format_cls.simple_filename:
            return [self.get_filename()]
        return [
            self.component.check_file_is_valid(filename)
            for filename in self.store.get_filenames()
        ]

    def refresh_unit_line_numbers(self) -> None:
        """
        Update stored line numbers from the file that is about to be committed.

        Saving can rewrap an entry, drop filtered units, or shift every following
        entry. Units that were not edited move too. The commit then stores the
        file hash, so a later sync will not parse the file again.
        """
        if not self.filename:
            return
        if not self.component.file_format_cls.supports_line_number:
            return
        # The template cache still describes the file from before this save.
        if self.is_template:
            self.component.drop_template_store_cache()

        try:
            line_numbers: dict[int, int | None] = {}
            for store_unit in self.load_store().content_units:
                # Same first-match rule as import. A duplicate keeps the alert
                # path there and does not get its own database row.
                line_numbers.setdefault(store_unit.id_hash, store_unit.line_number)
        except Exception as error:
            if not is_expected_parse_error(error) and not isinstance(
                error, FileParseError | ValueError
            ):
                raise
            self.log_warning(
                "skipping line number refresh due to parse error: %s", error
            )
            return

        if not line_numbers:
            return

        changed: list[Unit] = []
        for pk, id_hash, current in self.unit_set.filter(
            id_hash__in=line_numbers
        ).values_list("pk", "id_hash", "line_number"):
            new_line = line_numbers[id_hash]
            if current != new_line:
                changed.append(Unit(pk=pk, line_number=new_line))
        if changed:
            Unit.objects.bulk_update(changed, ["line_number"], batch_size=500)

    def git_commit(
        self,
        user: User | None,
        author: str,
        timestamp: datetime | None = None,
        skip_push=False,
        signals=True,
        template: str | None = None,
        store_hash: bool = True,
        *,
        files: list[str] | None = None,
        update_contributor: bool = True,
        log_author: User | None = None,
    ) -> bool:
        """Commit translation to git and return whether a commit was created."""
        repository = self.component.repository
        if template is None:
            template = self.component.effective_commit_message
        with repository.lock:
            # Pre commit hook
            if (
                update_contributor
                and self.filename
                and self.store.update_contributor(author)
            ):
                self.store.save()
            vcs_pre_commit.send(
                sender=self.__class__,
                translation=self,
                author=author,
                store_hash=store_hash,
            )

            if files is None:
                files = self.filenames
            # Contributor headers and pre-commit add-ons can affect line numbers
            if self.filename and repository.needs_commit(files):
                self.refresh_unit_line_numbers()
            # Do actual commit with git lock
            committed = self.component.commit_files(
                template=template,
                author=author,
                timestamp=timestamp,
                skip_push=skip_push,
                signals=signals,
                files=files + self.addon_commit_files,
                extra_context={"translation": self},
                store_hash=store_hash,
            )
            if committed:
                # Task logs are visible without contribution.view_author.
                self.log_info("committed %s", files)
                if user is None:
                    user = InternalBot.COMMIT.get_user()
                attribution = {"user": user, "author": log_author or user}
                apply_backup_authorship(attribution)
                if "backup_author_claim_id" not in attribution:
                    attribution["author"] = user
                self.change_set.create(action=ActionEvents.COMMIT, **attribution)

            # Store updated hash
            if store_hash:
                self.store_hash()
            self.addon_commit_files = []

        return bool(committed)

    def update_pending_identity(
        self,
        store: TranslationFormat,
        unit: Unit,
        pending_change: PendingUnitChange,
        disk: dict[str, str],
        identity_changes: list[PendingUnitChange] | None = None,
    ) -> TranslationUnit:
        # A rejected setter must not leave a partial rename in the live document.
        scratch = clone_for_edit(store)
        try:
            pounit = find_identity(scratch, disk)
        except UnitNotFoundError:
            if pending_change.add_unit:
                pounit = scratch.new_unit_from_unit(unit)
            else:
                # File writes can survive a later transaction or VCS failure.
                # A batch writes its final document, so intermediate identities
                # might never have reached disk. Replay from a matching later
                # snapshot when the database transaction was rolled back.
                for candidate in reversed(identity_changes or [pending_change]):
                    if candidate.pk < pending_change.pk:
                        continue
                    try:
                        pounit = find_identity(scratch, candidate.metadata["identity"])
                    except UnitNotFoundError:
                        continue
                    if (
                        pounit.target == candidate.target
                        and pounit.explanation == candidate.explanation
                    ):
                        break
                else:
                    raise
        edit_identity(scratch, pounit, pending_change.metadata["identity"])
        self.update_pending_store_unit(pounit, unit, pending_change)
        scratch.serialize(scratch.store)
        store.store = scratch.store
        store._invalidate_units()  # ruff: ignore[private-member-access]
        return pounit

    def update_units(  # ruff: ignore[complex-structure]
        self,
        pending_changes: list[PendingUnitChange],
        store: TranslationFormat,
        author_name: str,
        *,
        recovery_changes: list[PendingUnitChange] | None = None,
    ) -> tuple[dict[int, bool], bool]:
        """Return change processing status and whether the backend file was written."""
        changes_status = {}
        updated = False
        # Content of edited units before this batch, compared once the batch
        # is applied so that changes reverted within the batch are not written.
        original_content: dict[int, tuple[TranslationUnit, tuple[object, ...]]] = {}
        disk_identities: dict[int, dict[str, str]] = {}
        failed_identities = set()
        identity_changes: dict[int, list[PendingUnitChange]] = {}
        for change in (
            recovery_changes if recovery_changes is not None else pending_changes
        ):
            if "identity" in change.metadata:
                identity_changes.setdefault(change.unit_id, []).append(change)
        for pending_change in pending_changes:
            unit = pending_change.unit

            # update the unit in memory so that get_target_plurals returns
            # the correct result for this change
            unit.target = pending_change.target

            if "identity" in pending_change.metadata:
                if unit.pk in failed_identities:
                    changes_status[pending_change.pk] = False
                    continue
                unit.details = Unit.objects.values_list("details", flat=True).get(
                    pk=unit.pk
                )
                destination = pending_change.metadata["identity"]
                disk = disk_identities.get(
                    unit.pk, unit.details.get("disk_identity", destination)
                )
                unit.source = destination["source"]
                unit.context = destination["context"]
                try:
                    pounit = self.update_pending_identity(
                        store, unit, pending_change, disk, identity_changes[unit.pk]
                    )
                except Exception as error:
                    self._log_unit_update_failure(unit, error)
                    self._store_failed_unit_update(unit, pending_change, error)
                    failed_identities.add(unit.pk)
                    changes_status[pending_change.pk] = False
                    continue
                disk_identities[unit.pk] = destination
                changes_status[pending_change.pk] = True
                updated = True
            elif pending_change.add_unit:
                pounit, add = self.find_or_add_pending_store_unit(store, unit)
                if not add and not updated and unit.pk not in original_content:
                    original_content[unit.pk] = (pounit, read_stored_content(pounit))
                try:
                    self.update_pending_store_unit(pounit, unit, pending_change)
                except Exception as error:
                    self._log_unit_update_failure(unit, error)
                    self._store_failed_unit_update(unit, pending_change, error)
                    # this should be kept as pending, so that the changes are not lost
                    changes_status[pending_change.pk] = False
                    continue
                # Check if context has changed while adding to storage
                if pounit.context != unit.context:
                    if self.is_source:
                        # Update all matching translations
                        Unit.objects.filter(
                            context=unit.context, translation__component=self.component
                        ).update(context=pounit.context)
                    else:
                        # Update this unit only
                        Unit.objects.filter(pk=unit.pk).update(context=pounit.context)
                    unit.context = pounit.context

                changes_status[pending_change.pk] = True
                updated = updated or add
            else:
                prepared = self.prepare_pending_store_unit(store, unit, pending_change)
                if prepared is None:
                    changes_status[pending_change.pk] = False
                    continue
                pounit, add, already_added = prepared

                # Optionally add unit to translation file.
                # This has be done prior setting target as some formats
                # generate content based on target language.
                if add:
                    if not already_added:
                        store.add_unit(pounit)
                elif not updated and unit.pk not in original_content:
                    original_content[unit.pk] = (pounit, read_stored_content(pounit))

                # Store translations
                try:
                    self.update_pending_store_unit(pounit, unit, pending_change)
                except Exception as error:
                    self._log_unit_update_failure(unit, error)
                    self._store_failed_unit_update(unit, pending_change, error)
                    # this should be kept as pending, so that the changes are not lost
                    changes_status[pending_change.pk] = False
                    continue

                changes_status[pending_change.pk] = True
                updated = updated or add

            # Update fuzzy/approved flag
            pounit.set_state(pending_change.state)

            # Update autotranslated state
            pounit.set_automatically_translated(pending_change.automatically_translated)

            # Update disk state from the file to the unit
            unit.details["disk_state"] = {
                "target": pounit.target,
                "state": pending_change.state,
                "explanation": pounit.explanation,
                "automatically_translated": pending_change.automatically_translated,
            }
            unit.save(update_fields=["details"], only_save=True)

        if not updated:
            if store.can_compare_stored_content:
                updated = self.has_stored_content_changed(original_content)
            else:
                updated = any(changes_status.values())

        # For stores loaded from disk, unsupported state changes still succeed
        # and must be cleared without updating headers or writing the file.
        if not updated:
            return changes_status, False

        # Update po file header
        now = timezone.now()
        if not timezone.is_aware(now):
            now = timezone.make_aware(now, UTC)

        # Prepare headers to update
        headers = {
            "plural_forms": self.plural.plural_form,
            "language": self.language_code,
            "PO_Revision_Date": now.strftime("%Y-%m-%d %H:%M%z"),
        }

        # Optionally store language team with link to website
        if GettextSetLanguageTeamHeader.get_value(self.component.file_format_params):
            headers["language_team"] = self.get_language_team_header()
        if GettextLastTranslator.get_value(self.component.file_format_params):
            headers["last_translator"] = author_name

        # Optionally store email for reporting bugs in source
        if (
            report_source_bugs := self.component.report_source_bugs
        ) and GettextReportMsgidBugsTo.get_value(self.component.file_format_params):
            headers["report_msgid_bugs_to"] = report_source_bugs

        # Update generic headers
        store.update_header(self.component.file_format_params, **headers)

        # save translation changes
        try:
            store.save()
        except Exception as error:
            raise FailedCommitError(
                self.component.get_parse_error_message(error)
            ) from error

        for unit_id, disk_identity in disk_identities.items():
            saved = Unit.objects.get(pk=unit_id)
            saved.details["disk_identity"] = disk_identity
            saved.save(update_fields=["details"], only_save=True, same_content=True)
        return changes_status, True

    @staticmethod
    def has_stored_content_changed(
        original_content: dict[int, tuple[TranslationUnit, tuple[object, ...]]],
    ) -> bool:
        """Check whether any of the units differs from its original content."""
        return any(
            content != read_stored_content(pounit)
            for pounit, content in original_content.values()
        )

    @cached_property
    def workflow_settings(self):
        return self.component.project.project_languages[self.language].workflow_settings

    @property
    def custom_source_language_id(self) -> int | None:
        if self.is_source:
            return None
        workflows = current_source_workflows(
            self.component.project_id, using=self._state.db or "default"
        )
        if workflows is not None:
            language_id = workflows.get(self.language_id)
        else:
            workflow = self.workflow_settings
            language_id = (
                workflow.source_language_id
                if workflow and workflow.project_id
                else None
            )
        return language_id if language_id != self.component.source_language_id else None

    @property
    def has_custom_source(self) -> bool:
        return self.custom_source_language_id is not None

    prefetched_source_translation: Translation | None

    @property
    def effective_source_translation(self) -> Translation | None:
        if (
            "prefetched_source_translation" in self.__dict__
            and current_source_workflows(
                self.component.project_id, using=self._state.db or "default"
            )
            is None
        ):
            return self.prefetched_source_translation
        if language_id := self.custom_source_language_id:
            return self.component.translation_set.filter(
                language_id=language_id
            ).first()
        return self.component.source_translation

    @property
    def effective_source_language(self) -> Language:
        translation = self.effective_source_translation
        if translation is not None:
            return translation.language
        language_id = self.custom_source_language_id
        workflow = self.workflow_settings
        language = workflow.source_language if workflow is not None else None
        if language is not None and language.pk == language_id:
            return language
        return Language.objects.get(pk=language_id)

    @cached_property
    def enable_review(self):
        project = self.component.project
        project_review = (
            project.source_review if self.is_source else project.translation_review
        )
        if not project_review:
            return False
        if self.workflow_settings is not None:
            return self.workflow_settings.translation_review
        return project_review

    @property
    def enable_suggestions(self):
        if self.workflow_settings is not None:
            return self.workflow_settings.enable_suggestions
        return self.component.enable_suggestions

    @property
    def restrict_direct_editing(self) -> bool:
        if self.workflow_settings is not None:
            return self.workflow_settings.restrict_direct_editing
        return False

    @property
    def suggestion_voting(self):
        if self.workflow_settings is not None:
            return self.workflow_settings.suggestion_voting
        return self.component.suggestion_voting

    @property
    def suggestion_autoaccept(self):
        if self.workflow_settings is not None:
            return self.workflow_settings.suggestion_autoaccept
        return self.component.suggestion_autoaccept

    def log_upload_not_found(
        self, not_found_log: UploadNotFoundLog, unit: TranslationUnit
    ) -> None:
        not_found_log.append(unit.source)

    def show_upload_not_found(
        self,
        request: AuthenticatedHttpRequest,
        not_found_log: UploadNotFoundLog,
    ) -> None:
        count = len(not_found_log)

        strings = format_html_join_comma(
            gettext("“{}”"), ((string,) for string in not_found_log.strings)
        )
        if count > len(not_found_log.strings):
            strings = format_html_join_comma("{}", [(strings,), (gettext("…"),)])

        messages.warning(
            request,
            format_html(
                "{} {}",
                ngettext(
                    "Could not find %d string:", "Could not find %d strings:", count
                )
                % count,
                strings,
            ),
        )

    def validate_upload_plural_forms(self, unit: TranslationUnit) -> None:
        target_plural_forms = getattr(unit, "target_plural_forms", ())
        if not target_plural_forms:
            return

        invalid = [form for form in target_plural_forms if form >= self.plural.number]
        if invalid:
            raise FileParseError(
                gettext("Plural form %d in the uploaded file is out of range.")
                % invalid[0]
            )
        missing = set(range(self.plural.number)) - set(target_plural_forms)
        if missing:
            raise FileParseError(
                gettext("Plural form %d in the uploaded file is missing.")
                % min(missing)
            )

    def validate_upload_unit_metadata(self, unit: TranslationUnit) -> None:
        try:
            _ = getattr(unit, "import_id_hash", None)
        except ValueError as error:
            raise FileParseError(str(error)) from error
        self.validate_upload_plural_forms(unit)

    @staticmethod
    def get_upload_text_length_error(unit: TranslationUnit) -> FileParseError:
        return FileParseError(
            gettext("The uploaded file contains a string that is too long: %s")
            % Truncator(unit.context or unit.source).chars(50)
        )

    @staticmethod
    def get_upload_unit_texts(unit: TranslationUnit) -> Iterator[str]:
        """
        Yield text the upload stores for a unit, each value separately.

        Units matched to the component template take the source and context
        from the repository, which is intentionally not limited. Other text,
        such as notes or the previous source, can still come from the
        uploaded file.
        """
        yield from split_plural(unit.target)
        if unit.template is None or unit.parent.is_template:
            yield from split_plural(unit.source)
            yield unit.context
        yield unit.notes
        yield unit.locations
        yield unit.explanation
        yield unit.source_explanation
        yield unit.previous_source
        yield unit.flags.format_for_storage()
        yield from iter_nested_strings(getattr(unit, "tbx_terms", None))

    def get_upload_unit_too_long_texts(self, unit: TranslationUnit) -> set[str]:
        try:
            return {
                text
                for text in self.get_upload_unit_texts(unit)
                if len(text) > MAX_NEW_TEXT_LENGTH
            }
        except ValueError as error:
            # Lazily parsed metadata, such as flags, can be invalid
            raise FileParseError(str(error)) from error

    def validate_upload_unit_text_length(self, unit: TranslationUnit) -> None:
        if self.get_upload_unit_too_long_texts(unit):
            raise self.get_upload_text_length_error(unit)

    def validate_upload_unit_context(
        self, unit: TranslationUnit, validate_context: Callable[[str], None]
    ) -> None:
        key = self.new_unit_key(unit.context, unit.source)
        try:
            validate_context(key)
        except ValidationError as error:
            raise FileParseError(
                gettext("The uploaded file contains an invalid key %(key)s: %(error)s")
                % {
                    "key": Truncator(key).chars(50),
                    "error": "; ".join(error.messages),
                }
            ) from error

    @staticmethod
    def get_stored_unit_texts(unit: Unit) -> set[str]:
        """Return text stored for a unit, which an upload can keep unchanged."""
        return {
            *split_plural(unit.source),
            *split_plural(unit.target),
            unit.context,
            unit.note,
            unit.location,
            unit.explanation,
            unit.source_unit.explanation if unit.source_unit else "",
            unit.previous_source,
            unit.flags,
            # Imported TBX metadata, such as term notes, is stored separately
            *iter_nested_strings(unit.details.get("tbx_terms")),
            *iter_nested_strings(
                unit.source_unit.details.get("tbx_terms") if unit.source_unit else None
            ),
        }

    def validate_upload_text_length(self, store: TranslationFormat) -> None:
        """
        Reject a replacing upload with text that would be stored unvalidated.

        This covers all text stored and served for a unit, as otherwise the
        limit could be avoided by placing the text in a different field.
        Text which the matching unit already stores is accepted, it can come
        from the repository, which is intentionally not limited.
        Merging uploads validate each stored text when storing it instead.
        """
        too_long: list[tuple[TranslationUnit, set[str], int | None]] = []
        for unit in store.content_units:
            if texts := self.get_upload_unit_too_long_texts(unit):
                try:
                    id_hash = unit.id_hash
                except ValueError:
                    id_hash = None
                too_long.append((unit, texts, id_hash))
        if not too_long:
            return
        stored = {
            stored_unit.id_hash: self.get_stored_unit_texts(stored_unit)
            for stored_unit in self.unit_set.filter(
                id_hash__in={id_hash for *_, id_hash in too_long if id_hash is not None}
            ).select_related("source_unit")
        }
        for unit, texts, id_hash in too_long:
            if id_hash is None or not texts <= stored.get(id_hash, set()):
                raise self.get_upload_text_length_error(unit)

    def validate_upload_plural_store(self, store: TranslationFormat) -> None:
        try:
            units = store.content_units
        except ValueError as error:
            raise FileParseError(str(error)) from error

        for unit in units:
            self.validate_upload_unit_metadata(unit)

    @source_operation_method
    def merge_translations(
        self,
        request: AuthenticatedHttpRequest,
        author: User,
        store2: TranslationFormat,
        conflicts: Literal["", "replace-approved", "replace-translated"],
        method: Literal["fuzzy", "approve", "translate"],
        fuzzy: Literal["", "process", "approve"],
        *,
        progress: Callable[[int, int], None] | None = None,
    ):
        """
        Merge translation unit wise.

        Needed for template based translations to add new strings.
        """
        from weblate.checks.tasks import (  # ruff: ignore[import-outside-top-level]
            PROPAGATED_CHECK_REFRESH_BATCH_SIZE,
            coalesce_pending_propagated_check_refreshes,
        )

        skipped = 0
        accepted = 0
        add_fuzzy = method == "fuzzy"
        add_approve = method == "approve"
        not_found_log = UploadNotFoundLog()

        self.validate_upload_plural_store(store2)
        total = len(store2.content_units)

        # Are there any translations to propagate?
        # This is just an optimalization to avoid doing that for every unit.
        candidates = Translation.objects.filter(
            propagation_filter(
                self.component.project, "component__", self.component.name
            ),
            language=self.language,
            component__allow_translation_propagation=True,
        ).exclude(pk=self.pk)
        if not propagation_uses_custom_sources(self.component.project):
            candidates = candidates.filter(
                component__source_language_id=self.component.source_language_id
            )
        propagate = candidates.exists()
        self.component.start_batched_checks()

        unit_set = (
            self.unit_set.prefetch_all_checks().prefetch_source().select_for_update()
        )

        edits = list(enumerate(store2.iterate_merge(fuzzy)))
        matches, selected = _select_uploaded_merge_units(
            unit_set, edits, overwrite=bool(conflicts)
        )

        for batch in batched(edits, PROPAGATED_CHECK_REFRESH_BATCH_SIZE):
            with coalesce_pending_propagated_check_refreshes():
                for index, (set_fuzzy, unit2) in batch:
                    if progress is not None and index % 100 == 0:
                        progress(index, total)
                    unit = matches[index]
                    if unit is None:
                        self.log_upload_not_found(not_found_log, unit2)
                        continue
                    if selected[unit.pk] != index:
                        skipped += 1
                        continue

                    state = STATE_TRANSLATED
                    if add_fuzzy or set_fuzzy:
                        state = STATE_FUZZY
                    elif add_approve:
                        state = STATE_APPROVED

                    if (
                        (unit.translated and not conflicts)
                        or (unit.approved and conflicts != "replace-approved")
                        or unit.readonly
                        or (not request.user.has_perm("unit.edit", unit))
                        or (unit.target == unit2.target and unit.state == state)
                    ):
                        skipped += 1
                        continue

                    accepted += 1

                    # Ensure deferred changes accumulate on this Translation instance
                    unit.translation = self
                    unit.is_batch_update = True
                    try:
                        unit.translate(
                            request.user,
                            split_plural(unit2.target),
                            state,
                            change_action=ActionEvents.UPLOAD,
                            change_details={"explicit_approval": True}
                            if state == STATE_APPROVED
                            else None,
                            propagate=propagate,
                            author=author,
                            request=request,
                            select_for_update=False,
                        )
                    except TranslationTextTooLongError as error:
                        # The transaction in handle_upload discards already merged units.
                        raise self.get_upload_text_length_error(unit2) from error

        if accepted > 0:
            self.store_update_changes()
            self.component.run_batched_checks()
            self.invalidate_cache()
            request.user.profile.increase_count("translated", accepted)

        if self.batch_propagation_failures:
            messages.warning(
                request,
                ngettext(
                    "%d string could not be propagated to all components.",
                    "%d strings could not be propagated to all components.",
                    self.batch_propagation_failures,
                )
                % self.batch_propagation_failures,
            )
            self.batch_propagation_failures = 0

        if not_found_log:
            self.show_upload_not_found(request, not_found_log)

        return (len(not_found_log), skipped, accepted, total)

    def merge_suggestions(
        self,
        request: AuthenticatedHttpRequest,
        author: User,
        store,
        fuzzy,
        *,
        progress: Callable[[int, int], None] | None = None,
    ):
        """Merge content of translate-toolkit store as a suggestions."""
        skipped = 0
        accepted = 0
        not_found_log = UploadNotFoundLog()

        self.validate_upload_unit_limit(store, "suggest")

        self.validate_upload_plural_store(store)
        total = len(store.content_units)

        unit_set = self.unit_set.all()

        for index, (_unused, unit) in enumerate(store.iterate_merge(fuzzy)):
            if progress is not None and index % 100 == 0:
                progress(index, total)
            # Grab database unit
            try:
                dbunit = unit_set.get_unit(unit)
            except Unit.DoesNotExist:
                self.log_upload_not_found(not_found_log, unit)
                continue

            # Add suggestion
            current_target = dbunit.get_target_plurals()
            new_target = split_plural(unit.target)
            if current_target != new_target and not dbunit.readonly:
                _, result = Suggestion.objects.add(
                    dbunit,
                    new_target,
                    request,
                    raise_exception=False,
                    user=author,
                )
                if result == SuggestionAddResult.CREATED:
                    accepted += 1
                else:
                    skipped += 1
            else:
                skipped += 1

        # Update suggestion count
        if accepted > 0:
            self.invalidate_cache()

        if not_found_log:
            self.show_upload_not_found(request, not_found_log)

        return (len(not_found_log), skipped, accepted, total)

    def drop_store_cache(self) -> None:
        if "store" in self.__dict__:
            del self.__dict__["store"]
        if self.is_source:
            self.component.drop_template_store_cache()

    def handle_upload_store_change(
        self,
        request: AuthenticatedHttpRequest,
        author: User,
        change_action: ActionEvents,
        *,
        files: list[str] | None = None,
    ) -> None:
        with acting_user_context(request.user):
            component = self.component
            if files is None:
                files = self.filenames
            if not component.repository.needs_commit(files):
                return

            self.create_unit_change_action = ActionEvents.NEW_UNIT_UPLOAD
            self.update_unit_change_action = ActionEvents.STRING_UPLOAD_UPDATE

            previous_revision = component.repository.last_revision
            self.drop_store_cache()

            self.git_commit(
                author,
                author=author.get_author_name(),
                store_hash=False,
                signals=False,
                files=files,
                log_author=author,
            )

            self.handle_store_change(
                request, author, previous_revision, change=change_action
            )
            # Emit signals later to avoid cleanup add-on to store translation
            # revision before parsing
            component.send_post_commit_signal()

            self.create_unit_change_action = ActionEvents.NEW_UNIT_REPO
            self.update_unit_change_action = ActionEvents.STRING_REPO_UPDATE

    def validate_upload_language(
        self, store: TranslationFormat, *, source: bool = False
    ) -> None:
        """Reject explicit declarations of a different base language."""
        declared_languages = store.get_declared_languages(source=source)
        if not declared_languages:
            return
        if len(declared_languages) > MAX_DECLARED_LANGUAGES:
            raise FileParseError(
                gettext("The uploaded file contains too many language declarations.")
            )
        expected = self.component.source_language if source else self.language
        language_cache = Language.objects.build_fuzzy_get_cache()

        def base_language(code: str) -> str | None:
            code = code.strip()
            try:
                validate_language_code(code)
            except ValidationError:
                return None
            language = Language.objects.fuzzy_get_strict(code, cache=language_cache)
            if language is None:
                # A known base with an unfamiliar variant is still identifiable.
                base, _country, _subtags = Language.objects.parse_lang_country(
                    code.split("@", 1)[0]
                )
                language = Language.objects.fuzzy_get_strict(base, cache=language_cache)
            if language is None:
                return None
            base, _country, _subtags = Language.objects.parse_lang_country(
                language.code.split("@", 1)[0]
            )
            return base.lower()

        expected_base = base_language(expected.code)
        for code in sorted(declared_languages):
            actual_base = base_language(self.component.get_language_alias(code.strip()))
            if actual_base is not None and actual_base != expected_base:
                raise LanguageMismatchError(
                    gettext(
                        "The uploaded file language (%(language)s) does not match "
                        "the current translation (%(expected)s). Enable "
                        '"Ignore language mismatch" to upload it anyway.'
                    )
                    % {"language": code, "expected": expected.code}
                )

    def validate_source_upload_review(
        self, user: User, store: TranslationFormat
    ) -> None:
        from weblate.auth.permissions import check_approved_unit_changes  # ruff: ignore[import-outside-top-level]

        # A bilingual source upload drops any identity no longer present,
        # including a changed plural form with an unchanged singular.
        incoming = {(unit.context, unit.source) for unit in store.content_units}
        removed = (
            pk
            for pk, context, source in self.unit_set.values_list(
                "pk", "context", "source"
            ).iterator()
            if (context, source) not in incoming
        )
        for batch in batched(removed, 1000):
            denied = check_approved_unit_changes(
                user, Unit.objects.filter(source_unit_id__in=batch)
            )
            if denied is not None:
                raise FileParseError(
                    gettext("Only reviewers can change approved strings.")
                )

    def handle_source(
        self,
        request: AuthenticatedHttpRequest,
        author: User,
        fileobj: BinaryIO,
        *,
        ignore_language: bool = False,
    ) -> UploadResult:
        """Replace source translations with uploaded one."""
        component = self.component
        filenames = []
        filecopy = read_translation_upload(fileobj)
        try:
            store = component.file_format_cls(
                NamedBytesIO(fileobj.name, filecopy),
                is_template=True,
                file_format_params=component.file_format_params,
            )
            # Database source units can still include strings awaiting cleanup.
            count = len(store.content_units)
        except Exception as error:
            raise FileParseError(
                gettext("Could not parse uploaded file: %s")
                % sanitize_backend_error_message(
                    str(error),
                    repo_urls=(component.repo, component.push),
                    extra_paths=(component.full_path,),
                )
            ) from error
        if not ignore_language:
            self.validate_upload_language(store, source=True)
        self.validate_upload_text_length(store)
        with component.repository.lock, source_operation(component):
            self.validate_source_upload_review(request.user, store)
            # Commit pending changes
            try:
                component.commit_pending("source update", author)
            except DatabaseError as error:
                raise FailedCommitError(
                    gettext("Could not commit pending changes: %s")
                    % gettext("Please try again later.")
                ) from error
            except Exception as error:
                raise FailedCommitError(
                    gettext("Could not commit pending changes: %s")
                    % sanitize_backend_error_message(
                        str(error),
                        repo_urls=(self.component.repo, self.component.push),
                        extra_paths=(self.component.full_path,),
                    )
                ) from error

            # Create actual file with the uploaded content
            with tempfile.NamedTemporaryFile(
                prefix="weblate-upload", dir=self.component.full_path, delete=False
            ) as temp:
                temp.write(filecopy)

            updated = False
            staged: list[tuple[str, str, list[str]]] = []
            try:
                # Prepare msgmerge args based on add-ons (if configured)
                args = self.component.file_format_cls.get_msgmerge_args(component)
                repo_temp_dir = component.repository.get_repo_temp_dir()
                deadline = monotonic() + MSGMERGE_TIMEOUT
                # Update translation files
                for translation in component.translation_set.exclude(
                    language=component.source_language
                ):
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        msg = "msgmerge"
                        raise UpdateError(
                            msg, f"timed out after {MSGMERGE_TIMEOUT} seconds"
                        )
                    filename = translation.get_filename()
                    if filename is None:
                        msg_0 = "msgmerge"
                        raise UpdateError(msg_0, "Translation file is missing")
                    with tempfile.NamedTemporaryFile(
                        prefix=f"{os.path.basename(filename)}-",
                        dir=get_repo_temp_dir(filename, temp_dir=repo_temp_dir),
                        delete=False,
                    ) as staged_output:
                        staged.append(
                            (staged_output.name, filename, list(translation.filenames))
                        )
                    shutil.copy2(filename, staged_output.name)
                    component.file_format_cls.update_bilingual(
                        staged_output.name,
                        temp.name,
                        args=args,
                        file_format_params=component.file_format_params,
                        repo_temp_dir=repo_temp_dir,
                        timeout=remaining,
                    )
                for staged_path, filename, translation_filenames in staged:
                    os.replace(staged_path, filename)
                    filenames.extend(translation_filenames)
                updated = True
            finally:
                for staged_path, _filename, _translation_filenames in staged:
                    if os.path.exists(staged_path):
                        os.unlink(staged_path)
                if os.path.exists(temp.name):
                    filename = component.get_new_base_filename() if updated else None
                    if filename is not None:
                        os.replace(temp.name, filename)
                        filenames.append(filename)
                    else:
                        os.unlink(temp.name)

            # Virtual sources have no files of their own.
            self.handle_upload_store_change(
                request,
                author,
                change_action=ActionEvents.SOURCE_UPLOAD,
                files=filenames,
            )
        return (0, 0, count, count)

    def validate_replacement_terms(self, user: User, store: TranslationFormat) -> None:
        """Bilingual target files can introduce new source terms."""
        component = self.component
        if (
            not component.is_glossary
            or not component.glossary_term_review
            or self.is_source
            or component.has_template()
            or user.has_perm("glossary.terminology", component.source_translation)
        ):
            return

        sources = component.source_translation.unit_set
        identities = {unit.id_hash for unit in store.content_units}
        for batch in batched(identities, 1000):
            if sources.filter(id_hash__in=batch).count() != len(batch):
                raise ValidationError(
                    gettext("Propose this source term for review before adding it."),
                    code="glossary_review_required",
                )

    def handle_replace(
        self,
        request: AuthenticatedHttpRequest,
        author: User,
        fileobj: BinaryIO,
        *,
        ignore_language: bool = False,
    ) -> UploadResult:
        """Replace file content with uploaded one."""
        filecopy = read_translation_upload(fileobj)
        fileobj.close()
        fileobj = NamedBytesIO(fileobj.name, filecopy)
        with self.component.repository.lock, source_operation(self.component):
            # This will throw an exception in case of error
            try:
                store2 = self.load_store(fileobj)
                store2.check_valid()
            except Exception as error:
                raise FileParseError(
                    gettext(
                        "Could not parse uploaded file as {file_format}: {error}"
                    ).format(
                        file_format=self.component.file_format_cls.name,
                        error=sanitize_backend_error_message(
                            str(error),
                            repo_urls=(self.component.repo, self.component.push),
                            extra_paths=(self.component.full_path,),
                        ),
                    )
                ) from error

            if not ignore_language:
                self.validate_upload_language(store2)

            self.validate_upload_text_length(store2)
            self.validate_replacement_terms(request.user, store2)

            try:
                if self.is_source:
                    self.component.commit_pending("replace file", author)
                else:
                    self.commit_pending("replace file", author)
            except DatabaseError as error:
                raise FailedCommitError(
                    gettext("Could not commit pending changes: %s")
                    % gettext("Please try again later.")
                ) from error
            except Exception as error:
                raise FailedCommitError(
                    gettext("Could not commit pending changes: %s")
                    % sanitize_backend_error_message(
                        str(error),
                        repo_urls=(self.component.repo, self.component.push),
                        extra_paths=(self.component.full_path,),
                    )
                ) from error
            # Actually replace file content
            self.component.file_format_cls.save_atomic(
                self.get_filename(),
                lambda handle: handle.write(filecopy),
                repo_temp_dir=self.component.repository.get_repo_temp_dir(),
            )

            # Commit to VCS
            self.handle_upload_store_change(
                request, author, change_action=ActionEvents.REPLACE_UPLOAD
            )

        return (0, 0, self.unit_set.count(), len(store2.content_units))

    def handle_add_upload(
        self,
        request: AuthenticatedHttpRequest,
        author: User,
        store: TranslationFormat,
        fuzzy: Literal["", "process", "approve"] = "",
    ) -> UploadResult:
        component = self.component
        has_template = component.has_template()
        skipped = 0
        accepted = 0
        existing: set[str | tuple[str, str]]
        existing_id_hashes: set[int] | None = None

        self.validate_upload_plural_store(store)

        component.start_batched_checks()

        if has_template:
            existing = set(self.unit_set.values_list("context", flat=True))
        else:
            existing_pairs = set(self.unit_set.values_list("context", "source"))
            # Iterate over list to copy set that will be changed
            for ex_context, ex_source in list(existing_pairs):
                if is_plural(ex_source):
                    # Include unpluralized string as well as it does not work in most formats
                    existing_pairs.add((ex_context, split_plural(ex_source)[0]))
            existing = set(existing_pairs)

        # Batch mode skips validation in add_unit. Duplicates are skipped
        # below, but the key still has to be accepted by the file format.
        validate_context = self._get_new_unit_context_validator()

        for _set_fuzzy, unit in store.iterate_merge(fuzzy, only_translated=False):
            import_id_hash = getattr(unit, "import_id_hash", None)
            if import_id_hash is not None:
                if existing_id_hashes is None:
                    existing_id_hashes = set(
                        self.unit_set.values_list("id_hash", flat=True)
                    )
                if import_id_hash in existing_id_hashes:
                    skipped += 1
                    continue
            idkey = unit.context if has_template else (unit.context, unit.source)
            if idkey in existing:
                skipped += 1
                continue
            # Check for singular in existing units as well, this does not work well in most formats
            if (
                not has_template
                and is_plural(unit.source)
                and (unit.context, split_plural(unit.source)[0]) in existing
            ):
                skipped += 1
                continue
            # Only added units are validated, skipped ones are not stored
            self.validate_upload_unit_text_length(unit)
            # The transaction in handle_upload discards already added units.
            self.validate_upload_unit_context(unit, validate_context)
            try:
                self.add_unit(
                    request,
                    unit.context,
                    split_plural(unit.source),
                    split_plural(unit.target) if not self.is_source else [],
                    is_batch_update=True,
                    state=STATE_READONLY if unit.is_readonly() else None,
                    original_unit=cast("TBXUnit", unit)
                    if component.file_format == "tbx"
                    and getattr(unit, "tbx_terms", None)
                    else None,
                )
            except TranslationTextTooLongError as error:
                # The transaction in handle_upload discards already added units.
                raise self.get_upload_text_length_error(unit) from error
            existing.add(idkey)
            if not has_template and component.is_multivalue:
                existing.add((unit.context, split_plural(unit.source)[0]))
            accepted += 1
        self.store_update_changes()
        component.invalidate_cache()
        if component.needs_variants_update:
            component.update_variants()
        component.schedule_sync_terminology()
        component.run_batched_checks()
        component_post_update.send(sender=self.__class__, component=component)
        return (0, skipped, accepted, len(store.content_units))

    def validate_upload_unit_limit(self, store: TranslationFormat, method: str) -> None:
        if method != "suggest":
            return
        # Monolingual content_units includes template entries absent from the
        # uploaded file. Count actual uploaded content, including unknown keys.
        unit_class = store.get_unit_class(store.file_format_params)
        count = 0
        for raw_unit in store.all_store_units:
            if not unit_class(store, raw_unit).has_content():
                continue
            count += 1
            if count > MAX_SUGGESTION_UPLOAD_UNITS:
                raise FileParseError(
                    gettext("Suggestion uploads are limited to %d strings.")
                    % MAX_SUGGESTION_UPLOAD_UNITS
                )

    def load_uploaded_file(
        self,
        request: AuthenticatedHttpRequest,
        fileobj: BinaryIO,
        method: Literal["fuzzy", "approve", "translate", "suggest", "add"],
        *,
        ignore_language: bool = False,
    ) -> TranslationFormat:
        component = self.component

        filecopy = read_translation_upload(fileobj)
        fileobj.close()

        # Strip possible UTF-8 BOM
        if filecopy[:3] == codecs.BOM_UTF8:
            filecopy = filecopy[3:]

        existing_units_cache: Iterable[Unit] | None = None

        def get_existing_units() -> Iterable[Unit]:
            nonlocal existing_units_cache
            if existing_units_cache is None:
                existing_units_cache = self.unit_set.all()
            return existing_units_cache

        def load_uploaded_store(
            template_store: TranslationFormat | None,
            *,
            is_template: bool = False,
        ) -> TranslationFormat:
            try:
                return try_load(
                    fileobj.name,
                    filecopy,
                    component.file_format_cls,
                    template_store,
                    is_template=is_template,
                    language_code=self.language_code,
                    source_language=self.component.source_language.code,
                    existing_units=get_existing_units,
                    file_format_params=self.component.file_format_params,
                )
            except Exception as error:
                raise FileParseError(
                    gettext("Could not parse uploaded file: %s")
                    % sanitize_backend_error_message(
                        str(error),
                        repo_urls=(self.component.repo, self.component.push),
                        extra_paths=(self.component.full_path,),
                    )
                ) from error

        # Load backend file
        template_store: TranslationFormat | None
        if method == "add" and self.is_template:
            template_store = load_uploaded_store(None, is_template=True)
        else:
            template_store = component.template_store
        store = load_uploaded_store(template_store)

        self.validate_upload_unit_limit(store, method)

        if not ignore_language:
            self.validate_upload_language(store)

        # Check valid plural forms
        if hasattr(store.store, "parseheader"):
            header = store.store.parseheader()
            try:
                number, formula = Plural.parse_plural_forms(header["Plural-Forms"])
            except (ValueError, KeyError):
                # Formula wrong or missing
                pass
            else:
                if not self.plural.same_plural(number, formula):
                    raise PluralFormsMismatchError

        # Commit pending changes in template
        if component.has_template() and component.source_translation.needs_commit():
            try:
                component.commit_pending("upload", request.user)
            except DatabaseError as error:
                raise FailedCommitError(
                    gettext("Could not commit pending changes: %s")
                    % gettext("Please try again later.")
                ) from error
            except Exception as error:
                raise FailedCommitError(
                    gettext("Could not commit pending changes: %s")
                    % sanitize_backend_error_message(
                        str(error),
                        repo_urls=(self.component.repo, self.component.push),
                        extra_paths=(self.component.full_path,),
                    )
                ) from error
            # Pending source edits can change the template used to match units.
            if not (method == "add" and self.is_template):
                store = load_uploaded_store(component.template_store)

        return store

    @transaction.atomic
    def handle_upload(
        self,
        request: AuthenticatedHttpRequest,
        fileobj: BinaryIO,
        conflicts: Literal["", "replace-approved", "replace-translated"],
        author_name: str | None = None,
        author_email: str | None = None,
        method: Literal[
            "fuzzy", "approve", "translate", "suggest", "add", "replace", "source"
        ] = "translate",
        fuzzy: Literal["", "process", "approve"] = "",
        *,
        ignore_language: bool = False,
        author: User | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        """Top level handler for file uploads."""
        from weblate.auth.models import User  # ruff: ignore[import-outside-top-level]

        component = self.component

        # Get User object for author
        if author is None:
            author = User.objects.get_author_by_email(
                author_name, author_email, request.user, request
            )
        result: UploadResult

        if method == "replace":
            result = self.handle_replace(
                request, author, fileobj, ignore_language=ignore_language
            )

        elif method == "source":
            result = self.handle_source(
                request, author, fileobj, ignore_language=ignore_language
            )
        else:
            store = self.load_uploaded_file(
                request, fileobj, method, ignore_language=ignore_language
            )

            if method in {"translate", "fuzzy", "approve"}:
                # Merge on units level
                result = self.merge_translations(
                    request, author, store, conflicts, method, fuzzy, progress=progress
                )
            elif method == "add":
                with component.lock:
                    result = self.handle_add_upload(request, author, store, fuzzy=fuzzy)
            else:
                # Add as suggestions
                result = self.merge_suggestions(
                    request, author, store, fuzzy, progress=progress
                )

        self.change_set.create(
            action=ActionEvents.FILE_UPLOAD,
            user=request.user,
            author=author,
            details={
                "method": method,
                "not_found": result[0],
                "skipped": result[1],
                "accepted": result[2],
                "total": result[3],
            },
        )

        return result

    def _invalidate_trigger(
        self, *, update_stats_parents: bool, serialize_stats: bool
    ) -> None:
        if not serialize_stats:
            self._invalidate_scheduled = False
        self._completion_recorded = False
        if serialize_stats:
            self.stats.rebuild_under_lock()
            if update_stats_parents:
                self.stats.schedule_parent_update()
        else:
            self.stats.update_stats(update_parents=update_stats_parents)
        self.component.invalidate_glossary_cache()
        # Delete UnusedComponent alert as the translation has just
        # apparently received some update.
        self.component.delete_alert("UnusedComponent")

    def invalidate_cache(
        self, *, update_stats_parents: bool = True, serialize_stats: bool = False
    ) -> None:
        """Invalidate any cached stats."""
        if self._suppress_cache_invalidation_depth:
            return
        # A check rebuild must keep its own commit callback and savepoint.
        if not serialize_stats:
            if self._invalidate_scheduled:
                return
            self._invalidate_scheduled = True
        transaction.on_commit(
            capture_change_origin(
                lambda: self._invalidate_trigger(
                    update_stats_parents=update_stats_parents,
                    serialize_stats=serialize_stats,
                )
            )
        )

    @contextmanager
    def suppress_cache_invalidation(self):
        self._suppress_cache_invalidation_depth += 1
        try:
            yield
        finally:
            self._suppress_cache_invalidation_depth -= 1

    def require_full_stats_rebuild(self) -> None:
        self._stats_delta_requires_full_rebuild = True

    def consume_full_stats_rebuild_requirement(self) -> bool:
        if not self._stats_delta_requires_full_rebuild:
            return False
        self._stats_delta_requires_full_rebuild = False
        return True

    def detect_completed_translation(
        self, change: Change, old_translated: int, *, user: User | None
    ) -> None:
        if self._completion_recorded:
            return
        translated = self.stats.translated
        if old_translated < translated and translated == self.stats.all:
            self.change_set.create(
                action=ActionEvents.COMPLETE,
                user=user,
                author=change.author,
            )
            self._completion_recorded = True

            # check if component is fully translated
            component = self.component
            if component.stats.translated == component.stats.all:
                self.component.change_set.create(
                    action=ActionEvents.COMPLETED_COMPONENT,
                    user=user,
                    author=change.author,
                )

    @property
    def keys_cache_key(self) -> str:
        return f"translation-keys-{self.pk}"

    def invalidate_keys(self) -> None:
        cache.delete(self.keys_cache_key)

    def get_export_url(self):
        """Return URL of exported git repository."""
        return self.component.get_export_url()

    @source_operation_method
    def delete(self, using=None, keep_parents=False):
        return super().delete(using=using, keep_parents=keep_parents)

    @transaction.atomic
    def remove(self, user: User, *, commit_message: str | None = None) -> None:
        """Remove translation, optionally reusing a message prepared for bulk removal."""
        # ruff: ignore[import-outside-top-level]
        from weblate.glossary.tasks import (
            cleanup_stale_glossaries,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.alerts.registry import update_alerts

        author = user.get_author_name()
        component = self.component
        with component.repository.lock:
            self.drop_store_cache()
            self.__dict__.pop("filenames", None)
            filenames = self.filenames
            # Log
            self.log_info("removing %s", filenames)

            # Build commit message before deleting (needs stats from DB)
            if commit_message is None:
                commit_message = self.get_commit_message(
                    author, template=self.component.effective_delete_message
                )

            # Delete the translation from the database before committing
            # to ensure add-ons operate on the updated translation set
            self.delete()
            transaction.on_commit(capture_change_origin(self.stats.update_parents))
            transaction.on_commit(
                capture_change_origin(component.schedule_update_checks)
            )
            if component.is_glossary:
                transaction.on_commit(
                    capture_change_origin(
                        lambda: update_alerts(component, {"UnusedGlossaryLanguage"})
                    )
                )

            # Remove file from VCS
            if any(os.path.exists(name) for name in filenames):
                with component.track_local_head_change():
                    # Notify add-ons (they may update LINGUAS, configure, etc.)
                    translation_post_remove.send(
                        sender=self.__class__, translation=self
                    )

                    # Remove files and commit together with add-on changes
                    component.repository.remove(
                        [component.check_file_is_valid(name) for name in filenames],
                        commit_message,
                        author,
                        extra_commit_files=self.addon_commit_files or None,
                    )
                    component.push_if_needed()

            # Remove blank directory if still present (appstore)
            validated_filename = self.get_filename()
            if validated_filename is not None:
                filename = Path(validated_filename)
                if filename.is_dir():
                    with suppress(OSError):
                        filename.rmdir()

        # Record change
        component.change_set.create(
            action=ActionEvents.REMOVE_TRANSLATION,
            target=self.filename,
            user=user,
            author=user,
        )
        if not component.is_glossary:
            cleanup_stale_glossaries.delay_on_commit(component.project.id)

    def handle_store_change(
        self,
        request: AuthenticatedHttpRequest | None,
        user: User,
        previous_revision: str,
        change=None,
        preserve_pending_units: bool = False,
    ) -> bool:
        self.drop_store_cache()
        # Explicit stats invalidation is needed here as the unit removal in
        # delete_unit might do changes in the database only and not touch the files
        # for pending new units
        if self.is_source:
            reparsed = self.component.create_translations(
                request=request,
                change=change,
                preserve_pending_units=preserve_pending_units,
            )
            self.component.invalidate_cache()
        else:
            reparsed = self.check_sync(
                request=request,
                change=change,
                author=user,
                preserve_pending_units=preserve_pending_units,
            )
            self.invalidate_cache()
        # Trigger post-update signal
        self.component.trigger_post_update(
            previous_head=previous_revision,
            skip_push=False,
            user=user,
        )
        return reparsed

    def get_store_change_translations(self) -> list[Translation]:
        component = self.component
        result: list[Translation] = []
        if self.is_source:
            result.extend(component.translation_set.exclude(id=self.id))
        # Source is always at the end
        result.append(self)
        return result

    @overload
    def add_unit(
        self,
        request: AuthenticatedHttpRequest,
        context: str,
        source: str | list[str],
        target: str | list[str] | None = None,
        *,
        original_unit: TBXUnit | None = None,
        extra_flags: str = "",
        explanation: str = "",
        auto_context: bool = False,
        is_batch_update: bool = False,
        skip_existing: bool = False,
        state: StringState | None = None,
        author: User | None = None,
        validate_length: bool = True,
        glossary_meaning: bool | None = None,
        existing_glossary_source: int | None = None,
    ) -> Unit | None: ...
    @overload
    def add_unit(
        self,
        request: None,
        context: str,
        source: str | list[str],
        target: str | list[str] | None = None,
        *,
        original_unit: TBXUnit | None = None,
        extra_flags: str = "",
        explanation: str = "",
        auto_context: bool = False,
        is_batch_update: bool = False,
        skip_existing: bool = False,
        state: StringState | None = None,
        author: User,
        validate_length: bool = True,
        glossary_meaning: bool | None = None,
        existing_glossary_source: int | None = None,
    ) -> Unit | None: ...
    def add_unit(  # ruff: ignore[too-many-parameters]
        self,
        request: AuthenticatedHttpRequest | None,
        context: str,
        source: str | list[str],
        target: str | list[str] | None = None,
        *,
        original_unit: TBXUnit | None = None,
        extra_flags: str = "",
        explanation: str = "",
        auto_context: bool = False,
        is_batch_update: bool = False,
        skip_existing: bool = False,
        state: StringState | None = None,
        author: User | None = None,
        validate_length: bool = True,
        glossary_meaning: bool | None = None,
        existing_glossary_source: int | None = None,
    ) -> Unit | None:
        if validate_length:
            self.validate_new_unit_text_length(context, source, target, explanation)
        # After-commit add-on work can take the repository lock.
        with transaction.atomic(), self.component.lock:
            if self.component.is_glossary:
                self.component.lock.acquire_transaction()
            try:
                return self._add_unit_locked(
                    request,
                    context,
                    source,
                    target,
                    original_unit=original_unit,
                    extra_flags=extra_flags,
                    explanation=explanation,
                    auto_context=auto_context,
                    is_batch_update=is_batch_update,
                    skip_existing=skip_existing,
                    state=state,
                    author=author,
                    validate_length=validate_length,
                    glossary_meaning=glossary_meaning,
                    existing_glossary_source=existing_glossary_source,
                )
            except TranslationTextTooLongError:
                # The rolled back source unit can be cached already
                self.component.unload_sources()
                raise

    @source_operation_method
    def _add_unit_locked(  # ruff: ignore[complex-structure, too-many-locals, too-many-statements, too-many-branches, too-many-parameters]
        self,
        request: AuthenticatedHttpRequest | None,
        context: str,
        source: str | list[str],
        target: str | list[str] | None = None,
        *,
        original_unit: TBXUnit | None = None,
        extra_flags: str = "",
        explanation: str = "",
        auto_context: bool = False,
        is_batch_update: bool = False,
        skip_existing: bool = False,
        state: StringState | None = None,
        author: User | None = None,
        validate_length: bool = True,
        glossary_meaning: bool | None = None,
        existing_glossary_source: int | None = None,
    ) -> Unit | None:
        if isinstance(source, list):
            source = join_plural(source)

        parsed_flags = Flags(extra_flags)

        user = request.user if request else author
        if user is None:
            msg = "Can not add unit without an author!"
            raise ValueError(msg)
        component = self.component
        if (
            request is not None
            and component.is_glossary
            and (
                "terminology" in parsed_flags
                or (original_unit is not None and "terminology" in original_unit.flags)
            )
            and not user.has_perm("glossary.terminology", self)
        ):
            raise ValidationError(
                gettext("You do not have permission to create terminology.")
            )
        add_terminology = False
        if (
            is_plural(source)
            and not component.file_format_cls.supports_adding_plural_units()
        ):
            msg = "Plurals not supported by format!"
            raise ValueError(msg)

        component_wide = True
        if self.is_source:
            translations = (
                self,
                *component.translation_set.exclude(id=self.id).select_related(
                    "language"
                ),
            )
            if (
                request is not None
                and (any(target) if isinstance(target, list) else target)
                and not (component.is_glossary and "read-only" in parsed_flags)
            ):
                # A source-language target is copied into every translation.
                for translation in translations[1:]:
                    for permission in (
                        ("unit.add",)
                        if state != STATE_APPROVED
                        else ("unit.add", "unit.review")
                    ):
                        if not (allowed := user.has_perm(permission, translation)):
                            raise ValidationError(
                                gettext(
                                    "Could not add the translation to %(language)s: %(reason)s"
                                )
                                % {
                                    "language": translation.language,
                                    "reason": getattr(
                                        allowed,
                                        "reason",
                                        gettext("Permission denied."),
                                    ),
                                }
                            )
        elif component.is_glossary and "terminology" in parsed_flags:
            add_terminology = True
            translations = (
                component.source_translation,
                *component.translation_set.exclude(
                    id=component.source_translation.id
                ).select_related("language"),
            )
        else:
            component_wide = False
            translations = (component.source_translation, self)
        has_template = component.has_template()
        source_unit = None
        result = None

        # Automatic context
        if auto_context:
            suffix = 0
            base = context
            filter_args = {"source": source} if not has_template else {}
            while self.unit_set.filter(
                context=context, **filter_args
            ).exists() or self.has_reserved_identity(context, source):
                suffix += 1
                context = f"{base}{suffix}"

        id_hash = self.get_new_unit_id_hash(source, context)
        if component.is_glossary:
            source_units = component.source_translation.unit_set
            if glossary_meaning is not None:
                from weblate.glossary.term_review import validate_glossary_addition  # ruff: ignore[import-outside-top-level]

                validate_glossary_addition(
                    self,
                    source,
                    context,
                    explanation,
                    another_meaning=glossary_meaning,
                    existing_source=existing_glossary_source,
                )
            if (
                request is not None
                and component.glossary_term_review
                and not user.has_perm(
                    "glossary.terminology", component.source_translation
                )
                and (
                    self.is_source or not source_units.filter(id_hash=id_hash).exists()
                )
            ):
                raise ValidationError(
                    gettext("Propose this source term for review before adding it."),
                    code="glossary_review_required",
                )

        if not is_batch_update:
            self._validate_new_unit_context(context, source)
            self._validate_new_unit_duplicate(
                context,
                source,
                auto_context=auto_context,
                skip_existing=skip_existing,
            )

        unit_ids = []
        changes = []
        for translation in translations:
            is_source = translation.is_source
            kwargs = {}
            pending = is_source if has_template else not is_source

            if (self.is_source and is_source) or (not self.is_source and not is_source):
                kwargs["explanation"] = explanation
            if is_source:
                current_target = source
                kwargs["extra_flags"] = extra_flags
            elif add_terminology and translation != self:
                current_target = ""
            else:
                current_target = target
            if current_target is None:
                current_target = ""
            # Wipe target for untranslatable strings
            if component.is_glossary and "read-only" in parsed_flags:
                current_target = ""
            if isinstance(current_target, list):
                has_translation = any(current_target)
                current_target = join_plural(current_target)
            else:
                has_translation = bool(current_target)
            # When adding to a target the source string can already exist
            unit = None
            if (skip_existing or not self.is_source) and is_source:
                try:
                    if component.is_glossary and not skip_existing:
                        # Lock the shared source like the Tools menu does, so
                        # the flags checked below are the committed ones
                        unit = translation.unit_set.select_for_update().get(
                            id_hash=id_hash
                        )
                        component._sources[id_hash] = unit  # ruff: ignore[private-member-access]
                    else:
                        unit = component.get_source(id_hash)
                except Unit.DoesNotExist:
                    pass
                else:
                    # The existing source string is shared by all languages,
                    # permission to add a string to this translation is not
                    # enough to change it
                    update_source = not skip_existing and (
                        request is None
                        or bool(user.has_perm("meta:unit.flag", translation))
                    )
                    # The explanation belongs to the added translation string
                    source_explanation = unit.explanation
                    if original_unit is not None and update_source:
                        source_explanation = original_unit.source_explanation
                        unit.update_source_unit(
                            component,
                            source,
                            context,
                            unit.position,
                            original_unit.notes,
                            unit.location,
                            original_unit.flags,
                            source_explanation,
                            tbx_terms=original_unit.tbx_terms,
                            tbx_flags=original_unit.tbx_flags,
                        )
                    flags = Flags(unit.extra_flags)
                    flags.merge(extra_flags)
                    if (
                        not skip_existing
                        and not update_source
                        and flags != Flags(unit.extra_flags)
                    ):
                        raise ValidationError(
                            gettext("You do not have permission to edit string flags.")
                        )
                    new_flags = (
                        flags.format_for_edit() if update_source else unit.extra_flags
                    )
                    # The merged flags apply to every language of the entry
                    if update_source and (
                        error := unit.get_glossary_flags_error(new_flags)
                    ):
                        raise ValidationError(error)
                    if update_source and (
                        unit.extra_flags != new_flags
                        or unit.explanation != source_explanation
                    ):
                        old_flags = unit.extra_flags
                        unit.extra_flags = new_flags
                        unit.explanation = source_explanation
                        unit.save(
                            update_fields=["extra_flags", "explanation"],
                            same_content=True,
                            sync_terminology=False,
                        )
                        if old_flags != new_flags:
                            # Record shared flags in history like other flag edits
                            changes.extend(
                                flags_unit.generate_change(
                                    user=user,
                                    author=user,
                                    change_action=ActionEvents.EXTRA_FLAGS,
                                    check_new=False,
                                    save=False,
                                    old=old_flags,
                                    target=new_flags,
                                )
                                for flags_unit in (
                                    *unit.unit_set.exclude(pk=unit.pk).prefetch(),
                                    unit,
                                )
                            )
            if unit is None:
                if (
                    state == STATE_READONLY
                    or "read-only" in translation.all_flags
                    or (component.is_glossary and "read-only" in parsed_flags)
                ):
                    unit_state = STATE_READONLY
                elif state is None:
                    unit_state = STATE_TRANSLATED if has_translation else STATE_EMPTY
                elif has_translation and state == STATE_EMPTY:
                    unit_state = STATE_TRANSLATED
                elif not has_translation and state != STATE_EMPTY:
                    unit_state = STATE_EMPTY
                else:
                    unit_state = state
                details = {}
                if original_unit is not None:
                    terms = deepcopy(original_unit.tbx_terms)
                    if is_source:
                        terms["target"] = deepcopy(terms["source"])
                    details = {"tbx_terms": terms, "tbx_flags": original_unit.tbx_flags}
                    kwargs["explanation"] = (
                        original_unit.source_explanation
                        if is_source
                        else original_unit.explanation
                    )
                elif source_unit is not None and source_unit.tbx_terms:
                    details = {
                        "tbx_terms": {
                            "source": deepcopy(source_unit.tbx_terms["source"]),
                            "target": [],
                        },
                        "tbx_flags": deepcopy(source_unit.details.get("tbx_flags")),
                    }
                    # The source unit of a bilingual file is read-only because
                    # its language cannot be edited there, not because the term
                    # itself is untranslatable.
                    if source_unit.untranslatable:
                        unit_state = STATE_READONLY
                unit = Unit(
                    details=details,
                    flags=original_unit.flags.format_for_storage()
                    if original_unit is not None
                    else "",
                    note=original_unit.notes if original_unit is not None else "",
                    translation=translation,
                    context=context,
                    source=source,
                    target=current_target,
                    state=unit_state,
                    source_unit=source_unit,
                    id_hash=id_hash,
                    position=translation.stats.all + 1,
                    **kwargs,
                )
                if original_unit is None and source_unit is not None and details:
                    unit.flags = source_unit.flags
                    unit.note = source_unit.note
                unit.fill_new_unit_cache()
                unit.is_batch_update = is_batch_update
                unit.trigger_update_variants = False
                try:
                    with transaction.atomic():
                        unit.save(
                            force_insert=True,
                            sync_terminology=False,
                        )
                        if pending:
                            PendingUnitChange.store_unit_change(
                                unit=unit,
                                author=author or user,
                                user=user,
                                add_unit=True,
                            )
                        changes.append(
                            unit.generate_change(
                                user=user,
                                author=author or user,
                                change_action=ActionEvents.NEW_UNIT,
                                check_new=False,
                                save=False,
                            )
                        )
                except IntegrityError:
                    if not skip_existing:
                        raise
                    unit = translation.unit_set.get(id_hash=id_hash)
                else:
                    if validate_length and not is_source and current_target:
                        # The limit depends on the flags and source of the saved
                        # unit, matching the editor validation
                        validate_translation_text_length(
                            unit, split_plural(current_target)
                        )
            # The source language is always first in the translations array
            if source_unit is None:
                source_unit = unit
                component._sources[id_hash] = unit  # ruff: ignore[private-member-access]
            if translation == self:
                result = unit
            unit_ids.append(unit.pk)

        if changes:
            if is_batch_update:
                self.update_changes.extend(changes)
            else:
                Change.objects.bulk_create(changes)

        if not is_batch_update:
            if self.component.needs_variants_update:
                component.update_variants(
                    updated_units=Unit.objects.filter(pk__in=unit_ids)
                )
            if component_wide:
                component.invalidate_cache()
            else:
                for translation in translations:
                    translation.invalidate_cache()
            component_post_update.send(sender=self.__class__, component=component)
        return result

    def notify_deletion(self, unit, user: User) -> None:
        self.change_set.create(
            action=ActionEvents.STRING_REMOVE,
            user=user,
            target=unit.target,
            details={
                "source": unit.source,
                "target": unit.target,
                "context": unit.context,
            },
        )

    @transaction.atomic
    @source_operation_method
    def delete_unit(self, request: AuthenticatedHttpRequest | None, unit: Unit) -> None:
        # ruff: ignore[import-outside-top-level]
        from weblate.auth.models import (
            get_anonymous,
        )

        # ruff: ignore[import-outside-top-level]
        from weblate.trans.alerts.registry import update_alerts

        component = self.component
        user = request.user if request else get_anonymous()
        with component.repository.lock:
            component.commit_pending("delete unit", user)
            previous_revision = self.component.repository.last_revision
            cleanup_variants = False
            source_unit_deleted = False
            for translation in self.get_store_change_translations():
                # Does unit exist here?
                try:
                    translation_unit = translation.unit_set.select_for_update().get(
                        id_hash=unit.id_hash
                    )
                except ObjectDoesNotExist:
                    continue
                # Delete the removed unit from the database
                cleanup_variants |= translation_unit.variant_id is not None
                translation_unit.delete()
                source_unit_deleted |= translation.is_source
                translation.notify_deletion(translation_unit, user)
                # Skip file processing on source language without a storage
                if not translation.filename:
                    continue
                # Does unit exist in the file?
                try:
                    pounit = find_identity(
                        translation.store,
                        translation_unit.details.get(
                            "disk_identity",
                            {"context": unit.context, "source": unit.source},
                        ),
                    )
                    needs_add = False
                except UnitNotFoundError:
                    needs_add = True
                if not needs_add:
                    # Commit changed file
                    extra_files = translation.store.remove_unit(pounit.unit)
                    translation.addon_commit_files.extend(extra_files)
                    translation.drop_store_cache()
                    translation.git_commit(
                        user,
                        user.get_author_name(),
                        store_hash=False,
                        log_author=user,
                    )
                    # Adjust position as it will happen in most formats
                    if translation_unit.position:
                        translation.unit_set.filter(
                            position__gt=translation_unit.position
                        ).update(position=F("position") - 1)
                # Delete unreferenced source units derived from target files.
                if not self.is_source and translation == self:
                    source_unit = translation_unit.source_unit
                    if (
                        not source_unit.translation.filename
                        and source_unit.unit_set.count() == 1
                    ):
                        source_unit.delete()
                        source_unit_deleted = True
                        source_unit.translation.notify_deletion(source_unit, user)

            if self.is_source and unit.position and not component.has_template():
                # Adjust position is source language
                self.unit_set.filter(position__gt=unit.position).update(
                    position=F("position") - 1
                )

            if cleanup_variants:
                self.component.update_variants()

            try:
                alert = self.component.alert_set.get(name="DuplicateString")
            except ObjectDoesNotExist:
                pass
            else:
                occurrences = [
                    item
                    for item in alert.details["occurrences"]
                    if unit.pk != item["unit_pk"]
                ]
                if not occurrences:
                    alert.delete()
                elif occurrences != alert.details["occurrences"]:
                    alert.details["occurrences"] = occurrences
                    alert.save(update_fields=["details"])

            self.handle_store_change(request, user, previous_revision)
            if source_unit_deleted:
                transaction.on_commit(
                    capture_change_origin(
                        lambda: update_alerts(
                            component, {"MissingScreenshots", "UnusedScreenshot"}
                        )
                    )
                )

    @transaction.atomic
    @source_operation_method
    def sync_terminology(self) -> None:
        if not self.is_source or not self.component.manage_units:
            return
        expected_count = self.component.translation_set.count()
        author: User | None = None
        added: bool = False
        for source in self.component.get_all_sources():
            # Is the string a terminology
            if "terminology" not in source.all_flags:
                continue
            if source.unit_set.count() == expected_count:
                continue
            added = True
            if author is None:
                author = InternalBot.GLOSSARY_SYNC.get_user()
            # Add unit
            self.add_unit(
                None,
                source.context,
                source.get_source_plurals(),
                "",
                is_batch_update=True,
                skip_existing=True,
                author=author,
                # The terminology is already stored in the glossary
                validate_length=False,
            )
        if added:
            self.store_update_changes()
            self.component.invalidate_cache()
            if self.component.project.translation_parent_language_ids:
                from weblate.trans.models.source import reconcile_component_parents  # ruff: ignore[import-outside-top-level]

                reconcile_component_parents(self.component)

    def uses_source_key(self) -> bool:
        return (
            self.component.file_format in {"json-nested", "i18next", "i18nextv4"}
            and not self.component.has_template()
        )

    def new_unit_key(self, context: str, source: str) -> str:
        # Bilingual BaseJsonUnit.setid receives the source, not the context.
        return split_plural(source)[0] if self.uses_source_key() else context

    def _get_new_unit_pending_contexts(self) -> list[str] | None:
        if not self.component.file_format_cls.has_hierarchical_contexts:
            return None
        return list(
            self.unit_set.filter(pending_changes__add_unit=True).values_list(
                "context", flat=True
            )
        )

    def _source_key_validators(self) -> list[Callable[[str], None]]:
        # Virtual source additions are written to every target. Each file has
        # its own existing list lengths, pending keys and padding budget.
        targets = (
            list(
                self.component.translation_set.exclude(pk=self.pk).select_related(
                    "language"
                )
            )
            if self.is_source
            else [self]
        )
        pending: dict[int, list[str]] = {}
        for translation_id, source in (
            Unit.objects.filter(translation__in=targets, pending_changes__add_unit=True)
            .order_by("pk")
            .values_list("translation_id", "source")
        ):
            pending.setdefault(translation_id, []).append(split_plural(source)[0])

        validators = []
        for target in targets or [self]:
            store = (
                target.store
                if target.filename
                else self.component.file_format_cls(
                    NamedBytesIO("keys.json", b"{}"), is_template=True
                )
            )
            validators.append(store.get_new_context_validator(pending.get(target.pk)))
        return validators

    def _get_new_unit_context_validator(self) -> Callable[[str], None]:
        """
        Return validator for keys of strings added in a batch.

        It applies the checks of _validate_new_unit_context, but the existing
        keys are loaded only once, when the first key is validated.
        """
        if self.uses_source_key():
            validators: list[Callable[[str], None]] = []

            def validate_source(key: str) -> None:
                if not validators:
                    validators.extend(self._source_key_validators())
                for validator in validators:
                    validator(key)

            return validate_source

        validate: Callable[[str], None] | None = None

        def validate_context(context: str) -> None:
            nonlocal validate
            if not context:
                return
            if validate is None:
                if self.filename:
                    validate = self.store.get_new_context_validator(
                        self._get_new_unit_pending_contexts()
                    )
                else:
                    validate = self.component.file_format_cls.validate_context
            validate(context)

        return validate_context

    def _validate_new_unit_context(self, context: str, source: str) -> None:
        component = self.component
        source_key = self.uses_source_key()
        if not source_key:
            if not context:
                return
            if not self.filename:
                component.file_format_cls.validate_context(context)
                return
        try:
            if source_key:
                self._get_new_unit_context_validator()(
                    self.new_unit_key(context, source)
                )
            else:
                self.store.validate_new_context(
                    context,
                    pending_contexts=self._get_new_unit_pending_contexts(),
                )
        except FileParseError as error:
            raise ValidationError(
                gettext("Could not parse translation file: %s")
                % sanitize_backend_error_message(
                    str(error),
                    repo_urls=(component.repo, component.push),
                    extra_paths=(component.full_path,),
                )
            ) from error

    def get_new_unit_id_hash(self, source: str, context: str) -> int:
        component = self.component
        return component.file_format_cls.get_unit_class(
            component.file_format_params
        ).calculate_id_hash(component.has_template(), source, context)

    def _get_new_unit_duplicate_filters(
        self, source: list[str], *, prefix: str = ""
    ) -> list[Q]:
        if self.component.has_template():
            return []

        source_query = Q(**{f"{prefix}source": join_plural(source)})
        # Validate non-pluralized strings against pluralized ones because
        # having singular and plural entries with matching sources does not
        # work for most of the formats.
        source_query |= Q(
            **{f"{prefix}source__startswith": join_plural([source[0], ""])}
        )
        if len(source) > 1:
            source_query |= Q(**{f"{prefix}source": source[0]})
        return [source_query]

    def has_reserved_identity(
        self, context: str, source: str, *, exclude_unit_ids: list[int] | None = None
    ) -> bool:
        """Check identities retained by pending edits throughout the component."""
        units = Unit.objects.filter(translation__component=self.component)
        if exclude_unit_ids:
            units = units.exclude(pk__in=exclude_unit_ids)
        pending = PendingUnitChange.objects.filter(
            unit__in=units, metadata__has_key="identity"
        )
        if self.component.file_format == "po":
            forms = split_plural(source)
            return (
                units.filter(
                    *self._get_new_unit_duplicate_filters(
                        forms, prefix="details__disk_identity__"
                    ),
                    details__disk_identity__context=context,
                ).exists()
                or pending.filter(
                    *self._get_new_unit_duplicate_filters(
                        forms, prefix="metadata__identity__"
                    ),
                    metadata__identity__context=context,
                ).exists()
            )
        calculate_hash = self.component.file_format_cls.get_unit_class(
            self.component.file_format_params
        ).calculate_id_hash
        monolingual = self.component.has_template()
        identity_hash = calculate_hash(monolingual, source, context)
        reserved = chain(
            units.filter(details__has_key="disk_identity").values_list(
                "details__disk_identity", flat=True
            ),
            pending.values_list("metadata__identity", flat=True),
        )
        return any(
            calculate_hash(monolingual, entry["source"], entry["context"])
            == identity_hash
            for entry in reserved
        )

    def _validate_new_unit_duplicate(
        self, context: str, source: str, *, auto_context: bool, skip_existing: bool
    ) -> None:
        if not auto_context and (
            self.has_reserved_identity(context, source)
            or (
                not skip_existing
                and self.unit_set.filter(
                    *self._get_new_unit_duplicate_filters(split_plural(source)),
                    context=context,
                ).exists()
            )
        ):
            raise ValidationError(gettext("This string seems to already exist."))

    @staticmethod
    def validate_new_unit_text_length(
        context: str,
        source: str | list[str],
        target: str | list[str] | None,
        explanation: str,
    ) -> None:
        validate_new_text_length(
            context,
            *([source] if isinstance(source, str) else source),
            *([target] if isinstance(target, str) else target or []),
            explanation,
        )

    def validate_new_unit_data(
        self,
        context: str,
        source: str | list[str],
        target: str | list[str] | None = None,
        auto_context: bool = False,
        extra_flags: str | None = None,
        explanation: str = "",
        state: int | None = None,
        skip_existing: bool = False,
    ) -> None:
        component = self.component
        if isinstance(source, str):
            source = [source]
        validate_multivalue_size(component.is_multivalue, source)
        if target is not None:
            validate_multivalue_size(
                component.is_multivalue,
                [target] if isinstance(target, str) else target,
            )
        if (
            len(source) > 1
            and not component.file_format_cls.supports_adding_plural_units()
        ):
            raise ValidationError(
                gettext("Plurals are not supported by the file format.")
            )
        for text in chain(source, [context]):
            if any(char in text for char in CONTROLCHARS):
                raise ValidationError(
                    gettext("String contains control character: %s") % repr(text)
                )
        if state is not None:
            if state == STATE_EMPTY and any(source):
                raise ValidationError(
                    gettext("Empty state is supported for blank strings only.")
                )
            if not any(source) and state != STATE_EMPTY:
                raise ValidationError(gettext("Blank strings require an empty state."))
            if state == STATE_APPROVED and not self.enable_review:
                raise ValidationError(
                    gettext(
                        "Approved state is not available as reviews are not enabled."
                    )
                )
        joined_source = join_plural(source)
        self._validate_new_unit_context(context, joined_source)
        self._validate_new_unit_duplicate(
            context,
            joined_source,
            auto_context=auto_context,
            skip_existing=skip_existing,
        )
        # Avoid using source translations without a filename
        if not self.filename:
            try:
                translation = component.translation_set.exclude(pk=self.pk)[0]
            except IndexError as error:
                raise ValidationError(
                    gettext("Failed adding string, no translation found.")
                ) from error
            translation.validate_new_unit_data(
                context,
                source,
                target,
                auto_context=auto_context,
                extra_flags=extra_flags,
                explanation=explanation,
            )

    @property
    def all_repo_components(self):
        return self.component.all_repo_components

    def get_source_plurals(self):
        """Return blank source fields for pluralized new string."""
        return [""] * self.plural.number

    def can_be_deleted(self) -> bool:
        """
        Check if a glossary can be deleted.

        It is possible to delete a glossary if:
        - it has no translations
        - it is managed by Weblate (i.e. repo == 'local:')
        """
        return self.stats.translated == 0 and self.component.repo == "local:"

    def get_glossaries(self) -> TranslationQuerySet:
        return (
            Translation.objects.filter(
                component__in=self.component.project.glossaries, language=self.language
            )
            .prefetch()
            .order()
        )

    @property
    def source_editing_disabled(self) -> bool:
        return (not self.component.edit_template and self.is_template) or (
            not self.component.has_template() and self.is_source
        )


class GhostTranslation:
    """Ghost translation object used to show missing translations."""

    is_ghost = True

    def __init__(self, project, language, component) -> None:
        self.project = project
        self.language = language
        self.component = component
        self.stats = GhostStats(component.stats)
        self.pk = self.stats.pk
        self.is_source = False

    def __str__(self) -> str:
        return f"{self.component} — {self.language}"

    def get_absolute_url(self) -> str:
        return ""

    def base_obj(self):
        return self.component
